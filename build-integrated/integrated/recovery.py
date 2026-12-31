"""Portable plaintext backup. Only the built-in schemas are executed, never SQL from the package."""

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from keepcore import backup, db as core, sync
from keepcore.db import decode, digest, encode, fields, number, require, write_private
from subfeed import store as side

from .dispatch import event_id
from .permissions import apply_changes
from .storage import (
    ADAPTER,
    PENDING,
    SCOPE_FILE,
    check_queued,
    init_side,
    lease,
    mark_ready,
    prepare,
    publish,
    verify_ready,
    verify_side,
)

FORMAT = "omnikeep.private-vm"


def checksum(obj):
    return digest(encode(obj).encode())


def catalog():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(side.SCHEMA + ADAPTER)
        return {
            name: len(list(conn.execute(f"PRAGMA table_info({name})")))
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY rowid")
        }


TABLES = catalog()


def _tables(db):
    return {name: [list(r) for r in db.execute(f"SELECT * FROM {name} ORDER BY rowid")] for name in TABLES}


def _audit(authority, db, scope):
    verify_side(db, scope)
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "side_integrity")
    require(not db.execute("PRAGMA foreign_key_check").fetchone(), "side_references")
    row = authority.execute("SELECT scope,mode FROM binding").fetchone()
    require(tuple(row) == (core.scope_key(scope), "live"), "wrong_restore_binding")
    for step in db.execute("SELECT * FROM dispatch"):
        event = decode(step["event"])
        eid = event_id(step["intent"], step["step"])
        require(event["event_id"] == eid and event["seq"] == step["seq"] and event["scope"] == scope, "bad_mapping")
        original = sync.validate(event)
        record = authority.execute("SELECT original,receipt FROM inbox WHERE event_id=?", (eid,)).fetchone()
        # Either side may have committed first when a worker stopped. Never invent a receipt.
        if record:
            require(record["original"] == original, "event_mismatch")
        if step["receipt"]:
            require(record and step["receipt"] == record["receipt"], "receipt_mismatch")
        if step["reflection"] in {"applied", "duplicate"}:
            require(db.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone(), "missing_reflection")


def snapshot(vm, path: Path):
    vm.check()
    require(path.suffix == ".okvm", "backup_suffix")
    # open_vm's exclusive lease spans both snapshots, including any work left by an interrupted process.
    with core.transaction(vm.authority, write=False), core.transaction(vm.feed, write=False):
        state, tables = _cut(vm)
    with TemporaryDirectory(dir=path.parent, prefix=".omnikeep-backup-") as tmp:
        staged = Path(tmp) / "snapshot.part"
        meta = _stage(staged, state, tables)
        publish(staged, path)
    return meta


def _cut(vm):
    _audit(vm.authority, vm.feed, vm.scope)
    for row in vm.feed.execute(PENDING, (0,)):
        check_queued(vm.authority, vm.scope, row["original"])
    return backup._snapshot(vm.authority), _tables(vm.feed)


def _stage(staged, state, tables):
    payload = {"format": FORMAT, "version": 2, "authority": state, "feed": tables}
    sha = checksum(payload)
    raw = encode({"payload": payload, "sha256": sha}).encode()
    # Both backup and handoff verify the private file before its single atomic publication.
    write_private(staged, raw)
    require(not staged.is_symlink() and staged.read_bytes() == raw, "damaged_backup")
    return {
        "sha256": sha,
        "cut": state["cut"],
        "core_sha256": checksum(state),
        "feed_sha256": checksum(tables),
        "core_tables": len(state["tables"]),
        "feed_tables": len(tables),
    }


def handoff(vm, path: Path):
    """Freeze the source at the cut. Never publish a usable destination before commit."""
    vm.check(write=True)
    require(path.suffix == ".okvm", "backup_suffix")
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    handoff_id = uuid.uuid4().hex
    with TemporaryDirectory(dir=path.parent, prefix=".omnikeep-handoff-") as tmp:
        staged = Path(tmp) / "cut.tmp"
        with core.transaction(vm.authority), side.transaction(vm.feed):
            binding = core.verify(vm.authority, vm.scope)
            core.release_captures(vm.authority)
            # Keep the v1 portable schema unchanged. Older clients also refuse enabled=0.
            if "handoff_id" not in binding.keys():
                vm.authority.execute("ALTER TABLE binding ADD COLUMN handoff_id TEXT")
            vm.authority.execute("UPDATE binding SET enabled=0, handoff_id=?", (handoff_id,))
            meta = _stage(staged, *_cut(vm))
        # A crash or publication error here leaves a read-only, re-exportable source.
        vm.set_query_only(True)
        publish(staged, path)
    return {**meta, "handoff_id": handoff_id}


def cancel_handoff(vm, confirmed_id):
    """Only the operator can confirm that no other copy has been activated."""
    current = core.handoff_id(vm.check())
    require(current and current == confirmed_id, "handoff_mismatch")
    authority, changes = vm.frozen_source or (vm.authority, [])
    authority.execute("PRAGMA query_only=OFF")
    try:
        with core.transaction(authority):
            updated = authority.execute(
                "UPDATE binding SET enabled=1, handoff_id=NULL WHERE enabled=0 AND handoff_id=?", (current,)
            )
            require(updated.rowcount == 1, "handoff_mismatch")
            apply_changes(authority, changes)
            core.release_captures(authority)
        vm.authority = authority
        vm.frozen_source = None
    finally:
        if vm.frozen_source:
            authority.execute("PRAGMA query_only=ON")
        vm.set_query_only(bool(core.handoff_id(vm.check())))
    return {"active": True, "handoff_id": None}


def _readback(folder, scope, sha):
    verify_ready(folder)
    for name, data in (("verified", sha.encode()), (SCOPE_FILE, encode(scope).encode())):
        marker = folder / name
        require(marker.is_file() and not marker.is_symlink() and marker.read_bytes() == data, "unverified_restore")


def _check_cut(authority, db, scope, sha):
    _audit(authority, db, scope)
    state = backup._snapshot(authority)
    payload = {"format": FORMAT, "version": 2, "authority": state, "feed": _tables(db)}
    if checksum(payload) == sha:
        return
    # A converted RC4 restore is still pinned to the caller's original v1 digest.
    # Only the two empty tables added during import may be absent from that cut.
    for table in core.CAPTURE_TABLES:
        require(state["tables"].pop(table) == [], "restore_changed")
    state["version"] = payload["version"] = 1
    require(checksum(payload) == sha, "restore_changed")


def _read_snapshot(path: Path, expected_sha256: str | None = None):
    require(path.suffix == ".okvm" and path.is_file() and not path.is_symlink(), "backup_path")
    package = decode(path.read_bytes())
    fields(package, ("payload", "sha256"))
    payload = package["payload"]
    sha = checksum(payload)
    require(sha == package["sha256"] and (expected_sha256 is None or sha == expected_sha256), "damaged_backup")
    fields(payload, ("format", "version", "authority", "feed"))
    version = number(payload["version"])
    require(payload["format"] == FORMAT and version in (1, 2), "unknown_snapshot")
    state, tables = payload["authority"], payload["feed"]
    fields(tables, TABLES)
    fields(state, ("format", "version", "tables", "cut"))
    require(state["format"] == backup.FORMAT and number(state["version"]) == version, "unknown_snapshot")
    number(state["cut"])
    if version == 1:
        fields(state["tables"], backup.CATALOG.keys() - set(core.CAPTURE_TABLES))
        state["tables"].update({name: [] for name in core.CAPTURE_TABLES})
        state["version"] = core.SCHEMA
    fields(state["tables"], backup.CATALOG)
    rows = state["tables"]["binding"]
    require(isinstance(rows, list) and len(rows) == 1, "invalid_binding")
    row = rows[0]
    require(isinstance(row, list) and len(row) == len(backup.CATALOG["binding"]), "invalid_binding")
    scope = decode(row[1])
    require(core.scope_key(scope) == row[1] and row[2] == 0 and row[5] == "live", "invalid_binding")
    return state, tables, scope, sha


def inspect_backup(path: Path):
    """Extract only the identity and cut. The digest does not authenticate the sender."""
    state, _, scope, sha = _read_snapshot(path)
    return {"scope": scope, "sha256": sha, "cut": state["cut"]}


def restore(path: Path, folder: Path, *, expected_sha256: str, expected_scope=None):
    require(isinstance(expected_sha256, str), "damaged_backup")
    state, tables, scope, _ = _read_snapshot(path, expected_sha256)
    if expected_scope is not None:
        require(core.scope_key(scope) == core.scope_key(expected_scope), "wrong_restore_binding")
    if folder.exists() or folder.is_symlink():
        # Publication succeeded but its response was lost. Only an identical, still dormant cut
        # may acknowledge a retry. Never merge into or replace a pre-existing directory.
        if folder.is_symlink() or not (folder / "verified").is_file():
            raise FileExistsError(folder)
        with lease(folder), core.open_store(folder / "core") as authority, side.store(scope, folder / "feed") as db:
            binding = authority.execute("SELECT * FROM binding").fetchone()
            if binding["enabled"] or core.handoff_id(binding):
                raise FileExistsError(folder)
            _readback(folder, scope, expected_sha256)
            _check_cut(authority, db, scope, expected_sha256)
        return {"bound": False, "cut": state["cut"], "core_sha256": checksum(state), "feed_sha256": checksum(tables)}
    with TemporaryDirectory(dir=folder.parent, prefix=".omnikeep-restore-") as tmp:
        staged = Path(tmp) / "vm"
        prepare(staged)
        full = Path(tmp) / "core.okbackup"
        write_private(full, encode({"payload": state, "sha256": checksum(state)}).encode())
        result = backup.restore(full, staged / "core")
        with side.store(scope, staged / "feed", create=True) as db:
            init_side(db, scope)
            with side.transaction(db):
                db.execute("PRAGMA defer_foreign_keys=ON")
                for name, count in TABLES.items():
                    if name in {"identity", "adapter"}:
                        continue  # Remain locally bound. The readback digest must still match.
                    for row in tables[name]:
                        require(isinstance(row, list) and len(row) == count, "invalid_row")
                        db.execute(f"INSERT INTO {name} VALUES({','.join('?' for _ in row)})", row)
        core.write_private(staged / SCOPE_FILE, encode(scope).encode())
        write_private(staged / "verified", expected_sha256.encode())
        mark_ready(staged)
        # Reopen both committed databases and reread all markers before exposing the final name.
        with lease(staged), core.open_store(staged / "core") as authority, side.store(scope, staged / "feed") as db:
            _readback(staged, scope, expected_sha256)
            require(not authority.execute("SELECT enabled FROM binding").fetchone()[0], "already_bound")
            _check_cut(authority, db, scope, expected_sha256)
        publish(staged, folder)
    return {
        "bound": False,
        "cut": result["cut"],
        "core_sha256": result["snapshot_sha256"],
        "feed_sha256": checksum(tables),
    }


def rebind(folder: Path, scope, *, expected_sha256: str):
    """Local decision only, after independent re-verification of the original private identity."""
    with lease(folder), core.open_store(folder / "core") as authority, side.store(scope, folder / "feed") as db:
        _readback(folder, scope, expected_sha256)
        binding = authority.execute("SELECT * FROM binding").fetchone()
        require(not core.handoff_id(binding), "handoff_read_only")
        if binding["enabled"] and "activation" in binding.keys():
            # The activation response may have been lost. Legitimate later edits need not match the cut.
            core.verify(authority, scope)
            verify_side(db, scope)
            require(
                "restored_from" in binding.keys() and binding["restored_from"] == expected_sha256, "unverified_restore"
            )
            return
        # An old CLI may have committed enabled=1 without a generation. Adopt it only if
        # the entire independently supplied cut still matches, including both stores.
        _check_cut(authority, db, scope, expected_sha256)
        pending = (digest(r["original"].encode()) for r in db.execute(PENDING, (0,)))
        core.rebind(authority, scope, snapshot_sha256=expected_sha256, pending=pending)
