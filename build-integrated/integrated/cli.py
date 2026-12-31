"""Private local CLI. Only the OS account owns this store. No Space identity is accepted."""

import argparse
import base64
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from keep_extract import preview
from keepcore import backup, content, db
from keepcore.urls import canonical, clipboard_text, paste_spellings, pasted_url, social_platform
from subfeed import worker
from subfeed.transport import direct_https

from . import background, evidence, recovery
from .storage import SCOPE_FILE, bound, identity, local_scope, open_vm, private


def blank(vm):
    """Check all application tables, including hidden and pending records."""
    vm.check()
    for connection, tables, expected in (
        (vm.authority, backup.CATALOG, {"binding", "profile"}),
        (vm.feed, recovery.TABLES, {"identity", "adapter"}),
    ):
        names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if connection is vm.authority and "capture_resume" in names:
            db.require(not connection.execute("SELECT 1 FROM capture_resume").fetchone(), "not_blank")
            names.remove("capture_resume")
        if connection is vm.authority and "activation" in db.verify(connection, vm.scope, read_only=True).keys():
            db.require(not connection.execute("SELECT 1 FROM restored_queue").fetchone(), "not_blank")
            names.remove("restored_queue")
        db.require(names == set(tables), "unexpected_tables")
        for name in tables:
            count = connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            db.require(count == int(name in expected), "not_blank")
    profile = vm.read("profile")
    db.require(
        not profile["weights"]
        and not profile["behavior"]["counts"]
        and profile["rev"] == profile["edited_at_ms"] == 0
        and not vm.read("tags")["tags"]
        and vm.read("library", view="all")["total"] == 0
        and vm.read("state")["change_cursor"] == vm.read("state")["waiting"] == 0
        and vm.authority.execute("SELECT received FROM binding").fetchone()[0] == 0,
        "not_blank",
    )
    return {"blank": True, "tables": len(backup.CATALOG) + len(recovery.TABLES), "space_bound": False}


def initialize(folder):
    scope = {
        "owner": "local:" + uuid.uuid4().hex,
        "instance": uuid.uuid4().hex,
        "generation": "local-v1",
        "private": True,
    }
    with open_vm(folder, scope, create=True) as vm:
        blank(vm)
        db.write_private(folder / SCOPE_FILE, db.encode(scope).encode())
    with open_vm(folder, bound(folder)) as vm:
        return blank(vm)


def receive(vm, data, *, destination, defer=False, local_paste=False):
    vm.check(write=True)
    db.require(destination == vm.destination, "resync_required")
    spellings = ()
    if local_paste:
        db.fields(data, ("url",))
        spellings = paste_spellings(data["url"])
        request_ids = ["url:" + db.digest(url.encode()) for url in spellings]
    else:
        db.fields(data, ("request_id", "url"), ("title", "note"))
        request_ids = [db.ident(data["request_id"])]
    value = {"url": data["url"]}
    canonical(value["url"])
    for field, limit in (("title", 500), ("note", 100_000)):
        if field in data:
            value[field] = db.string(data[field], limit, empty=True)
    keys = [db.digest(request.encode()) for request in request_ids]
    key = keys[0]
    prior = None
    for candidate in keys:
        row = vm.feed.execute("SELECT original FROM intents WHERE id=?", ("receive:" + candidate,)).fetchone()
        if row:
            prior = db.decode(row[0])
            key = candidate
            # The receipt binds the first spelling verbatim. Never rewrite
            # a caller-supplied request or conceal a different payload.
            if spellings and pasted_url(prior["value"]["url"]) == spellings[0]:
                value["url"] = prior["value"]["url"]
            break
    if prior and prior["value"].get("source") == preview.SOURCE:
        value["source"] = preview.SOURCE
    elif not prior and local_paste and social_platform(urlsplit(value["url"]).hostname or "") != "web":
        value["source"] = preview.SOURCE
    iid = "receive:" + key
    intent = dict(
        v=1,
        stream="core",
        action="save",
        base_rev=0,
        intent_id=iid,
        item_id="link:" + key,
        observed_ms=prior["observed_ms"] if prior else db.now(),
        value=value,
    )
    result = vm.enqueue(intent, destination=destination) if defer else vm.submit(intent, destination=destination)
    if result["status"] == "queued":
        return result
    db.require(result["status"] == "applied", "save_failed")
    receipt = result["receipt"]
    stored = vm.read("receipt", event_id=receipt["event_id"])
    item = vm.read("detail", id=receipt["item_id"])
    deleted = item["lifecycle_status"] == "deleted"
    db.require(stored["receipt"] == receipt and (deleted or item.get("url") == value["url"]), "readback_failed")
    return {
        "status": "deleted" if deleted else "saved",
        "replayed": bool(prior),
        "current_rev": item["rev_seq"],
        "capture": item.get("capture"),
        **{k: receipt[k] for k in ("event_id", "item_id", "seq", "rev", "sha256")},
    }


def refill(folder, scope, fetch=direct_https, *, maximum=10):
    results = []
    limits = worker.Limits()

    def reserve(job, endpoint):
        with open_vm(folder, scope) as vm:
            vm.check(write=True)
            return worker.reserve_redirect(vm.feed, job, endpoint, worker.clock(), limits)

    for _ in range(maximum):
        with open_vm(folder, scope) as vm:
            vm.check(write=True)
            job = worker.claim(vm.feed, worker.clock(), limits)
            if not job:
                break
        # A slow publisher must not hold the cross-database lease. Commit only
        # after rechecking scope, request generation, permission and expiry.
        job, response = worker.fetch_with_redirect(job, fetch, reserve)
        with open_vm(folder, scope) as vm:
            vm.check(write=True)
            result = worker.finish_job(
                vm.feed, job, response, now=worker.clock, limits=limits, prepare=evidence.prepare_entry
            )
            results.append(result)
    return {"attempts": results}


def muse_pending(vm):
    """Offer only items with a finished local extract. No network, credentials or third-party AI."""
    vm.check(write=True)
    rows = vm.authority.execute("""SELECT c.item,c.ver FROM captures c JOIN items i ON i.id=c.item
          LEFT JOIN analyses a ON a.item=c.item AND a.ver=c.ver
          WHERE NOT i.deleted AND c.state='complete' AND c.local_summary IS NOT NULL
            AND c.grant_hash='' AND a.item IS NULL ORDER BY c.updated,c.item LIMIT 40""")
    return {"destination": vm.destination, "items": [dict(item_id=r[0], content_rev=r[1]) for r in rows]}


def muse_result(vm, data):
    """Local VM bridge. Keep model output out of user event history and edit revisions."""
    vm.check(write=True)
    db.fields(data, ("destination", "item_id", "analysis"))
    db.require(data["destination"] == vm.destination, "resync_required")
    item = db.ident(data["item_id"])
    with db.transaction(vm.authority):
        row = vm.authority.execute(
            """SELECT i.*,a.data AS prior FROM items i JOIN captures c
               ON c.item=i.id AND c.ver=i.content_rev LEFT JOIN analyses a ON a.item=i.id AND a.ver=c.ver
               WHERE i.id=? AND NOT i.deleted AND c.state='complete' AND c.local_summary IS NOT NULL
               AND c.grant_hash=''""",
            (item,),
        ).fetchone()
        db.require(row, "not_eligible")
        analysis = data["analysis"]
        if row["prior"]:
            db.require(db.encode(analysis) == row["prior"], "already_analyzed")
        else:
            content.analyze(vm.authority, row, analysis)
            db.changed(vm.authority, "item", item, row["rev"])
    return {"item_id": item, "content_rev": row["content_rev"], "replayed": bool(row["prior"])}


def run(folder, args, raw=b""):
    command = args.command
    if command == "init":
        return initialize(folder)
    if command == "inspect-backup":
        private(args.path)
        info = recovery.inspect_backup(args.path)
        local_scope(info["scope"])
        return {**info, "warning": "verify_source_before_trusting_embedded_identity"}
    if command == "restore":
        if args.identity is not None:
            scope = identity(args.identity)
        else:
            private(args.path)
            # The second read in restore must match both the inspected scope and the pinned cut.
            scope = local_scope(recovery.inspect_backup(args.path)["scope"])
            db.require(args.confirm_instance == scope["instance"], "wrong_restore_binding")
        return recovery.restore(args.path, folder, expected_sha256=args.sha256, expected_scope=scope)
    scope = bound(folder)
    if command == "space-call":
        from .space import call

        db.require(0 < len(raw) <= 1_048_576, "input_size")
        return call(folder, scope, db.decode(raw), granted=args.grant)
    if command == "activate":
        recovery.rebind(folder, scope, expected_sha256=args.sha256)
        return {"active": True, "space_bound": False}
    if command == "refill":
        return refill(folder, scope)
    if command == "capture-worker":
        return background.worker(folder)
    with open_vm(folder, scope) as vm:
        if command == "blank":
            return blank(vm)
        if command == "muse-pending":
            return muse_pending(vm)
        if command == "muse-result":
            db.require(0 < len(raw) <= 1_048_576, "input_size")
            return muse_result(vm, db.decode(raw))
        if command == "backup":
            return {
                **recovery.snapshot(vm, args.path),
                "restore_hint": (
                    "Keep local.json and sha256 separately. If lost, inspect-backup then restore --confirm-instance."
                ),
            }
        if command == "handoff":
            return recovery.handoff(vm, args.path)
        if command == "cancel-handoff":
            return recovery.cancel_handoff(vm, args.confirm_no_active_copy)
        if command == "pending":
            return vm.pending_page(after_row=args.after_row)
        if command == "failures":
            return vm.failures_page(after_row=args.after_row)
        if command == "ack-failure":
            return vm.acknowledge_failure(args.intent_id, confirm=args.confirm)
        if command == "recover":
            page = vm.recover(after_row=args.after_row)
            return {
                "results": {iid: result["status"] for iid, result in page["results"].items()},
                "next_row": page["next_row"],
                "pending": vm.pending(),
            }
        if command in {"receive", "save", "add"}:
            if command == "add" and args.url is not None:
                db.require(not raw, "ambiguous_input")
                raw = args.url.encode()
            db.require(0 < len(raw) <= 1_048_576, "input_size")
            if command == "receive":
                return receive(vm, db.decode(raw), destination=args.destination, defer=args.defer)
            # Pasted whitespace is not part of either the URL or its replay key.
            url = clipboard_text(raw.decode("utf-8"))
            return receive(vm, {"url": url}, destination=vm.destination, local_paste=True)
        if command == "subscribe":
            result = vm.submit(
                dict(
                    v=1,
                    stream="source",
                    action="subscribe",
                    intent_id=uuid.uuid4().hex,
                    observed_ms=db.now(),
                    kind=args.kind,
                    target=args.target,
                ),
                authorized=True,
                destination=vm.destination,
            )
            return result["state"]
        if command in {"pause", "resume"}:
            sid = args.source_id
            active = command == "resume"
            result = vm.submit(
                dict(
                    v=1,
                    stream="source",
                    action="set_active",
                    intent_id=uuid.uuid4().hex,
                    observed_ms=db.now(),
                    source_id=sid,
                    expected=not active,
                    active=active,
                    epoch=vm.epoch(sid),
                ),
                authorized=active,
                destination=vm.destination,
            )
            return result["state"]
        if command == "library":
            return vm.read("library", view="all", offset=args.offset)
        if command == "detail":
            return vm.read("detail", id=args.item)
        if command == "cover":
            card = vm.read("detail", id=args.item)
            db.require(card.get("cover"), "no_cover")
            raw = vm.authority.execute("SELECT cover FROM captures WHERE item=?", (args.item,)).fetchone()[0]
            db.require(db.digest(raw) == card["cover"]["sha256"], "blob_digest")
            return {**card["cover"], "mime": "image/jpeg", "base64": base64.b64encode(raw).decode("ascii")}
        db.require(command == "status")
        from . import capture

        jobs = capture.status(vm)
        jobs["recent_heartbeat"] = background.running(folder)
        jobs["background"] = "idle" if not jobs["pending"] else "running" if background.active(folder) else "inactive"
        return {
            **vm.read("state"),
            "capture": jobs,
            "library": vm.read("library", view="all")["total"],
            "sources": vm.sources(),
            "space_bound": False,
            "candidates": vm.feed.execute(
                "SELECT count(*) FROM entries e JOIN sources s ON e.source=s.id WHERE s.active=1"
            ).fetchone()[0],
        }


def parser():
    p = argparse.ArgumentParser(prog="omnikeep")
    commands = p.add_subparsers(dest="command", required=True)
    for name in ("init", "blank", "save", "status", "refill", "capture-worker", "muse-pending", "muse-result"):
        commands.add_parser(name)
    commands.add_parser("add").add_argument("url", nargs="?", help="URL (prefer stdin to avoid shell history)")
    commands.add_parser("space-call").add_argument(
        "--grant", action="store_true", help="trusted local approval for this one request only"
    )
    for name in ("detail", "cover"):
        commands.add_parser(name).add_argument("item")
    intake = commands.add_parser("receive")
    intake.add_argument("--destination", required=True)
    intake.add_argument("--defer", action="store_true")
    for name in ("pending", "recover", "failures"):
        commands.add_parser(name).add_argument("--after-row", type=int, default=0)
    ack = commands.add_parser("ack-failure")
    ack.add_argument("intent_id")
    ack.add_argument("--confirm", action="store_true")
    commands.add_parser("library").add_argument("--offset", type=int, default=0)
    sub = commands.add_parser("subscribe")
    sub.add_argument("kind", choices=("rss", "atom", "github-releases", "youtube-channel"))
    sub.add_argument("target")
    for name in ("pause", "resume"):
        commands.add_parser(name).add_argument("source_id")
    commands.add_parser("backup").add_argument("path", type=Path)
    commands.add_parser("inspect-backup", help="inspect a trusted private .okvm without restoring").add_argument(
        "path", type=Path
    )
    commands.add_parser("handoff", help="停用本機並備份，換機後本機僅供讀取與匯出").add_argument("path", type=Path)
    cancel = commands.add_parser("cancel-handoff", help="確認沒有已啟用的新機，取消換機並恢復本機寫入")
    cancel.add_argument("--confirm-no-active-copy", required=True, metavar="HANDOFF_ID")
    restore = commands.add_parser("restore")
    restore.add_argument("path", type=Path)
    binding = restore.add_mutually_exclusive_group(required=True)
    binding.add_argument("--identity", type=Path)
    binding.add_argument("--confirm-instance", help="disaster recovery only: trust this exact embedded instance ID")
    for cmd in (restore, commands.add_parser("activate")):
        cmd.add_argument("--sha256", required=True)
    return p


def main():
    os.umask(0o077)
    args = parser().parse_args()
    try:
        stdin = (
            args.command in {"save", "receive", "muse-result", "space-call"}
            or args.command == "add"
            and args.url is None
        )
        data = sys.stdin.buffer.read(1_048_577) if stdin else b""
        folder = Path.home() / ".omnikeep-vm"
        result = run(folder, args, data)
        if args.command in {"add", "save", "receive", "recover", "activate", "cancel-handoff"} and result.get(
            "status"
        ) not in {"queued", "deleted"}:
            result["wake_requested"] = background.wake(folder)
            if (
                not result["wake_requested"]
                and result.get("capture")
                and result["capture"]["state"] in {"pending", "retry", "running"}
            ):
                result["capture"]["message"] = "已儲存，背景未運行"
    except (ValueError, OSError, sqlite3.Error, LookupError, TypeError, RecursionError, OverflowError) as exc:
        error = str(exc) if isinstance(exc, db.Invalid) else type(exc).__name__
        print(db.encode({"error": error}), file=sys.stderr)
        return 1
    if args.command == "space-call":
        sys.stdout.buffer.write((db.encode(result) + "\n").encode())
    else:
        print(db.encode(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
