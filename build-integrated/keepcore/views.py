"""Private read model. Every response is read at a single SQLite snapshot."""

import base64
from datetime import datetime, timezone
from typing import Any

from .db import (
    CAPTURE_SCHEDULE,
    decode,
    fields,
    ident,
    number,
    require,
    string,
    sync_generation as _generation,
    transaction,
    verify,
)
from .profile import export_profile
from .sync import base_event

SELECT = (
    CAPTURE_SCHEDULE
    + """
SELECT i.*,e.title,e.author,e.published,e.body,e.level,e.kind AS proof_kind,e.origin,e.rights,e.obtained,
       a.data AS analysis,c.stage,c.state AS capture_state,c.attempts,c.reason,c.next_ms,c.updated AS capture_updated,
       c.requests,c.fetch_attempts,c.source AS capture_source,c.local_summary,c.cover_kind,c.cover_hash
FROM items i JOIN evidence e ON e.item=i.id AND e.ver=i.content_rev
LEFT JOIN analyses a ON a.item=i.id AND a.ver=i.content_rev
LEFT JOIN scheduled c ON c.item=i.id AND c.ver=i.content_rev
"""
)
VIEWS = {"library": "i.archived=0", "archived": "i.archived=1", "starred": "i.starred=1", "all": "1"}


def card(db, r, *, detail=False):
    analysis = decode(r["analysis"]) if r["analysis"] else None
    local = decode(r["local_summary"]) if r["local_summary"] else None
    # Keep RC5's portable image category while exposing the actual source to readers.
    source = decode(r["capture_source"]) if (detail or r["cover_hash"]) and r["capture_source"] else None
    cover_kind = {"oembed-thumbnail": "oembed", "post-media": "media", "text-card": "text-card"}.get(
        (source or {}).get("cover_method", ""), r["cover_kind"]
    )
    capture = None
    if r["stage"]:
        if r["capture_state"] == "retry":
            message = "已儲存，稍後自動重試"
        elif r["capture_state"] == "stopped":
            message = "已儲存，僅取得來源節錄" if r["level"] == 2 else "已儲存原連結，目前無法取得內容"
            if r["level"] == 0 and r["reason"] == "robots":
                message = "已儲存原連結，站方禁止自動讀取，無法產生摘要"
            if r["level"] == 2 and r["reason"] == "transcript_required":
                message = "已儲存影片簡介，未取得完整逐字稿，無法產生摘要"
            if r["level"] == 1:
                message = "已儲存，僅取得標題等基本資料"
                if r["reason"] == "transcript_required":
                    message = "已儲存影片標題，未取得完整逐字稿，無法產生摘要"
            if r["level"] == 3:
                message = "已儲存原文，目前無法產生摘要"
        elif r["capture_state"] == "complete":
            message = "已儲存，摘要完成" if analysis or local else "已儲存原文"
        elif r["stage"] == "summary":
            message = "已儲存原文，正在整理摘要"
        else:
            message = "已儲存，正在取得內容"
        capture = dict(
            stage=r["stage"],
            state=r["capture_state"],
            attempts=r["attempts"],
            reason=r["reason"],
            message=message,
            updated_ms=r["capture_updated"],
            requests=r["requests"],
            fetch_attempts=r["fetch_attempts"],
            next_ms=r["next_ms"] if r["capture_state"] in {"pending", "retry", "running"} else None,
        )
    item = r["id"]
    tags = [t[0] for t in db.execute("SELECT tag FROM tags WHERE item=? ORDER BY tag", (item,))]
    data = {
        "id": item,
        "rev_seq": r["rev"],
        "url": r["raw_url"],
        "canonical_url": r["canonical_url"],
        "title": r["manual"] or r["title"],
        "kind": r["kind"],
        "author": r["author"],
        "published": r["published"],
        "cover": {"kind": cover_kind, "sha256": r["cover_hash"]} if r["cover_hash"] else None,
        "capture": capture,
        "summary": (analysis or local or {}).get("summary"),
        "summary_method": "muse" if analysis else "extractive-v1" if local else None,
        "analysis_status": "ready" if analysis else ("eligible" if r["level"] == 3 else "needs_content"),
        "tags": tags,
        "saved": True,
        "starred": bool(r["starred"]),
        "archived": bool(r["archived"]),
        "read": bool(r["is_read"]),
        "finished": bool(r["finished"]),
        "read_progress_pct": r["progress"],
        "source": r["source"],
        "created": datetime.fromtimestamp(r["created"] / 1000, timezone.utc).isoformat(),
        "evidence_level": f"L{r['level']}",
        "content_rev": r["content_rev"],
        "lifecycle_status": "archived" if r["archived"] else "active",
    }
    if detail:
        data.update(
            content=r["body"],
            analysis=analysis,
            local_summary=local,
            provenance=source,
            note=r["note"],
            feedback=dict(
                db.execute(
                    """SELECT kind,event_id FROM signals
                         WHERE item=? AND withdrawn_by IS NULL AND kind IN ('like','dislike','skip')""",
                    (item,),
                )
            ),
            cooldown_until_ms=r["cooldown"],
            evidence={
                "kind": r["proof_kind"],
                "origin": r["origin"],
                "rights": r["rights"],
                "obtained_at_ms": r["obtained"],
            },
            conflicts=[
                dict(c)
                for c in db.execute(
                    """SELECT event_id,rev,authority,proposed FROM conflicts
                WHERE item=? AND resolved_by IS NULL ORDER BY event_id""",
                    (item,),
                )
            ],
            attachments=[
                dict(a)
                for a in db.execute(
                    "SELECT name,sha256,length(data) AS bytes FROM attachments WHERE item=? ORDER BY name", (item,)
                )
            ],
        )
    return data


def _item(db, item, *, detail=False):
    row = db.execute(SELECT + " WHERE i.id=?", (ident(item),)).fetchone()
    require(row, "missing_item")
    if row["deleted"]:
        return {"id": item, "rev_seq": row["rev"], "lifecycle_status": "deleted"}
    return card(db, row, detail=detail)


def _library(db, view="library", q="", tag="", limit=50, offset=0):
    require(string(view) in VIEWS, "invalid_view")
    params = {
        "q": string(q, 500, empty=True).casefold(),
        "tag": string(tag, 80, empty=True),
        "limit": number(limit, 1, 100),
        "offset": number(offset),
    }
    db.create_function("fold", 1, str.casefold, deterministic=True)
    where = (
        " WHERE i.deleted=0 AND "
        + VIEWS[view]
        + """
    AND (:tag='' OR EXISTS(SELECT 1 FROM tags t WHERE t.item=i.id AND t.tag=:tag))
    AND (:q='' OR instr(fold(i.manual),:q) OR instr(fold(e.title),:q) OR instr(fold(i.note),:q)
         OR instr(fold(i.raw_url),:q) OR instr(fold(i.canonical_url),:q) OR instr(fold(e.author),:q)
         OR instr(fold(e.body),:q) OR EXISTS(SELECT 1 FROM tags t WHERE t.item=i.id AND instr(fold(t.tag),:q)))"""
    )
    total = db.execute("SELECT COUNT(*) FROM (" + SELECT + where + ")", params).fetchone()[0]
    rows = db.execute(SELECT + where + " ORDER BY i.updated DESC,i.id LIMIT :limit OFFSET :offset", params)
    return {"total": total, "items": [card(db, r) for r in rows]}


def _job(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (ident(job_id),)).fetchone()
    require(row, "missing_job")
    return {
        "job_id": job_id,
        "rev": row["rev"],
        "job_status": row["status"],
        "result": decode(row["result"]) if row["result"] else None,
    }


def _changes(db, binding, after=0, limit=50, sync_generation=None):
    generation = _generation(binding)
    if sync_generation is not None or after:
        require(sync_generation == generation, "resync_required")
    require(number(after) <= db.execute("SELECT coalesce(max(cursor),0) FROM changes").fetchone()[0], "resync_required")
    rows = db.execute(
        "SELECT * FROM changes WHERE cursor>? ORDER BY cursor LIMIT ?", (number(after), number(limit, 1, 100))
    ).fetchall()
    changes = []
    for row in rows:
        change = dict(row)
        if row["entity"] == "item":
            data = _item(db, row["target"])
            change["conflict_count"] = db.execute(
                "SELECT count(*) FROM conflicts WHERE item=? AND resolved_by IS NULL", (row["target"],)
            ).fetchone()[0]
        elif row["entity"] == "profile":
            data = export_profile(db)
        else:
            data = _job(db, row["target"])
        changes.append({**change, "current": data})
    return {"changes": changes, "next": rows[-1]["cursor"] if rows else after, "sync_generation": generation}


def read(db, scope, method: str, **params) -> dict[str, Any]:
    with transaction(db, write=False):
        binding = verify(db, scope, read_only=True)
        if method == "library":
            fields(params, (), ("view", "q", "tag", "limit", "offset"))
            return _library(db, **params)
        if method == "detail":
            fields(params, ("id",))
            detail = _item(db, params["id"], detail=True)
            if detail.get("saved"):
                # Bind the editor to the version it actually displayed, even if another
                # writer commits before the client can issue a separate basis request.
                detail["base_event"] = base_event(db, detail["id"], detail["rev_seq"])
            return detail
        if method == "basis":
            fields(params, ("id",))
            item = params["id"]
            rev = export_profile(db)["rev"] if item == "@profile" else _item(db, item)["rev_seq"]
            return {"sync_generation": _generation(binding), "base_rev": rev, "base_event": base_event(db, item, rev)}
        if method in ("share", "download"):
            fields(params, ("id",))
            item = _item(db, params["id"], detail=True)
            require(item.get("saved"), "deleted")
            if method == "share":
                require(item["url"], "no_link")
                return {"title": item["title"], "url": item["url"]}
            blocks = [item[k] for k in ("title", "url", "note", "content") if item[k]]
            return {"media_type": "text/plain; charset=utf-8", "text": "\n\n".join(blocks)}
        if method == "changes":
            fields(params, (), ("after", "limit", "sync_generation"))
            return _changes(db, binding, **params)
        if method == "job":
            fields(params, ("job_id",))
            return _job(db, params["job_id"])
        if method == "attachment":
            fields(params, ("id", "name"))
            row = db.execute(
                """SELECT a.name,a.sha256,a.data FROM attachments a JOIN items i ON i.id=a.item
                              WHERE i.id=? AND a.name=? AND i.deleted=0""",
                (ident(params["id"]), ident(params["name"])),
            ).fetchone()
            require(row, "missing_attachment")
            return {
                "name": row["name"],
                "sha256": row["sha256"],
                "base64": base64.b64encode(row["data"]).decode("ascii"),
            }
        if method == "receipt":
            fields(params, ("event_id",))
            row = db.execute("SELECT receipt FROM inbox WHERE event_id=?", (ident(params["event_id"]),)).fetchone()
            return {"receipt": decode(row[0]) if row and row[0] else None, "received": row is not None}
        if method == "alias":
            fields(params, ("platform", "kind", "external_id"))
            row = db.execute(
                "SELECT item FROM aliases WHERE platform=? AND kind=? AND external_id=?",
                tuple(ident(params[k]) for k in ("platform", "kind", "external_id")),
            ).fetchone()
            return {"id": row[0] if row else None}
        fields(params, ())
        if method == "profile":
            return export_profile(db)
        if method == "tags":
            return {
                "tags": [
                    r[0]
                    for r in db.execute("""SELECT DISTINCT tag FROM tags t
                         JOIN items i ON i.id=t.item WHERE i.deleted=0 ORDER BY tag""")
                ]
            }
        require(method == "state", "unknown_method")
        return {
            "mode": binding["mode"],
            "sync_generation": _generation(binding),
            "received_through": binding["received"] if binding["contiguous"] else None,
            "change_cursor": db.execute("SELECT coalesce(max(cursor),0) FROM changes").fetchone()[0],
            "waiting": db.execute("SELECT count(*) FROM inbox WHERE receipt IS NULL").fetchone()[0],
        }
