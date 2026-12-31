"""Local prototype only. Network access starts after the original transaction commits."""

import json
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .net import Failure, canonical, destination, fetch
from .parse import Candidate, parse, trusted

HOME = Path(__file__).resolve().parent.parent
RETRYABLE = {"dns", "timeout", "transport", "upstream", "rate_limited", "truncated"}


def now() -> int:
    return time.time_ns() // 1_000_000


def connect(*, memory=False) -> sqlite3.Connection:
    folder = HOME / "private"
    if not memory:
        folder.mkdir(mode=0o700, exist_ok=True)
    db = sqlite3.connect(":memory:" if memory else folder / "draft.sqlite")
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS originals(
          id TEXT PRIMARY KEY, url TEXT, canonical TEXT, note TEXT, title TEXT, kind TEXT, saved_ms INTEGER
        );
        CREATE TABLE IF NOT EXISTS versions(
          item TEXT REFERENCES originals(id), rev INTEGER, level INTEGER, source TEXT, entry_id TEXT,
          document TEXT, etag TEXT, modified TEXT, PRIMARY KEY(item,rev)
        );
        CREATE TABLE IF NOT EXISTS attempts(
          item TEXT REFERENCES originals(id), at_ms INTEGER, base_rev INTEGER, scope TEXT,
          route TEXT, status INTEGER, outcome TEXT, reason TEXT
        );
    """)
    return db


def save(db, *, url="", note="", title="", kind="link") -> str:
    if (
        not all(isinstance(s, str) and "\x00" not in s for s in (url, note, title, kind))
        or not (url or note.strip())
        or len(note) > 100_000
        or len(title) > 500
        or kind not in {"link", "article", "video", "reel", "youtube", "note"}
    ):
        raise Failure("invalid_save")
    item = uuid.uuid4().hex
    with db:
        db.execute(
            "INSERT INTO originals VALUES(?,?,?,?,?,?,?)",
            (item, url, canonical(url) if url else "", note, title, kind if url else "note", now()),
        )
    return item


def _read(db, item):
    row = db.execute(
        """SELECT o.*,coalesce(v.rev,1) AS content_rev,coalesce(v.level,0) AS grade,
                        v.document,v.source,v.entry_id,v.etag,v.modified
                        FROM originals o LEFT JOIN versions v ON o.id=v.item
                        WHERE o.id=? ORDER BY v.rev DESC LIMIT 1""",
        (item,),
    ).fetchone()
    if row is None:
        raise Failure("unknown_item")
    return row


def detail(db, item) -> dict:
    row = _read(db, item)
    doc = json.loads(row["document"]) if row["document"] else None
    return {
        "item_id": item,
        "saved": True,
        "level": f"L{row['grade']}",
        "content_rev": row["content_rev"],
        "url": row["url"],
        "canonical_url": row["canonical"],
        "note": row["note"],
        "kind": row["kind"],
        "title": row["title"] or (doc or {}).get("title", ""),
        "saved_ms": row["saved_ms"],
        "source": row["source"] or row["canonical"],
        "entry_id": row["entry_id"],
        "document": doc,
        "cover": None,
    }


def _finish(db, row, route, scope, status, outcome, reason="", *, source="", candidate=None, etag="", modified=""):
    item = row["id"]
    rev = row["content_rev"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = _read(db, item)
        if current["content_rev"] != rev:
            outcome = "stale"
        elif candidate is not None:
            data: dict[str, str | int] = dict(
                kind=candidate.kind,
                title=candidate.title,
                author=candidate.author,
                published=candidate.published,
                body=candidate.body,
                rights=scope,
                origin="user" if route == "user" else "publisher",
            )
            previous = json.loads(row["document"]) if row["document"] else {}
            if candidate.level < row["grade"]:
                outcome = "weaker_evidence"
            elif previous.get("origin") == "user" and route != "user":
                outcome = "user_priority"
            elif (
                all(previous.get(k) == v for k, v in data.items())
                and row["source"] == source
                and row["entry_id"] == candidate.entry_id
            ):
                outcome = "unchanged"
                db.execute("UPDATE versions SET etag=?,modified=? WHERE item=? AND rev=?", (etag, modified, item, rev))
            else:
                data["obtained_at_ms"] = now()
                db.execute(
                    "INSERT INTO versions VALUES(?,?,?,?,?,?,?,?)",
                    (
                        item,
                        rev + 1,
                        candidate.level,
                        source,
                        candidate.entry_id,
                        json.dumps(data, ensure_ascii=False),
                        etag,
                        modified,
                    ),
                )
        db.execute(
            "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)", (item, now(), rev, scope, route, status, outcome, reason)
        )
        current = _read(db, item)
    return {
        "saved": True,
        "item_id": item,
        "base_rev": rev,
        "content_rev": current["content_rev"],
        "level": f"L{current['grade']}",
        "route": route,
        "status": status,
        "outcome": outcome,
        "reason": reason,
        "retryable": outcome in RETRYABLE,
        "cover": None,
    }


def provide(db, item, *, kind: str, body: str, title: str = "") -> dict:
    """Explicit, authorized user import. No network, including for social items."""
    row = _read(db, item)
    if (
        kind not in {"selection", "caption", "description", "document", "transcript"}
        or not isinstance(body, str)
        or not isinstance(title, str)
        or len(body) > 1_000_000
        or not trusted(body, 1_000_000)
    ):
        raise Failure("invalid_import")
    if "\x00" in body + title or (
        kind == "document"
        and (
            row["kind"] in {"video", "reel", "youtube"}
            or urlsplit(row["canonical"]).hostname in {"youtube.com", "youtu.be", "www.youtube.com"}
        )
    ):
        raise Failure("invalid_import")
    if kind == "document" and row["canonical"]:
        destination(row["canonical"])
    candidate = Candidate(kind, trusted(title), body)
    return _finish(
        db,
        row,
        "user",
        "full" if candidate.level == 3 else "excerpt",
        None,
        "applied",
        source=row["canonical"],
        candidate=candidate,
    )


def enrich(db, item, *, rights: str = "none", feed_url: str = "") -> dict:
    """A known native feed is a separate job. No automatic fan-out to articles on a miss."""
    row = _read(db, item)
    target = row["canonical"]
    route = "feed" if feed_url else "direct"
    status = None
    if rights not in {"full", "metadata", "excerpt"}:
        rights = "none"
    try:
        if not target:
            raise Failure("no_url")
        if rights == "none":
            raise Failure("scope_required")
        host = destination(target)
        source = canonical(feed_url) if feed_url else target
        if destination(source) != host:
            raise Failure("cross_origin")
        previous = json.loads(row["document"]) if row["document"] else {}
        same = source == row["source"] and previous.get("rights") == rights and previous.get("origin") == "publisher"
        page = fetch(source, row["etag"] if same else "", row["modified"] if same else "")
        status = page.status
        if status == 304:
            if not same or not (row["etag"] or row["modified"]):
                raise Failure("unexpected_304")
            return _finish(db, row, route, rights, status, "not_modified")
        candidate = parse(page, source, target, rights, item_kind=row["kind"])
    except Failure as exc:
        return _finish(db, row, route, rights, exc.status or status, exc.code)
    return _finish(
        db,
        row,
        route,
        rights,
        status,
        "applied",
        candidate.reason,
        source=source,
        candidate=candidate,
        etag=page.etag,
        modified=page.modified,
    )
