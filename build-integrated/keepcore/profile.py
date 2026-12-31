"""Explicit portable rules, derived behaviour and temporary cooldown are separate."""

import re

from .db import changed, decode, encode, fields, ident, now, number, require

FORMAT = "omnikeep.profile"
RULE = re.compile(r"(topic|tag|author|source):[\w \-]{1,64}")


def export_profile(db):
    row = db.execute("SELECT * FROM profile").fetchone()
    counts = dict(
        db.execute("""SELECT s.kind,count(*) FROM signals s JOIN items i ON i.id=s.item
                             WHERE withdrawn_by IS NULL AND i.deleted=0 GROUP BY s.kind ORDER BY s.kind""")
    )
    return {
        "format": FORMAT,
        "version": 1,
        "rev": row["rev"],
        "edited_at_ms": row["edited"],
        "source": "explicit",
        "weights": decode(row["rules"]),
        "behavior": {"source": "active_signals", "counts": counts},
        "explanation": "明示規則優先。行為為有效訊號筆數，撤回或刪除後重算。匯入只套用明示規則。",
    }


def edit_profile(db, event):
    data = event["value"]
    full = event["action"] == "profile_replace"
    if full:
        fields(data, ("format", "version", "weights"), ("source", "rev", "edited_at_ms", "behavior", "explanation"))
        require(data["format"] == FORMAT and number(data["version"]) == 1, "unknown_profile")
        rules = {}
        changes = data["weights"]
    else:
        fields(data, ("set", "remove"))
        rules = decode(db.execute("SELECT rules FROM profile").fetchone()[0])
        removals = data["remove"]
        require(isinstance(removals, list) and len(removals) <= 500)
        for key in removals:
            require(RULE.fullmatch(ident(key)), "invalid_rule")
            rules.pop(key, None)
        changes = data["set"]
    require(isinstance(changes, dict) and len(changes) <= 500)
    for key, value in changes.items():
        require(RULE.fullmatch(ident(key)), "invalid_rule")
        rules[key] = number(value, -100, 100)
    require(len(rules) <= 500)
    db.execute("UPDATE profile SET rules=?,rev=rev+1,edited=?", (encode(rules), now()))
    changed(db, "profile", "@profile", event["base_rev"] + 1)


def feedback(db, event):
    action, value, item, eid = (event[k] for k in ("action", "value", "item_id", "event_id"))
    if action == "retract":
        original = ident(value)
        prior = db.execute(
            "SELECT kind FROM signals WHERE event_id=? AND item=? AND withdrawn_by IS NULL", (original, item)
        ).fetchone()
        require(prior and prior[0] in ("like", "dislike", "skip"), "inactive_signal")
        db.execute("UPDATE signals SET withdrawn_by=? WHERE event_id=?", (eid, original))
        if prior[0] == "skip":
            db.execute("UPDATE items SET cooldown=0 WHERE id=?", (item,))
        return {"withdrawn": original}
    if action == "starred" and not value:
        db.execute(
            "UPDATE signals SET withdrawn_by=? WHERE item=? AND kind='starred' AND withdrawn_by IS NULL", (eid, item)
        )
        return {}
    prior = db.execute(
        "SELECT event_id FROM signals WHERE item=? AND kind=? AND withdrawn_by IS NULL", (item, action)
    ).fetchone()
    if action == "skip":
        db.execute("UPDATE items SET cooldown=? WHERE id=?", (now() + 86_400_000, item))
    if prior:
        return {"signal_id": prior[0]}
    db.execute("INSERT INTO signals VALUES(?,?,?,?,NULL)", (eid, item, action, now()))
    return {"signal_id": eid}
