import gzip
import io
import socket
import sqlite3
import zlib
from unittest.mock import MagicMock, Mock

import brotli
import pytest
import urllib3

from integrated.evidence import prepare_entry
from keep_extract import parse, publisher
from keep_extract.net import Failure, Page
from samples import CHANNEL, TARGETS, xml
from subfeed.parser import Rejected
from subfeed.policy import source
from subfeed.store import store
from subfeed.transport import Reply, direct_https
from subfeed.worker import DAY, MINUTE, Limits, claim, finish_job, inventory, run_job, set_active, subscribe, tick


def poll(db, reply, at=0, limits=None):
    limits = limits or Limits()
    return tick(db, lambda *_: reply, now=lambda: at, limits=limits, maximum=1)[0]


def state(db):
    return dict(db.execute("SELECT * FROM sources").fetchone())


@pytest.mark.parametrize("kind", TARGETS)
def test_incremental_and_validators(db, kind):
    src = subscribe(db, kind, TARGETS[kind], authorized=True, now=0)
    assert source(kind, src.url) == src
    delta = Limits().interval
    validators = {"ETag": '"v1"', "Last-Modified": "Sun, 20 Dec 2026 00:00:00 GMT"}
    first = Reply(200, validators, xml(kind))
    assert poll(db, first)["added"] == 2
    before = {x["item_id"]: x for x in inventory(db)}
    assert poll(db, first, delta)["added"] == 0
    observed = []

    def cached(s, h, b):
        observed.append(h)
        return Reply(304)

    assert tick(db, cached, now=lambda: 2 * delta)[0]["status"] == "not_modified"
    assert observed == [{"If-None-Match": '"v1"', "If-Modified-Since": validators["Last-Modified"]}]
    assert state(db)["etag"] == '"v1"'
    update = poll(db, Reply(200, {}, xml(kind, (1, 2, 3), change="修訂")), 3 * delta)
    assert (update["edited"], update["added"], update["gap"]) == (1, 1, False)
    assert state(db)["etag"] == ""
    current = {x["item_id"]: x for x in inventory(db)}
    assert before.keys() <= current.keys()
    assert sorted(x["revision"] for x in current.values()) == [1, 1, 2]
    assert all(x["quality"] == "Q2" for x in current.values())
    assert poll(db, Reply(200, {}, xml(kind, ())), 4 * delta)["status"] == "empty"
    assert poll(db, Reply(200, {}, xml(kind, (4,))), 5 * delta)["gap"] is True
    assert len(list(inventory(db))) == 4


@pytest.mark.parametrize(
    "target",
    [
        "https://www.instagram.com/a",
        "https://M.FACEBOOK.com./rss",
        "https://twitter.com/a",
        "https://x.com/a",
        "https://threads.net/feed",
        "https://www.tiktok.com/@a",
        "https://reddit.com/r/a.rss",
        "https://www.youtube.com/watch?v=123",
        "https://github.com/org",
        "https://rsshub.app/a",
        "http://blog.example:8080/rss",
        "file:///something",
        "https://localhost/feed",
        "https://127.0.0.1/feed",
        "https://user@news.example/rss",
        "https://news.example:444/rss",
        "https://news.example/?q=foo",
        "keyword",
    ],
)
def test_denied_sources(db, target):
    with pytest.raises(ValueError):
        subscribe(db, "rss", target, authorized=True, now=0)
    assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 0


@pytest.mark.parametrize("url", [
    "http://blog.example/rss", "http://blog.example:80/feed.xml", "https://blog.example/feed/?cat=5",
    "https://blog.example/feed/?tag=python", "https://blog.example/posts?format=rss2",
    "https://hnrss.org/newest?points=100",
])
def test_subscription_paste_only_contacts_validated_https(db, url):
    https = url.replace("http://", "https://").replace(":80/", "/")
    src = subscribe(db, "rss", url, authorized=True, now=0)
    assert src == source("rss", https)
    fetch = Mock(return_value=Reply(301, {"Location": "http://blog.example/next"}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    fetch.assert_called_once_with(src, {}, Limits().response_bytes)


@pytest.mark.parametrize("url", [
    "http://localhost/feed.xml", "http://user@blog.example/feed", "http://blog.example:443/feed.xml",
    "https://blog.example/feed/?tag=A%26B", "https://blog.example/feed/?cat=1&tag=test",
    "https://hnrss.org/newest?points=0", "https://blog.example/newest?points=10",
])
def test_pasted_source_preserves_origin_and_selector_checks(url):
    with pytest.raises(ValueError):
        source("rss", url)


def test_clone_link_maps_to_actual_release_feed():
    src = source("github-releases", "https://github.com/psf/requests.git")
    assert src == source("github-releases", "psf/requests")
    assert src.url == "https://github.com/psf/requests/releases.atom"
    for repo in ("psf/.git", "psf/...git", "psf/requests.git?ref=other"):
        with pytest.raises(ValueError, match="repo_required"):
            source("github-releases", repo)


def handle_page(channel=CHANNEL, *, in_body=False):
    location = "body" if in_body else "head"
    return (
        f'<html><{location}><link rel="canonical" href="https://www.youtube.com/channel/{channel}">'
        f'<link rel="alternate" type="application/rss+xml" href="https://www.youtube.com/feeds/videos.xml?channel_id={channel}">'
        f'</{location}></html>'
    ).encode()


def test_handle_binding_is_fenced_and_charges_separate_requests(db):
    kind = "youtube-channel"
    handle = subscribe(db, kind, "https://youtube.com/@Example-News/", authorized=True, now=0)
    expected = source(kind, CHANNEL)
    fetch = Mock(side_effect=[
        Reply(200, {"Content-Type": "text/html; charset=UTF-8", "etag": "html"}, handle_page()),
        Reply(200, {}, xml(kind)),
    ])
    assert tick(db, fetch, now=lambda: 0, limits=Limits(requests_day=1))[0]["status"] == "resolved"
    assert fetch.call_count == 1 and state(db)["status"] == "budget"
    assert state(db)["url"] == expected.url and state(db)["id"] == handle.source_id
    assert not state(db)["etag"] and not list(inventory(db))
    assert db.execute("SELECT bytes FROM attempts").fetchone()[0] == len(handle_page())
    assert tick(db, fetch, now=lambda: DAY)[0]["added"] == 2
    assert fetch.call_args.args[:2] == (expected, {})
    for target in (CHANNEL, handle.url):
        assert subscribe(db, kind, target, authorized=True, now=DAY).source_id == handle.source_id
    assert poll(db, Reply(200, {}, xml(kind, channel="UC" + "b" * 22)), DAY * 2)["status"] == "wrong_channel"


@pytest.mark.parametrize("html", [
    handle_page().replace(b"/channel/UC", b"/channel/XX"),
    handle_page().replace(b"www.youtube.com/feeds", b"other.example/feeds"),
    handle_page().replace(b"</head>", b'<link rel="alternate" type="application/rss+xml" href="other"></head>'),
    handle_page(in_body=True).replace(b"<body>", b"<body><div>").replace(b"</body>", b"</div></body>"),
    b"<html><body>Missing metadata</body></html>",
])
def test_handle_requires_independent_matching_declarations(db, html):
    src = subscribe(db, "youtube-channel", "https://www.youtube.com/@Example", authorized=True, now=0)
    result = poll(db, Reply(200, {"Content-Type": "text/html"}, html))
    assert result["status"] == "wrong_channel" and state(db)["url"] == src.url and not state(db)["active"]


def test_handle_cannot_bind_after_pause(db):
    src = subscribe(db, "youtube-channel", "https://www.youtube.com/@Example", authorized=True, now=0)
    job = claim(db, 0, Limits())
    set_active(db, src.source_id, False, now=1)
    reply = Reply(200, {"Content-Type": "text/html"}, handle_page())
    result = finish_job(db, job, reply, now=lambda: 2, limits=Limits(), prepare=None)
    assert result["status"] == "stale_lease" and state(db)["url"] == src.url


def test_handle_never_overwrites_an_existing_paused_channel(db):
    existing = subscribe(db, "youtube-channel", CHANNEL, authorized=True, now=0)
    set_active(db, existing.source_id, False, now=1)
    subscribe(db, "youtube-channel", "https://www.youtube.com/@Example", authorized=True, now=2)
    assert poll(db, Reply(200, {"Content-Type": "text/html"}, handle_page()), 3)["status"] == "duplicate_channel"
    assert not db.execute("SELECT 1 FROM sources WHERE active=1").fetchone()
    assert state(db)["url"] == existing.url and not state(db)["attempts"]


def test_permission_and_channel(db):
    with pytest.raises(ValueError):
        subscribe(db, "atom", TARGETS["atom"], authorized=False, now=0)
    with pytest.raises(ValueError):
        source("youtube-channel", "https://www.youtube.com/watch?v=1")
    with pytest.raises(ValueError):
        source("github-releases", "someone")
    subscribe(db, "youtube-channel", CHANNEL, authorized=True, now=0)
    result = poll(db, Reply(200, {}, xml("youtube-channel", channel="UC" + "b" * 22)))
    assert result["status"] == "wrong_channel" and not state(db)["active"]


def test_wrong_repository_and_atom_gap(db):
    subscribe(db, "github-releases", "demo/project", authorized=True, now=0)
    body = xml("github-releases").replace(b"demo/project/", b"demo/other/")
    assert poll(db, Reply(200, {}, body))["status"] == "wrong_source"
    subscribe(db, "atom", TARGETS["atom"], authorized=True, now=0)
    page = xml("atom").replace(b"</feed>", b'<link rel="next" href="https://other.example/2"/></feed>')
    assert poll(db, Reply(200, {}, page))["gap"] is True


def test_mixed_social_links_and_fallback(db, rss):
    data = xml("rss").replace(b"https://article.example/rss/2", b"https://www.facebook.com/reel/2")
    data = data.replace(b'<guid isPermaLink="false">issue-1</guid>', b"")
    out = poll(db, Reply(200, {}, data))
    assert (out["added"], out["blocked"]) == (1, 1)
    assert db.execute("SELECT guid FROM entries").fetchone()[0] == "https://article.example/rss/1"
    out = poll(db, Reply(200, {}, xml("rss", base="https://instagram.com")), Limits().interval)
    assert out["status"] == "filtered" and out["blocked"] == 2


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (Reply(304), "unexpected_304"),
        (Reply(401), "permission"),
        (Reply(403), "permission"),
        (Reply(410), "gone"),
        (Reply(301), "redirect"),
        (Reply(206), "truncated"),
        (Reply(200, {}, b"<rss>"), "parse_error"),
        (Reply(200, {}, b"<!DOCTYPE rss><rss/>"), "parse_error"),
        (Reply(200, {}, b"<html/>"), "wrong_format"),
        (Reply(200, {}, xml("atom")), "wrong_format"),
        (Reply(200, {}, xml("rss").replace(b"issue-2", b"issue-1")), "conflicting_id"),
    ],
)
def test_invalid_does_not_commit(db, rss, bad, reason):
    assert poll(db, bad)["status"] == reason
    assert state(db)["last_ok"] is None and state(db)["cursor"] == ""
    assert not list(inventory(db))


def test_retry_backoff_and_atomic_validation(db, rss):
    poll(db, Reply(200, {"etag": "good"}, xml("rss", range(1, 62))))
    initial = state(db)
    assert len(list(inventory(db))) == 61
    at = initial["due"]
    assert poll(db, Reply(429, {"retry-after": "180"}), at)["status"] == "rate_limited"
    assert state(db)["due"] == at + 180000
    assert tick(db, lambda *_: Reply(200), now=lambda: at + 179999) == []
    assert poll(db, Reply(200, {"etag": "bad"}, xml("rss")[:-5]), at + 180000)["status"] == "parse_error"
    assert state(db)["due"] == at + 300000
    assert all(state(db)[x] == initial[x] for x in ("etag", "last_ok", "cursor", "completed"))

    def timeout(*args):
        raise TimeoutError()

    assert tick(db, timeout, now=lambda: at + 300000)[0]["status"] == "network_error"


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        (Limits(entries_batch=1), "truncated"),
        (Limits(response_bytes=12), "truncated"),
        (Limits(bytes_day=20), "truncated"),
        (Limits(host_bytes_day=10), "truncated"),
        (Limits(capacity=1), "capacity"),
    ],
)
def test_budget(db, rss, limits, reason):
    out = poll(db, Reply(200, {}, xml("rss")), limits=limits)
    assert out["status"] == reason and not list(inventory(db))
    assert out["bytes"] <= min(limits.bytes_day, limits.response_bytes, limits.host_bytes_day)


def test_host_and_account_budget(db, rss):
    for url in ("https://test.example/more", "https://other.example/rss"):
        subscribe(db, "rss", url, authorized=True, now=0)
    limits = Limits(host_day=1, requests_day=2)
    assert len(tick(db, lambda *_: Reply(200, {}, xml("rss")), now=lambda: 0, limits=limits)) == 2
    assert tick(db, lambda *_: Reply(503), now=lambda: DAY - 1, limits=limits) == []
    assert db.execute("SELECT count(*) FROM sources WHERE status='budget'").fetchone()[0] == 3
    assert claim(db, DAY, limits) is not None


def test_restart_fencing_and_revocation(folder, scope):
    root = folder / "trial"
    with store(scope, root, create=True) as conn:
        src = subscribe(conn, "rss", TARGETS["rss"], authorized=True, now=0)
        stale = claim(conn, 0, Limits())
        assert stale
    with pytest.raises(ValueError, match="unbound"), store(scope | {"generation": "g2"}, root):
        pass
    with store(scope, root) as conn:
        assert not claim(conn, MINUTE - 1, Limits())
        latest = claim(conn, MINUTE, Limits())

        def fetch(*args):
            return Reply(200, {}, xml("rss"))

        assert run_job(conn, stale, fetch, now=lambda: MINUTE)["status"] == "stale_lease"
        assert not list(inventory(conn))
        assert run_job(conn, latest, fetch, now=lambda: MINUTE)["added"] == 2
        assert conn.execute("SELECT status FROM attempts WHERE generation=1").fetchone()[0] == "expired"
        at = state(conn)["due"]
        job = claim(conn, at, Limits())
        set_active(conn, src.source_id, False, now=at)
        assert not list(inventory(conn))
        with pytest.raises(ValueError):
            set_active(conn, src.source_id, True, now=at)
        set_active(conn, src.source_id, True, authorized=True, now=at)
        assert run_job(conn, job, lambda *_: pytest.fail("revoked"), now=lambda: at)["status"] == "stale_lease"
        assert len(list(inventory(conn))) == 2


def test_revoked_during_request(db, rss):
    def revoked(*args):
        set_active(db, rss.source_id, False, now=0)
        return Reply(200, {}, xml("rss"))

    assert tick(db, revoked, now=lambda: 0)[0]["status"] == "stale_lease"
    assert not db.execute("SELECT 1 FROM entries").fetchone()


def test_transaction_failure_rolls_back_entries(db, rss):
    db.execute("""CREATE TEMP TRIGGER fail BEFORE UPDATE OF completed ON sources
                  BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        poll(db, Reply(200, {"etag": "bad"}, xml("rss")))
    assert not list(inventory(db)) and state(db)["etag"] == ""
    db.execute("DROP TRIGGER fail")
    assert poll(db, Reply(200, {}, xml("rss")), MINUTE)["added"] == 2


def test_transport_limits_and_pinned_host(monkeypatch, rss):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("127.0.0.1", 443))])
    with pytest.raises(Rejected, match="invalid_endpoint"):
        direct_https(rss, {}, 200)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("1.1.1.1", 443))])
    pool = MagicMock()
    request = pool.return_value.__enter__.return_value.urlopen
    response = urllib3.HTTPResponse(body=io.BytesIO(b"fixture"), status=200, preload_content=False)
    response.read1 = Mock(wraps=response.read1)
    request.return_value = response
    monkeypatch.setattr("urllib3.HTTPSConnectionPool", pool)
    assert direct_https(rss, {}, 200).body == b"fixture"
    assert pool.call_args.args == ("1.1.1.1",)
    assert pool.call_args.kwargs["server_hostname"] == rss.host == pool.call_args.kwargs["assert_hostname"]
    assert request.call_args.kwargs["redirect"] is False
    assert all(c.args[0] <= 200 and not c.kwargs["decode_content"] for c in response.read1.call_args_list)


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_one_bad_entry_cannot_block_public_technical_news(db, kind):
    subscribe(db, kind, TARGETS[kind], authorized=True, now=0)
    title = "Login flows with OAuth2 and PKCE"
    excerpt = (
        "This guide explains how login is required for protected API endpoints and how PKCE prevents interception."
    )
    data = xml(kind, range(1, 6)).decode().replace("離線觀測 1", title).replace("本期節錄", excerpt)
    path = "https://article.example/" + kind + "/"
    data = data.replace(f"<link>{path}2</link>", "").replace(f'<link rel="alternate" href="{path}2"/>', "")
    data = data.replace(path + "3", "mailto:editor@example.org").replace(path + "4", "https://[bad")
    data = data.replace("issue-5" if kind == "rss" else "urn:issue:5", "x" * 2049)
    result = tick(db, lambda *_: Reply(200, {"etag": "ok"}, data.encode()), prepare=prepare_entry, now=lambda: 0)[0]
    assert (result["status"], result["added"], result["blocked"]) == ("ok", 1, 4)
    (entry,) = inventory(db)
    assert (entry["title"], entry["excerpt"], entry["quality"]) == (title, excerpt, "Q2")
    assert state(db)["etag"] == "ok" and state(db)["completed"] == 1
    assert poll(db, Reply(304), Limits().interval)["status"] == "not_modified"


@pytest.mark.parametrize("extra", [b"", b'<enclosure url="https://test.example/a.mp3" type="audio/mpeg" length="1"/>'])
def test_guid_is_not_implicitly_a_relative_link(db, rss, extra):
    data = xml("rss").replace(b' isPermaLink="false"', b"")
    data = data.replace(b"<link>https://article.example/rss/1</link>", extra)
    data = data.replace(b"<link>https://article.example/rss/2</link>", b"").replace(
        b"issue-2", b"https://test.example/b"
    )
    result = poll(db, Reply(200, {}, data))
    assert result["blocked"] == 1 and result["added"] == 1
    assert next(inventory(db))["url"] == "https://test.example/b"


@pytest.mark.parametrize("gate", ["Sign in to continue", "訪客請先登入才能閱讀全文。", "Checking your browser"])
def test_actual_gate_cannot_leave_a_credible_excerpt(db, rss, gate):
    data = (
        xml("rss", (1,)).decode().replace("本期節錄", gate + " This paragraph should never be presented to a reader.")
    )
    tick(db, lambda *_: Reply(200, {}, data.encode()), prepare=prepare_entry, now=lambda: 0)
    (entry,) = inventory(db)
    assert entry["quality"] == "Q0" and not entry["title"] and not entry["excerpt"]


@pytest.fixture
def feed_transport(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    dns = Mock(return_value=[(0, 0, 0, "", (ip, 443)) for ip in ("2606:4700:4700::1111", "1.1.1.1")])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    pool = MagicMock()
    monkeypatch.setattr(urllib3, "HTTPSConnectionPool", pool)
    return dns, pool, pool.return_value.__enter__.return_value.urlopen


def wire(raw, encoding, **headers):
    return urllib3.HTTPResponse(
        body=io.BytesIO(raw), status=200, headers={"Content-Encoding": encoding, **headers}, preload_content=False
    )


def test_handle_no_store_is_identity_only_and_feed_keeps_its_own_budget(db, feed_transport):
    _, _, request = feed_transport
    kind = "youtube-channel"
    handle = subscribe(db, kind, "https://youtube.com/@Example", authorized=True, now=0)
    limits = Limits()
    page = handle_page(in_body=True).replace(b"<body>", b"<body><script>" + b"x" * limits.response_bytes + b"</script>")
    headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache, no-store", "ETag": "html"}
    request.side_effect = [wire(gzip.compress(page), "gzip", **headers), wire(xml(kind), "identity")]
    job = claim(db, 0, limits)
    assert job and job["limit"] == limits.channel_page_bytes
    reply = direct_https(handle, {}, job["limit"])
    assert reply.channel == source(kind, CHANNEL) and not reply.body and not reply.headers
    result = finish_job(db, job, reply, now=lambda: 0, limits=limits, prepare=None)
    assert (result["status"], result["bytes"], result["added"]) == ("resolved", len(page), 0)
    assert not state(db)["etag"] and not list(inventory(db))
    fetch = Mock(wraps=direct_https)
    assert tick(db, fetch, now=lambda: 1)[0]["added"] == 2
    fetch.assert_called_once_with(source(kind, CHANNEL), {}, limits.response_bytes)
    assert request.call_count == 2


@pytest.mark.parametrize("kind", ["youtube-channel", "atom", "rss", "github-releases"])
def test_native_feeds_still_reject_no_store(feed_transport, kind):
    _, _, request = feed_transport
    request.return_value = wire(xml(kind), "identity", **{"Cache-Control": "no-store"})
    with pytest.raises(Rejected, match="no_store"):
        direct_https(source(kind, TARGETS[kind]), {}, Limits().response_bytes)


@pytest.mark.parametrize(("headers", "reason"), [
    ({"Content-Type": "text/plain"}, "wrong_channel"),
    ({"Content-Type": "text/html", "X-Robots-Tag": "noarchive"}, "no_store"),
])
def test_handle_exception_is_limited_to_public_html(feed_transport, headers, reason):
    _, _, request = feed_transport
    request.return_value = wire(handle_page(), "identity", **headers)
    with pytest.raises(Rejected, match=reason):
        direct_https(source("youtube-channel", "https://youtube.com/@Example"), {}, Limits().channel_page_bytes)


@pytest.mark.parametrize("budget", ["channel_page_bytes", "bytes_day", "host_bytes_day"])
def test_handle_cannot_exceed_reservation(db, feed_transport, budget):
    _, _, request = feed_transport
    handle = subscribe(db, "youtube-channel", "https://youtube.com/@Example", authorized=True, now=0)
    page = handle_page()
    request.return_value = wire(gzip.compress(page), "gzip", **{"Content-Type": "text/html", "Cache-Control": "no-store"})
    limits = Limits(**{budget: len(page)})
    result = tick(db, direct_https, now=lambda: 0, limits=limits)[0]
    assert (result["status"], result["bytes"]) == ("truncated", len(page))
    assert state(db)["url"] == handle.url and not list(inventory(db))


@pytest.mark.parametrize("extra", [
    b'<meta itemprop="channelId" content="other">',
    b'<link rel="canonical" href="https://www.youtube.com/@other">',
    b'<link rel="alternate" type="application/rss+xml" href="https://other.example/feed">',
])
def test_handle_rejects_conflicting_body_declarations(db, feed_transport, extra):
    _, _, request = feed_transport
    handle = subscribe(db, "youtube-channel", "https://youtube.com/@Example", authorized=True, now=0)
    page = handle_page().replace(b"</html>", b"<body>" + extra + b"</body></html>")
    request.return_value = wire(page, "identity", **{"Content-Type": "text/html", "Cache-Control": "no-store"})
    assert tick(db, direct_https, now=lambda: 0)[0]["status"] == "wrong_channel"
    assert state(db)["url"] == handle.url and not state(db)["active"]


@pytest.mark.parametrize(
    "encoding,compress",
    [("gzip", gzip.compress), ("x-gzip", gzip.compress), ("deflate", zlib.compress), ("br", brotli.compress)],
)
def test_subfeed_decodes_only_complete_bounded_responses(db, rss, feed_transport, encoding, compress):
    dns, pool, request = feed_transport
    raw = xml("rss")
    data = compress(raw)
    request.side_effect = [urllib3.exceptions.NewConnectionError(Mock(), "offline"), wire(data, encoding, ETag="v2")]
    result = tick(db, direct_https, now=lambda: 0)[0]
    assert (result["added"], result["bytes"], state(db)["etag"]) == (2, len(raw), "v2")
    assert dns.call_count == 1 and [c.args[0] for c in pool.call_args_list] == ["2606:4700:4700::1111", "1.1.1.1"]
    assert all(c.kwargs["server_hostname"] == c.kwargs["assert_hostname"] == rss.host for c in pool.call_args_list)
    for bad, limit in [(data[:-1], 4096), (data + data, 4096), (data, len(raw)), (data, len(data))]:
        request.side_effect = [wire(bad, encoding)]
        with pytest.raises(Rejected):
            direct_https(rss, {}, limit)
    request.side_effect = [wire(data, encoding, **{"Cache-Control": "no-store"})]
    with pytest.raises(Rejected, match="no_store"):
        direct_https(rss, {}, 4096)


def test_feed_limits_count_wire_bytes_even_when_compression_expands(db, rss, feed_transport):
    _, _, request = feed_transport
    data = gzip.compress(b"<rss><channel/></rss>")
    request.return_value = wire(data, "gzip")
    result = tick(db, direct_https, now=lambda: 0)[0]
    assert result["status"] == "empty" and result["bytes"] == len(data)


@pytest.mark.parametrize(
    "error,reason",
    [(urllib3.exceptions.SSLError("TLS"), "network_error"), (urllib3.exceptions.ProtocolError("broken"), "truncated")],
)
def test_subfeed_verifies_every_address_and_never_replays_body_errors(db, rss, feed_transport, error, reason):
    dns, pool, request = feed_transport
    request.side_effect = error
    assert tick(db, direct_https, now=lambda: 0)[0]["status"] == reason
    assert request.call_count == pool.call_count == 1
    dns.return_value.append((0, 0, 0, "", ("127.0.0.1", 443)))
    with pytest.raises(Rejected, match="invalid_endpoint"):
        direct_https(rss, {}, 4096)
    assert request.call_count == 1


@pytest.mark.parametrize("code", [301, 308])
def test_permanent_feed_redirect_is_fenced_and_budgeted(db, rss, code):
    data = xml("rss", (1,)).replace(b"https://article.example/rss/1", b"post")
    fetch = Mock(side_effect=[Reply(code, {"Location": "/new/rss"}), Reply(200, {"ETag": "other"}, data)])
    poll(db, Reply(200, {"ETag": "old"}, xml("rss", ())), 0)
    result = tick(db, fetch, now=lambda: Limits().interval, maximum=1)[0]
    assert result["status"] == "ok" and result["added"] == 1
    first, second = fetch.call_args_list
    assert first.args[:2] == (rss, {"If-None-Match": "old"})
    assert second.args[:2] == (source("rss", "https://test.example/new/rss"), {})
    assert state(db)["active"] and state(db)["attempts"] == 3 and not state(db)["etag"]
    assert state(db)["url"] == rss.url and next(inventory(db))["url"] == "https://test.example/new/post"
    assert db.execute("SELECT count(*) FROM attempts WHERE ended IS NOT NULL").fetchone()[0] == 3


@pytest.mark.parametrize("limits", [Limits(host_day=1), Limits(requests_day=1)])
@pytest.mark.parametrize("location", ["/new/feed", "https://www.test.example/rss"])
def test_redirect_cannot_bypass_request_budget(db, rss, limits, location):
    fetch = Mock(return_value=Reply(301, {"Location": location}))
    tick(db, fetch, now=lambda: 0, limits=limits, maximum=1)
    assert state(db)["active"] and fetch.call_count == 1 and not list(inventory(db))


@pytest.mark.parametrize(
    "location", ["http://test.example/feed", "https://other.example/feed", "/feed?url=bad", "//127.0.0.1/feed", "/rss"]
)
def test_unsafe_feed_redirect_never_opens_a_second_url(db, rss, location):
    fetch = Mock(return_value=Reply(308, {"location": location}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    assert fetch.call_count == 1 and not list(inventory(db))


@pytest.mark.parametrize("code,target,allowed", [
    (302, "www.test.example/rss.xml", True),
    (302, "www.test.example/rss.xml?format=rss", False),
    (302, "feeds.test.example/rss.xml", False),
    (302, "www.test.example/blog/rss.xml", False),
    (301, "feeds.test.example/blog/rss.xml", True),
    (308, "feeds.test.example/blog/rss.xml", True),
    (301, "feeds.test.example/blog/other.xml", False),
    (301, "feeds.test.example/other/rss.xml", False),
])
def test_alias_redirect_keeps_identity_budget_and_scope(db, code, target, allowed):
    src = subscribe(db, "rss", "https://test.example/rss.xml", authorized=True, now=0)
    fetch = Mock(side_effect=[Reply(code, {"Location": "https://" + target}), Reply(200, {}, xml("rss"))])
    result = tick(db, fetch, now=lambda: 0)[0]
    assert result["status"] == ("ok" if allowed else "redirect")
    assert fetch.call_count == state(db)["attempts"] == (2 if allowed else 1)
    assert state(db)["url"] == src.url and result["source"] == src.source_id


@pytest.mark.parametrize("code", [302, 307, 308])
def test_no_temporary_redirect_or_multiple_hops(db, rss, code):
    fetch = Mock(side_effect=[Reply(code, {"Location": "/other"}), Reply(301, {"Location": "/again"})])
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    assert fetch.call_count == (2 if code == 308 else 1) and state(db)["active"]


def test_redirect_retry_after_and_expired_lease_prevent_followup(db, rss):
    fetch = Mock(return_value=Reply(301, {"Location": "/new", "Retry-After": "180"}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    assert state(db)["due"] == 180000 and fetch.call_count == 1
    now = [180000]

    def slow(*args):
        now[0] += MINUTE
        return Reply(308, {"Location": "/new"})

    fetch.side_effect = slow
    assert tick(db, fetch, now=lambda: now[0], maximum=1)[0]["status"] == "stale_lease"
    assert fetch.call_count == 2


@pytest.mark.parametrize("kind", ["youtube-channel", "github-releases"])
def test_special_source_cannot_move_to_another_feed(db, kind):
    subscribe(db, kind, TARGETS[kind], authorized=True, now=0)
    fetch = Mock(return_value=Reply(301, {"Location": "/someone/else/releases.atom"}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    assert fetch.call_count == 1 and not list(inventory(db))


@pytest.mark.parametrize(
    "title,excerpt",
    [
        ("CLI onboarding", "Log in. Copy your configuration. Follow the instructions to deploy the example."),
        ("404 - How to Design Better Error Pages", "Turn broken links into useful navigation paths for visitors."),
        ("CAPTCHA - Why Traditional Puzzles Fail", "A comparison of the accessibility costs of different puzzles."),
        ("New release", "No subscription is required to sync notes across devices."),
        ("Capacity planning", "Latency was stable. Unusual traffic spikes exposed a lock."),
        ("硬體加速實測", "本文記錄如何在工作站登入後即可解鎖硬體加速並檢視專案執行紀錄，附完整數據對照。"),
        ("Scaling runners", "Teams can sign in to access more than 5 concurrent pipelines on the new fleet."),
        ("Cluster scaling", "Teams sign in to access more compute quota and inspect cluster logs in production."),
        ("工具評測", "這套工具在本機免費提供核心功能，登入後即可解鎖進階排程與自訂網域。"),
        ("監控系統", "維運人員登入後可查看更多系統指標與效能圖表，方便快速定位系統瓶頸。"),
        ("Next.js OAuth 實作指南", "本篇介紹如何在 Next.js 實作 OAuth 驗證，並說明使用者登入後解鎖團隊工作區與更多效能分析功能。"),
        ("S3 errors", "Access Denied (403) is a common S3 misconfiguration when bucket policies conflict with IAM permissions."),
    ],
)
def test_editorial_title_and_excerpt_survive_refill(db, rss, title, excerpt):
    data = xml("rss", (1,)).decode().replace("離線觀測 1", title).replace("本期節錄", excerpt)
    tick(db, lambda *_: Reply(200, {}, data.encode()), prepare=prepare_entry, now=lambda: 0)
    (entry,) = inventory(db)
    assert (entry["title"], entry["excerpt"], entry["quality"]) == (title, excerpt, "Q2")


@pytest.mark.parametrize("label", ["Login", "請先登入", "404 - Page Not Found", "CAPTCHA", "Just a moment..."])
def test_standalone_access_labels_cannot_become_news_titles(db, rss, label):
    data = xml("rss", (1,)).decode().replace("離線觀測 1", label)
    tick(db, lambda *_: Reply(200, {}, data.encode()), prepare=prepare_entry, now=lambda: 0)
    (entry,) = inventory(db)
    assert entry["quality"] == "Q0" and not entry["excerpt"]


@pytest.mark.parametrize(
    "excerpt,expected",
    [
        ("當使用者點擊按鈕時系統導向認證頁，登入後繼續。", "Q2"),
        ("讀者無須登入才能閱讀全文，亦可下載範例。", "Q2"),
        ("本網站不需要登入才能閱讀全文。", "Q2"),
        ("我們今年正式移除了訂閱後才能閱讀完整文章的限制，現在所有筆記皆公開。", "Q2"),
        ("如果來源網站要求登入以閱讀全文，離線擷取器應該立即停止抓取。", "Q2"),
        ("我們已解除訂閱後才能閱讀完整文章的限制。請先登入以閱讀全文。", "Q0"),
        ("我們尚未移除訂閱後才能閱讀完整文章的限制。", "Q0"),
        ("目前多數新聞平台會要求讀者訂閱後閱讀全文，本報告整理近三年數據變化與轉化率趨勢。", "Q2"),
        ("Many publishers require readers to subscribe to read the full article, while others rely on ads.", "Q2"),
        ("目前多數新聞平台會要求讀者訂閱後閱讀全文。登入後才能查看完整文章。", "Q0"),
        ("本站要求讀者訂閱後閱讀全文。", "Q0"),
        ("短訊。", "Q1"),
        ("登入後繼續。", "Q0"),
        ("此為會員專屬內容，請先登入以閱讀全文。", "Q0"),
        ("本網站不需要登入才能閱讀全文。Subscription required.", "Q0"),
        ("本文示範登入後即可解鎖硬體加速並閱讀全文。", "Q0"),
        ("Teams can sign in to access more than 5 concurrent pipelines. Sign in to continue.", "Q0"),
        ("登入後可查看更多系統指標並解鎖全文。", "Q0"),
        ("Teams sign in to access more compute quota and read the full article.", "Q0"),
        ("登入後解鎖團隊工作區，並可閱讀完整文章。", "Q0"),
        ("Access Denied (403) is a common S3 misconfiguration. Sign in to read this article.", "Q0"),
        ("Sign in to view more logs and the rest of this story.", "Q0"),
    ],
)
def test_chinese_excerpt_after_preparation(db, rss, excerpt, expected):
    data = xml("rss", (1,)).decode().replace("本期節錄", excerpt)
    tick(db, lambda *_: Reply(200, {}, data.encode()), prepare=prepare_entry, now=lambda: 0)
    (entry,) = inventory(db)
    assert entry["quality"] == expected
    assert entry["excerpt"] == (excerpt if expected == "Q2" else "")


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize("query", ["format=rss", "format=xml", "format=atom", "alt=rss"])
def test_fixed_native_feed_formats(kind, query):
    url = "https://test.example/feed?" + query
    assert source(kind, url).url == url
    for bad in (query + "&id=1", query + "&" + query, query + "%26id=2", "format=json", "alt=other"):
        with pytest.raises(ValueError, match="feed_query"):
            source(kind, "https://test.example/feed?" + bad)


@pytest.mark.parametrize("kind,code", [("rss", 301), ("atom", 308)])
@pytest.mark.parametrize("reverse", [True, False])
def test_www_feed_alias_keeps_subscription_and_resolves_relative_links(db, kind, code, reverse):
    left, right = ("www.test.example", "test.example") if reverse else ("test.example", "www.test.example")
    src = subscribe(db, kind, f"https://{left}/blog/feed?format=xml", authorized=True, now=0)
    location = f"https://{right}/blog/feed?format=xml"
    data = xml(kind, (1,)).replace(f"https://article.example/{kind}/1".encode(), b"post")
    poll(db, Reply(200, {"ETag": "old"}, xml(kind, ())))
    fetch = Mock(side_effect=[Reply(code, {"Location": location}), Reply(200, {"ETag": "new"}, data)])
    result = tick(db, fetch, now=lambda: Limits().interval)[0]
    assert result["status"] == "ok" and result["source"] == src.source_id
    first, second = fetch.call_args_list
    assert first.args[:2] == (src, {"If-None-Match": "old"})
    assert second.args[:2] == (source(kind, location), {})
    assert state(db)["url"] == src.url and not state(db)["etag"] and state(db)["attempts"] == 3
    (entry,) = inventory(db)
    assert entry["source"] == src.source_id and entry["url"] == f"https://{right}/blog/post"


@pytest.mark.parametrize("kind,code", [("rss", 301), ("atom", 308)])
@pytest.mark.parametrize(
    "original,moved",
    [
        ("/文章/rss.xml", "/%E6%96%87%E7%AB%A0/rss.xml"),
        ("/%e6%96%87%e7%ab%a0/feed/", "/文章/feed"),
        ("/feed", "/feed/"),
    ],
)
def test_www_feed_redirect_compares_encoded_paths_only(db, kind, code, original, moved):
    src = subscribe(db, kind, "https://test.example" + original + "?format=xml", authorized=True, now=0)
    target = "https://www.test.example" + moved + "?format=xml"
    fetch = Mock(side_effect=[Reply(code, {"Location": target}), Reply(200, {}, xml(kind, (1,)))])
    result = tick(db, fetch, now=lambda: 0)[0]
    assert result["status"] == "ok" and result["source"] == src.source_id
    assert fetch.call_args.args[:2] == (source(kind, target), {})
    assert state(db)["url"] == src.url


@pytest.mark.parametrize("moved", ["/文/章/feed", "/文%252F章/feed", "/文%2F章/feed//", "/文%2F章/feed?format=rss"])
def test_www_feed_redirect_keeps_separators_and_query(db, moved):
    subscribe(db, "rss", "https://test.example/文%2F章/feed", authorized=True, now=0)
    fetch = Mock(return_value=Reply(301, {"Location": "https://www.test.example" + moved}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    fetch.assert_called_once()


@pytest.mark.parametrize(
    "location",
    [
        "https://www.test.example/elsewhere",
        "https://www.test.example/rss?format=xml",
        "https://www.test.example/rss#other",
        "https://www.test.example:8443/rss",
        "http://www.test.example/rss",
        "https://www.test.example.evil.example/rss",
        "https://www.www.test.example/rss",
        "https://feeds.test.example/elsewhere",
        "https://feeds.test.example.evil/rss",
        "https://feed.test.example.evil/rss",
        "https://rss.test.example/other/rss",
        "https://rss.feed.test.example/rss",
        "https://feed.test.example/rss?lang=en",
    ],
)
def test_www_alias_cannot_change_feed_or_origin_policy(db, rss, location):
    fetch = Mock(return_value=Reply(301, {"Location": location}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    fetch.assert_called_once()


@pytest.mark.parametrize("limits", [Limits(host_day=2), Limits(host_bytes_day=100)])
def test_www_alias_shares_budget_with_direct_subscription(db, rss, limits):
    other = subscribe(db, "rss", "https://www.test.example/later", authorized=True, now=1)
    fetch = Mock(side_effect=[Reply(301, {"Location": "https://www.test.example/rss"}), Reply(200, {}, xml("rss"))])
    result = tick(db, fetch, now=lambda: 0, limits=limits)
    assert len(result) == 1 and fetch.call_count == 2
    assert claim(db, 1, limits) is None
    assert db.execute("SELECT status FROM sources WHERE id=?", (other.source_id,)).fetchone()[0] == "budget"


@pytest.mark.parametrize("kind,actual", [("rss", "atom"), ("atom", "rss")])
def test_wrong_native_format_pauses_then_allows_authorized_correction(db, kind, actual):
    url = "https://test.example/feed.xml"
    src = subscribe(db, kind, url, authorized=True, now=0)
    running = claim(db, 0, Limits())
    with pytest.raises(ValueError, match="source_kind_conflict"):
        subscribe(db, actual, url, authorized=True, now=1)
    result = run_job(db, running, lambda *_: Reply(200, {}, xml(actual)), now=lambda: 2)
    assert result["status"] == "wrong_format"
    assert not state(db)["active"] and claim(db, DAY, Limits()) is None
    with pytest.raises(ValueError, match="permission"):
        subscribe(db, actual, url, authorized=False, now=DAY)
    fixed = subscribe(db, actual, url, authorized=True, now=DAY)
    assert fixed.source_id == src.source_id and state(db)["active"]
    assert poll(db, Reply(200, {}, xml(actual)), DAY - 5)["added"] == 2
    assert state(db)["attempts"] == 2
    assert poll(db, Reply(200, {}, xml(kind)), DAY + Limits().interval)["status"] == "wrong_format"
    with pytest.raises(ValueError, match="source_kind_conflict"):
        subscribe(db, kind, url, authorized=True, now=2 * DAY)
    assert db.execute("SELECT count(*) FROM entries").fetchone()[0] == 2


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize("charset", ["Big5", "CP950", ""])
def test_big5_refill_and_invalid_xml_rejection(db, kind, charset):
    subscribe(db, kind, TARGETS[kind], authorized=True, now=0)
    declaration = f'<?xml version="1.0" encoding="{charset}"?>' if charset else ""
    data = (declaration + xml(kind, (1,)).decode()).encode("cp950")
    headers = {} if charset else {"Content-Type": "application/xml; charset=big5"}
    assert poll(db, Reply(200, headers, data))["added"] == 1
    (entry,) = inventory(db)
    assert entry["title"] == "離線觀測 1" and entry["excerpt"] == "本期節錄"
    for bad in (
        data[:-4],
        data.replace(b"<title>", b"<title>\x81"),
        data.replace(b"<title>", b"<!DOCTYPE title><title>"),
    ):
        assert poll(db, Reply(200, headers, bad), state(db)["due"])["status"] == "parse_error"
        assert list(inventory(db)) == [entry]


@pytest.mark.parametrize(
    "path",
    [
        "/feeds/posts/default?alt=rss&max-results=25",
        "/?cat=5&feed=rss2",
        "/feed.xml?lang=zh",
        "/?feed=atom&lang=zh-TW",
        "/?feed=rss2&tag=python",
        "/?tag=python-news&feed=atom&lang=en",
    ],
)
def test_public_publisher_query_combinations(path):
    url = "https://test.example" + path
    assert source("rss", url).url == url


@pytest.mark.parametrize(
    "query",
    [
        "lang=en&lang=fr",
        "feed=rss&alt=rss",
        "lang=zh%26cat=1",
        "feed=rss2&cat=-1",
        "feed=rss2&tag=python&tag=test",
        "feed=rss2&tag=a%26id%3D1",
        "feed=rss2&tag=../feed",
        "feed=rss2&cat=1&tag=python",
        "tag=python",
        "cat=5",
        "alt=rss&max-results=0",
        "max-results=25",
        "alt=rss&max-results=501",
        "lang=en&url=elsewhere",
        "lang=zh&",
    ],
)
def test_feed_query_rejects_unrelated_or_ambiguous_values(query):
    with pytest.raises(ValueError, match="feed_query"):
        source("rss", "https://test.example/?" + query)


@pytest.mark.parametrize("host", ["feed.test.example", "rss.test.example", "feeds.test.example", "www.test.example"])
@pytest.mark.parametrize("kind,code", [("rss", 301), ("atom", 308)])
def test_native_feed_path_change_keeps_publisher_budget_and_source(db, host, kind, code):
    src = subscribe(db, kind, "https://test.example/rss", authorized=True, now=0)
    other = subscribe(db, kind, f"https://{host}/other", authorized=True, now=1)
    target = f"https://{host}/feed.xml"
    fetch = Mock(side_effect=[Reply(code, {"Location": target}), Reply(200, {"etag": "new"}, xml(kind))])
    limits = Limits(host_day=2)
    result = tick(db, fetch, now=lambda: 0, limits=limits)[0]
    assert result["status"] == "ok" and result["source"] == src.source_id
    assert fetch.call_args.args[:2] == (source(kind, target), {})
    assert state(db)["url"] == src.url and not state(db)["etag"]
    assert claim(db, 1, limits) is None
    assert db.execute("SELECT status FROM sources WHERE id=?", (other.source_id,)).fetchone()[0] == "budget"


@pytest.mark.parametrize("kind,actual", [("rss", "atom"), ("atom", "rss")])
def test_unpolled_format_correction_and_resume_after_clock_step(db, kind, actual):
    url = TARGETS[kind]
    src = subscribe(db, kind, url, authorized=True, now=DAY)
    with pytest.raises(ValueError, match="permission"):
        subscribe(db, actual, url, authorized=False, now=DAY)
    corrected = subscribe(db, actual, url, authorized=True, now=DAY)
    assert corrected.source_id == src.source_id and state(db)["attempts"] == 0
    assert state(db)["kind"] == actual and state(db)["due"] == 0
    set_active(db, src.source_id, False, now=DAY)
    with pytest.raises(ValueError, match="source_kind_conflict"):
        subscribe(db, kind, url, authorized=True, now=DAY)
    assert claim(db, DAY, Limits()) is None
    set_active(db, src.source_id, True, authorized=True, now=DAY)
    assert poll(db, Reply(200, {}, xml(actual)), DAY - 5)["status"] == "ok"
    assert state(db)["attempts"] == 1


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_new_feed_ready_after_clock_step_without_resetting_backoff(db, kind):
    subscribe(db, kind, TARGETS[kind], authorized=True, now=DAY)
    job = claim(db, DAY - 5, Limits())
    assert job and job["kind"] == kind and claim(db, DAY - 6, Limits()) is None
    assert run_job(db, job, lambda *_: Reply(503), now=lambda: DAY)["status"] == "http_503"
    subscribe(db, kind, TARGETS[kind], authorized=True, now=DAY)
    assert claim(db, DAY + MINUTE - 1, Limits()) is None
    assert claim(db, DAY + MINUTE, Limits())


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_maintenance_page_keeps_established_feed_and_retries(db, kind):
    subscribe(db, kind, TARGETS[kind], authorized=True, now=0)
    assert poll(db, Reply(200, {"ETag": "original"}, xml(kind)))["added"] == 2
    before, entries = state(db), list(inventory(db))
    at = before["due"]
    body = b'<html xmlns="http://www.w3.org/1999/xhtml"><body>Maintenance</body></html>'
    for delay in (MINUTE, 2 * MINUTE):
        assert poll(db, Reply(200, {"ETag": "down", "Content-Type": "text/html"}, body), at)["status"] == "wrong_format"
        current = state(db)
        assert current["active"] and current["due"] == at + delay
        assert all(current[k] == before[k] for k in ("last_ok", "cursor", "completed", "etag", "kind"))
        assert list(inventory(db)) == entries
        at += delay
        assert claim(db, at - 1, Limits()) is None
    fetch = Mock(return_value=Reply(200, {}, xml(kind, (1, 2, 3))))
    assert tick(db, fetch, now=lambda: at)[0]["added"] == 1
    assert fetch.call_args.args[1] == {"If-None-Match": "original"}
    assert state(db)["failures"] == 0 and len(list(inventory(db))) == 3
    assert poll(db, Reply(403), state(db)["due"])["status"] == "permission"
    assert not state(db)["active"]


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize("in_xml", [True, False])
@pytest.mark.parametrize(
    "label,codec,title",
    [
        ("GBK", "gbk", "实践指南与数据恢复"),
        ("GB2312", "gb2312", "技术周刊"),
        ("GB18030", "gb18030", "技术周刊𠀀"),
        ("Shift_JIS", "cp932", "障害復旧の設計記録"),
        ("ShiftJIS", "cp932", "技術ブログ"),
        ("iso-8859-1", "latin-1", "Étude du café"),
    ],
)
def test_feed_codec_shared_by_direct_capture_and_refill(db, kind, in_xml, label, codec, title):
    url = "https://journal.example/feed.xml"
    link = "https://journal.example/story"
    if kind == "rss":
        doc = (
            f"<rss><channel><title>{title}</title><item><title>{title}</title><link>{link}</link>"
            "<description>Independent notes about reliable systems.</description></item></channel></rss>"
        )
    else:
        doc = (
            f'<feed xmlns="http://www.w3.org/2005/Atom"><title>{title}</title><entry><title>{title}</title>'
            f'<link href="{link}"/><summary>Independent notes about reliable systems.</summary></entry></feed>'
        )
    declaration = f'<?xml version="1.0" encoding="{label}"?>' if in_xml else ""
    data = (declaration + doc).encode(codec)
    charset = "utf-8" if in_xml else label
    mime = f"application/{kind}+xml"
    headers = {"Content-Type": f'{mime}; charset="{charset}"'}
    feed = Page(200, mime, data, charset=charset)
    assert publisher.feed(feed, url).candidate.title == title
    assert parse.feed(feed, url, link, "excerpt").title == title
    subscribe(db, kind, url, authorized=True, now=0)
    assert poll(db, Reply(200, headers, data))["added"] == 1
    (entry,) = inventory(db)
    assert entry["title"] == title and entry["url"] == link
    bad = (declaration + "<!DOCTYPE rss>" + doc).encode(codec)
    with pytest.raises(Failure, match="invalid_feed"):
        publisher.feed(Page(200, mime, bad, charset=charset), url)
    assert poll(db, Reply(200, headers, bad), state(db)["due"])["status"] == "parse_error"
    if codec != "latin-1":
        bad = data.replace(b"</title>", b"\x81</title>")
        with pytest.raises(Failure, match="invalid_feed"):
            publisher.feed(Page(200, mime, bad, charset=charset), url)
        assert poll(db, Reply(200, headers, bad), state(db)["due"])["status"] == "parse_error"
    assert list(inventory(db)) == [entry]


def test_due_retry_precedes_later_immediate_feeds(db, rss):
    assert poll(db, Reply(503))["status"] == "http_503"
    later = subscribe(db, "atom", TARGETS["atom"], authorized=True, now=MINUTE)
    assert poll(db, Reply(200, {}, xml("rss")), MINUTE)["source"] == rss.source_id
    assert poll(db, Reply(200, {}, xml("atom")), MINUTE)["source"] == later.source_id


@pytest.mark.parametrize(
    "kind,target",
    [
        ("github-releases", "https://github.com/Demo/Project/releases"),
        ("github-releases", "https://github.com/demo/project/releases/"),
        ("github-releases", "https://www.github.com/Demo/Project"),
        ("youtube-channel", f"https://youtube.com/channel/{CHANNEL}"),
        ("youtube-channel", f"https://m.youtube.com/channel/{CHANNEL}"),
        ("youtube-channel", f"https://www.youtube.com/channel/{CHANNEL}/"),
    ],
)
def test_native_subscription_alias_uses_one_source(db, kind, target):
    expected = subscribe(db, kind, TARGETS[kind], authorized=True, now=0)
    assert subscribe(db, kind, target, authorized=True, now=1) == expected
    assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 1
    for bad in (target + "?next=1", target + "/other", target.replace(".com/", ".com.evil/"), target[1:]):
        with pytest.raises(ValueError, match="channel_required|repo_required"):
            source(kind, bad)
    assert source("github-releases", "demo/releases").url.endswith("/demo/releases/releases.atom")


@pytest.mark.parametrize("kind,actual", [("rss", "atom"), ("atom", "rss")])
def test_network_failure_parser_correction_keeps_backoff_and_history(db, kind, actual):
    url = "https://test.example/feed"
    original = subscribe(db, kind, url, authorized=True, now=0)
    failure = Mock(side_effect=OSError("timed out"))
    assert tick(db, failure, now=lambda: 1000)[0]["status"] == "network_error"
    before = state(db)
    with pytest.raises(ValueError, match="poll_permission_required"):
        subscribe(db, actual, url, authorized=False, now=2000)
    assert subscribe(db, actual, url, authorized=True, now=2000).source_id == original.source_id
    assert state(db) == before | {"kind": actual}
    assert claim(db, before["due"] - 1, Limits()) is None
    assert poll(db, Reply(200, {}, xml(actual)), before["due"])["added"] == 2
    assert state(db)["attempts"] == 2
    assert tick(db, failure, now=lambda: DAY)[0]["status"] == "network_error"
    with pytest.raises(ValueError, match="source_kind_conflict"):
        subscribe(db, kind, url, authorized=True, now=DAY)


@pytest.mark.parametrize("tag", ["%E6%8A%80%E8%A1%93", "web-%e6%8a%80術", "技術"])
def test_encoded_feed_tag_validates_once_and_keeps_the_subscription_url(db, tag):
    url = f"https://test.example/?feed=rss2&tag={tag}"
    src = subscribe(db, "rss", url, authorized=True, now=0)
    fetch = Mock(return_value=Reply(200, {}, xml("rss")))
    assert tick(db, fetch, now=lambda: 0)[0]["added"] == 2
    assert src.url == state(db)["url"] == fetch.call_args.args[0].url == url
    for bad in ("a%26cat%3D1", "%2526", "%2F", "%00", "%ZZ", "%E6%8A", "%FF", "a" * 101):
        with pytest.raises(ValueError, match="feed_query"):
            source("rss", url.removesuffix(tag) + bad)


@pytest.mark.parametrize(
    "reply,status",
    [
        (Reply(503, {"Retry-After": "300"}), "http_503"),
        (Reply(429, {"Retry-After": "600"}), "rate_limited"),
        (Reply(200, {}, b"<rss>"), "parse_error"),
        (Reply(302, {"Location": "/other"}), "redirect"),
    ],
)
@pytest.mark.parametrize("resume", [True, False])
def test_before_success_format_correction_keeps_retry_state(db, reply, status, resume):
    url = "https://test.example/feed.xml"
    src = subscribe(db, "rss", url, authorized=True, now=0)
    assert poll(db, reply, 1000)["status"] == status
    if resume:
        set_active(db, src.source_id, False, now=2000)
        with pytest.raises(ValueError, match="source_kind_conflict"):
            subscribe(db, "atom", url, authorized=True, now=2001)
        set_active(db, src.source_id, True, now=3000, authorized=True)
    before = state(db)
    attempts = list(db.execute("SELECT * FROM attempts"))
    fixed = subscribe(db, "atom", url, authorized=True, now=4000)
    assert fixed.source_id == src.source_id and state(db) == before | {"kind": "atom"}
    assert list(db.execute("SELECT * FROM attempts")) == attempts
    if not resume:
        assert claim(db, before["due"] - 1, Limits()) is None
    assert poll(db, Reply(200, {}, xml("atom")), max(4001, before["due"]))["added"] == 2
    with pytest.raises(ValueError, match="source_kind_conflict"):
        subscribe(db, "rss", url, authorized=True, now=DAY)


@pytest.mark.parametrize("old,new", [("/?feed=rss2", "/feed/"), ("/blog/index.xml", "/blog/feed.xml")])
def test_native_alias_rename_cannot_drop_selectors_or_cross_directories(db, old, new):
    src = subscribe(db, "rss", "https://test.example" + old, authorized=True, now=0)
    other = "https://www.test.example"
    fetch = Mock(side_effect=[Reply(301, {"Location": other + new}), Reply(200, {}, xml("rss"))])
    assert tick(db, fetch, now=lambda: 0)[0]["added"] == 2
    assert state(db)["attempts"] == 2 and state(db)["url"] == src.url
    for suffix in ("?lang=en", "/other/feed", "/feed?feed=atom"):
        fetch = Mock(return_value=Reply(308, {"Location": other + suffix}))
        assert tick(db, fetch, now=lambda: state(db)["due"], maximum=1)[0]["status"] == "redirect"
        fetch.assert_called_once()


@pytest.mark.parametrize("host", ["test.example", "www.test.example"])
@pytest.mark.parametrize("selector", ["tag=python", "tag=%E6%8A%80%E8%A1%93", "cat=2", "lang=en"])
def test_wordpress_feed_rename_preserves_selector(db, selector, host):
    subscribe(db, "rss", "https://test.example/?feed=rss2&" + selector, authorized=True, now=0)
    fetch = Mock(return_value=Reply(301, {"Location": f"https://{host}/feed/"}))
    assert tick(db, fetch, now=lambda: 0)[0]["status"] == "redirect"
    fetch.assert_called_once()


@pytest.mark.parametrize(
    "old,new",
    [
        ("/?feed=rss2&tag=rust", "/rss.xml"),
        ("/?feed=rss2&cat=9", "/feed.xml"),
        ("/?feed=rss2&lang=zh", "/atom.xml"),
        ("/?feed=rss2&tag=rust", "/index.xml"),
        ("/blog/?feed=rss&tag=rust", "/blog/feed/"),
        ("/feed?lang=en", "/feed?lang=de"),
        ("/?feed=rss2&tag=rust", "/?feed=rss2&tag=go"),
        ("/?feed=rss2&tag=rust", "/?feed=rss2"),
        ("/?alt=rss&max-results=5", "/rss"),
        ("/?feed=rss", "/feed/atom/"),
    ],
)
def test_subscription_move_cannot_change_scope_even_on_same_host(db, old, new):
    src = subscribe(db, "rss", "https://test.example" + old, authorized=True, now=0)
    fetch = Mock(side_effect=[Reply(301, {"Location": new}), Reply(200, {}, xml("rss"))])
    result = tick(db, fetch, now=lambda: 0)[0]
    assert result["status"] == "redirect" and result["added"] == 0
    fetch.assert_called_once()
    assert not list(inventory(db)) and state(db)["url"] == src.url


@pytest.mark.parametrize(
    "kind,old,new",
    [
        ("rss", "/?feed=rss", "/feed/"),
        ("atom", "/?feed=atom", "/feed/atom/"),
        ("rss", "/?feed=rss2&tag=%E6%8A%80%E8%A1%93", "/?feed=rss2&tag=%e6%8a%80%e8%a1%93"),
        ("rss", "/blog/feed?feed=rss&tag=技術", "/blog/rss.xml?feed=rss&tag=%E6%8A%80%E8%A1%93"),
    ],
)
@pytest.mark.parametrize("host", ["test.example", "www.test.example"])
def test_subscription_move_retains_publisher_query_and_original_id(db, kind, old, new, host):
    src = subscribe(db, kind, "https://test.example" + old, authorized=True, now=0)
    target = f"https://{host}{new}"
    fetch = Mock(side_effect=[Reply(308, {"Location": target}), Reply(200, {}, xml(kind))])
    result = tick(db, fetch, now=lambda: 0)[0]
    assert result["added"] == 2 and result["source"] == src.source_id
    assert state(db)["url"] == src.url and fetch.call_args.args[0].url == target


@pytest.mark.parametrize("first,second", [("rss", "atom"), ("atom", "rss")])
def test_expired_format_change_fences_crashed_attempt_and_keeps_budget(db, first, second):
    limits = Limits()
    src = subscribe(db, first, "https://test.example/feed", authorized=True, now=0)
    job = claim(db, 1000, limits)
    assert job
    expiry = job["lease"]
    with pytest.raises(ValueError, match="source_kind_conflict"):
        subscribe(db, second, src.url, authorized=True, now=expiry - 1)
    assert subscribe(db, second, src.url, authorized=True, now=expiry).source_id == src.source_id
    assert state(db)["lease"] == 0 and state(db)["status"] == "pending"
    attempt = db.execute("SELECT status,ended,bytes FROM attempts").fetchone()
    assert tuple(attempt) == ("expired", expiry, job["limit"])
    reply = Reply(200, {}, xml(first))
    stale = finish_job(db, job, reply, now=lambda: expiry - 1, limits=limits, prepare=None)
    assert stale["status"] == "stale_lease" and not list(inventory(db))
    assert poll(db, Reply(200, {}, xml(second)), expiry)["added"] == 2
    assert state(db)["attempts"] == 2 and state(db)["kind"] == second
