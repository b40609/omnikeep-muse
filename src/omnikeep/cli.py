"""Daemonless CLI (`ok` / `omnikeep` / `omnikeep-muse`) for OmniKeep v0.1."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .db import OmniKeepDB, default_home
from .dna import export_dna_card
from .fetcher import canonicalize_url, detect_source_type, fetch_url
from .importer import import_file
from .mcp_server import serve_stdio


def _out(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def _err(message: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
    else:
        print(f"Error: {message}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=str, default=argparse.SUPPRESS, help="Override SQLite DB path")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Force machine-readable JSON output")

    p = argparse.ArgumentParser(
        prog="ok",
        description="OmniKeep — Local-first second brain CLI",
        parents=[common],
    )
    p.add_argument("--version", action="version", version=f"omnikeep-muse {__version__}")

    sub = p.add_subparsers(dest="cmd", required=True)

    # add
    s_add = sub.add_parser("add", parents=[common], help="Save a URL or plain-text note")
    s_add.add_argument("target", nargs="?", default="", help="URL or note text")
    s_add.add_argument("--title", default="", help="Optional title")
    s_add.add_argument("--note", default="", help="Markdown note body")
    s_add.add_argument("--tags", default="", help="Comma-separated tags")
    s_add.add_argument("--source", default="", help="Source type override (web, note, image, email, etc.)")
    s_add.add_argument("--no-fetch", action="store_true", help="Do not fetch URL content over network")

    # search
    s_search = sub.add_parser("search", parents=[common], help="Search saved items (FTS5 trigram + LIKE AND + typo-tolerant fuzzy)")
    s_search.add_argument("query", help="Search keywords")
    s_search.add_argument("--limit", type=int, default=10)
    s_search.add_argument("--all", action="store_true", dest="include_archived", help="Include archived items")

    # get
    s_get = sub.add_parser("get", parents=[common], help="Show full item details")
    s_get.add_argument("item_id")

    # list
    s_list = sub.add_parser("list", parents=[common], help="List items")
    s_list.add_argument("--status", default="active", choices=["active", "archived"])
    s_list.add_argument("--tag", default=None)
    s_list.add_argument("--starred", action="store_true")
    s_list.add_argument("--pending-ai", action="store_true")
    s_list.add_argument("--limit", type=int, default=20)

    # tag
    s_tag = sub.add_parser("tag", parents=[common], help="Add or remove tags on an item")
    s_tag.add_argument("item_id")
    s_tag.add_argument("--add", default="", help="Comma-separated tags to add")
    s_tag.add_argument("--rm", default="", help="Comma-separated tags to remove")

    # star / archive / delete
    s_star = sub.add_parser("star", parents=[common], help="Star or unstar an item")
    s_star.add_argument("item_id")
    s_star.add_argument("--off", action="store_true")

    s_arch = sub.add_parser("archive", parents=[common], help="Archive an item")
    s_arch.add_argument("item_id")

    s_del = sub.add_parser("delete", parents=[common], help="Soft-delete (tombstone) an item and purge FTS")
    s_del.add_argument("item_id")

    # analyze (agent write-back)
    s_ana = sub.add_parser("analyze", parents=[common], help="Write AI summary/tags back to an item")
    s_ana.add_argument("item_id")
    s_ana.add_argument("--summary", required=True)
    s_ana.add_argument("--points", default="", help="Pipe-separated key points")
    s_ana.add_argument("--entities", default="", help="Comma-separated entities")
    s_ana.add_argument("--actions", default="", help="Pipe-separated action hints")
    s_ana.add_argument("--tags", default="", help="Comma-separated AI tags")
    s_ana.add_argument("--model", default="muse-native")

    # import
    s_imp = sub.add_parser("import", parents=[common], help="Import Pocket (.zip/.csv/.html) or browser bookmarks (.html)")
    s_imp.add_argument("file", help="Path to Pocket export or Netscape bookmarks HTML")
    s_imp.add_argument("--tags", default="", help="Extra comma-separated tags for all imported items")

    # dna
    s_dna = sub.add_parser("dna", parents=[common], help="Generate Reading DNA SVG + PNG-downloadable HTML card")
    s_dna.add_argument("--out", default="", help="Output SVG (or HTML) file path")
    s_dna.add_argument("--handle", default="My Second Brain", help="Display label on card")

    # audit-net
    s_net = sub.add_parser("audit-net", parents=[common], help="Inspect outbound network domains and request counts")
    s_net.add_argument("--hours", type=int, default=24)

    sub.add_parser("init", parents=[common], help="Initialize database")
    sub.add_parser("doctor", parents=[common], help="Check SQLite/FTS5 integrity and library health")

    # stats & mcp
    sub.add_parser("stats", parents=[common], help="Show knowledge base statistics")
    sub.add_parser("mcp", parents=[common], help="Run universal stdio MCP server")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path: str | None = getattr(args, "db", None)
    as_json: bool = bool(getattr(args, "json", False))

    if args.cmd == "mcp":
        serve_stdio(db_path)
        return 0

    try:
        with OmniKeepDB(db_path) as db:
            if args.cmd == "add":
                tags = [t.strip() for t in args.tags.split(",") if t.strip()]
                target = args.target.strip()
                note = args.note.strip()
                title = args.title.strip()
                is_url = target.startswith(("http://", "https://"))
                if is_url:
                    if args.no_fetch or note:
                        canonical, domain = canonicalize_url(target)
                        item_id, created = db.add_item(
                            title=title or domain,
                            raw_url=target,
                            canonical_url=canonical,
                            source_type=args.source or detect_source_type(domain, canonical),
                            domain=domain,
                            content_md=args.note,
                            tags=tags,
                            fetch_status="fetched" if note else "queued",
                        )
                    else:
                        fr = fetch_url(target, audit_cb=db.log_net_event)
                        item_id, created = db.add_item(
                            title=title or fr.title,
                            raw_url=target,
                            canonical_url=fr.canonical_url,
                            source_type=args.source or fr.source_type,
                            domain=fr.domain,
                            content_md=fr.content_md,
                            tags=tags,
                            fetch_status=fr.fetch_status,
                        )
                else:
                    if not target and not note and not title:
                        raise ValueError("Nothing to save: provide a URL, note text, or --note.")
                    body = args.note or args.target
                    item_id, created = db.add_item(
                        title=title or body.strip()[:60] or "Quick Note",
                        source_type=args.source or "note",
                        content_md=body,
                        tags=tags,
                        fetch_status="fetched",
                    )
                brief = db.item_brief(item_id) or {}
                payload: dict[str, Any] = {"item_id": item_id, "created": created, **brief}
                if brief.get("needs_analysis"):
                    payload["next_step"] = (
                        f"Save is NOT complete until analyzed: ok get {item_id} --json, "
                        f'then ok analyze {item_id} --summary "..." --points "p1|p2|p3" --tags "t1,t2"'
                    )
                _out(payload, as_json)
                return 0

            if args.cmd == "search":
                res = db.search(args.query, limit=args.limit, include_archived=args.include_archived)
                _out({"query": args.query, "count": len(res), "results": res}, as_json)
                return 0

            if args.cmd == "get":
                item = db.get_item(args.item_id)
                if not item:
                    _err(f"Not found: {args.item_id}", as_json)
                    return 1
                _out(item, as_json)
                return 0

            if args.cmd == "list":
                items = db.list_items(
                    status=args.status,
                    tag=args.tag,
                    starred_only=args.starred,
                    analysis_status="pending_analysis" if args.pending_ai else None,
                    limit=args.limit,
                )
                _out({"count": len(items), "items": items}, as_json)
                return 0

            if args.cmd == "tag":
                if args.add:
                    db.add_tags(args.item_id, [t for t in args.add.split(",") if t.strip()])
                if args.rm:
                    db.remove_tags(args.item_id, [t for t in args.rm.split(",") if t.strip()])
                _out({"item_id": args.item_id, "tags": db.get_tags(args.item_id)}, as_json)
                return 0

            if args.cmd == "star":
                ok = db.set_star(args.item_id, not args.off)
                _out({"ok": ok, "item_id": args.item_id, "starred": not args.off}, as_json)
                return 0 if ok else 1

            if args.cmd == "archive":
                ok = db.set_lifecycle(args.item_id, "archived")
                _out({"ok": ok, "item_id": args.item_id, "lifecycle_status": "archived"}, as_json)
                return 0 if ok else 1

            if args.cmd == "delete":
                ok = db.set_lifecycle(args.item_id, "tombstone")
                _out({"ok": ok, "item_id": args.item_id, "lifecycle_status": "tombstone"}, as_json)
                return 0 if ok else 1

            if args.cmd == "analyze":
                ok = db.submit_analysis(
                    args.item_id,
                    summary=args.summary,
                    key_points=[x.strip() for x in args.points.split("|") if x.strip()],
                    entities=[x.strip() for x in args.entities.split(",") if x.strip()],
                    action_hints=[x.strip() for x in args.actions.split("|") if x.strip()],
                    tags=[x.strip() for x in args.tags.split(",") if x.strip()],
                    model_tag=args.model,
                )
                _out({"ok": ok, "item_id": args.item_id}, as_json)
                return 0 if ok else 1

            if args.cmd == "import":
                extra = [t.strip() for t in args.tags.split(",") if t.strip()]
                summary = import_file(db, args.file, extra_tags=extra)
                _out(summary.__dict__, as_json)
                return 0

            if args.cmd == "dna":
                out_path = Path(args.out) if args.out else (default_home() / "exports" / "reading-dna.svg")
                dna = export_dna_card(db, out_path, handle=args.handle)
                svg_path = out_path.with_suffix(".svg") if out_path.suffix.lower() == ".html" else out_path
                html_path = out_path if out_path.suffix.lower() == ".html" else out_path.with_suffix(".html")
                _out(
                    {
                        "svg_path": str(svg_path),
                        "html_path": str(html_path),
                        "archetype": dna.archetype,
                        "total_items": dna.total_items,
                    },
                    as_json,
                )
                return 0

            if args.cmd == "audit-net":
                _out(db.audit_net(window_hours=args.hours), as_json)
                return 0

            if args.cmd == "init":
                _out({"ok": True, "db_path": str(db.db_path), **db.doctor()}, as_json)
                return 0

            if args.cmd == "doctor":
                _out(db.doctor(), as_json)
                return 0

            if args.cmd == "stats":
                _out(db.stats(), as_json)
                return 0
    except (ValueError, sqlite3.IntegrityError, FileNotFoundError, IsADirectoryError) as exc:
        _err(str(exc), as_json)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
