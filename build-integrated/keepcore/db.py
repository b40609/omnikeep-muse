"""Strict local storage and shared wire primitives. No connection to any previous OmniKeep installation."""

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA = 2
FILE = "authority.sqlite3"
CAPTURE_TABLES = ("captures", "capture_sites")
# Worker claims, status, library and detail share a clock. Local summaries
# do not need a network slot, even when the publisher has asked us to wait.
# Keep scheduled flattenable on the right of the views' LEFT JOIN. Joining
# inside it would materialize every capture, including all cover blobs.
# Group aliases at read time so old leases and cooldowns retain their effect.
_SITE_HOST = """CASE
    WHEN site LIKE 'www.%' THEN substr(site,5)
    WHEN site LIKE 'm.%' THEN substr(site,3)
    WHEN site LIKE 'mobile.%' THEN substr(site,8)
    WHEN site LIKE 'amp.%' THEN substr(site,5)
    WHEN site LIKE 'feed.%' THEN substr(site,6)
    WHEN site LIKE 'feeds.%' THEN substr(site,7)
    WHEN site LIKE 'rss.%' THEN substr(site,5)
    WHEN substr(site,instr(site,'.'))='.m.wikipedia.org' THEN substr(site,1,instr(site,'.'))||'wikipedia.org'
    ELSE site END"""
CAPTURE_SCHEDULE = f"""
WITH busy AS (
    SELECT {_SITE_HOST} AS host, max(due) AS until_ms
    FROM captures WHERE state='running' AND stage='fetch' GROUP BY host
), queue AS (
    SELECT rowid AS queue_order, *, {_SITE_HOST} AS host
    FROM captures
), scheduled AS (
    SELECT q.*, CASE WHEN q.stage='fetch' AND q.state IN ('pending','retry','running')
        THEN max(q.due,
                 coalesce((SELECT until_ms FROM busy b WHERE b.host=q.host),0),
                 coalesce((SELECT max(until_ms) FROM capture_sites WHERE site IN (
                     q.host,'www.'||q.host,'m.'||q.host,'mobile.'||q.host,'amp.'||q.host,
                     'feed.'||q.host,'feeds.'||q.host,'rss.'||q.host,
                     CASE WHEN substr(q.host,instr(q.host,'.'))='.wikipedia.org'
                         THEN substr(q.host,1,instr(q.host,'.'))||'m.wikipedia.org' END)),0))
        ELSE q.due END AS next_ms
    FROM queue q
)
"""
CAPTURE_DDL = """
CREATE TABLE captures (
 item TEXT PRIMARY KEY, ver INTEGER NOT NULL, site TEXT NOT NULL, stage TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','running','retry','stopped','complete')),
 attempts INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL, updated INTEGER NOT NULL,
 lease INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', policy INTEGER NOT NULL DEFAULT 1,
 requests INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT '{}', local_summary TEXT,
 grant_hash TEXT NOT NULL DEFAULT '', fetch_attempts INTEGER NOT NULL DEFAULT 0,
 cover_kind TEXT NOT NULL DEFAULT '', cover BLOB NOT NULL DEFAULT X'', cover_hash TEXT NOT NULL DEFAULT '',
 FOREIGN KEY(item,ver) REFERENCES evidence(item,ver)
);
CREATE INDEX capture_due ON captures(state,due);
CREATE INDEX capture_grants ON captures(grant_hash) WHERE grant_hash!='';
CREATE INDEX capture_covers ON captures(cover_hash) WHERE cover_hash!='';
CREATE TABLE capture_sites (site TEXT PRIMARY KEY, until_ms INTEGER NOT NULL, failures INTEGER NOT NULL);
"""
DDL = (
    """
CREATE TABLE binding (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), scope TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)),
 contiguous INTEGER NOT NULL, received INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL CHECK(mode IN('live','stage','review'))
);
CREATE TABLE items (
 id TEXT PRIMARY KEY, rev INTEGER NOT NULL CHECK(rev>0), raw_url TEXT NOT NULL, canonical_url TEXT NOT NULL,
 kind TEXT NOT NULL, source TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
 manual TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', starred INTEGER NOT NULL DEFAULT 0,
 archived INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0, is_read INTEGER NOT NULL DEFAULT 0,
 finished INTEGER NOT NULL DEFAULT 0, progress INTEGER NOT NULL DEFAULT 0 CHECK(progress BETWEEN 0 AND 100),
 content_rev INTEGER NOT NULL DEFAULT 1, cooldown INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX recent ON items(deleted,archived,updated DESC,id);
CREATE TABLE tags (
 item TEXT NOT NULL REFERENCES items, tag TEXT NOT NULL, PRIMARY KEY(item,tag)
);
CREATE INDEX by_tag ON tags(tag,item);
CREATE TABLE evidence (
 item TEXT NOT NULL REFERENCES items, ver INTEGER NOT NULL, level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 3),
 kind TEXT NOT NULL, origin TEXT NOT NULL, rights TEXT NOT NULL, obtained INTEGER NOT NULL, title TEXT NOT NULL,
 author TEXT NOT NULL, published TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(item,ver)
);
CREATE TABLE analyses (
 item TEXT NOT NULL, ver INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(item,ver),
 FOREIGN KEY(item,ver) REFERENCES evidence(item,ver)
);
"""
    + CAPTURE_DDL
    + """
CREATE TABLE attachments (
 item TEXT NOT NULL REFERENCES items, name TEXT NOT NULL, sha256 TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY(item,name)
);
CREATE TABLE aliases (
 platform TEXT NOT NULL, kind TEXT NOT NULL, external_id TEXT NOT NULL, item TEXT NOT NULL REFERENCES items,
 PRIMARY KEY(platform,kind,external_id)
);
CREATE TABLE inbox (
 event_id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE CHECK(seq>0), original TEXT NOT NULL, received_at INTEGER NOT NULL,
 after_id TEXT, receipt TEXT
);
CREATE INDEX waiting ON inbox(after_id) WHERE receipt IS NULL;
CREATE INDEX applied_base ON inbox(json_extract(receipt,'$.item_id'),json_extract(receipt,'$.rev'))
 WHERE json_extract(receipt,'$.status')='applied';
CREATE TABLE conflicts (
 event_id TEXT PRIMARY KEY REFERENCES inbox, item TEXT NOT NULL, rev INTEGER NOT NULL,
 authority TEXT NOT NULL, proposed TEXT NOT NULL, resolved_by TEXT REFERENCES inbox
);
CREATE TABLE changes (
 cursor INTEGER PRIMARY KEY, entity TEXT NOT NULL, target TEXT NOT NULL, rev INTEGER NOT NULL
);
CREATE INDEX unresolved ON conflicts(item) WHERE resolved_by IS NULL;
CREATE TABLE profile (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), rev INTEGER NOT NULL, rules TEXT NOT NULL, edited INTEGER NOT NULL
);
CREATE TABLE signals (
 event_id TEXT PRIMARY KEY REFERENCES inbox, item TEXT NOT NULL REFERENCES items, kind TEXT NOT NULL, at INTEGER NOT NULL,
 withdrawn_by TEXT REFERENCES inbox
);
CREATE UNIQUE INDEX one_signal ON signals(item,kind) WHERE withdrawn_by IS NULL;
CREATE TABLE jobs (
 id TEXT PRIMARY KEY REFERENCES inbox, platform TEXT NOT NULL, status TEXT NOT NULL, rev INTEGER NOT NULL,
 until_ms INTEGER NOT NULL, result TEXT
);
CREATE TABLE legacy (
 name TEXT PRIMARY KEY, data BLOB NOT NULL, sha256 TEXT NOT NULL
);
CREATE TABLE legacy_ops (
 position INTEGER PRIMARY KEY, seq INTEGER NOT NULL UNIQUE, verb TEXT NOT NULL, disposition TEXT NOT NULL,
 candidate TEXT, original TEXT NOT NULL
);
"""
)


class Invalid(ValueError):
    """Public error codes only. Never include document contents in errors."""


def require(condition, code="invalid_value"):
    if not condition:
        raise Invalid(code)


def now():
    return time.time_ns() // 1_000_000


def encode(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_key")
    return obj


def decode(data):
    obj = json.loads(data, object_pairs_hook=_unique)
    encode(obj).encode("utf-8")  # Reject non-finite numbers and unpaired surrogates.
    return obj


def digest(data: bytes):
    return hashlib.sha256(data).hexdigest()


def durable(db):
    """Rollback journal durability verified on every open, including post-crash recovery."""
    require(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "unexpected_journal")
    db.execute("PRAGMA synchronous=EXTRA")
    require(db.execute("PRAGMA synchronous").fetchone()[0] == 3, "expected_extra")


def sync_dirs(*paths: Path):
    if os.name == "posix":
        for path in paths:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def write_private(path: Path, raw: bytes):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    sync_dirs(path.parent)


def string(value, limit=160, *, empty=False) -> str:
    require(isinstance(value, str) and "\x00" not in value and len(value) <= limit and (empty or value.strip()))
    return value


def ident(value) -> str:
    name = string(value)
    require(name.isprintable() and name.strip() == name and not name.startswith("@"), "invalid_id")
    return name


def number(value, low=0, high=2**53 - 1) -> int:
    require(type(value) is int and low <= value <= high, "invalid_integer")
    return value


def fields(obj, required, optional=()):
    require(isinstance(obj, dict) and set(required) <= obj.keys() <= set(required).union(optional), "invalid_fields")


def scope_key(scope):
    fields(scope, ("owner", "instance", "generation", "private"))
    require(scope["private"] is True, "private_only")
    for key in ("owner", "instance", "generation"):
        ident(scope[key])
    return encode(scope)


@contextmanager
def transaction(db: sqlite3.Connection, *, write=True):
    require(not db.in_transaction, "nested_transaction")
    with db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield


def handoff_id(binding):
    """Local-only marker. Dormant restores have enabled=0 but no handoff."""
    return binding["handoff_id"] if "handoff_id" in binding.keys() else None


def verify(db, scope, *, read_only=False):
    row = db.execute("SELECT * FROM binding").fetchone()
    require(row and row["mode"] != "stage" and row["scope"] == scope_key(scope), "unbound")
    if handoff_id(row):
        require(read_only and not row["enabled"], "handoff_read_only")
    else:
        require(row["enabled"], "unbound")
    return row


def sync_generation(binding):
    """Opaque queue destination derived from the verified installation and its local activation."""
    nonce = binding["activation"] if "activation" in binding.keys() else ""
    return digest(encode([binding["scope"], nonce]).encode())


def release_captures(db):
    """Invalidate old workers and refund only the reservation interrupted by a move."""
    db.execute(
        """UPDATE captures SET state='pending', due=0, lease=lease+1,
           attempts=max(0, attempts-1), fetch_attempts=max(0, fetch_attempts-(stage='fetch'))
           WHERE state='running' AND due>?""",
        (now(),),
    )


def rebind(db, scope, *, snapshot_sha256=None, pending=()):
    """Local installer's explicit confirmation after external re-verification. Never a Space action."""
    with transaction(db):
        row = db.execute("SELECT * FROM binding").fetchone()
        require(not handoff_id(row), "handoff_read_only")
        require(row["scope"] == scope_key(scope) and "activation" not in row.keys(), "wrong_restore_binding")
        require(not row["enabled"] or snapshot_sha256 is not None, "wrong_restore_binding")
        release_captures(db)
        # Local-only columns. A v1 portable binding never transports approval or a sync generation.
        db.execute("ALTER TABLE binding ADD COLUMN activation TEXT")
        db.execute("ALTER TABLE binding ADD COLUMN restored_from TEXT")
        if snapshot_sha256 is not None:
            # A local allowlist of unfinished intents at this exact cut. Never exported or copied forward.
            db.execute("CREATE TABLE restored_queue (sha256 TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO restored_queue VALUES(?)", ((sha,) for sha in pending))
        db.execute("UPDATE binding SET enabled=1, activation=?, restored_from=?", (uuid.uuid4().hex, snapshot_sha256))


def changed(db, entity, target, rev):
    db.execute("INSERT INTO changes(entity,target,rev) VALUES(?,?,?)", (entity, target, rev))


def _connect(path: Path, mode: str):
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA foreign_keys=ON")
    try:
        durable(db)
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def open_store(folder: Path):
    path = folder / FILE
    require(path.is_file() and not path.is_symlink(), "missing_installation")
    with closing(_connect(path, "rw")) as db:
        require(db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA, "unknown_schema")
        yield db


@contextmanager
def new_store(folder: Path):
    """Publish a complete database only after successful initialization or restoration."""
    folder.mkdir(mode=0o700, exist_ok=False)
    temp = folder / "creating.sqlite3"
    try:
        with closing(_connect(temp, "rwc")) as db:
            db.executescript(DDL)
            db.execute(f"PRAGMA user_version={SCHEMA}")
            with transaction(db):
                yield db
        os.rename(temp, folder / FILE)
    except BaseException:
        temp.unlink(missing_ok=True)
        folder.rmdir()
        raise
    sync_dirs(folder, folder.parent)


def install(folder: Path, scope, *, contiguous=False, stage=False):
    key = scope_key(scope)
    require(type(contiguous) is bool)
    with new_store(folder) as db:
        db.execute(
            "INSERT INTO binding(singleton,scope,enabled,contiguous,mode) VALUES(1,?,?,?,?)",
            (key, 1, int(contiguous), "stage" if stage else "live"),
        )
        db.execute("INSERT INTO profile VALUES(1,0,'{}',0)")
