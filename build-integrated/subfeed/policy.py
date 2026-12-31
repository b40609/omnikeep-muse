"""Pure source policy and evidence checks. No URL here ever triggers a request."""

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from keepcore.access import Access, access_verdict, article_wall
from keepcore.urls import LANGUAGE, canonical, encoded_key, feed_site as feed_site, path_key

SOCIAL = (
    "facebook.com",
    "facebook.net",
    "fb.com",
    "fb.me",
    "fb.watch",
    "instagram.com",
    "instagr.am",
    "x.com",
    "twitter.com",
    "t.co",
    "tiktok.com",
    "douyin.com",
    "threads.net",
    "threads.com",
    "reddit.com",
    "redd.it",
    "linkedin.com",
    "weibo.com",
    "xiaohongshu.com",
    "xhslink.com",
    "bsky.app",
    "pinterest.com",
    "snapchat.com",
    "mastodon.social",
    "telegram.me",
    "t.me",
)
VIDEO = ("youtube.com", "youtu.be", "youtube-nocookie.com")
RELAY = ("rsshub.app", "fxtwitter.com", "vxtwitter.com", "nitter.net", "rss.app")
GENERIC = {
    "facebook",
    "instagram",
    "threads",
    "x",
    "twitter",
    "youtube",
    "tiktok",
    "reddit",
    "github",
    "sign in",
    "log in",
    "login",
    "登入",
    "未命名",
    "untitled",
    "404",
    "captcha",
    "access denied",
    "just a moment",
}
CHANNEL = re.compile(r"UC[\w-]{22}", re.ASCII)
HANDLE = re.compile(r"https://(?:(?:www|m)\.)?youtube\.com/(@[\w][\w.-]{1,28}[\w])/?", re.ASCII)
REPO = re.compile(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}", re.ASCII)


def key(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def under(host: str, zones: tuple[str, ...]) -> bool:
    return any(host == zone or host.endswith("." + zone) for zone in zones)


def public_url(url: str, *, feed=False) -> str:
    url = canonical(url)
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme not in ({"https"} if feed else {"https", "http"})
        or (feed and (len(url) > 2048 or parsed.fragment))
        or parsed.port not in (None, 443 if parsed.scheme == "https" else 80)
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
        or under(host, ("local", "localhost", "internal", "home.arpa"))
    ):
        raise ValueError("bad_url")
    return url


@dataclass(frozen=True)
class Source:
    source_id: str
    kind: str
    url: str
    host: str


def publisher_query(query: str, *, host="", path="") -> bool:
    """Validate selectors individually, preserving the wire URL and source ID."""
    fields = {}
    for part in query.split("&"):
        name, _, value = part.partition("=")
        if name in fields or not value:
            return False
        fields[name] = value
    if "points" in fields:
        return (
            host == "hnrss.org" and path in {"/frontpage", "/newest"} and len(fields) == 1
            and bool(re.fullmatch("[1-9][0-9]{0,5}", fields["points"]))
        )
    if "lang" in fields and not LANGUAGE.fullmatch(fields.pop("lang")):
        return False
    if "max-results" in fields:
        size = fields.pop("max-results")
        if "alt" not in fields or not re.fullmatch("[1-9][0-9]{0,2}", size) or int(size) > 500:
            return False
    if {"cat", "tag"} & fields.keys() and "feed" not in fields:
        if path.removesuffix("/") != "/feed" or len(fields) != 1:
            return False
    if "cat" in fields:
        if not re.fullmatch("[1-9][0-9]{0,18}", fields.pop("cat")):
            return False
    elif "tag" in fields:
        # Decode only this value, once. Invalid UTF-8, separators and leftover
        # escapes (including double encoding) cannot be part of a tag.
        try:
            raw_tag = fields.pop("tag")
            tag = unquote(raw_tag, errors="strict")
        except UnicodeDecodeError:
            return False
        if "+" in raw_tag or len(tag) > 100 or not re.fullmatch(r"[\w-]+(?:\.[\w-]+)*\+{0,2}", tag):
            return False
    formats = {
        "feed": {"rss", "rss2", "atom"}, "format": {"rss", "rss2", "xml", "atom"},
        "alt": {"rss", "atom"}, "type": {"rss", "atom"},
    }
    return len(fields) <= 1 and all(value in formats.get(name, ()) for name, value in fields.items())


def source(kind: str, target: str) -> Source:
    if kind == "github-releases":
        repo = re.sub(r"^https://(?:www\.)?github\.com/", "", target.lower()).rstrip("/")
        if repo.count("/") == 2:
            repo = re.sub(r"/releases(?:\.atom)?$", "", repo)
        else:
            repo = repo.removesuffix(".git")
        if not REPO.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
            raise ValueError("repo_required")
        url = f"https://github.com/{repo}/releases.atom"
    elif kind == "youtube-channel" and (handle := HANDLE.fullmatch(target)):
        # Resolved once under a refill reservation, never during a local write.
        url = "https://www.youtube.com/" + handle[1].lower()
    elif kind == "youtube-channel":
        web = re.fullmatch(r"https://(?:(?:www|m)\.)?youtube\.com/channel/([^/]+)/?", target)
        channel = web[1] if web else target.removeprefix("https://www.youtube.com/feeds/videos.xml?channel_id=")
        if not CHANNEL.fullmatch(channel):
            raise ValueError("channel_required")
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel}"
    elif kind in {"rss", "atom"}:
        # Upgrade only user input. The transport and redirect targets must
        # already be HTTPS. Validate before switching to reject foreign ports.
        if target.lower().startswith("http://"):
            target = urlsplit(public_url(target))._replace(scheme="https").geturl()
        url = public_url(target, feed=True)
        p = urlsplit(url)
        if under(p.hostname or "", SOCIAL + VIDEO + RELAY + ("github.com", "githubusercontent.com")):
            raise ValueError("not_native_feed")
        # Public publisher feeds only. No signed query strings or generic proxy parameters.
        if p.query and not publisher_query(p.query, host=p.hostname or "", path=p.path):
            raise ValueError("feed_query")
    else:
        raise ValueError("unsupported_source")
    return Source("sub:" + key(url), kind, url, urlsplit(url).hostname or "")


def feed_redirect(job, endpoint: Source, *, status=301) -> bool:
    """Preserve selectors. A temporary move may only toggle the single www prefix."""
    if job["kind"] not in {"rss", "atom"} or job["kind"] != endpoint.kind or endpoint.url == job["url"]:
        return False
    original = urlsplit(job["url"])
    moved = urlsplit(endpoint.url)
    if status == 302:
        bare = job["host"].removeprefix("www.")
        return (
            "." in bare and not bare.startswith("www.") and {job["host"], endpoint.host} == {bare, "www." + bare}
            and original._replace(netloc=moved.netloc) == moved
        )
    if status not in {301, 308}:
        return False
    same_host = job["host"] == endpoint.host
    site = feed_site(job["host"])
    if not same_host and ("." not in site or site != feed_site(endpoint.host)):
        return False
    left, right = path_key(original.path), path_key(moved.path)
    if encoded_key(original.query) != encoded_key(moved.query):
        # Only the unfiltered WordPress format selector has an equivalent
        # path. Never infer a tag, category or language from a new path.
        if left != "/" or moved.query:
            return False
        if job["kind"] == "atom":
            return original.query == "feed=atom" and right == "/feed/atom"
        return original.query in {"feed=rss", "feed=rss2"} and right == "/feed"
    if same_host or left == right:
        return True
    # Only a conventional endpoint rename, not an arbitrary new path.
    old_dir, _, old_name = left.rpartition("/")
    new_dir, _, new_name = right.rpartition("/")
    names = {"rss", "feed", "atom", "feed.xml", "rss.xml", "atom.xml", "index.xml"}
    if (not original.query and job["host"] == site and endpoint.host == "feeds." + site
            and not old_dir and new_dir == "/blog" and old_name == new_name):
        return old_name in names
    return old_dir == new_dir and old_name in names and new_name in names


def entry_allowed(src: Source, url: str, entry: dict) -> bool:
    p = urlsplit(url)
    host = p.hostname or ""
    if under(host, SOCIAL + RELAY):
        return False
    if src.kind == "youtube-channel":
        video = entry.get("yt_videoid", "")
        return bool(
            re.fullmatch(r"[A-Za-z0-9_-]{11}", video)
            and entry.get("id") == f"yt:video:{video}"
            and entry.get("yt_channelid") == src.url.split("=")[-1]
            and p.scheme == "https"
            and host in ("youtube.com", "www.youtube.com")
            and ((p.path == "/watch" and parse_qs(p.query).get("v") == [video]) or p.path == f"/shorts/{video}")
        )
    if src.kind == "github-releases":
        prefix = src.url.removesuffix(".atom") + "/tag/"
        return url.lower().startswith(prefix) and len(p.path.split("/tag/")[-1]) > 0 and ".." not in p.path.split("/")
    return not under(host, VIDEO)


def publisher_fields(title: str, excerpt: str) -> tuple[str, str]:
    """Keep a credible headline when only the description needs context."""
    if article_wall(title, title=True):
        return "", ""
    signal = access_verdict(excerpt, excerpt=True)
    if signal == Access.RESTRICTED:
        return "", ""
    if signal == Access.CONTEXT or excerpt == title:
        return title, ""
    return title, excerpt


def credible(text: str, *, title: bool = False) -> bool:
    normalized = " ".join(text.casefold().strip(" |.·-–—_:：！!…\t\n").split())
    return bool(
        normalized
        and normalized not in GENERIC
        and not article_wall(text if title else normalized, title=title, excerpt=not title)
        and not re.match(
            r"^(?:https?://|"
            r"[0-9,.]+\s*(?:[kmb萬億個則]\s*)*(?:留言|評論|次觀看|讚|views?|comments?|likes?)\b)",
            normalized,
        )
    )


LINK = re.compile(r"https?://\S+", re.I)
PROMOTION = re.compile(
    r"(?:免費|立即|限時|點擊)\s*(?:下載|領取|註冊|試用|購買|訂閱|優惠)|優惠碼|折扣碼|"
    r"\b(?:download (?:now|for free)|free (?:download|trial)|promo code|buy now|subscribe now)\b",
    re.I,
)


def readable(text: str) -> bool:
    """Require some local prose beyond links, Markdown punctuation and placeholders."""
    plain = LINK.sub(" ", text)
    return credible(plain) and sum(c.isalpha() for c in plain) >= 12


def weak_card(kind: str, url: str, title: str, body: str) -> bool:
    if kind == "note":
        return False
    text = body.strip().removeprefix(title.strip()).strip()
    if not url and not readable(text):
        return True
    # A call to action alone is weak evidence. Keep substantive text alongside an ad.
    if not PROMOTION.search(text):
        return bool(PROMOTION.search(title)) and not readable(text)
    # A versioned release report may close with a download clause. Require
    # independent release details, not simply a product name and a version.
    if re.search(r"\d+\.\d+(?:\.\d+)?[^。！？]{0,16}(?:發布|發佈|推出|釋出)", title):
        lead, _, _ = text.partition("，")
        if not PROMOTION.search(lead) and re.search(r"改進|新增|修復|修正|改善|支援|更新", lead) and readable(lead):
            return False
    return not any(
        not PROMOTION.search(part) and readable(part) for part in re.split(r"[\n。！？!?]|[.] +", LINK.sub(" ", text))
    )


def quality(title: str, excerpt="", *, kind="article", evidence="", verified=False, full_text="") -> str:
    """Q3 requires a typed, confirmed full document supplied by the authority."""
    if kind == "social" or not credible(title, title=True):
        return "Q0"
    expected = {
        "article": "body",
        "video": "transcript",
        "repository": "readme",
        "release": "release-notes",
        "note": "user-text",
    }
    if verified is True and evidence and expected.get(kind) == evidence and credible(full_text):
        return "Q3"
    return "Q2" if credible(excerpt) and excerpt.strip() != title.strip() else "Q1"
