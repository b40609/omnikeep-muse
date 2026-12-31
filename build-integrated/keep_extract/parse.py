"""Turn anonymous responses into plain-text keepcore document candidates."""

import re
from copy import deepcopy
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree as safe_xml
from defusedxml.common import DefusedXmlException
import lxml.etree as etree
from lxml import html
from trafilatura import extract

from keepcore.access import (
    Access, INTERACTION, METER, OFFER, READ_SCOPE, access_verdict, article_wall,
    membership_gate, membership_signal, newsletter_invite, reading_continuation,
)
from keepcore.db import decode
from .covers import candidate_url
from .identity import (
    encoded_key,
    matches_metadata as matches_metadata,
    matching_og as matching_og,
    same_article as same_article,
    wordpress_post,
    www_redirect as www_redirect,
)
from .net import CHARSET, LATIN1, LEGACY_CODECS, Failure, Page, canonical, feed_bytes

XML = {"application/atom+xml", "application/rss+xml", "application/xml", "text/xml", "application/rdf+xml"}
TRUNCATED = re.compile(r"""(?:read more|continue reading|繼續閱讀|閱讀全文|…|\.\.\.)["”’」』）】)]*\s*$""", re.I)
PLATFORMS = {
    "facebook",
    "instagram",
    "x",
    "twitter",
    "youtube",
    "threads",
    "reddit",
    "tiktok",
    "github",
    "linkedin",
    "home",
    "首頁",
    "loading",
    "error",
    "page not found",
    "not found",
    "sign up",
    "註冊",
    "access denied",
}
# Generic platform metadata keeps its conservative rules.
ACCESS_WALL = (
    r"^(?:captcha\b|just a moment\b|access denied|404\b)|"
    r"請先登[入錄]|登[入錄]後(?:繼續|閱讀)|訂閱(?:後|以)(?:繼續|閱讀)|"
    r"(?:log ?in|sign ?in|subscribe|register|sign up) to (?:read|view|continue|access|see|unlock)|"
    r"verify (?:that )?you are human|enable javascript (?:and cookies |to )|"
    r"checking your browser|unusual traffic|this (?:page|content) (?:isn't|is not) available"
)
INVISIBLE = (
    "self::noscript or self::template or (self::dialog and not(@open)) or @hidden or "
    "translate(@aria-hidden, 'TRUE', 'true')='true'"
)
WALL = re.compile(r"^(?:登入|登錄|註冊|log ?in\b|sign ?in\b|sign up\b)|" + ACCESS_WALL, re.I)
COUNTS = re.compile(
    r"^[\d,.]+\s*(?:[kmb萬億則個]\s*)*(?:comments?\b|likes?\b|views?\b|shares?\b|留言|評論|讚|次觀看|分享)", re.I
)
NAVIGATION = {"articles", "blog", "menu", "navigation", "posts", "videos", "文章列表", "選單"}
TITLE_SEPARATOR = re.compile(r"\s*｜\s*|\s+(?:[|–—·•-]|::)\s+")
# Confirmed on distinct publisher pages. Scope to the host and description field:
# the same sentence can be real evidence in a project README or article body.
SITE_DESCRIPTIONS = {
    "blog.rust-lang.org": {"empowering everyone to build reliable and efficient software"},
}


@dataclass(frozen=True)
class Candidate:
    kind: str
    title: str = ""
    body: str = ""
    author: str = ""
    published: str = ""
    reason: str = ""
    entry_id: str = ""
    # Ephemeral identity hint only. Never copied to a document or card.
    cover_candidate: str | None = None

    @property
    def level(self) -> int:
        return {"metadata": 1, "article": 3, "transcript": 3, "document": 3, "post": 3}.get(self.kind, 2)


def flat(value: str) -> str:
    return " ".join(value.split())


def closing_ellipsis(text: str) -> bool:
    """A final aside after a finished sentence, not a cut-off paragraph or a more link."""
    last = text.rsplit("\n", 1)[-1].rstrip(' \t"”’」』）】)')
    if not last.endswith(("……", "...")):
        return False
    before = last.removesuffix("……").removesuffix("...").rstrip()
    # A brief aside after a complete sentence, or a Chinese sign-off.
    if TRUNCATED.search(before):
        return False
    return bool(
        re.search(r"[。！？.!?]\s*[\w ,，'’]{3,24}$", before)
        or re.fullmatch(r"[\u3400-\u9fff]{2,12}，[\u3400-\u9fff]{2,10}(?:見|再會)", before)
    )


def article_truncated(text: str) -> bool:
    return bool(TRUNCATED.search(text)) and not closing_ellipsis(text)


def trusted(value: str, limit: int = 500, *, article=False, screened=False, excerpt=False) -> str:
    text = flat(value)
    key = re.sub(r"[\W_]+", " ", text).strip().casefold()
    if (
        not key
        or len(text) > limit
        or not any(c.isalpha() for c in key)
        or key in PLATFORMS
        or all(part in PLATFORMS for part in key.split())
        or (not screened and (article_wall(text, excerpt=excerpt) if article else WALL.search(key)))
        or COUNTS.match(text.strip(" -|–—·"))
        or COUNTS.match(key)
        or "\ufffd" in text
    ):
        return ""
    return text


def wall(text: str) -> bool:
    return bool(WALL.search(flat(text).strip(" -|–—·")))


def inline_property(style, prop):
    # Honour the last declaration at the winning priority. A subsequent
    # display:block must not turn a visible password field into hidden content.
    result = ""
    important = False
    for rule in style.casefold().split(";"):
        name, _, value = rule.partition(":")
        if name.strip() != prop:
            continue
        priority = re.search(r"!\s*important\s*$", value)
        if priority or not important:
            result = value[: priority.start()].strip() if priority else value.strip()
            important = bool(priority)
    return result


def hidden_style(node):
    display = inline_property(node.get("style", ""), "display")
    return display == "none" or (not display and not {"hidden", "d-none", "is-hidden"}.isdisjoint(node.classes))


def drop_hidden(tree):
    if tree.xpath(f"self::*[{INVISIBLE}]") or hidden_style(tree):
        raise Failure("insufficient_evidence")
    for node in tree.xpath(f".//*[{INVISIBLE}]"):
        node.drop_tree()
    for node in tree.xpath(".//*[@style or @class]"):
        if hidden_style(node):
            node.drop_tree()


def has_login_control(tree):
    # The structured reader needs its original document, including script
    # elements and all identity declarations. Check ancestors without pruning it.
    return bool(tree.xpath(".//*[@id='challenge-form']")) or any(
        field.get("type", "").strip().casefold() == "password"
        and not field.xpath(f"ancestor-or-self::*[{INVISIBLE}]")
        and not any(hidden_style(node) for node in field.xpath("ancestor-or-self::*[@style or @class]"))
        for field in tree.xpath(".//input[@type]")
    )


SECTION_SUFFIXES = ("專欄", "系列", "分類")


def section_and_headline(label: str, headline: str, *, column_prefix=False) -> bool:
    """Without a column marker, require a short label and a descriptive headline."""
    if " " in label:
        return False
    if han_count(label):
        return han_count(label) <= 4 and (han_count(headline) > han_count(label) or " " in headline)
    # "News | Engineering Notes" is a common breadcrumb. Do not infer
    # the reverse for "Science News | Caching" from word count alone.
    # A Han headline beyond the short-label limit needs no word spaces.
    return han_count(headline) > 4 or len(headline.split()) >= (2 if column_prefix else 3)


def entry_headings(title: str, pair: str) -> tuple[str, ...]:
    """After removing one known site, strip at most one unambiguous section."""
    separators = TITLE_SEPARATOR.finditer(pair)
    first = next(separators)
    last = max(separators, key=lambda m: m.start(), default=first)
    left, right = pair[: first.start()], pair[last.end() :]
    after, before = pair[first.end() :], pair[: last.start()]
    prefix, suffix = left.endswith(SECTION_SUFFIXES), right.endswith(SECTION_SUFFIXES)
    if not prefix and not suffix:
        prefix = section_and_headline(left, after, column_prefix=first[0].strip() in {"|", "｜"})
        suffix = section_and_headline(right, before)
    if prefix == suffix:
        return (title, pair)
    return (title, pair, after if prefix else before)


def heading_variants(value: str, *, for_entry=False, sites=()) -> tuple[str, ...]:
    """Strip up to one section and one site, preserving separators inside the headline."""
    title = flat(value).casefold()
    separators = TITLE_SEPARATOR.finditer(title)
    first = next(separators, None)
    if first is None:
        return (title,)
    last = max(separators, key=lambda m: m.start(), default=first)
    if last is first:
        return (title, title[: first.start()], title[first.end() :])
    left, middle, right = title[: first.start()], title[first.end() : last.start()], title[last.end() :]
    variants = (title, title[: last.start()], title[first.end() :])
    if not for_entry:
        return (*variants, middle, left, right)
    # The site may be on either side. Never split off both ends as
    # independent matches just because the separators are identical.
    if right in sites:
        return entry_headings(title, title[: last.start()])
    if left in sites:
        return entry_headings(title, title[first.end() :])
    repeated = first[0].strip() == last[0].strip()
    if not repeated and left.endswith(SECTION_SUFFIXES) and first[0].strip() in {"|", "｜"}:
        return (title, middle)
    return variants


def matches_entry_title(entry: str, headline: str, *, sites=()) -> bool:
    """One complete title must match. Never join stories on a shared site or section."""
    expected = heading_variants(entry, for_entry=True, sites=sites)
    actual = heading_variants(headline, for_entry=True, sites=sites)
    return bool(expected[0] and actual[0] and (expected[0] in actual or actual[0] in expected))


def site_labels(tree) -> set[str]:
    return {flat(s).casefold() for s in tree.xpath("//meta[@property='og:site_name' or @name='og:site_name']/@content")}


STORY_HEADERS = {"article-header", "entry-header", "post-header"}
STORY_CLASSES = {
    "post", "entry-content", "post-content", "wp-block-post-content", "article-body",
    "prose", "markdown-body", "article-content",
}


def story_header(header, tree, *, schema=False):
    """Associate an external hero only with a single adjacent, untitled story."""
    headings = header.xpath(".//h1")
    if len(headings) != 1 or "site-header" in header.classes or header.xpath(".//nav|.//h1/a[@href='/']"):
        return False
    hero = header.tag == "header" and any("hero" in name for name in header.classes)
    # A generic masthead matching a title fragment cannot prove free access.
    if schema and (STORY_HEADERS | {"hero", "post-hero", "article-hero"}).isdisjoint(header.classes):
        return False
    parent = header.getparent()
    if parent.tag in {"div", "section", "body"} and len(parent.xpath(".//h1")) == 1:
        if not parent.xpath(".//main|.//article|.//*[@role='main' or @itemprop='articleBody']"):
            return len(parent.xpath("./p" if parent.tag == "body" else ".//p")) >= 2
    sibling = header.xpath("following-sibling::*[1][self::main or self::article]")
    if not sibling or sibling[0].xpath(".//h1"):
        return False
    heading = flat(headings[0].text_content()).casefold()
    document = flat(tree.findtext(".//title", ""))
    sites = site_labels(tree)
    # A document title consisting solely of the declared masthead carries no
    # competing headline. Require an explicitly marked article header instead.
    masthead_only = (
        not schema and bool(document) and document.casefold() in sites and not STORY_HEADERS.isdisjoint(header.classes)
    )
    if not heading or (not hero and not masthead_only and heading not in heading_variants(document)):
        return False
    if heading in sites:
        return False
    stories = sibling[0].xpath("descendant-or-self::article[count(.//p) >= 2]")
    if sibling[0].tag == "main" and not sibling[0].xpath(".//article") and len(sibling[0].xpath(".//p")) >= 2:
        stories = sibling
    if len(stories) != 1:
        return False
    # Move the entire header so its access controls are checked with the article.
    stories[0].insert(0, header)
    return True


def han_count(text):
    return len(re.findall(r"[\u3400-\u9fff]", text))


def meaningful_paragraph(text):
    return len(text) >= 24 or han_count(text) >= 12


def prose_context(root, *, direct=False, outside_articles=False, exclude=(), independent=False) -> str:
    """Independent visible paragraphs, without forms, examples or lists of links."""
    paragraphs = set()
    path = "./p" if direct else ".//p"
    if outside_articles:
        # DevSite puts licensing and last-updated paragraphs beside the article.
        # Exclude only from competing prose. Access checks still see this footer.
        path += (
            "[not(ancestor::article or ancestor::aside or ancestor::nav or ancestor::footer"
            " or ancestor::devsite-content-footer[@class='nocontent' and parent::devsite-content])]"
        )
    for node in root.xpath(path + "[not(ancestor::form or ancestor::pre or ancestor::table or ancestor::blockquote)]"):
        if node in exclude:
            continue
        text = flat(" ".join(node.xpath(".//text()[not(ancestor::a or ancestor::code)]")))
        if meaningful_paragraph(text) and not COUNTS.match(text) and not article_truncated(text):
            if independent and any(article_wall(value) for value in {text, node.text_content()}):
                continue
            paragraphs.add(text)
    if len(paragraphs) < 2:
        return ""
    if sum(map(len, paragraphs)) >= 120:
        return "article"
    # Two finished, substantial paragraphs also establish a short note when
    # a shorter setup instruction sits between them.
    if all(p.endswith(("。", "！", "？")) for p in paragraphs) and sum(han_count(p) >= 32 for p in paragraphs) >= 2:
        return "short_note"
    return ""


def story_container(node):
    return (
        node.tag in {"article", "main"}
        or node.get("role") == "main"
        or node.get("itemprop") == "articleBody"
        or not STORY_CLASSES.isdisjoint(node.classes)
    )


def separate_story(tree):
    """An account widget is optional only alongside one identifiable story."""
    roots = article_regions(tree)
    if not roots:
        return None
    root = roots[0]
    if not story_container(root):
        return None
    if len(root.xpath(".//h1[normalize-space()]")) == 1 and prose_context(root):
        return root
    return None


def inactive_modal(node):
    # Stacking order alone says nothing about visibility. Other inline
    # declarations or competing utilities make the closed state uncertain.
    classes = node.classes
    style = node.get("style", "")
    # Visibility can be overridden by descendants, unlike display:none.
    hidden = inline_property(style, "visibility") == "hidden" and not any(
        inline_property(child.get("style", ""), "visibility") not in {"", "hidden"} or "visible" in child.classes
        for child in node.xpath(".//*[@style or @class]")
    )
    if not hidden and not re.fullmatch(r"\s*(?:z-index\s*:\s*-?[0-9]+\s*;?\s*)?", style, re.I):
        return False
    if any(
        "opacity-" in name and name != "opacity-0" or name.split(":")[-1] in {"visible", "pointer-events-auto"}
        for name in classes
    ):
        return False
    transparent = "opacity-0" in classes
    invisible = {"invisible", "pointer-events-none"}.issubset(classes)
    return (
        (
            ("modal" in classes and (hidden or "fade" in classes or transparent or invisible))
            or (
                "pointer-events-none" in classes
                and (transparent or invisible)
                and (
                    not {"overlay", "login-overlay"}.isdisjoint(classes)
                    or (node.get("role") == "dialog" and node.get("data-state", "").lower() == "closed")
                )
            )
        )
        and {"show", "in", "open", "active"}.isdisjoint(classes)
        and node.get("data-state", "").lower() not in {"open", "active", "visible"}
        and node.get("data-active", "").lower() != "true"
        and node.get("aria-modal", "").lower() != "true"
        and node.get("aria-hidden", "").lower() != "false"
        and "open" not in node.attrib
    )


def adjacent_prompt(first, second):
    """Look through action wrappers, staying in one small group of siblings."""
    if first is second:
        return True

    def wrappers(node):
        yield node
        for _ in range(3):
            parent = node.getparent()
            if parent is None or parent.tag not in {"div", "span", "section", "form"}:
                break
            if len(parent) != 1 and parent.xpath("./*[not(self::a or self::button or self::input or @role='button')]"):
                break
            node = parent
            yield node

    return any(left.getnext() is right or left.getparent() is right or right.getparent() is left
               for left in wrappers(first) for right in wrappers(second))


def current_story_prompt(text):
    return (reading_continuation(text) or METER.search(text)
            or re.search(r"\bthis (?:article|story|post|content)\b|本文|本篇|這篇|剩餘", text))


CONTINUE_PROMPT = re.compile(
    r"(?:(?:want to|ready to|to) )?(?:keep|continue|finish) reading(?: (?:this|the) (?:post|story|article))?|"
    r"(?:想要?|請)?繼續閱讀(?:本文|全文)?"
)
ACCESS_BUTTON = re.compile(r"(?:subscribe|sign in|log in|register|join)(?: now)?|(?:立即)?(?:訂閱|登入|註冊)")


def offer_pair(prompt, action, node):
    """Keep actions distinct when a group contains both join and sign-in links."""
    if not READ_SCOPE.search(prompt):
        return False
    labels = [action]
    if node.tag in {"div", "section", "span", "p", "form"}:
        labels.extend(flat(a.text_content()).casefold() for a in node.xpath("./a[@href]"))
    direct = CONTINUE_PROMPT.fullmatch(prompt.rstrip(".!?。！？"))
    return any(OFFER.fullmatch(label) or direct and ACCESS_BUTTON.fullmatch(label) for label in labels)


def check_offers(tree, *, peripheral=False):
    """Check local offers after separating navigation, cards and comments.

    In peripheral regions require a restriction on this work or a reading
    prompt. A generic site upgrade or archive promotion is not one.
    """
    previous = ""
    prior = None
    for value in tree.xpath(
        ".//button/@aria-label|.//*[@role='button']/@aria-label|.//a/@aria-label|.//input[@type='submit']/@value"
    ):
        label = flat(value).casefold()
        if (not peripheral or current_story_prompt(label)) and (
            membership_gate(label) or reading_continuation(label) and article_wall(label, control=True)
        ):
            raise Failure("wall")
    for node, parts in text_blocks(tree, examples=True, labels=True):
        current = flat(" ".join(parts)).casefold()
        if not current:
            continue
        if node is not None and node.xpath("ancestor-or-self::pre|ancestor-or-self::blockquote"):
            previous = ""
            continue
        editorial = node is not None and node.tag == "p" and not node.xpath(
            ".//a|.//button|ancestor::form|ancestor-or-self::*[@role='button']"
        )
        example = False
        for text in {current, flat("".join(parts)).casefold()}:
            if peripheral and not current_story_prompt(text):
                continue
            signal = membership_signal(text, editorial=editorial)
            if signal == Access.CONTEXT:
                example = True
            elif signal == Access.RESTRICTED or (peripheral and reading_continuation(text) and article_wall(text)):
                raise Failure("wall")
        if node is None or example:
            previous = ""
            continue
        short = current.strip(" .!?。！？") if len(current) <= 120 else ""
        if short and previous:
            paired = (
                offer_pair(previous, short, node)
                or offer_pair(short, previous.rstrip(".!?。！？"), prior)
                or not previous.endswith((".", "。", "!", "！"))
                and not peripheral and membership_gate(previous + " " + short)
            )
            if paired and adjacent_prompt(prior, node):
                raise Failure("wall")
        previous, prior = current if short else "", node


def check_overlays(tree):
    """A visible restriction can be a sibling of the story or live in a banner."""
    for node in tree.xpath(".//dialog|.//*[@role or @aria-modal or @class or @id]"):
        classes = node.classes
        # Split camel case and delimiters into marker components. A metered
        # container alone can hold free content. Require an active CTA in it.
        labels = node.get("class", "") + " " + node.get("id", "")
        markers = set(re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", labels).lower()))
        if "gate" in markers and markers & {"member", "subscription", "login", "reader"}:
            if has_login_control(node):
                raise Failure("wall")
            check_offers(node)
        if ("paywall" in markers or {"locked", "banner"} <= markers or "metered" in markers) and not node.xpath(
            "ancestor-or-self::pre|ancestor-or-self::code|ancestor-or-self::blockquote"
        ):
            actions = node.xpath("descendant-or-self::*[self::button or self::form or self::input or "
                                 "(self::a and @href) or @role='button']")
            if (markers & {"paywall", "locked"} and (actions or flat(node.text_content()))) or any(
                re.search(r"\b(?:join|subscribe|upgrade|register|member|sign in)\b|訂閱|會員|登入|解鎖",
                          flat(action.text_content()).casefold()) for action in actions
            ):
                raise Failure("wall")
        if node.get("id") == "paywall" or not {"paywall", "paywall-overlay"}.isdisjoint(classes):
            # A passive mounting point has no content, controls or active state.
            if (
                node.tag == "div"
                and not len(node)
                and not (node.text or "").strip()
                and set(node.attrib) <= {"id", "class", "data-component", "data-testid", "data-id"}
                and set(classes) <= {"paywall"}
            ):
                continue
            raise Failure("wall")
        dialog = (
            node.tag == "dialog"
            or node.get("role") in {"dialog", "alertdialog"}
            or node.get("aria-modal", "").lower() == "true"
            or not {"modal", "overlay", "login-overlay"}.isdisjoint(classes)
        )
        if dialog and not inactive_modal(node):
            check_offers(node)
            check_article_blocks(node, control=True)
            if has_login_control(node) or article_wall(flat(" ".join(node.itertext())), title=True):
                raise Failure("wall")


ACCOUNT_LABELS = {
    "sign in to continue",
    "log in to continue",
    "sign in to access your account",
    "log in to access your account",
    "登入以管理收藏",
    "登入以繼續",
    "登錄以繼續",
    "請先登入",
}


def beside_main_story(story, widget):
    """The heading and prose must belong to one container independent of the dialog."""
    parent = widget.getparent()
    if story.tag != "main" or (
        parent is not story and (parent.tag not in {"div", "section"} or parent.getparent() is not story)
    ):
        return False
    for block in [parent, *parent.xpath("./div | ./section")]:
        if block is widget or not {"modal", "overlay", "login-overlay"}.isdisjoint(block.classes):
            continue
        if not block.xpath("./h1[normalize-space()] | ./header/h1[normalize-space()]"):
            continue
        if prose_context(block, direct=True):
            return True
        for body in block.xpath("./div | ./section"):
            if (
                body is not widget
                and not {"entry-content", "post-content", "wp-block-post-content", "prose"}.isdisjoint(body.classes)
                and {"modal", "overlay", "login-overlay"}.isdisjoint(body.classes)
                and prose_context(body, direct=True)
            ):
                return True
    return False


def strip_account_widgets(tree, url):
    widgets = tree.xpath(".//*[self::form or self::button or @role='button']/ancestor::*[@class]")
    if not widgets or (story := separate_story(tree)) is None:
        return
    home_links = {"/"}
    if url:
        origin = urlsplit(url)._replace(path="", query="", fragment="").geturl()
        home_links.update((origin, origin + "/"))
    for node in widgets:
        if node is story or node in story.iterancestors():
            continue
        closed = inactive_modal(node)
        if story in node.iterancestors() and not (closed and beside_main_story(story, node)):
            continue
        navigation = (
            not {"top-bar", "navbar", "site-header"}.isdisjoint(node.classes)
            and any(href.strip() in home_links for href in node.xpath(".//a/@href"))
            and "modal" not in node.classes
            and not node.get("aria-modal")
        )
        if closed or navigation:
            # Only this independent widget may contain optional account prompts.
            check_controls(node, account=True)
            node.drop_tree()


def non_article_containers(tree):
    """Possible non-article roots, including publisher templates without main."""
    mains = tree.xpath("//main[not(ancestor::article)]")
    if mains:
        return mains
    return [
        node
        for node in tree.xpath(
            "//*[self::div or self::section][@class or @role or @itemprop or h1]"
            "[not(ancestor::article or ancestor::nav)]"
        )
        if story_container(node) or node.xpath("./h1[normalize-space() and not(.//a[@href='/']) and ../p]")
    ]


def card_metadata(node):
    """Allow only short labels, never a paragraph or a control hidden in a wrapper."""
    labels = {"tag", "cat", "category", "meta", "post-meta", "entry-meta", "author"}
    # A plain inline label before a separately linked headline has no
    # paragraph or control semantics, regardless of the publisher's CSS.
    inline = node.tag == "span" and not len(node) and not node.get("role")
    if not inline and (node.tag not in {"p", "span", "div", "a"} or labels.isdisjoint(node.classes)):
        return False
    if node.xpath("descendant-or-self::*[@role='button']|.//*[not(self::span or self::time or self::a or self::img)]"):
        return False
    avatars = node.xpath(".//img")
    if avatars and (
        "author" not in node.classes
        or len(avatars) != 1
        or avatars[0].getparent() is not node
        or not node.xpath("./a[normalize-space()]")
        or article_wall(avatars[0].get("alt", ""), title=True)
    ):
        return False
    # A category or byline link is not the headline. Check it separately so
    # an adjacent date cannot turn a login label into an innocuous string.
    for part in node.iter("a", "time"):
        if part.tag == "a" and not re.match(r"https?://|[^:#?]+(?:[?#]|$)", part.get("href", "").strip(), re.I):
            return False
        text = flat(part.text_content())
        if meaningful_paragraph(text) or article_wall(text, title=True):
            return False
    # A date and a short category can together exceed the prose threshold.
    dates = node.xpath(".//time")
    if len(dates) > 1 or (dates and len(dates[0])):
        return False
    label = flat(" ".join(node.xpath(".//text()[not(ancestor::time)]")))
    return (
        not meaningful_paragraph(label)
        and not article_wall(label, title=True)
        and not article_wall(node.text_content(), title=True)
    )


def card_headline(card, *, marked=False, linked=False):
    """Never skip prose to find a later linked subheading."""
    if (card.text or "").strip():
        return False
    for child in card:
        if child.tag in {"h2", "h3", "h4"}:
            return marked or linked or bool(
                child.xpath(".//a[normalize-space(@href) and not(starts-with(normalize-space(@href), '#'))]")
            )
        if (child.tail or "").strip():
            return False
        if child.tag is etree.Comment or child.tag == "img":
            continue
        if child.tag == "time" and not len(child):
            stamp = flat(child.text_content())
            if len(stamp) <= 40 and not article_wall(stamp):
                continue
        if child.tag in {"header", "div", "a"} and child.xpath(".//h2|.//h3|.//h4"):
            href = child.get("href", "").strip() if child.tag == "a" else ""
            return card_headline(child, marked=marked, linked=linked or bool(href and not href.startswith("#")))
        if (
            child.tag in {"a", "picture", "figure", "div"}
            and child.xpath(".//img")
            and not child.xpath(".//text()[normalize-space() and not(ancestor::figcaption)]|.//p|.//input|.//button")
        ):
            continue
        if card_metadata(child):
            continue
        return False
    return False


def drop_rail_heading(heading):
    if not heading.xpath(".//input|.//button|.//form") and not article_wall(heading.text_content()):
        heading.drop_tree()


def check_auxiliary(node):
    """Secondary content may have a local action, never a form or reading control."""
    if node.xpath(".//input|.//form"):
        raise Failure("multiple_articles")
    for button in node.xpath(".//button|.//*[@role='button']"):
        label = flat(button.text_content()).casefold()
        if label not in {"follow", "bookmark", "追蹤", "收藏", "加入書籤"} or button.xpath(".//a"):
            raise Failure("multiple_articles")
    check_article_blocks(node, control=True, auxiliary=True)


def strip_recommendations(tree):
    """Remove cards before an external hero can be attached to the wrong article."""
    if not tree.xpath("//article"):
        return
    # A named rail may be nested in the story or outside its container.
    for region in tree.xpath(".//*[@class or @id]"):
        if {"read-next", "more-posts"}.isdisjoint((*region.classes, region.get("id"))):
            continue
        if region.getparent() is None:
            # Both the rail and its already removed card can carry the marker.
            continue
        cards = region.xpath("descendant-or-self::article")
        if not cards:
            continue
        if region.xpath(".//h1|.//article//article"):
            # Never let a competing story win merely because the lead is short.
            raise Failure("multiple_articles")
        # Preserve any independent prompts or paragraphs next to the cards.
        for card in cards:
            if len(card.xpath(".//p")) > 1 and not card_headline(card, marked=True):
                raise Failure("multiple_articles")
            card.drop_tree()
        for heading in region.xpath("./h2|./h3|./h4"):
            drop_rail_heading(heading)
    # Even a heading or an incomplete lead must not be replaced by a
    # longer card. Require a linked opening headline, not a later link.
    lead = any(
        root.xpath(
            ".//*[self::p or self::h1][normalize-space() and not(ancestor::article or ancestor::form or ancestor::nav)]"
            " | preceding-sibling::*[1][self::header and not(.//nav)]//h1[normalize-space()]"
        )
        for root in non_article_containers(tree)
    )
    # A sibling rail may follow a complete <article> inside <main>. Require
    # the same parent and a card/rail marker before using that separate lead.
    titled = tree.xpath("//article[not(ancestor::article) and .//h1[normalize-space()]]")
    rails = set(titled[0].itersiblings("section", "div")) if len(titled) == 1 else set()
    for card in tree.xpath("//article[not(.//h1 or .//article)]"):
        # An adjacent hero cannot be moved into the outer story until its
        # nested cards are gone. Do not count the card's own text as a lead.
        if not lead and not card.xpath(
            "ancestor::article[1]//h1[normalize-space()] | "
            "ancestor::article[1]/preceding-sibling::*[1][self::header and not(.//nav)]//h1[normalize-space()]"
        ):
            rail = card.getparent()
            if rail not in rails or (
                {"card", "post-card"}.isdisjoint(card.classes)
                and {"more-from-author", "recommended"}.isdisjoint(rail.classes)
                and not (rail.tag == "section" and rail.xpath("./h2[normalize-space()] | ./h3[normalize-space()]"))
            ):
                continue
        if card_headline(card):
            check_auxiliary(card)
            parent = card.getparent()
            card.drop_tree()
            if parent.tag in {"section", "div"} and len(parent) == 1 and parent[0].tag in {"h2", "h3", "h4"}:
                drop_rail_heading(parent[0])


COVER_CREDIT = re.compile(
    r"(?:(?:photo|image|illustration)(?: by |(?: credit)?: ?)|(?:圖源|圖片來源|攝影|製圖)[：:] ?)(.{1,60})", re.I
)


def strip_cover_gap(tree, *, schema=False):
    """Bridge a single cover and attribution. Neither can supply article evidence."""
    for figure in tree.xpath(
        ".//*[self::figure or self::div][preceding-sibling::*[1][self::header or self::div]]"
        "[following-sibling::*[1][self::article or self::main]]"
    ):
        if figure.tag == "div" and "featured-image" not in figure.classes:
            continue
        header = figure.xpath("preceding-sibling::*[1]")[0]
        if header.tag == "div" and STORY_HEADERS.isdisjoint(header.classes):
            continue
        if not header.xpath(".//h1") or (header.tail or "").strip() or (figure.tail or "").strip():
            continue
        # The HTML parser can nest a picture's fallback img under a void source.
        if len(figure.xpath(".//img")) != 1 or figure.xpath(
            ".//text()[normalize-space() and not(ancestor::figcaption)]"
            "|.//*[not(self::img or self::picture or self::source or self::figcaption or self::a)]"
            "|descendant-or-self::*[@role='button']"
        ):
            continue
        # An image link must contain the cover itself. A separate text
        # link is allowed only in a recognized attribution.
        if figure.xpath(
            ".//a[not(normalize-space(@href)) or starts-with(@href,'#') or "
            "(not(ancestor::figcaption) and not(.//img))]"
        ):
            continue
        captions = figure.xpath(".//figcaption")
        if captions:
            caption = captions[0]
            if figure.tag != "figure" or len(captions) != 1 or caption.getparent() is not figure:
                continue
            text = flat(caption.text_content())
            credit = COVER_CREDIT.fullmatch(text)
            if (
                article_wall(text, title=True)
                or (credit and article_wall(credit[1], title=True))
                or any(article_wall(a.text_content(), title=True) for a in caption.xpath(".//a"))
            ):
                raise Failure("wall")
            if reading_continuation(credit[1] if credit else text):
                raise Failure("wall")
            if len(caption) and (not credit or caption.xpath("./*[not(self::a)]") or schema):
                continue
            if not credit and (schema or not text or len(text) > 160 or article_truncated(text)):
                continue
        figure.drop_tree()


def normalize_paragraphs(tree):
    """Recover only plain sibling divs and double breaks inside a story.

    Keep inline markup, controls, code and arbitrary layout wrappers intact.
    Never let a pair of breaks join the two sides of a reading prompt.
    """
    for root in tree.xpath(".//article[not(.//p)] | .//main[not(.//article or .//p)]"):
        paragraphs = [
            node for node in root.xpath("./div[not(*) and not(@role or @class or @id)]")
            if meaningful_paragraph(flat(node.text or "")) and flat(node.text or "").endswith((".", "!", "?", "。", "！", "？"))
        ]
        if len(paragraphs) >= 2:
            for node in paragraphs:
                node.tag = "p"
    for node in tree.xpath(".//p[br and not(*[not(self::br)]) and (ancestor::article or ancestor::main)]"):
        if node.get("role") or node.xpath("ancestor::form|ancestor::pre|ancestor::table"):
            continue
        # Keep any isolated br and its access-check boundary intact.
        if not any(not (br.tail or "").strip() for br in node[:-1]):
            continue
        tail, node.tail = node.tail, None
        breaks = 0
        for br in list(node):
            breaks += 1
            br.getparent().remove(br)
            if not (br.tail or "").strip():
                continue
            if breaks == 1:
                node.append(br)
            else:
                sibling = html.Element("p")
                sibling.text = br.tail
                node.addnext(sibling)
                node = sibling
            breaks = 0
        node.tail = tail


def strip_story_extras(tree):
    """Restrict auxiliary regions to a single titled lead with its own prose."""
    stories = tree.xpath("//article[not(ancestor::article) and .//h1[normalize-space()]]")
    if len(stories) != 1:
        return
    story = stories[0]
    sections = list(story.itersiblings("section", "div"))
    banners = list(story.itersiblings("div", "header", preceding=True))
    contents = story.xpath(".//*[self::div or self::section][@class or @id]")
    if not (sections or contents or banners) or not prose_context(story, independent=True):
        return
    for banner in banners:
        if {"repo-header", "project-header", "docs-header", "repository-header"}.isdisjoint(banner.classes):
            continue
        if len(banner.xpath(".//h1")) == 1 and not banner.xpath(".//p|.//article|.//main|.//h2"):
            check_auxiliary(banner)
            banner.drop_tree()
    for section in sections:
        # A byline cannot supply missing paragraphs or hide a second headline.
        roles = set(re.split(r"[-_\s]+", section.get("class", "").lower()))
        if not ({"author", "bio"} <= roles or roles & {"sponsor", "sponsors", "sponsorship", "about"}):
            continue
        if section.xpath(".//h1|.//article|.//main") or story_container(section):
            raise Failure("multiple_articles")
        check_auxiliary(section)
        section.drop_tree()
    for node in contents:
        if {"toc", "table-of-contents"}.isdisjoint((*node.classes, node.get("id"))):
            continue
        links = node.xpath(".//a")
        if not links or not all(a.get("href", "").startswith("#") for a in links):
            continue
        if node.xpath(".//input|.//button|.//form|.//article|.//h1|.//*[@role='button']"):
            continue
        if flat(" ".join(node.xpath(".//text()[not(ancestor::a or ancestor::h2 or ancestor::h3)]"))):
            continue
        check_article_blocks(node, control=True)
        node.drop_tree()


def check_peripheral(node):
    """Check strong evidence before removing a widget, including a sibling login form."""
    check_offers(node, peripheral=True)
    for field in node.xpath(".//input[@type]"):
        if field.get("type", "").strip().casefold() != "password":
            continue
        if any(inactive_modal(parent) for parent in field.iterancestors() if "modal" in parent.classes):
            continue
        form = field.xpath("ancestor::form[1]")
        if form:
            purpose = flat(form[0].text_content()).casefold()
            if INTERACTION.fullmatch(purpose) or re.fullmatch(r"(?:sign|log) in to (?:leave|post) a comment[.!]?", purpose):
                continue
        if node.tag in {"header", "nav"} and not reading_continuation(flat(node.text_content())):
            continue
        raise Failure("wall")


def prepare_story(tree, *, schema=False):
    # Remove independent discussions and recommendations before evaluating
    # the enclosing site's sidebar. Active overlays have already been checked.
    for node in tree.xpath(".//aside|.//footer|.//iframe|.//video|.//*[@class or @id]"):
        labels = {*node.classes, node.get("id")}
        if "discussion" in labels and node.tag in {"section", "div"} and not node.xpath(".//h1"):
            comments = node.xpath(".//article")
            if comments and all("comment" in comment.classes for comment in comments):
                for comment in comments:
                    comment.drop_tree()
                for heading in node.xpath("./h2|./h3"):
                    drop_rail_heading(heading)
        if node.tag in {"iframe", "video"} or not {
            "comments",
            "comment-list",
            "comment-section",
            "related-posts",
            "related-articles",
            "related-stories",
            "recommended-articles",
        }.isdisjoint(labels):
            node.drop_tree()
    for node in tree.xpath(".//aside|.//footer|.//*[@class or @id]"):
        labels = {*node.classes, node.get("id")}
        site_bar = "site-header" in labels and not node.xpath(
            "ancestor::article|ancestor::main|.//article|.//main|.//input|.//form"
        )
        if node.tag in {"aside", "footer"} or "article-footer" in labels or site_bar:
            if not schema:
                check_peripheral(node)
            node.drop_tree()
    # A breadcrumb between a hero and the story does not break adjacency.
    # Keep navigation inside headers to identify site mastheads below.
    for nav in tree.xpath(".//nav[not(ancestor::header)]"):
        if not {"breadcrumb", "breadcrumbs"}.isdisjoint((*nav.classes, nav.get("aria-label", "").casefold())):
            nav.drop_tree()
    normalize_paragraphs(tree)
    strip_cover_gap(tree, schema=schema)
    strip_recommendations(tree)
    for header in tree.xpath(
        ".//header[not(ancestor::article or ancestor::main or ancestor::*[@role='main' or @itemprop='articleBody'])]"
    ):
        if not header.xpath(".//article|.//main") and not story_header(header, tree, schema=schema):
            if not schema:
                check_peripheral(header)
            header.drop_tree()
    # Associate a matching main/header heading with its adjacent article.
    # Move the entire header so a gate in it still belongs to the story.
    for header in tree.xpath(".//main/*[self::header or self::div][following-sibling::*[1][self::article]]"):
        if header.tag == "header" or not STORY_HEADERS.isdisjoint(header.classes):
            story_header(header, tree, schema=schema)
    for nav in tree.xpath(".//nav"):
        if not schema:
            check_peripheral(nav)
        nav.drop_tree()
    strip_story_extras(tree)


def strip_optional_footers(tree):
    """Remove only a whole optional action following independently sufficient prose."""
    for node in tree.xpath(".//p[not(following-sibling::*) and not(.//*[not(self::a or self::span or self::strong)])]"):
        parent = node.getparent()
        if not story_container(parent) or (node.tail or "").strip() or node.get("role") == "button":
            continue
        if node.xpath(".//*[@role='button']"):
            continue
        label = flat(node.text_content()).casefold().rstrip(".!。！")
        if not (
            INTERACTION.fullmatch(label) or newsletter_invite(label)
            or re.fullmatch(r"(?:please )?enable javascript to view (?:the )?comments(?: powered by disqus)?", label)
        ):
            continue
        if not prose_context(parent, direct=True, exclude=(node,)):
            raise Failure("wall")
        node.drop_tree()


def strip_forms(tree, url=""):
    """Remove non-article regions before interpreting optional form labels."""
    if "article-footer" in tree.get("class", ""):
        raise Failure("insufficient_evidence")
    drop_hidden(tree)
    for node in tree.xpath(".//script|.//style"):
        node.drop_tree()
    if tree.xpath("//*[@id='challenge-form']"):
        raise Failure("wall")
    check_overlays(tree)
    prepare_story(tree)
    check_offers(tree)
    strip_account_widgets(tree, url)
    if has_login_control(tree):
        raise Failure("wall")
    check_controls(tree, url=url)
    for form in tree.xpath(".//form"):
        form.drop_tree()
    for button in tree.xpath(".//button|.//*[@role='button']"):
        # Keep continuation labels available to the truncation checks.
        label = flat(button.text_content())
        if INTERACTION.fullmatch(label) or re.match(r"(?:請先)?登[入錄]", label):
            button.drop_tree()
    # A chart supplies no textual evidence. Only surrounding prose can qualify.
    for canvas in tree.xpath(".//canvas"):
        canvas.drop_tree()
    strip_optional_footers(tree)


def delivery_invite(text):
    """Email collection for periodic delivery or free resources, without a reading condition."""
    if reading_continuation(text) or article_wall(text, prose=True):
        return False
    if text.startswith("訂閱以"):
        return bool(re.fullmatch(r"(?:接收|收到|獲取)(?:每日|每週|每月)[\u3400-\u9fff]{2,12}", text[3:]))
    words = text.split()
    return (
        4 <= len(words) <= 12
        and words[:2] == ["subscribe", "to"]
        and words[2] in {"get", "receive", "access"}
        and "free" in words
        and words[-1] in {"resources", "guides", "templates"}
        and not set(words).intersection({"post", "story", "article", "content", "read", "continue", "unlock"})
        and all(word.isascii() and word.replace("-", "").isalpha() for word in words)
    )


def check_controls(tree, *, account=False, url=""):
    for field in tree.xpath(".//input[@value]"):
        if account and flat(field.get("value")).casefold() in ACCOUNT_LABELS:
            continue
        if field.get("type", "").strip().casefold() in {"submit", "button"} and article_wall(
            field.get("value"), control=True
        ):
            raise Failure("wall")
    forms = tree.xpath(".//form")
    privacy_links = set()
    if account:
        forms.append(tree)  # Include prompts and actions outside a form.
    else:
        privacy_links = {"/privacy", "/privacy-policy"}
        if url:
            privacy_links |= {urljoin(url, path) for path in privacy_links}
    for form in forms:
        # Recognize delivery rather than access from the form structure.
        # Only a complete plain label can be removed. Keep checking the
        # rest of the form together, including every button and link.
        delivery = False
        if form.xpath(".//input[@type='email']") and not account:
            for label in form.xpath(".//p[not(*) and not(@role)]"):
                value = flat(label.text_content()).casefold().rstrip("。.!！")
                if delivery_invite(value):
                    delivery = True
                    label.drop_tree()
        # Exempt only whole labels. Screen both individual blocks and the
        # remaining text together in case the restriction spans elements.
        blocks = [flat(" ".join(parts)).casefold() for _, parts in text_blocks(form, privacy_links=privacy_links)]
        remaining = [text for text in blocks if not newsletter_invite(text)]
        combined = " ".join(remaining)
        if (account or delivery or len(remaining) < len(blocks)) and reading_continuation(combined):
            raise Failure("wall")
        if account:
            combined = " ".join(text for text in remaining if text not in ACCOUNT_LABELS)
        if article_wall(combined, control=True):
            raise Failure("wall")
        if any(
            re.match(r"(?:captcha\b|just a moment\b|access denied|404\b)", flat(part), re.I) for part in form.itertext()
        ):
            raise Failure("wall")
        check_article_blocks(form, control=True, account=account)
    for button in tree.xpath(".//button[not(ancestor::form)]|.//*[@role='button']"):
        check_article_blocks(button, control=True, account=account)


# Preserve the role of each run of inline text, including bare text and
# tails after a <br> or code block. Never rescan the flattened document.
BLOCKS = set(
    "article main section header div li dt dd p br pre blockquote h1 h2 h3 h4 h5 h6 table tr td th form button".split()
)


def text_blocks(root, *, privacy_links=(), examples=False, labels=False):
    parts = []
    stack = []
    for event, node in etree.iterwalk(root, events=("start", "end")):
        if node.tag in BLOCKS:
            if parts:
                yield stack[-1] if stack else None, parts
                parts = []
            if event == "start":
                stack.append(node)
            else:
                stack.pop()
        text = node.text if event == "start" else node.tail if node is not root else None
        if examples and node.tag == "code" and not len(node) and node.get("role") != "button":
            # Preserve the code itself in the result. Only the access check
            # sees plain inline code as quoted text, never a linked action.
            if event == "start" and not node.xpath("ancestor::a|ancestor::button|ancestor::form"):
                text = f"“{text or ''}”"
        if labels and event == "start" and node.tag in {"a", "button", "input"} and not text:
            text = node.get("aria-label") or (node.get("value") if node.get("type") == "submit" else "")
        # Only disambiguate this link in the combined form scan. The original
        # block still goes through check_article_blocks, including its controls.
        if (
            privacy_links
            and event == "start"
            and node.tag == "a"
            and not len(node)
            and node.get("href", "").removesuffix("/") in privacy_links
            and flat(text or "").casefold() == "read more"
            and not (node.tail or "").strip(" \r\n\t.!。！")
        ):
            text = "privacy policy"
        if text:
            parts.append(text)
    if parts:
        yield None, parts


def setup_login_step(node):
    """Only a plain intermediate instruction between two concrete setup steps."""
    if len(node) or node.getparent().tag not in {"ol", "ul"}:
        return False
    label = flat(node.text or "").casefold().rstrip(".!。！")
    if label not in {"請先登入", "please sign in to continue"} or node.xpath(
        "ancestor-or-self::*[self::a or self::button or self::form or @role='button']"
    ):
        return False
    before, after = node.getprevious(), node.getnext()
    if before is None or after is None or before.tag != "li" or after.tag != "li":
        return False
    start, finish = flat(before.text_content()).casefold(), flat(after.text_content()).casefold()
    if reading_continuation(start + " " + finish):
        return False
    if label == "請先登入":
        return bool(
            re.search(r"(?:安裝|啟動|開啟|連線|前往).{0,24}(?:瀏覽器|後台|伺服器|應用程式|系統)", start)
            and re.search(r"(?:設定|建立|配置|安裝|新增|啟用)", finish)
        )
    return bool(
        re.search(
            r"\b(?:start|launch|open|install|connect to)\b.{0,40}\b(?:server|console|browser|app|dashboard)\b", start
        )
        and (len(finish.split()) >= 4 or re.match(r"(?:create|configure|install|enable|select|open) \w+", finish))
        and not after.xpath(".//a|.//button|.//form|.//*[@role='button']")
        and not article_wall(finish)
    )


def strip_excerpt_examples(tree):
    """The storage format has no block roles. Keep only independently readable
    text, so a subsequent save can apply the same plain-text checks safely.
    Controls have already been screened, including those inside examples.
    """
    for example in tree.xpath(".//pre|.//code|.//blockquote"):
        if example.xpath(".//a[@href]|.//button|.//form|.//*[@role='button']"):
            continue
        if example.tag == "code" and not article_wall(example.text_content(), excerpt=True):
            continue  # Retain harmless inline commands and identifiers.
        example.drop_tree()
    for steps in tree.xpath(".//ol|.//ul"):
        examples = [item for item in steps.xpath("./li") if setup_login_step(item)]
        if not examples:
            continue
        # Check everything except a genuine intermediate setup instruction
        # before omitting the list. A later step can still be a real gate.
        for item in examples:
            item.drop_tree()
        if check_article_blocks(steps, excerpt=True) == Access.CLEAR:
            steps.drop_tree()


def check_article_blocks(root, *, control=False, account=False, excerpt=False, auxiliary=False):
    context = "" if control else prose_context(root)
    prose = context == "article"
    needs_context = set()
    verdict = Access.CLEAR
    for node, parts in text_blocks(root, examples=not control):
        tag = node.tag if node is not None else ""
        if prose and node is not None and (
            tag in {"pre", "blockquote"} or (tag in {"p", "div"} and node.xpath("ancestor::blockquote"))
        ):
            continue
        # Short notes can describe an account action in prose but do not
        # establish enough context to disregard quotations or code samples.
        paragraph = prose or (context == "short_note" and tag == "p")
        for text in {"".join(parts), " ".join(parts)}:
            if account and flat(text).casefold() in ACCOUNT_LABELS:
                continue
            if (
                prose
                and tag in {"h2", "h3", "td", "th"}
                and flat(text).casefold() in {"access denied", "access denied (403)"}
            ):
                continue
            if context and tag == "li" and setup_login_step(node):
                continue
            if (prose and tag == "li") or (
                auxiliary and node is not None and tag in {"h2", "h3", "h4"} and node.xpath(".//a[@href]")
            ):
                # Only the label is an example. Check the instruction after it.
                text = re.sub(r"^\s*access denied\s*[:：]\s*(?=\S)", "", text, flags=re.I)
            # Inspect whole blocks and raw line boundaries before losing their
            # role. An ambiguous paragraph cannot count towards its own context.
            lines = text.splitlines() if not control and "\n" in text else []
            for part in [text, *lines]:
                signal = access_verdict(
                    part, title=tag == "h1", prose=paragraph, control=control or tag == "button", excerpt=excerpt
                )
                if signal == Access.CLEAR:
                    continue
                if signal == Access.RESTRICTED or control:
                    raise Failure("wall")
                if excerpt:
                    # Discard the entire summary, but still inspect later blocks.
                    verdict = Access.CONTEXT
                    continue
                if node is None or not paragraph or tag != "p":
                    raise Failure("wall")
                if node.xpath(".//a|ancestor::a|ancestor-or-self::*[@role='button']"):
                    raise Failure("wall")
                needs_context.add(node)
    # Resolve all ambiguous blocks together. Neither a second ambiguous
    # paragraph nor another rendering of the same inline text can vouch for it.
    if needs_context and not prose_context(root, exclude=needs_context, independent=True):
        raise Failure("wall")
    return verdict


def article_regions(tree):
    """Keep one unambiguous story alongside short teasers."""
    articles = tree.xpath("//article")
    if articles:
        titled = tree.xpath("//article//h1[normalize-space()]")
        for container in non_article_containers(tree):
            # A short lead must not lose to a second titled article either.
            if prose_context(container, outside_articles=True) or (
                titled and container.xpath(".//h1[normalize-space() and not(ancestor::article)]")
            ):
                raise Failure("multiple_articles")
    if len(articles) > 1:
        teasers, stories = [], []
        for node in articles:
            paragraphs = node.xpath(".//p")
            short_card = (
                node.xpath("ancestor::article")
                and len(paragraphs) == 2
                and all(len(flat(p.text_content())) < 24 for p in paragraphs)
            )
            teaser = (
                not node.xpath(".//h1|.//article")
                and node.xpath(".//a[@href]|.//h2|.//h3")
                and (len(paragraphs) <= 1 or short_card)
                and len(flat(node.text_content())) < 240
            )
            (teasers if teaser else stories).append(node)
        if len(stories) != 1 or not stories[0].xpath(".//h1") or len(stories[0].xpath(".//p")) < 2:
            raise Failure("multiple_articles")
        for teaser in teasers:
            teaser.drop_tree()
        return stories
    roots = articles or tree.xpath("//main") or tree.xpath("//*[@itemprop='articleBody' or @role='main']")
    if len(roots) > 1:
        raise Failure("multiple_articles")
    if roots:
        return roots
    # Plain publisher templates often use a div around the heading and paragraphs.
    # Never combine several independent blocks into one body.
    headings = tree.xpath(
        "//h1[not(ancestor::div[contains(concat(' ',normalize-space(@class),' '),' site-header ') and not(.//p)])]"
    )
    if len(headings) > 1 and len(tree.xpath("//p")) >= 2:
        raise Failure("multiple_articles")
    if headings:
        for block in headings[0].iterancestors("div", "section", "body"):
            if len(block.xpath("./p" if block.tag == "body" else ".//p")) >= 2:
                return [block]
    return []


def page_title(headings: list[str], og: str, document: str, site: str) -> str:
    """Prefer item headings over navigation or site banners."""

    def specific(value: str) -> str:
        key = value.casefold()
        if key == site.casefold() or key in NAVIGATION or re.fullmatch(r"the .+ blog", key):
            return ""
        return trusted(value, article=True)

    alternatives = [t for t in (specific(og), specific(document)) if t]
    candidates = [t for h in headings if (t := specific(h))]
    if len(candidates) > 1:
        # Prefer an exact match, then the usual title-first convention.
        for value in alternatives:
            for variant in heading_variants(value):
                for heading in candidates:
                    if heading.casefold() == variant:
                        return heading
    return next(iter(candidates or alternatives), "")


def plain(raw: str) -> str:
    if not raw.strip():
        return ""
    tree = html.fragment_fromstring(raw, create_parent=True, parser=html.HTMLParser(no_network=True))
    for tag in tree.xpath(".//script|.//style|.//noscript|.//template"):
        tag.drop_tree()
    return flat(" ".join(tree.itertext()))


def feed_excerpt(raw: str) -> str:
    """Screen a bounded HTML field before clipping or losing paragraph boundaries."""
    if not raw.strip():
        return ""
    tree = html.fragment_fromstring(raw, create_parent=True, parser=html.HTMLParser(no_network=True))
    strip_forms(tree)
    strip_excerpt_examples(tree)
    if check_article_blocks(tree, excerpt=True) == Access.CONTEXT:
        return ""
    return flat(" ".join(tree.itertext()))


def partial(title: str, body: str, rights: str, reason: str, kind="description", **meta) -> Candidate:
    title = trusted(title, article=True)
    body = flat(body)
    enough = len(body) >= 24 or (reason == "feed_excerpt" and len(re.findall(r"[\u3400-\u9fff]", body)) >= 12)
    if rights != "metadata" and trusted(body, 1_000_000, article=True, excerpt=True) and body != title and enough:
        return Candidate(kind, title, body[:1000], reason=reason, **meta)
    if title:
        return Candidate("metadata", title, reason="metadata_scope" if rights == "metadata" else "no_excerpt", **meta)
    raise Failure("insufficient_evidence")


def html_alternate(node):
    mime = node.get("type", "text/html").partition(";")[0].strip().casefold()
    return node.get("rel", "alternate") == "alternate" and mime in {"text/html", "application/xhtml+xml"}


def feed(page: Page, source: str, target: str, rights: str) -> Candidate:
    try:
        root = safe_xml.fromstring(feed_bytes(page.data, page.charset), forbid_dtd=True)
    except (ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        raise Failure("invalid_feed") from exc
    atom = root.tag == "{http://www.w3.org/2005/Atom}feed"
    base_key = "{http://www.w3.org/XML/1998/namespace}base"
    if root.tag == "oembed":
        raise Failure("embed_only")
    if atom:
        channel = root
        items = root.findall("{http://www.w3.org/2005/Atom}entry")
    elif root.tag == "rss" and (channel := root.find("channel")) is not None:
        items = channel.findall("item")
    elif (
        root.tag == "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF"
        and (channel := root.find("{*}channel")) is not None
    ):
        items = root.findall("{*}item")
    else:
        raise Failure("invalid_feed")
    if not items:
        raise Failure("empty_feed")
    if source == target:
        return partial(plain(channel.findtext("{*}title", "")), "", "metadata", "channel")
    target_key = encoded_key(target)
    matches = []
    for item in items:
        if atom:
            links = [
                (n, n.get("href", "")) for n in item.findall("{http://www.w3.org/2005/Atom}link") if html_alternate(n)
            ]
        else:
            link_tag = "link" if root.tag == "rss" else "{http://purl.org/rss/1.0/}link"
            links = [(n, n.text or "") for n in item.findall(link_tag)]
        for node, link in links:
            if not link.strip():
                continue
            try:
                base = source
                for parent in ([root, channel] if root.tag == "rss" else [root]) + [item, node]:
                    base = urljoin(base, parent.get(base_key, ""))
                url = canonical(urljoin(base, link.strip()))
            except (Failure, ValueError):
                continue
            if encoded_key(url) == target_key:
                matches.append(item)
                break
    if not matches:
        raise Failure("feed_miss")
    if len(matches) != 1:
        raise Failure("ambiguous_entry")
    entry = matches[0]
    title = plain(entry.findtext("{*}title", ""))
    description = entry.findtext("{*}summary" if atom else "{*}description", "")
    content = entry.findtext("{*}content" if atom else "{*}encoded", "")
    summary = feed_excerpt(description)
    body = feed_excerpt(content)
    if not description.strip():
        summary = body
    signal = access_verdict(summary, excerpt=True)
    if article_wall(title, title=True) or signal == Access.RESTRICTED:
        raise Failure("wall")
    if signal == Access.CONTEXT:
        summary = ""
    uid = entry.findtext("{*}id" if atom else "{*}guid", "") or target
    author = entry.findtext("{*}author/{*}name" if atom else "{*}creator", "")
    published = entry.findtext("{*}published" if atom else "{*}pubDate", "") or entry.findtext("{*}updated", "")
    return partial(
        title,
        summary,
        rights,
        "feed_excerpt",
        "excerpt",
        entry_id=uid[:8192],
        author=trusted(author, 300),
        published=flat(published)[:80],
    )


def html_text(page: Page) -> str:
    """Decode publisher markup strictly. Never dispatch a site-supplied codec name."""
    charset = page.charset.casefold()
    prefix = page.data[:65536]
    if not charset and b"charset" in prefix.lower():
        # Parse only the initial head as single-byte text to find real tags,
        # excluding commented-out declarations and script contents.
        head = html.document_fromstring(prefix.decode("latin-1"), parser=html.HTMLParser(no_network=True))
        for node in head.xpath("//head/meta"):
            charset = node.get("charset", "").strip().casefold()
            if node.get("http-equiv", "").strip().casefold() == "content-type":
                if match := CHARSET.search(node.get("content", "")):
                    charset = match[1].casefold()
            if charset:
                break
    codec = "cp1252" if charset in LATIN1 else LEGACY_CODECS.get(charset, "utf-8-sig")
    if page.data.startswith(b"\xef\xbb\xbf"):
        codec = "utf-8-sig"
    try:
        return page.data.decode(codec)
    except UnicodeDecodeError as exc:
        raise Failure("encoding") from exc


def complete_html(page):
    if re.search(rb"</html\s*>", page.data, re.I):
        return True
    # HTML5 permits omitted body/html end tags. Still require the story's
    # explicit end tag. Each trailing hydration script must close before
    # the next element. Never consume a visible sibling as script text.
    return bool(
        page.mime == "text/html"
        and re.match(rb"\s*<!doctype\s+html\s*>", page.data, re.I)
        and re.search(
            rb"</(?:article|main)\s*>\s*(?:</div\s*>\s*)*"
            rb"(?:<footer\b[^>]*>(?:[^<]|</?(?:p|span|small|a|br|div)\b[^>]*>)*</footer\s*>\s*)?"
            rb"(?:<script\b[^<>]*>[^<]*</script\s*>\s*)*"
            rb"(?:</body\s*>\s*)?$",
            page.data,
            re.I,
        )
    )


def covers_paragraphs(body, paragraphs):
    """Check long documents in order instead of rescanning the body for every paragraph."""
    start = 0
    for text in paragraphs:
        offset = body.find(text, start)
        if offset < 0:
            return False
        start = offset + len(text)
    return True


def story_prose(root):
    """Count each paragraph or leaf list item once. A list of links is navigation."""
    paragraphs = root.xpath(".//p[not(ancestor::table or ancestor::pre)]")
    items = root.xpath(".//li[not(.//li or .//p or ancestor::table or ancestor::pre)]")
    prose = set()
    for node in paragraphs + items:
        text = flat(node.text_content())
        if not meaningful_paragraph(text):
            continue
        if node.tag == "li" or node.xpath("ancestor::li") or len(text) < 24:
            unlinked = flat(" ".join(node.xpath(".//text()[not(ancestor::a)]")))
            if not meaningful_paragraph(unlinked):
                continue
        prose.add(text)
    return paragraphs, prose


def og_urls(tree):
    return tree.xpath("//meta[@property='og:url' or @name='og:url']/@content")


def schema_nodes(value):
    for node in value if isinstance(value, list) else [value]:
        if isinstance(node, dict):
            yield node
            if "@graph" in node:
                yield from schema_nodes(node["@graph"])


def schema_restricted(node):
    """Only the work itself, its main entity and its parts describe access."""
    if str(node.get("isAccessibleForFree", "")).strip().casefold() == "false":
        return True
    return any(schema_restricted(child) for key in ("mainEntity", "hasPart") for child in schema_nodes(node.get(key)))


def schema_matches(node, target, *, require_all=False):
    """None means the publisher did not identify a distinct page."""
    if not target:
        return None
    matches = []
    for key in ("mainEntityOfPage", "url", "@id"):
        value = node.get(key)
        urls = (value.get("@id"), value.get("url")) if isinstance(value, dict) else (value,)
        for url in urls:
            if not isinstance(url, str) or not url.strip():
                continue
            try:
                matches.append(matches_metadata(urljoin(target, url.strip()), target))
            except (Failure, ValueError):
                # A second identifier may still explicitly point to this page.
                matches.append(None)
    # Any matching identifier can establish a restriction. A free page
    # declaration must not override a conflicting or invalid identifier.
    if require_all:
        return all(matches) if matches else None
    if any(matches):
        return True
    return False if matches and None not in matches else None


STORY_TYPES = ("Article", "NewsArticle", "BlogPosting", "TechArticle", "OpinionNewsArticle", "Report")


def schema_type(node, accepted):
    types = node.get("@type")
    return any(t in accepted for t in types) if isinstance(types, list) else types in accepted


def other_story(node, headings, sites=()):
    label = node.get("headline") or node.get("name")
    return bool(
        schema_type(node, STORY_TYPES)
        and not schema_type(node, ("WebPage",))
        and headings
        and isinstance(label, str)
        and flat(label)
        and flat(label).casefold() not in headings
        and schema_story_name(flat(label).casefold(), sites) not in headings
    )


def schema_main_labels(tree):
    """Require one visible story heading. A masthead or a title fragment cannot prove access."""
    # Region selection removes teaser cards and moves adjacent headers.
    # Preserve the original declarations and controls for the article reader.
    tree = deepcopy(tree)
    try:
        drop_hidden(tree)
        prepare_story(tree, schema=True)
        roots = article_regions(tree)
    except Failure:
        return set()
    if not roots or roots[0].tag == "body":
        return set()
    titles = roots[0].xpath(
        ".//h1[not(ancestor::nav or ancestor::aside or ancestor::form or ancestor::footer or .//a[@href='/'])]"
    )
    if len(titles) != 1 or any("site-header" in n.classes for n in titles[0].xpath("ancestor-or-self::*")):
        return set()
    title = flat(titles[0].text_content()).casefold()
    return {title, re.sub(r"[（(]\d{4}\s*更新[）)]$", "", title)} - site_labels(tree) - {""}


def schema_story_name(name, sites):
    """Remove only a declared site at one edge, never a section or arbitrary title fragment."""
    if not sites:
        return name
    separators = TITLE_SEPARATOR.finditer(name)
    first = next(separators, None)
    if first is None:
        return name
    if name[: first.start()] in sites:
        return name[first.end() :]
    last = max(separators, key=lambda m: m.start(), default=first)
    if name[last.end() :] in sites:
        return name[: last.start()]
    return name


def check_access_schema(tree, target=""):
    """Screen structured publisher declarations, never code samples or HTML comments."""
    scripts = tree.xpath("//script[@type and not(ancestor::template or ancestor::pre or ancestor::code)]")
    if not scripts:
        return
    # Match paid declarations conservatively, including undecorated forms.
    headings = {flat(n.text_content()).casefold() for n in tree.xpath("//h1|//title") if n.text_content().strip()}
    headings.update(part for h in tuple(headings) for part in heading_variants(h))
    headings.update(re.sub(r"[（(]\d{4}\s*更新[）)]$", "", h) for h in tuple(headings))
    sites = site_labels(tree) - {""}
    free_labels = set()
    free_main = False
    possible_recommendation = False
    for script in scripts:
        mime = script.get("type").partition(";")[0].strip().casefold()
        if mime not in {"application/ld+json", "application/json"}:
            continue
        raw = script.text or ""
        if "isAccessibleForFree" not in raw and "\\u" not in raw:
            continue
        try:
            free_in_script = False
            other_in_script = False
            for node in schema_nodes(decode(raw)):
                if schema_restricted(node):
                    match = schema_matches(node, target)
                    if match is False:
                        continue
                    if (
                        match is None
                        and target
                        and other_story(node, headings, sites)
                        and not any(node.get(k) for k in ("url", "@id", "mainEntityOfPage"))
                    ):
                        other_in_script = True
                        continue
                    raise Failure("restricted")
                if str(node.get("isAccessibleForFree")).casefold() != "true":
                    continue
                page = schema_type(node, ("WebPage",))
                if not page and (not schema_type(node, STORY_TYPES) or other_story(node, headings)):
                    continue
                identified = any(k in node for k in ("url", "@id", "mainEntityOfPage"))
                if identified and not schema_matches(node, target, require_all=page):
                    continue
                # A free page wrapper needs an independently verified story headline.
                label = node.get("headline")
                if not label and (not page or (identified and schema_type(node, STORY_TYPES))):
                    label = node.get("name")
                    # Yoast can put the site in a combined WebPage/Article name.
                    if page and isinstance(label, str) and len(sites) == 1:
                        free_labels.add(schema_story_name(flat(label).casefold(), sites))
                if identified and not page:
                    free_main = True
                elif isinstance(label, str):
                    free_labels.add(flat(label).casefold())
                elif not page and "headline" not in node and "name" not in node:
                    # An anonymous free article can qualify only its own graph.
                    free_in_script = True
            if other_in_script and not free_in_script:
                possible_recommendation = True
        except (ValueError, RecursionError) as exc:
            if re.search(r'"isAccessibleForFree"\s*:\s*"?false\b', raw, re.I):
                raise Failure("restricted") from exc
    # An explicit free article may appear before or after a recommendation.
    if possible_recommendation and not free_main:
        if not free_labels or free_labels.isdisjoint(schema_main_labels(tree)):
            raise Failure("restricted")


def video_metadata(tree, target, *, same_page=None):
    types = tree.xpath("//meta[@property='og:type' or @name='og:type']/@content")
    if not any(value.strip().casefold().startswith("video") for value in types):
        return False
    if same_page is None:
        same_page = matching_og(og_urls(tree), target, tree.xpath("string(//head/base/@href)"))
    return same_page


def article(page: Page, target: str, rights: str, video: bool, item_kind: str = "") -> Candidate:
    if page.mime not in {"text/html", "application/xhtml+xml"}:
        raise Failure("unsupported_type")
    raw = html_text(page)
    tree = html.document_fromstring(raw, parser=html.HTMLParser(no_network=True, encoding="utf-8"))

    def declarations(key: str) -> list[str]:
        return [n.get("content", "") for n in tree.xpath("//head/meta[@property=$key or @name=$key]", key=key)]

    def meta(key: str) -> str:
        values = declarations(key)
        return flat(values[0]) if values else ""

    if re.search(r"\b(?:noarchive|nosnippet)\b", meta("robots"), re.I):
        raise Failure("no_store")
    check_access_schema(tree, target)
    canonicals = [
        n.get("href", "") for n in tree.xpath("//head/link[@rel]") if "canonical" in n.get("rel").casefold().split()
    ]
    base = tree.xpath("string(//head/base/@href)").strip()
    # Public articles resolve relative declarations against the document.
    # Video previews keep the response URL and suppress ambiguous posters below.
    canonical_base = target if video else urljoin(target, base)
    public_article = not video and item_kind in ("", "article")
    compare = matches_metadata if public_article else same_article
    for link in canonicals:
        if not link.strip():
            continue
        declared = urljoin(canonical_base, link.strip())
        if not compare(declared, target):
            raise Failure("identity_mismatch")
    hints = og_urls(tree)
    same_page = matching_og(hints, target, base, article=public_article)
    is_video = video or video_metadata(tree, target, same_page=same_page or not public_article)
    og = meta("og:title") if same_page else ""
    document = flat(tree.findtext(".//title", ""))
    if article_wall(og, title=True) or article_wall(document, title=True):
        raise Failure("wall")
    images = declarations("og:image") if same_page else []
    if any(url not in images for url in declarations("og:image:url") + declarations("og:image:secure_url")):
        images = []
    # CCC uses root-relative canonicals. Do not infer an origin under a publisher-supplied base.
    if canonicals == [urlsplit(target).path] and not tree.xpath("//head/base[@href]"):
        canonicals = [urljoin(target, canonicals[0])]
    cover = candidate_url(
        target, item_kind, hints, canonicals, images, [v.get("poster") for v in tree.xpath("//video")]
    )
    strip_forms(tree, target)
    roots = article_regions(tree)
    if not same_page and (item_kind == "article" or (public_article and roots)):
        # Some CMS templates repeat the publisher's homepage on every story.
        # Only a verified, nonblank canonical can supersede that generic hint.
        page_url = urlsplit(target)
        indexes = [page_url._replace(path=path, query="", fragment="").geturl() for path in ("/", "/blog/")]
        if (
            not public_article
            or (page_url.path == "/" and not wordpress_post(page_url))
            or not any(link.strip() for link in canonicals)
            or not any(matching_og(hints, index, canonical_base) for index in indexes)
        ):
            raise Failure("identity_mismatch")
    root = roots[0] if roots else tree
    headings = [flat(h.text_content()) for h in root.xpath(".//h1")]
    check_article_blocks(root)
    title = page_title(headings, og, document, meta("og:site_name") if same_page else "")
    descriptions = (declarations("og:description") if same_page else []) + declarations("description")
    desc = (meta("og:description") if same_page else "") or meta("description")
    for value in descriptions:
        signal = access_verdict(value, excerpt=public_article and not is_video)
        if signal == Access.RESTRICTED:
            raise Failure("wall")
        if signal == Access.CONTEXT:
            # A doubtful description cannot serve as preview evidence. Only
            # independent public prose can justify proceeding without it.
            if not (public_article and not is_video and roots and prose_context(root, independent=True)):
                raise Failure("wall")
            desc = ""
    if desc.casefold().rstrip(".!。") in SITE_DESCRIPTIONS.get(urlsplit(target).hostname or "", set()):
        desc = ""
    info = {
        "author": trusted(meta("author"), 300),
        "published": meta("article:published_time")[:80] if same_page else "",
        "cover_candidate": cover,
    }
    if rights == "metadata" or is_video:
        return partial(title, desc, rights, "description_only", **info)
    if not roots:
        return partial(title, desc, rights, "no_article_region", **info)
    paragraphs = [flat(n.text_content()) for n in root.xpath(".//p|.//li")]
    meaningful = [p for p in paragraphs if meaningful_paragraph(p)]
    _, prose = story_prose(root)
    # If the primary reader omitted a section label or quotation, let the
    # block reader preserve it rather than claiming the remaining text is full.
    required_text = [
        text
        for n in root.xpath(".//p|.//li[not(.//a)]|.//h2|.//h3|.//h4|.//h5|.//h6|.//dt|.//dd|.//blockquote[not(.//p)]")
        if (text := flat(n.text_content())) and (not meaningful_paragraph(text) or n.tag not in {"p", "li"})
    ]
    unsupported = bool(root.xpath(".//table|.//pre"))
    if not meaningful or all(COUNTS.match(p) for p in meaningful):
        return partial(title, desc, rights, "no_prose", **info)
    body = (
        extract(
            root,
            fast=True,
            favor_precision=True,
            include_comments=False,
            include_tables=False,
            include_links=False,
            include_images=False,
        )
        or ""
    ).strip()
    if not trusted(body, 1_000_000, screened=True):
        return partial(title, desc, rights, "no_prose", **info)
    normalized = flat(body)
    complete = (
        title
        and len(prose) >= 2
        and len(body) >= 240
        and len(body) <= 1_000_000
        and not unsupported
        and covers_paragraphs(normalized, meaningful)
        and all(p in normalized for p in required_text)
        and not article_truncated(body)
        and complete_html(page)
    )
    if rights == "full" and complete:
        return Candidate("article", title, body, **info)
    return partial(title, body, rights, "excerpt_scope" if rights != "full" else "partial_article", "excerpt", **info)


def parse(page: Page, source: str, target: str, rights: str, video: bool = False, *, item_kind: str = "") -> Candidate:
    if rights not in {"full", "excerpt", "metadata"}:
        raise Failure("scope_required")
    if not page.data.strip():
        raise Failure("empty_response")
    try:
        if page.mime in XML:
            return feed(page, source, target, rights)
        if source != target:
            raise Failure("invalid_feed")
        return article(page, target, rights, video or item_kind in {"video", "youtube", "reel"}, item_kind)
    except (etree.LxmlError, ValueError, LookupError, TypeError, RecursionError) as exc:
        raise Failure("parse_error") from exc
