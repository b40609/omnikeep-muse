"""Pocket (CSV / ZIP / ril_export.html) and Netscape Browser Bookmark HTML importer."""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from .db import OmniKeepDB
from .fetcher import canonicalize_url, detect_source_type

MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MiB cap


@dataclass
class ImportedRecord:
    url: str
    title: str
    tags: list[str]
    created_at_ms: int | None
    is_archived: bool


@dataclass
class ImportSummary:
    source_format: str
    total_seen: int
    imported_new: int
    deduped_existing: int
    skipped_invalid: int


def _normalize_timestamp_ms(raw: str) -> int | None:
    """Normalize 10-digit (s), 13-digit (ms), or 16-digit (us) Unix timestamps to milliseconds."""
    s = raw.strip()
    if not s or not s.isdigit():
        return None
    val = int(s)
    if val <= 0:
        return None
    if val >= 10**14:  # 16-digit microseconds (e.g. Chrome/Safari)
        return val // 1000
    if val >= 10**11:  # 13-digit milliseconds
        return val
    return val * 1000  # 10-digit seconds


class _BookmarkHTMLParser(HTMLParser):
    """Parses both Netscape Bookmark HTML (Chrome/Safari/Firefox) and Pocket ril_export.html."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[ImportedRecord] = []
        self._dl_stack: list[str | None] = []
        self._pending_folder: str | None = None
        self._in_h3 = False
        self._in_h1 = False
        self._in_a = False
        self._h3_buf: list[str] = []
        self._h1_buf: list[str] = []
        self._a_buf: list[str] = []
        self._a_attrs: dict[str, str] = {}
        self._pocket_section = "unread"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "dl":
            self._dl_stack.append(self._pending_folder)
            self._pending_folder = None
        elif t == "h1":
            self._in_h1 = True
            self._h1_buf = []
        elif t == "h3":
            self._in_h3 = True
            self._h3_buf = []
        elif t == "a" and "href" in attr_map:
            self._pending_folder = None
            self._in_a = True
            self._a_buf = []
            self._a_attrs = attr_map

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "h1":
            self._in_h1 = False
            heading = "".join(self._h1_buf).strip().lower()
            if "archive" in heading:
                self._pocket_section = "archive"
            elif "unread" in heading:
                self._pocket_section = "unread"
        elif t == "h3":
            self._in_h3 = False
            folder = "".join(self._h3_buf).strip()
            self._pending_folder = folder or None
        elif t == "dl":
            if self._dl_stack:
                self._dl_stack.pop()
            self._pending_folder = None
        elif t == "a" and self._in_a:
            self._in_a = False
            href = self._a_attrs.get("href", "").strip()
            title = " ".join("".join(self._a_buf).split()).strip()
            raw_tags = self._a_attrs.get("tags", "")
            tags = [x.strip() for x in raw_tags.replace("|", ",").split(",") if x.strip()]
            active_folders = [f for f in self._dl_stack if f]
            if active_folders:
                tags.append(active_folders[-1])
            ts_raw = self._a_attrs.get("time_added") or self._a_attrs.get("add_date") or ""
            created_ms = _normalize_timestamp_ms(ts_raw)
            self.records.append(
                ImportedRecord(
                    url=href,
                    title=title or href,
                    tags=tags,
                    created_at_ms=created_ms,
                    is_archived=(self._pocket_section == "archive"),
                )
            )

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_buf.append(data)
        elif self._in_h3:
            self._h3_buf.append(data)
        elif self._in_a:
            self._a_buf.append(data)


def parse_pocket_csv_text(text: str) -> list[ImportedRecord]:
    records: list[ImportedRecord] = []
    cleaned = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned))
    for row in reader:
        url = (row.get("url") or row.get("URL") or "").strip()
        if not url:
            continue
        title = (row.get("title") or row.get("Title") or "").strip()
        ts_raw = (row.get("time_added") or "").strip()
        created_ms = _normalize_timestamp_ms(ts_raw)
        raw_tags = (row.get("tags") or "").strip()
        tags = [x.strip() for x in raw_tags.replace("|", ",").split(",") if x.strip()]
        status = (row.get("status") or "unread").strip().lower()
        records.append(
            ImportedRecord(
                url=url,
                title=title or url,
                tags=tags,
                created_at_ms=created_ms,
                is_archived=(status in ("archive", "archived")),
            )
        )
    return records


def parse_bookmarks_html_text(text: str) -> list[ImportedRecord]:
    parser = _BookmarkHTMLParser()
    parser.feed(text.lstrip("\ufeff"))
    return parser.records


def _is_macosx_artifact(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    if "__MACOSX" in parts:
        return True
    basename = parts[-1] if parts else ""
    return basename.startswith("._")


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, remaining: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > remaining:
                raise ValueError(
                    f"ZIP uncompressed size exceeds {MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB limit"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def import_file(db: OmniKeepDB, file_path: Path | str, *, extra_tags: list[str] | None = None) -> ImportSummary:
    """Auto-detect Pocket ZIP/CSV or Bookmark/Pocket HTML and batch import into SQLite in a single transaction."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Import file not found: {path}")
    suffix = path.suffix.lower()
    records: list[ImportedRecord] = []
    fmt = "unknown"

    if suffix == ".zip":
        fmt = "pocket_zip"
        total_uncompressed = 0
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir() or _is_macosx_artifact(info.filename):
                    continue
                lower_name = info.filename.lower()
                if not (lower_name.endswith(".csv") or lower_name.endswith((".html", ".htm"))):
                    continue
                remaining = MAX_ZIP_UNCOMPRESSED_BYTES - total_uncompressed
                if remaining <= 0 or info.file_size > remaining:
                    raise ValueError(
                        f"ZIP uncompressed size exceeds {MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB limit"
                    )
                raw_bytes = _read_zip_member_bounded(zf, info, remaining)
                total_uncompressed += len(raw_bytes)
                text = raw_bytes.decode("utf-8-sig", errors="replace")
                if lower_name.endswith(".csv"):
                    records.extend(parse_pocket_csv_text(text))
                else:
                    records.extend(parse_bookmarks_html_text(text))
    elif suffix == ".csv":
        fmt = "pocket_csv"
        records = parse_pocket_csv_text(path.read_text(encoding="utf-8-sig", errors="replace"))
    elif suffix in (".html", ".htm"):
        fmt = "bookmarks_html"
        records = parse_bookmarks_html_text(path.read_text(encoding="utf-8-sig", errors="replace"))
    else:
        raise ValueError(f"Unsupported import format: {suffix} (expected .zip, .csv, or .html)")

    # Bulk imports (>10 items) default to indexed_only to protect Muse AI daily quota
    analysis_status = "indexed_only" if len(records) > 10 else "pending_analysis"
    imported_new = 0
    deduped = 0
    skipped = 0

    with db.transaction():
        for rec in records:
            try:
                canonical, domain = canonicalize_url(rec.url)
            except ValueError:
                skipped += 1
                continue
            tags = list(rec.tags)
            if extra_tags:
                tags.extend(extra_tags)
            _, created = db.add_item(
                title=rec.title,
                raw_url=rec.url,
                canonical_url=canonical,
                source_type=detect_source_type(domain, canonical),
                domain=domain,
                tags=tags,
                fetch_status="queued",
                analysis_status=analysis_status,
                lifecycle_status="archived" if rec.is_archived else "active",
                read_state="read" if rec.is_archived else "unread",
                created_at_ms=rec.created_at_ms,
            )
            if created:
                imported_new += 1
            else:
                deduped += 1

    return ImportSummary(
        source_format=fmt,
        total_seen=len(records),
        imported_new=imported_new,
        deduped_existing=deduped,
        skipped_invalid=skipped,
    )
