"""Per-item grants issued by the local host, outside the portable database."""

import sqlite3
from contextlib import closing, contextmanager

from keepcore import db
from keep_extract import preview
from .storage import private


def grant_path(folder, item):
    return folder / ("capture-" + db.digest(item.encode()) + ".json")


def authorization(folder, vm, item, url):
    path = grant_path(folder, item)
    try:
        if not path.exists():
            return {}
        private(path)
        if path.stat().st_size > 2_097_152:
            return {}
        policy = db.decode(path.read_bytes())
        if (
            policy["destination"] == vm.destination
            and policy["item"] == item
            and policy["url_sha256"] == db.digest(url.encode())
            and db.number(policy["expires_ms"]) > db.now()
            and policy["allow"] is True
        ):
            return policy
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        pass
    return {}


def fingerprint(policy):
    return db.digest(db.encode(policy).encode()) if policy else ""


def _changes(folder, vm, *, frozen):
    """Check before exposing licensed data, including the first read after a restore.

    A stopped link can resume only with a different, valid grant. A grant never
    authorizes fetching a different version, a deleted item or a different VM.
    """
    c = vm.authority
    where = "c.grant_hash!=''"
    if not frozen and next(folder.glob("capture-*.json"), None):
        where += """ OR (c.stage='fetch' AND c.state='stopped'
                     AND (c.reason IN ('approval_required','permission_changed') OR i.source=:preview))"""
    rows = c.execute(
        f"""SELECT c.item,c.ver,c.grant_hash,c.updated,i.raw_url,i.rev,i.deleted,e.level
        FROM captures c JOIN items i ON i.id=c.item JOIN evidence e ON e.item=c.item AND e.ver=c.ver
        WHERE {where}""",
        {"preview": preview.SOURCE},
    ).fetchall()
    for row in rows:
        current = fingerprint(authorization(folder, vm, row["item"], row["raw_url"]))
        if current == row["grant_hash"]:
            continue
        yield row, "" if frozen else current


@contextmanager
def revoked_view(folder, vm):
    """Keep the cut immutable. Only a revoked grant needs a private, redacted read view."""
    changes = list(_changes(folder, vm, frozen=True))
    if not changes:
        yield
        return
    with closing(sqlite3.connect(":memory:")) as view:
        vm.authority.backup(view)
        view.row_factory = sqlite3.Row
        view.execute("PRAGMA foreign_keys=ON")
        view.execute("PRAGMA trusted_schema=OFF")
        with db.transaction(view):
            apply_changes(view, changes, frozen=True)
        view.execute("PRAGMA query_only=ON")
        vm.frozen_source = (vm.authority, changes)
        vm.authority = view
        yield


def reconcile(folder, vm):
    changes = list(_changes(folder, vm, frozen=False))
    if changes:
        with db.transaction(vm.authority):
            apply_changes(vm.authority, changes)


def apply_changes(c, changes, *, frozen=False):
    for row, current in changes:
        item, ver = row["item"], row["ver"]
        # A repeated redacted export of the same cut must have the same digest.
        now = row["updated"] if frozen else db.now()
        purge = bool(row["grant_hash"] and row["level"])
        if purge:
            c.execute(
                "INSERT INTO evidence VALUES(?,?,0,'original','user','personal',?,'','','','')",
                (item, ver + 1, now),
            )
            c.execute("UPDATE items SET content_rev=? WHERE id=?", (ver + 1, item))
        resume = bool(current and not row["deleted"])
        c.execute(
            """UPDATE captures SET ver=?,stage='fetch',state=?,grant_hash=?,lease=lease+1,attempts=0,
                       updated=?,due=0,reason=?,source='{}',cover=X'',cover_kind='',cover_hash='',local_summary=NULL
                       WHERE item=?""",
            (
                ver + int(purge),
                "pending" if resume else "stopped",
                current,
                now,
                "deleted" if row["deleted"] else "" if resume else "permission_changed",
                item,
            ),
        )
        if purge:
            c.execute("DELETE FROM analyses WHERE item=? AND ver=?", (item, ver))
            c.execute("DELETE FROM evidence WHERE item=? AND ver=?", (item, ver))
        db.changed(c, "item", item, row["rev"])
