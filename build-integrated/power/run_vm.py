"""Cold-start the same throwaway disk three times. No host networking, mounts or services."""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def boot(command, disk_dir, expected, limit=75):
    serial = disk_dir / "console"
    started = time.monotonic()
    events = []
    manager = []
    with (
        serial.open("wb") as out,
        serial.open("rb") as stream,
        subprocess.Popen(command, cwd=disk_dir, stdin=subprocess.DEVNULL, stdout=out, stderr=out) as vm,
    ):
        try:
            pending = b""
            while vm.poll() is None and time.monotonic() - started < limit:
                pending += stream.read()
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    if b"witness.service: " in line or b"Detected virtualization" in line:
                        manager.append(re.sub(r"\x1b\[[0-9;]*m", "", line.decode(errors="replace")).strip())
                    if b"Traceback (most recent call last)" in line:
                        time.sleep(0.3)
                        raise RuntimeError("guest traceback")
                    if b"VMJSON " not in line:
                        continue
                    event = json.loads(line.split(b"VMJSON ", 1)[1])
                    events.append(event)
                    print(event, file=sys.stderr, flush=True)
                    if event["event"] == expected:
                        vm.kill()
                        code = vm.wait(timeout=10)
                        if code != -9:
                            raise RuntimeError(f"unexpected qemu exit {code}")
                        return {
                            "stop": expected,
                            "qemu_exit": code,
                            "wall_s": round(time.monotonic() - started, 3),
                            "events": events,
                            "systemd": manager,
                        }
                time.sleep(0.02)
            raise RuntimeError(f"VM failed to reach {expected} (exit={vm.poll()})")
        except Exception:
            print(serial.read_text(errors="replace")[-5000:], file=sys.stderr)
            raise
        finally:
            if vm.poll() is None:
                vm.kill()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("kernel", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--firmware", type=Path)
    parser.add_argument("--bios", type=Path)
    parser.add_argument("--packages", required=True, type=Path)
    args = parser.parse_args()
    if platform.system() != "Linux" or getattr(os, "geteuid", lambda: 0)() == 0 or args.output.exists():
        parser.error("Use Linux, an unprivileged account and a fresh output path")
    qemu = "qemu-system-x86_64"
    command = [
        qemu,
        "-no-user-config",
        "-nodefaults",
        "-display",
        "none",
        "-serial",
        "stdio",
        "-no-reboot",
        "-nic",
        "none",
        "-accel",
        "kvm",
        "-cpu",
        "host",
        "-m",
        "512M",
        "-smp",
        "2",
        "-kernel",
        str(args.kernel.resolve()),
        "-append",
        "root=/dev/vda rw console=ttyS0 quiet loglevel=3 systemd.show_status=no systemd.log_target=console",
        "-drive",
        "file=disk.img,if=virtio,format=raw,cache=none",
    ]
    if args.firmware:
        command.extend(["-L", str(args.firmware.resolve())])
    if args.bios:
        command.extend(["-bios", str(args.bios.resolve())])
    files = [HERE / name for name in ("image.sh", "guest.py", "run_vm.py")]
    runtime = sorted(
        p for mod in ("keepcore", "subfeed", "keep_extract", "integrated") for p in (HERE.parent / mod).glob("*.py")
    )
    proof = {
        "scope": "QEMU/KVM, disposable ext4, no NIC, no host mounts, no production data",
        "qemu": subprocess.check_output([qemu, "--version"], text=True).splitlines()[0],
        "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
        "sha256": {
            p.relative_to(HERE.parent).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files + runtime
        },
        "boots": [],
    }
    with tempfile.TemporaryDirectory(prefix="private-power-") as tmp:
        with zipfile.ZipFile(Path(tmp) / "runtime.zip", "x") as z:
            for path in runtime:
                z.writestr(zipfile.ZipInfo(path.relative_to(HERE.parent).as_posix()), path.read_bytes())
        subprocess.run(["bash", str(HERE / "image.sh"), str(args.packages.resolve())], cwd=tmp, check=True)
        checkpoints = ("save_committed_before_reflect", "before_title_commit", "verified")
        for checkpoint in checkpoints:
            proof["boots"].append(boot(command, Path(tmp), checkpoint))
    ids = {b["events"][-1]["boot"] for b in proof["boots"]}
    if len(ids) != len(checkpoints):
        raise RuntimeError("boot IDs must change")
    first, second, last = (b["events"] for b in proof["boots"])
    if (
        first[-1]["receipt"] != second[1]["receipt"]
        or first[-1]["pending"] != 1
        or second[1]["sha256"] != last[-1]["restored_sha256"]
        or not second[-1]["transaction"]
        or len({events[0]["program_sha256"] for events in (first, second, last)}) != 1
    ):
        raise RuntimeError("inconsistent restart evidence")
    proof["verified_cuts"] = 2
    proof["final_shutdown"] = "teardown only"
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(proof, out, ensure_ascii=False, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()
