"""Anonymous single-link previews for explicit CLI pastes. Never execute embed HTML."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

from keepcore.db import decode
from .net import Failure, canonical

SOURCE = "cli-public"


def watch_url(obj):
    return "https://www.youtube.com/watch?v=" + obj.key


def endpoint(raw, obj):
    """Only first-party hosts. Rebuild the object URL without private/share parameters."""
    parts = urlsplit(canonical(raw))
    key = obj.key
    query = parse_qs(parts.query, keep_blank_values=True)
    if any(k.casefold() in {"comment_id", "reply_comment_id", "lc", "img_index"} for k in query):
        raise Failure("unsupported_object")
    if obj.platform == "youtube":
        if "v" in query and query["v"] != [key]:
            raise Failure("unsupported_object")
        return "https://www.youtube.com/oembed?" + urlencode({"url": watch_url(obj), "format": "json"})
    if obj.platform == "x" and obj.author:
        link = f"https://twitter.com/{obj.author}/status/{key}"
        return "https://publish.x.com/oembed?" + urlencode({"url": link, "omit_script": "true", "hide_thread": "true"})
    if obj.platform == "reddit" and obj.kind == "post":
        if parts.hostname in {"redd.it", "www.redd.it"}:
            link = "https://www.reddit.com/comments/" + key + "/"
        elif re.fullmatch(r"/(?:r/\w+/)?comments/[a-z0-9]+(?:/[\w-]*)?/?", parts.path, re.ASCII):
            link = "https://www.reddit.com" + parts.path.rstrip("/") + "/"
        else:
            raise Failure("approval_required")
        return "https://www.reddit.com/oembed?" + urlencode({"url": link, "format": "json"})
    if obj.platform == "threads":
        return f"https://www.threads.com/@{obj.author}/post/{key}"
    if obj.platform == "instagram":
        return "https://www.instagram.com" + parts.path.rstrip("/") + "/"
    if obj.platform == "facebook" and obj.kind != "share":
        if parts.path.rstrip("/") == "/watch":
            return "https://www.facebook.com/watch/?v=" + key
        if re.fullmatch(r"/(?:[\w-][\w.-]*/)?(?:posts|reels?|videos)/[\w-]+/?", parts.path, re.ASCII):
            return "https://www.facebook.com" + parts.path.rstrip("/")
    raise Failure("approval_required")


def oembed(page, obj, same_object):
    from lxml import html

    from .parse import Candidate, trusted
    from .publisher import Result

    if page.mime not in {"application/json", "application/json+oembed"}:
        raise Failure("unsupported_type")
    data = decode(page.data)
    if isinstance(data, dict) and (data.get("error") or data.get("errors")):
        raise Failure("restricted")
    if not isinstance(data, dict) or not isinstance(data.get("html"), str):
        raise Failure("embed_unavailable")
    if data.get("url") and not same_object(obj, data["url"]):
        raise Failure("identity_mismatch")
    tree = html.fragment_fromstring(data["html"], create_parent=True, parser=html.HTMLParser(no_network=True))
    author = trusted(data.get("author_name") or "", 300)
    source = {"method": "oembed"}
    if obj.platform == "youtube":
        title = trusted(data.get("title") or "")
        frames = tree.xpath(".//iframe")
        thumbnail = f"https://i.ytimg.com/vi/{obj.key}/hqdefault.jpg"
        if (
            data.get("type") != "video"
            or data.get("provider_name") != "YouTube"
            or len(frames) != 1
            or frames[0].get("src", "").partition("?")[0] != "https://www.youtube.com/embed/" + obj.key
            or data.get("thumbnail_url", thumbnail) != thumbnail
        ):
            raise Failure("identity_mismatch")
        if not title:
            raise Failure("insufficient_evidence")
        return Result(
            Candidate("metadata", title, author=author, reason="transcript_required",
                      cover_candidate=thumbnail if data.get("thumbnail_url") else None),
            source=source,
        )

    quotes = tree.xpath(".//blockquote")
    if len(quotes) != 1 or data.get("type") != "rich":
        raise Failure("identity_mismatch")
    quote = quotes[0]
    links = quote.xpath("./a[@href]")
    if obj.platform == "reddit":
        if not links or "reddit-embed-bq" not in quote.classes or not same_object(obj, links[0].get("href")):
            raise Failure("identity_mismatch")
        title = trusted(links[0].text_content())
        if not title or title.casefold() in {"[deleted]", "[removed]"} or author.casefold() == "[deleted]":
            raise Failure("gone")
        return Result(Candidate("metadata", title, author=author, reason="approved_oauth_required"), source=source)

    # An embedded quote can be truncated or omit the media. It is a preview only.
    paragraphs = quote.xpath("./p")
    if (
        obj.platform != "x"
        or "twitter-tweet" not in quote.classes
        or len(links) != 1
        or not same_object(obj, links[0].get("href"))
        or len(paragraphs) != 1
        or paragraphs[0].xpath(".//script|.//style|.//form")
    ):
        raise Failure("identity_mismatch")
    for media in paragraphs[0].xpath("./a[starts-with(text(),'pic.twitter.com/')]"):
        media.drop_tree()
    body = trusted(paragraphs[0].text_content(), 1000)
    if not body:
        raise Failure("insufficient_evidence")
    return Result(Candidate("excerpt", body=body, author=author, reason="embed_excerpt"), source=source)


def metadata(tree, obj, same_object):
    """Page metadata must identify this post, even for an author-qualified URL."""
    from .parse import Candidate, og_urls, trusted, wall
    from .publisher import Result

    links = og_urls(tree) + tree.xpath("//link[@rel='canonical']/@href")
    if not links or not all(same_object(obj, link) for link in links):
        raise Failure("identity_mismatch")
    titles = tree.xpath("//head/meta[@property='og:title']/@content")
    descriptions = tree.xpath("//head/meta[@property='og:description']/@content")
    if any(wall(value) for value in titles + descriptions):
        raise Failure("wall")
    title = trusted(titles[0]) if len(titles) == 1 else ""
    text = trusted(descriptions[0], 2000) if len(descriptions) == 1 else ""
    if text == title:
        text = ""
    if not title and not text:
        raise Failure("insufficient_evidence")
    reason = "transcript_required" if obj.kind == "video" else "public_preview_only"
    return Result(
        Candidate("caption" if text else "metadata", title, text, reason=reason),
        source={"method": "open-graph"},
    )
