"""Opt-in WSL trial. Two disposable OS principals, real HTTPS, then restore on Windows."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from bundle import build

FEEDS = {
    "rss": "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "atom": "https://blog.rust-lang.org/feed.xml",
    "github-releases": "psf/requests",
    "youtube-channel": "UC_x5XG1OV2P6uZZ5FSM9Ttw",
}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def scheduled(home, uid):
    name = "keep-trial-" + uuid.uuid4().hex
    output = home.parent / (name + ".log")
    subprocess.run(
        [
            "systemd-run",
            "--quiet",
            "--unit",
            name,
            "--on-active=1s",
            "--timer-property=AccuracySec=1s",
            "--property=Type=oneshot",
            "--property=TimeoutStartSec=3min",
            "--property=NoNewPrivileges=yes",
            "--property=UMask=0077",
            f"--setenv=HOME={home}",
            f"--property=StandardOutput=file:{output}",
            "--property=StandardError=journal",
            "/usr/bin/setpriv",
            f"--reuid={uid}",
            f"--regid={uid}",
            "--clear-groups",
            str(home / ".omnikeep-cli/omnikeep"),
            "refill",
        ],
        check=True,
    )
    try:
        for _ in range(190):
            time.sleep(1)
            if (
                output.exists()
                and output.read_bytes().endswith(b"\n")
                and subprocess.run(["systemctl", "is-active", "--quiet", name]).returncode != 0
                and subprocess.check_output(["systemctl", "show", "-p", "ActiveState", "--value", name]).strip()
                == b"inactive"
            ):
                return json.loads(output.read_bytes())["attempts"]
            if subprocess.run(["systemctl", "is-failed", "--quiet", name]).returncode == 0:
                break
        raise RuntimeError("scheduled refill failed")
    finally:
        subprocess.run(["systemctl", "stop", name + ".timer", name + ".service"], capture_output=True)


def linux(root, wheels, out):
    # Only the WSL harness runs as root. Both installations use unprivileged UIDs.
    if sys.platform != "linux":
        raise RuntimeError("Linux required")
    import pwd

    check(os.getuid() == 0 and sys.platform == "linux", "run harness inside disposable WSL as root")
    root.chmod(0o711)
    package = root / "omnikeep.pyz"
    package.write_bytes(build())
    package.chmod(0o644)
    wheelhouse = root / "wheels"
    wheelhouse.mkdir(mode=0o755)
    wheelhouse.chmod(0o755)
    for wheel in wheels.glob("*.whl"):
        shutil.copyfile(wheel, wheelhouse / wheel.name).chmod(0o644)
    accounts = []
    first = {}
    report = {"sha256": hashlib.sha256(package.read_bytes()).hexdigest(), "blank": [], "targets": FEEDS}
    for index in range(2):
        uid = 200000 + uuid.uuid4().int % 100000000
        check(uid not in {u.pw_uid for u in pwd.getpwall()} and uid not in accounts, "occupied uid")
        accounts.append(uid)
        home = root / str(index)
        home.mkdir(mode=0o700)
        os.chown(home, uid, uid)

        def call(*args, data=b"", reject=False, owner=uid, cwd=home, install=False):
            command = (
                ["/usr/bin/python3", "-I", package, "install", "--wheels", wheelhouse]
                if install
                else [cwd / ".omnikeep-cli/omnikeep", *args]
            )
            p = subprocess.run(
                command,
                cwd=cwd,
                input=data,
                capture_output=True,
                user=owner,
                group=owner,
                extra_groups=[],
                env={"HOME": str(cwd), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
            if reject:
                check(p.returncode != 0, "expected refusal")
                return {}
            if p.returncode:
                raise RuntimeError(p.stderr.decode()[-1400:])
            return json.loads(p.stdout)

        check(call(install=True)["timer_enabled"] is False and not (home / ".omnikeep-vm").exists(), "not empty")
        check(call("init") == call("blank"), "initialization changed state")
        report["blank"].append(call("blank"))
        check(report["blank"][-1]["blank"], "not blank")
        # Keep this isolation probe link-only. Web capture is exercised separately
        # by capture_trial.py and must not race the cross-host snapshot comparison.
        payload = json.dumps({"request_id": "same-id", "url": f"http://example.org/{index}"}).encode()
        queued = ("receive", "--destination", call("status")["sync_generation"])
        saved = call(*queued, data=payload)
        replay = call(*queued, data=payload)
        check(saved.pop("capture")["state"] == "pending", "capture not queued")
        check(replay.pop("capture")["stage"] == "fetch", "unexpected capture stage")
        check(saved["wake_requested"] and replay == dict(saved, replayed=True), "retry mismatch")
        call(*queued, data=payload.replace(b".org", b".com"), reject=True)
        for _ in range(40):
            card = call("detail", saved["item_id"])
            if card["capture"]["state"] == "stopped":
                break
            time.sleep(0.25)
        check(card["url"] == f"http://example.org/{index}", "wrong readback")
        check(card["capture"]["reason"] == "network_policy" and not card["capture"]["requests"], "capture policy")
        if index == 0:
            first = saved
            for kind, target in FEEDS.items():
                call("subscribe", kind, target)
            dbfile = home / ".omnikeep-vm/feed/subscriptions.sqlite3"
            report["first"] = scheduled(home, uid)
            check(len(report["first"]) == len(FEEDS), "incomplete first pass")
            with closing(sqlite3.connect(dbfile)) as conn:
                # Only advance successful sources in this throwaway store, never undo a publisher backoff.
                with conn:
                    conn.execute("UPDATE sources SET due=0 WHERE status='ok'")
            report["accelerated_repeat"] = scheduled(home, uid)
            report["two_rounds_ok"] = (
                len(report["accelerated_repeat"]) == len(FEEDS)
                and all(row["status"] == "ok" and row["added"] > 0 for row in report["first"])
                and all(row["status"] in {"ok", "not_modified"} for row in report["accelerated_repeat"])
            )
            report["status"] = call("status")
            check(report["status"]["library"] == 1 and report["status"]["candidates"] > 0, "refill invariant")
            report["backup"] = call("backup", "outside.okvm")
        else:
            check(saved["item_id"] == first["item_id"] and saved["sha256"] != first["sha256"], "scope collision")
            check(not call("status")["sources"] and call("status")["library"] == 1, "unexpected data")
    for i, uid in enumerate(accounts):
        other = root / str(1 - i) / ".omnikeep-vm"
        for path in [other / "core/authority.sqlite3", other / "feed/subscriptions.sqlite3", other / "local.json"]:
            for mode in ("-r", "-w"):
                check(
                    subprocess.run(["/usr/bin/test", mode, path], user=uid, group=uid, extra_groups=[]).returncode == 1,
                    "cross-account access",
                )
    report["isolation"] = {"uids": 2, "denied": 12, "same_item_id": True, "distinct_receipts": True}
    check(package.read_bytes() == build(), "changed installer")
    out.mkdir(mode=0o700)
    for name in ("outside.okvm", ".omnikeep-vm/local.json"):
        shutil.copyfile(root / "0" / name, out / Path(name).name)
    (out / "trial.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
    check(report["two_rounds_ok"], "incomplete source verification, see trial.json")


def swipe_replay(target, root):
    """Use the restored publisher inventory. Keep article text and URLs out of the report."""
    from collections import Counter

    from integrated import cli, recovery
    from integrated.storage import open_vm
    from lab import on_card
    from subfeed import signals, worker

    scope = cli.bound(target)
    at = worker.clock()
    cut = root / "swiped.okvm"
    with open_vm(target, scope) as vm:
        destination = vm.destination
        deck = vm.deck("live", now=at)
        cards = deck["items"]
        ids = {card["id"] for card in cards}
        sources = Counter(card["source"] for card in cards)
        check(len(cards) == len(ids) >= 3 and max(sources.values()) <= 2, "insufficient or duplicate cards")
        check(all(c["why"] and not c["saved"] for c in cards), "unexpected card")
        check(not signals.metrics(vm.feed, at), "prefetch counted")
        for card in cards:
            exposure = on_card(f"seen-{card['position']}", card, "exposure", at)
            check(vm.submit(exposure, destination=destination)["status"] == "applied", "view")
        requests = [
            on_card(f"tap-{i}", card, action, at + i)
            for i, (card, action) in enumerate(zip(cards[:3], ("like", "like", "skip"), strict=True), 1)
        ]
        replies = [vm.submit(request, destination=destination) for request in requests]
        check(all(r["status"] == "applied" for r in replies), "swipe rejected")
        metrics = signals.metrics(vm.feed, at + 3)
        check(metrics["baseline"]["exposures"] == len(cards), "wrong exposures")
        check(metrics["baseline"]["like"] == 2 and metrics["baseline"]["skip"] == 1, "wrong feedback")
        check(vm.read("library")["total"] == 1, "implicit save")
        before = recovery.snapshot(vm, cut)

    second = root / "after-swipe"
    result = recovery.restore(cut, second, expected_sha256=before["sha256"], expected_scope=scope)
    check(not result["bound"], "restore enabled")
    recovery.rebind(second, scope, expected_sha256=before["sha256"])
    with open_vm(second, scope) as vm:
        check(vm.destination != destination, "reused swipe generation")
        try:
            vm.submit(requests[0], destination=destination)
        except ValueError as exc:
            check(str(exc) == "resync_required", "wrong swipe refusal")
        else:
            raise RuntimeError("old swipe destination accepted")
        check([vm.submit(request, destination=vm.destination) for request in requests] == replies, "different replay receipts")
        check(signals.metrics(vm.feed, at + 3) == metrics, "changed feedback counts")
        after = recovery.snapshot(vm, root / "after-swipe.okvm")
        check(after == before, "swipe replay changed snapshot")
        next_deck = vm.deck("next", now=at + 4)
        next_ids = {c["id"] for c in next_deck["items"]}
        check(next_deck["arm"] == "personal" and ids.isdisjoint(next_ids), "cooldown or personalization")
    return {
        "eligible": deck["eligible"],
        "cards": len(cards),
        "sources": len(sources),
        "max_per_source": max(sources.values()),
        "metrics": metrics,
        "before": before,
        "after_replay": after,
        "old_destination_refused": True,
        "next_arm": next_deck["arm"],
        "next_cards": len(next_ids),
        "repeats": len(ids & next_ids),
    }


def host(folder):
    from integrated.cli import parser, run

    check(sys.platform == "win32", "restore outside WSL on Windows")
    report = json.loads((folder / "trial.json").read_bytes())
    check(report["sha256"] == hashlib.sha256(build()).hexdigest(), "different runtime")
    before = report["backup"]
    sha = before["sha256"]
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "vm"

        def call(*args) -> dict[str, Any]:
            return run(target, parser().parse_args(args))

        result = call(
            "restore", str(folder / "outside.okvm"), "--identity", str(folder / "local.json"), "--sha256", sha
        )
        check(result["bound"] is False, "restore enabled")
        try:
            call("status")
        except ValueError as error:
            check(str(error) == "unbound", "wrong refusal")
        else:
            raise RuntimeError("premature access")
        call("activate", "--sha256", sha)
        status = call("status")
        check(status["sync_generation"] != report["status"]["sync_generation"], "reused generation")
        # A heartbeat describes a host process, never the portable snapshot.
        expected = dict(report["status"], sync_generation=status["sync_generation"])
        expected["capture"] = dict(expected["capture"], recent_heartbeat=False)
        check(
            status == expected and call("library")["items"][0]["url"] == "http://example.org/0",
            "wrong recovered state",
        )
        after = call("backup", str(Path(tmp) / "after.okvm"))
        check(before == after, "changed snapshot")
        report["windows_restore"] = {"blocked_until_activation": True, "readback": True, "after": after}
        if report["two_rounds_ok"]:
            report["swipe_replay"] = swipe_replay(target, Path(tmp))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    arg = argparse.ArgumentParser()
    arg.add_argument("folder", type=Path)
    arg.add_argument("--live-wsl-wheels", type=Path)
    options = arg.parse_args()
    if options.live_wsl_wheels:
        with tempfile.TemporaryDirectory(dir="/var/tmp") as temp:
            linux(Path(temp), options.live_wsl_wheels, options.folder)
    else:
        host(options.folder)
