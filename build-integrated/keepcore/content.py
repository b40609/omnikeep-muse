"""Local evidence declarations. No URL fetching, HTML rendering or model invocation."""

import base64
import re
from urllib.parse import urlsplit

from .access import article_wall
from .urls import canonical as normalize
from .urls import capture_site
from .db import Invalid, digest, encode, fields, ident, now, number, require, string

PLATFORMS = {"instagram", "facebook", "threads", "x", "youtube", "tiktok", "twitter", "github", "reddit"}
COUNTS = re.compile(r"^[\d,.]+\s*(?:[kmb萬億則個]\s*)*(?:comments?\b|likes?\b|views?\b|留言|評論|讚|次觀看)", re.I)
WALL = re.compile(
    r"^(?:請先登入|登入|登錄|註冊|(?:log ?in|sign ?in|sign up|access denied|just a moment|captcha)\b)", re.I
)
EXCERPTS = {"caption", "description", "excerpt", "selection"}
FULL = {"article", "document", "transcript", "readme", "post"}


def usable(text: str, *, article=False, title=False, screened=False):
    clean = text.strip(" \t\r\n-|–—·")
    return bool(
        clean
        and clean.casefold() not in PLATFORMS
        and not COUNTS.match(clean)
        # Captured publisher bodies were already screened in their original
        # blocks. Rechecking flattened code as a login page loses that evidence.
        and (screened or not (article_wall(clean, title=title, excerpt=not title) if article else WALL.match(clean)))
    )


def video(row):
    url = urlsplit(row["canonical_url"])
    host = (url.hostname or "").lower()
    return (
        row["kind"].casefold() in {"youtube", "video", "reel"}
        or host in {"youtu.be", "youtube.com", "fb.watch", "www.fb.watch"}
        or (
            ("." + host).endswith(".facebook.com")
            and (url.path.startswith(("/share/r/", "/share/v/", "/watch/")) or "/videos/" in url.path)
        )
        or host.endswith(".youtube.com")
        or (("." + host).endswith((".instagram.com", ".facebook.com")) and url.path.startswith(("/reel/", "/reels/")))
    )


def canonical(raw):
    if raw == "":
        return ""
    try:
        return normalize(raw)
    except ValueError as exc:
        raise Invalid("unsafe_url") from exc


def save(db, item, data):
    fields(data, (), ("url", "note", "title", "kind", "source"))
    raw = string(data.get("url", ""), 8192, empty=True)
    note = string(data.get("note", ""), 100_000, empty=True)
    require(raw or note.strip(), "empty_save")
    title = string(data.get("title", ""), 500, empty=True)
    kind = ident(data.get("kind", "link" if raw else "note"))
    source = ident(data.get("source", "user"))
    at = now()
    db.execute(
        """INSERT INTO items(id,rev,raw_url,canonical_url,kind,source,created,updated,manual,note)
        VALUES(?,1,?,?,?,?,?,?,?,?)""",
        (item, raw, canonical(raw), kind, source, at, at, title, note),
    )
    db.execute("INSERT INTO evidence VALUES(?,1,0,'original','user','personal',?,'','','','')", (item, at))
    if raw:
        # Ready immediately even if the wall clock steps back after this save.
        db.execute(
            """INSERT INTO captures(item,ver,site,stage,state,due,updated)
               VALUES(?,1,?,'fetch','pending',0,?)""",
            (item, capture_site(urlsplit(canonical(raw)).hostname or ""), at),
        )


def enrich(db, row, data, *, captured=False):
    fields(data, ("kind", "origin", "rights", "obtained_at_ms"), ("title", "author", "published", "body"))
    kind = ident(data["kind"])
    require(kind in EXCERPTS | FULL | {"metadata"}, "unknown_evidence")
    origin = ident(data["origin"])
    rights = ident(data["rights"])
    require(origin in {"user", "publisher", "official"} or (captured and origin == "fxembed"), "unknown_origin")
    require(rights in {"metadata", "excerpt", "full"}, "no_permission")
    obtained = number(data["obtained_at_ms"], 1)
    body = string(data.get("body", ""), 1_000_000, empty=True)
    title = string(data.get("title", ""), 500, empty=True)
    author = string(data.get("author", ""), 300, empty=True)
    published = string(data.get("published", ""), 80, empty=True)
    prev = db.execute("SELECT * FROM evidence WHERE item=? AND ver=?", (row["id"], row["content_rev"])).fetchone()
    # Feed promotions deliver Q1 titles and Q2 excerpts without a capture job.
    # Recheck both against the refill rules, never treating them as screened bodies.
    article = origin == "publisher" and (
        (captured and kind in {"article", "document", "metadata", "excerpt", "description"})
        or (row["kind"] in {"article", "release", "video"} and kind == rights and kind in {"metadata", "excerpt"})
    )
    valid_title = usable(title, article=article, title=True)
    if kind == "metadata":
        require(not body and valid_title, "untrusted_metadata")
        level = 1
    else:
        require(usable(body, article=article, screened=article and kind in FULL), "insufficient_content")
        level = 2 if kind in EXCERPTS else 3
        require(rights == "full" or (level == 2 and rights == "excerpt"), "no_permission")
        if level == 3 and video(row):
            require(kind == "transcript", "transcript_required")
    require(level >= prev["level"], "weaker_evidence")
    licensed = db.execute("SELECT 1 FROM captures WHERE item=? AND grant_hash!=''", (row["id"],)).fetchone()
    title = title if valid_title else "" if licensed else prev["title"]
    author = author if usable(author) else "" if licensed else prev["author"]
    published = published or ("" if licensed else prev["published"])
    values = (level, kind, origin, rights, title, author, published, body)
    keys = ("level", "kind", "origin", "rights", "title", "author", "published", "body")
    require(values != tuple(prev[k] for k in keys), "unchanged_content")
    ver = row["content_rev"] + 1
    db.execute(
        "INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (row["id"], ver, level, kind, origin, rights, obtained, title, author, published, body),
    )
    db.execute("UPDATE items SET content_rev=? WHERE id=?", (ver, row["id"]))
    # A newer document invalidates even a running lease, its cover and local quotes.
    db.execute(
        """UPDATE captures SET ver=?,stage=?,state=?,attempts=0,due=0,updated=?,lease=lease+1,
           grant_hash='',reason='',local_summary=NULL,source='{}',cover_kind='',cover=X'',cover_hash='' WHERE item=?""",
        (
            ver,
            "summary" if level == 3 else "fetch",
            "stopped" if origin == "user" and level < 3 else "pending",
            now(),
            row["id"],
        ),
    )
    if licensed and prev["level"]:
        db.execute("DELETE FROM analyses WHERE item=? AND ver=?", (row["id"], prev["ver"]))
        db.execute("DELETE FROM evidence WHERE item=? AND ver=?", (row["id"], prev["ver"]))


def analyze(db, row, data):
    fields(data, ("content_rev", "quotes", "summary", "detail"))
    ver = number(data["content_rev"], 1)
    require(ver == row["content_rev"], "stale_content")
    item = row["id"]
    body = db.execute("SELECT body FROM evidence WHERE item=? AND ver=? AND level=3", (item, ver)).fetchone()
    require(body, "full_text_required")
    string(data["summary"], 2000)
    string(data["detail"], 20000)
    quotes = data["quotes"]
    require(
        isinstance(quotes, list) and 1 <= len(quotes) <= 12 and all(string(q, 2000) in body[0] for q in quotes),
        "unsupported_quote",
    )
    require(not db.execute("SELECT 1 FROM analyses WHERE item=? AND ver=?", (item, ver)).fetchone(), "already_analyzed")
    db.execute("INSERT INTO analyses VALUES(?,?,?)", (item, ver, encode(data)))


def attach(db, item, data):
    fields(data, ("name", "base64"))
    name = ident(data["name"])
    require(name not in (".", "..") and not set(name).intersection("/\\:"), "unsafe_name")
    try:
        raw = base64.b64decode(string(data["base64"], 1_500_000), validate=True)
    except ValueError as exc:
        raise Invalid("invalid_attachment") from exc
    require(0 < len(raw) <= 1_048_576, "attachment_size")
    require(not db.execute("SELECT 1 FROM attachments WHERE item=? AND name=?", (item, name)).fetchone(), "name_exists")
    db.execute("INSERT INTO attachments VALUES(?,?,?,?)", (item, name, digest(raw), raw))
