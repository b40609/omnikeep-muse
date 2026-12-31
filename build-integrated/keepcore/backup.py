"""Portable, private plaintext snapshots. Only local schema and parameterized data are used on restore."""

import base64
import sqlite3
from contextlib import closing
from pathlib import Path

from .db import (
    DDL,
    SCHEMA,
    decode,
    digest,
    encode,
    fields,
    new_store,
    number,
    require,
    scope_key,
    transaction,
    write_private,
)
from .sync import matches

FORMAT = "omnikeep.authority"


def _catalog():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(DDL)
        return {
            name: list(db.execute(f"PRAGMA table_info({name})"))
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY rowid")
        }


CATALOG = _catalog()


def _snapshot(db):
    tables = {}
    for table, columns in CATALOG.items():
        order = ",".join(col[1] for col in columns if col[5])
        rows = []
        # Only the portable schema belongs in a snapshot, never local activation metadata.
        names = ",".join(col[1] for col in columns)
        for row in db.execute(f"SELECT {names} FROM {table} ORDER BY {order}"):
            rows.append([base64.b64encode(v).decode("ascii") if isinstance(v, bytes) else v for v in row])
        tables[table] = rows
    tables["binding"][0][2] = 0  # Activation is a local decision, never transferable.
    return {
        "format": FORMAT,
        "version": SCHEMA,
        "tables": tables,
        "cut": db.execute("SELECT coalesce(max(cursor),0) FROM changes").fetchone()[0],
    }


def _hash(data):
    return digest(encode(data).encode("utf-8"))


def _read(path: Path, suffix):
    require(path.suffix == suffix and not path.is_symlink() and path.is_file(), "backup_path")
    package = decode(path.read_bytes())
    fields(package, ("payload", "sha256"))
    require(package["sha256"] == _hash(package["payload"]), "damaged_backup")
    return package["payload"]


def _full(path: Path):
    payload = _read(path, ".okbackup")
    fields(payload, ("format", "version", "cut", "tables"))
    require(payload["format"] == FORMAT and number(payload["version"]) == SCHEMA, "unknown_snapshot")
    fields(payload["tables"], CATALOG)
    number(payload["cut"])
    return payload


def _check_link(before, after):
    require(
        before["tables"]["binding"][0][1] == after["tables"]["binding"][0][1] and before["cut"] <= after["cut"],
        "unrelated_snapshot",
    )
    for table in ("inbox", "changes", "legacy"):
        current = {row[0]: row for row in after["tables"][table]}
        for old in before["tables"][table]:
            new = current.get(old[0])
            require(
                new == old or (table == "inbox" and old[-1] is None and new and old[:-1] == new[:-1]),
                "diverged_snapshot",
            )


def backup(db, path: Path, *, base: Path | None = None):
    suffix = ".okdelta" if base else ".okbackup"
    require(path.suffix == suffix, "backup_suffix")
    with transaction(db, write=False):
        state = _snapshot(db)
    payload = state
    if base:
        parent = _full(base)
        _check_link(parent, state)
        payload = {
            "format": FORMAT + ".delta",
            "version": SCHEMA,
            "parent": _hash(parent),
            "target": _hash(state),
            "cut": state["cut"],
            "replace": {name: rows for name, rows in state["tables"].items() if rows != parent["tables"][name]},
        }
    raw = encode({"payload": payload, "sha256": _hash(payload)}).encode()
    write_private(path, raw)
    return {"cut": state["cut"], "snapshot_sha256": _hash(state), "bytes": len(raw)}


def _validate(db):
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "integrity")
    require(not db.execute("PRAGMA foreign_key_check").fetchone(), "references")
    binding = db.execute("SELECT * FROM binding").fetchone()
    require(binding and binding["enabled"] == 0 and db.execute("SELECT 1 FROM profile").fetchone(), "bad_installation")
    require(scope_key(decode(binding["scope"])) == binding["scope"], "invalid_scope")
    require(
        not db.execute("""SELECT 1 FROM items i LEFT JOIN evidence e ON i.id=e.item AND i.content_rev=e.ver
                             WHERE e.item IS NULL""").fetchone(),
        "missing_content",
    )
    for table in ("attachments", "legacy"):
        for raw, expected in db.execute(f"SELECT data,sha256 FROM {table}"):
            require(digest(raw) == expected, "blob_digest")
    for job in db.execute("""SELECT c.*,i.content_rev,e.body,e.level FROM captures c JOIN items i ON i.id=c.item
                             JOIN evidence e ON e.item=c.item AND e.ver=c.ver"""):
        require(job["ver"] == job["content_rev"] and job["stage"] in ("fetch", "summary"), "bad_capture")
        require(
            job["policy"] == 1
            and job["attempts"] >= 0
            and job["lease"] >= 0
            and job["fetch_attempts"] >= 0
            and job["requests"] >= 0,
            "bad_capture",
        )
        require((job["cover_kind"] in ("og", "screenshot") if job["cover"] else not job["cover_kind"]), "bad_capture")
        require(isinstance(decode(job["source"]), dict), "bad_capture")
        require((digest(job["cover"]) if job["cover"] else "") == job["cover_hash"], "blob_digest")
        if job["local_summary"]:
            local = decode(job["local_summary"])
            require(
                job["stage"] == "summary"
                and job["state"] == "complete"
                and job["level"] == 3
                and local["method"] == "extractive-v1"
                and local["content_rev"] == job["ver"]
                and local["quotes"]
                and isinstance(local["quotes"], list)
                and len(local["summary"]) < len(job["body"])
                and local["summary"] == "\n".join(local["quotes"])
                and all(q and q in job["body"] for q in local["quotes"]),
                "unsupported_quote",
            )
    for row in db.execute("SELECT * FROM inbox"):
        event = decode(row["original"])
        require(
            scope_key(event["scope"]) == binding["scope"]
            and event["event_id"] == row["event_id"]
            and event.get("after") == row["after_id"]
            and event["seq"] == row["seq"],
            "bad_intent",
        )
        if row["receipt"]:
            receipt = decode(row["receipt"])
            require(
                receipt["sha256"] == digest(row["original"].encode())
                and all(
                    receipt[k] == event[k] for k in ("scope", "event_id", "seq", "item_id", "action", "base_rev", "v")
                )
                and (receipt["status"] != "applied" or matches(event, receipt)),
                "bad_receipt",
            )


def restore(path: Path, folder: Path, *, delta: Path | None = None):
    state = _full(path)
    if delta:
        tail = _read(delta, ".okdelta")
        fields(tail, ("format", "version", "parent", "target", "cut", "replace"))
        require(
            tail["format"] == FORMAT + ".delta"
            and number(tail["version"]) == SCHEMA
            and tail["parent"] == _hash(state),
            "wrong_parent",
        )
        fields(tail["replace"], (), CATALOG)
        merged = {**state, "cut": number(tail["cut"]), "tables": {**state["tables"], **tail["replace"]}}
        require(tail["target"] == _hash(merged), "broken_chain")
        _check_link(state, merged)
        state = merged
    with new_store(folder) as db:
        for table, columns in CATALOG.items():
            rows = state["tables"][table]
            require(isinstance(rows, list), "invalid_rows")
            for row in rows:
                require(isinstance(row, list) and len(row) == len(columns), "invalid_row")
                values = [
                    base64.b64decode(v, validate=True) if col[2] == "BLOB" else v
                    for v, col in zip(row, columns, strict=True)
                ]
                db.execute(f"INSERT INTO {table} VALUES({','.join('?' for _ in columns)})", values)
        _validate(db)
        require(_hash(_snapshot(db)) == _hash(state), "restore_mismatch")
    return {"cut": state["cut"], "snapshot_sha256": _hash(state), "bound": False, "tables": len(CATALOG)}
