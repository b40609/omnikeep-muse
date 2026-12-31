"""Purpose-limited single-object capture. Generic fetch and subscription policy stay closed."""

import os
import re
from dataclasses import dataclass, replace
from time import monotonic, sleep
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from lxml.etree import LxmlError

from keepcore import db
from keepcore.db import decode, digest
from keepcore.urls import social_platform
from . import captions, embeds, net, preview, publisher
from .identity import matches_metadata, wordpress_post, wordpress_redirect
from .net import Failure, canonical, destination
from .parse import (
    XML,
    Candidate,
    heading_variants,
    matches_entry_title,
    same_article,
    site_labels,
    trusted,
    wall,
    www_redirect,
)
from .publisher import TRUNCATED, Result, document


@dataclass(frozen=True)
class Target:
    platform: str
    kind: str
    key: str
    author: str = ""


def target(raw: str) -> Target:
    u = urlsplit(canonical(raw))
    host = re.sub(r"^(?:www|m|mobile|old)\.", "", u.hostname or "")
    path = u.path.rstrip("/")
    q = parse_qs(u.query)
    platform = social_platform(u.hostname or "")
    if platform == "web":
        url = net.initial_https(u.geturl())
        destination(url)
        return Target(platform, "article", url)
    if u.scheme != "https" or u.port is not None:
        raise Failure("network_policy")
    if platform == "x" and (m := re.fullmatch(r"/([A-Za-z0-9_]{1,15}|i/web)/status/([1-9][0-9]{1,19})", path)):
        return Target(platform, "post", m[2], "" if m[1] in ("i", "i/web") else m[1].lower())
    if platform == "facebook":
        if m := re.fullmatch(r"/(?:[^/]+/)?(posts|videos|reel|reels)/([a-zA-Z0-9_-]+)", path):
            return Target(platform, "post" if m[1] == "posts" else "video", m[2])
        if path == "/watch" and len(q.get("v", [])) == 1 and q["v"][0].isdigit():
            return Target(platform, "video", q["v"][0])
        if host == "fb.watch" or path.startswith(("/share/r/", "/share/v/", "/share/p/")):
            return Target(platform, "share", path)
    if platform == "instagram" and (m := re.fullmatch(r"/(p|reels?|tv)/([\w-]+)", path, re.ASCII)):
        return Target(platform, "post" if m[1] == "p" else "video", m[2])
    if platform == "threads" and (m := re.fullmatch(r"/@([\w.]+)/post/([\w-]+)", path, re.ASCII)):
        return Target(platform, "post", m[2], m[1].lower())
    if platform == "youtube":
        ids = q.get("v", []) if path == "/watch" else []
        if host == "youtu.be":
            ids = [path[1:]]
        elif m := re.fullmatch(r"/(?:shorts|live|embed)/([\w-]+)", path):
            ids = [m[1]]
        if len(ids) == 1 and re.fullmatch(r"[\w-]{11}", ids[0], re.ASCII):
            return Target(platform, "video", ids[0])
    if platform == "reddit":
        if m := re.fullmatch(r"/(?:r/[\w]+/)?comments/([a-z0-9]+)(?:/[^/]+(?:/([a-z0-9]+))?)?", path):
            return Target(platform, "comment" if m[2] else "post", m[2] or m[1])
        if host == "redd.it" and re.fullmatch(r"/[a-z0-9]+", path):
            return Target(platform, "post", path[1:])
    raise Failure("unsupported_object")


class Robots(RobotFileParser):
    """Keep the original parse input and expiry across a paced sequence of GETs."""

    def __init__(self, lines, fetched_ms):
        super().__init__()
        self.lines = lines
        self.fetched_ms = fetched_ms
        self.parse(lines)


class Client:
    """Only pinned TLS. No proxy bypass, ambient credentials or cross-site redirects."""

    def __init__(self, *, before_request=None, duplicate=None, deferred=None, resume=None):
        self.before_request = before_request
        self.duplicate = duplicate
        self.requests = 0
        self.throttle = None
        self.deadline = monotonic() + 50
        self.robots = {}
        self.deferred = deferred
        self.reused_policies = set()
        self.crawl_delay = 0
        self.last_request = {}
        self.resume = resume or {}
        self.size = self.resume.get("size", 0)
        self.prior_requests = self.resume.get("requests", 0)
        self.pending: dict | None = None
        self.wordpress_permalink = ""

    def _read(self, url, *, policy=False, transient=False, player_id=None):
        if any(os.getenv(k) or os.getenv(k.upper()) for k in ("https_proxy", "http_proxy", "all_proxy")):
            raise Failure("proxy_required")
        host = urlsplit(url).netloc
        if self.prior_requests + self.requests >= 9 or monotonic() >= self.deadline:
            raise Failure("budget")
        if self.before_request:
            self.before_request()
        self.requests += 1
        try:
            if player_id is not None:
                if url != net.PLAYER_URL or transient or policy:
                    raise Failure("network_policy")
                page = net.youtube_player(player_id)
            elif transient:
                page = net.pinned_get(url, host, {"User-Agent": "OmniKeep-Draft/0.1"}, embeds.transient_response)
            else:
                page = net._get(url, urlsplit(url).hostname or "", policy=policy)
        except Failure as exc:
            # A rejected optional image must cool the site even if the article succeeds.
            if exc.status in (429, 503):
                self.throttle = exc
            raise
        finally:
            self.last_request[host] = monotonic()
        self.size += len(page.data)
        if self.size > 6 * net.LIMIT:
            raise Failure("budget")
        return page

    def _policy(self, host, *, allow_www):
        # A delay longer than one worker budget can span two leases. Consume
        # the deferred policy once, for the exact host, and recheck each path.
        cached = self.deferred.pop(host, None) if self.deferred is not None else None
        if cached and 0 <= monotonic() - cached[0] < 86400:
            self.last_request[host] = cached[0]
            self.reused_policies.add(cached[1])
            return cached[1]
        url = f"https://{host}/robots.txt"
        try:
            page = self._read(url, policy=True)
        except Failure as exc:
            if exc.code == "redirect":
                # Only a permanent alias of robots.txt itself. Never pass a
                # policy redirect back to the article redirect loop.
                if allow_www and exc.status in (301, 308) and exc.location:
                    nxt = canonical(urljoin(url, exc.location))
                    alias = urlsplit(nxt).netloc
                    if nxt == f"https://{alias}/robots.txt" and www_redirect(url, nxt):
                        destination(nxt)
                        if alias not in self.robots:
                            self.robots[alias] = self._policy(alias, allow_www=False)
                        return self.robots[alias]
                raise Failure("robots_redirect") from exc
            if exc.status not in (404, 410):
                raise
            lines = []
        else:
            # RobotFileParser accepts only integers. Round fractional seconds
            # up, leaving user-agent selection and Disallow to the parser.
            lines = page.data.decode("utf-8-sig", errors="replace").splitlines()
            for i, line in enumerate(lines):
                match = re.fullmatch(r"\s*crawl-delay\s*:\s*(\d*)\.(\d+)\s*(?:#.*)?", line, re.I)
                if match:
                    seconds = int(match[1] or 0) + int(bool(match[2].strip("0")))
                    lines[i] = f"Crawl-delay: {seconds}"
        return Robots(lines, db.now())

    def _pace(self, host, url, *, following=False):
        policy = self.robots[host]
        delay = policy.crawl_delay("OmniKeep-Draft") or 0
        self.crawl_delay = max(self.crawl_delay, delay)
        if not policy.can_fetch("OmniKeep-Draft", url):
            raise Failure("robots")
        # On resume, claim() has enforced the previous request's full site
        # delay. Only requests issued in this lease have a monotonic timestamp.
        if not delay or host not in self.last_request:
            return
        last = self.last_request[host]
        if delay >= self.deadline - last:
            if following and delay < 86400:
                # The queue enforces the whole delay before another lease. Only
                # resume a verified public hop, never an optional image or script.
                self.pending = dict(
                    url=url,
                    requests=self.prior_requests + self.requests,
                    size=self.size,
                    hosts=[name for name, rules in self.robots.items() if rules is policy],
                    lines=policy.lines,
                    fetched_ms=policy.fetched_ms,
                )
            elif self.deferred is not None and delay < 86400 and policy not in self.reused_policies:
                # A permanent robots alias can give both hosts the same policy.
                # Remember both clocks or the second hop will restart the wait.
                for name, rules in self.robots.items():
                    if rules is policy:
                        if name not in self.deferred and len(self.deferred) >= 8:
                            self.deferred.pop(next(iter(self.deferred)))
                        self.deferred[name] = (self.last_request[name], rules)
            raise Failure("budget", retry_after=str(delay))
        wait = last + delay - monotonic()
        if wait > 0:
            sleep(wait)

    def read(self, url, *, scope=None, relay=False, following=False):
        url = canonical(url)
        if relay:
            if not re.fullmatch(r"https://api\.fxtwitter\.com/2/status/[1-9][0-9]{1,19}", url):
                raise Failure("network_policy")
        elif scope:
            if target(url) != scope:
                raise Failure("identity_mismatch")
        else:
            destination(url)
        return self._permitted_read(url, allow_www=not scope and not relay, following=following)

    def public_link(self, original):
        obj = target(original)
        url = preview.endpoint(original, obj)
        # A single explicit paste can call these API endpoints. A crawler, a
        # feed, and a pasted API URL still go through destination() and robots.
        if obj.platform in {"x", "reddit"}:
            return self._read(url)
        return self._permitted_read(url, allow_www=False)

    def public_widget(self, original):
        obj = target(original)
        link = preview.endpoint(original, obj)
        if obj.platform == "reddit":
            return self._read(embeds.reddit_url(link))
        api, widget = embeds.meta_urls(link, obj)
        embeds.check_meta(self._read(api, transient=True), obj, same_object)
        return self._read(widget, transient=True)

    def public_player(self, original):
        obj = target(original)
        if obj.platform != "youtube":
            raise Failure("unsupported_object")
        return self._permitted_read(preview.watch_url(obj), allow_www=False, transient=True)

    def _permitted_read(self, url, *, allow_www, following=False, transient=False):
        u = urlsplit(url)
        if u.netloc not in self.robots:
            self.robots[u.netloc] = self._policy(u.netloc, allow_www=allow_www)
        self._pace(u.netloc, url, following=following)
        return self._read(url, transient=transient)

    def follow(self, url, scope):
        start = url
        first = 0
        self.wordpress_permalink = ""
        if self.resume and not scope:
            saved, self.resume = self.resume, {}
            if saved["start"] != url:
                raise Failure("identity_mismatch")
            url, first = saved["url"], saved["hop"]
            self.wordpress_permalink = saved.get("wordpress_permalink", "")
            if 0 <= db.now() - saved["fetched_ms"] < 86_400_000:
                policy = Robots(saved["lines"], saved["fetched_ms"])
                for host in saved["hosts"]:
                    self.robots[host] = policy
                self.reused_policies.add(policy)
        for hop in range(first, 4):
            try:
                return url, self.read(url, scope=scope, following=scope is None)
            except Failure as exc:
                if self.pending:
                    self.pending.update(start=start, hop=hop)
                    if self.wordpress_permalink:
                        self.pending["wordpress_permalink"] = self.wordpress_permalink
                if exc.code != "redirect" or not exc.location:
                    raise
                nxt = canonical(urljoin(url, exc.location))
                if scope:
                    other = target(nxt)
                    if scope.kind == "share" and other.platform == "facebook" and other.kind != "share":
                        scope = other
                    elif other != scope:
                        raise Failure("identity_mismatch") from exc
                elif self.wordpress_permalink and not same_article(self.wordpress_permalink, nxt):
                    raise Failure("identity_mismatch") from exc
                elif wordpress_redirect(url, nxt, exc.status) and matches_metadata(url, start):
                    self.wordpress_permalink = nxt
                elif urlsplit(nxt).netloc != urlsplit(url).netloc and not www_redirect(url, nxt, status=exc.status):
                    raise Failure("cross_site_redirect") from exc
                url = nxt
        raise Failure("redirect_limit")


def same_object(expected, url):
    got = target(url)
    return (
        got.platform == expected.platform
        and got.key == expected.key
        and got.kind == expected.kind
        and (not expected.author or expected.author == got.author)
    )


def fxembed(client, obj, url, approval):
    parts = urlsplit(url)
    if (
        obj.platform != "x"
        or not obj.author
        or parts.query
        or parts.fragment
        or not re.fullmatch(
            r"https://(?:(?:www|mobile|m)\.)?(?:twitter|x)\.com/[a-zA-Z0-9_]{1,15}/status/[1-9][0-9]{1,19}/?", url, re.I
        )
        or target(url) != obj
        or not all(approval.get(k) is True for k in ("public", "relay", "disclosed", "allow"))
    ):
        raise Failure("relay_not_authorized")
    response = client.read("https://api.fxtwitter.com/2/status/" + obj.key, relay=True)
    return fx_post(response, obj)


def fx_post(response, obj, *, public=False):
    if response.mime != "application/json":
        raise Failure("unsupported_type")
    data = decode(response.data)
    post = data.get("status")
    # An unavailable focal post can arrive inside HTTP 200. Do not retry a
    # withdrawal as an outage or confuse it with a tombstone inside a quote.
    if isinstance(post, dict) and post.get("type") == "tombstone":
        raise Failure("gone" if post.get("reason") == "deleted" else "restricted")
    if data.get("code") in (401, 403, 404, 410, 451):
        raise Failure("restricted")
    if data.get("code") != 200 or not isinstance(post, dict) or post.get("type") != "status":
        raise Failure("relay_unavailable")
    author = post.get("author", {})
    if (
        post.get("id") != obj.key
        or not same_object(obj, post.get("url", ""))
        or author.get("screen_name", "").lower() != obj.author
    ):
        raise Failure("identity_mismatch")
    if author.get("protected") or post.get("protected") or post.get("withheld") or post.get("private"):
        raise Failure("restricted")
    if public and author.get("protected") is not False:
        raise Failure("restricted")
    text = post.get("text", "").strip()
    if (
        post.get("truncated")
        or post.get("article")
        or post.get("is_note_tweet")
        and not post.get("note_tweet")
        or post.get("note_tweet")
        and post["note_tweet"].get("text") != text
        or TRUNCATED.search(text)
        or not trusted(text, 100_000)
    ):
        raise Failure("incomplete_post")
    result = Result(Candidate("post", body=text, author=obj.author), "fxembed", {"method": "fxembed-v2"})
    if public:
        media = (post.get("media") or {}).get("all", [])
        if media:
            first = media[0]
            hint = first.get("url") if first.get("type") == "photo" else first.get("thumbnail_url")
            result.candidate = replace(result.candidate, kind="caption", cover_candidate=hint, reason="embed_excerpt")
        return embeds.title_post(result)
    return result


def video_record(obj, payload, author):
    """A trusted provider must bind the entire track to the requested video."""
    if payload.get("complete") is not True:
        raise Failure("incomplete_post")
    text = payload.get("transcript", "")
    if "captions" in payload:
        track = payload["captions"]
        if track.get("video_id") != obj.key:
            raise Failure("identity_mismatch")
        cues = track.get("cues", [])
        if not cues or len(cues) > 20000:
            raise Failure("incomplete_post")
        last = -1
        lines = []
        for cue in cues:
            start = cue["start_ms"]
            if (
                type(start) is not int
                or not last <= start <= 14_400_000
                or start < 0
                or not isinstance(cue["text"], str)
                or not cue["text"].strip()
            ):
                raise Failure("incomplete_post")
            last = start
            lines.append(cue["text"].strip())
        text = "\n".join(lines)
    result = checked(obj, obj.key, text, author, payload.get("title", ""), video=True)
    if "captions" in payload:
        result.source.update(method="captions", video_id=obj.key)
    return result


def official(obj, payload):
    """Consume only the focal object from a trusted VM provider, never embedded replies."""
    if payload.get("private") or payload.get("deleted") or payload.get("restricted") or payload.get("errors"):
        raise Failure("restricted")
    if obj.platform == "reddit":
        if payload.get("kind") != ("t1" if obj.kind == "comment" else "t3"):
            raise Failure("identity_mismatch")
        row = payload["data"]
        if row.get("removed_by_category") or row.get("author") == "[deleted]" or row.get("removed"):
            raise Failure("gone")
        text = row.get("body" if obj.kind == "comment" else "selftext", "")
        if text in ("[deleted]", "[removed]"):
            raise Failure("gone")
        return checked(obj, row["id"], text, row.get("author", ""), row.get("title", ""))
    if obj.platform == "x":
        row = payload["data"]
        if row.get("withheld") or row.get("truncated") or row.get("article"):
            raise Failure("restricted")
        authors = [a for a in payload["includes"]["users"] if a.get("id") == row["author_id"]]
        if len(authors) != 1 or authors[0].get("protected") is not False:
            raise Failure("private")
        return checked(obj, row["id"], row.get("note_tweet", row)["text"], authors[0]["username"])
    if obj.platform == "youtube":
        if payload["videoId"] != obj.key:
            raise Failure("identity_mismatch")
        return video_record(obj, payload, payload.get("author", ""))
    permalink = payload.get("permalink_url") or payload.get("permalink", "")
    if not same_object(obj, permalink):
        raise Failure("identity_mismatch")
    author = payload.get("username") or payload.get("from", {}).get("name", "")
    if obj.kind == "video" or payload.get("media_type") == "VIDEO":
        return video_record(obj, payload, author)
    if payload.get("media_type") == "CAROUSEL_ALBUM":
        slides = payload.get("slides", [])
        if (
            payload.get("complete") is not True
            or len(slides) < 2
            or len(slides) > 100
            or payload.get("slide_count") != len(slides)
        ):
            raise Failure("slides_required")
        texts = []
        for i, slide in enumerate(slides, 1):
            if (
                slide.get("index") != i
                or slide.get("parent") != obj.key
                or slide.get("type") != "IMAGE"
                or not trusted(slide.get("text", ""), 10000)
                or TRUNCATED.search(slide["text"])
            ):
                raise Failure("slides_required")
            texts.append(slide["text"])
        result = checked(obj, obj.key, "\n\n".join([payload.get("caption", ""), *texts]).strip(), author)
        result.source.update(method="carousel", slides=len(slides))
        return result
    field = {"instagram": "caption", "facebook": "message", "threads": "text"}[obj.platform]
    return checked(obj, obj.key, payload.get(field, ""), author)


def checked(obj, key, text, author="", title="", *, complete=True, video=False):
    if key != obj.key or (obj.author and author.lstrip("@").lower() != obj.author):
        raise Failure("identity_mismatch")
    if not complete or not trusted(text, 1_000_000) or TRUNCATED.search(text):
        raise Failure("incomplete_post")
    kind = "transcript" if video or obj.kind == "video" else "post"
    return Result(Candidate(kind, trusted(title), text, trusted(author, 300)), "official", {"method": "single-object"})


def structured(page, obj, *, public=False, video_title=""):
    tree = document(page)
    for link in tree.xpath("//meta[@property='og:url']/@content|//link[@rel='canonical']/@href"):
        if not same_object(obj, link):
            raise Failure("identity_mismatch")
    # A player ships localized sign-in labels in scripts even on public videos.
    visible = (
        " ".join(tree.xpath("//body//text()[not(ancestor::script or ancestor::style)]"))
        if video_title else tree.text_content()
    )
    if wall(visible) or tree.xpath("//main//form"):
        raise Failure("wall")
    matches = []
    for raw in tree.xpath("//script[@type='application/ld+json']/text()"):
        try:
            data = decode(raw)
        except ValueError:
            continue
        nodes = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for n in nodes:
            if not isinstance(n, dict) or n.get("@type") not in (
                "VideoObject",
                "SocialMediaPosting",
                "DiscussionForumPosting",
            ):
                continue
            if n.get("url") and same_object(obj, n["url"]):
                matches.append(n)
    if len(matches) > 1:
        raise Failure("multiple_objects")
    if video_title:
        # Require the publisher's explicit transcript field on a single
        # public video matching both the requested ID and the oEmbed title.
        if not matches:
            raise Failure("transcript_required")
        node = matches[0]
        if node["@type"] != "VideoObject" or trusted(node.get("name", "")) != video_title:
            raise Failure("identity_mismatch")
        if node.get("isAccessibleForFree") is not True:
            raise Failure("restricted")
        text = node.get("transcript")
        if not isinstance(text, str) or not text.strip() or text.strip() in (video_title, node.get("description")):
            raise Failure("transcript_required")
        return checked(obj, obj.key, text, title=video_title, video=True)
    if matches:
        node = matches[0]
        if str(node.get("isAccessibleForFree")).casefold() == "false":
            raise Failure("restricted")
        video = node["@type"] == "VideoObject" or obj.kind == "video"
        body = node.get("transcript" if video else "articleBody", "")
        if public and (obj.platform == "instagram" or node.get("video") or node.get("image") or video):
            # A caption cannot attest to the complete album or spoken content.
            body = ""
        if body:
            author = node.get("author", {})
            name = author.get("alternateName") or author.get("name", "")
            return checked(obj, obj.key, body, name, node.get("name", ""), video=video)
    return preview.metadata(tree, obj, same_object) if public else None


PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, LxmlError, RecursionError, OverflowError)


def public_x(client, url, obj):
    # FxEmbed is approved for explicitly pasted public X posts. Never relay a
    # user-supplied URL, a comment target, session data, or a hidden grant.
    parts = urlsplit(url)
    relay = not parts.fragment and not (parse_qs(parts.query, keep_blank_values=True).keys() - {"s", "t", "ref_src"})
    fallback = None
    try:
        fallback = embeds.title_post(preview.oembed(client.public_link(url), obj, same_object))
    except Failure as exc:
        if not relay or client.throttle or exc.code not in {
            "timeout", "dns", "upstream", "transport", "embed_unavailable", "insufficient_evidence",
        }:
            raise
        reason = exc.code
    else:
        reason = ""
        if not relay:
            return fallback
    if not obj.author or not re.fullmatch(r"[1-9][0-9]{1,19}", obj.key):
        raise Failure("unsupported_object")
    try:
        page = client._read("https://api.fxtwitter.com/2/status/" + obj.key)
        result = fx_post(page, obj, public=True)
        if fallback:
            result.source["preview_method"] = "oembed"
        else:
            result.source["preview_reason"] = reason
        return result
    except Failure as exc:
        if not fallback or exc.code in {
            "permission_changed", "identity_mismatch", "restricted", "gone", "auth", "forbidden", "private",
        }:
            raise
        fallback.source["relay_reason"] = exc.code
    except PARSE_ERRORS:
        if not fallback:
            raise
        fallback.source["relay_reason"] = "parse_error"
    return fallback


def public_reddit(client, url, obj):
    result = preview.oembed(client.public_link(url), obj, same_object)
    try:
        return embeds.reddit_post(client.public_widget(url), obj, same_object, result)
    except Failure as exc:
        if exc.code in {"permission_changed", "identity_mismatch", "restricted", "gone", "wall"}:
            raise
        result.source["preview_reason"] = exc.code
    except PARSE_ERRORS:
        result.source["preview_reason"] = "parse_error"
    return result


def public_meta(client, url, obj):
    try:
        page = client.public_link(url)
        result = structured(page, obj, public=True)
    except Failure as exc:
        # Never re-fetch a disallowed post URL. Only the platform's own
        # embed endpoints can provide a separate, object-bound preview.
        if exc.code not in {"robots", "insufficient_evidence"}:
            raise
        result = embeds.meta_post(client.public_widget(url), obj, same_object)
        result.source["preview_reason"] = exc.code
        return result
    if not result:
        raise Failure("insufficient_evidence")
    if result.candidate.level == 3:
        result.origin = "publisher"
        result.source.update(method="structured")
    return embeds.title_post(result)


def youtube_text(client, url, obj, result):
    watch = client.public_player(url)
    title = result.candidate.title
    try:
        transcript = structured(watch, obj, video_title=title)
    except Failure as exc:
        if exc.code != "transcript_required":
            raise
        details, tracks = captions.player(document(watch), obj, title)
        description = details.get("shortDescription", "").strip()
        if description != title and trusted(description, 12_000):
            result.candidate = replace(result.candidate, kind="description", body=description)
            result.source.update(method="player-description", preview_method="oembed", video_id=obj.key)
        text, evidence = captions.public_track(client, obj, title, details, tracks, result.source)
        if " ".join(text.split()) in (" ".join(description.split()), " ".join(title.split())):
            raise Failure("transcript_required") from exc
        transcript = checked(obj, obj.key, text, title=title, video=True)
        result.source.update(evidence)
        method = "public-captions"
    else:
        method = "structured"
    if transcript:
        result.candidate = replace(transcript.candidate, author=result.candidate.author)
        result.source.update(method=method, video_id=obj.key, preview_method="oembed")


def public_cover(client, result, obj, render):
    from . import browser

    hint = result.candidate.cover_candidate
    if hint:
        try:
            if obj.platform == "youtube":
                result.cover = browser.choose(client, hint)
                result.source["cover_method"] = "oembed-thumbnail"
            else:
                image = embeds.image_url(hint, obj.platform)
                result.cover = browser.decode_cover(client._read(image))
                result.source["cover_method"] = "post-media"
            result.cover_kind = "og"
        except Failure as exc:
            if exc.code == "permission_changed":
                raise
            result.source["cover_reason"] = exc.code
        except (OSError, ValueError, SyntaxError, EOFError, browser.Image.DecompressionBombError):
            result.source["cover_reason"] = "bad_image"
    if not result.cover and obj.platform != "youtube" and result.candidate.title:
        try:
            result.cover = embeds.text_cover(obj, result.candidate, render)
            if result.cover:
                result.cover_kind = "screenshot"
                result.source["cover_method"] = "text-card"
        except Failure as exc:
            result.source["cover_reason"] = exc.code


def public_preview_result(client, url, obj, render):
    if obj.platform == "x":
        result = public_x(client, url, obj)
    elif obj.platform == "reddit":
        result = public_reddit(client, url, obj)
    elif obj.platform == "youtube":
        result = preview.oembed(client.public_link(url), obj, same_object)
    else:
        result = public_meta(client, url, obj)
    public_cover(client, result, obj, render)
    if obj.platform == "youtube" and not client.throttle:
        try:
            youtube_text(client, url, obj, result)
        except Failure as exc:
            if exc.code == "permission_changed":
                raise
            result.source["transcript_reason"] = exc.code
        except PARSE_ERRORS:
            result.source["transcript_reason"] = "parse_error"
    return result


def social(client, url, obj, approval, render):
    if approval.get("allow") is not True:
        raise Failure("approval_required")
    if "official" in approval:
        try:
            payload = approval["official"]
            if obj.kind == "share":
                resolved = target(payload.get("permalink_url", ""))
                if (
                    payload.get("share_url") != url
                    or resolved.platform != "facebook"
                    or resolved.kind == "share"
                    or obj.key.startswith(("/share/r/", "/share/v/"))
                    and resolved.kind != "video"
                ):
                    raise Failure("identity_mismatch")
                result = official(resolved, payload)
                result.source.update(object_id=resolved.key, via_share=True)
                return result
            return official(obj, payload)
        except Failure as exc:
            if exc.code != "incomplete_post":
                raise
    if obj.platform == "reddit":
        raise Failure("approved_oauth_required")
    if approval.get("publisher") is True:
        final, page = client.follow(url, obj)
        obj = target(final)
        if obj.kind == "share":
            raise Failure("unresolved_share")
        result = structured(page, obj)
        if result:
            result.source.update(method="structured", object_id=obj.key)
            result.origin = "publisher"
        elif approval.get("render") is True:
            page, _ = render(final, page, dynamic=True)
            result = structured(page, obj)
            if result:
                result.source.update(method="browser", object_id=obj.key)
                result.origin = "publisher"
        if result:
            if approval.get("render") is True and approval.get("cover") is True:
                try:
                    _, result.cover = render(final, page, dynamic=False)
                    result.cover_kind = "screenshot" if result.cover else ""
                except Failure as exc:
                    result.source["cover_reason"] = exc.code
            return result
    if obj.platform == "x":
        return fxembed(client, obj, url, approval)
    raise Failure("transcript_required" if obj.kind == "video" else "incomplete_post")


def public_page(client, url):
    """Resume either the original response chain or its selected feed entry."""
    saved = getattr(client, "resume", {}).get("entry")
    if saved:
        entry = Result(Candidate(**saved["candidate"]), source=saved["source"])
    else:
        start, fragment = urldefrag(url)
        final, page = client.follow(start, None)
        if page.mime not in XML:
            return final, page, None
        entry = publisher.feed(page, final + ("#" + fragment if fragment else ""))
        if entry.source.get("method") != "feed_excerpt":
            return final, page, entry
    # Only an explicit, unique entry may open its verified publisher link.
    link = net.initial_https(urldefrag(entry.source["link"]).url)
    try:
        final, page = client.follow(link, None)
    except Failure:
        if getattr(client, "pending", None):
            client.pending["entry"] = dict(candidate=vars(entry.candidate), source=entry.source)
        raise
    # Selectors remain exact. Only the verified outgoing article link may
    # shed known share fields on its way to the publisher's HTTPS page.
    permalink = getattr(client, "wordpress_permalink", "")
    matches = same_article(permalink, final) if permalink else matches_metadata(final, link)
    if not matches or urlsplit(final).scheme != "https" or page.mime in XML:
        raise Failure("identity_mismatch")
    return final, page, entry


def acquire(client, url, approval, *, video=False, render=None, public_preview=False):
    from . import browser

    render = render or browser.render
    obj = target(url)
    if obj.platform != "web":
        if public_preview and not approval:
            return public_preview_result(client, url, obj, render)
        return social(client, url, obj, approval, render)
    final, page, entry = public_page(client, obj.key)
    if page.mime in XML:
        return entry
    # A root permalink may omit incoming share fields only for the same
    # WordPress post. Feed entry links were checked strictly in public_page.
    if entry is None:
        if urlsplit(final).path in ("", "/"):
            if not matches_metadata(final, obj.key):
                raise Failure("identity_mismatch")
        elif wordpress_post(urlsplit(obj.key)) and not getattr(client, "wordpress_permalink", ""):
            raise Failure("identity_mismatch")
    entry_title = entry.candidate.title if entry and getattr(client, "wordpress_permalink", "") else ""
    channel_title = entry.source.pop("channel_title", "") if entry else ""
    try:
        result = publisher.article(page, final, video=video, entry_title=entry_title, channel_title=channel_title)
    except Failure as exc:
        if exc.code != "insufficient_evidence":
            raise
        result = None
    tree = document(page, public_article=True, url=final)
    if (not result or result.candidate.reason in ("no_article_region", "no_prose", "no_excerpt")) and (
        tree.xpath("//script") and not tree.xpath("//article//p|//main//p") and not video
    ):
        scripts = browser.assets(tree, final, client)
        try:
            page, _ = render(final, page, dynamic=True, scripts=scripts)
        except Failure as exc:
            if exc.code != "browser_unavailable" or not result or result.candidate.level not in (1, 2):
                raise
            # Only a screened static preview survives. Feed/title checks still apply below.
        else:
            result = publisher.article(page, final, entry_title=entry_title, channel_title=channel_title)
            result.source["method"] = "browser"
            tree = document(page, public_article=True, url=final)
    if not result:
        raise Failure("insufficient_evidence")
    if entry:
        # A feed title naming only the publisher cannot bind a WordPress slug,
        # even when the primary reader found a full-length article.
        if entry_title:
            sites = site_labels(tree) | {channel_title.casefold()}
            if entry_title.casefold() in sites:
                return entry
            if result.candidate.title and not matches_entry_title(entry_title, result.candidate.title, sites=sites):
                raise Failure("identity_mismatch")
            # The primary reader can return the decorated document title.
            # Keep the same verified headline as the short-story reader.
            if entry_title.casefold() in heading_variants(result.candidate.title, for_entry=True, sites=sites)[1:]:
                result.candidate = replace(result.candidate, title=entry_title)
        if result.candidate.level < 3:
            return entry
        result.source.update(entry_id=entry.source["entry_id"], link=entry.source["link"], via_feed=True)
    if result.candidate.level == 3:
        hint = result.candidate.cover_candidate or publisher.image_hint(tree, final)
        try:
            if hint:
                cover = browser.choose(client, hint)
                if getattr(client, "duplicate", None) and client.duplicate(digest(cover)):
                    raise Failure("duplicate_image")
                result.cover = cover
                result.cover_kind = "og"
        except (Failure, OSError, ValueError) as exc:
            result.source["og_rejected"] = True
            result.source["og_reason"] = exc.code if isinstance(exc, Failure) else "bad_image"
        if not result.cover:
            try:
                _, result.cover = render(final, page, dynamic=False)
                result.cover_kind = "screenshot" if result.cover else ""
            except Failure as exc:
                result.source["cover_reason"] = exc.code
    return result
