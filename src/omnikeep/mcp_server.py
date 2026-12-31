"""Universal stdio JSON-RPC 2.0 MCP Server (zero dependencies, zero Muse coupling).

Works day-1 with Claude Code, Cursor, Codex, and Meta Muse via `uvx omnikeep-muse==0.2.0rc1 mcp` or `ok mcp`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .db import OmniKeepDB
from .fetcher import canonicalize_url, detect_source_type, fetch_url

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_MAX_CHARS = 8000
VALID_LIST_STATUSES = frozenset({"active", "archived"})
VALID_ANALYSIS_STATUSES = frozenset({
    "indexed_only",
    "pending_analysis",
    "analyzing",
    "analyzed",
    "analysis_failed",
})

TOOLS: list[dict[str, Any]] = [
    {
        "name": "omnikeep_search",
        "description": (
            "Search the user's local OmniKeep second brain using FTS5 trigram + multi-term AND LIKE + typo-tolerant fuzzy fallback. "
            "Use this BEFORE researching, planning, or writing recommendations (Pre-Action Recall)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (supports 2-char CJK & English)."},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 100},
                "include_archived": {"type": "boolean", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "omnikeep_save",
        "description": "Save a URL or plain-text note into the local OmniKeep database with optional tags. A save is NOT complete until omnikeep_submit_analysis writes back summary + key points + tags; the response says needs_analysis when that step is still owed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Web URL to save (optional if saving a note)."},
                "title": {"type": "string", "description": "Optional explicit title."},
                "content_md": {"type": "string", "description": "Optional Markdown body or note text."},
                "tags": {"type": "array", "items": {"type": "string"}},
                "fetch": {"type": "boolean", "default": True, "description": "Fetch URL content if url is provided."},
                "source_type": {"type": "string", "description": "Optional explicit source_type override."},
            },
        },
    },
    {
        "name": "omnikeep_get",
        "description": "Retrieve content, AI summary, tags, and metadata for a specific item_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string"},
                "max_chars": {
                    "type": "integer",
                    "default": DEFAULT_MAX_CHARS,
                    "minimum": 1,
                    "description": "Maximum characters of content_md to return before truncating.",
                },
            },
            "required": ["item_id"],
        },
    },
    {
        "name": "omnikeep_list",
        "description": "List saved items filtered by status, tag, starred flag, or analysis_status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["active", "archived"], "default": "active"},
                "tag": {"type": "string"},
                "starred_only": {"type": "boolean", "default": False},
                "analysis_status": {"type": "string"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "omnikeep_submit_analysis",
        "description": "Write structured AI summary, key points, entities, action hints, and tags back to an item. Required to complete every save: summary, at least one key point, and at least one tag are enforced.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string"},
                "summary": {"type": "string"},
                "key_points": {"type": "array", "items": {"type": "string"}},
                "entities": {"type": "array", "items": {"type": "string"}},
                "action_hints": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "model_tag": {"type": "string", "default": "mcp-client"},
            },
            "required": ["item_id", "summary", "key_points"],
        },
    },
    {
        "name": "omnikeep_archive",
        "description": "Archive an item by item_id.",
        "inputSchema": {
            "type": "object",
            "properties": {"item_id": {"type": "string"}},
            "required": ["item_id"],
        },
    },
    {
        "name": "omnikeep_delete",
        "description": "Soft-delete (tombstone) an item and remove it from FTS search.",
        "inputSchema": {
            "type": "object",
            "properties": {"item_id": {"type": "string"}},
            "required": ["item_id"],
        },
    },
    {
        "name": "omnikeep_stats",
        "description": "Get database statistics, top tags, top domains, and SQLite FTS5 status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _clamp_limit(raw: Any, default: int) -> int:
    if raw is None:
        return default
    return max(1, min(100, int(raw)))


def handle_tool_call(db: OmniKeepDB, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object")

    if name == "omnikeep_search":
        results = db.search(
            str(args.get("query", "")),
            limit=_clamp_limit(args.get("limit"), 10),
            include_archived=bool(args.get("include_archived", False)),
        )
        return {"count": len(results), "results": results}

    if name == "omnikeep_save":
        url = args.get("url")
        title = str(args.get("title") or "")
        content_md = str(args.get("content_md") or "")
        tags = [str(t) for t in (args.get("tags") or [])]
        explicit_source = str(args["source_type"]).strip() if args.get("source_type") else ""
        do_fetch = bool(args.get("fetch", True))

        if url:
            if do_fetch and not content_md:
                fr = fetch_url(str(url), audit_cb=db.log_net_event)
                item_id, created = db.add_item(
                    title=title or fr.title,
                    raw_url=str(url),
                    canonical_url=fr.canonical_url,
                    source_type=explicit_source or fr.source_type,
                    domain=fr.domain,
                    content_md=fr.content_md,
                    tags=tags,
                    fetch_status=fr.fetch_status,
                )
            else:
                canonical, domain = canonicalize_url(str(url))
                item_id, created = db.add_item(
                    title=title or domain,
                    raw_url=str(url),
                    canonical_url=canonical,
                    source_type=explicit_source or detect_source_type(domain, canonical),
                    domain=domain,
                    content_md=content_md,
                    tags=tags,
                    fetch_status="fetched" if content_md else "queued",
                )
        else:
            if not title.strip() and not content_md.strip():
                raise ValueError("Provide at least one of url, title, or content_md")
            item_id, created = db.add_item(
                title=title or content_md[:60] or "Quick Note",
                source_type=explicit_source or "note",
                content_md=content_md,
                tags=tags,
                fetch_status="fetched",
            )
        brief = db.item_brief(item_id) or {}
        result: dict[str, Any] = {"item_id": item_id, "created": created, **brief}
        if brief.get("needs_analysis"):
            result["next_step"] = (
                "Save is NOT complete: read it with omnikeep_get, then call "
                "omnikeep_submit_analysis with summary + key_points + tags."
            )
        return result

    if name == "omnikeep_get":
        item = db.get_item(str(args["item_id"]))
        if not item:
            raise ValueError(f"Item not found: {args['item_id']}")
        max_chars_raw = args.get("max_chars", DEFAULT_MAX_CHARS)
        if max_chars_raw is not None:
            max_chars = max(1, int(max_chars_raw))
            full_len = len(item.get("content_md", ""))
            if full_len > max_chars:
                item["content_md"] = item["content_md"][:max_chars]
                item["content_truncated"] = True
                item["content_total_chars"] = full_len
            else:
                item["content_truncated"] = False
        return item

    if name == "omnikeep_list":
        status = str(args.get("status", "active"))
        if status not in VALID_LIST_STATUSES:
            raise ValueError(f"Invalid status: {status} (allowed: active, archived)")
        analysis_status = args.get("analysis_status")
        if analysis_status is not None and str(analysis_status) not in VALID_ANALYSIS_STATUSES:
            raise ValueError(f"Invalid analysis_status: {analysis_status}")
        items = db.list_items(
            status=status,
            tag=args.get("tag"),
            starred_only=bool(args.get("starred_only", False)),
            analysis_status=analysis_status,
            limit=_clamp_limit(args.get("limit"), 20),
        )
        return {"count": len(items), "items": items}

    if name == "omnikeep_submit_analysis":
        item_id = str(args.get("item_id") or "").strip()
        if not item_id:
            raise ValueError("item_id is required for omnikeep_submit_analysis")
        ok = db.submit_analysis(
            item_id,
            summary=str(args.get("summary") or ""),
            key_points=args.get("key_points"),
            entities=args.get("entities"),
            action_hints=args.get("action_hints"),
            tags=args.get("tags"),
            model_tag=str(args.get("model_tag", "mcp-client")),
        )
        if not ok:
            raise ValueError(f"Item not found: {args['item_id']}")
        return {"ok": True, "item_id": args["item_id"]}

    if name == "omnikeep_archive":
        item_id = str(args["item_id"])
        ok = db.set_lifecycle(item_id, "archived")
        if not ok:
            raise ValueError(f"Item not found: {item_id}")
        return {"ok": True, "item_id": item_id, "lifecycle_status": "archived"}

    if name == "omnikeep_delete":
        item_id = str(args["item_id"])
        ok = db.set_lifecycle(item_id, "tombstone")
        if not ok:
            raise ValueError(f"Item not found: {item_id}")
        return {"ok": True, "item_id": item_id, "lifecycle_status": "tombstone"}

    if name == "omnikeep_stats":
        return db.stats()

    raise ValueError(f"Unknown tool: {name}")


def handle_rpc_message(db: OmniKeepDB, msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error: expected JSON object"},
        }

    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        params = {}

    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "initialize":
        client_ver = params.get("protocolVersion")
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "omnikeep-muse", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            payload = handle_tool_call(db, tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            # Keep actionable validation messages, including migration hints.
            message = str(exc)
        except (sqlite3.Error, OSError) as exc:
            # Keep paths, query text and tool arguments out of logs and replies.
            logging.getLogger(__name__).error("MCP tool failed (%s)", type(exc).__name__)
            message = "Storage or I/O failure"
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": f"Error: {message}"}],
                "isError": True,
            },
        }

    if msg_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


def serve_stdio(db_path: Path | str | None = None) -> None:
    with OmniKeepDB(db_path) as db:
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue
            resp = handle_rpc_message(db, msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def main() -> None:
    serve_stdio()


if __name__ == "__main__":
    main()
