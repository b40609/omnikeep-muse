"""Durable one-item leases. Publisher I/O and local ranking run outside both database locks."""

import random
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from time import monotonic

from lxml.etree import LxmlError

from keepcore import content, db
from keep_extract.net import Failure
from keep_extract import preview
from keep_extract.routes import Client, acquire, target
from keep_extract.summary import extract
from .storage import open_vm
from .permissions import authorization, fingerprint, grant_path

POLICY = 1
LEASE = 100_000
BACKOFF = (60, 300, 1800, 7200, 43200, 86400)
TEMPORARY = {
    "dns",
    "timeout",
    "rate_limited",
    "upstream",
    "transport",
    "truncated",
    "relay_unavailable",
    "browser_unavailable",
    "proxy_required",
    "budget",
    "summary_failed",
}
PARTIAL = {
    "parse_error",
    "insufficient_evidence",
    "no_full_entries",
    "partial_article",
    "incomplete_post",
    "no_article_region",
    "no_prose",
    "no_excerpt",
    "description_only",
    "empty_response",
}


def retry_at(error, attempt, now):
    if attempt > len(BACKOFF) or (error.status == 404 and attempt > 1):
        return 0
    if error.code not in TEMPORARY and error.status != 404 and not (error.code in PARTIAL and attempt <= 2):
        return 0
    due = now + int(BACKOFF[attempt - 1] * 1000 * random.uniform(1, 1.2))
    value = error.retry_after.strip()
    if value:
        try:
            later = (
                now + int(value) * 1000 if value.isdecimal() else int(parsedate_to_datetime(value).timestamp() * 1000)
            )
            due = max(due, min(later, 2**53 - 1))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return due


def status(vm):
    c = vm.authority
    counts = dict(c.execute("SELECT state,count(*) FROM captures GROUP BY state"))
    due, oldest = c.execute(
        db.CAPTURE_SCHEDULE
        + """
        SELECT min(c.next_ms),min(i.created)
        FROM scheduled c JOIN items i ON i.id=c.item
        WHERE c.state IN ('pending','retry','running')"""
    ).fetchone()
    return dict(
        counts=counts,
        next_ms=due,
        oldest_ms=oldest,
        pending=sum(counts.get(k, 0) for k in ("pending", "retry", "running")),
    )


@contextmanager
def writable(folder, scope):
    with open_vm(folder, scope) as vm:
        vm.check(write=True)
        with db.transaction(vm.authority):
            yield vm


def defer_hop(c, job, pending):
    # Local only, like restored_queue. No response chain or cached policy is
    # imported from a portable snapshot or exposed through card provenance.
    c.execute("""CREATE TABLE IF NOT EXISTS capture_resume (
        item TEXT PRIMARY KEY REFERENCES captures(item) ON DELETE CASCADE,
        lease INTEGER NOT NULL, data TEXT NOT NULL)""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS clear_capture_resume AFTER UPDATE OF lease,state,ver ON captures
        WHEN NEW.reason!='crawl_delay' OR NEW.state NOT IN ('retry','running') OR NEW.ver!=OLD.ver
        BEGIN DELETE FROM capture_resume WHERE item=NEW.item; END""")
    c.execute("INSERT OR REPLACE INTO capture_resume VALUES(?,?,?)", (job["item"], job["lease"], db.encode(pending)))


def claim(folder, scope):
    with writable(folder, scope) as vm:
        c = vm.authority
        now = db.now()
        # Repeated worker crashes consume the same finite budget as network failures.
        expired = c.execute(
            """SELECT c.item,i.rev FROM captures c JOIN items i ON c.item=i.id
            WHERE c.state='running' AND c.due<=? AND c.attempts>?""",
            (now, len(BACKOFF)),
        ).fetchall()
        for record in expired:
            c.execute(
                """UPDATE captures SET state='stopped',reason='lease_exhausted',updated=?,due=0
                     WHERE item=?""",
                (now, record["item"]),
            )
            db.changed(c, "item", record["item"], record["rev"])
        row = c.execute(
            db.CAPTURE_SCHEDULE
            + """
            SELECT c.*,i.raw_url,i.canonical_url,i.kind,i.source AS item_source,e.body,e.level,e.origin
            FROM scheduled c JOIN items i ON i.id=c.item AND i.content_rev=c.ver
            JOIN evidence e ON e.item=c.item AND e.ver=c.ver
            WHERE NOT i.deleted AND c.policy=? AND c.state IN ('pending','running','retry') AND c.next_ms<=?
            ORDER BY c.stage='summary' DESC,coalesce(nullif(c.due,0),c.updated),c.queue_order LIMIT 1""",
            (POLICY, now),
        ).fetchone()
        if not row:
            return None
        job = dict(row)
        if (
            row["reason"] == "crawl_delay"
            and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_resume'").fetchone()
        ):
            saved = c.execute(
                "SELECT data FROM capture_resume WHERE item=? AND lease=?", (row["item"], row["lease"])
            ).fetchone()
            if saved:
                job["resume"] = db.decode(saved[0])
                # Keep the last committed hop if the worker dies after claiming it.
                c.execute("UPDATE capture_resume SET lease=lease+1 WHERE item=?", (row["item"],))
        job.update(
            lease=row["lease"] + 1,
            attempts=row["attempts"] + 1,
            due=now + LEASE,
            generation=vm.destination,
            approval=authorization(folder, vm, row["item"], row["raw_url"])
            if row["stage"] == "fetch" or row["grant_hash"]
            else {},
        )
        # Reserve the attempt before any I/O, including an attempt interrupted by a process crash.
        c.execute(
            """UPDATE captures SET state='running',lease=?,attempts=?,due=?,updated=?,
                     fetch_attempts=fetch_attempts+(stage='fetch'),grant_hash=? WHERE item=?""",
            (job["lease"], job["attempts"], job["due"], now, fingerprint(job["approval"]), row["item"]),
        )
        return job


def finish(folder, scope, job, result=None, error=None, requests=0, throttle=None, crawl_delay=0, pending=None):
    item = job["item"]
    with writable(folder, scope) as vm:
        c = vm.authority
        now = db.now()
        row = c.execute(
            """SELECT i.* FROM items i JOIN captures c ON i.id=c.item AND i.content_rev=c.ver
            WHERE i.id=? AND i.raw_url=? AND NOT i.deleted AND c.ver=? AND c.state='running'
            AND c.stage=? AND c.lease=? AND c.due>? AND c.policy=?""",
            (item, job["raw_url"], job["ver"], job["stage"], job["lease"], now, POLICY),
        ).fetchone()
        if not row or job["generation"] != vm.destination:
            return "stale"
        if (job["stage"] == "fetch" or job["grant_hash"]) and job["approval"] != authorization(
            folder, vm, item, row["raw_url"]
        ):
            error = Failure("permission_changed")
        stage = job["stage"]
        attempts = job["attempts"]
        state, reason, due = "complete", "", 0
        if error is None and stage == "fetch":
            if result is None:
                raise db.Invalid("missing_result")
            candidate = result.candidate
            full = candidate.kind in content.FULL
            doc = dict(
                kind=candidate.kind,
                title=candidate.title,
                body=candidate.body,
                author=candidate.author,
                published=candidate.published,
                origin=result.origin,
                rights="full" if full else "excerpt" if candidate.body else "metadata",
                obtained_at_ms=now,
            )
            try:
                content.enrich(c, row, doc, captured=True)
            except db.Invalid as exc:
                if str(exc) not in ("unchanged_content", "weaker_evidence"):
                    raise
                error = Failure(candidate.reason or "insufficient_evidence")
            else:
                if full:
                    stage, state, attempts = "summary", "pending", 0
                else:
                    error = Failure(candidate.reason or "insufficient_evidence")
                cover = result.cover
                digest = db.digest(cover) if cover else ""
                if (
                    digest
                    and result.cover_kind == "og"
                    and c.execute("SELECT 1 FROM captures WHERE cover_hash=? AND item!=?", (digest, item)).fetchone()
                ):
                    cover, digest = b"", ""
                    result.source["cover_reason"] = "duplicate_image"
                c.execute(
                    """UPDATE captures SET source=?,cover=?,cover_kind=?,cover_hash=?,grant_hash=? WHERE item=?""",
                    (
                        db.encode(result.source),
                        cover,
                        result.cover_kind if cover else "",
                        digest,
                        fingerprint(job["approval"]),
                        item,
                    ),
                )
        elif error is None and stage == "summary":
            if result:
                if (
                    job["level"] != 3
                    or result["content_rev"] != job["ver"]
                    or not result["quotes"]
                    or result["summary"] != "\n".join(result["quotes"])
                    or len(result["summary"]) >= len(job["body"])
                    or not all(q and q in job["body"] for q in result["quotes"])
                ):
                    error = Failure("summary_failed")
                else:
                    c.execute("UPDATE captures SET local_summary=? WHERE item=?", (db.encode(result), item))
            else:
                reason = "original_only"
        if error and error.code == "budget" and pending and requests and stage == "fetch":
            # A required wait after a successful hop is not a failed attempt.
            # Redirect, byte and request budgets travel with this same job.
            defer_hop(c, job, pending)
            attempts -= 1
            state, reason, due = "retry", "crawl_delay", now + crawl_delay * 1000
        elif error:
            due = retry_at(error, attempts, now)
            state, reason = ("retry" if due else "stopped"), error.code
        if job["stage"] == "fetch" and requests:
            # Page retries do not determine site availability. Even an exhausted
            # job can carry a real Retry-After, including one on a cover request.
            cooldown = min(now + max(1, crawl_delay) * 1000, 2**53 - 1)
            if error and (error.status in (429, 503) or error.code == "rate_limited"):
                throttle = error
            if throttle:
                cooldown = max(cooldown, retry_at(throttle, 1, now))
            c.execute(
                """INSERT INTO capture_sites VALUES(?,?,?)
                ON CONFLICT(site) DO UPDATE SET until_ms=max(until_ms,excluded.until_ms),
                failures=CASE WHEN excluded.failures THEN failures+1 ELSE 0 END""",
                (job["site"], cooldown, int(bool(throttle))),
            )
        c.execute(
            """UPDATE captures SET stage=?,state=?,attempts=?,due=?,updated=?,reason=?,requests=requests+?
                     WHERE item=?""",
            (stage, state, attempts, due, now, reason, requests, item),
        )
        # Automatic evidence changes the content version and sync cursor, never a user's edit basis.
        db.changed(c, "item", item, row["rev"])
        return state


def process(folder, scope, job, fetch=acquire, *, deferred=None):
    def authorized():
        with open_vm(folder, scope) as vm:
            vm.check(write=True)
            row = vm.authority.execute(
                """SELECT 1 FROM captures WHERE item=? AND ver=? AND lease=?
                      AND state='running' AND due>?""",
                (job["item"], job["ver"], job["lease"], db.now()),
            ).fetchone()
            if (
                not row
                or job["generation"] != vm.destination
                or job["approval"] != authorization(folder, vm, job["item"], job["raw_url"])
            ):
                raise Failure("permission_changed")

    def duplicate(digest):
        with open_vm(folder, scope) as vm:
            return bool(
                vm.authority.execute(
                    "SELECT 1 FROM captures WHERE cover_hash=? AND item!=?", (digest, job["item"])
                ).fetchone()
            )

    client = Client(before_request=authorized, duplicate=duplicate, deferred=deferred, resume=job.get("resume"))
    result = error = None
    try:
        if job["stage"] == "summary":
            result = extract(job["body"], job["ver"], entries=db.decode(job["source"]).get("entries", ()))
        elif job["level"] == 3 or job["level"] > 0 and job["origin"] == "user":
            raise Failure("user_priority")
        else:
            options = {}
            if job["item_source"] == preview.SOURCE and not job["approval"]:
                # An invalid or expired host grant must not opt into the anonymous path.
                path = grant_path(folder, job["item"])
                if not path.exists() and not path.is_symlink():
                    options["public_preview"] = True
            result = fetch(client, job["raw_url"], job["approval"], video=content.video(job), **options)
            obj = target(job["raw_url"])
            result.source.update(
                platform="feed" if result.source.get("entries") or result.source.get("entry_id") else obj.platform,
                object_id=result.source.get("object_id", obj.key if obj.platform != "web" else ""),
                policy=POLICY,
                obtained_ms=db.now(),
            )
    except Failure as exc:
        error = exc
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, LxmlError, RecursionError, OverflowError):
        error = Failure("summary_failed" if job["stage"] == "summary" else "parse_error")
    except OSError:
        error = Failure("transport")
    try:
        return finish(
            folder, scope, job, result, error, client.requests, client.throttle, client.crawl_delay, client.pending
        )
    except db.Invalid as exc:
        if str(exc) in ("handoff_read_only", "unbound"):
            return "stale"
        return finish(
            folder,
            scope,
            job,
            error=Failure("invalid_evidence"),
            requests=client.requests,
            throttle=client.throttle,
            crawl_delay=client.crawl_delay,
        )


def drain(folder, scope, *, maximum=40, deferred=None):
    start = monotonic()
    count = 0
    while count < maximum and monotonic() - start < 90:
        job = claim(folder, scope)
        if not job:
            break
        process(folder, scope, job, deferred=deferred)
        count += 1
    return count
