"""One private VM directory. All integrated readers/writers take the same local lease."""

import ctypes
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

from keepcore import db as core
from subfeed import store as side

SCOPE_FILE = "local.json"
READY = b"omnikeep.integrated.v1"
# The cached result may still need updating after a crash following the dispatch commit.
PENDING = """SELECT i.rowid,i.* FROM intents i WHERE i.rowid>? AND
    (i.result IS NULL OR json_extract(i.result,'$.reflection')='exposure_required') ORDER BY i.rowid"""


def check_queued(authority, scope, original):
    """Never forward another account's intent, or accept a late insert tagged with an old generation."""
    binding = core.verify(authority, scope, read_only=True)
    pinned = core.decode(original).get("_destination")
    if pinned == core.sync_generation(binding):
        return
    if "activation" not in binding.keys():
        core.require(pinned is None, "resync_required")  # Local v1 queue predating destination metadata.
        return
    core.require(
        authority.execute("SELECT 1 FROM restored_queue WHERE sha256=?", (core.digest(original.encode()),)).fetchone(),
        "resync_required",
    )


# Fixed protocol values shared by dispatch, failure review and the downgrade guard.
TERMINAL_REFLECTIONS = ("inactive_signal", "before_exposure", "target_required_or_unexpected", "not_planned")
TERMINAL_REFLECTIONS_SQL = ", ".join(f"'{reason}'" for reason in TERMINAL_REFLECTIONS)
FAILED = f"""result IS NOT NULL AND (json_extract(result,'$.status') IN
    ('tombstone','conflict','rejected','refused','blocked_dependency')
    OR json_extract(result,'$.reflection') IN ({TERMINAL_REFLECTIONS_SQL}))
    AND json_extract(original,'$.stream') != 'vm'"""
UNRESOLVED = FAILED + " AND json_extract(result,'$._acknowledged') IS NULL"


# Lives with the subscription state so plans, signals and source changes can commit atomically.
ADAPTER = """
CREATE TABLE adapter(version INTEGER PRIMARY KEY, binding TEXT NOT NULL);
CREATE TABLE intents(id TEXT PRIMARY KEY, original TEXT NOT NULL, result TEXT);
CREATE TABLE dispatch(
 seq INTEGER PRIMARY KEY, intent TEXT REFERENCES intents, step TEXT, event TEXT UNIQUE,
 receipt TEXT, reflection TEXT, UNIQUE(intent,step)
);
CREATE TABLE plans(batch TEXT PRIMARY KEY REFERENCES batches, options TEXT, snapshot TEXT, epochs TEXT);
CREATE TABLE epochs(source TEXT PRIMARY KEY REFERENCES sources, n INTEGER NOT NULL);
CREATE TRIGGER source_changed AFTER UPDATE OF active ON sources WHEN NEW.active != OLD.active BEGIN
 INSERT INTO epochs VALUES(NEW.id,1) ON CONFLICT(source) DO UPDATE SET n=n+1;
END;
CREATE TABLE provenance(
 intent TEXT PRIMARY KEY REFERENCES intents, source TEXT, entry TEXT, revision INTEGER,
 original_url TEXT, obtained_ms INTEGER, outcome TEXT
);
"""


def private(path: Path, *, directory=False):
    core.require(not path.is_symlink() and (path.is_dir() if directory else path.is_file()), "missing_private_path")
    if os.name == "posix":
        info = path.stat()
        core.require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "private_permissions")


def local_scope(scope):
    core.scope_key(scope)
    core.require(scope["owner"].startswith("local:") and scope["generation"] == "local-v1", "local_only")
    return scope


def identity(path):
    private(path)
    return local_scope(core.decode(path.read_bytes()))


def bound(folder):
    private(folder, directory=True)
    for part in ("core", "feed"):
        private(folder / part, directory=True)
    for part in ("core/authority.sqlite3", "feed/subscriptions.sqlite3", "lease.sqlite3", "READY"):
        private(folder / part)
    return identity(folder / SCOPE_FILE)


def prepare(folder: Path):
    folder.mkdir(mode=0o700, exist_ok=False)
    core.write_private(folder / "lease.sqlite3", b"")
    core.sync_dirs(folder.parent)


def mark_ready(folder: Path):
    core.sync_dirs(folder / "core", folder / "feed", folder, folder.parent)
    core.write_private(folder / "READY", READY)


def verify_ready(folder: Path):
    marker = folder / "READY"
    core.require(marker.is_file() and not marker.is_symlink() and marker.read_bytes() == READY, "incomplete_install")


def linux_rename(staged: Path, folder: Path, *, exchange=False):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    # AT_FDCWD, RENAME_EXCHANGE or RENAME_NOREPLACE
    if rename(-100, os.fsencode(staged), -100, os.fsencode(folder), 2 if exchange else 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def publish(staged: Path, folder: Path):
    """Atomically refuse even a concurrent empty destination. POSIX rename alone may replace it."""
    if os.name == "nt":
        staged.rename(folder)
    elif sys.platform == "linux":
        linux_rename(staged, folder)
    else:
        raise OSError("unsupported_atomic_publish")
    core.sync_dirs(folder.parent, staged.parent)


def init_side(db, scope):
    db.executescript(ADAPTER)
    with side.transaction(db):
        db.execute("INSERT INTO adapter VALUES(1,?)", (side.binding(scope),))


def verify_side(db, scope):
    key = side.binding(scope)
    for table in ("identity", "adapter"):
        rows = db.execute(f"SELECT binding,version FROM {table}").fetchall()
        core.require(len(rows) == 1 and tuple(rows[0]) == (key, 1), "wrong_sidecar")


@contextmanager
def lease(folder: Path):
    path = folder / "lease.sqlite3"
    core.require(not folder.is_symlink() and path.is_file() and not path.is_symlink(), "missing_vm")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        yield


@contextmanager
def open_vm(folder: Path, scope: dict, *, create=False):
    from .vm import VM
    from .permissions import reconcile, revoked_view

    # Take a copy. The caller must obtain this binding independently of the intents.
    scope = core.decode(core.scope_key(scope))
    if create:
        prepare(folder)
        core.install(folder / "core", scope)
    with lease(folder), core.open_store(folder / "core") as authority:
        binding = core.verify(authority, scope, read_only=True)
        core.require(binding["mode"] == "live", "inactive_core")
        with side.store(scope, folder / "feed", create=create) as feed:
            if create:
                init_side(feed, scope)
            verify_side(feed, scope)
            if create:
                mark_ready(folder)
            verify_ready(folder)
            if (folder / "verified").exists():
                core.require("activation" in binding.keys(), "activation_required")
            vm = VM(authority, feed, scope)
            if core.handoff_id(binding):
                vm.set_query_only(True)
                with revoked_view(folder, vm):
                    yield vm
            else:
                reconcile(folder, vm)
                yield vm
