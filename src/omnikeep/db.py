"""SQLite storage engine for OmniKeep v0.1 (WAL, FTS5 trigram + LIKE AND fallback)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

MIN_TRIGRAM_SQLITE = (3, 34, 0)
SCHEMA_VERSION = 1

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_NON_CJK_WORD_RE = re.compile(r"[A-Za-z0-9_']+")


def now_ms() -> int:
    return int(time.time() * 1000)


def new_item_id() -> str:
    """Time-ordered UUID-like identifier (stdlib-only, sortable by millisecond)."""
    ts = now_ms()
    rand_hex = uuid.uuid4().hex[:20]
    return f"{ts:012x}-7{rand_hex[:3]}-8{rand_hex[3:6]}-{rand_hex[6:18]}"


def normalize_tag(tag: str) -> str:
    cleaned = unicodedata.normalize("NFC", tag).strip().lower()
    cleaned = "-".join(cleaned.split())
    return cleaned[:64]


def count_words(text: str) -> int:
    """Count words accurately for both CJK characters and whitespace-delimited scripts."""
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    stripped = _CJK_RE.sub(" ", text)
    latin_count = len(_NON_CJK_WORD_RE.findall(stripped))
    return cjk_count + latin_count


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


EXCERPT_MAX_CHARS = 400
FUZZY_META_SCAN_LIMIT = 2000
FUZZY_CONTENT_CANDIDATE_LIMIT = 150
FUZZY_TIME_BUDGET_S = 0.25
FUZZY_MAX_ANCHOR_HITS = 40

_EXCERPT_SKIP_RE = re.compile(
    r"^(skip to (main )?content|navigation menu|sign in|sign up|log in|"
    r"subscribe|advertisement|cookie|menu|search)\b",
    re.IGNORECASE,
)
_TABLE_SEP_RE = re.compile(r"^\|?[\s:\-]+\|[\s\|:\-]*$")


def truncate_excerpt(text: str, limit: int = EXCERPT_MAX_CHARS) -> str:
    """Uniformly truncate an excerpt or AI summary so it never exceeds ``limit`` chars."""
    if not text:
        return ""
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return cleaned[:limit]
    cut = cleaned[:limit]
    for sep in ("。", ". ", "！", "？", "; ", "；"):
        idx = cut.rfind(sep)
        if idx >= limit * 0.5:
            candidate = cut[: idx + len(sep)].strip()
            if len(candidate) <= limit:
                return candidate
    prefix = cleaned[: limit - 1]
    if " " in prefix and prefix.rfind(" ") >= (limit - 1) * 0.5:
        prefix = prefix.rsplit(" ", 1)[0]
    return prefix.rstrip() + "…"


def _effective_excerpt(ai_summary: str | None, stored_excerpt: str | None) -> str:
    raw = ai_summary if ai_summary else (stored_excerpt or "")
    return truncate_excerpt(raw, EXCERPT_MAX_CHARS)


def make_excerpt(content_md: str, limit: int = EXCERPT_MAX_CHARS) -> str:
    """First meaningful prose of the content — never nav chrome or raw Markdown syntax.

    Used only until analysis lands; afterwards the truncated AI summary is the excerpt.
    """
    if not content_md:
        return ""
    parts: list[str] = []
    in_fence = False
    for raw_line in content_md.splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        if line.startswith("#") or line.startswith("|") or line.startswith("!["):
            continue
        line = re.sub(r"^[-*>]\s+", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = line.replace("`", "").strip()
        if len(line) < 25 or _EXCERPT_SKIP_RE.match(line):
            continue
        parts.append(line)
        if sum(len(p) for p in parts) >= limit:
            break
    text = " ".join(parts).strip()
    if not text:
        # Clean fallback for pure code/table/heading notes without dumping raw Markdown markers.
        fallback_parts: list[str] = []
        for raw_line in content_md.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("```") or _TABLE_SEP_RE.match(line):
                continue
            line = re.sub(r"^#{1,6}\s+", "", line)
            line = re.sub(r"^[-*+>]\s+", "", line)
            line = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", line)
            line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
            line = line.replace("|", " ").replace("`", "")
            line = " ".join(line.split()).strip()
            if line and not _EXCERPT_SKIP_RE.match(line):
                fallback_parts.append(line)
            if sum(len(p) for p in fallback_parts) >= limit * 2:
                break
        text = " ".join(fallback_parts).strip()
    return truncate_excerpt(text, limit)


def default_home() -> Path:
    return Path(os.environ.get("OMNIKEEP_HOME", "~/.omnikeep")).expanduser()


def default_db_path() -> Path:
    return default_home() / "data" / "omnikeep.db"


class OmniKeepDB:
    """Daemonless SQLite store with WAL, BEGIN IMMEDIATE transactions, FTS5 trigram, and net audit logging."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.trigram_enabled: bool = False
        self.conn = self._connect()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -32000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Acquire a BEGIN IMMEDIATE write transaction (supports nesting for batch imports)."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        else:
            if self.conn.in_transaction:
                self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "OmniKeepDB":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _check_trigram_support(self) -> bool:
        if sqlite3.sqlite_version_info < MIN_TRIGRAM_SQLITE:
            return False
        try:
            probe = sqlite3.connect(":memory:")
            probe.execute("CREATE VIRTUAL TABLE _t USING fts5(a, tokenize='trigram case_sensitive 0')")
            probe.close()
            return True
        except sqlite3.OperationalError:
            return False

    def _init_schema(self) -> None:
        self.trigram_enabled = self._check_trigram_support()
        tokenizer = "trigram case_sensitive 0" if self.trigram_enabled else "unicode61"

        self.conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version         INTEGER PRIMARY KEY,
                applied_at_ms   INTEGER NOT NULL,
                trigram_enabled INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS items (
                rowid               INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id             TEXT NOT NULL UNIQUE,
                source_type         TEXT NOT NULL DEFAULT 'web' CHECK (source_type IN (
                                        'web', 'youtube', 'x_post', 'threads', 'github',
                                        'pdf', 'note', 'image', 'email', 'bookmark'
                                    )),
                raw_url             TEXT,
                canonical_url       TEXT,
                canonical_url_hash  TEXT UNIQUE,
                content_sha256      TEXT,
                title               TEXT NOT NULL DEFAULT '',
                author              TEXT NOT NULL DEFAULT '',
                domain              TEXT NOT NULL DEFAULT '',
                language            TEXT NOT NULL DEFAULT 'und',
                published_at_ms     INTEGER,
                content_md          TEXT NOT NULL DEFAULT '',
                excerpt             TEXT NOT NULL DEFAULT '',
                word_count          INTEGER NOT NULL DEFAULT 0,
                media_meta_json     TEXT NOT NULL DEFAULT '{{}}',

                -- Muse / Agent AI structured analysis fields
                ai_summary          TEXT NOT NULL DEFAULT '',
                ai_key_points_json  TEXT NOT NULL DEFAULT '[]',
                ai_entities_json    TEXT NOT NULL DEFAULT '[]',
                ai_action_hints_json TEXT NOT NULL DEFAULT '[]',
                ai_model_tag        TEXT NOT NULL DEFAULT '',
                analyzed_at_ms      INTEGER,

                -- Orthogonal FSM axes
                fetch_status        TEXT NOT NULL DEFAULT 'queued' CHECK (fetch_status IN (
                                        'queued', 'fetching', 'fetched', 'fetch_blocked', 'fetch_failed'
                                    )),
                analysis_status     TEXT NOT NULL DEFAULT 'pending_analysis' CHECK (analysis_status IN (
                                        'indexed_only', 'pending_analysis', 'analyzing', 'analyzed', 'analysis_failed'
                                    )),
                lifecycle_status    TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle_status IN (
                                        'active', 'archived', 'tombstone'
                                    )),

                title_override      TEXT,
                read_state          TEXT NOT NULL DEFAULT 'unread' CHECK (read_state IN ('unread', 'reading', 'read')),
                read_progress_pct   INTEGER NOT NULL DEFAULT 0 CHECK (read_progress_pct BETWEEN 0 AND 100),
                is_starred          INTEGER NOT NULL DEFAULT 0 CHECK (is_starred IN (0, 1)),

                rev_seq             INTEGER NOT NULL DEFAULT 0,
                created_at_ms       INTEGER NOT NULL,
                updated_at_ms       INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_items_lifecycle ON items(lifecycle_status, updated_at_ms DESC);
            CREATE INDEX IF NOT EXISTS idx_items_analysis ON items(analysis_status, created_at_ms);
            CREATE INDEX IF NOT EXISTS idx_items_domain ON items(domain);
            CREATE INDEX IF NOT EXISTS idx_items_rev_seq ON items(rev_seq);

            CREATE TABLE IF NOT EXISTS item_tags (
                item_id         TEXT NOT NULL REFERENCES items(item_id) ON DELETE CASCADE,
                tag_norm        TEXT NOT NULL,
                is_deleted      INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
                updated_at_ms   INTEGER NOT NULL,
                PRIMARY KEY (item_id, tag_norm)
            );
            CREATE INDEX IF NOT EXISTS idx_tags_active ON item_tags(tag_norm, item_id) WHERE is_deleted = 0;

            -- Alias table for deduped client item IDs
            CREATE TABLE IF NOT EXISTS item_id_alias (
                client_item_id    TEXT PRIMARY KEY,
                canonical_item_id TEXT NOT NULL REFERENCES items(item_id) ON DELETE CASCADE,
                created_at_ms     INTEGER NOT NULL
            );

            -- External-content FTS5 projection table
            CREATE TABLE IF NOT EXISTS items_fts_source (
                item_rowid      INTEGER PRIMARY KEY REFERENCES items(rowid) ON DELETE CASCADE,
                title           TEXT NOT NULL DEFAULT '',
                ai_summary      TEXT NOT NULL DEFAULT '',
                content_md      TEXT NOT NULL DEFAULT '',
                tags_flat       TEXT NOT NULL DEFAULT ''
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
                title,
                ai_summary,
                content_md,
                tags_flat,
                content='items_fts_source',
                content_rowid='item_rowid',
                tokenize='{tokenizer}'
            );

            CREATE TRIGGER IF NOT EXISTS trg_fts_source_ai AFTER INSERT ON items_fts_source BEGIN
                INSERT INTO items_fts(rowid, title, ai_summary, content_md, tags_flat)
                VALUES (new.item_rowid, new.title, new.ai_summary, new.content_md, new.tags_flat);
            END;

            CREATE TRIGGER IF NOT EXISTS trg_fts_source_ad AFTER DELETE ON items_fts_source BEGIN
                INSERT INTO items_fts(items_fts, rowid, title, ai_summary, content_md, tags_flat)
                VALUES ('delete', old.item_rowid, old.title, old.ai_summary, old.content_md, old.tags_flat);
            END;

            CREATE TRIGGER IF NOT EXISTS trg_fts_source_au AFTER UPDATE ON items_fts_source BEGIN
                INSERT INTO items_fts(items_fts, rowid, title, ai_summary, content_md, tags_flat)
                VALUES ('delete', old.item_rowid, old.title, old.ai_summary, old.content_md, old.tags_flat);
                INSERT INTO items_fts(rowid, title, ai_summary, content_md, tags_flat)
                VALUES (new.item_rowid, new.title, new.ai_summary, new.content_md, new.tags_flat);
            END;

            -- Outbound network audit table (domain & request counts)
            CREATE TABLE IF NOT EXISTS net_audit_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms           INTEGER NOT NULL,
                domain          TEXT NOT NULL,
                method          TEXT NOT NULL,
                bytes_recv      INTEGER NOT NULL,
                http_status     INTEGER NOT NULL,
                purpose         TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_net_audit_window ON net_audit_log(domain, ts_ms DESC);
            """
        )
        with self.transaction():
            self.conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at_ms, trigram_enabled) VALUES (?, ?, ?)",
                (SCHEMA_VERSION, now_ms(), 1 if self.trigram_enabled else 0),
            )

    def _next_rev(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(rev_seq), 0) AS m FROM items").fetchone()
        return int(row["m"]) + 1

    def _rebuild_fts(self, item_id: str) -> None:
        row = self.conn.execute(
            "SELECT rowid, title, title_override, ai_summary, content_md, lifecycle_status FROM items WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        if not row:
            return
        if row["lifecycle_status"] == "tombstone":
            self.conn.execute("DELETE FROM items_fts_source WHERE item_rowid = ?", (row["rowid"],))
            return

        tags = [
            r["tag_norm"]
            for r in self.conn.execute(
                "SELECT tag_norm FROM item_tags WHERE item_id = ? AND is_deleted = 0 ORDER BY tag_norm",
                (item_id,),
            ).fetchall()
        ]
        eff_title = row["title_override"] or row["title"]
        self.conn.execute(
            """
            INSERT INTO items_fts_source(item_rowid, title, ai_summary, content_md, tags_flat)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_rowid) DO UPDATE SET
                title = excluded.title,
                ai_summary = excluded.ai_summary,
                content_md = excluded.content_md,
                tags_flat = excluded.tags_flat
            """,
            (row["rowid"], eff_title, row["ai_summary"], row["content_md"], " ".join(tags)),
        )

    def add_item(
        self,
        *,
        title: str = "",
        raw_url: str | None = None,
        canonical_url: str | None = None,
        source_type: str = "web",
        domain: str = "",
        author: str = "",
        content_md: str = "",
        tags: list[str] | None = None,
        fetch_status: str = "fetched",
        analysis_status: str = "pending_analysis",
        lifecycle_status: str = "active",
        read_state: str = "unread",
        created_at_ms: int | None = None,
        media_meta: dict[str, Any] | None = None,
        client_item_id: str | None = None,
    ) -> tuple[str, bool]:
        """Insert or deduplicate an item. Revives tombstoned items on re-add. Returns (item_id, created_new)."""
        ts = created_at_ms or now_ms()
        url_hash = (
            hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()
            if canonical_url
            else None
        )

        with self.transaction():
            if client_item_id:
                aliased = self.resolve_item_id(client_item_id)
                if aliased != client_item_id:
                    existing_alias = self.conn.execute(
                        "SELECT lifecycle_status FROM items WHERE item_id = ?",
                        (aliased,),
                    ).fetchone()
                    if existing_alias and existing_alias["lifecycle_status"] == "tombstone":
                        self.conn.execute(
                            "UPDATE items SET lifecycle_status = ?, updated_at_ms = ?, rev_seq = ? WHERE item_id = ?",
                            (lifecycle_status, now_ms(), self._next_rev(), aliased),
                        )
                    if tags:
                        self._upsert_tags_in_tx(aliased, tags, ts)
                    self._rebuild_fts(aliased)
                    return aliased, False

            if url_hash:
                existing = self.conn.execute(
                    "SELECT item_id, content_md, title, ai_summary, lifecycle_status FROM items WHERE canonical_url_hash = ?",
                    (url_hash,),
                ).fetchone()
                if existing:
                    item_id = existing["item_id"]
                    was_tombstone = existing["lifecycle_status"] == "tombstone"
                    if tags:
                        self._upsert_tags_in_tx(item_id, tags, ts)

                    should_update_content = bool(content_md) and (
                        was_tombstone
                        or len(existing["content_md"]) <= 200
                        or len(content_md) >= 0.3 * len(existing["content_md"])
                    )

                    if should_update_content:
                        excerpt = _effective_excerpt(existing["ai_summary"], make_excerpt(content_md))
                        self.conn.execute(
                            """
                            UPDATE items SET
                                title = CASE WHEN ? != '' THEN ? ELSE title END,
                                content_md = ?,
                                excerpt = ?,
                                word_count = ?,
                                content_sha256 = ?,
                                fetch_status = ?,
                                lifecycle_status = CASE WHEN lifecycle_status = 'tombstone' THEN ? ELSE lifecycle_status END,
                                updated_at_ms = ?,
                                rev_seq = ?
                            WHERE item_id = ?
                            """,
                            (
                                title,
                                title,
                                content_md,
                                excerpt,
                                count_words(content_md),
                                hashlib.sha256(content_md.encode("utf-8")).hexdigest(),
                                fetch_status,
                                lifecycle_status,
                                now_ms(),
                                self._next_rev(),
                                item_id,
                            ),
                        )
                    elif was_tombstone:
                        self.conn.execute(
                            """
                            UPDATE items SET
                                title = CASE WHEN ? != '' THEN ? ELSE title END,
                                lifecycle_status = ?,
                                updated_at_ms = ?,
                                rev_seq = ?
                            WHERE item_id = ?
                            """,
                            (
                                title,
                                title,
                                lifecycle_status,
                                now_ms(),
                                self._next_rev(),
                                item_id,
                            ),
                        )

                    if client_item_id and client_item_id != item_id:
                        self._record_alias_in_tx(client_item_id, item_id, ts)
                    self._rebuild_fts(item_id)
                    return item_id, False

            item_id = client_item_id or new_item_id()
            excerpt = make_excerpt(content_md)
            content_sha = hashlib.sha256(content_md.encode("utf-8")).hexdigest() if content_md else None
            rev = self._next_rev()

            self.conn.execute(
                """
                INSERT INTO items(
                    item_id, source_type, raw_url, canonical_url, canonical_url_hash,
                    content_sha256, title, author, domain, content_md, excerpt, word_count,
                    media_meta_json, fetch_status, analysis_status, lifecycle_status,
                    read_state, rev_seq, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    source_type,
                    raw_url,
                    canonical_url,
                    url_hash,
                    content_sha,
                    title or (canonical_url or "Untitled Note"),
                    author,
                    domain,
                    content_md,
                    excerpt,
                    count_words(content_md),
                    json.dumps(media_meta or {}, ensure_ascii=False),
                    fetch_status,
                    analysis_status,
                    lifecycle_status,
                    read_state,
                    rev,
                    ts,
                    ts,
                ),
            )
            if tags:
                self._upsert_tags_in_tx(item_id, tags, ts)
            self._rebuild_fts(item_id)
            return item_id, True

    def _upsert_tags_in_tx(self, item_id: str, tags: list[str], ts: int) -> None:
        for raw_tag in tags:
            norm = normalize_tag(raw_tag)
            if not norm:
                continue
            self.conn.execute(
                """
                INSERT INTO item_tags(item_id, tag_norm, is_deleted, updated_at_ms)
                VALUES (?, ?, 0, ?)
                ON CONFLICT(item_id, tag_norm) DO UPDATE SET
                    is_deleted = 0,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (item_id, norm, ts),
            )

    def add_tags(self, item_id: str, tags: list[str]) -> list[str]:
        item_id = self.resolve_item_id(item_id)
        ts = now_ms()
        with self.transaction():
            self._upsert_tags_in_tx(item_id, tags, ts)
            self.conn.execute(
                "UPDATE items SET updated_at_ms = ?, rev_seq = ? WHERE item_id = ?",
                (ts, self._next_rev(), item_id),
            )
            self._rebuild_fts(item_id)
        return self.get_tags(item_id)

    def remove_tags(self, item_id: str, tags: list[str]) -> list[str]:
        item_id = self.resolve_item_id(item_id)
        ts = now_ms()
        with self.transaction():
            for raw_tag in tags:
                norm = normalize_tag(raw_tag)
                if not norm:
                    continue
                self.conn.execute(
                    "UPDATE item_tags SET is_deleted = 1, updated_at_ms = ? WHERE item_id = ? AND tag_norm = ?",
                    (ts, item_id, norm),
                )
            self.conn.execute(
                "UPDATE items SET updated_at_ms = ?, rev_seq = ? WHERE item_id = ?",
                (ts, self._next_rev(), item_id),
            )
            self._rebuild_fts(item_id)
        return self.get_tags(item_id)

    def get_tags(self, item_id: str) -> list[str]:
        item_id = self.resolve_item_id(item_id)
        rows = self.conn.execute(
            "SELECT tag_norm FROM item_tags WHERE item_id = ? AND is_deleted = 0 ORDER BY tag_norm",
            (item_id,),
        ).fetchall()
        return [r["tag_norm"] for r in rows]

    def submit_analysis(
        self,
        item_id: str,
        *,
        summary: str,
        key_points: list[str] | None = None,
        entities: list[str] | None = None,
        action_hints: list[str] | None = None,
        tags: list[str] | None = None,
        model_tag: str = "agent-native",
    ) -> bool:
        """Write analysis back. A save is not complete until this lands.

        Quality gate: summary, at least one key point, and at least one tag
        (new or already on the item) are required — a summary-only write-back
        is exactly how v0.1 ended up showing raw page chrome as excerpts.
        On success the excerpt becomes the summary.
        """
        summary = (summary or "").strip()
        points = [str(x).strip() for x in (key_points or []) if str(x).strip()]
        clean_tags = [t for t in (tags or []) if normalize_tag(str(t))]
        if not summary:
            raise ValueError(
                "analysis gate (v0.2+): summary is required. "
                'Migration: pass summary="..." in MCP omnikeep_submit_analysis '
                'or --summary "..." in CLI `ok analyze`.'
            )
        if not points:
            raise ValueError(
                "analysis gate (v0.2+): at least one key point is required "
                "(breaking change from v0.1 summary-only writes). "
                'Migration: pass key_points=["point 1", ...] in MCP omnikeep_submit_analysis '
                'or --points "p1|p2" in CLI `ok analyze`.'
            )
        item_id = self.resolve_item_id(item_id)
        ts = now_ms()
        with self.transaction():
            exists = self.conn.execute(
                "SELECT 1 FROM items WHERE item_id = ?", (item_id,)
            ).fetchone()
            if not exists:
                return False
            if not clean_tags and not self.get_tags(item_id):
                raise ValueError(
                    "analysis gate (v0.2+): at least one tag is required on the item or in this call "
                    "(breaking change from v0.1). "
                    'Migration: pass tags=["tag1"] in MCP omnikeep_submit_analysis, '
                    '--tags "t1,t2" in CLI `ok analyze`, or tag the item first.'
                )
            self.conn.execute(
                """
                UPDATE items SET
                    ai_summary = ?,
                    excerpt = ?,
                    ai_key_points_json = ?,
                    ai_entities_json = ?,
                    ai_action_hints_json = ?,
                    ai_model_tag = ?,
                    analyzed_at_ms = ?,
                    analysis_status = 'analyzed',
                    updated_at_ms = ?,
                    rev_seq = ?
                WHERE item_id = ?
                """,
                (
                    summary,
                    truncate_excerpt(summary, EXCERPT_MAX_CHARS),
                    json.dumps(points, ensure_ascii=False),
                    json.dumps(entities or [], ensure_ascii=False),
                    json.dumps(action_hints or [], ensure_ascii=False),
                    model_tag,
                    ts,
                    ts,
                    self._next_rev(),
                    item_id,
                ),
            )
            if clean_tags:
                self._upsert_tags_in_tx(item_id, clean_tags, ts)
            self._rebuild_fts(item_id)
            return True

    def item_brief(self, item_id: str) -> dict[str, Any] | None:
        """Small status dict for save responses (analysis gate visibility)."""
        item_id = self.resolve_item_id(item_id)
        row = self.conn.execute(
            "SELECT item_id, title, analysis_status, fetch_status FROM items WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        if not row:
            return None
        brief = dict(row)
        brief["needs_analysis"] = brief["analysis_status"] == "pending_analysis"
        return brief

    def set_lifecycle(self, item_id: str, status: str) -> bool:
        if status not in ("active", "archived", "tombstone"):
            raise ValueError(f"Invalid lifecycle_status: {status}")
        item_id = self.resolve_item_id(item_id)
        ts = now_ms()
        with self.transaction():
            cur = self.conn.execute(
                "UPDATE items SET lifecycle_status = ?, updated_at_ms = ?, rev_seq = ? WHERE item_id = ?",
                (status, ts, self._next_rev(), item_id),
            )
            if cur.rowcount == 0:
                return False
            self._rebuild_fts(item_id)
            return True

    def set_star(self, item_id: str, starred: bool) -> bool:
        item_id = self.resolve_item_id(item_id)
        ts = now_ms()
        with self.transaction():
            cur = self.conn.execute(
                "UPDATE items SET is_starred = ?, updated_at_ms = ?, rev_seq = ? WHERE item_id = ?",
                (1 if starred else 0, ts, self._next_rev(), item_id),
            )
            return cur.rowcount > 0

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        item_id = self.resolve_item_id(item_id)
        row = self.conn.execute("SELECT * FROM items WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["excerpt"] = _effective_excerpt(d.get("ai_summary"), d.get("excerpt"))
        d["tags"] = self.get_tags(item_id)
        d["ai_key_points"] = json.loads(d.pop("ai_key_points_json"))
        d["ai_entities"] = json.loads(d.pop("ai_entities_json"))
        d["ai_action_hints"] = json.loads(d.pop("ai_action_hints_json"))
        d["media_meta"] = json.loads(d.pop("media_meta_json"))
        return d

    def list_items(
        self,
        *,
        status: str = "active",
        tag: str | None = None,
        starred_only: bool = False,
        analysis_status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses = ["i.lifecycle_status = ?"]
        params: list[Any] = [status]
        join = ""
        if tag:
            join = "JOIN item_tags t ON t.item_id = i.item_id AND t.is_deleted = 0"
            clauses.append("t.tag_norm = ?")
            params.append(normalize_tag(tag))
        if starred_only:
            clauses.append("i.is_starred = 1")
        if analysis_status:
            clauses.append("i.analysis_status = ?")
            params.append(analysis_status)

        sql = f"""
            SELECT i.item_id, i.title, i.title_override, i.canonical_url, i.domain,
                   i.source_type, i.ai_summary, i.excerpt, i.is_starred, i.read_state,
                   i.fetch_status, i.analysis_status, i.lifecycle_status, i.created_at_ms, i.updated_at_ms
            FROM items i {join}
            WHERE {' AND '.join(clauses)}
            ORDER BY i.updated_at_ms DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["excerpt"] = _effective_excerpt(item.get("ai_summary"), item.get("excerpt"))
            item["tags"] = self.get_tags(item["item_id"])
            out.append(item)
        return out

    def search(self, query: str, *, limit: int = 10, include_archived: bool = False) -> list[dict[str, Any]]:
        """Hybrid lexical search: multi-term AND via FTS5 trigram (>=3 chars/term) + escaped LIKE fallback."""
        q = unicodedata.normalize("NFKC", query).strip()
        terms = [t for t in q.split() if t]
        if not terms:
            return []
        lifecycles = ("active", "archived") if include_archived else ("active",)
        lc_placeholders = ",".join("?" for _ in lifecycles)

        # Route 1: FTS5 trigram when every term has >= 3 chars
        if self.trigram_enabled and all(len(t) >= 3 for t in terms):
            fts_expr = " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)
            sql = f"""
                SELECT i.item_id, i.title, i.title_override, i.canonical_url, i.domain,
                       i.ai_summary, i.excerpt, i.is_starred, i.lifecycle_status, i.created_at_ms,
                       bm25(items_fts, 4.0, 2.5, 1.0, 3.0) AS rank_score
                FROM items_fts
                JOIN items i ON i.rowid = items_fts.rowid
                WHERE items_fts MATCH ? AND i.lifecycle_status IN ({lc_placeholders})
                ORDER BY (rank_score * CASE WHEN i.is_starred = 1 THEN 1.05 ELSE 1.0 END) ASC
                LIMIT ?
            """
            rows = self.conn.execute(sql, [fts_expr, *lifecycles, limit]).fetchall()
            if rows:
                return self._hydrate_search_rows(rows, route="fts5_trigram")

        # Route 2: Per-term AND LIKE fallback with % and _ escaped
        score_parts: list[str] = []
        score_params: list[Any] = []
        where_parts: list[str] = []
        where_params: list[Any] = []

        for term in terms:
            like_pat = f"%{_escape_like(term)}%"
            score_parts.append(
                "(CASE WHEN s.tags_flat LIKE ? ESCAPE '\\' THEN 4.0 ELSE 0.0 END + "
                "CASE WHEN s.title LIKE ? ESCAPE '\\' THEN 3.5 ELSE 0.0 END + "
                "CASE WHEN s.ai_summary LIKE ? ESCAPE '\\' THEN 2.0 ELSE 0.0 END + "
                "CASE WHEN s.content_md LIKE ? ESCAPE '\\' THEN 1.0 ELSE 0.0 END)"
            )
            score_params.extend([like_pat, like_pat, like_pat, like_pat])
            where_parts.append(
                "(s.tags_flat LIKE ? ESCAPE '\\' OR s.title LIKE ? ESCAPE '\\' "
                "OR s.ai_summary LIKE ? ESCAPE '\\' OR s.content_md LIKE ? ESCAPE '\\')"
            )
            where_params.extend([like_pat, like_pat, like_pat, like_pat])

        score_expr = "(" + " + ".join(score_parts) + ")"
        where_expr = " AND ".join(where_parts)
        sql_like = f"""
            SELECT i.item_id, i.title, i.title_override, i.canonical_url, i.domain,
                   i.ai_summary, i.excerpt, i.is_starred, i.lifecycle_status, i.created_at_ms,
                   {score_expr} * (CASE WHEN i.is_starred = 1 THEN 1.05 ELSE 1.0 END) AS score
            FROM items_fts_source s
            JOIN items i ON i.rowid = s.item_rowid
            WHERE i.lifecycle_status IN ({lc_placeholders})
              AND {where_expr}
            ORDER BY score DESC, i.updated_at_ms DESC
            LIMIT ?
        """
        params = [*score_params, *lifecycles, *where_params, limit]
        rows = self.conn.execute(sql_like, params).fetchall()
        if rows:
            return self._hydrate_search_rows(rows, route="like_short_fallback")

        # Route 3: typo-tolerant fuzzy match (Astrix -> Astryx). Only runs
        # when exact routes found nothing, so exact ranking never changes.
        return self._fuzzy_search(terms, limit=limit, lifecycles=lifecycles)

    def _hydrate_search_rows(self, rows: list[sqlite3.Row], *, route: str) -> list[dict[str, Any]]:
        results = []
        for r in rows:
            d = dict(r)
            d["excerpt"] = _effective_excerpt(d.get("ai_summary"), d.get("excerpt"))
            d["tags"] = self.get_tags(d["item_id"])
            d["search_route"] = route
            results.append(d)
        return results

    # -- typo-tolerant search -------------------------------------------------
    @staticmethod
    def _edit_distance(a: str, b: str, cap: int) -> int:
        """Levenshtein distance, early-exiting above ``cap`` (returns cap+1)."""
        if abs(len(a) - len(b)) > cap:
            return cap + 1
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            row_min = i
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
                row_min = min(row_min, cur[-1])
            if row_min > cap:
                return cap + 1
            prev = cur
        return prev[-1]

    @staticmethod
    def _fuzzy_cap(term: str) -> int:
        """Max allowed edit distance for a term (0 means exact substring only).

        CJK terms >= 4 chars allow fuzzy matching; non-CJK terms require >= 5 chars
        to prevent noisy 4-letter English false positives (e.g. test/text/best).
        """
        is_cjk = bool(_CJK_RE.search(term))
        if is_cjk:
            if len(term) < 4:
                return 0
            return 1 if len(term) <= 6 else 2
        if len(term) < 5:
            return 0
        return 1 if len(term) <= 6 else 2

    @staticmethod
    def _pigeonhole_pieces(term: str, cap: int) -> list[str]:
        """Split ``term`` into ``cap + 1`` contiguous pieces.

        By the pigeonhole principle, any string within edit distance ``cap``
        must contain at least one piece verbatim.
        """
        if cap <= 0:
            return [term]
        k = cap + 1
        base, rem = divmod(len(term), k)
        pieces: list[str] = []
        pos = 0
        for i in range(k):
            step = base + (1 if i < rem else 0)
            piece = term[pos : pos + step]
            if piece:
                pieces.append(piece)
            pos += step
        return pieces

    @classmethod
    def _term_fuzzy_match(
        cls, term: str, fields: list[tuple[float, str]]
    ) -> tuple[float, str] | None:
        """Best (score, matched_text) for one query term across weighted fields."""
        term_l = term.lower()
        cap = cls._fuzzy_cap(term)
        pieces = cls._pigeonhole_pieces(term_l, cap) if cap > 0 else []
        is_cjk = bool(_CJK_RE.search(term))
        best: tuple[float, str] | None = None

        for weight, text in fields:
            if not text:
                continue
            text_l = text.lower()
            if term_l in text_l:
                cand = (weight, term)
                if best is None or cand[0] > best[0]:
                    best = cand
                continue
            if cap <= 0:
                continue
            # Fast pigeonhole rejection before any tokenization or Levenshtein work.
            if not any(p in text_l for p in pieces):
                continue

            if is_cjk:
                compact = re.sub(r"[\s\W_]+", "", text[:20000], flags=re.UNICODE)
                compact_l = compact.lower()
                tlen = len(term_l)
                candidates: set[str] = set()
                for piece in pieces:
                    start = 0
                    found_hits = 0
                    plen = len(piece)
                    while found_hits < FUZZY_MAX_ANCHOR_HITS:
                        idx = compact_l.find(piece, start)
                        if idx < 0:
                            break
                        found_hits += 1
                        start = idx + 1
                        for n in (tlen - cap, tlen, tlen + cap):
                            if n < 2 or n > len(compact):
                                continue
                            lo = max(0, idx - (n - plen))
                            hi = min(idx, len(compact) - n)
                            for w_start in range(lo, hi + 1):
                                candidates.add(compact[w_start : w_start + n])
            else:
                tokens = set(re.findall(r"[a-z0-9][a-z0-9_-]*", text_l))
                expanded = tokens | {
                    part for tok in tokens for part in re.split(r"[-_]", tok) if part
                }
                candidates = {
                    tok
                    for tok in expanded
                    if abs(len(tok) - len(term_l)) <= cap and any(p in tok for p in pieces)
                }

            for cand_text in candidates:
                cand_l = cand_text.lower()
                if abs(len(cand_l) - len(term_l)) > cap:
                    continue
                dist = cls._edit_distance(term_l, cand_l, cap)
                if dist > cap:
                    continue
                # Single similarity check derived directly from edit distance (no difflib double-work).
                sim = 1.0 - dist / max(len(term_l), len(cand_l))
                if sim < 0.7:
                    continue
                score = weight * (1.0 - dist / (len(term_l) + 1))
                if best is None or score > best[0]:
                    best = (score, cand_text)
        return best

    def _query_fuzzy_content_candidates(
        self, terms: list[str], *, lifecycles: tuple[str, ...]
    ) -> list[sqlite3.Row]:
        """Narrow content-scan candidates in SQL/FTS5 before loading content_md into Python."""
        lc_placeholders = ",".join("?" for _ in lifecycles)
        fts_groups: list[str] = []
        like_clauses: list[str] = []
        like_params: list[Any] = []

        for term in terms:
            cap = self._fuzzy_cap(term)
            pieces = self._pigeonhole_pieces(term, cap) if cap > 0 else [term]
            if self.trigram_enabled and all(len(p) >= 3 for p in pieces):
                group = " OR ".join('"' + p.replace('"', '""') + '"' for p in pieces)
                fts_groups.append(f"({group})" if len(pieces) > 1 else group)
            else:
                piece_or: list[str] = []
                for p in pieces:
                    pat = f"%{_escape_like(p)}%"
                    piece_or.append(
                        "(s.content_md LIKE ? ESCAPE '\\' OR s.title LIKE ? ESCAPE '\\' "
                        "OR s.ai_summary LIKE ? ESCAPE '\\' OR s.tags_flat LIKE ? ESCAPE '\\')"
                    )
                    like_params.extend([pat, pat, pat, pat])
                like_clauses.append("(" + " OR ".join(piece_or) + ")")

        if fts_groups:
            fts_expr = " AND ".join(fts_groups)
            extra_where = (" AND " + " AND ".join(like_clauses)) if like_clauses else ""
            sql = f"""
                SELECT i.item_id, i.title, i.title_override, i.canonical_url, i.domain,
                       i.ai_summary, i.excerpt, i.is_starred, i.lifecycle_status,
                       i.created_at_ms, i.updated_at_ms, s.tags_flat, s.content_md
                FROM items_fts
                JOIN items i ON i.rowid = items_fts.rowid
                JOIN items_fts_source s ON s.item_rowid = i.rowid
                WHERE items_fts MATCH ?
                  AND i.lifecycle_status IN ({lc_placeholders})
                  {extra_where}
                ORDER BY i.updated_at_ms DESC
                LIMIT ?
            """
            params = [fts_expr, *lifecycles, *like_params, FUZZY_CONTENT_CANDIDATE_LIMIT]
            return self.conn.execute(sql, params).fetchall()

        where_like = " AND ".join(like_clauses) if like_clauses else "1=0"
        sql = f"""
            SELECT i.item_id, i.title, i.title_override, i.canonical_url, i.domain,
                   i.ai_summary, i.excerpt, i.is_starred, i.lifecycle_status,
                   i.created_at_ms, i.updated_at_ms, s.tags_flat, s.content_md
            FROM items_fts_source s
            JOIN items i ON i.rowid = s.item_rowid
            WHERE i.lifecycle_status IN ({lc_placeholders})
              AND {where_like}
            ORDER BY i.updated_at_ms DESC
            LIMIT ?
        """
        params = [*lifecycles, *like_params, FUZZY_CONTENT_CANDIDATE_LIMIT]
        return self.conn.execute(sql, params).fetchall()

    def _fuzzy_search(
        self, terms: list[str], *, limit: int, lifecycles: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        # If no term is eligible for fuzzy edit distance, exact routes already checked everything.
        if not any(self._fuzzy_cap(t) > 0 for t in terms):
            return []

        deadline = time.monotonic() + FUZZY_TIME_BUDGET_S
        lc_placeholders = ",".join("?" for _ in lifecycles)

        def score_rows(rows: list[sqlite3.Row], *, include_content: bool) -> list[dict[str, Any]]:
            hits: list[dict[str, Any]] = []
            for idx, r in enumerate(rows):
                if (idx & 15) == 0 and time.monotonic() >= deadline:
                    break
                d = dict(r)
                fields: list[tuple[float, str]] = [
                    (4.0, d.pop("tags_flat", "") or ""),
                    (3.5, d.get("title_override") or d.get("title") or ""),
                    (2.0, d.get("ai_summary") or ""),
                ]
                content = d.pop("content_md", "") or ""
                if include_content:
                    fields.append((1.0, content[:60000]))
                total = 0.0
                matches: dict[str, str] = {}
                for term in terms:
                    found = self._term_fuzzy_match(term, fields)
                    if found is None:
                        break
                    total += found[0]
                    if found[1].lower() != term.lower():
                        matches[term] = found[1]
                else:
                    d["excerpt"] = _effective_excerpt(d.get("ai_summary"), d.get("excerpt"))
                    d["tags"] = self.get_tags(d["item_id"])
                    d["search_route"] = "fuzzy_typo"
                    d["score"] = total * (1.05 if d["is_starred"] else 1.0)
                    if matches:
                        d["fuzzy_matches"] = matches
                    hits.append(d)
            hits.sort(key=lambda h: (h["score"], h["updated_at_ms"]), reverse=True)
            return hits[:limit]

        # Stage 1: Metadata-only scan (never loads content_md; bounded scan & time budget).
        meta_rows = self.conn.execute(
            f"""
            SELECT i.item_id, i.title, i.title_override, i.canonical_url, i.domain,
                   i.ai_summary, i.excerpt, i.is_starred, i.lifecycle_status,
                   i.created_at_ms, i.updated_at_ms, s.tags_flat
            FROM items_fts_source s
            JOIN items i ON i.rowid = s.item_rowid
            WHERE i.lifecycle_status IN ({lc_placeholders})
            ORDER BY i.updated_at_ms DESC
            LIMIT ?
            """,
            [*lifecycles, FUZZY_META_SCAN_LIMIT],
        ).fetchall()
        meta_hits = score_rows(meta_rows, include_content=False)
        if meta_hits or time.monotonic() >= deadline:
            return meta_hits

        # Stage 2: SQL/FTS5-narrowed content scan (never loads full table content_md).
        content_rows = self._query_fuzzy_content_candidates(terms, lifecycles=lifecycles)
        if not content_rows or time.monotonic() >= deadline:
            return []
        return score_rows(content_rows, include_content=True)

    def resolve_item_id(self, item_id: str) -> str:
        row = self.conn.execute(
            "SELECT canonical_item_id FROM item_id_alias WHERE client_item_id = ?", (item_id,)
        ).fetchone()
        return row["canonical_item_id"] if row else item_id

    def _record_alias_in_tx(self, client_item_id: str, canonical_item_id: str, ts: int) -> None:
        if self.conn.execute("SELECT 1 FROM items WHERE item_id = ?", (client_item_id,)).fetchone():
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO item_id_alias(client_item_id, canonical_item_id, created_at_ms) VALUES (?, ?, ?)",
            (client_item_id, canonical_item_id, ts),
        )

    def doctor(self) -> dict[str, Any]:
        counts = self.conn.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN lifecycle_status = 'active' THEN 1 ELSE 0 END) AS active,
                      SUM(CASE WHEN lifecycle_status = 'tombstone' THEN 1 ELSE 0 END) AS tombstone
               FROM items"""
        ).fetchone()
        integrity = self.conn.execute("PRAGMA integrity_check").fetchone()[0]
        fts_integrity = "ok"
        try:
            self.conn.execute("INSERT INTO items_fts(items_fts) VALUES('integrity-check')")
        except sqlite3.DatabaseError as exc:
            fts_integrity = f"error: {exc}"
        return {
            "db_path": str(self.db_path),
            "sqlite_version": sqlite3.sqlite_version,
            "fts5_trigram": self.trigram_enabled,
            "integrity_check": integrity,
            "fts_integrity_check": fts_integrity,
            "total_items": counts["total"] or 0,
            "active_items": counts["active"] or 0,
            "tombstone_items": counts["tombstone"] or 0,
            "aliases": self.conn.execute("SELECT COUNT(*) AS c FROM item_id_alias").fetchone()["c"],
        }

    def log_net_event(
        self, *, domain: str, method: str, bytes_recv: int, http_status: int, purpose: str
    ) -> None:
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO net_audit_log(ts_ms, domain, method, bytes_recv, http_status, purpose)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now_ms(), domain, method.upper(), bytes_recv, http_status, purpose),
            )

    def audit_net(self, window_hours: int = 24) -> dict[str, Any]:
        cutoff = now_ms() - window_hours * 3_600_000
        rows = self.conn.execute(
            """
            SELECT domain, purpose, COUNT(*) AS req_count,
                   SUM(bytes_recv) AS total_recv,
                   MAX(ts_ms) AS last_ts_ms
            FROM net_audit_log
            WHERE ts_ms >= ?
            GROUP BY domain, purpose
            ORDER BY req_count DESC, total_recv DESC
            """,
            (cutoff,),
        ).fetchall()
        hour_cutoff = now_ms() - 3_600_000
        last_1h_rows = self.conn.execute(
            """
            SELECT domain, COUNT(*) AS req_count, SUM(bytes_recv) AS total_recv
            FROM net_audit_log
            WHERE ts_ms >= ?
            GROUP BY domain
            ORDER BY req_count DESC
            """,
            (hour_cutoff,),
        ).fetchall()
        return {
            "window_hours": window_hours,
            "last_1h_by_domain": [dict(r) for r in last_1h_rows],
            "summary": [dict(r) for r in rows],
        }

    def stats(self) -> dict[str, Any]:
        total = self.conn.execute("SELECT COUNT(*) AS c FROM items WHERE lifecycle_status != 'tombstone'").fetchone()["c"]
        active = self.conn.execute("SELECT COUNT(*) AS c FROM items WHERE lifecycle_status = 'active'").fetchone()["c"]
        archived = self.conn.execute("SELECT COUNT(*) AS c FROM items WHERE lifecycle_status = 'archived'").fetchone()["c"]
        pending_ai = self.conn.execute(
            "SELECT COUNT(*) AS c FROM items WHERE lifecycle_status = 'active' AND analysis_status = 'pending_analysis'"
        ).fetchone()["c"]
        analyzed = self.conn.execute(
            "SELECT COUNT(*) AS c FROM items WHERE lifecycle_status != 'tombstone' AND analysis_status = 'analyzed'"
        ).fetchone()["c"]
        starred = self.conn.execute(
            "SELECT COUNT(*) AS c FROM items WHERE lifecycle_status != 'tombstone' AND is_starred = 1"
        ).fetchone()["c"]
        top_tags = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT t.tag_norm AS tag, COUNT(*) AS count
                FROM item_tags t
                JOIN items i ON i.item_id = t.item_id
                WHERE t.is_deleted = 0 AND i.lifecycle_status != 'tombstone'
                GROUP BY t.tag_norm ORDER BY count DESC LIMIT 10
                """
            ).fetchall()
        ]
        top_domains = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT domain, COUNT(*) AS count
                FROM items
                WHERE lifecycle_status != 'tombstone' AND domain != ''
                GROUP BY domain ORDER BY count DESC LIMIT 10
                """
            ).fetchall()
        ]
        return {
            "sqlite_version": sqlite3.sqlite_version,
            "trigram_enabled": self.trigram_enabled,
            "total": total,
            "active": active,
            "archived": archived,
            "pending_analysis": pending_ai,
            "analyzed": analyzed,
            "starred": starred,
            "top_tags": top_tags,
            "top_domains": top_domains,
        }
