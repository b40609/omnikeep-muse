"""Readability-style main-content extraction (zero dependencies).

Turns a fetched HTML page into clean Markdown of the *article*, not the
whole page chrome. The v0.1 extractor dumped every text node outside
<nav>/<footer>, so saving a GitHub repo stored "Skip to content /
Navigation Menu / Sign in ..." as the content head. This module instead:

1. Parses a light DOM with bounded stack depth and prunes boilerplate
   subtrees (nav, header, footer, aside, forms, cookie/share/related
   blocks, hidden nodes).
2. Computes text/link-density stats in a single bottom-up pass and scores
   candidate containers the Readability way (including multi-comment
   discussion threads).
3. Renders only the winning container (plus qualifying siblings) to
   Markdown blocks with safe href encoding and non-mutating blockquote
   rendering.
4. Detects empty JS shells and login/subscription walls, falling back to
   JSON-LD ``articleBody`` or meta description while signaling
   ``body_found=False`` so callers never mark blocked pages as ``fetched``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser

logger = logging.getLogger(__name__)

MAX_DOM_DEPTH = 128
MAX_LEAF_DEPTH = 144
MAX_QUOTE_RENDER_DEPTH = 6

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
_CONTAINER_TAGS = {
    "div", "section", "article", "main", "ul", "ol", "table",
    "thead", "tbody", "dl", "figure", "header", "body", "html",
}
_LEAF_OVERFLOW_TAGS = _BLOCK_TAGS | {"a", "code", "td", "th"}
_SPA_ROOT_IDS = {
    "root", "__next", "app", "__nuxt", "svelte", "gatsby-focus-wrapper", "react-root",
}

_NEGATIVE_RE = re.compile(
    r"(^|[-_\s])(nav|menu|sidebar|side-bar|footer|masthead|cookie|banner|popup|modal|"
    r"newsletter|subscribe|social|share|sharing|related|recommend|"
    r"comment-?form|reply-?form|add-?comment|leave-?a-?comment|promo|"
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
    r"(article|content|post|entry|main|text|body|story|page|thread|discussion|comments?)",
    re.IGNORECASE,
)

# Whole-line UI boilerplate that survives pruning on some sites (non-heading blocks).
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

# Strict UI-only heading boilerplate so legitimate doc headings like
# "## History" or "## Search" are never dropped.
_HEADING_BOILERPLATE_RE = re.compile(
    r"^(skip to (main )?content|navigation menu|repository navigation|"
    r"repository files navigation|folders and files|appearance settings|"
    r"cookie(s| policy| settings)?|advertisement|sponsored)$",
    re.IGNORECASE,
)

# Signals for login/subscription walls (distinct patterns counted).
_WALL_PATTERNS = [
    re.compile(r"\b(sign|log)\s+in\s+to\s+(continue|read|view|unlock)\b", re.IGNORECASE),
    re.compile(r"\bsubscribe(\s+now)?\s+to\s+(continue|read|unlock|get\s+unlimited)\b", re.IGNORECASE),
    re.compile(r"\b(for\s+)?subscribers?\s+only\b", re.IGNORECASE),
    re.compile(r"\bmembers?[- ]only(\s+(story|article|content))?\b", re.IGNORECASE),
    re.compile(r"\bcreate\s+a\s+free\s+account\b", re.IGNORECASE),
    re.compile(r"\bstart\s+your\s+free\s+trial\b", re.IGNORECASE),
    re.compile(r"\balready\s+(a\s+subscriber|a\s+member|have\s+an\s+account)\b", re.IGNORECASE),
    re.compile(r"\bunlock\s+(this\s+article|full\s+access|unlimited\s+access)\b", re.IGNORECASE),
    re.compile(r"\bbecome\s+a\s+member\b", re.IGNORECASE),
    re.compile(r"\bcontinue\s+reading\s+(this\s+article|with\s+a\s+subscription)\b", re.IGNORECASE),
    re.compile(r"(登入|註冊|訂閱)(以|後)?(繼續|解鎖|查看)(閱讀|全文|完整內容)"),
    re.compile(r"(會員專屬|付費閱讀|成為會員|訂閱方案|已訂閱會員)"),
]

_JS_REQUIRED_RE = re.compile(
    r"(enable javascript|javascript is (disabled|required)|requires javascript|"
    r"need to enable javascript|請開啟\s*javascript)",
    re.IGNORECASE,
)


@dataclass
class ExtractionResult:
    title: str
    content_md: str
    body_found: bool = True
    blocked_reason: str | None = None
    parse_error: str | None = None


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
        self._overflow_depth: int = 0
        self._skip_depth: int = 0
        self._skip_tags_stack: list[str] = []
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.json_ld: list[str] = []
        self.has_spa_root: bool = False
        self._in_title = False
        self._json_ld_buf: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}

        if t == "meta":
            val = (attr.get("content") or "").strip()
            if val:
                for attr_name in ("property", "name"):
                    key = (attr.get(attr_name) or "").strip().lower()
                    if key and not self.meta.get(key):
                        self.meta[key] = val
            return

        if self._skip_depth > 0:
            if t not in _VOID_TAGS:
                self._skip_depth += 1
                self._skip_tags_stack.append(t)
            return

        if t == "title":
            self._in_title = True

        if t == "script" and attr.get("type", "").lower() == "application/ld+json":
            self._json_ld_buf = []
            self._skip_depth = 1
            self._skip_tags_stack.append(t)
            return

        if t in _SKIP_TAGS:
            if t not in _VOID_TAGS:
                self._skip_depth = 1
                self._skip_tags_stack.append(t)
            return

        node_id = attr.get("id", "").strip().lower()
        if node_id in _SPA_ROOT_IDS or "data-reactroot" in attr:
            self.has_spa_root = True

        # Implicit closes for common sloppy HTML.
        top = self._stack[-1].tag
        if self._overflow_depth == 0:
            if t in ("p", "div", "section", "article", "ul", "ol", "table", "h1", "h2", "h3", "h4") and top == "p":
                self._stack.pop()
            elif t == "li" and top == "li":
                self._stack.pop()
            elif t in ("td", "th") and top in ("td", "th"):
                self._stack.pop()
            elif t == "tr" and top in ("td", "th", "tr"):
                while self._stack[-1].tag in ("td", "th", "tr"):
                    self._stack.pop()

        # Depth cap: flatten excessive wrapper nesting without losing inner content.
        if len(self._stack) >= MAX_DOM_DEPTH:
            if t in _VOID_TAGS:
                if t == "br":
                    self._stack[-1].children.append(" ")
                return
            if t in _LEAF_OVERFLOW_TAGS and len(self._stack) < MAX_LEAF_DEPTH:
                node = _Node(t, attr, self._stack[-1])
                self._stack[-1].children.append(node)
                self._stack.append(node)
                return
            self._overflow_depth += 1
            return

        node = _Node(t, attr, self._stack[-1])
        self._stack[-1].children.append(node)
        if t not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS or t in _VOID_TAGS:
            if t == "meta":
                self.handle_starttag(tag, attrs)
            return
        prev_overflow = self._overflow_depth
        prev_stack_len = len(self._stack)
        self.handle_starttag(tag, attrs)
        if self._overflow_depth > prev_overflow:
            self._overflow_depth -= 1
        elif len(self._stack) > prev_stack_len:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False

        if self._skip_depth > 0:
            if t == "script" and self._json_ld_buf is not None:
                self.json_ld.append("".join(self._json_ld_buf))
                self._json_ld_buf = None
            # Unwind skip stack if matching tag is present.
            for i in range(len(self._skip_tags_stack) - 1, -1, -1):
                if self._skip_tags_stack[i] == t:
                    del self._skip_tags_stack[i:]
                    self._skip_depth = len(self._skip_tags_stack)
                    return
            return

        if self._overflow_depth > 0:
            # Close leaf tags pushed in the leaf buffer above MAX_DOM_DEPTH first.
            if len(self._stack) > MAX_DOM_DEPTH:
                for i in range(len(self._stack) - 1, MAX_DOM_DEPTH - 1, -1):
                    if self._stack[i].tag == t:
                        del self._stack[i:]
                        return
            self._overflow_depth -= 1
            return

        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == t:
                del self._stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if self._json_ld_buf is not None:
            self._json_ld_buf.append(data)
            return
        if self._skip_depth > 0:
            return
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


def _compute_text_stats(root: _Node) -> dict[int, tuple[int, int]]:
    """Single-pass iterative post-order computation of (total_chars, link_chars) per node."""
    stats: dict[int, tuple[int, int]] = {}
    # (node, visited_children)
    stack: list[tuple[_Node, bool]] = [(root, False)]
    while stack:
        node, visited = stack.pop()
        if visited:
            total = 0
            link = 0
            for child in node.children:
                if isinstance(child, str):
                    seg = " ".join(child.split())
                    if seg:
                        total += len(seg)
                elif not _is_boilerplate(child):
                    ct, cl = stats.get(id(child), (0, 0))
                    total += ct
                    link += cl
            if node.tag == "a":
                link = total
            stats[id(node)] = (total, link)
        else:
            stack.append((node, True))
            for child in reversed(node.children):
                if isinstance(child, _Node) and not _is_boilerplate(child):
                    stack.append((child, False))
    return stats


def _link_density(node: _Node, stats: dict[int, tuple[int, int]] | None = None) -> float:
    if stats is not None:
        pair = stats.get(id(node))
        if pair is not None:
            total, link = pair
            return (link / total) if total > 0 else 0.0
    total = len(_text_of(node))
    if total == 0:
        return 0.0
    return len(_text_of(node, links_only=True)) / total


def _sanitize_markdown_href(href: str) -> str:
    """Return a Markdown-safe http(s) URL by percent-encoding parens, spaces, and control chars."""
    href = href.strip()
    if not href.startswith(("http://", "https://")):
        return ""
    out: list[str] = []
    for ch in href:
        code = ord(ch)
        if code <= 0x1F or code == 0x7F or ch in " ()<>":
            out.append(f"%{code:02X}")
        else:
            out.append(ch)
    return "".join(out)


def _format_md_link(label: str, raw_href: str) -> str:
    href = _sanitize_markdown_href(raw_href)
    if label and href and label != raw_href.strip():
        safe_label = label.replace("[", "\\[").replace("]", "\\]")
        return f"[{safe_label}]({href})"
    return label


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


def _has_block_children(node: _Node) -> bool:
    for c in node.children:
        if isinstance(c, _Node) and (c.tag in _BLOCK_TAGS or c.tag in _CONTAINER_TAGS):
            return True
    return False


def _score_candidates(
    root: _Node, stats: dict[int, tuple[int, int]]
) -> dict[int, float]:
    scores: dict[int, float] = {}
    nodes: dict[int, _Node] = {}
    short_counts: dict[int, int] = {}

    def add(node: _Node, value: float) -> None:
        if node.tag not in _CANDIDATE_TAGS:
            return
        nid = id(node)
        if nid not in scores:
            scores[nid] = _class_weight(node)
            nodes[nid] = node
        scores[nid] += value

    def record_short(node: _Node) -> None:
        if node.tag not in _CANDIDATE_TAGS:
            return
        nid = id(node)
        if nid not in nodes:
            nodes[nid] = node
        short_counts[nid] = short_counts.get(nid, 0) + 1

    for node in _iter_nodes(root):
        is_para = node.tag in _PARAGRAPH_TAGS
        is_leaf_block = (
            node.tag in ("div", "article", "section") and not _has_block_children(node)
        )
        if not is_para and not is_leaf_block:
            continue
        text = _text_of(node)
        compact_len = len(re.sub(r"\s+", "", text))
        if compact_len < 8:
            continue
        if compact_len < 40:
            if not _BOILERPLATE_LINE_RE.match(text) and _link_density(node, stats) <= 0.4:
                parent = node.parent
                grandparent = parent.parent if parent else None
                if parent is not None:
                    record_short(parent)
                if grandparent is not None:
                    record_short(grandparent)
            continue
        commas = text.count(",") + text.count("，") + text.count("、")
        value = 1.0 + min(commas, 10) + min(compact_len / 100.0, 3.0)
        parent = node.parent
        grandparent = parent.parent if parent else None
        if parent is not None:
            add(parent, value)
        if grandparent is not None:
            add(grandparent, value / 2.0)

    # Multi-comment / discussion threads: reward containers with >=3 short non-boilerplate items.
    for nid, cnt in short_counts.items():
        if cnt >= 3:
            add(nodes[nid], cnt * 1.2)

    # Penalise link-dense candidates (menus, file lists, tag clouds) in O(1) per candidate.
    for nid, node in nodes.items():
        if nid not in scores:
            continue
        density = _link_density(node, stats)
        if density > 0.3:
            scores[nid] *= max(0.05, 1.0 - density)
    return scores


def _inline_text(node: _Node) -> str:
    parts: list[str] = []

    def walk(n: _Node, depth: int) -> None:
        if depth > MAX_LEAF_DEPTH:
            parts.append(_text_of(n))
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
                href = child.attrs.get("href", "")
                formatted = _format_md_link(label, href)
                if formatted:
                    parts.append(formatted)
            elif child.tag == "code":
                code = _text_of(child)
                parts.append(f"`{code}`" if code and len(code) < 120 else code)
            elif child.tag == "img":
                continue
            else:
                walk(child, depth + 1)

    walk(node, 0)
    text = " ".join("".join(parts).split())
    return re.sub(r"\s+([，。！？；：、,.!?;:])", r"\1", text).strip()


def _render_blocks(
    root: _Node, stats: dict[int, tuple[int, int]] | None = None
) -> list[str]:
    if stats is None:
        stats = _compute_text_stats(root)

    def emit(out: list[str], block: str, *, is_heading: bool = False) -> None:
        block = block.strip()
        if not block:
            return
        if is_heading:
            plain = re.sub(r"^#{1,6}\s+", "", block).strip()
            if _HEADING_BOILERPLATE_RE.match(plain):
                return
        else:
            plain = re.sub(r"^[-*]\s+|^>\s?", "", block).strip()
            if _BOILERPLATE_LINE_RE.match(plain):
                return
        if out and out[-1] == block:
            return
        out.append(block)

    def render(node: _Node, out: list[str], depth: int, quote_depth: int = 0) -> None:
        if _is_boilerplate(node):
            return
        if depth > MAX_LEAF_DEPTH:
            # Never drop deep text silently; flatten remaining subtree.
            text = _text_of(node)
            if text:
                emit(out, text)
            return
        tag = node.tag
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = _inline_text(node)
            if text:
                emit(out, "#" * int(tag[1]) + " " + text, is_heading=True)
            return
        if tag == "pre":
            raw = "".join(
                c if isinstance(c, str) else _raw_text(c) for c in node.children
            ).strip("\n")
            if raw.strip():
                emit(out, "```\n" + raw.rstrip() + "\n```")
            return
        if tag == "blockquote":
            # Render children into an isolated local list — never mutate outer `out`.
            inner: list[str] = []
            loose_buf: list[str] = []

            def flush_loose() -> None:
                txt = " ".join("".join(loose_buf).split()).strip()
                loose_buf.clear()
                if txt:
                    emit(inner, txt)

            for child in node.children:
                if isinstance(child, str):
                    loose_buf.append(child)
                elif _is_boilerplate(child):
                    continue
                elif child.tag in _BLOCK_TAGS or child.tag in _CONTAINER_TAGS:
                    flush_loose()
                    render(child, inner, depth + 1, quote_depth + 1)
                else:
                    loose_buf.append(" " + _inline_text(child) + " ")
            flush_loose()
            text = "\n\n".join(inner) if inner else _inline_text(node)
            if text:
                if quote_depth < MAX_QUOTE_RENDER_DEPTH:
                    quoted = "\n".join("> " + line if line else ">" for line in text.splitlines())
                else:
                    quoted = text
                emit(out, quoted)
            return
        if tag == "li":
            nested = [c for c in node.children if isinstance(c, _Node) and c.tag in ("ul", "ol")]
            text = _inline_text(_li_without_nested(node, nested))
            if text and not (len(text) < 200 and _link_density(node, stats) > 0.8):
                emit(out, "- " + text)
            for sub in nested:
                for child in sub.children:
                    if isinstance(child, _Node) and child.tag == "li":
                        sub_text = _inline_text(child)
                        if sub_text:
                            emit(out, "  - " + sub_text)
            return
        if tag == "tr":
            cells = [
                _inline_text(c)
                for c in node.children
                if isinstance(c, _Node) and c.tag in ("td", "th")
            ]
            cells = [c for c in cells if c]
            if cells:
                emit(out, " | ".join(cells))
            return
        if tag in ("p", "figcaption", "dt", "dd", "summary"):
            text = _inline_text(node)
            if not text:
                return
            if len(text) < 200 and _link_density(node, stats) > 0.6:
                return
            emit(out, ("**" + text + "**") if tag == "dt" else text)
            return

        # Container: buffer loose inline text, recurse into block children.
        buf: list[str] = []
        is_leaf = not _has_block_children(node)
        min_loose = 8 if (is_leaf and _link_density(node, stats) <= 0.5) else 40

        def flush() -> None:
            text = " ".join("".join(buf).split()).strip()
            buf.clear()
            if len(re.sub(r"\s+", "", text)) >= min_loose:
                emit(out, text)

        for child in node.children:
            if isinstance(child, str):
                buf.append(child)
            elif _is_boilerplate(child):
                continue
            elif child.tag in _BLOCK_TAGS or child.tag in _CONTAINER_TAGS:
                flush()
                render(child, out, depth + 1, quote_depth)
            elif child.tag == "a":
                label = _text_of(child)
                href = child.attrs.get("href", "")
                formatted = _format_md_link(label, href)
                if formatted:
                    buf.append(f" {formatted} ")
            elif child.tag == "br":
                buf.append(" ")
            elif child.tag == "img":
                continue
            else:
                buf.append(" " + _inline_text(child) + " ")
        flush()

    blocks: list[str] = []
    render(root, blocks, 0, 0)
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


def _detect_wall(content: str, *, has_spa_root: bool) -> str | None:
    """Return a block reason ('js_shell' | 'login_wall' | 'empty_body') or None if real body."""
    compact = re.sub(r"\s+", "", content)
    if not compact:
        return "js_shell" if has_spa_root else "empty_body"
    if has_spa_root and len(compact) < 80:
        return "js_shell"
    if len(compact) < 200 and _JS_REQUIRED_RE.search(content):
        return "js_shell"
    wall_hits = sum(1 for pat in _WALL_PATTERNS if pat.search(content))
    if wall_hits >= 2 and len(compact) < 1500:
        return "login_wall"
    if wall_hits >= 1 and len(compact) < 400:
        return "login_wall"
    return None


def extract_html(html_text: str) -> ExtractionResult:
    """Extract structured title, Markdown body, body_found status, and parse error info."""
    parser = _DOMParser()
    parse_error: str | None = None
    try:
        parser.feed(html_text)
        parser.close()
    except (AssertionError, RuntimeError, ValueError) as exc:
        # Preserve whatever partial DOM was built while keeping the failure observable.
        parse_error = f"{type(exc).__name__}: {exc}"
        logger.warning("HTML parse error (partial DOM retained): %s", parse_error)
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

    stats = _compute_text_stats(root)
    scores = _score_candidates(root, stats)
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
            if not any(b.startswith("# ") for c in chosen for b in _render_blocks(c, stats)[:1]):
                for sib in siblings:
                    if sib is top:
                        break
                    if sib.tag == "h1":
                        chosen.insert(0, sib)
                        break
        for node in chosen:
            blocks.extend(_render_blocks(node, stats))

    content = "\n\n".join(blocks).strip()
    if len(re.sub(r"\s+", "", content)) < 200 and len(blocks) < 3:
        fallback = "\n\n".join(_render_blocks(body, stats)).strip()
        if len(fallback) > len(content):
            content = fallback

    headline, article_body = _json_ld_article_body(parser.json_ld)
    if article_body and len(article_body) > max(500, len(content)):
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", article_body) if p.strip()]
        content = "\n\n".join(paragraphs)
        if headline and not title:
            title = headline

    blocked_reason = _detect_wall(content, has_spa_root=parser.has_spa_root)
    body_found = blocked_reason is None

    if not body_found:
        # Keep meta description as fallback text, while body_found stays False.
        content = description if description else ""
    elif description and len(content) < 600 and description not in content:
        if content.startswith("#"):
            head, _, rest = content.partition("\n\n")
            content = head + "\n\n" + description + ("\n\n" + rest if rest else "")
        elif content:
            content = description + "\n\n" + content
        else:
            content = description

    return ExtractionResult(
        title=title,
        content_md=content.strip(),
        body_found=body_found,
        blocked_reason=blocked_reason,
        parse_error=parse_error,
    )


def html_to_markdown(html_text: str) -> tuple[str, str]:
    """Extract (title, main-content Markdown) from an HTML page."""
    res = extract_html(html_text)
    return res.title, res.content_md
