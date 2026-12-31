"""Write immutable VM events before delivery. Subscription feedback follows authoritative readback."""

from keepcore import sync
from keepcore.db import decode, digest, encode, require
from subfeed import bridge
from subfeed.policy import key
from subfeed.store import transaction

from . import cards
from .storage import TERMINAL_REFLECTIONS

FEEDBACK = {"like", "skip", "dislike", "retract", "read", "finish", "starred"}


def event_id(intent_id, step="main"):
    return "vm:" + key(intent_id, step)


def _next_revision(parent, child):
    return parent["item_id"] == child["item_id"] and parent["base_rev"] + 1 == child["base_rev"]


def check_parent(db, i, destination):
    """Only a predecessor already pinned to this queue can stand in for a missing digest."""
    require("after_intent" in i and i["base_rev"] > 0, "resync_required")
    row = db.execute("SELECT original FROM intents WHERE id=?", (i["after_intent"],)).fetchone()
    require(row, "resync_required")
    parent = decode(row[0])
    require(
        parent.get("_destination") == destination and parent["stream"] == "core" and _next_revision(parent, i),
        "resync_required",
    )


def readback(vm, event, receipt):
    stored = vm.read("receipt", event_id=event["event_id"])
    require(stored["received"] and encode(stored["receipt"]) == encode(receipt), "receipt_mismatch")
    require(sync.matches(event, receipt), "receipt_mismatch")
    item = event["item_id"]
    if item == "@profile":
        rev = vm.read("profile")["rev"]
    elif item == "@discovery":
        rev = vm.read("job", job_id=receipt["job_id"])["rev"]
    else:
        actual = vm.read("detail", id=item)
        require(actual["id"] == item, "wrong_readback")
        rev = actual["rev_seq"]
    require(rev >= receipt["rev"], "stale_readback")


def _prepare(vm, i, step):
    db = vm.feed
    iid, item = i["intent_id"], i["item_id"]
    seq = db.execute("SELECT coalesce(max(seq),0)+1 FROM dispatch").fetchone()[0]
    eid = event_id(iid, step)
    if i["stream"] == "promotion":
        batch = i["batch_id"]
        doc = cards.candidate(db, batch, item, i["candidate_revision"])
        event = bridge.promotion(db, vm.scope, batch, item, event_id=eid, seq=seq, document=step == "document")
        if step == "document":
            event["after"] = event_id(iid)
        else:
            guid = db.execute("SELECT guid FROM entries WHERE id=?", (item,)).fetchone()[0]
            db.execute(
                "INSERT INTO provenance VALUES(?,?,?,?,?,?,?)",
                (iid, doc["source"], guid, doc["revision"], doc["url"], doc["obtained_at_ms"], doc["rights"]),
            )
    else:
        event = {k: i[k] for k in ("v", "item_id", "action", "value", "base_rev")}
        event.update(scope=vm.scope, event_id=eid, seq=seq)
        if "after_intent" in i:
            event["after"] = i["_after"]
        if "batch_id" in i:
            slot = cards.lookup(db, i["batch_id"], item)
            require(slot["saved"] and event["base_rev"] >= slot["revision"], "wrong_signal_stream")
    if i["_destination"] is not None:
        event["sync_generation"] = i["_destination"]
    if "base_event" in i:
        event["base_event"] = i["base_event"]
    elif event["base_rev"] and (i["stream"] == "vm" or i["stream"] == "promotion"):
        if proof := sync.base_event(vm.authority, item, event["base_rev"]):
            event["base_event"] = proof
    raw = sync.validate(event)
    db.execute("INSERT INTO dispatch(seq,intent,step,event) VALUES(?,?,?,?)", (seq, iid, step, raw))
    return event


def _reflect(vm, i, event, receipt):
    if "batch_id" not in i or event["action"] not in FEEDBACK | {"save"}:
        return None
    try:
        return bridge.reflect(
            vm.feed,
            vm.scope,
            i["batch_id"],
            event,
            receipt,
            matches=sync.matches,
            observed_ms=i["observed_ms"],
            target=i.get("target"),
        )
    except ValueError as exc:
        if str(exc) != "exposure_required" and str(exc) not in TERMINAL_REFLECTIONS:
            raise
        # Never manufacture an impression or change the batch/target to make a reflection fit.
        return str(exc)


def resume_reflection(vm, i, result):
    """The caller owns the feed transaction. Keep the applied receipt and any document result intact."""
    row = vm.feed.execute("SELECT * FROM dispatch WHERE intent=? AND step='main'", (i["intent_id"],)).fetchone()
    receipt = result["receipt"]
    require(row and row["receipt"] == encode(receipt) and receipt["status"] == "applied", "receipt_mismatch")
    event = decode(row["event"])
    readback(vm, event, receipt)
    reflection = row["reflection"]
    if reflection == "exposure_required":
        reflection = _reflect(vm, i, event, receipt)
        vm.feed.execute("UPDATE dispatch SET reflection=? WHERE seq=?", (reflection, row["seq"]))
    return {**result, "reflection": reflection}


def send(vm, i, step="main"):
    db = vm.feed
    with transaction(db):
        row = db.execute(
            "SELECT * FROM dispatch WHERE intent=? AND step=?",
            (i["intent_id"], step),
        ).fetchone()
        event = decode(row["event"]) if row else _prepare(vm, i, step)
    # A crash at either boundary is recoverable using the unchanged event, including its seq.
    existing = vm.read("receipt", event_id=event["event_id"])
    receipt = existing["receipt"]
    if not receipt:
        if row and i["stream"] == "promotion":
            cards.candidate(db, i["batch_id"], i["item_id"], i["candidate_revision"])
        if event.get("sync_generation") != vm.destination:
            # Only immutable work loaded from the private queue, including pre-generation v1 backups.
            require(event.get("sync_generation") == i["_destination"], "resync_required")
            receipt = sync._deliver(vm.authority, vm.scope, event, persisted=True)
        else:
            receipt = sync.deliver(vm.authority, vm.scope, event)
    if receipt["status"] == "applied":
        readback(vm, event, receipt)
    else:
        require(receipt["sha256"] == digest(encode(event).encode()), "receipt_mismatch")
    with transaction(db):
        reflection = None
        if receipt["status"] == "applied":
            reflection = row["reflection"] if row else None
            if reflection in (None, "exposure_required"):
                reflection = _reflect(vm, i, event, receipt)
        db.execute(
            "UPDATE dispatch SET receipt=?,reflection=? WHERE seq=?",
            (encode(receipt), reflection, event["seq"]),
        )
    return {"receipt": receipt, "reflection": reflection}


def _dependency(vm, child):
    """Find the closest applied predecessor and check every gap in the offline history."""
    blocked = {"status": "blocked_dependency"}
    current = child
    anchor = None
    needs_conflict = False
    while parent_id := current.get("after_intent"):
        row = vm.feed.execute("SELECT * FROM intents WHERE id=?", (parent_id,)).fetchone()
        if not row or not row["result"]:
            return {"status": "retry_dependency"} if current is child else blocked
        parent, result = decode(row["original"]), decode(row["result"])
        # A legacy out-of-order child cannot borrow a parent from a different installation.
        if "base_event" not in current and parent.get("_destination") != child["_destination"]:
            return blocked
        step = "document" if result.get("document", {}).get("status") == "applied" else "main"
        proof = result.get("document" if step == "document" else "receipt")
        if proof and (
            proof["status"] != result["status"]
            or proof["event_id"] != event_id(parent_id, step)
            or proof["item_id"] != child["item_id"]
            or encode(vm.read("receipt", event_id=proof["event_id"])["receipt"]) != encode(proof)
        ):
            return blocked
        implicit = "base_event" not in current and parent["stream"] == "core"
        # A legacy child may have arrived before its parent. A later merge can bring the
        # receipt up to an incorrect predicted revision, so check the original pair first.
        if implicit and not _next_revision(parent, current):
            return blocked
        if result["status"] == "blocked_dependency":
            # An edit dependent on the conflicting field may itself have been blocked.
            # Only pass it if the chain leads back to a verified, independent conflict.
            if not implicit or proof or not sync.independent(vm.authority, child, parent):
                return blocked
            needs_conflict = True
        elif result["status"] == "conflict":
            needs_conflict = False
            # A conflict can be local (an earlier merge hid a concurrent edit) or have a core receipt.
            if not implicit or not sync.independent(vm.authority, child, parent):
                return blocked
            if not proof and "conflict_rev" not in result:
                return blocked
            if "after_intent" not in parent:
                # No applied predecessor. Retain the proven original cut, never the current head.
                base = parent["base_rev"]
                if (
                    not proof
                    or not parent.get("base_event")
                    or parent["base_event"] != sync.base_event(vm.authority, child["item_id"], base)
                ):
                    return blocked
                if anchor is None:
                    anchor = {**child, "base_rev": base, "base_event": parent["base_event"]}
                    del anchor["after_intent"]
        elif result["status"] == "applied" and proof:
            if needs_conflict or ("base_event" in current and current["base_event"] != proof["sha256"]):
                return blocked
            if anchor is None:
                anchor = {**child, "_after": proof["event_id"], "base_rev": proof["rev"], "base_event": proof["sha256"]}
            if not implicit:
                return anchor if proof["rev"] == current["base_rev"] else blocked
            if child["action"] not in sync.MERGEABLE and (
                proof["rev"] != current["base_rev"] or "previous_rev" in proof
            ):
                return blocked
            # A skipped conflict and an unseen edit can cancel out numerically. Equal revisions
            # alone therefore cannot establish that an offline descendant saw the intervening edits.
            if "previous_rev" in proof:
                base, end = proof["base_rev"], proof["previous_rev"]
                if sync.competing_change(vm.authority, {**child, "base_rev": base}, end, merging=True):
                    return {"status": "conflict", "conflict_base": base, "conflict_rev": end}
        else:
            return blocked
        current = parent
    return blocked if needs_conflict or anchor is None else anchor


def apply(vm, i):
    if "after_intent" in i:
        i = _dependency(vm, i)
        if "status" in i:
            return i
    main = send(vm, i)
    status = main["receipt"]["status"]
    result = {"status": status, **main}
    if status == "applied" and i["stream"] == "promotion":
        try:
            result["document"] = send(vm, i, "document")["receipt"]
        except ValueError as exc:
            if str(exc) != "stale_candidate":
                raise
            # A valid L0 save remains valid even if the publisher revokes the evidence.
            result["document"] = {"status": "stale_candidate"}
    return result
