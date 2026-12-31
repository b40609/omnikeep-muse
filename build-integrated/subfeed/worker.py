"""Transactional refill with durable request reservations and fenced leases. Time in UTC ms."""

import json
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import urljoin, urlsplit

from keep_extract.net import CHARSET
from .parser import Rejected, channel_feed, parse
from .policy import HANDLE, Source, feed_redirect, feed_site, key, source
from .store import encode, transaction
from .transport import Reply

DAY = 86_400_000
MINUTE = 60_000


def clock():
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Limits:
    interval: int = 30 * MINUTE
    lease: int = MINUTE
    requests_day: int = 480
    host_day: int = 96
    bytes_day: int = 32 * 1024 * 1024
    host_bytes_day: int = 8 * 1024 * 1024
    response_bytes: int = 1024 * 1024
    entries_batch: int = 500
    capacity: int = 20_000
    channel_page_bytes: int = 4 * 1024 * 1024

    def __post_init__(self):
        if any(type(x) is not int or x < 1 for x in vars(self).values()):
            raise ValueError("invalid_budget")


def subscribe(db, kind, target, *, authorized: bool, now: int) -> Source:
    if authorized is not True:
        raise ValueError("poll_permission_required")
    src = source(kind, target)
    with transaction(db):
        if kind == "youtube-channel":
            # A resolved handle keeps its subscription ID, including pauses
            # and all accounting. A pasted channel ID reuses that binding.
            existing = db.execute(
                "SELECT id,url FROM sources WHERE kind=? AND (id=? OR url=?)",
                (kind, src.source_id, src.url),
            ).fetchone()
            if existing:
                return Source(existing["id"], kind, existing["url"], src.host)
        db.execute(
            "INSERT INTO sources(id,kind,url,host,active,due,status) VALUES(?,?,?,?,1,0,'pending') "
            "ON CONFLICT(id) DO NOTHING",
            (src.source_id, src.kind, src.url, src.host),
        )
        if db.execute("SELECT kind FROM sources WHERE id=?", (src.source_id,)).fetchone()[0] != kind:
            # An active source can change parser without resetting any retry.
            # Only an automatic wrong-format pause authorizes a fresh start.
            if (
                kind not in {"rss", "atom"}
                or not db.execute(
                    """UPDATE sources SET kind=?,active=1,lease=0,
                           status=CASE WHEN active=0 OR status='running' THEN 'pending' ELSE status END,
                           failures=CASE WHEN active=0 THEN 0 ELSE failures END,
                           due=CASE WHEN active=0 THEN 0 ELSE due END
                       WHERE id=? AND kind IN ('rss','atom') AND last_ok IS NULL AND lease<=?
                       AND (active=1 OR status='wrong_format')""",
                    (kind, src.source_id, now),
                ).rowcount
            ):
                raise ValueError("source_kind_conflict")
            # Fence an expired worker even if the clock subsequently steps
            # back. Its request and full byte reservation remain charged.
            db.execute(
                "UPDATE attempts SET ended=?,status='expired' WHERE source=? AND ended IS NULL",
                (now, src.source_id),
            )
    return src


def set_active(db, sid, active: bool, *, now: int, authorized=False):
    if type(active) is not bool or (active and authorized is not True):
        raise ValueError("poll_permission_required")
    with transaction(db):
        row = db.execute("SELECT active FROM sources WHERE id=?", (sid,)).fetchone()
        if not row:
            raise ValueError("unknown_source")
        if active == row[0]:
            return
        db.execute("UPDATE attempts SET status='cancelled',ended=? WHERE source=? AND ended IS NULL", (now, sid))
        db.execute(
            "UPDATE sources SET active=?,status=?,due=0,lease=0 WHERE id=?",
            (active, "pending" if active else "paused", sid),
        )


def _reserve(db, row, now, limits, limit):
    lease = now + limits.lease
    generation = row["attempts"] + 1
    db.execute("UPDATE sources SET lease=?,attempts=?,status='running' WHERE id=?", (lease, generation, row["id"]))
    db.execute(
        "INSERT INTO attempts(source,generation,started,status,bytes) VALUES(?,?,?,'running',?)",
        (row["id"], generation, now, limit),
    )
    return dict(row) | {"lease": lease, "generation": generation, "limit": limit}


def _usage(db, now):
    """Charge all publisher aliases of a native feed to one daily budget."""
    rows = db.execute(
        """SELECT host,count(*),sum(bytes) FROM attempts a JOIN sources s ON s.id=a.source
           WHERE started>=? GROUP BY host""",
        (now - now % DAY,),
    )
    totals = {}
    total_n = total_b = 0
    for host, n, b in rows:
        site = feed_site(host)
        count, size = totals.get(site, (0, 0))
        totals[site] = count + n, size + b
        total_n += n
        total_b += b
    return totals, total_n, total_b


def claim(db, now: int, limits: Limits):
    """Reserve before I/O. A dead worker conservatively spends its entire reservation."""
    with transaction(db):
        rows = db.execute(
            # Honor already-due retries before immediate jobs, then use subscription order.
            "SELECT * FROM sources WHERE active=1 AND due<=? AND lease<=? ORDER BY due=0,due,rowid", (now, now)
        ).fetchall()
        if not rows:
            return None
        db.execute(
            "UPDATE attempts SET ended=?,status='expired' WHERE ended IS NULL AND source IN "
            "(SELECT id FROM sources WHERE lease<=?)",
            (now, now),
        )
        totals, total_n, total_b = _usage(db, now)
        if db.execute("SELECT count(*) FROM attempts WHERE ended IS NULL").fetchone()[0]:
            return None  # one active network request per instance
        full = db.execute("SELECT count(*) FROM entries").fetchone()[0] >= limits.capacity
        for row in rows:
            sid = row["id"]
            n, b = totals.get(feed_site(row["host"]), (0, 0))
            resolving = row["kind"] == "youtube-channel" and HANDLE.fullmatch(row["url"])
            cap = limits.channel_page_bytes if resolving else limits.response_bytes
            limit = min(cap, limits.bytes_day - total_b, limits.host_bytes_day - b)
            if full or total_n >= limits.requests_day or n >= limits.host_day or limit <= 0:
                due = now + limits.interval if full else now - now % DAY + DAY
                db.execute("UPDATE sources SET due=?,status=? WHERE id=?", (due, "capacity" if full else "budget", sid))
                continue
            return _reserve(db, row, now, limits, limit)
        return None


def _retry(value: str, now: int) -> int:
    if not value:
        return 0
    try:
        if value.isascii() and value.isdigit():
            return min(int(value), 365 * 86400) * 1000
        return max(0, int(parsedate_to_datetime(value).timestamp() * 1000) - now)
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _apply(db, job, docs, now, capacity):
    sid = job["id"]
    added = edited = 0
    known = {r[0]: r[1] for r in db.execute("SELECT guid,document FROM entries WHERE source=?", (sid,))}
    if db.execute("SELECT count(*) FROM entries").fetchone()[0] + len(docs.keys() - known.keys()) > capacity:
        raise Rejected("capacity")
    for guid, doc in docs.items():
        encoded = encode(doc)
        if guid not in known:
            db.execute(
                "INSERT INTO entries VALUES(?,?,?,1,?,?,?)", (sid, guid, "entry:" + key(sid, guid), now, now, encoded)
            )
            added += 1
        elif known[guid] != encoded:
            db.execute(
                "UPDATE entries SET revision=revision+1,document=?,updated_ms=? WHERE source=? AND guid=?",
                (encoded, now, sid, guid),
            )
            edited += 1
    return added, edited


def _finish(db, job, limits, now, status, size, headers, docs, blocked, more, *, channel=None):
    sid, generation = job["id"], job["generation"]
    result = {
        "source": sid,
        "attempt": generation,
        "status": status,
        "added": 0,
        "edited": 0,
        "blocked": blocked,
        "bytes": size,
    }
    with transaction(db):
        owned = db.execute(
            "SELECT 1 FROM sources WHERE id=? AND active=1 AND attempts=? AND lease=? AND lease>?",
            (sid, generation, job["lease"], now),
        ).fetchone()
        if not owned:
            return result | {"status": "stale_lease"}
        if channel is not None:
            # A second claim must reserve its own GET and bytes. No HTML
            # validators, entries or publication dates pass to the XML feed.
            if not _owned(db, job, now):
                return result | {"status": "stale_lease"}
            if db.execute("SELECT 1 FROM sources WHERE url=?", (channel.url,)).fetchone():
                status = "duplicate_channel"
        if status in {"ok", "empty", "filtered"}:
            try:
                result["added"], result["edited"] = _apply(db, job, docs, now, limits.capacity)
            except Rejected as error:
                status = str(error)
        if status in {"ok", "empty", "not_modified", "filtered"}:
            previous = set(json.loads(job["cursor"] or "[]"))
            ids = {key(guid) for guid in docs}
            gap = bool(job["gap"] or more or (previous and ids and not previous.intersection(ids)))
            cursor = encode(sorted(ids)) if ids else job["cursor"]
            unchanged = status == "not_modified"
            etag = headers.get("etag", job["etag"] if unchanged else "")
            modified = headers.get("last-modified", job["modified"] if unchanged else "")
            db.execute(
                """UPDATE sources SET last_ok=?,status=?,completed=completed+1,failures=0,
                       lease=0,due=?,etag=?,modified=?,cursor=?,gap=? WHERE id=?""",
                (now, status, now + limits.interval, etag, modified, cursor, gap, sid),
            )
            result["gap"] = gap
        elif channel is not None and status == "resolved":
            db.execute(
                "UPDATE sources SET url=?,status='resolved',lease=0,due=0,failures=0 WHERE id=?",
                (channel.url, sid),
            )
        else:
            wait = min(DAY, MINUTE * 2 ** min(job["failures"], 11))
            wait = max(wait, _retry(headers.get("retry-after", ""), now))
            # A previously valid feed may temporarily return an XHTML maintenance page.
            terminal = {"permission", "gone", "invalid_endpoint", "wrong_source", "wrong_channel", "duplicate_channel"}
            pause = status in terminal or (
                status == "wrong_format" and job["last_ok"] is None
            )
            db.execute(
                "UPDATE sources SET status=?,failures=failures+1,due=?,active=?,lease=0 WHERE id=?",
                (status, now + wait, not pause, sid),
            )
        result["status"] = status
        db.execute(
            "UPDATE attempts SET ended=?,status=?,bytes=?,added=?,edited=?,blocked=? WHERE source=? AND generation=?",
            (now, status, size, result["added"], result["edited"], blocked, sid, generation),
        )
    return result


def _owned(db, job, now):
    return db.execute(
        """SELECT s.* FROM sources s JOIN attempts a ON a.source=s.id AND s.attempts=a.generation
           WHERE s.id=? AND active=1 AND attempts=? AND lease=? AND lease>? AND a.ended IS NULL
           AND url=? AND host=? AND kind=? AND a.bytes=?""",
        (job["id"], job["generation"], job["lease"], now, job["url"], job["host"], job["kind"], job["limit"]),
    ).fetchone()


def reserve_redirect(db, job, endpoint, now, limits):
    """Replace the empty first hop's byte reservation, charging both GETs to the same source."""
    with transaction(db):
        row = _owned(db, job, now)
        if not row or not feed_redirect(row, endpoint):
            return None
        totals, count, _ = _usage(db, now)
        on_host, _ = totals.get(feed_site(row["host"]), (0, 0))
        if count >= limits.requests_day or on_host >= limits.host_day:
            return None
        db.execute(
            "UPDATE attempts SET ended=?,status='redirect',bytes=0 WHERE source=? AND generation=?",
            (now, job["id"], job["generation"]),
        )
        # Validators belong to the original representation. Never forward or
        # store a different path's validators under the subscribed URL.
        return _reserve(db, row, now, limits, job["limit"]) | {"endpoint": endpoint, "etag": "", "modified": ""}


def fetch_with_redirect(job, fetch, reserve):
    """At most one permitted feed move, never an entry link."""
    reply = fetch_job(job, fetch)
    if not isinstance(reply, Reply) or reply.status not in (301, 302, 308) or job["kind"] not in {"rss", "atom"}:
        return job, reply
    headers = {k.lower(): v for k, v in reply.headers.items()}
    location = headers.get("location", "").strip()
    if not location or len(location) > 2048 or reply.body or reply.wire_bytes or headers.get("retry-after"):
        return job, reply
    try:
        target = urljoin(job["url"], location)
        if urlsplit(target).scheme != "https":
            return job, reply
        endpoint = source(job["kind"], target)
    except ValueError:
        return job, reply
    if not feed_redirect(job, endpoint, status=reply.status):
        return job, reply
    following = reserve(job, endpoint)
    if not following:
        return job, reply
    return following, fetch_job(following, fetch)


def run_job(
    db, job, fetch: Callable[[Source, dict[str, str], int], Reply], *, now=clock, limits=Limits(), prepare=None
):
    # Check again before I/O, as well as when committing. Revocation cannot recall an in-flight request.
    if "endpoint" in job or not _owned(db, job, now()):
        return {
            "source": job["id"],
            "attempt": job["generation"],
            "status": "stale_lease",
            "added": 0,
            "edited": 0,
            "blocked": 0,
            "bytes": 0,
        }
    job, reply = fetch_with_redirect(job, fetch, lambda j, endpoint: reserve_redirect(db, j, endpoint, now(), limits))
    return finish_job(db, job, reply, now=now, limits=limits, prepare=prepare)


def _endpoint(job):
    if job["kind"] == "youtube-channel":
        # The transport authenticates the endpoint independently of the
        # stable subscription ID used for the queue and inventory.
        return source(job["kind"], job["url"])
    return job.get("endpoint") or Source(job["id"], job["kind"], job["url"], job["host"])


def fetch_job(job, fetch):
    """Only the transport needs to run outside the VM lease."""
    src = _endpoint(job)
    validators = {k: v for k, v in (("If-None-Match", job["etag"]), ("If-Modified-Since", job["modified"])) if v}
    try:
        return fetch(src, validators, job["limit"])
    except Rejected as error:
        return str(error)
    except OSError:
        return "network_error"
    except (ValueError, TypeError, IndexError, AttributeError, OverflowError, RecursionError, AssertionError):
        return "parse_error"


def finish_job(db, job, reply: Reply | str, *, now, limits, prepare):
    size, headers, docs, blocked, more = job["limit"], {}, {}, 0, False
    if isinstance(reply, str):
        return _finish(db, job, limits, now(), reply, size, headers, docs, blocked, more)
    try:
        src = _endpoint(job)
        size = min(max(len(reply.body), reply.wire_bytes), job["limit"])
        headers = {
            k.lower(): v.strip()
            for k, v in reply.headers.items()
            if k.lower() in ("etag", "last-modified", "retry-after")
            and ("endpoint" not in job or k.lower() == "retry-after")
            and len(v) <= 1024
            and v.isascii()
            and v.isprintable()
        }
        code = reply.status
        if code == 304:
            status = "not_modified" if job["etag"] or job["modified"] else "unexpected_304"
        elif code == 206 or size >= job["limit"]:
            status = "truncated"
        elif code == 200:
            content_type = next((v for k, v in reply.headers.items() if k.lower() == "content-type"), "")
            if src.kind == "youtube-channel" and HANDLE.fullmatch(src.url):
                channel = reply.channel or channel_feed(src, reply.body, content_type)
                return _finish(db, job, limits, now(), "resolved", size, {}, {}, 0, False, channel=channel)
            charset = CHARSET.search(content_type)
            docs, blocked, more = parse(src, reply.body, limits.entries_batch, charset=charset[1] if charset else "")
            if prepare:
                docs = {guid: prepare(doc) for guid, doc in docs.items()}
            status = "ok" if docs else ("filtered" if blocked else "empty")
        elif 300 <= code < 400:
            status = "redirect"
        else:
            status = {401: "permission", 403: "permission", 410: "gone", 429: "rate_limited"}.get(code, f"http_{code}")
    except Rejected as error:
        status = str(error)
    except OSError:
        status = "network_error"
    except (ValueError, TypeError, IndexError, AttributeError, OverflowError, RecursionError, AssertionError):
        status = "parse_error"
    return _finish(db, job, limits, now(), status, size, headers, docs, blocked, more)


def tick(db, fetch, *, now=clock, limits=Limits(), maximum=10, prepare=None):
    results = []
    for _ in range(maximum):
        job = claim(db, now(), limits)
        if job is None:
            break
        results.append(run_job(db, job, fetch, now=now, limits=limits, prepare=prepare))
    return results


def inventory(db):
    """A candidate projection, never a request to add to the library."""
    for r in db.execute("""SELECT e.*,s.kind FROM entries e JOIN sources s ON s.id=e.source
                           WHERE s.active=1 ORDER BY e.id"""):
        yield json.loads(r["document"]) | {
            "item_id": r["id"],
            "source": r["source"],
            "revision": r["revision"],
            "platform": r["kind"],
            "first_ms": r["first_ms"],
            "obtained_at_ms": r["updated_ms"],
        }
