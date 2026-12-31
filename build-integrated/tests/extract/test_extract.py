"""No live network. All fixtures are synthetic, including the optional keepcore test."""

import gzip
import importlib
import io
import json
import socket
import tempfile
import zlib
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import brotli
import pytest

from keep_extract import __main__ as cli
from keep_extract import net, store
from keep_extract.net import Failure, Page
from keep_extract.parse import parse
from keep_extract.store import connect, detail, enrich, provide, save

URL = "https://news.example/A"
FEED = "https://news.example/feed"
P1 = "河岸居民從去年起每週記錄水位與溫度，並比較降雨前後的差異。研究小組在每個觀測點設置了相同的標尺。" * 3
P2 = "冬季樣本反映上游與下游有不同的變化。為了釐清原因，志工將在春季使用相同方法重測，並公開採樣時間與測量條件。" * 3
META = '<meta property="og:image" content="https://elsewhere.example/default-logo.png"><meta name="author" content="研究組">'
PROSE = f"<article><h1>河岸觀測報告</h1><p>{P1}</p><p>{P2}</p></article>"
ITEM = f"<item><link>{URL}</link><guid>Story-A</guid><title>河口巡查</title><description><![CDATA[<p>{P1}</p>]]></description></item>"


def page(body=PROSE, head=META):
    return Page(200, "text/html", f"<html><head>{head}</head><body>{body}</body></html>".encode())


def rss(items=ITEM):
    return Page(
        200,
        "application/rss+xml",
        f"<rss><channel><title>區域報導</title>{items}</channel></rss>".encode(),
        '"v1"',
        "Sun, 01 Mar 2026 00:00:00 GMT",
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("unexpected network")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket, "socket", unexpected)


@pytest.fixture
def db():
    with closing(connect(memory=True)) as db:
        yield db


def test_commit_before_fault_and_reopen(monkeypatch):
    with tempfile.TemporaryDirectory(dir=store.HOME) as temp:
        monkeypatch.setattr(store, "HOME", Path(temp))
        with closing(connect()) as db:
            item = save(db, url="https://News.example/A?Case=B#C", title="人工", note="私人筆記")

            def interrupt(*args):
                with closing(connect()) as reader:
                    assert detail(reader, item)["level"] == "L0"
                raise KeyboardInterrupt()

            with patch.object(store, "fetch", interrupt), pytest.raises(KeyboardInterrupt):
                enrich(db, item, rights="full")
        with closing(connect()) as reopened:
            record = detail(reopened, item)
            assert record["url"] == "https://News.example/A?Case=B#C"
            assert record["canonical_url"] == "https://news.example/A?Case=B#C"
            assert record["note"] == "私人筆記" and record["title"] == "人工"
            assert record["document"] is None and record["cover"] is None


def test_offline_notes_and_permission(db):
    assert enrich(db, save(db, note="短"), rights="full")["outcome"] == "no_url"
    assert enrich(db, save(db, url=URL))["outcome"] == "scope_required"
    with pytest.raises(Failure):
        save(db)
    with pytest.raises(Failure):
        save(db, url="https://name@news.example/a")


def test_cli_persistence_and_minimal_output(monkeypatch, capsys):
    def submit(op, **kwargs):
        raw = json.dumps(dict(op=op, **kwargs)).encode()
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
        status = cli.main()
        result = json.loads(capsys.readouterr().out)
        assert status == int("error" in result)
        return result

    with tempfile.TemporaryDirectory(dir=store.HOME) as temp:
        monkeypatch.setattr(store, "HOME", Path(temp))
        receipt = submit("save", url=URL, note="短筆記")
        assert "note" not in receipt and "url" not in receipt
        item = receipt["item_id"]
        assert submit("enrich", item=item)["outcome"] == "scope_required"
        assert submit("provide", item=item, kind="selection", body=P1)["level"] == "L2"
        assert submit("detail", item=item)["note"] == "短筆記"
        assert submit("save", note=["invalid"])["error"] == "invalid_request"
        assert submit("save", url=URL, cookies="")["error"] == "invalid_request"


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (page(PROSE, '<meta name="robots" content="noarchive">'), "no_store"),
        (page(PROSE, '<script type="application/ld+json">{"isAccessibleForFree":false}</script>'), "restricted"),
        (page(PROSE, '<meta name="description" content="Subscribe to read more">'), "wall"),
        (Page(200, "text/xml", b"<oembed><title>Video</title></oembed>"), "embed_only"),
        (
            Page(
                200,
                "application/atom+xml",
                b'<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://other.example/"><entry><title>Different</title><link href="/A"/></entry></feed>',
            ),
            "feed_miss",
        ),
    ],
)
def test_restricted_and_mismatched(response, code):
    with pytest.raises(Failure, match=code):
        parse(response, FEED if "xml" in response.mime else URL, URL, "full")


@pytest.mark.parametrize(
    "host",
    [
        "m.facebook.com",
        "instagram.com.",
        "WWW.X.COM",
        "youtu.be",
        "youtube.com",
        "reddit.com",
        "threads.net",
        "tiktok.com",
        "fxtwitter.com",
        "rsshub.app",
    ],
)
def test_no_social_or_relay(db, host):
    item = save(db, url=f"https://{host}/A")
    assert enrich(db, item, rights="full", feed_url=FEED)["outcome"] == "link_only"
    assert detail(db, item)["level"] == "L0"


def test_manual_video_rights(db):
    item = save(db, url="https://youtu.be/Abc", kind="video")
    assert provide(db, item, kind="description", body=P1)["level"] == "L2"
    with pytest.raises(Failure):
        provide(db, item, kind="document", body=P1)
    assert provide(db, item, kind="transcript", body=P2)["level"] == "L3"
    assert detail(db, item)["document"]["origin"] == "user"


def test_native_first_exact_match_and_conditional(db):
    item = save(db, url=URL)
    first = rss(ITEM.replace("/A", "/a") + ITEM)
    with patch.object(store, "fetch", side_effect=[first, Page(304), first]) as request:
        assert enrich(db, item, feed_url=FEED, rights="full")["level"] == "L2"
        request.assert_called_once_with(FEED, "", "")
        assert enrich(db, item, feed_url=FEED, rights="full")["outcome"] == "not_modified"
        request.assert_called_with(FEED, first.etag, first.modified)
        assert enrich(db, item, feed_url=FEED, rights="full")["outcome"] == "unchanged"
    record = detail(db, item)
    assert record["entry_id"] == "Story-A" and record["content_rev"] == 2
    assert record["document"]["body"] == P1 and record["source"] == FEED
    assert parse(first, FEED, FEED, "full").level == 1


def test_feed_target_percent_encoding_never_loses_distinct_links():
    target = URL + "/台灣%2F分類"
    encoded = URL + "/%e5%8f%b0%E7%81%A3%2f分類"
    raw = ITEM.replace(URL, target)
    wire = ITEM.replace(URL, encoded)
    assert parse(rss(wire), FEED, target, "full").entry_id == "Story-A"
    with pytest.raises(Failure, match="ambiguous_entry"):
        parse(rss(raw + wire), FEED, target, "full")
    with pytest.raises(Failure, match="feed_miss"):
        parse(rss(wire), FEED, target.replace("%2F", "/"), "full")


def test_atom():
    xml = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>id-7</id><title>河口巡查</title>
    <link rel="self" href="/other"/><link href="/A"/><author><name>區域小組</name></author>
    <updated>2026-02-01</updated><content>{P1}</content></entry></feed>"""
    result = parse(Page(200, "application/atom+xml", xml.encode()), FEED, URL, "full")
    assert (result.level, result.entry_id, result.author, result.published) == (2, "id-7", "區域小組", "2026-02-01")


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (rss(""), "empty_feed"),
        (rss(ITEM * 2), "ambiguous_entry"),
        (rss(ITEM.replace("/A", "/a")), "feed_miss"),
        (page(), "invalid_feed"),
        (Page(200, "application/xml", b"<rss>"), "invalid_feed"),
        (Page(200, "text/xml", b"<!DOCTYPE rss><rss/>"), "invalid_feed"),
        (Page(200, "text/xml", b""), "empty_response"),
        (Page(304), "unexpected_304"),
    ],
)
def test_feed_failure_no_fan_out(db, response, reason):
    item = save(db, url=URL)
    with patch.object(store, "fetch", return_value=response) as request:
        result = enrich(db, item, feed_url=FEED, rights="excerpt")
        request.assert_called_once_with(FEED, "", "")
    assert result["outcome"] == reason and result["level"] == "L0"


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (page(PROSE, "<title>Log in to continue</title>"), "wall"),
        (page(PROSE + "<input type=password>"), "wall"),
        (page(PROSE.replace(P2, "訂閱以繼續閱讀" + P2)), "wall"),
        (page("<h1>— Instagram |</h1>"), "insufficient_evidence"),
        (page("<h1>1.2萬則留言</h1>"), "insufficient_evidence"),
        (
            page("<h1>Facebook</h1>", '<meta name="description" content="2,100 comments and 600,000 views">'),
            "insufficient_evidence",
        ),
        (page(PROSE * 2), "multiple_articles"),
        (page(PROSE, '<link rel="canonical" href="/B">'), "identity_mismatch"),
        (Page(200, "image/png", b"png"), "unsupported_type"),
        (Page(200, "text/html", b"\xff"), "encoding"),
    ],
)
def test_not_success_on_bad_page(db, response, reason):
    item = save(db, url=URL)
    with patch.object(store, "fetch", return_value=response):
        report = enrich(db, item, rights="full")
    assert report["outcome"] == reason and report["level"] == "L0" and report["cover"] is None


def test_quality_and_media_scope():
    full = parse(page(), URL, URL, "full")
    assert full.level == 3 and P1 in full.body and P2 in full.body
    assert full.author == "研究組"
    assert parse(page(), URL, URL, "metadata").level == 1
    assert parse(page(), URL, URL, "excerpt").level == 2
    assert (
        parse(
            page(PROSE.replace("</article>", "<table><tr><td>23</td></tr></table></article>")), URL, URL, "full"
        ).level
        == 2
    )
    with patch("keep_extract.parse.extract", return_value=P1 * 3):
        assert parse(page(), URL, URL, "full").level == 2
    desc = page(PROSE, f'<meta property="og:type" content="video.movie"><meta name="description" content="{P1}">')
    assert parse(desc, URL, URL, "full").kind == "description"
    assert parse(page(), URL, URL, "full", video=True).level == 1


def test_versions_failure_manual_and_stale(db):
    item = save(db, url=URL, title="我的標題")
    with patch.object(store, "fetch", side_effect=[page(), page(), Failure("timeout"), page()]):
        assert enrich(db, item, rights="full")["level"] == "L3"
        assert enrich(db, item, rights="full")["outcome"] == "unchanged"
        result = enrich(db, item, rights="full")
        assert result["retryable"] and result["level"] == "L3"
        assert enrich(db, item, rights="metadata")["outcome"] == "weaker_evidence"
    assert detail(db, item)["content_rev"] == 2

    def race(*args):
        provide(db, item, kind="document", body=P1)
        return page()

    with patch.object(store, "fetch", side_effect=race):
        assert enrich(db, item, rights="full")["outcome"] == "stale"
    with patch.object(store, "fetch", return_value=page()):
        assert enrich(db, item, rights="full")["outcome"] == "user_priority"
    record = detail(db, item)
    assert record["document"]["body"] == P1 and record["title"] == "我的標題"
    assert record["content_rev"] == 3 and record["cover"] is None


def test_route_limits(db):
    item = save(db, url=URL)
    assert enrich(db, item, rights="full", feed_url="https://other.example/feed")["outcome"] == "cross_origin"
    for url, code in (
        ("http://news.example/A", "network_policy"),
        (URL + ":8443/oembed", "embed_only"),
        ("https://news.example:8443/article", "network_policy"),
    ):
        assert enrich(db, save(db, url=url), rights="full")["outcome"] == code
    with (
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("1.1.1.1", 443)), (2, 1, 6, "", ("127.0.0.1", 443))]),
        pytest.raises(Failure, match="network_policy"),
    ):
        net.fetch(URL)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (301, "redirect"),
        (401, "auth"),
        (403, "forbidden"),
        (404, "gone"),
        (429, "rate_limited"),
        (503, "upstream"),
        (206, "truncated"),
        (200, "too_large"),
    ],
)
def test_transport(status, code):
    with (
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("1.1.1.1", 443))]),
        patch.object(net.urllib3, "HTTPSConnectionPool") as pool,
    ):
        call = pool.return_value.__enter__.return_value.urlopen
        reply = call.return_value.__enter__.return_value
        reply.status = status
        reply.headers = {}
        reply.length_remaining = net.LIMIT + 1
        with pytest.raises(Failure, match=code):
            net.fetch(URL + "#private")
        assert call.call_args.args == ("GET", "/A")
        options = call.call_args.kwargs
        assert not options["redirect"] and not options["retries"]
        assert set(options["headers"]) == {"Host", "User-Agent", "Accept-Encoding"}
        assert pool.call_args.args[0] == "1.1.1.1" and pool.call_args.kwargs["server_hostname"] == "news.example"


IP6 = "2606:4700:4700::1111"
IP4 = "1.1.1.1"


@pytest.fixture
def dual_stack():
    addresses = [(socket.AF_INET6, 1, 6, "", (IP6, 443, 0, 0)), (socket.AF_INET, 1, 6, "", (IP4, 443))]
    with (
        patch("socket.getaddrinfo", return_value=addresses) as dns,
        patch.object(net.urllib3, "HTTPSConnectionPool") as pool,
    ):
        yield dns, pool, pool.return_value.__enter__.return_value.urlopen


def response(data, encoding="gzip", **headers):
    return net.urllib3.HTTPResponse(
        body=io.BytesIO(data),
        status=200,
        preload_content=False,
        headers={"Content-Encoding": encoding, "Content-Type": "text/html; charset=utf-8", **headers},
    )


@pytest.mark.parametrize(
    "encoding,compress", [("x-gzip", gzip.compress), ("deflate", zlib.compress), ("br", brotli.compress)]
)
def test_bounded_content_codings(encoding, compress, monkeypatch):
    payload = b"Testing the decoder limit. " * 10000
    monkeypatch.setattr(net, "LIMIT", len(payload))
    valid = compress(payload)
    assert net._response(response(valid, encoding), {}, net.monotonic() + 3).data == payload
    split = response(valid, encoding)
    split.read1 = Mock(side_effect=[valid[i : i + 7] for i in range(0, len(valid), 7)] + [b""])
    assert net._response(split, {}, net.monotonic() + 3).data == payload
    for bad, reason in (
        (valid[:-1], "truncated"),
        (valid + b"garbage", "encoding"),
        (compress(payload + b"!"), "too_large"),
        (compress(payload * 30), "too_large"),
    ):
        with pytest.raises(Failure, match=reason):
            net._response(response(bad, encoding), {}, net.monotonic() + 3)


@pytest.mark.parametrize("encoding", ["br", "deflate", "x-gzip"])
def test_mislabeled_plaintext_is_never_treated_as_compressed_html(encoding):
    with pytest.raises(Failure, match="encoding"):
        net._response(response(page().data, encoding), {}, net.monotonic() + 3)
    with pytest.raises(Failure, match="no_store"):
        net._response(response(page().data, encoding, **{"X-Robots-Tag": "noarchive"}), {}, net.monotonic() + 3)


def test_encoding_precedence_and_invalid_declarations():
    from keep_extract.parse import html_text

    raw = '<html><head><meta charset="big5"></head><body>河岸觀測</body></html>'
    assert html_text(Page(200, "text/html", raw.encode(), charset="utf-8")) == raw
    assert html_text(Page(200, "text/html", raw.encode("utf-8-sig"), charset="gbk")) == raw
    for replacement in ("<!-- <meta charset='big5'> -->", "<meta charset='unicode_escape'>", ""):
        with pytest.raises(Failure, match="encoding"):
            html_text(Page(200, "text/html", raw.replace('<meta charset="big5">', replacement).encode("big5")))


def test_serialized_dom_does_not_reapply_legacy_charset():
    from keep_extract import browser
    from keep_extract.parse import html_text

    raw = '<html><head><meta charset="big5"></head><body>河岸觀測</body></html>'
    with patch.object(browser, "sync_playwright") as factory:
        instance = factory.return_value.__enter__.return_value.chromium.launch.return_value
        context = instance.new_context.return_value
        tab = context.new_page.return_value
        tab.url = URL
        tab.content.return_value = raw
        request = Mock(url=URL, resource_type="document", frame=tab.main_frame)
        route = Mock(request=request)
        tab.goto.side_effect = lambda *a, **kw: context.route.call_args.args[1](route)
        rendered, _ = browser.render(URL, Page(200, "text/html", raw.encode("big5")), dynamic=True)
    assert route.fulfill.call_args.kwargs["body"] == raw.encode()
    assert html_text(rendered) == raw


@pytest.mark.parametrize("encoding", ["big5", "gbk", "gb18030"])
@pytest.mark.parametrize("declared", ["http", "meta", "legacy"])
def test_declared_chinese_html_encoding(encoding, declared):
    from keep_extract import publisher

    title = "河岸觀測報告" if encoding == "big5" else "河岸观测报告"
    meta = {
        "meta": f'<meta charset="{encoding}">',
        "legacy": f"<meta http-equiv='Content-Type' content='text/html; charset={encoding}'>",
        "http": "",
    }[declared]
    content_type = "text/html" + (f'; charset="{encoding}"' if declared == "http" else "")
    raw = f"<html><head>{meta}</head><body>{PROSE.replace('河岸觀測報告', title)}</body></html>"
    data = raw.encode(encoding)
    wire = response(data, "", **{"Content-Type": content_type})
    doc = net._response(wire, {}, net.monotonic() + 3)
    assert publisher.article(doc, URL).candidate.title == title
    assert P1 in parse(doc, URL, URL, "full").body
    with pytest.raises(Failure, match="encoding"):
        publisher.article(Page(200, "text/html", data + b"\xff"), URL)


@pytest.mark.parametrize("path", ["/blog/oembed-security-guide", "/about-oembed", "/search?q=oembed"])
def test_oembed_in_article_names(path):
    assert net.destination("https://news.example" + path) == "news.example"


@pytest.mark.parametrize(
    "path", ["/oembed", "/api/oEmbed.json?url=1", "/wp-json/oembed/1.0/embed", "/?format=oembed", "/%6fembed/"]
)
def test_oembed_endpoints_are_still_rejected(path):
    with pytest.raises(Failure, match="embed_only"):
        net.destination("https://news.example" + path)


def test_gzip_and_ipv4_fallback_share_one_dns_answer_and_keep_host(dual_stack):
    dns, pool, get = dual_stack
    data = page().data
    get.side_effect = [net.http_error.NewConnectionError(Mock(), "unreachable"), response(gzip.compress(data), "GZip")]
    result = net.fetch(URL)
    assert result.data == data and result.mime == "text/html"
    assert dns.call_count == 1 and [c.args[0] for c in pool.call_args_list] == [IP6, IP4]
    for call in pool.call_args_list:
        assert call.kwargs["server_hostname"] == call.kwargs["assert_hostname"] == "news.example"
        assert call.kwargs["cert_reqs"] == net.ssl.CERT_REQUIRED
    for call in get.call_args_list:
        assert call.kwargs["headers"]["Host"] == "news.example" and call.kwargs["retries"] is False


@pytest.mark.parametrize(
    "error,reason",
    [
        (net.http_error.SSLError("bad certificate"), "tls"),
        (net.http_error.ReadTimeoutError(Mock(), "/A", "read"), "timeout"),
        (net.http_error.ProtocolError("broken"), "truncated"),
    ],
)
def test_no_replay_on_tls_or_response_error(dual_stack, error, reason):
    _, pool, get = dual_stack
    get.side_effect = error
    with pytest.raises(Failure, match=reason):
        net.fetch(URL)
    assert pool.call_count == 1


def test_ipv6_fallback_validates_even_unused_addresses_and_stops_after_one_retry(dual_stack):
    dns, pool, get = dual_stack
    dns.return_value.append((socket.AF_INET, 1, 6, "", ("127.0.0.1", 443)))
    with pytest.raises(Failure, match="network_policy"):
        net.fetch(URL)
    pool.assert_not_called()
    dns.return_value[-1] = (socket.AF_INET, 1, 6, "", ("8.8.8.8", 443))
    get.side_effect = net.http_error.ConnectTimeoutError("connect")
    with pytest.raises(Failure, match="timeout"):
        net.fetch(URL)
    assert [c.args[0] for c in pool.call_args_list] == [IP6, IP4]


@pytest.mark.parametrize(
    "payload,encoding,reason",
    [
        (gzip.compress(b"x" * (net.LIMIT + 1)), "gzip", "too_large"),
        (gzip.compress(b"answer")[:-1], "gzip", "truncated"),
        (gzip.compress(b"answer") + b"junk", "gzip", "encoding"),
        (b"invalid", "gzip", "encoding"),
        (b"", "gzip", "truncated"),
        (b"other", "br", "encoding"),
        (b"other", "gzip, gzip", "encoding"),
    ],
    ids=["oversized", "truncated", "trailing-data", "invalid", "empty", "brotli", "stacked"],
)
def test_never_accept_partial_or_oversized_gzip(dual_stack, payload, encoding, reason):
    _, pool, get = dual_stack
    get.return_value = response(payload, encoding)
    with pytest.raises(Failure, match=reason):
        net.fetch(URL)
    assert pool.call_count == 1


def test_enforce_wire_limit_and_no_store_before_gzip(dual_stack, monkeypatch):
    _, _, get = dual_stack
    monkeypatch.setattr(net, "LIMIT", 1024)
    get.return_value = response(gzip.compress(b"x" * 1024))
    assert net.fetch(URL).data == b"x" * 1024
    get.return_value = response(gzip.compress(b"x" * 1024, compresslevel=0))
    with pytest.raises(Failure, match="too_large"):
        net.fetch(URL)
    get.return_value = response(b"invalid", **{"Cache-Control": "private, no-store"})
    with pytest.raises(Failure, match="no_store"):
        net.fetch(URL)


def test_no_store_never_hides_robots_rules_but_still_protects_content(dual_stack):
    _, _, get = dual_stack
    rules = b"User-agent: *\nDisallow: /oembed"
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noarchive"}
    get.return_value = response(rules, "identity", **headers)
    assert net._get("https://paper.example/robots.txt", "paper.example", policy=True).data == rules
    with pytest.raises(Failure, match="network_policy"):
        net._get("https://paper.example/robots.txt?post=1", "paper.example", policy=True)
    for path in ("/robots.txt", "/robots.txt?post=1", "/robots.txt/", "/news/robots.txt", "/news?next=/robots.txt"):
        get.return_value = response(rules, "identity", **headers)
        with pytest.raises(Failure, match="no_store"):
            net.fetch("https://paper.example" + path)


def test_optional_core_contract(db, monkeypatch):
    core = store.HOME
    monkeypatch.syspath_prepend(str(core))
    api = importlib.import_module("keepcore.db")
    sync = importlib.import_module("keepcore.sync")
    views = importlib.import_module("keepcore.views")
    scope = dict(owner="draft", instance="offline", generation="test", private=True)
    item = save(db, url=URL, title="人工")
    with tempfile.TemporaryDirectory(dir=store.HOME) as temp:
        folder = Path(temp) / "isolated"
        api.install(folder, scope)
        with api.open_store(folder) as authority:
            for seq, rights in enumerate(("", "metadata", "excerpt", "full"), 1):
                if rights:
                    with patch.object(store, "fetch", return_value=page()):
                        enrich(db, item, rights=rights)
                record = detail(db, item)
                event = dict(
                    v=1,
                    event_id=f"draft-{seq}",
                    item_id=item,
                    seq=seq,
                    base_rev=seq - 1,
                    scope=scope,
                    action="document" if rights else "save",
                    value=record["document"] or dict(url=URL, title="人工"),
                )
                assert sync.deliver(authority, scope, event)["status"] == "applied"
                projected = views.read(authority, scope, "detail", id=item)
                assert projected["evidence_level"] == f"L{seq - 1}" and projected["title"] == "人工"
                assert projected["cover"] is None
