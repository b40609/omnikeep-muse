"""Parse the focal post in a public widget. Never load its scripts, frames or links."""

import re
from dataclasses import replace
from html import escape
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from lxml import html

from keepcore.db import decode
from . import net
from .net import Failure, Page, canonical
from .parse import Candidate, drop_hidden, flat, trusted, wall
from .publisher import Result, document


def transient_response(response, headers, end):
    # Never cache the response, replay a session or persist an embed document.
    # Explicit content restrictions still apply to every derived field.
    if re.search(r"\b(?:noarchive|nosnippet|none)\b", response.headers.get("X-Robots-Tag", ""), re.I):
        raise Failure("no_store", response.status)
    return net._response(response, headers, end, storable=False)


def meta_urls(link, obj):
    # link has already been rebuilt by preview.endpoint, with share parameters removed.
    if obj.platform == "facebook":
        video = obj.kind == "video"
        api = "https://graph.facebook.com/v27.0/oembed_" + ("video" if video else "post")
        widget = "https://www.facebook.com/plugins/" + ("video" if video else "post") + ".php?"
        widget += urlencode({"href": link, "show_text": "true", "width": 500})
    elif obj.platform == "instagram":
        api = "https://graph.facebook.com/v27.0/instagram_oembed"
        widget = link + "embed/captioned/"
    elif obj.platform == "threads":
        api = "https://graph.threads.net/v1.0/oembed"
        widget = link + "/embed"
    else:
        raise Failure("unsupported_object")
    return api + "?" + urlencode({"url": link, "omitscript": "true"}), widget


def reddit_url(endpoint):
    link = parse_qs(urlsplit(endpoint).query)["url"][0]
    return "https://embed.reddit.com" + urlsplit(link).path


def single(nodes):
    if len(nodes) != 1:
        raise Failure("multiple_objects" if nodes else "embed_unavailable")
    return nodes[0]


def check_meta(page, obj, same_object):
    """The Graph response is an embed declaration, never a post or caption."""
    if page.mime not in {"application/json", "text/javascript", "application/json+oembed"}:
        raise Failure("unsupported_type")
    data = decode(page.data)
    if not isinstance(data, dict) or data.get("error"):
        raise Failure("restricted")
    attr, markup = {
        "instagram": ("data-instgrm-permalink", "instagram-media"),
        "facebook": ("data-href", "fb-video" if obj.kind == "video" else "fb-post"),
        "threads": ("data-text-post-permalink", "text-post-media"),
    }[obj.platform]
    if (
        data.get("provider_name", "").casefold() != obj.platform
        or data.get("type") != "rich"
        or not isinstance(data.get("html"), str)
    ):
        raise Failure("embed_unavailable")
    root = html.fragment_fromstring(data["html"], create_parent=True, parser=html.HTMLParser(no_network=True))
    node = single(root.xpath(f".//*[@{attr}]"))
    link = node.get(attr)
    if markup not in node.classes or (data.get("url") and not same_object(obj, data["url"])):
        raise Failure("identity_mismatch")
    base = canonical(link).partition("?")[0].rstrip("/")
    if obj.platform == "threads" and base in {f"https://www.threads.{t}/t/{obj.key}" for t in ("com", "net")}:
        # The short form identifies only the key. Check the author on the widget as well.
        return
    if not same_object(obj, link):
        raise Failure("identity_mismatch")


def widget_tree(page, obj, same_object):
    tree = document(page)
    for link in tree.xpath("//link[@rel='canonical']/@href|//meta[@property='og:url']/@content"):
        if not same_object(obj, link):
            raise Failure("identity_mismatch")
    for node in tree.xpath("//style|//script|//form|//iframe|//svg|//button"):
        node.drop_tree()
    drop_hidden(tree)
    return tree


def prose(node):
    for br in node.xpath(".//br"):
        br.tail = "\n" + (br.tail or "")
    for p in node.xpath(".//p|.//li"):
        p.tail = "\n" + (p.tail or "")
    raw = "\n".join(flat(line) for line in node.text_content().splitlines() if flat(line))
    if raw.casefold() in {"[deleted]", "[removed]", "[unavailable]"}:
        raise Failure("gone")
    if not trusted(raw, 100_000) or len(raw) > 100_000 or wall(raw):
        raise Failure("insufficient_evidence")
    return raw


def headline(body):
    """Use an actual opening line or sentence for an untitled post."""
    line = body.strip().splitlines()[0]
    text = re.split(r"(?<=[.!?])\s|(?<=[。！？])", line, maxsplit=1)[0].strip()
    if len(text) > 88:
        prefix = text[:87].rsplit(" ", 1)[0]
        text = (prefix if len(prefix) >= 45 else text[:87]) + "…"
    return trusted(text) or trusted(flat(body)[:88])


def title_post(result):
    if result.candidate.body and not result.candidate.title:
        result.candidate = replace(result.candidate, title=headline(result.candidate.body))
        result.source["title_method"] = "opening-text"
    return result


def meta_post(page, obj, same_object):
    tree = widget_tree(page, obj, same_object)
    author = ""
    if obj.platform == "facebook":
        root = single(tree.find_class("userContentWrapper"))
        link = single(root.xpath('.//a[@href][.//span[@class="timestampContent"]]/@href'))
        link = urljoin("https://www.facebook.com/", link)
        body = single(root.xpath('.//*[@data-testid="post_message"]'))
        for cls in ("text_exposed_hide", "text_exposed_link"):
            for n in body.find_class(cls):
                n.drop_tree()
        images = root.xpath('.//img[contains(concat(" ",@class," ")," scaledImageFitWidth ")]/@src')
    elif obj.platform == "instagram":
        root = single(tree.find_class("Embed"))
        link = root.get("data-permalink", "")
        body = single(root.find_class("Caption"))
        user = single(body.find_class("CaptionUsername"))
        author = trusted(user.text_content(), 300)
        user.drop_tree()
        for n in body.find_class("CaptionComments"):
            n.drop_tree()
        images = root.xpath('.//img[@class="EmbeddedMediaImage"]/@src')
    else:
        root = single(tree.find_class("Embed"))
        link = single(single(root.find_class("LinkContainer")).xpath(".//a/@href"))
        body = single(root.find_class("BodyTextContainer"))
        author = obj.author
        images = root.xpath('.//*[@class="SingleInnerMediaContainer"]//img/@src')
    if not same_object(obj, link):
        raise Failure("identity_mismatch")
    reason = "transcript_required" if obj.kind == "video" else "embed_excerpt"
    candidate = Candidate(
        "caption", body=prose(body), author=author, reason=reason,
        cover_candidate=images[0] if images else None,
    )
    return title_post(Result(candidate, source={"method": "public-embed", "preview_method": "oembed"}))


def reddit_post(page, obj, same_object, result):
    tree = widget_tree(page, obj, same_object)
    root = single(tree.xpath('//*[@id=$id]', id=f"t3_{obj.key}-embed-wrapper"))
    anchor = single(root.xpath('.//a[@id="embed-title"]'))
    title = trusted(anchor.text_content())
    if not same_object(obj, anchor.get("href", "")) or title != result.candidate.title:
        raise Failure("identity_mismatch")
    body = single(root.xpath('.//*[@id=$id]', id=f"t3_{obj.key}-post-rtjson-content"))
    result.candidate = replace(result.candidate, kind="excerpt", body=prose(body), reason="embed_excerpt")
    result.source.update(method="public-embed", preview_method="oembed")
    return result


def image_url(raw, platform):
    """Only media from the matching widget, never profiles, tracking pixels or outbound cards."""
    parts = urlsplit(canonical(raw))
    if parts.scheme != "https" or parts.port or parts.fragment or ".." in parts.path or "%" in parts.path:
        raise Failure("bad_image")
    if platform == "x":
        if parts.netloc == "pbs.twimg.com" and re.fullmatch(
            r"/(?:media|(?:amplify_video_thumb|ext_tw_video_thumb|tweet_video_thumb))"
            r"/[\w/-]+\.(?:jpg|png|webp)", parts.path, re.ASCII
        ) and parts.query in {"", "name=orig", "name=large", "name=medium", "name=small"}:
            return parts._replace(query="").geturl()
    elif platform in {"instagram", "threads", "facebook"}:
        if (
            re.fullmatch(r"(?:[\w-]+\.)+(?:fbcdn\.net|cdninstagram\.com)", parts.netloc, re.ASCII)
            and re.fullmatch(r"/v/[\w./-]+\.(?:jpg|jpeg|png|webp)", parts.path, re.ASCII)
        ):
            return parts.geturl()
    raise Failure("bad_image")


def text_cover(obj, candidate, render):
    """An offline screenshot of escaped focal text, distinct from a publisher photo."""
    name = {"facebook": "Facebook", "instagram": "Instagram", "threads": "Threads", "reddit": "Reddit", "x": "X"}
    byline = name[obj.platform] + ("  /  " + candidate.author[:42] if candidate.author else "")
    text = candidate.body.removeprefix(candidate.title)
    if candidate.title.endswith("…") and text.startswith(candidate.title[:-1]):
        text = "…" + text[len(candidate.title) - 1:]
    markup = f"""<!doctype html><meta charset="utf-8"><style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f7f4eb;color:#172d33;font-family:sans-serif}}
    article{{border-left:16px solid #24796a;padding:58px 68px;height:600px;overflow:hidden;overflow-wrap:anywhere}}
    header{{font-size:24px;color:#236455;font-weight:bold}}h1{{font-size:44px;line-height:1.21;margin:36px 0 24px}}
    p{{font-size:29px;line-height:1.45;margin:0;color:#30474c}}p,h1{{display:-webkit-box;-webkit-box-orient:vertical;
    -webkit-line-clamp:4;overflow:hidden}}</style><article><header dir="auto">{escape(byline)}</header>
    <h1 dir="auto">{escape(candidate.title)}</h1><p dir="auto">{escape(text.strip()[:420])}</p></article>"""
    _, jpeg = render("https://preview.invalid/", Page(200, "text/html", markup.encode()), dynamic=False)
    return jpeg
