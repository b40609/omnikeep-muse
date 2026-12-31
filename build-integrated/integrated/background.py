"""Linux zipapp wakeup. A user timer recovers a crash. Each immediate wake is also idempotent."""

import os
import select
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from keepcore import db
from .storage import bound, open_vm


def running(folder):
    try:
        age = time.time() - (folder / "capture.lock").stat().st_mtime
        return 0 <= age < 120
    except OSError:
        return False


def active(folder):
    if sys.platform != "linux" or not running(folder):
        return False
    import fcntl

    try:
        fd = os.open(folder / "capture.lock", os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
    except OSError:
        pass
    return False


def wake(folder):
    if sys.platform != "linux" or not sys.argv[0].endswith(".pyz"):
        return False
    try:
        subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(sys.argv[0]).resolve()), "capture-worker"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return False
    return True


@contextmanager
def _notifications(folder):
    """Open before taking the worker lock so a competing wake cannot be lost."""
    if sys.platform != "linux":
        raise db.Invalid("linux_only")
    path = folder / "capture.wake"
    try:
        os.mkfifo(path, 0o600)
    except FileExistsError:
        pass
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        db.require(
            stat.S_ISFIFO(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077, "invalid_wake_pipe"
        )
        yield fd
    finally:
        os.close(fd)


def _wait(lock, pipe, due):
    """Refresh the heartbeat without opening either database during backoff."""
    while True:
        remaining = max(0.5, (due - db.now()) / 1000)
        if select.select([pipe], [], [], min(60, remaining))[0]:
            os.read(pipe, 65536)
            return
        if due <= db.now():
            return
        os.utime(lock, None)


def worker(folder):
    if sys.platform != "linux":
        raise db.Invalid("linux_only")
    import fcntl
    from . import capture

    scope = bound(folder)
    path = folder / "capture.lock"
    with (
        _notifications(folder) as pipe,
        os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb") as lock,
    ):
        fd = lock.fileno()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                os.write(pipe, b"!")
            except BlockingIOError:
                pass  # Already signalled.
            return {"active": True}
        deferred = {}
        while True:
            os.utime(fd, None)
            with open_vm(folder, scope) as vm:
                if db.handoff_id(vm.check()):
                    return {"idle": True, "reason": "handoff_read_only"}
                pending = capture.status(vm)
            if not pending["pending"]:
                # Release before the final check, so an intake at shutdown cannot lose its wake.
                fcntl.flock(fd, fcntl.LOCK_UN)
                with open_vm(folder, scope) as vm:
                    if capture.status(vm)["pending"]:
                        wake(folder)
                return {"idle": True}
            if pending["next_ms"] <= db.now():
                try:
                    if capture.drain(folder, scope, maximum=1, deferred=deferred):
                        continue
                except db.Invalid as exc:
                    # Handoff can win the lease between checking and claiming.
                    # Reopen and verify the frozen binding before going idle.
                    if str(exc) != "handoff_read_only":
                        raise
                    continue
            _wait(fd, pipe, pending["next_ms"])
