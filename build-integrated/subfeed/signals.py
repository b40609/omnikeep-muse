"""Position-aware implicit feedback from actual impressions. No model, no mutable score ledger."""

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .store import transaction
from .worker import DAY

UTILITY = {"save": 5, "starred": 5, "finish": 5, "like": 3, "skip": -1, "dislike": -6}
RETRACTABLE = {"like", "skip", "dislike"}
HALF_LIFE = 30 * DAY


def record(
    db,
    event_id: str,
    batch: str,
    item: str,
    action: str,
    at: int,
    *,
    target: str | None = None,
    confirmed: bool = False,
):
    """Trusted adapter only. at is the immutable observation time, not a retry time."""
    if (
        not event_id
        or type(at) is not int
        or at < 0
        or action not in UTILITY.keys() | {"exposure", "read", "retract", "unstar"}
    ):
        raise ValueError("bad_event")
    if action in {"finish", "save", "starred", "unstar"} and confirmed is not True:
        raise ValueError("authority_confirmation_required")
    if (action in {"retract", "unstar"}) != (target is not None):
        raise ValueError("target_required_or_unexpected")
    row = (event_id, batch, item, action, at, target)
    with transaction(db):
        existing = db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if existing:
            if tuple(existing) != row:
                raise ValueError("event_collision")
            return "duplicate"
        slot = db.execute(
            """SELECT s.canonical,b.planned_ms FROM slots s JOIN batches b ON s.batch=b.id
                             WHERE s.batch=? AND s.item=?""",
            (batch, item),
        ).fetchone()
        if not slot or at < slot["planned_ms"]:
            raise ValueError("not_planned")
        view = db.execute(
            "SELECT at FROM events WHERE batch=? AND item=? AND action='exposure'", (batch, item)
        ).fetchone()
        if action == "exposure":
            if view:
                raise ValueError("already_exposed")
        elif not view:
            raise ValueError("exposure_required")
        elif at < view[0]:
            # one_view fixes this slot's only exposure. Retrying cannot change either timestamp.
            raise ValueError("before_exposure")
        if target is not None:
            prior = db.execute(
                """SELECT * FROM events WHERE id=? AND batch=? AND item=? AND at<=?
                              AND NOT EXISTS (SELECT 1 FROM events WHERE target=?)""",
                (target, batch, item, at, target),
            ).fetchone()
            if not prior or prior["action"] not in ({"starred"} if action == "unstar" else RETRACTABLE):
                raise ValueError("inactive_signal")
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", row)
    return "applied"


def correction(pos: int) -> float:
    # A bounded inverse position propensity proxy, intentionally not a fitted causal estimator.
    return min(2.0, math.log2(1 + pos))


def decay(age_ms: int) -> float:
    return 2 ** (-max(0, age_ms) / HALF_LIFE)


@dataclass
class History:
    views: Counter = field(default_factory=Counter)
    source_views: Counter = field(default_factory=Counter)
    read_versions: set = field(default_factory=set)
    hidden: set = field(default_factory=set)
    hidden_ids: set = field(default_factory=set)
    feedback: dict = field(default_factory=dict)
    preference: dict = field(default_factory=dict)
    warm: bool = False


def active(db, now):
    return db.execute(
        """SELECT e.*,s.canonical,s.source,s.pos,s.features,s.revision,b.arm
        FROM events e JOIN slots s ON e.batch=s.batch AND e.item=s.item JOIN batches b ON b.id=e.batch
        WHERE e.at<=? AND e.action NOT IN ('retract','unstar')
        AND NOT EXISTS (SELECT 1 FROM events u WHERE u.target=e.id AND u.at<=?)
        ORDER BY e.at,e.id""",
        (now, now),
    )


def history(db, now: int, *, excluded=frozenset()) -> History:
    result = History()
    denominator, numerator = defaultdict(float), defaultdict(float)
    # Pick one strongest active contribution per canonical item; implicit writes cannot stack.
    choices = {}
    for r in active(db, now):
        item, action = r["canonical"], r["action"]
        if item in excluded:
            continue
        age = now - r["at"]
        weight = correction(r["pos"]) * decay(age)
        if action == "exposure":
            result.views[item] += 1
            result.source_views[r["source"]] += 1
            if age < DAY:
                result.hidden.add(item)
                result.hidden_ids.add(r["item"])
            for feature in json.loads(r["features"]):
                denominator[feature] += weight
        elif action == "read":
            result.read_versions.add((r["item"], r["revision"]))
        elif action in UTILITY:
            if action == "dislike" or (action == "skip" and age < DAY):
                result.hidden.add(item)
                result.hidden_ids.add(r["item"])
            strength = UTILITY[action] * decay(age)
            if item not in choices or abs(strength) >= abs(choices[item][0]):
                choices[item] = (strength, r)
    for strength, r in choices.values():
        result.feedback[r["canonical"]] = r["action"]
        for feature in json.loads(r["features"]):
            numerator[feature] += strength * correction(r["pos"])
    result.preference = {f: max(-6, min(5, n / (4 + denominator[f]))) for f, n in numerator.items()}
    result.warm = (
        len(result.views) >= 3 and len(choices) >= 2 and any(abs(n) > 0.01 for n in result.preference.values())
    )
    return result


def metrics(db, now: int):
    """Descriptive counts only. One outcome per exposed slot per action."""
    counts = defaultdict(Counter)
    seen, sources, actions = defaultdict(set), defaultdict(set), defaultdict(set)
    for r in active(db, now):
        arm, action = r["arm"], r["action"]
        c = counts[arm]
        if action == "exposure":
            c["exposures"] += 1
            c["repeats"] += int(r["canonical"] in seen[arm])
            seen[arm].add(r["canonical"])
            sources[arm].add(r["source"])
        elif (r["batch"], r["item"], action) not in actions[arm]:
            c[action] += 1
            actions[arm].add((r["batch"], r["item"], action))
    for r in db.execute(
        """SELECT b.arm,count(*) n FROM events e JOIN batches b ON e.batch=b.id
                         WHERE e.at<=? AND e.action IN ('retract','unstar') GROUP BY b.arm""",
        (now,),
    ):
        counts[r["arm"]]["withdrawn"] = r["n"]
    result = {}
    for arm, c in counts.items():
        result[arm] = dict(c) | {
            "sources_seen": len(sources[arm]),
            "per_100_exposures": {
                k: round(100 * c[k] / c["exposures"], 3) for k in ("save", "finish", "dislike", "repeats", "withdrawn")
            },
        }
    return result
