"""One private stream per installation. Intent, mutation, outbox and immutable result commit together."""

from . import content, profile
from .db import (
    Invalid,
    changed,
    decode,
    digest,
    encode,
    fields,
    ident,
    now,
    number,
    require,
    scope_key,
    string,
    sync_generation,
    transaction,
    verify,
)

PROFILE = {"profile_patch", "profile_replace"}
FEEDBACK = {"starred", "like", "dislike", "skip", "finish", "retract"}
ITEM = FEEDBACK | {
    "save",
    "archived",
    "tag_add",
    "tag_remove",
    "note",
    "resolve_note",
    "title",
    "delete",
    "restore",
    "read",
    "progress",
    "document",
    "analysis",
    "attachment",
    "confirm_alias",
}

# Only an edit with a verified, non-zero basis may cross an unrelated item revision.
# Lifecycle changes, destructive commands and VM evidence retain exact revision checks.
MERGEABLE = FEEDBACK | {"archived", "tag_add", "tag_remove", "note", "resolve_note", "title", "read", "progress"}
TAGS = {"tag_add", "tag_remove"}


def _writes(db, action, value):
    if action in TAGS:
        # Old conflict rows can contain values that never went through _apply_item.
        return {("tag", value if isinstance(value, str) else None)}
    if action == "resolve_note":
        return {"note"}
    if action == "finish":
        return {"finish", "read", "progress"}
    if action == "retract" and isinstance(value, str):
        row = db.execute("SELECT kind FROM signals WHERE event_id=?", (value,)).fetchone()
        return {row[0] if row else "retract"}
    return {action}


def independent(db, left, right):
    return (
        left["action"] in MERGEABLE
        and right["action"] in MERGEABLE
        and _writes(db, left["action"], left["value"]).isdisjoint(_writes(db, right["action"], right["value"]))
    )


def _converges(action, value, prior, previous):
    # Resolution and withdrawal consume specific records and must still check their preconditions.
    if action in {"read", "finish", "progress"} and prior in {"read", "finish", "progress"}:
        return True
    if action == "note" and prior == "resolve_note":
        return value == previous["note"]
    return action == prior and action not in {"resolve_note", "retract"} and encode(value) == encode(previous)


def competing_change(db, event, rev, *, merging=False):
    """Read applied edits at the conflict cut, never a later value or just the latest item revision."""
    action, item, base = event["action"], event["item_id"], event.get("base_rev", 0)
    fields_written = _writes(db, action, event.get("value"))
    # VM evidence does not write user fields. Keep large documents and private
    # attachments out of both the history scan and the draft response.
    rows = db.execute(
        """SELECT json_extract(receipt,'$.rev') AS rev, json_extract(receipt,'$.action') AS action, original
           FROM inbox WHERE json_extract(receipt,'$.item_id')=? AND json_extract(receipt,'$.status')='applied'
           AND json_extract(receipt,'$.rev')>? AND json_extract(receipt,'$.rev')<=?
           AND json_extract(receipt,'$.action') NOT IN ('document','analysis','attachment','confirm_alias')
           ORDER BY json_extract(receipt,'$.rev') DESC""",
        (item, base, rev),
    )
    converged = False
    for row in rows:
        prior = row["action"]
        value = decode(row["original"])["value"]
        if action in MERGEABLE and prior in MERGEABLE:
            if converged or fields_written.isdisjoint(_writes(db, prior, value)):
                continue
            if merging and _converges(action, event["value"], prior, value):
                # Only the latest overlapping write matters, but never cross a delete/restore.
                converged = True
                continue
        return {"action": prior, "value": value, "rev": row["rev"]}
    return None


def validate(event):
    fields(
        event,
        ("v", "scope", "event_id", "seq", "item_id", "action", "base_rev", "value"),
        ("after", "sync_generation", "base_event"),
    )
    for key in ("sync_generation", "base_event"):
        if key in event:
            ident(event[key])
    number(event["v"], 1, 1)
    scope_key(event["scope"])
    ident(event["event_id"])
    number(event["seq"], 1)
    number(event["base_rev"], 0, 2**53 - 2)
    ident(event["action"])
    if event["item_id"] not in ("@profile", "@discovery"):
        ident(event["item_id"])
    if "after" in event:
        require(ident(event["after"]) != event["event_id"], "self_dependency")
    raw = encode(event)
    require(len(raw.encode("utf-8")) <= 2_097_152, "event_size")
    return raw


def _apply_item(db, row, event):
    item, action, value = (event[k] for k in ("item_id", "action", "value"))
    extra = {}
    if action == "save":
        require(row is None, "already_exists")
        content.save(db, item, value)
        changed(db, "item", item, 1)
        return extra
    require(row, "missing_item")
    if action in ("starred", "archived"):
        require(type(value) is bool)
        db.execute(f"UPDATE items SET {action}=? WHERE id=?", (value, item))
    elif action in ("note", "title", "resolve_note"):
        if action == "resolve_note":
            fields(value, ("conflict", "note"))
            target = ident(value["conflict"])
            n = db.execute(
                "UPDATE conflicts SET resolved_by=? WHERE event_id=? AND item=? AND resolved_by IS NULL",
                (event["event_id"], target, item),
            )
            require(n.rowcount == 1, "missing_conflict")
            value = value["note"]
        if action == "title":
            db.execute("UPDATE items SET manual=? WHERE id=?", (string(value, 500, empty=True), item))
        else:
            db.execute("UPDATE items SET note=? WHERE id=?", (string(value, 100_000, empty=True), item))
    elif action in ("delete", "restore", "read", "finish", "like", "dislike", "skip"):
        require(value is None)
        if action in ("delete", "restore"):
            require(bool(row["deleted"]) == (action == "restore"), "lifecycle")
            db.execute("UPDATE items SET deleted=? WHERE id=?", (action == "delete", item))
            if action == "delete":
                db.execute(
                    """UPDATE captures SET state='stopped',reason='deleted',lease=lease+1,
                       updated=? WHERE item=? AND state IN ('pending','running','retry')""",
                    (now(), item),
                )
            else:
                db.execute(
                    """UPDATE captures SET state='pending',reason='',due=0,updated=?
                       WHERE item=? AND reason='deleted'""",
                    (now(), item),
                )
        elif action == "read":
            db.execute("UPDATE items SET is_read=1 WHERE id=?", (item,))
        elif action == "finish":
            db.execute("UPDATE items SET is_read=1,finished=1,progress=100 WHERE id=?", (item,))
    elif action == "progress":
        # A current, explicit edit still cannot move backwards. A queued edit may not
        # have observed the higher progress that arrived before its predecessor.
        concurrent = event["base_rev"] < row["rev"] or "after" in event
        progress = number(value, 0 if concurrent else row["progress"], 100)
        db.execute("UPDATE items SET progress=? WHERE id=?", (max(row["progress"], progress), item))
    elif action in ("tag_add", "tag_remove"):
        sql = (
            "INSERT OR IGNORE INTO tags VALUES(?,?)"
            if action == "tag_add"
            else "DELETE FROM tags WHERE item=? AND tag=?"
        )
        db.execute(sql, (item, string(value, 80)))
    elif action == "document":
        content.enrich(db, row, value)
    elif action == "analysis":
        content.analyze(db, row, value)
    elif action == "attachment":
        content.attach(db, item, value)
    elif action == "confirm_alias":
        fields(value, ("platform", "kind", "external_id"))
        alias = tuple(ident(value[k]) for k in ("platform", "kind", "external_id"))
        require(
            not db.execute("SELECT 1 FROM aliases WHERE platform=? AND kind=? AND external_id=?", alias).fetchone(),
            "ambiguous_alias",
        )
        db.execute("INSERT INTO aliases VALUES(?,?,?,?)", (*alias, item))
    else:
        require(action == "retract", "unsupported")
    if action in FEEDBACK:
        extra = profile.feedback(db, event)
    db.execute("UPDATE items SET rev=rev+1, updated=? WHERE id=?", (now(), item))
    changed(db, "item", item, row["rev"] + 1)
    return extra


def _mutate(db, event):
    item, action, base, value = (event[k] for k in ("item_id", "action", "base_rev", "value"))
    if "after" in event:
        parent = db.execute("SELECT * FROM inbox WHERE event_id=?", (event["after"],)).fetchone()
        if not parent or parent["receipt"] is None:
            return {"status": "retry_dependency"}
        result = decode(parent["receipt"])
        if (
            parent["seq"] >= event["seq"]
            or result["item_id"] != item
            or result["status"] != "applied"
            or result["rev"] != base
        ):
            return {"status": "blocked_dependency"}
    if action == "discovery_request":
        require(item == "@discovery" and base == 0, "wrong_target")
        fields(value, ("platform",))
        platform = ident(value["platform"])
        job = event["event_id"]
        db.execute("INSERT INTO jobs VALUES(?,?,'pending',1,0,NULL)", (job, platform))
        changed(db, "job", job, 1)
        return {"status": "applied", "rev": 1, "job_id": job, "job_status": "pending"}
    if action in PROFILE:
        require(item == "@profile", "wrong_target")
        rev = db.execute("SELECT rev FROM profile").fetchone()[0]
        if rev != base:
            return {"status": "conflict", "rev": rev}
        profile.edit_profile(db, event)
        return {"status": "applied", "rev": rev + 1}
    require(action in ITEM, "unsupported")
    ident(item)
    row = db.execute("SELECT * FROM items WHERE id=?", (item,)).fetchone()
    rev = row["rev"] if row else 0
    if row and row["deleted"] and action != "restore":
        return {"status": "tombstone", "rev": rev}
    merged = (
        0 < base < rev
        and "base_event" in event
        and action in MERGEABLE
        and competing_change(db, event, rev, merging=True) is None
    )
    if rev != base and not merged:
        if action == "note" and row:
            db.execute(
                "INSERT INTO conflicts VALUES(?,?,?,?,?,NULL)",
                (event["event_id"], item, rev, row["note"], string(value, 100_000, empty=True)),
            )
            changed(db, "item", item, rev)
        return {"status": "conflict", "rev": rev}
    extra = _apply_item(db, row, event)
    # Keep the client's immutable event and digest. Record the actual predecessor separately.
    return {"status": "applied", "rev": rev + 1, **extra, **({"previous_rev": rev} if merged else {})}


def base_event(db, item, rev):
    """Digest of the applied event, including its content even if two branches reused the same ID."""
    row = db.execute(
        """SELECT json_extract(receipt,'$.sha256') FROM inbox
           WHERE json_extract(receipt,'$.item_id')=? AND json_extract(receipt,'$.rev')=?
           AND json_extract(receipt,'$.status')='applied' LIMIT 1""",
        (item, rev),
    ).fetchone()
    return row[0] if row else None


def deliver(db, scope, event):
    """The caller supplies independently verified local scope. Never trust a payload as identity."""
    return _deliver(db, scope, event, persisted=False)


def _deliver(db, scope, event, *, persisted):
    raw = validate(event)
    eid, seq = event["event_id"], event["seq"]
    with transaction(db):
        binding = verify(db, scope)
        require(event["scope"] == scope and encode(event["scope"]) == binding["scope"], "scope_mismatch")
        if not persisted and "sync_generation" in event:
            require(event["sync_generation"] == sync_generation(binding), "resync_required")
        prior = db.execute("SELECT original,receipt FROM inbox WHERE event_id=?", (eid,)).fetchone()
        if prior:
            require(prior[0] == raw, "event_collision")
            if prior[1] is not None:
                return decode(prior[1])
        # Only the local recovery path may finish immutable work already present at the verified cut.
        if not persisted and "activation" in binding.keys():
            require("sync_generation" in event, "resync_required")
            if event["base_rev"]:
                require("base_event" in event, "resync_required")
        if "base_event" in event:
            require(event["base_event"] == base_event(db, event["item_id"], event["base_rev"]), "resync_required")
        if not prior:
            require(not db.execute("SELECT 1 FROM inbox WHERE seq=?", (seq,)).fetchone(), "seq_collision")
            db.execute("INSERT INTO inbox VALUES(?,?,?,?,?,NULL)", (eid, seq, raw, now(), event.get("after")))
            if binding["contiguous"]:
                cursor = binding["received"]
                while db.execute("SELECT 1 FROM inbox WHERE seq=?", (cursor + 1,)).fetchone():
                    cursor += 1
                db.execute("UPDATE binding SET received=?", (cursor,))
        db.execute("SAVEPOINT mutation")
        try:
            outcome = _mutate(db, event)
        except Invalid as exc:
            db.execute("ROLLBACK TO mutation")
            outcome = {"status": "rejected", "reason": str(exc)}
        db.execute("RELEASE mutation")
        receipt = {k: event[k] for k in ("v", "scope", "event_id", "seq", "item_id", "action", "base_rev")}
        receipt.update(sha256=digest(raw.encode()), **outcome)
        if outcome["status"] != "retry_dependency":
            db.execute("UPDATE inbox SET receipt=? WHERE event_id=?", (encode(receipt), eid))
        return receipt


def batch(db, scope, events):
    require(isinstance(events, list) and 1 <= len(events) <= 100, "batch_size")
    results = []
    for index, event in enumerate(events):
        try:
            results.append(deliver(db, scope, event))
        except Invalid as exc:
            # No receipt or acknowledgement for malformed, misbound or colliding envelopes.
            results.append({"index": index, "status": "refused", "reason": str(exc)})
    return {"results": results}


def resume(db, scope, limit=100):
    """Retry ready persisted dependencies after restart. Missing parents cannot starve other items."""
    with transaction(db, write=False):
        verify(db, scope)
        rows = db.execute(
            """SELECT child.original FROM inbox child JOIN inbox parent ON parent.event_id=child.after_id
             WHERE child.receipt IS NULL AND parent.receipt IS NOT NULL ORDER BY child.seq LIMIT ?""",
            (number(limit, 1, 100),),
        ).fetchall()
    return {"results": [_deliver(db, scope, decode(row[0]), persisted=True) for row in rows]}


def matches(event, receipt):
    """Check a VM success against one outbox entry, independent of batch ordering."""
    raw = validate(event)
    if not isinstance(receipt, dict):
        return False
    previous = event["base_rev"]
    if "previous_rev" in receipt:
        previous = receipt["previous_rev"]
        if not (
            type(previous) is int
            and 0 < event["base_rev"] < previous < 2**53 - 1
            and "base_event" in event
            and event["action"] in MERGEABLE
        ):
            return False
    return (
        receipt.get("status") == "applied"
        and receipt.get("sha256") == digest(raw.encode())
        and encode(receipt.get("rev")) == encode(previous + 1)
        and all(
            encode(receipt.get(k)) == encode(event[k])
            for k in ("v", "scope", "event_id", "seq", "item_id", "action", "base_rev")
        )
    )


def claim(db, scope, job_id):
    """Lease for a local, library-only discovery worker. Revision fences late completions."""
    with transaction(db):
        verify(db, scope)
        at = now()
        row = db.execute("SELECT * FROM jobs WHERE id=?", (ident(job_id),)).fetchone()
        require(row and row["status"] != "complete" and row["until_ms"] <= at, "unavailable")
        rev = row["rev"] + 1
        db.execute("UPDATE jobs SET status='running',rev=?,until_ms=? WHERE id=?", (rev, at + 60_000, job_id))
        changed(db, "job", job_id, rev)
        return {"job_id": job_id, "platform": row["platform"], "lease_rev": rev}


def _finish_job(db, scope, job_id, lease_rev, items, validate_results):
    """Shared fencing for the library worker and the private ranked-deck worker."""
    with transaction(db):
        verify(db, scope)
        row = db.execute("SELECT * FROM jobs WHERE id=?", (ident(job_id),)).fetchone()
        require(
            row and row["status"] == "running" and row["rev"] == number(lease_rev) and row["until_ms"] > now(),
            "expired_lease",
        )
        require(
            isinstance(items, list)
            and len(items) <= 2
            and all(ident(i) for i in items)
            and len(set(items)) == len(items)
        )
        validate_results(row["platform"], items)
        rev = lease_rev + 1
        db.execute(
            "UPDATE jobs SET status='complete',rev=?,until_ms=0,result=? WHERE id=?", (rev, encode(items), job_id)
        )
        changed(db, "job", job_id, rev)
        return {"job_id": job_id, "rev": rev, "job_status": "complete", "result": items}


def complete(db, scope, job_id, lease_rev, items):
    def library_only(platform, results):
        for item in results:
            require(
                db.execute(
                    """SELECT 1 FROM items i WHERE id=? AND source=? AND deleted=0 AND archived=0
                       AND cooldown<=? AND NOT EXISTS(SELECT 1 FROM signals s
                       WHERE s.item=i.id AND kind='dislike' AND withdrawn_by IS NULL)""",
                    (item, platform, now()),
                ).fetchone(),
                "outside_library",
            )

    return _finish_job(db, scope, job_id, lease_rev, items, library_only)
