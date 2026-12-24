"""Readability-style main-content extraction (zero dependencies).

Turns a fetched HTML page into clean Markdown of the *article*, not the
whole page chrome. The v0.1 extractor dumped every text node outside
<nav>/<footer>, so saving a GitHub repo stored "Skip to content /
Navigation Menu / Sign in ..." as the content head. This module instead:

1. Parses a light DOM and prunes boilerplate subtrees (nav, header,
   footer, aside, forms, cookie/share/related blocks, hidden nodes).
2. Scores candidate containers the Readability way: long, comma-rich
   paragraphs vote for their parent/grandparent; link-dense or
   negatively-classed containers are penalised.
3. Renders only the winning container (plus qualifying siblings) to
   Markdown blocks, dropping UI boilerplate lines and duplicates.
4. Falls back to JSON-LD ``articleBody`` / meta description when the
   extracted body is thin (login walls, JS shells).
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_SKIP_TAGS = {
    "script", "style", "noscript", "svg", "nav", "footer", "aside",
    "form", "button", "select", "textarea", "input", "iframe", "object",
    "embed", "canvas", "dialog", "template", "picture",
}
_SKIP_ROLES = {"banner", "contentinfo", "navigation", "complementary", "search", "menubar", "toolbar"}
_CANDIDATE_TAGS = {"article", "main", "section", "div", "td", "body"}
_PARAGRAPH_TAGS = {"p", "pre", "blockquote", "li", "figcaption", "dd"}
_BLOCK_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre", "blockquote",
    "figcaption", "dt", "dd", "tr", "summary",
}

_NEGATIVE_RE = re.compile(
    r"(^|[-_\s])(nav|menu|sidebar|side-bar|footer|masthead|cookie|banner|popup|modal|"
    r"newsletter|subscribe|social|share|sharing|related|recommend|comment|promo|"
    r"advert|breadcrumb|pagination|toolbar|login|sign-?in|sign-?up|auth|paywall|"
    r"toast|toc|table-of-contents|widget|rail|outbrain|taboola|disqus|"
    r"global-header|site-header|page-header|header-bar|topbar|top-bar)([-_\s]|$)",
    re.IGNORECASE,
)
_STRONG_POSITIVE_RE = re.compile(
    r"(markdown-body|article-body|post-content|entry-content|article-content|"
    r"story-body|main-content|readme|prose|rich-text)",
    re.IGNORECASE,
)
_POSITIVE_RE = re.compile(
    r"(article|content|post|entry|main|text|body|story|page)",
    re.IGNORECASE,
)

# Whole-line UI boilerplate that survives pruning on some sites.
_BOILERPLATE_LINE_RE = re.compile(
    r"^(skip to (main )?content|navigation menu|repository navigation|"
    r"sign in|sign up|log in|log out|register|search|menu|dismiss( alert)?|"
    r"appearance settings|you (signed|switched|must be signed in).*|"
    r"reload to refresh your session\.?|must be signed in.*|"
    r"subscribe( now| to.*)?|follow us|share( this| on.*)?|advertisement|"
    r"sponsored|cookie(s| policy| settings)?|accept( all)? cookies|"
    r"we use cookies.*|this site uses cookies.*|enable javascript.*|"
    r"javascript is (disabled|required).*|please enable.*|"
    r"you can.t perform that action.*|report repository|view all files|"
    r"open more actions menu|go to file|latest commit|history|"
    r"folders and files|repository files navigation|"
    r"\{\{.*\}\}|loading\.{0,3}|read more|show more|see more)$",
    re.IGNORECASE,
)


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "_Node | None") -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []
        self.parent = parent

    def class_id(self) -> str:
        return " ".join(
            filter(None, [self.attrs.get("class", ""), self.attrs.get("id", "")])
        )


class _DOMParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("[document]", {}, None)
        self._stack: list[_Node] = [self.root]
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.json_ld: list[str] = []
        self._in_title = False
        self._json_ld_buf: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        if t == "meta":
            key = (attr.get("property") or attr.get("name") or "").lower()
            if key and attr.get("content"):
                self.meta.setdefault(key, attr["content"].strip())
            return
        if t == "title":
            self._in_title = True
        if t == "script" and attr.get("type", "").lower() == "application/ld+json":
            self._json_ld_buf = []
        # Implicit closes for the common sloppy cases.
        top = self._stack[-1].tag
        if t in ("p", "div", "section", "article", "ul", "ol", "table", "h1", "h2", "h3", "h4") and top == "p":
            self._stack.pop()
        elif t == "li" and top == "li":
            self._stack.pop()
        elif t in ("td", "th") and top in ("td", "th"):
            self._stack.pop()
        elif t == "tr" and top in ("td", "th", "tr"):
            while self._stack[-1].tag in ("td", "th", "tr"):
                self._stack.pop()
        node = _Node(t, attr, self._stack[-1])
        self._stack[-1].children.append(node)
        if t not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID_TAGS and len(self._stack) > 1:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        if t == "script" and self._json_ld_buf is not None:
            self.json_ld.append("".join(self._json_ld_buf))
            self._json_ld_buf = None
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == t:
                del self._stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if self._json_ld_buf is not None:
            self._json_ld_buf.append(data)
        if self._in_title:
            self.title_parts.append(data)
            return
        if data:
            self._stack[-1].children.append(data)


def _is_hidden(node: _Node) -> bool:
    if "hidden" in node.attrs or node.attrs.get("aria-hidden", "").lower() == "true":
        return True
    style = node.attrs.get("style", "").replace(" ", "").lower()
    return "display:none" in style or "visibility:hidden" in style


def _inside_article(node: _Node) -> bool:
    cur = node.parent
    while cur is not None:
        if cur.tag in ("article", "main"):
            return True
        cur = cur.parent
    return False


def _is_boilerplate(node: _Node) -> bool:
    """True if this subtree is page chrome, not content."""
    if node.tag in _SKIP_TAGS or _is_hidden(node):
        return True
    if node.attrs.get("role", "").lower() in _SKIP_ROLES:
        return True
    if node.tag == "header" and not _inside_article(node):
        return True
    if node.tag in ("div", "section", "header", "ul", "span"):
        cid = node.class_id()
        if cid and _NEGATIVE_RE.search(cid) and not _STRONG_POSITIVE_RE.search(cid):
            return True
    return False


def _iter_nodes(root: _Node):
    """Yield element nodes in document order, pruning boilerplate subtrees."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        for child in reversed(node.children):
            if isinstance(child, _Node) and not _is_boilerplate(child):
                stack.append(child)


def _text_of(node: _Node, *, links_only: bool = False) -> str:
    parts: list[str] = []
    in_link = 0
    # Iterative walk tracking <a> depth via sentinel markers.
    work: list[tuple[_Node | str, bool]] = [(c, False) for c in reversed(node.children)]
    while work:
        item, exiting = work.pop()
        if exiting:
            if isinstance(item, _Node) and item.tag == "a":
                in_link -= 1
            continue
        if isinstance(item, str):
            if not links_only or in_link > 0:
                parts.append(item)
            continue
        if _is_boilerplate(item):
            continue
        if item.tag == "br":
            parts.append(" ")
            continue
        if item.tag == "a":
            in_link += 1
            work.append((item, True))
        for child in reversed(item.children):
            work.append((child, False))
    return " ".join("".join(parts).split())


def _link_density(node: _Node) -> float:
    total = len(_text_of(node))
    if total == 0:
        return 0.0
    return len(_text_of(node, links_only=True)) / total


def _class_weight(node: _Node) -> float:
    cid = node.class_id()
    weight = 0.0
    if node.tag == "article":
        weight += 25.0
    elif node.tag == "main":
        weight += 15.0
    if cid:
        if _STRONG_POSITIVE_RE.search(cid):
            weight += 40.0
        elif _POSITIVE_RE.search(cid):
            weight += 10.0
        if _NEGATIVE_RE.search(cid):
            weight -= 40.0
    return weight


def _score_candidates(root: _Node) -> dict[int, float]:
    scores: dict[int, float] = {}
    nodes: dict[int, _Node] = {}

    def add(node: _Node, value: float) -> None:
        if node.tag not in _CANDIDATE_TAGS:
            return
        if id(node) not in scores:
            scores[id(node)] = _class_weight(node)
            nodes[id(node)] = node
        scores[id(node)] += value

    for node in _iter_nodes(root):
        if node.tag not in _PARAGRAPH_TAGS:
            continue
        text = _text_of(node)
        compact_len = len(re.sub(r"\s+", "", text))
        if compact_len < 40:
            continue
        commas = text.count(",") + text.count("，") + text.count("、")
        value = 1.0 + min(commas, 10) + min(compact_len / 100.0, 3.0)
        parent = node.parent
        grandparent = parent.parent if parent else None
        if parent is not None:
            add(parent, value)
        if grandparent is not None:
            add(grandparent, value / 2.0)

    # Penalise link-dense candidates (menus, file lists, tag clouds).
    for nid, node in nodes.items():
        density = _link_density(node)
        if density > 0.3:
            scores[nid] *= max(0.05, 1.0 - density)
    return scores


def _inline_text(node: _Node) -> str:
    parts: list[str] = []

    def walk(n: _Node, depth: int) -> None:
        if depth > 60:
            return
        for child in n.children:
            if isinstance(child, str):
                parts.append(child)
            elif _is_boilerplate(child):
                continue
            elif child.tag == "br":
                parts.append(" ")
            elif child.tag == "a":
                label = _text_of(child)
                href = child.attrs.get("href", "").strip()
                if label and href.startswith(("http://", "https://")) and label != href:
                    parts.append(f"[{label}]({href})")
                elif label:
                    parts.append(label)
            elif child.tag == "code":
                code = _text_of(child)
                parts.append(f"`{code}`" if code and len(code) < 120 else code)
            elif child.tag == "img":
                continue
            else:
                walk(child, depth + 1)

    walk(node, 0)
    text = " ".join("".join(parts).split())
    # Markdown links can pick up doubled spaces inside the label; normalise.
    return re.sub(r"\s+([，。！？；：、,.!?;:])", r"\1", text).strip()


def _render_blocks(root: _Node) -> list[str]:
    blocks: list[str] = []

    def emit(block: str) -> None:
        block = block.strip()
        if not block:
            return
        plain = re.sub(r"^#{1,6}\s+|^[-*]\s+|^>\s?", "", block).strip()
        if _BOILERPLATE_LINE_RE.match(plain):
            return
        if blocks and blocks[-1] == block:
            return
        blocks.append(block)

    def render(node: _Node, depth: int) -> None:
        if depth > 80 or _is_boilerplate(node):
            return
        tag = node.tag
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = _inline_text(node)
            if text:
                emit("#" * int(tag[1]) + " " + text)
            return
        if tag == "pre":
            raw = "".join(
                c if isinstance(c, str) else _raw_text(c) for c in node.children
            ).strip("\n")
            if raw.strip():
                emit("```\n" + raw.rstrip() + "\n```")
            return
        if tag == "blockquote":
            inner: list[str] = []
            saved = blocks[:]
            del blocks[:]
            for child in node.children:
                if isinstance(child, _Node):
                    render(child, depth + 1)
            inner = blocks[:]
            del blocks[:]
            blocks.extend(saved)
            text = "\n\n".join(inner) if inner else _inline_text(node)
            if text:
                emit("\n".join("> " + line if line else ">" for line in text.splitlines()))
            return
        if tag == "li":
            nested = [c for c in node.children if isinstance(c, _Node) and c.tag in ("ul", "ol")]
            text = _inline_text(_li_without_nested(node, nested))
            if text and not (len(text) < 200 and _link_density(node) > 0.8):
                emit("- " + text)
            for sub in nested:
                for child in sub.children:
                    if isinstance(child, _Node) and child.tag == "li":
                        sub_text = _inline_text(child)
                        if sub_text:
                            emit("  - " + sub_text)
            return
        if tag == "tr":
            cells = [
                _inline_text(c)
                for c in node.children
                if isinstance(c, _Node) and c.tag in ("td", "th")
            ]
            cells = [c for c in cells if c]
            if cells:
                emit(" | ".join(cells))
            return
        if tag in ("p", "figcaption", "dt", "dd", "summary"):
            text = _inline_text(node)
            if not text:
                return
            if len(text) < 200 and _link_density(node) > 0.6:
                return
            emit(("**" + text + "**") if tag == "dt" else text)
            return
        # Container: buffer loose inline text, recurse into block children.
        buf: list[str] = []

        def flush() -> None:
            text = " ".join("".join(buf).split()).strip()
            buf.clear()
            if len(re.sub(r"\s+", "", text)) >= 40:
                emit(text)

        for child in node.children:
            if isinstance(child, str):
                buf.append(child)
            elif _is_boilerplate(child):
                continue
            elif child.tag in _BLOCK_TAGS or child.tag in (
                "div", "section", "article", "main", "ul", "ol", "table",
                "thead", "tbody", "dl", "figure", "header", "body", "html",
            ):
                flush()
                render(child, depth + 1)
            elif child.tag == "a":
                label = _text_of(child)
                href = child.attrs.get("href", "").strip()
                if label and href.startswith(("http://", "https://")):
                    buf.append(f" [{label}]({href}) ")
                elif label:
                    buf.append(f" {label} ")
            elif child.tag == "br":
                buf.append(" ")
            elif child.tag == "img":
                continue
            else:
                buf.append(" " + _inline_text(child) + " ")
        flush()

    render(root, 0)
    # Drop exact duplicate blocks anywhere (repeated About/sidebar echoes).
    seen: set[str] = set()
    unique: list[str] = []
    for block in blocks:
        key = re.sub(r"\s+", " ", block).strip().lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(block)
    return unique


def _raw_text(node: _Node) -> str:
    parts: list[str] = []
    stack: list[_Node | str] = list(reversed(node.children))
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif not _is_boilerplate(item):
            if item.tag == "br":
                parts.append("\n")
            for child in reversed(item.children):
                stack.append(child)
    return "".join(parts)


def _li_without_nested(node: _Node, nested: list[_Node]) -> _Node:
    if not nested:
        return node
    clone = _Node(node.tag, node.attrs, node.parent)
    clone.children = [c for c in node.children if c not in nested]
    return clone


def _json_ld_article_body(scripts: list[str]) -> tuple[str, str]:
    """Return (headline, articleBody) from JSON-LD, longest body wins."""
    best_headline, best_body = "", ""

    def walk(obj: object) -> None:
        nonlocal best_headline, best_body
        if isinstance(obj, dict):
            body = obj.get("articleBody")
            if isinstance(body, str) and len(body) > len(best_body):
                best_body = body.strip()
                headline = obj.get("headline") or obj.get("name") or ""
                if isinstance(headline, str):
                    best_headline = headline.strip()
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    for raw in scripts:
        try:
            walk(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return best_headline, best_body


def html_to_markdown(html_text: str) -> tuple[str, str]:
    """Extract (title, main-content Markdown) from an HTML page."""
    parser = _DOMParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        # Malformed HTML must never lose the save; fall through with
        # whatever partial DOM was built.
        pass
    root = parser.root

    title = " ".join("".join(parser.title_parts).split()).strip()
    if not title:
        title = parser.meta.get("og:title") or parser.meta.get("twitter:title") or ""
    description = (
        parser.meta.get("og:description")
        or parser.meta.get("description")
        or parser.meta.get("twitter:description")
        or ""
    ).strip()

    body = root
    for node in _iter_nodes(root):
        if node.tag == "body":
            body = node
            break

    scores = _score_candidates(root)
    node_by_id = {id(n): n for n in _iter_nodes(root)}
    ranked = sorted(
        ((score, node_by_id[nid]) for nid, score in scores.items() if nid in node_by_id),
        key=lambda pair: pair[0],
        reverse=True,
    )

    blocks: list[str] = []
    if ranked and ranked[0][0] > 0:
        top_score, top = ranked[0]
        chosen: list[_Node] = [top]
        # Pull in qualifying siblings (split articles) in document order.
        if top.parent is not None and top.tag != "body":
            threshold = max(10.0, top_score * 0.2)
            siblings = [
                c for c in top.parent.children
                if isinstance(c, _Node) and not _is_boilerplate(c)
            ]
            chosen = [
                c for c in siblings
                if c is top or scores.get(id(c), 0.0) >= threshold
            ] or [top]
            # Keep a preceding headline that sits outside the article node.
            if not any(b.startswith("# ") for c in chosen for b in _render_blocks(c)[:1]):
                for sib in siblings:
                    if sib is top:
                        break
                    if sib.tag == "h1":
                        chosen.insert(0, sib)
                        break
        for node in chosen:
            blocks.extend(_render_blocks(node))

    content = "\n\n".join(blocks).strip()
    if len(re.sub(r"\s+", "", content)) < 200:
        fallback = "\n\n".join(_render_blocks(body)).strip()
        if len(fallback) > len(content):
            content = fallback

    headline, article_body = _json_ld_article_body(parser.json_ld)
    if article_body and len(article_body) > max(500, len(content)):
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", article_body) if p.strip()]
        content = "\n\n".join(paragraphs)
        if headline and not title:
            title = headline

    if description and len(content) < 600 and description not in content:
        if content.startswith("#"):
            head, _, rest = content.partition("\n\n")
            content = head + "\n\n" + description + ("\n\n" + rest if rest else "")
        elif content:
            content = description + "\n\n" + content
        else:
            content = description

    return title, content.strip()
