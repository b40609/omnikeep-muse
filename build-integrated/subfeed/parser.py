"""Parse bounded, in-memory feeds and YouTube channel declarations. Never follow links."""

import calendar
import io
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import ParseError

import feedparser
from defusedxml import ElementTree as safe_xml
from defusedxml.common import DefusedXmlException
import lxml.etree as etree
from lxml import html

from keep_extract.net import Failure, feed_bytes
from .policy import CHANNEL, Source, credible, entry_allowed, public_url, publisher_fields, quality, source


class Rejected(ValueError):
    """Closed set of reasons for the worker. Never log publisher-controlled text."""


def channel_feed(handle: Source, body: bytes, content_type: str = "text/html") -> Source:
    """Bind YouTube document metadata to a locally constructed native feed."""
    if content_type.partition(";")[0].strip().lower() != "text/html":
        raise Rejected("wrong_channel")
    try:
        tree = html.document_fromstring(body, parser=html.HTMLParser(no_network=True))
    except (etree.ParserError, etree.XMLSyntaxError) as exc:
        raise Rejected("wrong_channel") from exc
    # YouTube also emits document-level links directly under body. Never
    # discover feeds in nested content, templates, scripts or descriptions.
    metadata = "/html/*[self::head or self::body]"
    links = tree.xpath(metadata + "/link[@rel='alternate' and @type='application/rss+xml']")
    if len(links) != 1:
        raise Rejected("wrong_channel")
    href = links[0].get("href", "")
    channel = href.partition("?channel_id=")[2]
    if not CHANNEL.fullmatch(channel) or source("youtube-channel", channel).url != href:
        raise Rejected("wrong_channel")
    declared = [node.get("content", "") for node in tree.xpath(metadata + "/meta[@itemprop='channelId']")]
    canonical = [node.get("href", "") for node in tree.xpath(metadata + "/link[@rel='canonical']")]
    permalink = "https://www.youtube.com/channel/" + channel
    if (any(value != channel for value in declared)
            or any(url != permalink and url.rstrip("/").lower() != handle.url for url in canonical)
            or not (declared or permalink in canonical)):
        raise Rejected("wrong_channel")
    return source("youtube-channel", channel)


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden = max(0, self.hidden - 1)


def plain(value, length: int | None = 500) -> str:
    parser = Text()
    parser.feed(value or "")
    parser.close()
    return " ".join(" ".join(parser.parts).split())[:length]


def entry_fields(entry) -> tuple[str, str]:
    """Screen summary and inline content separately, retaining summary precedence."""
    from keep_extract.parse import feed_excerpt

    title = plain(entry.get("title"), None)
    summary = entry.get("summary", "")
    fields = [summary, *(item.get("value", "") for item in entry.get("content", []))]
    selected = None
    for raw in dict.fromkeys(filter(None, fields)):
        try:
            value = feed_excerpt(raw) if "<" in raw else " ".join(raw.split())
        except Failure as error:
            if error.code == "insufficient_evidence":
                # An unusable secondary field cannot discredit a clean summary.
                continue
            return "", ""
        checked_title, excerpt = publisher_fields(title, value)
        if not checked_title:
            return "", ""
        if selected is None:
            selected = excerpt
    return title, selected or ""


def parse(src: Source, body: bytes, max_items: int, *, charset: str = "") -> tuple[dict, int, bool]:
    try:
        body = feed_bytes(body, charset)
        root = safe_xml.fromstring(body, forbid_dtd=True)
    except (ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        raise Rejected("parse_error") from exc
    if src.kind == "rss":
        if root.tag == "rss" and root.find("channel") is not None:
            count = len(root.findall("channel/item"))
        elif root.tag == "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF":
            count = len(root.findall("{*}item"))
        else:
            raise Rejected("wrong_format")
    elif root.tag == "{http://www.w3.org/2005/Atom}feed":
        count = len(root.findall("{*}entry"))
    else:
        raise Rejected("wrong_format")
    if count > max_items:
        raise Rejected("truncated")
    parsed = feedparser.parse(io.BytesIO(body))
    if parsed.bozo or len(parsed.entries) != count:
        raise Rejected("parse_error")
    if src.kind == "youtube-channel":
        channel = src.url.split("=")[-1]
        declared = parsed.feed.get("yt_channelid")
        # The native feed can omit UC at feed level. Require both the matching
        # Atom id and the full channel permalink. Each video still needs the full ID.
        if declared != channel and not (
            declared == channel[2:]
            and parsed.feed.get("id") == f"yt:channel:{declared}"
            and parsed.feed.get("link") == f"https://www.youtube.com/channel/{channel}"
        ):
            raise Rejected("wrong_channel")
    more = any(x.get("rel") == "next" for x in parsed.feed.get("links", []))
    docs = {}
    blocked = 0
    for entry in parsed.entries:
        raw = entry.get("link", "")
        try:
            # feedparser can copy an opaque RSS GUID into link. Only a real
            # permalink can stand in for a missing publisher link.
            if not raw or (
                entry.get("guidislink")
                and not urlsplit(raw).netloc
                and not any(
                    link.get("rel") == "alternate" and link.get("href") == raw for link in entry.get("links", [])
                )
            ):
                raise Rejected("missing_link")
            original = urljoin(src.url, raw)
            url = public_url(original)
            guid = entry.get("id", "").strip() or url
            if len(guid) > 2048:
                raise Rejected("bad_id")
            if not entry_allowed(src, url, entry):
                raise Rejected("wrong_source")
        except ValueError as exc:
            if src.kind in {"youtube-channel", "github-releases"}:
                if isinstance(exc, Rejected):
                    raise
                raise Rejected("bad_link") from exc
            blocked += 1
            continue
        # Screen the bounded feed before clipping fields for storage. A
        # restriction at the end of a long description still applies.
        title, excerpt = entry_fields(entry)
        title, excerpt = title[:500], excerpt[:1000]
        if not credible(excerpt):
            excerpt = ""
        tags = sorted({plain(t.get("term"), 64).casefold() for t in entry.get("tags", [])} - {""})[:12]
        # Atom updated describes an edit. It cannot establish when an item was published.
        date = entry.get("published_parsed")
        doc = {
            "url": original,
            "title": title if credible(title, title=True) else "",
            "author": plain(entry.get("author"), 120),
            "excerpt": excerpt,
            "quality": quality(title, excerpt),
            "tags": tags,
            "kind": {"youtube-channel": "video", "github-releases": "release"}.get(src.kind, "article"),
            "published_ms": calendar.timegm(date) * 1000 if date else 0,
            "published": (entry.get("published") or "")[:80],
            "origin": "publisher",
            "rights": "excerpt" if excerpt else "metadata",
        }
        if guid in docs and docs[guid] != doc:
            raise Rejected("conflicting_id")
        docs[guid] = doc
    return docs, blocked, more
