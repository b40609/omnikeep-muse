"""A per-private-instance sidecar. Never initialize or migrate an existing database."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from keepcore.db import durable, sync_dirs

from .policy import key

SCHEMA = """
CREATE TABLE identity(binding TEXT PRIMARY KEY, version INTEGER);
CREATE TABLE sources(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, url TEXT UNIQUE, host TEXT, active INTEGER,
 due INTEGER, last_ok INTEGER, status TEXT, attempts INTEGER DEFAULT 0, failures INTEGER DEFAULT 0,
 lease INTEGER DEFAULT 0, etag TEXT DEFAULT '', modified TEXT DEFAULT '', cursor TEXT DEFAULT '',
 gap INTEGER DEFAULT 0, completed INTEGER DEFAULT 0
);
CREATE INDEX due_sources ON sources(active,due,lease);
CREATE TABLE entries(
 source TEXT REFERENCES sources, guid TEXT, id TEXT UNIQUE, revision INTEGER,
 first_ms INTEGER, updated_ms INTEGER, document TEXT, PRIMARY KEY(source,guid)
);
CREATE TABLE attempts(
 source TEXT REFERENCES sources, generation INTEGER, started INTEGER, ended INTEGER, status TEXT,
 bytes INTEGER, added INTEGER DEFAULT 0, edited INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0,
 PRIMARY KEY(source,generation)
);
CREATE INDEX daily ON attempts(started);
CREATE TABLE batches(
 id TEXT PRIMARY KEY, planned_ms INTEGER, arm TEXT, profile_rev INTEGER, pool TEXT
);
CREATE TABLE slots(
 batch TEXT REFERENCES batches, pos INTEGER, item TEXT, canonical TEXT, source TEXT,
 features TEXT, lane TEXT, score REAL, why TEXT, revision INTEGER, grade TEXT,
 PRIMARY KEY(batch,pos), UNIQUE(batch,item)
);
CREATE TABLE events(
 id TEXT PRIMARY KEY, batch TEXT, item TEXT, action TEXT, at INTEGER, target TEXT,
 FOREIGN KEY(batch,item) REFERENCES slots(batch,item), FOREIGN KEY(target) REFERENCES events
);
CREATE UNIQUE INDEX one_view ON events(batch,item) WHERE action='exposure';
CREATE UNIQUE INDEX one_undo ON events(target) WHERE target IS NOT NULL;
CREATE INDEX by_time ON events(at);
"""


def encode(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def binding(scope: dict) -> str:
    parts = {"owner", "instance", "generation"}
    if (
        scope.keys() != parts | {"private"}
        or scope["private"] is not True
        or not all(isinstance(scope[k], str) and scope[k].strip() and scope[k].isprintable() for k in parts)
    ):
        raise ValueError("unbound")
    return key(encode(scope))


@contextmanager
def store(scope: dict, folder: Path | None = None, *, create=False):
    bound = binding(scope)
    uri = ":memory:"
    if folder is not None:
        path = folder / "subscriptions.sqlite3"
        if create:
            folder.mkdir(mode=0o700, exist_ok=False)
            path.touch(mode=0o600, exist_ok=False)
        if not path.is_file() or path.is_symlink():
            raise ValueError("missing_sidecar")
        uri = path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if folder is not None:
            durable(db)
        if folder is None or create:
            db.executescript(SCHEMA)
            with db:
                db.execute("INSERT INTO identity VALUES (?,1)", (bound,))
            if folder is not None:
                sync_dirs(folder, folder.parent)
        if not db.execute("SELECT 1 FROM identity WHERE binding=? AND version=1", (bound,)).fetchone():
            raise ValueError("unbound")
        yield db


@contextmanager
def transaction(db: sqlite3.Connection):
    if db.in_transaction:
        # The VM may own the outer transaction (e.g. slot plan + immutable batch response).
        db.execute("SAVEPOINT subfeed_call")
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK TO subfeed_call")
            raise
        finally:
            db.execute("RELEASE subfeed_call")
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield
