"""Read a fixed export pair into a dedicated staging installation. Never execute its commands."""

from pathlib import Path
from urllib.parse import urlsplit

from .content import canonical, usable
from .db import changed, decode, digest, encode, ident, number, require, string, transaction

FILES = ("vm-items-export.json", "sync-queue-export.json")
POLICY = {
    "themes_update": "hold_preferences_version",
    "read": "hold_read_only",
    "swipe_like": "hold_signal_history",
    "unstar": "hold_star_only",
    "unarchive": "hold_archive_only",
    "swipe_reset": "hold_retraction_scope",
    "discovery_request": "record_only_no_job",
}


def _candidate(items, ref):
    if not ref.startswith("ig-") or len(ref) <= 3:
        return None
    hits = set()
    for item in items:
        for key in ("canonical_url", "raw_url"):
            url = urlsplit(item.get(key) or "")
            if url.hostname in ("www.instagram.com", "instagram.com") and url.path.strip("/").split("/") == [
                "reel",
                ref[3:],
            ]:
                hits.add(item["item_id"])
    return hits.pop() if len(hits) == 1 else None


def stage(db, folder: Path):
    raw = {}
    for name in FILES:
        path = folder / name
        require(path.is_file() and not path.is_symlink(), "missing_export")
        raw[name] = path.read_bytes()
    items, wrapper = [decode(data) for data in raw.values()]
    require(isinstance(items, list) and isinstance(wrapper, dict) and isinstance(wrapper.get("ops"), list), "bad_pair")
    ids = {ident(item["item_id"]) for item in items}
    require(len(ids) == len(items), "duplicate_item")
    ops = wrapper["ops"]
    seqs = [number(op["id"], 1) for op in ops]
    require(seqs == sorted(set(seqs)), "bad_sequence")
    gaps = [[a + 1, b - 1] for a, b in zip(seqs, seqs[1:], strict=False) if b > a + 1]
    with transaction(db):
        mode, enabled = db.execute("SELECT mode,enabled FROM binding").fetchone()
        require(enabled, "unbound")
        require(mode in ("stage", "review"), "isolated_only")
        previous = dict(db.execute("SELECT name,data FROM legacy"))
        if previous:
            require(previous == raw, "different_snapshot")
        else:
            require(mode == "stage", "sealed")
            for name, data in raw.items():
                db.execute("INSERT INTO legacy VALUES(?,?,?)", (name, data, digest(data)))
            for index, op in enumerate(ops):
                verb = ident(op["op"])
                ref = string(op.get("itemId") or "", empty=True)
                db.execute(
                    "INSERT INTO legacy_ops VALUES(?,?,?,?,?,?)",
                    (index, op["id"], verb, POLICY.get(verb, "hold_unknown"), _candidate(items, ref), encode(op)),
                )
        decisions = db.execute("SELECT * FROM legacy_ops ORDER BY position").fetchall()
        require([decode(row["original"]) for row in decisions] == ops, "incomplete_queue")
        require(dict(db.execute("SELECT name,data FROM legacy")) == raw, "incomplete_pair")
    return {
        "inserted_files": 0 if previous else 2,
        "items": len(items),
        "fields": sum(len(i) for i in items),
        "without_url": sum(not i.get("raw_url") and not i.get("canonical_url") for i in items),
        "untrusted_titles": sum(not usable(i.get("title") or "") for i in items),
        "gaps": gaps,
        "operations": [
            {"seq": r["seq"], "action": r["verb"], "decision": r["disposition"], "candidate_only": bool(r["candidate"])}
            for r in decisions
        ],
    }


def project(db):
    """Explicit local review in the same isolated store. No merge, no inferred subscription or alias."""
    with transaction(db):
        mode, enabled = db.execute("SELECT mode,enabled FROM binding").fetchone()
        require(enabled, "unbound")
        require(mode == "stage", "isolated_only")
        row = db.execute("SELECT data FROM legacy WHERE name=?", (FILES[0],)).fetchone()
        require(row, "missing_pair")
        items = decode(row[0])
        for r in items:
            item = ident(r["item_id"])
            rev = number(r["rev_seq"], 1)
            state = r["lifecycle_status"]
            require(state in ("active", "archived", "deleted"), "unknown_lifecycle")
            read = r["read_state"]
            require(read in ("read", "unread", "finished"), "unknown_read_state")
            kind = ident(r["source_type"])
            raw = r.get("raw_url") or ""
            canon = r.get("canonical_url") or canonical(raw)
            canonical(raw)
            canonical(canon)
            created = number(r["created_at_ms"], 0, 253402300799999)
            updated = number(r["updated_at_ms"], 0, 253402300799999)
            body = r.get("content_md") or r.get("excerpt") or ""
            db.execute(
                """INSERT INTO items(id,rev,raw_url,canonical_url,kind,source,created,updated,
              manual,note,starred,archived,deleted,is_read,finished,progress) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    item,
                    rev,
                    raw,
                    canon,
                    kind,
                    kind,
                    created,
                    updated,
                    r.get("title_override") or "",
                    body if kind == "note" else "",
                    number(r["is_starred"], 0, 1),
                    state == "archived",
                    state == "deleted",
                    read != "unread",
                    read == "finished",
                    number(r["read_progress_pct"], 0, 100),
                ),
            )
            title = r.get("title") or ""
            db.execute(
                """INSERT INTO evidence VALUES(?,1,0,?,'snapshot','unverified',?,?,?,?,?)""",
                (
                    item,
                    "legacy_fetch_blocked" if r.get("fetch_status") == "fetch_blocked" else "legacy",
                    updated,
                    title if usable(title) else "",
                    r.get("author") or "",
                    str(r.get("published_at_ms") or ""),
                    "" if kind == "note" else body,
                ),
            )
            changed(db, "item", item, rev)
        db.execute("UPDATE binding SET mode='review'")
        return {"review_items": len(items), "historical_commands_executed": 0}
