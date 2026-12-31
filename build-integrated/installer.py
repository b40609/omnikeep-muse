"""Linux zipapp bootstrap. Subscription refill remains separately opt-in."""

import argparse
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import venv
import zipfile
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path

RUNTIME = ("requirements-linux.lock", "omnikeep-refill.timer", "omnikeep-refill.service")
CAPTURE_UNITS = ("omnikeep-capture.timer", "omnikeep-capture.service")
RC2_SHA = "905c800c15e0584346d979e09c1736d06cd781e3e89c0ac37c7269bb1f0dc68b"
RC4_SHA = "02c788e93e08c3e59a92f2dfc61a3e3ac45dce7d72d0242d066ae46991d55129"
RC4_FIXED_SHA = "28315b8a75139689ec1e781f45b45c76daf053161e591655f3206869f61a5d48"
RC5_LOCK = "7d72c60cb1ab62954e75e502adc39e69e2fbd6910310692ae59953c859541446"
RC5_BROTLI_LOCK = "19f3f28b92d6276e81cdec62e1b31fb5d01cf1310d2ce6d3a7a803535a7896ad"
MANAGEMENT = ("install", "upgrade", "rollback", "repair-browser")


def inspect_package(package: Path):
    if package.is_symlink() or not package.is_file():
        raise SystemExit("expected a regular package")
    raw = package.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        if sorted(archive.namelist()) != sorted([*manifest, "manifest.json"]) or any(
            hashlib.sha256(archive.read(name)).hexdigest() != expected for name, expected in manifest.items()
        ):
            raise SystemExit("bad manifest")
        if sha != RC2_SHA and "VERSION" not in manifest:
            raise SystemExit("unknown unversioned package")
        version = "legacy-rc2" if sha == RC2_SHA else archive.read("VERSION").decode("ascii").strip()
        if not version:
            raise SystemExit("missing version")
        assets = RUNTIME + (CAPTURE_UNITS if "integrated/capture.py" in manifest else ())
        return {"version": version, "sha256": sha}, {name: archive.read(name) for name in assets}


def smoke(python: Path, app: Path):
    # Exercise runtime imports even when the staged archive only offers bootstrap help.
    subprocess.run([python, "-I", "-B", app, "status", "--help"], stdout=subprocess.DEVNULL, check=True)


def _login_home(root):
    """Never touch the login's systemd units from a disposable HOME."""
    if sys.platform != "linux":
        return False
    import pwd

    try:
        login_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        # Ephemeral service UIDs may have a private HOME but no login account.
        return False
    return login_home == root.parent


def _systemctl(*args):
    subprocess.run(
        ["systemctl", "--user", *args],
        check=True,
        timeout=12,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _user_session():
    # systemctl can also reach the user manager through an explicit session bus.
    return bool(os.getenv("XDG_RUNTIME_DIR") or os.getenv("DBUS_SESSION_BUS_ADDRESS"))


def capture_timer(root):
    if not _user_session() or not _login_home(root):
        return False
    try:
        timer, service = CAPTURE_UNITS
        _systemctl("link", str(root / service), str(root / timer))
        _systemctl("daemon-reload")
        _systemctl("enable", "--now", timer)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _timer_active(root):
    if not _user_session() or not _login_home(root):
        return False
    try:
        _systemctl("is-enabled", CAPTURE_UNITS[0])
        _systemctl("is-active", CAPTURE_UNITS[0])
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _linger_status(*, enable):
    """Only change our own login. Never prompt for privileges or infer success from exit status."""
    uid = str(os.getuid())

    def loginctl(*args):
        try:
            return subprocess.run(
                ["loginctl", "--no-ask-password", *args],
                check=True, timeout=8, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None

    query = ("show-user", uid, "--property=Linger", "--value")
    state = loginctl(*query)
    if enable and state == b"no":
        loginctl("enable-linger", uid)
        state = loginctl(*query)
    return {b"yes": "yes", b"no": "no"}.get(state or b"", "unknown")


def _capture_status(root, *, registered=True, enable_linger=False):
    if not registered or not _timer_active(root):
        return {
            "capture_timer": False,
            "linger": "unchecked",
            "capture_after_logout": False,
            "capture_warning": "No verified user timer. Pending captures may stall after logout. "
                               "Check systemctl --user status omnikeep-capture.timer in the login account.",
        }
    state = _linger_status(enable=enable_linger)
    status = {"capture_timer": True, "linger": state, "capture_after_logout": state == "yes"}
    if state != "yes":
        uid = os.getuid()
        status["capture_warning"] = (
            f"Pending captures may stall after logout. To keep all user services running, ask the administrator "
            f"to run loginctl enable-linger {uid} and verify loginctl show-user {uid} --property=Linger --value."
        )
    return status


def _restore_capture(root):
    if not capture_timer(root):
        raise SystemExit("RC4 rollback blocked: could not restore RC5 capture timer")


def _stop_capture(root):
    """Stop linked RC5 units while their targets exist. Return whether to re-enable on failure."""
    if not _login_home(root):
        return False
    timer = CAPTURE_UNITS[0]
    config = Path(os.getenv("XDG_CONFIG_HOME", ""))
    if not config.is_absolute():
        config = root.parent / ".config"
    units = config / "systemd/user"
    enabled = (units / "timers.target.wants" / timer).is_symlink()
    linked = [name for name in CAPTURE_UNITS if (units / name).is_symlink() or (name == timer and enabled)]
    if not linked:
        return False
    if not _user_session():
        raise SystemExit("RC4 rollback blocked: no user session for capture units")
    try:
        _systemctl("stop", *linked)
        # disable also removes systemctl link symlinks, before their targets disappear.
        _systemctl("disable", *linked)
    except (OSError, subprocess.SubprocessError) as exc:
        if enabled:
            _restore_capture(root)
        raise SystemExit("RC4 rollback blocked: cannot stop capture units") from exc
    return enabled


def _prepare(package: Path, root: Path, wheels: Path | None, final: Path):
    from keepcore.db import write_private

    info, runtime = inspect_package(package)
    root.mkdir(mode=0o700, exist_ok=False)
    for name, raw in runtime.items():
        write_private(root / name, raw)
    venv.EnvBuilder(with_pip=True).create(root)
    python = root / "bin/python"
    pip = [
        str(python),
        "-I",
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "install",
        "-q",
        "--only-binary=:all:",
        "--require-hashes",
        "-r",
        str(root / "requirements-linux.lock"),
    ]
    if wheels:
        pip.extend(["--no-index", "--find-links", str(wheels)])
    subprocess.run(pip, check=True)
    app = root / "omnikeep.pyz"
    write_private(app, package.read_bytes())
    if inspect_package(app)[0] != info:
        raise SystemExit("installer changed")
    smoke(python, app)
    launcher = root / "omnikeep"
    launcher.write_text(
        '#!/bin/sh\nexec "$HOME/.omnikeep-cli/bin/python" -I -B "$HOME/.omnikeep-cli/omnikeep.pyz" "$@"\n'
    )
    launcher.chmod(0o700)
    (root / "ok").symlink_to(launcher.name)
    # venv's console scripts and activation files embed the staging path.
    for script in (root / "bin").iterdir():
        if script.is_file() and not script.is_symlink() and script.stat().st_size < 1_048_576:
            raw = script.read_bytes()
            if b"\0" not in raw and os.fsencode(root) in raw:
                script.write_bytes(raw.replace(os.fsencode(root), os.fsencode(final)))
    return info, runtime


def browser_check(python, *, download):
    try:
        if download:
            subprocess.run(
                [python, "-I", "-m", "playwright", "install", "--only-shell", "chromium"],
                check=True,
                timeout=600,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        probe = "from playwright.sync_api import sync_playwright\nwith sync_playwright() as p: p.chromium.launch(chromium_sandbox=True).close()"
        subprocess.run(
            [python, "-I", "-c", probe], check=True, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def install(package: Path, root: Path, wheels: Path | None, *, enable_linger=True):
    from integrated.storage import publish

    if root.exists() or root.is_symlink():
        raise FileExistsError(root)
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".omnikeep-install-") as tmp:
        staged = Path(tmp) / "cli"
        info, runtime = _prepare(package, staged, wheels, root)
        capture = CAPTURE_UNITS[0] in runtime
        browser = capture and browser_check(staged / "bin/python", download=wheels is None)
        publish(staged, root)
    registered = capture and capture_timer(root)
    return {
        "installed": True,
        **info,
        "space_bound": False,
        "timer_enabled": False,
        **_capture_status(root, registered=registered, enable_linger=enable_linger),
        "browser": browser,
    }


def sync_dir(path: Path):
    if sys.platform != "linux":
        raise SystemExit("requires Linux")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def rollback_compatible(folder: Path, target: str):
    """The bootstrap interpreter has only the standard library. Hold the VM lease through the swap."""
    from integrated.storage import TERMINAL_REFLECTIONS_SQL, bound, lease, verify_ready, verify_side
    from keepcore import db

    try:
        folder.lstat()
    except FileNotFoundError:
        yield  # Installed but never initialized.
        return
    with ExitStack() as stack:
        try:
            scope = bound(folder)
            stack.enter_context(lease(folder))
            verify_ready(folder)
            with (
                closing(sqlite3.connect((folder / "core/authority.sqlite3").as_uri() + "?mode=ro", uri=True)) as core,
                closing(
                    sqlite3.connect((folder / "feed/subscriptions.sqlite3").as_uri() + "?mode=ro", uri=True)
                ) as feed,
            ):
                core.row_factory = sqlite3.Row
                db.require(core.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA, "unknown_schema")
                binding = db.verify(core, scope, read_only=True)
                db.require(binding["mode"] == "live", "inactive_core")
                verify_side(feed, scope)
                if (folder / "verified").exists():
                    db.require("activation" in binding.keys(), "activation_required")
                # RC3 can miss an unseen edit when a skipped conflict and a merge cancel
                # out numerically. Check the entire queue, including later recovery pages.
                if feed.execute("""SELECT 1 FROM intents WHERE result IS NULL
                                   AND json_type(original,'$.after_intent') IS NOT NULL LIMIT 1""").fetchone():
                    raise SystemExit(f"{target} rollback blocked: dependent_queue")
                # Both old queues retry inactive signals even after acknowledgement.
                # They also hide a refused reflection behind its successful core receipt.
                if feed.execute(f"""SELECT 1 FROM dispatch d JOIN intents i ON i.id=d.intent
                                   WHERE d.reflection='inactive_signal'
                                      OR (d.reflection IN ({TERMINAL_REFLECTIONS_SQL})
                                          AND json_extract(i.result,'$._acknowledged') IS NULL)
                                   LIMIT 1""").fetchone():
                    raise SystemExit(f"{target} rollback blocked: terminal_feedback")
                if target == "RC2":
                    check_rc2_state(core, feed, binding)
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise SystemExit(f"{target} rollback blocked: incomplete or unreadable VM") from exc
        yield


def check_rc2_state(core, feed, binding):
    from integrated.storage import UNRESOLVED
    from keepcore import db

    if db.handoff_id(binding):
        raise SystemExit("RC2 rollback blocked: handoff")
    if core.execute("""SELECT 1 FROM inbox WHERE json_extract(receipt,'$.status')='applied'
                       AND (json_type(receipt,'$.previous_rev') IS NOT NULL OR
                            json_extract(receipt,'$.rev') != json_extract(original,'$.base_rev')+1)
                       LIMIT 1""").fetchone():
        raise SystemExit("RC2 rollback blocked: merged_receipt")
    if feed.execute(f"SELECT 1 FROM intents WHERE {UNRESOLVED} LIMIT 1").fetchone():
        raise SystemExit("RC2 rollback blocked: unresolved_failure")


@contextmanager
def schema_change(folder, target, *, retry=False, original_rc4=False, same_schema=False):
    """Hold the VM lease and a reversible DDL transaction until the new runtime is in place."""
    from integrated.storage import TERMINAL_REFLECTIONS_SQL, bound, lease, verify_ready, verify_side
    from keepcore import backup, db

    if not folder.exists() and not folder.is_symlink():
        yield
        return
    scope = bound(folder)
    with (
        lease(folder),
        closing(db._connect(folder / "core" / db.FILE, "rw")) as core,
        closing(sqlite3.connect((folder / "feed/subscriptions.sqlite3").as_uri() + "?mode=ro", uri=True)) as feed,
        db.transaction(core),
    ):
        verify_ready(folder)
        binding = db.verify(core, scope)
        db.require(binding["mode"] == "live", "inactive_core")
        if (folder / "verified").exists():
            db.require("activation" in binding.keys(), "activation_required")
        verify_side(feed, scope)
        for conn in (core, feed):
            db.require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "damaged_database")
            db.require(not conn.execute("PRAGMA foreign_key_check").fetchone(), "bad_references")
        version = core.execute("PRAGMA user_version").fetchone()[0]
        if same_schema:
            db.require(version == target == 2, "unknown_schema")
        else:
            db.require(target in (1, 2) and (version == 3 - target or retry and version == target), "unknown_schema")
        if version != target and target == 2:
            # executescript commits implicitly. Apply each fixed statement in the existing transaction.
            for statement in db.CAPTURE_DDL.split(";"):
                if statement.strip():
                    core.execute(statement)
        if version != target and target == 1:
            if any(core.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone() for name in db.CAPTURE_TABLES):
                raise SystemExit("RC4 rollback blocked: capture data")
            if (
                original_rc4
                and feed.execute(f"""SELECT 1 FROM intents WHERE
                    (result IS NULL AND json_type(original,'$.after_intent') IS NOT NULL)
                    OR (json_extract(result,'$.reflection') IN ({TERMINAL_REFLECTIONS_SQL})
                        AND json_extract(result,'$._acknowledged') IS NULL) LIMIT 1""").fetchone()
            ):
                raise SystemExit("RC4 rollback blocked: use the fixed RC4 queue")
            core.execute("DROP TABLE IF EXISTS capture_resume")
            for name in db.CAPTURE_TABLES:
                core.execute(f"DROP TABLE {name}")
        for name, columns in backup.CATALOG.items():
            if target == 1 and name in db.CAPTURE_TABLES:
                continue
            actual = [tuple(r) for r in core.execute(f"PRAGMA table_info({name})")]
            db.require((actual[: len(columns)] if name == "binding" else actual) == columns, "unexpected_schema")
        if version != target:
            core.execute(f"PRAGMA user_version={target}")
        yield


def _change_runtime(root, package, current, candidate, wheels, target, *, same_schema=False):
    """Swap the whole environment. Keep the old tree private, including any local additions."""
    from integrated.storage import linux_rename
    from keepcore.db import write_private

    folder = root.parent / ".omnikeep-vm"
    # The bootstrap must be run from the external RC5 package, including for rollback.
    archive = tempfile.TemporaryDirectory(dir=root.parent, prefix=".omnikeep-runtime-", delete=False)
    staged = Path(archive.name) / "cli"
    exchanged = False
    restart_capture = False
    try:
        info, _ = _prepare(package, staged, wheels, root)
        if info != candidate:
            raise SystemExit("staged package changed")
        history = staged / "rollback"
        history.mkdir(mode=0o700)
        for old in (root / "rollback").glob("*.pyz"):
            if old.stem != current["sha256"] and not old.is_symlink() and old.is_file():
                os.link(old, history / old.name)
        previous = history / (current["sha256"] + ".pyz")
        os.link(root / "omnikeep.pyz", previous)
        if inspect_package(previous)[0] != current:
            raise SystemExit("unexpected previous package")
        sync_dir(history)
        write_private(staged / ".schema-pending", candidate["sha256"].encode())
        browser = target == 2 and browser_check(staged / "bin/python", download=wheels is None)
        with schema_change(folder, target, original_rc4=candidate["sha256"] == RC4_SHA, same_schema=same_schema):
            restart_capture = target == 1 and _stop_capture(root)
            linux_rename(staged, root, exchange=True)
            exchanged = True
            sync_dir(staged.parent)
            sync_dir(root.parent)
    except BaseException:
        if exchanged:
            linux_rename(staged, root, exchange=True)
            sync_dir(root.parent)
        try:
            if restart_capture:
                _restore_capture(root)
        finally:
            archive.cleanup()
        raise
    (root / ".schema-pending").unlink()
    sync_dir(root)
    return {
        "changed": True,
        **candidate,
        "previous_sha256": current["sha256"],
        "previous_runtime": archive.name,
        "schema": target,
        "browser": browser,
        "capture_timer": target == 2 and capture_timer(root),
    }


def switch_package(root: Path, package: Path, *, rollback: str | None, wheels: Path | None = None):
    """Rebuild the environment only for recognized runtime transitions."""
    app = root / "omnikeep.pyz"
    history = root / "rollback"
    if history.is_symlink():
        raise SystemExit("unsafe rollback directory")
    current, runtime = inspect_package(app)
    if rollback is not None:
        if len(rollback) != 64 or any(c not in "0123456789abcdef" for c in rollback):
            raise SystemExit("expected previous package SHA-256")
        package = app if current["sha256"] == rollback else history / (rollback + ".pyz")
    candidate, required = inspect_package(package)
    if rollback is not None and rollback != candidate["sha256"]:
        raise SystemExit("unexpected rollback package")
    if any((root / name).is_symlink() or (root / name).read_bytes() != raw for name, raw in runtime.items()):
        raise SystemExit("installed runtime changed")
    folder = root.parent / ".omnikeep-vm"
    marker = root / ".schema-pending"
    if marker.exists() or marker.is_symlink():
        if marker.is_symlink() or marker.read_bytes() != current["sha256"].encode():
            raise SystemExit("invalid schema transition")
        target = 2 if CAPTURE_UNITS[0] in runtime else 1
        with schema_change(folder, target, retry=True, original_rc4=current["sha256"] == RC4_SHA):
            pass
        marker.unlink()
        sync_dir(root)
    rc4 = {RC4_SHA, RC4_FIXED_SHA}
    if current["sha256"] in rc4 and candidate["version"] == "0.1.0-rc.5" and CAPTURE_UNITS[0] in required:
        return _change_runtime(root, package, current, candidate, wheels, 2)
    if candidate["sha256"] in rc4 and current["version"] == "0.1.0-rc.5" and CAPTURE_UNITS[0] in runtime and rollback:
        return _change_runtime(root, package, current, candidate, wheels, 1)
    if CAPTURE_UNITS[0] not in required and folder.exists() and current != candidate:
        raise SystemExit("rollback blocked: capture schema")
    if runtime != required:
        # Only the pinned addition of Brotli is a compatible RC5 runtime change.
        # Units must still match byte for byte. Never run RC4 migration DDL here.
        lock = "requirements-linux.lock"
        before, after = (hashlib.sha256(assets[lock]).hexdigest() for assets in (runtime, required))
        if (
            current["version"] == candidate["version"] == "0.1.0-rc.5"
            and CAPTURE_UNITS[0] in runtime
            and runtime | {lock: required[lock]} == required
            and (before, after) == ((RC5_BROTLI_LOCK, RC5_LOCK) if rollback else (RC5_LOCK, RC5_BROTLI_LOCK))
        ):
            return _change_runtime(root, package, current, candidate, wheels, 2, same_schema=True)
        raise SystemExit("runtime changed: use a separate installation")
    if current == candidate:
        return {"changed": False, **current}
    history.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".upgrade-") as tmp:
        staged = Path(tmp) / "omnikeep.pyz"
        with staged.open("xb") as f:
            f.write(package.read_bytes())
            f.flush()
            os.fsync(f.fileno())
        if inspect_package(staged)[0] != candidate:
            raise SystemExit("staged package changed")
        smoke(root / "bin/python", staged)
        target = {"legacy-rc2": "RC2", "0.1.0-rc.2": "RC2", "0.1.0-rc.3": "RC3"}.get(candidate["version"])
        with rollback_compatible(root.parent / ".omnikeep-vm", target) if target else nullcontext():
            # A durable second name for the old inode must precede the atomic swap.
            previous = history / (current["sha256"] + ".pyz")
            if not previous.exists():
                os.link(app, previous)
            if inspect_package(previous)[0] != current:
                raise SystemExit("unexpected previous package")
            sync_dir(history)
            sync_dir(root)
            os.replace(staged, app)
            sync_dir(root)
    return {"changed": True, **candidate, "previous_sha256": current["sha256"]}


def manage(package: Path, root: Path):
    action = sys.argv[1]
    parser = argparse.ArgumentParser(prog=f"omnikeep.pyz {action}")
    if action in {"install", "upgrade", "rollback"}:
        parser.add_argument("--wheels", type=Path)
    if action == "install":
        parser.add_argument(
            "--no-enable-linger", action="store_true",
            help="leave login linger unchanged (default: try to keep all user services running after logout)",
        )
    if action == "repair-browser":
        parser.add_argument("--probe-only", action="store_true")
    if action == "rollback":
        parser.add_argument("--sha256", required=True)
    args = parser.parse_args(sys.argv[2:])
    if sys.platform != "linux" or sys.version_info < (3, 12) or os.getuid() == 0:
        raise SystemExit("requires non-root Linux and Python >=3.12")
    import fcntl

    home = root.parent
    if not home.is_absolute() or home.is_symlink() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o022:
        raise SystemExit("unsafe HOME")
    if action == "install":
        return install(package, root, args.wheels, enable_linger=not args.no_enable_linger)
    if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise SystemExit("unsafe installation")
    # The HOME inode stays stable across a runtime exchange. Also respect older
    # bootstraps that only lock the installation directory.
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        installed = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(installed, fcntl.LOCK_EX)
            if action == "repair-browser":
                return {"browser": browser_check(root / "bin/python", download=not args.probe_only)}
            result = switch_package(
                root, package, rollback=args.sha256 if action == "rollback" else None, wheels=args.wheels
            )
            if action == "upgrade" and result.get("version") == "0.1.0-rc.5":
                result.update(_capture_status(root, registered=result.get("capture_timer", True)))
            return result
        finally:
            os.close(installed)
    finally:
        os.close(fd)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:2] == ["--version"]:
        print(json.dumps(inspect_package(Path(sys.argv[0]))[0]))
    elif sys.argv[1:] in (["--help"], ["-h"]) and Path(sys.argv[0]).absolute() != Path(sys.prefix) / "omnikeep.pyz":
        # The installed launcher runs the archive at the root of its own virtualenv.
        parser = argparse.ArgumentParser(
            prog="omnikeep.pyz",
            description="OmniKeep installer for non-root Linux users with Python 3.12 or newer.",
            epilog="Run 'python3 -I omnikeep.pyz install --help' for options. "
            "After installation run '~/.omnikeep-cli/omnikeep --help' for library commands.",
        )
        parser.add_argument("--version", action="store_true", help="show package version and SHA-256")
        parser.add_argument("command", choices=MANAGEMENT)
        parser.print_help()
    elif len(sys.argv) > 1 and sys.argv[1] in MANAGEMENT:
        print(json.dumps(manage(Path(sys.argv[0]), Path.home() / ".omnikeep-cli")))
    else:
        from integrated.cli import main

        sys.exit(main())
