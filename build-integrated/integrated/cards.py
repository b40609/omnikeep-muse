"""A batch is immutable. Retries may lose invalid cards, never gain new slots or impressions."""

from functools import partial

from keepcore import db as core, sync, views
from keepcore.db import decode, encode, ident, number, require
from subfeed import bridge, ranking, signals, worker
from subfeed.store import transaction

# The batch owns the ranking and slots. Saved content can change or be revoked
# without changing the edit revision. Never persist that copy in a plan.
LIVE_FIELDS = ("title", "author", "published", "summary", "analysis_status", "cover")


def refresh_saved(vm, result):
    for card in result["items"]:
        if card["saved"]:
            current = vm.read("detail", id=card["id"])
            require(current["rev_seq"] == card["revision"] and current.get("saved"), "snapshot_changed")
            for key in LIVE_FIELDS:
                card[key] = current[key]
    return result


def epochs(db):
    return dict(db.execute("SELECT source,n FROM epochs"))


def lookup(db, batch, item):
    row = db.execute("SELECT snapshot,epochs FROM plans WHERE batch=?", (ident(batch),)).fetchone()
    require(row, "not_planned")
    card = next((c for c in decode(row[0])["items"] if c["id"] == item), None)
    if not card:
        raise ValueError("not_planned")
    sid = card["source"]
    if not card["saved"]:
        require(decode(row[1]).get(sid, 0) == epochs(db).get(sid, 0), "stale_candidate")
    return card


def candidate(db, batch, item, revision):
    card = lookup(db, batch, item)
    require(not card["saved"] and card["revision"] == number(revision, 1), "stale_candidate")
    doc = next((d for d in worker.inventory(db) if d["item_id"] == item), None)
    if not doc or any(doc[k] != card[k] for k in ("source", "url", "revision")):
        raise ValueError("stale_candidate")
    return doc


def deck(vm, batch_id, *, now, limit=10, platform=None, omit=(), discovery=False):
    ident(batch_id)
    number(now)
    number(limit, 0, 100)
    if platform is not None:
        ident(platform)
    require(isinstance(omit, (list, tuple)) and len(omit) <= 500, "invalid_omit")
    excluded_ids = sorted({ident(item) for item in omit})
    settings = {"limit": limit, "platform": platform}
    if excluded_ids:
        settings["omit"] = excluded_ids
    if discovery:
        settings["discovery"] = True
    options = encode(settings)
    db = vm.feed
    read = partial(views.read, vm.authority)
    with transaction(db):
        prior = db.execute("SELECT * FROM plans WHERE batch=?", (batch_id,)).fetchone()
        current_epochs = epochs(db)
        if prior:
            require(prior["options"] == options, "batch_collision")
            result = decode(prior["snapshot"])
            # Recheck authority, version, active permissions and feedback without replanning.
            owned, _, excluded = bridge.snapshot(db, vm.scope, read)
            eligible = list(ranking.eligible_items(db, owned, set(), platform, excluded, now))
            history = signals.history(db, now, excluded=frozenset(excluded))
            live = {
                (d["item_id"], d["revision"], d["saved"], d["source"])
                for d in eligible
                if d["canonical"] not in history.hidden and d["item_id"] not in history.hidden_ids
            }
            original = decode(prior["epochs"])
            result["items"] = [
                c
                for c in result["items"]
                if (c["id"], c["revision"], c["saved"], c["source"]) in live
                and (c["saved"] or original.get(c["source"], 0) == current_epochs.get(c["source"], 0))
            ]
            return refresh_saved(vm, result)
        result = bridge.from_core(
            db,
            vm.scope,
            read,
            batch_id,
            now=now,
            limit=limit,
            platform=platform,
            omit=set(excluded_ids),
            mode="baseline" if discovery else "personal",
        )
        for card in result["items"]:
            if card["saved"]:
                current = vm.read("detail", id=card["id"])
                require(current["rev_seq"] == card["revision"] and current.get("saved"), "snapshot_changed")
                require(current["title"] and current["title"] == card["title"], "unsafe_title")
                card["url"] = current["url"]
                for key in LIVE_FIELDS:
                    card.pop(key, None)
        db.execute("INSERT INTO plans VALUES(?,?,?,?)", (batch_id, options, encode(result), encode(current_epochs)))
        return refresh_saved(vm, result)


def discover(vm, job_id):
    """Caller holds the VM lease. Only live slots from this job's own plan may complete it."""
    vm.check(write=True)
    status = vm.read("job", job_id=job_id)
    batch = "discovery:" + core.digest(job_id.encode())
    if status["job_status"] == "complete":
        platform = vm.authority.execute("SELECT platform FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        require(vm.feed.execute("SELECT 1 FROM plans WHERE batch=?", (batch,)).fetchone(), "unrelated_job")
        plan = vm.deck(batch, now=core.now(), platform=platform, limit=2, discovery=True)
        # A retry can lose revoked, archived or changed slots, never add new ones.
        plan["items"] = [card for card in plan["items"] if card["id"] in status["result"]]
        return status, plan

    lease = sync.claim(vm.authority, vm.scope, job_id)
    plan = vm.deck(batch, now=core.now(), platform=lease["platform"], limit=2, discovery=True)
    ids = [card["id"] for card in plan["items"]]

    def planned(platform, results):
        require(platform == lease["platform"] and plan["batch_id"] == batch, "wrong_plan")
        for item in results:
            slot = lookup(vm.feed, batch, item)
            if not slot["saved"]:
                candidate(vm.feed, batch, item, slot["revision"])

    done = sync._finish_job(vm.authority, vm.scope, job_id, lease["lease_rev"], ids, planned)
    require(vm.read("job", job_id=job_id) == done, "job_mismatch")
    return done, plan
