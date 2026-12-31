"""Runs as an unprivileged guest inside the disposable image. The host kills only its own QEMU."""

import hashlib
import json
import os
import platform
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path("/work/vm")
KIT = Path("/work/runtime.zip")
COPY = Path("/work/copy")
SNAP = Path("/work/cut.okvm")
SHA = Path("/work/cut.sha256")
SCOPE = dict(owner="synthetic", instance="power", generation="first", private=True)
AT = 1800000000000


def report(event, **data):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    print("VMJSON " + json.dumps(dict(boot=boot, event=event, **data)), flush=True)


def hold(event, **data):
    report(event, **data)
    # The host stops the VM while this stack (including the open database) is still live.
    while True:
        time.sleep(3600)


def main():
    uid = getattr(os, "getuid", lambda: -1)()
    assert uid == 45000 and Path.cwd() == Path("/work")
    initial = not KIT.exists()
    original = Path("/opt/runtime.zip").read_bytes()
    sys.path[:0] = [str(KIT) if not initial else "/opt/runtime.zip", "/opt/packages"]
    from integrated import recovery
    from integrated.storage import open_vm
    from keepcore import db, sync
    from subfeed.transport import Reply
    from subfeed.worker import DAY

    if initial:
        db.write_private(KIT, original)
    assert KIT.read_bytes() == original
    with open_vm(ROOT, SCOPE, create=initial) as vm:
        modes = []
        for conn in (vm.authority, vm.feed):
            mode = [
                conn.execute("PRAGMA " + k).fetchone()[0] for k in ("journal_mode", "synchronous", "integrity_check")
            ]
            assert mode == ["delete", 3, "ok"] and not conn.execute("PRAGMA foreign_key_check").fetchone()
            modes.append(mode)
        report(
            "startup",
            uid=uid,
            sqlite=sqlite3.sqlite_version,
            python=sys.version.split()[0],
            kernel=platform.release(),
            databases=modes,
            directory_sync=os.name == "posix",
            program_sha256=hashlib.sha256(original).hexdigest(),
            marker=(ROOT / "READY").read_text(),
        )
        if initial:
            vm.submit(
                dict(
                    v=1,
                    stream="source",
                    intent_id="source",
                    action="subscribe",
                    kind="rss",
                    target="https://lake.example/feed",
                    observed_ms=AT,
                ),
                authorized=True,
            )
            data = b"""<rss version="2.0"><channel><title>Lake</title>
            <item><guid isPermaLink="false">lake-1</guid><title>Ice on the lake</title>
            <link>https://lake.example/Case?utm_source=feed#Figure</link>
            <description>The level of the lake is checked daily at noon.</description></item></channel></rss>"""
            result = vm.tick(lambda *_: Reply(200, {}, data), now=lambda: AT)
            assert result[0]["added"] == 1
            item = vm.deck("a", now=AT)["items"][0]["id"]
            slot = dict(v=1, batch_id="a", item_id=item, candidate_revision=1, observed_ms=AT + 1)
            vm.submit(dict(slot, stream="signal", intent_id="seen", action="exposure"))
            original_delivery = sync.deliver

            def interrupt(*args):
                receipt = original_delivery(*args)
                assert receipt["action"] == "save" and receipt["rev"] == 1
                hold(
                    "save_committed_before_reflect",
                    rev=receipt["rev"],
                    receipt=receipt["sha256"],
                    pending=vm.feed.execute("SELECT count(*) FROM intents WHERE result IS NULL").fetchone()[0],
                )

            sync.deliver = interrupt
            vm.submit(dict(slot, stream="promotion", intent_id="keep", action="save"))
            raise AssertionError("missing first cut")

        item = vm.read("library")["items"][0]["id"]
        before = vm.read("detail", id=item)
        if not SHA.exists():
            assert before["rev_seq"] == 1 and before["evidence_level"] == "L0"
            promoted = vm.resume()["keep"]
            assert promoted["reflection"] == "applied" and promoted["document"]["rev"] == 2
            assert vm.read("detail", id=item)["evidence_level"] == "L2"
            # The first exposure still hides the promoted item across the restart.
            eligible_at = AT + 1 + DAY
            assert not vm.deck("cooldown", now=eligible_at - 1)["items"]
            (card,) = vm.deck("b", now=eligible_at)["items"]
            assert card["saved"] and card["id"] == item and card["revision"] == 2
            vm.submit(
                dict(
                    v=1,
                    stream="signal",
                    batch_id="b",
                    item_id=item,
                    candidate_revision=2,
                    action="exposure",
                    observed_ms=eligible_at + 1,
                    intent_id="seen-b",
                )
            )
            like = vm.submit(
                dict(
                    v=1,
                    stream="core",
                    batch_id="b",
                    item_id=item,
                    base_rev=2,
                    base_event=vm.read("basis", id=item)["base_event"],
                    action="like",
                    value=None,
                    observed_ms=eligible_at + 2,
                    intent_id="like",
                )
            )
            assert like["reflection"] == "applied"
            cut = recovery.snapshot(vm, SNAP)
            db.write_private(SHA, cut["sha256"].encode())
            report("recovered", receipt=promoted["receipt"]["sha256"], cut=cut["cut"], sha256=cut["sha256"])
            deliver = sync.deliver

            def before_commit(*args):
                def trace(statement):
                    if statement == "COMMIT":
                        hold("before_title_commit", transaction=vm.authority.in_transaction, expected_rev=3)

                vm.authority.set_trace_callback(trace)
                return deliver(*args)

            sync.deliver = before_commit
            vm.submit(
                dict(
                    v=1,
                    stream="core",
                    item_id=item,
                    base_rev=3,
                    base_event=vm.read("basis", id=item)["base_event"],
                    action="title",
                    value="A revised title",
                    observed_ms=eligible_at + 3,
                    intent_id="edit",
                )
            )
            raise AssertionError("missing second cut")

        assert before["rev_seq"] == 3 and before["title"] == "Ice on the lake"
        assert vm.resume()["edit"]["receipt"]["rev"] == 4 and not vm.resume()
        assert vm.read("detail", id=item)["title"] == "A revised title"
        assert vm.read("profile")["behavior"]["counts"] == {"like": 1}
        assert vm.authority.execute("SELECT count(*) FROM inbox").fetchone()[0] == 4
        assert vm.feed.execute("SELECT count(*) FROM events").fetchone()[0] == 4
        assert vm.feed.execute("SELECT count(*) FROM intents WHERE result IS NULL").fetchone()[0] == 0
    sha = SHA.read_text()
    recovery.restore(SNAP, COPY, expected_sha256=sha)
    recovery.rebind(COPY, SCOPE, expected_sha256=sha)
    with open_vm(COPY, SCOPE) as other:
        assert other.read("detail", id=item)["rev_seq"] == 3
        assert recovery.snapshot(other, Path("/work/readback.okvm"))["sha256"] == sha
    hold(
        "verified",
        before_retry=before["rev_seq"],
        after_retry=4,
        pending=0,
        receipts=4,
        signals=4,
        restored_sha256=sha,
        restored_rev=3,
    )


if __name__ == "__main__":
    main()
