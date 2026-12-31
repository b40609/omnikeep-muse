"""keepcore 0.2 integration boundary. No access to a core database or transport on import."""

from functools import partial
from urllib.parse import urlsplit

from .policy import SOCIAL, public_url, under
from .ranking import identity, recommend
from .signals import record
from .store import binding
from .worker import inventory


def _check(db, scope):
    if not db.execute("SELECT 1 FROM identity WHERE binding=?", (binding(scope),)).fetchone():
        raise ValueError("scope_mismatch")


def snapshot(db, scope, core_read, *, suppressed=()):
    """core_read(scope, method, **params) must verify the same scope as the sidecar."""
    _check(db, scope)
    read = partial(core_read, scope)
    before = read("state")
    if before["mode"] != "live":
        raise ValueError("inactive_core")
    profile = read("profile")
    if profile["format"] != "omnikeep.profile" or profile["version"] != 1:
        raise ValueError("profile_version")
    # Deleted rows have no URLs in the core read contract. Resolve only exact known IDs.
    tombstones = set()
    cursor = 0
    while cursor < before["change_cursor"]:
        changes = read("changes", after=cursor, limit=100, sync_generation=before["sync_generation"])
        if changes["next"] <= cursor:
            raise ValueError("incomplete_snapshot")
        for change in changes["changes"]:
            if change["entity"] == "item" and change["current"]["lifecycle_status"] == "deleted":
                tombstones.add(change["target"])
        cursor = changes["next"]
    excluded = set(suppressed)
    if tombstones:
        excluded.update(identity(d) for d in inventory(db) if d["item_id"] in tombstones)
        excluded.update(r[1] for r in db.execute("SELECT DISTINCT item,canonical FROM slots") if r[0] in tombstones)
    owned = []
    while True:
        page = read("library", view="all", limit=100, offset=len(owned))
        for card in page["items"]:
            # The library projection does not carry core dislikes or the current cooldown.
            card = read("detail", id=card["id"])
            # Never pass notebook text or a conflict draft into ranking.
            owned.append({k: v for k, v in card.items() if k not in {"note", "conflicts", "attachments", "analysis"}})
        if len(owned) >= page["total"]:
            break
        if not page["items"]:
            raise ValueError("incomplete_snapshot")
    if read("state") != before:
        raise ValueError("snapshot_changed")
    return owned, profile, excluded


def from_core(db, scope, core_read, batch, *, now, suppressed=(), **options):
    owned, profile, excluded = snapshot(db, scope, core_read, suppressed=suppressed)
    return recommend(db, batch, now=now, owned=owned, profile=profile, suppressed=excluded, **options)


def social_link(db, scope, url, *, item_id, event_id, seq):
    """A single, user-initiated link only. Keep the original URL and never dereference it."""
    _check(db, scope)
    if not under(urlsplit(public_url(url)).hostname or "", SOCIAL):
        raise ValueError("unknown_social_host")
    return {
        "v": 1,
        "scope": scope,
        "event_id": event_id,
        "seq": seq,
        "item_id": item_id,
        "action": "save",
        "base_rev": 0,
        "value": {"url": url, "kind": "social"},
    }


def _selected(db, batch, item):
    slot = db.execute("SELECT * FROM slots WHERE batch=? AND item=?", (batch, item)).fetchone()
    doc = next((x for x in inventory(db) if x["item_id"] == item), None)
    if (
        not slot
        or not doc
        or slot["revision"] != doc["revision"]
        or slot["canonical"] != identity(doc)
        or slot["source"] != doc["source"]
    ):
        raise ValueError("stale_candidate")
    return doc


def promotion(db, scope, batch, item, *, event_id, seq, document=False):
    """Build a v1 intent only on explicit save. The caller owns sequence allocation and delivery."""
    _check(db, scope)
    doc = _selected(db, batch, item)
    event = {"v": 1, "scope": scope, "event_id": event_id, "seq": seq, "item_id": item}
    if not document:
        return event | {"action": "save", "base_rev": 0, "value": {k: doc[k] for k in ("url", "kind", "source")}}
    proof = {"kind": "excerpt" if doc["excerpt"] else "metadata", "body": doc["excerpt"]}
    return event | {
        "action": "document",
        "base_rev": 1,
        "value": proof | {k: doc[k] for k in ("title", "author", "origin", "rights", "obtained_at_ms", "published")},
    }


def reflect(db, scope, batch, event, receipt, *, matches, observed_ms, target=None):
    """Run only after keepcore.sync.matches verifies an applied immutable receipt."""
    _check(db, scope)
    if event["scope"] != scope or not matches(event, receipt):
        raise ValueError("unconfirmed_receipt")
    item = event["item_id"]
    slot = db.execute("SELECT * FROM slots WHERE batch=? AND item=?", (batch, item)).fetchone()
    if not slot:
        raise ValueError("not_planned")
    action = event["action"]
    if action == "save":
        if identity({"url": event["value"]["url"]}) != slot["canonical"]:
            raise ValueError("save_mismatch")
    elif action == "retract":
        target = event["value"]
    elif action == "starred" and event["value"] is False:
        action = "unstar"
    elif action not in {"starred", "like", "skip", "dislike", "read", "finish"}:
        raise ValueError("not_feedback")
    if receipt.get("signal_id", event["event_id"]) != event["event_id"]:
        return "duplicate_signal"
    return record(db, event["event_id"], batch, item, action, observed_ms, target=target, confirmed=True)
