"""One publisher response. No link traversal or subscription side effects."""

import re
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from xml.etree.ElementTree import ParseError, tostring

from defusedxml import ElementTree as xml
from defusedxml.common import DefusedXmlException
import lxml.etree as etree
from lxml import html

from keepcore.access import Access, access_verdict
from keepcore.urls import feed_site
from . import parse
from .net import Failure, Page, canonical, destination, feed_bytes, initial_https
from .parse import (
    TRUNCATED as TRUNCATED,
    Candidate,
    encoded_key,
    flat,
    plain,
    same_article as same_article,
    trusted,
    wall,
    www_redirect as www_redirect,
)
from .summary import ENDING

ATOM = "{http://www.w3.org/2005/Atom}"
RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
RSS1 = "{http://purl.org/rss/1.0/}"
XHTML = "{http://www.w3.org/1999/xhtml}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"


@dataclass
class Result:
    candidate: Candidate
    origin: str = "publisher"
    source: dict = field(default_factory=dict)
    cover: bytes = b""
    cover_kind: str = ""


def embedded_entry_host(host, article):
    """Only accept embedded articles from the feed publisher's web site.

    This does not grant permission to fetch a different host's excerpt link.
    """
    if article == host:
        return True
    root = feed_site(host)
    return "." in root and article in (root, "www." + root)


def excerpt_host(channel, atom, host, link):
    """Cross a publisher alias only within the channel's declared HTTPS subtree."""
    entry = urlsplit(link)
    article = entry.netloc
    if article == host:
        return True
    if not embedded_entry_host(host, article):
        return False
    if atom:
        links = [n.get("href", "") for n in channel.findall(ATOM + "link") if parse.html_alternate(n)]
    else:
        links = [n.text or "" for n in channel.findall(RSS1 + "link" if channel.tag == RSS1 + "channel" else "link")]
    if len(links) != 1:
        return False
    try:
        home = urlsplit(canonical(links[0].strip()))
    except Failure:
        return False
    if home.scheme != "https" or home.netloc != article or home.query or home.fragment:
        return False
    for path in (home.path, entry.path):
        if (
            "//" in path
            or re.search(r"%(?:2f|5c|25)", path, re.I)
            or {".", ".."}.intersection(unquote(path).split("/"))
        ):
            return False
    prefix = encoded_key(home.path.removesuffix("/") + "/")
    return encoded_key(entry.path).startswith(prefix)


def entry_text(node, atom, *, excerpt=False):
    """Return None for a discarded summary, distinct from an absent one."""
    if node is None or "src" in node.attrib:
        return ""
    kind = node.get("type", "text").strip().lower() if atom else "html"
    if kind == "xhtml":
        if len(node) != 1 or node[0].tag != XHTML + "div" or (node.text or "").strip() or (node[0].tail or "").strip():
            return ""
        # Reuse only the already DTD-free subtree. Keep XML empty elements
        # and literal escaped text intact, without interpreting it as HTML.
        try:
            tree = etree.fromstring(
                tostring(node[0], encoding="utf-8"), parser=html.XHTMLParser(no_network=True, resolve_entities=False)
            )
        except (etree.XMLSyntaxError, RecursionError):
            return ""
        html.xhtml_to_html(tree)
        for foreign in tree.xpath(".//*[namespace-uri()]"):
            foreign.drop_tree()
    elif len(node) or not node.text:
        return ""
    elif kind in ("text", "text/plain"):
        signal = max(access_verdict(part, excerpt=excerpt) for part in [node.text, *node.text.splitlines()])
        if signal == Access.RESTRICTED or (signal == Access.CONTEXT and not excerpt):
            raise Failure("wall")
        return None if signal == Access.CONTEXT else node.text.strip()
    elif kind in ("html", "text/html"):
        tree = html.fragment_fromstring(node.text, create_parent=True, parser=html.HTMLParser(no_network=True))
    else:
        return ""
    parse.strip_forms(tree)
    if excerpt:
        parse.strip_excerpt_examples(tree)
    if parse.check_article_blocks(tree, excerpt=excerpt) == Access.CONTEXT:
        return None
    for tag in tree.xpath(".//p|.//div|.//li|.//pre|.//br|.//h1|.//h2|.//h3|.//h4|.//blockquote"):
        tag.tail = "\n" + (tag.tail or "")
    lines = [flat(line) for line in tree.text_content().splitlines() if line.strip()]
    return "\n".join(lines)


def entry_key(value):
    # Opaque GUIDs are case-sensitive. Only HTTP permalinks have URL escapes.
    return encoded_key(value) if value.lower().startswith(("https://", "http://")) else value


def entry_link(entry, atom, base, parents, selector):
    if atom:
        links = [n for n in entry.findall(ATOM + "link") if parse.html_alternate(n)]
        uid = entry.findtext(ATOM + "id", "").strip()
    elif entry.tag == RSS1 + "item":
        links = entry.findall(RSS1 + "link")
        uid = entry.get(RDF + "about", "").strip()
    else:
        links = entry.findall("link")
        guids = entry.findall("guid")
        uid = entry.findtext("guid", "").strip()
        # Only an absolute permalink can stand in for an absent RSS link.
        # Never resolve an opaque GUID against the feed's base URL.
        if (
            not links
            and len(guids) == 1
            and not len(guids[0])
            and guids[0].get("isPermaLink", "true").strip().lower() == "true"
            and uid.lower().startswith(("https://", "http://"))
        ):
            try:
                return uid, canonical(uid)
            except Failure:
                return uid, ""
    if len(links) != 1:
        if selector and selector == entry_key(uid):
            raise Failure("ambiguous_entry")
        return uid, ""
    raw = (links[0].get("href") if atom else links[0].text) or ""
    if not raw.strip():
        return uid, ""
    try:
        for parent in (*parents, entry, links[0]):
            base = urljoin(base, parent.get(XML_BASE, ""))
        link = canonical(urljoin(base, raw.strip()))
    except (Failure, ValueError):
        return uid, ""
    return uid or link, link


def finished_paragraphs(text, *, minimum):
    lines = text.splitlines()
    return (
        len(lines) >= 2
        and len(set(lines)) == len(lines)
        and all(
            (len(line) >= minimum * 2 or parse.han_count(line) >= minimum)
            and ENDING.search(line)
            and not TRUNCATED.search(line)
            for line in lines
        )
    )


def entry_content(entry, atom):
    title = plain(entry.findtext("{*}title", ""))
    if parse.article_wall(title, title=True):
        raise Failure("wall")
    # A gated description must not authorize a request for the linked page.
    description_tag = RSS1 + "description" if entry.tag == RSS1 + "item" else "description"
    description = entry.find(ATOM + "summary" if atom else description_tag)
    content = entry.find(ATOM + "content" if atom else ENCODED)
    summary = entry_text(description, atom, excerpt=True)
    text = entry_text(content, atom)
    # Some RSS publishers put the whole post in description. Accept only
    # complete, distinct paragraph blocks, never a link or an Atom summary.
    if (
        not atom
        and content is None
        and summary is not None
        and len(summary) >= 120
        and finished_paragraphs(summary, minimum=32)
        and re.fullmatch(r"(?:\s*<p>[^<]+</p>)+\s*", description.text, re.I)
    ):
        text = summary
    return trusted(title, article=True), summary, text


def django_weblog_body(entry, base, uid, link, summary):
    """Django syndicates the rich blog entry body in RSS description, including inline links."""
    if (
        base != "https://www.djangoproject.com/rss/weblog/"
        or not summary
        or len(summary) < 600
        or uid != link
        or not re.fullmatch(r"https://www\.djangoproject\.com/weblog/\d{4}/[a-z]{3}/\d{1,2}/[\w-]+/", link, re.ASCII)
        or entry.find(ENCODED) is not None
        or len(entry.findall("description")) != 1
    ):
        return ""
    description = entry.find("description")
    raw = description.text or ""
    if not raw.rstrip().endswith("</p>"):
        return ""
    tree = html.fragment_fromstring(raw, create_parent=True, parser=html.HTMLParser(no_network=True))
    allowed = {"p", "a", "em", "strong", "ul", "ol", "li", "img", "h2", "h3", "h4", "code"}
    if tree.xpath(f".//*[{parse.INVISIBLE}]") or any(
        n.tag not in allowed or parse.hidden_style(n) for n in tree.iterdescendants()
    ):
        return ""
    paragraphs = [flat(n.text_content()) for n in tree.xpath("./p")]
    if (
        len({s for s in paragraphs if len(s) >= 80 and ENDING.search(s)}) < 3
        or not ENDING.search(paragraphs[-1])
        or any(TRUNCATED.search(s) for s in paragraphs)
        or re.search(r"\b(?:read more|continue reading|read (?:the )?full (?:post|article))\b", summary, re.I)
    ):
        return ""
    # Run the full-body access checks too. Excerpt screening can omit examples.
    return entry_text(description, False)


def feed(page, url):
    try:
        root = xml.fromstring(feed_bytes(page.data, page.charset), forbid_dtd=True)
    except (ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        raise Failure("invalid_feed") from exc
    atom = root.tag == ATOM + "feed"
    if atom:
        channel = root
        entries = root.findall(ATOM + "entry")
        parents = (root,)
    elif root.tag == "rss" and (channel := root.find("channel")) is not None:
        entries = channel.findall("item")
        parents = (root, channel)
    elif root.tag == RDF + "RDF" and (channel := root.find(RSS1 + "channel")) is not None:
        entries = root.findall(RSS1 + "item")
        parents = (root,)
    else:
        raise Failure("invalid_feed")
    if not entries or len(entries) > 1000:
        raise Failure("feed_size")
    base, fragment = urldefrag(url)
    host = urlsplit(base).netloc
    # A literal URL can itself contain encoded separators such as %2F. Unwrap
    # just the outer fragment layer of an escaped URL or an opaque ID.
    try:
        selector = (
            fragment if fragment.lower().startswith(("https://", "http://")) else unquote(fragment, errors="strict")
        )
    except UnicodeDecodeError as exc:
        raise Failure("feed_miss") from exc
    match = entry_key(selector)
    ranges = []
    fallback = None
    body = ""
    title = plain(channel.findtext("{*}title", ""))
    if parse.article_wall(title, title=True):
        raise Failure("wall")
    # A selector must uniquely identify both the ID and the permalink, even
    # when another entry is ineligible. Unrelated archive collisions don't matter.
    targets = [entry_link(e, atom, base, parents, match) for e in entries]
    keys = [{entry_key(value) for value in pair if value} for pair in targets]
    if match:
        counts = Counter(key for pair in keys for key in pair)
        if any(counts[key] > 1 for pair in keys if match in pair for key in pair):
            raise Failure("ambiguous_entry")
    seen = set()
    for e, (uid, link), pair in zip(entries, targets, keys, strict=True):
        if not link or len(uid) > 8192 or (match and match not in pair):
            continue
        try:
            # Keep the publisher's original ID and link for exact selection
            # and provenance. Only the request destination may change scheme.
            request_url = link if atom else initial_https(link)
            article_host = destination(request_url)
        except Failure:
            continue
        if not embedded_entry_host(host, article_host):
            continue
        try:
            name, summary, text = entry_content(e, atom)
            if not atom and not text:
                text = django_weblog_body(e, base, uid, link, summary)
        except Failure as exc:
            if match or exc.code not in {"wall", "insufficient_evidence"}:
                raise
            continue
        except (etree.LxmlError, ValueError, RecursionError) as exc:
            if match:
                raise Failure("invalid_entry") from exc
            continue
        if (
            match
            and name
            and summary is not None
            and excerpt_host(channel, atom, host, request_url)
            and encoded_key(urldefrag(request_url).url) != encoded_key(base)
        ):
            fallback = Result(
                parse.partial(name, summary, "excerpt", "feed_excerpt", "excerpt"),
                source=dict(method="feed_excerpt", entry_id=uid, link=link, channel_title=title[:500]),
            )
        # A doubtful summary cannot provide evidence or authorize a link
        # traversal. Independently supplied full content still has to qualify.
        short_note = len(text) < 120 and (
            (len(text) >= 96 and len(text.split()) >= 12 and text.endswith((".", "!", "?")))
            or (len(text) >= 96 and text.endswith(("。", "！", "？")) and parse.han_count(text) >= 80)
            or (parse.han_count(text) >= 64 and finished_paragraphs(text, minimum=24))
        )
        if (
            not name
            or not trusted(text, 200_000, screened=True)
            or (len(text) < 120 and not short_note)
            or TRUNCATED.search(text)
            or len(set(parse.flat(text).split())) == 1
            and not re.search("[。！？]", text)
        ):
            if match and summary is None:
                raise Failure("wall")
            continue
        if not seen.isdisjoint(pair):
            raise Failure("ambiguous_entry")
        seen.update(pair)
        if body:
            body += "\n\n"
        ranges.append(dict(id=uid, link=link, title=name, start=len(body), end=len(body) + len(text)))
        body += text
        if len(ranges) == 4:
            break
    if not ranges:
        if match:
            if fallback:
                return fallback
            raise Failure("feed_miss")
        return Result(parse.partial(title, "", "metadata", "no_full_entries"))
    return Result(
        Candidate("document", ranges[0]["title"] if match else trusted(title, article=True) or host, body),
        source=dict(method="entry" if match else "issue", entries=ranges, total=len(entries), used=len(ranges)),
    )


def document(page: Page, *, public_article=False, url=""):
    if page.mime not in ("text/html", "application/xhtml+xml"):
        raise Failure("unsupported_type")
    raw = parse.html_text(page)
    tree = html.document_fromstring(raw, parser=html.HTMLParser(no_network=True, encoding="utf-8"))
    for n in tree.xpath("//meta[@name]"):
        if n.get("name", "").lower() in ("robots", "omnikeep", "googlebot") and re.search(
            r"\b(?:noarchive|nosnippet|none)\b", n.get("content", ""), re.I
        ):
            raise Failure("no_store")
    parse.check_access_schema(tree, url)
    title = tree.findtext(".//title", "")
    blocked = parse.article_wall(title, title=True) if public_article else parse.has_login_control(tree) or wall(title)
    if blocked:
        raise Failure("wall")
    return tree


def image_hint(tree, url):
    """Prefer item-specific declarations. Do not send an opaque query to another origin."""
    if tree.xpath("//base[@href]"):
        return None
    values = tree.xpath("//meta[@property='og:image']/@content")
    identity = [v for v in parse.og_urls(tree) if v.strip()]
    if len(values) != 1 or not parse.matching_og(identity, url):
        return None
    if any(
        v not in values
        for v in tree.xpath("//meta[@property='og:image:secure_url' or @property='og:image:url']/@content")
    ):
        return None
    raw = urljoin(url, values[0])
    image = urlsplit(raw)
    if (
        image.query
        or image.fragment
        or image.scheme != "https"
        or image.netloc != urlsplit(url).netloc
        or re.search(r"(?:logo|favicon|icon|default|avatar|placeholder|banner|sprite|pixel|blank)", image.path, re.I)
    ):
        return None
    if identity or any(urljoin(url, s) == raw for s in tree.xpath("//article//img/@src|//main//img/@src")):
        return raw
    return None


def region(tree, url):
    host = urlsplit(url).hostname
    selectors = {
        "go.dev": "//main//div[@class='Article']/div[@class='markdown']",
        "blog.rust-lang.org": "//section//div[@class='post']",
        "web.dev": "//article//div[contains(@class,'devsite-article-body')]",
        "developer.mozilla.org": "//main//div[contains(@class,'reference-layout__body')]",
    }
    if host in selectors:
        nodes = tree.xpath(selectors[host])
        if nodes:
            return nodes
    return parse.article_regions(tree)


def blocks(root):
    """Keep code and tables in source order, without counting boilerplate or duplicating nested lists."""
    tags = ("p", "li", "pre", "table", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "blockquote")
    walk = etree.iterwalk(root, events=("start",), tag=tags)
    for _, node in walk:
        if node.tag in {"blockquote", "dd"} and node.xpath(".//p"):
            continue
        if node.tag == "li" and node.xpath(".//li|.//p"):
            if not node.xpath(".//pre|.//table"):
                # Keep text before and after child lists; descendants are already included.
                for _, parts in parse.text_blocks(node):
                    if text := flat("".join(parts)):
                        yield node.tag, text
                walk.skip_subtree()
            continue
        walk.skip_subtree()
        if node.tag == "pre":
            line = node.text_content().strip()
        elif node.tag == "table":
            line = "\n".join(
                " | ".join(flat(cell.text_content()) for cell in row.xpath("./th|./td")) for row in node.xpath(".//tr")
            )
        else:
            line = flat(node.text_content())
        if line:
            yield node.tag, line


def incomplete_extra(text):
    return not text or text.endswith(("...", ":", "：", ",", "，")) or TRUNCATED.search(text.rstrip(".!。！"))


def note_decoration(link):
    """Allow section anchors, self-linked thumbnails and references in data tables."""
    parent = link.getparent()
    href = link.get("href", "")
    if link.get("role") == "button":
        return False
    if parent.tag in {"div", "span"} and {"post-meta", "entry-meta"}.intersection(parent.classes):
        return parse.card_metadata(parent) and not parse.reading_continuation(flat(link.text_content()))
    if parent.tag in {"td", "th"} and parent.xpath("ancestor::table[.//th]"):
        label = flat(link.text_content())
        return bool(
            re.match(r"^(?:https?://|/(?!/))", href, re.I)
            and not incomplete_extra(label)
            and not parse.reading_continuation(label)
            and not parse.article_wall(label, control=True)
        )
    if parent.tag in {"h2", "h3", "h4", "h5", "h6"}:
        return (
            bool(parent.get("id"))
            and href == "#" + parent.get("id")
            and not len(link)
            and flat(link.text or "") in {"", "#", "¶"}
        )
    return (
        parent.tag == "figure"
        and len(link) == 1
        and link[0].tag == "img"
        and not flat(link.text_content())
        and href == link[0].get("src")
        and bool(re.fullmatch(r"/(?!/)[\w./-]+\.(?:png|jpe?g|webp|gif|avif)", href, re.I))
        and not parse.article_wall(link[0].get("alt", ""), title=True)
    )


def complete_note(root, paragraphs, site_heading):
    """Require distinct, finished paragraphs. A code introduction is not a paragraph of evidence."""
    if not site_heading and (root.tag not in {"article", "main", "div", "section"} or len(root.xpath(".//h1")) != 1):
        return False
    links = root.xpath(".//a[not(ancestor::p or ancestor::h1 or ancestor::header or ancestor::li)]")
    if not all(note_decoration(link) for link in links):
        return False
    # Quotes, reference links and checklist labels may accompany finished
    # paragraphs. They cannot supply the missing prose of a teaser.
    if root.xpath(".//li[.//li or .//p]|.//table[not(.//tr) or .//table]|.//tr[count(./th|./td) < 2]"):
        return False
    for extra in root.xpath(".//li|.//blockquote"):
        text = flat(extra.text_content())
        if incomplete_extra(text):
            return False
        if extra.tag == "blockquote" and not ENDING.search(text):
            return False
        if extra.xpath(".//a"):
            if not any(c.isalpha() for c in "".join(extra.xpath(".//text()[not(ancestor::a)]"))):
                return False
            if any(incomplete_extra(flat(a.text_content())) for a in extra.xpath(".//a")):
                return False
    if any(not (value := flat(cell.text_content())) or TRUNCATED.search(value) for cell in root.xpath(".//td|.//th")):
        return False
    seen = set()
    substantial = 0
    short_han = 0
    for index, node in enumerate(paragraphs):
        text = flat(node.text_content())
        if not text or node.xpath("ancestor::blockquote or ancestor::li"):
            continue
        # A standfirst may be repeated as the opening paragraph. Keep
        # both in the source text, but count it only once as evidence.
        if index == 1 and text in seen:
            continue
        ending = node is paragraphs[-1] and parse.closing_ellipsis(text)
        if text in seen or (TRUNCATED.search(text) and not ending):
            return False
        seen.add(text)
        if text.endswith((":", "：")) and node.xpath("following-sibling::*[1][self::pre and normalize-space()]"):
            continue
        if not ending and not ENDING.search(text):
            return False
        count = parse.han_count(text)
        if len(text) >= 64 or count + len(re.findall(r"[\u3041-\u30ff]", text)) >= 32:
            substantial += 1
        if count >= 12 and not node.xpath(".//a|.//code"):
            # One long introduction cannot make a few captions a complete note.
            short_han += min(count, 32)
    return substantial >= 2 or short_han >= 120


def publisher_heading(root, url):
    selectors = {
        "blog.rust-lang.org": "./h2",
        "web.dev": "ancestor::article[1]/h1",
        "go.dev": ".//h1",
    }
    selector = selectors.get(urlsplit(url).hostname)
    headings = root.xpath(selector) if selector else []
    if len(headings) != 1:
        return ""
    text = headings[0].text_content()
    if parse.article_wall(text, title=True):
        raise Failure("wall")
    return trusted(text, article=True)


def article(page: Page, url: str, *, video=False, entry_title="", channel_title=""):
    """Keep all existing wall and identity checks before attempting a second parser."""
    tree = document(page, public_article=True, url=url)
    primary = None
    try:
        primary = parse.parse(page, url, url, "full", video, item_kind="article")
    except Failure as exc:
        if exc.code != "insufficient_evidence":
            raise
    if primary and primary.level == 3:
        return Result(primary, source={"method": "trafilatura"})
    is_video = video or parse.video_metadata(tree, url)
    parse.strip_forms(tree, url)
    roots = region(tree, url)
    if len(roots) > 1:
        raise Failure("multiple_articles")
    if roots and not is_video:
        root = roots[0]
        lines = list(blocks(root))
        paragraphs, prose = parse.story_prose(root)
        parse.check_article_blocks(root)
        site_heading = publisher_heading(root, url)
        title = site_heading or (primary.title if primary else trusted(root.xpath("string(.//h1)"), article=True))
        # A selected WordPress entry independently names a short post whose
        # template supplies only a document title. Never infer this from the site alone.
        sites = parse.site_labels(tree) | {channel_title.casefold()} if entry_title else set()
        if (
            entry_title
            and root.tag == "article"
            and not root.xpath(".//h1")
            and entry_title.casefold() not in sites
            and parse.matches_entry_title(entry_title, title, sites=sites)
            and entry_title.casefold() in parse.heading_variants(tree.findtext(".//title", ""), for_entry=True, sites=sites)
            and any(
                "canonical" in n.get("rel").casefold().split()
                for n in tree.xpath("//head/link[@rel and normalize-space(@href)]")
            )
        ):
            site_heading = title = entry_title
        body = "\n".join(text for _, text in lines)
        # Preformatted code is preserved verbatim. Check the last actual
        # prose even when a code sample follows a truncated preview.
        ending = next((text for tag, text in reversed(lines) if tag != "pre"), "")
        if (
            title
            and len(prose) >= 2
            and (len(body) >= 240 or complete_note(root, paragraphs, site_heading))
            and len(body) <= 1_000_000
            and not parse.article_truncated(ending)
            and trusted(body, 1_000_000, screened=True)
            and parse.complete_html(page)
        ):
            return Result(
                Candidate(
                    "article",
                    title,
                    body,
                    author=primary.author if primary else "",
                    published=primary.published if primary else "",
                    cover_candidate=primary.cover_candidate if primary else None,
                ),
                source={"method": "paragraphs"},
            )
    if primary:
        return Result(primary, source={"method": "preview"})
    raise Failure("insufficient_evidence")
