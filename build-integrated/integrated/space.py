"""Private V5 data boundary. Identity, destination and grants come from the trusted caller."""

from typing import Any

from keepcore import db
from keepcore.db import fields, ident, number, require

from . import cards, dispatch
from .storage import FAILED, TERMINAL_REFLECTIONS

# Explicit projections. A new VM field (e.g. capture provenance) must not leak to a cached card.
LIBRARY = (
    "id rev_seq url canonical_url title kind author published cover summary analysis_status tags saved starred "
    "archived read finished read_progress_pct source created evidence_level content_rev lifecycle_status"
).split()
DETAIL = LIBRARY + "base_event content analysis note feedback cooldown_until_ms evidence conflicts attachments".split()
TOMBSTONE = "id rev_seq lifecycle_status".split()
CARD = (
    "url title kind author tags saved source sources revision quality lane score why id position batch_id cover summary "
    "published created starred archived read analysis_status"
).split()
OUTPUTS = {"share", "download", "attachment"}
QUERIES = {"library", "tags", "detail", "job", "profile", "state", "sources", "changes", "excerpt", "basis"}
FLAGS = {
    "star": ("starred", True),
    "unstar": ("starred", False),
    "archive": ("archived", True),
    "unarchive": ("archived", False),
}
SWIPES = {"swipe_like": "like", "swipe_skip": "skip", "swipe_dislike": "dislike", "swipe_reset": "retract"}
EDITS = {"title", "note", "tag_add", "tag_remove", "resolve_note", "progress", "finish", "delete", "restore"}
SIGNALS = {"read", "like", "skip", "dislike", "retract"}


def pick(data, keys):
    return {key: data[key] for key in keys}


def project(data, *, detail=False):
    if data["lifecycle_status"] == "deleted":
        return pick(data, TOMBSTONE)
    return pick(data, DETAIL if detail else LIBRARY)


def project_deck(vm, plan):
    # Edit digests stay beside the deck. They are never displayed or inferred later from a fresher revision.
    basis = {}
    items = []
    for slot in plan["items"]:
        card = pick(slot, CARD)
        if card["saved"]:
            proof = vm.read("basis", id=card["id"])
            require(proof["base_rev"] == card["revision"], "snapshot_changed")
            basis[card["id"]] = proof
        items.append(card)
    return {"deck": {**pick(plan, ("batch_id", "arm", "profile_rev", "eligible")), "items": items}, "basis": basis}


def query(vm, op, item, p):
    if op in ("detail", "basis"):
        fields(p, ())
        if op == "basis":
            return {"basis": vm.read("basis", id=item)}
        return {"detail": project(vm.read("detail", id=ident(item)), detail=True)}
    if op == "excerpt":
        fields(p, ("batch_id", "revision"))
        return {"excerpt": vm.excerpt(p["batch_id"], ident(item), p["revision"])}
    require(item is None, "unexpected_item")
    if op == "sources":
        fields(p, ())
        return {"sources": [{**s, "epoch": vm.epoch(s["source_id"])} for s in vm.sources()]}
    data = vm.read(op, **p)
    if op == "library":
        data["items"] = [project(card) for card in data["items"]]
    if op == "profile":
        data["base_event"] = vm.read("basis", id="@profile")["base_event"]
    if op == "changes":
        for change in data["changes"]:
            if change["entity"] == "item":
                change["current"] = project(change["current"])
    return {op: data}


def intent_id(destination, operation_id):
    # Integer and string IDs are distinct. No maximum cursor or contiguous queue is assumed.
    if isinstance(operation_id, str):
        ident(operation_id)
    else:
        number(operation_id)
    return "space:" + db.digest(db.encode([destination, operation_id]).encode())


def parse(request, destination):
    fields(request, ("op", "id", "createdAtMs", "itemId", "payload", "destination"))
    require(request["destination"] == destination, "resync_required")
    iid = intent_id(destination, request["id"])
    op = ident(request["op"])
    number(request["createdAtMs"])
    payload = request["payload"]
    if isinstance(payload, str):
        payload = db.decode(payload)
    require(isinstance(payload, dict), "invalid_payload")
    return op, request["itemId"], payload, iid


def edit_basis(destination, p):
    result: dict = {"base_rev": number(p["base_rev"])}
    if "base_event" in p:
        result["base_event"] = ident(p["base_event"])
    if "after" in p:
        result["after_intent"] = intent_id(destination, p["after"])
    return result


def intent(request, op, item, p, iid):
    common = dict(v=1, intent_id=iid, observed_ms=request["createdAtMs"])
    destination = request["destination"]
    if op in ("subscribe", "pause", "resume"):
        require(item is None, "unexpected_item")
        if op == "subscribe":
            fields(p, ("kind", "target"))
            return dict(common, stream="source", action="subscribe", **p)
        fields(p, ("source_id", "epoch"))
        return dict(common, stream="source", action="set_active", expected=op == "pause", active=op == "resume", **p)
    if op == "discovery_request":
        require(item is None, "unexpected_item")
        if "kind" in p:
            fields(p, ("kind", "value"))
            require(p["kind"] == "platform", "invalid_discovery")
            p = {"platform": p["value"]}
        fields(p, ("platform",))
        return dict(
            common, stream="core", item_id="@discovery", action=op, base_rev=0, value={"platform": ident(p["platform"])}
        )
    if op in ("profile_patch", "profile_replace", "themes_update"):
        require(item is None, "unexpected_item")
        fields(p, ("value", "base_rev"), ("base_event", "after"))
        value = p["value"]
        if op == "profile_replace" and isinstance(value, dict):
            # A profile exported by this adapter carries its own editor digest, not the destination's.
            value = {k: v for k, v in value.items() if k != "base_event"}
        return dict(
            common,
            stream="core",
            item_id="@profile",
            value=value,
            action="profile_patch" if op == "themes_update" else op,
            **edit_basis(destination, p),
        )
    if op in ("save_link", "save_note"):
        fields(
            p,
            ("url",) if op == "save_link" else ("note",),
            ("title", "note", "kind") if op == "save_link" else ("title",),
        )
        if op == "save_link":
            db.string(p["url"], 8192)
        return dict(common, stream="core", item_id=ident(item), action="save", base_rev=0, value=p)

    action = SWIPES.get(op, op)
    if op in ("exposure", "promote") or action in SIGNALS and "candidate_revision" in p:
        fields(p, ("batch_id", "candidate_revision", *(("target",) if action == "retract" else ())))
        return dict(
            common,
            stream="promotion" if op == "promote" else "signal",
            item_id=ident(item),
            action="save" if op == "promote" else action,
            **p,
        )

    require(op in FLAGS or action in EDITS | SIGNALS, "unsupported_op")
    if op in FLAGS:
        action, value = FLAGS[op]
    elif action in ("finish", "delete", "restore", "read", "like", "dislike", "skip"):
        value = None
    else:
        require("value" in p, "missing_value")
        value = p["value"]
    optional = ["base_event", "after"]
    if action in dispatch.FEEDBACK:
        optional.append("batch_id")
    if op == "unstar":
        optional.append("target")
    if value is not None and op not in FLAGS:
        optional.append("value")
    fields(p, ("base_rev",), optional)
    number(p["base_rev"], 1)
    return dict(
        common,
        stream="core",
        item_id=ident(item),
        action=action,
        value=value,
        **edit_basis(destination, p),
        **{k: p[k] for k in ("batch_id", "target") if k in p},
    )


def write(vm, request, command, *, granted):
    iid = command["intent_id"]
    result = vm.submit(command, destination=request["destination"], authorized=granted)
    if result.get("reflection") == "exposure_required":
        # An earlier attempt committed before its impression arrived. Retry just this reflection.
        from subfeed.store import transaction

        with transaction(vm.feed):
            result = dispatch.resume_reflection(vm, command, result)
            vm.feed.execute("UPDATE intents SET result=? WHERE id=?", (db.encode(result), iid))
    status = result["status"]
    out = {"status": status, "intent_id": iid}
    if result.get("reflection") == "exposure_required":
        return {**out, "status": "pending_reflection"}
    if status not in ("applied", "duplicate") or result.get("reflection") in TERMINAL_REFLECTIONS:
        # Only the matching, explicitly reviewed failure may leave the Space queue as unsuccessful.
        failed = vm.feed.execute(f"SELECT result FROM intents WHERE id=? AND {FAILED}", (iid,)).fetchone()
        out["acknowledged"] = bool(failed and db.decode(failed["result"]).get("_acknowledged") is True)
        if result.get("reflection") in TERMINAL_REFLECTIONS:
            return {**out, "status": "refused", "reason": result["reflection"]}
        return {**out, "reason": result.get("reason", result.get("receipt", {}).get("reason"))}
    if command["stream"] == "source":
        return {**out, **query(vm, "sources", None, {}), **({"source": result["source"]} if "source" in result else {})}
    if command["stream"] == "signal":
        event = vm.feed.execute("SELECT batch,item,action FROM events WHERE id=?", (result["event_id"],)).fetchone()
        require(
            event and tuple(event) == (command["batch_id"], command["item_id"], command["action"]), "signal_mismatch"
        )
        return {**out, "event_id": result["event_id"]}

    receipt = result["receipt"]
    row = vm.feed.execute("SELECT event FROM dispatch WHERE intent=? AND step='main'", (iid,)).fetchone()
    require(row and receipt["event_id"] == dispatch.event_id(iid), "receipt_mismatch")
    dispatch.readback(vm, db.decode(row[0]), receipt)
    out["receipt"] = {
        k: receipt[k]
        for k in (
            "event_id",
            "item_id",
            "action",
            "rev",
            "base_rev",
            "sha256",
            "previous_rev",
            "signal_id",
            "withdrawn",
            "job_id",
            "job_status",
        )
        if k in receipt
    }
    item = command["item_id"]
    if item == "@discovery":
        job, plan = cards.discover(vm, receipt["job_id"])
        return {**out, "job": job, **project_deck(vm, plan)}
    if item == "@profile":
        return {**out, **query(vm, "profile", None, {})}
    out["current"] = project(vm.read("detail", id=item))
    out["basis"] = vm.read("basis", id=item)
    return out


def deck_options(p):
    fields(p, (), ("limit", "platform", "omit"))
    number(p.get("limit", 10), 1, 100)
    if p.get("platform") is not None:
        ident(p["platform"])
    omit = p.get("omit", [])
    require(isinstance(omit, list) and len(omit) <= 500 and all(ident(x) for x in omit), "invalid_omit")


def execute(vm, request, *, granted=False, attempts=None) -> dict[str, Any]:
    op, item, p, iid = parse(request, vm.destination)
    if op in QUERIES:
        return query(vm, op, item, p)
    if op in ("deck", "tick"):
        require(item is None, "unexpected_item")
        deck_options(p)
        extra = {}
        if op == "tick":
            require(granted is True and attempts is not None, "refill_permission_required")
            extra = {"tick": attempts, **query(vm, "sources", None, {})}
        return {**extra, **project_deck(vm, vm.deck(iid, now=db.now(), **p))}
    if op in OUTPUTS:
        fields(p, ("name",) if op == "attachment" else ())
        return {op: vm.output(op, authorized=granted, id=ident(item), **p)}
    if op in ("failures_page", "acknowledge_failure", "receive"):
        require(granted is True and item is None, "explicit_permission_required")
        if op == "failures_page":
            fields(p, (), ("after_row",))
            return {"failures": vm.failures_page(**p)}
        if op == "acknowledge_failure":
            fields(p, ("intent_id", "confirm"))
            return {"ack_failure": vm.acknowledge_failure(**p)}
        from .cli import receive

        fields(p, ("url",), ("note", "title"))
        return {"received": receive(vm, {**p, "request_id": iid}, destination=request["destination"])}
    if op in ("subscribe", "resume", "profile_replace"):
        require(granted is True, "explicit_permission_required")
    return write(vm, request, intent(request, op, item, p, iid), granted=granted)


def call(folder, scope, request, *, granted=False, fetch=None) -> dict[str, Any]:
    """Only invoked locally, over stdin or in-process. A payload cannot set the trusted grant."""
    from .cli import refill
    from .storage import open_vm

    attempts = None
    if isinstance(request, dict) and request.get("op") == "tick":
        with open_vm(folder, scope) as vm:
            _, item, p, iid = parse(request, vm.destination)
            require(granted is True and item is None, "refill_permission_required")
            deck_options(p)
            vm.check(write=True)
            if vm.feed.execute("SELECT 1 FROM plans WHERE batch=?", (iid,)).fetchone():
                data = execute(vm, request, granted=granted, attempts=[])
                return {**pick(request, ("id", "op", "itemId", "destination", "createdAtMs")), "data": data}
        # Use fix26's budget, leases and permission recheck. No VM lease over publisher I/O.
        attempts = refill(folder, scope, **({"fetch": fetch} if fetch else {}))["attempts"]
    with open_vm(folder, scope) as vm:
        output = execute(vm, request, granted=granted, attempts=attempts)
        return {**pick(request, ("id", "op", "itemId", "destination", "createdAtMs")), "data": output}
