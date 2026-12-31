"""Offline test of the actual Linux zipapps. Run as an unprivileged user with a local wheelhouse."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch


def worker_trial(package):
    """Use the installed Python and zipapp to exercise flock and the real wake pipe."""
    sys.path.insert(0, package)
    from integrated import background, capture, cli
    from integrated.storage import bound, open_vm
    from keep_extract.net import Failure

    os.umask(0o077)
    with TemporaryDirectory() as tmp:
        folder = Path(tmp) / "vm"
        cli.initialize(folder)
        scope = bound(folder)

        def save(key):
            with open_vm(folder, scope) as host:
                data = {"request_id": key, "url": f"https://x.com/example/status/{key}"}
                return cli.receive(host, data, destination=host.destination)["item_id"]

        first = save("101")
        job = capture.claim(folder, scope)
        assert (
            job and capture.finish(folder, scope, job, error=Failure("upstream", 503, retry_after="86400")) == "retry"
        )
        waiting = Event()
        wait = background._wait
        results = []

        def observe(*args):
            waiting.set()
            wait(*args)

        with patch.object(background, "open_vm", wraps=open_vm) as opens, patch.object(background, "_wait", observe):
            worker = Thread(target=lambda: results.append(background.worker(folder)), daemon=True)
            worker.start()
            assert waiting.wait(5)
            time.sleep(3.5)  # Cross the old worker's three-second polling interval.
            assert opens.call_count == 1
            second = save("102")
            waiting.clear()
            assert background.worker(folder) == {"active": True}
            assert waiting.wait(5)
            with open_vm(folder, scope) as host:
                assert host.read("detail", id=second)["capture"]["reason"] == "approval_required"
                assert host.read("detail", id=first)["capture"]["state"] == "retry"
                with host.authority:
                    host.authority.execute("UPDATE captures SET state='stopped' WHERE item=?", (first,))
            assert background.worker(folder) == {"active": True}
            worker.join(5)
            assert results == [{"idle": True}]
    return {"worker_wake": True, "idle_vm_opens": 1}


def trial(old: Path, new: Path, wheels: Path):
    from installer import RC4_FIXED_SHA, RC4_SHA, inspect_package

    if sys.platform != "linux" or os.getuid() == 0:
        raise SystemExit("requires non-root Linux")
    old_sha = inspect_package(old)[0]["sha256"]
    assert old_sha in {RC4_SHA, RC4_FIXED_SHA}
    with TemporaryDirectory() as tmp:
        home = Path(tmp)
        root = home / ".omnikeep-cli"
        cli = root / "omnikeep"
        vm = home / ".omnikeep-vm"
        env = {"HOME": tmp, "PATH": os.defpath, "LANG": "C.UTF-8"}

        def run(*args, data=b"", fail=""):
            result = subprocess.run(args, cwd=tmp, env=env, input=data, capture_output=True, timeout=180, check=False)
            if fail:
                assert result.returncode and fail in result.stderr.decode(), result.stderr
                return {}
            assert result.returncode == 0, result.stderr.decode()
            return json.loads(result.stdout)

        def manage(package, *args, source=wheels, fail=""):
            return run(sys.executable, "-I", "-B", package, *args, "--wheels", source, fail=fail)

        empty = home / "empty"
        empty.mkdir()
        manage(new, "install", source=empty, fail="CalledProcessError")
        assert not root.exists() and not list(home.glob(".omnikeep-install-*"))
        assert manage(old, "install")["installed"]
        assert run(cli, "init")["blank"]
        item = run(cli, "save", data=b"https://example.org/rc4?utm_medium=test")["item_id"]
        generation = run(cli, "status")["sync_generation"]
        job = run(
            cli,
            "receive",
            "--defer",
            "--destination",
            generation,
            data=b'{"request_id":"old","url":"https://x.com/example/status/20"}',
        )
        path = home / "old.okvm"
        digest = run(cli, "backup", path)["sha256"]
        manage(new, "upgrade", source=empty, fail="CalledProcessError")
        assert run(cli, "backup", home / "unchanged.okvm")["sha256"] == digest
        assert manage(new, "upgrade")["previous_sha256"] == old_sha
        assert run(cli, "status")["sync_generation"] == generation
        assert run(cli, "detail", item)["capture"] is None
        assert run(cli, "inspect-backup", path)["sha256"] == digest
        assert not manage(new, "upgrade")["changed"]
        rollback = ("rollback", "--sha256", old_sha)
        assert manage(new, *rollback)["schema"] == 1
        assert run(cli, "backup", home / "back.okvm")["sha256"] == digest
        assert run(cli, "status")["sync_generation"] == generation
        assert manage(new, "upgrade")["schema"] == 2
        assert run(cli, "recover")["results"] == {job["intent_id"]: "applied"}
        assert run(cli, "status")["library"] == 2
        manage(new, *rollback, fail="rollback blocked: capture data")
        assert run(cli, "status")["library"] == 2
        assert "browser" in run(sys.executable, "-I", new, "repair-browser", "--probe-only")
        # A second, empty HOME exercises v1 restore and independent activation.
        target = home / "restore"
        target.mkdir(mode=0o700)
        env["HOME"] = str(target)
        assert manage(new, "install")["installed"]
        cli = target / ".omnikeep-cli/ok"
        restore = ("restore", path, "--identity", vm / "local.json", "--sha256", digest)
        assert run(cli, *restore)["bound"] is False
        assert run(cli, *restore)["bound"] is False
        assert run(cli, "activate", "--sha256", digest)["active"]
        assert run(cli, "detail", item)["url"] == "https://example.org/rc4?utm_medium=test"
        state = run(cli, "status")
        assert state["sync_generation"] != generation and state["pending"]["total"] == 1
        assert state["capture"]["pending"] == 0
        worker = run(root / "bin/python", "-I", "-B", Path(__file__).resolve(), "--worker-check", root / "omnikeep.pyz")
        return {
            **worker,
            "rc4_sha256": old_sha,
            "round_trip": True,
            "failed_install_retried": True,
            "legacy_restore": True,
            "unsafe_rollback_blocked": True,
            "queued_replayed": True,
            "sha256": inspect_package(new)[0]["sha256"],
        }


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker-check"]:
        print(json.dumps(worker_trial(sys.argv[2])))
        sys.exit(0)
    parser = argparse.ArgumentParser()
    for arg in ("rc4", "rc5", "wheels"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    print(json.dumps(trial(args.rc4.resolve(), args.rc5.resolve(), args.wheels.resolve())))
