"""Protocol and fault tests. Never dereference any test URLs."""

import os
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote

import pytest
from PIL import Image

from integrated import background, cli, capture
from integrated.storage import open_vm
from keepcore import content, db
from keep_extract import net, parse, publisher, routes, summary
from keep_extract.net import Failure, Page
from keep_extract.parse import Candidate
from keep_extract.publisher import Result
from lab import edit, on_card, register, rss
from subfeed.transport import Reply

URL = "https://paper.example/news/item"
POST = "https://x.com/example/status/20"
BODY = (
    "第一階段的實驗沒有觀察到 23% 的成長，所有組別都未達門檻。第二階段加入另外十個獨立的測站，每天校正儀器。"
    "第三階段的觀察期從七月底延長到十二月底。研究團隊會公開每個月的各站結果。"
    "最後一個階段檢查資料中可能的系統性偏誤，並隨報告公開統計方法。"
)
OTHER = "地點的選擇並不是隨機的，海拔差異可能造成偏差。" + BODY
ARTICLE = f"<html><head><title>研究報告</title></head><body><article><h1>海拔與降雨</h1><p>{BODY}</p><p>{OTHER}</p></article></body></html>"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def stop(*args, **kw):
        pytest.fail("network during offline test")

    monkeypatch.setattr(socket, "getaddrinfo", stop)
    monkeypatch.setattr(socket.socket, "connect", stop)
    mask = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(mask)


@pytest.fixture
def tmp_path():
    with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
        yield Path(folder)


def command(path, *args, raw=b"") -> dict[str, Any]:
    return cli.run(path, cli.parser().parse_args([str(s) for s in args]), raw)


@pytest.fixture
def vm(tmp_path):
    folder = tmp_path / "new"
    command(folder, "init")
    scope = cli.bound(folder)
    return folder, scope


def save(folder, url=URL):
    return command(folder, "add", raw=url.encode())["item_id"]


def page(raw=ARTICLE):
    return Page(200, "text/html", raw.encode())


class Stub:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def read(self, path, **kw):
        self.calls.append(path)
        if isinstance(self.response, Failure):
            raise self.response
        return self.response

    def follow(self, url, obj):
        return url, self.read(url)


@pytest.mark.parametrize(
    "url,kind,key",
    [
        ("https://facebook.com/share/r/X12/", "share", "/share/r/X12"),
        ("https://www.facebook.com/test/videos/23/", "video", "23"),
        ("https://instagram.com/reel/Object/", "video", "Object"),
        ("https://instagram.com/p/Object", "post", "Object"),
        ("https://twitter.com/i/web/status/20", "post", "20"),
        ("https://youtu.be/abcdefghijk?t=60", "video", "abcdefghijk"),
        ("https://youtube.com/watch?v=abcdefghijk&t=32", "video", "abcdefghijk"),
        ("https://youtube.com/shorts/abcdefghijk", "video", "abcdefghijk"),
        ("https://threads.net/@a/post/Item", "post", "Item"),
        ("https://threads.com/@a/post/Item", "post", "Item"),
        ("https://reddit.com/r/sub/comments/abc/slug/", "post", "abc"),
        ("https://reddit.com/r/sub/comments/abc/slug/def/", "comment", "def"),
    ],
)
def test_identity(url, kind, key):
    obj = routes.target(url)
    assert (obj.kind, obj.key) == (kind, key)
    with pytest.raises(Failure, match="link_only"):
        net.destination(url)
    with pytest.raises(Failure, match="approval_required"):
        routes.acquire(Stub(None), url, {})


@pytest.mark.parametrize(
    "url",
    [
        "https://instagram.com/p/Ab",
        "https://threads.net/@anna/post/Ab",
        "https://facebook.com/name/posts/Ab",
        "https://youtube.com/shorts/abcdefghijk",
        "https://reddit.com/r/r/comments/abc/slug/xx/",
        "https://x.com/example/status/20",
    ],
)
def test_official_focal_only(url):
    row: dict[str, Any] = dict(
        permalink=url,
        permalink_url=url,
        caption=BODY,
        message=BODY,
        text=BODY,
        username="anna",
        complete=True,
        transcript=BODY,
        videoId="abcdefghijk",
        kind="t1",
        data=dict(id="xx", author="anna", body=BODY),
        replies=["wrong"],
    )
    if "x.com/" in url:
        row.update(
            data=dict(id="20", text=BODY, author_id="1"),
            includes=dict(users=[dict(id="1", username="example", protected=False)]),
        )
    result = routes.acquire(Stub(None), url, {"allow": True, "official": row})
    assert result.candidate.body == BODY and result.origin == "official"


def test_fxembed_gated_and_non_recursive():
    post: dict[str, Any] = dict(
        type="status", id="20", url=POST, text=BODY, author={"screen_name": "example"}, quote={"text": "wrong"}
    )
    allowed = dict(allow=True, public=True, disclosed=True, relay=True)

    def stub():
        return Stub(Page(200, "application/json", db.encode({"code": 200, "status": post}).encode()))

    for key in allowed:
        client = stub()
        with pytest.raises(Failure):
            routes.acquire(client, POST, {**allowed, key: False})
        assert client.calls == []
    for url in (POST + "?private=1", POST + "#text", "https://twitter.com/i/web/status/20"):
        client = stub()
        with pytest.raises(Failure, match="relay_not_authorized"):
            routes.acquire(client, url, allowed)
        assert client.calls == []
    client = stub()
    result = routes.acquire(client, POST, allowed)
    assert client.calls == ["https://api.fxtwitter.com/2/status/20"]
    assert result.candidate.body == BODY and result.origin == "fxembed"
    for changes in (dict(id="21"), dict(author={"screen_name": "other"}), dict(truncated=True), dict(text=BODY + "…")):
        before = post.copy()
        post.update(changes)
        with pytest.raises(Failure):
            routes.acquire(stub(), POST, allowed)
        post.update(before)
    denied = Stub(Failure("forbidden", 403))
    with pytest.raises(Failure, match="forbidden"):
        routes.acquire(denied, POST, {**allowed, "publisher": True})
    assert denied.calls == [POST]


@pytest.mark.parametrize("reason", ["deleted", "private", "blocked", "suspended", "unavailable"])
def test_fxembed_tombstone_is_terminal(reason):
    data = db.encode({"code": 200, "status": {"type": "tombstone", "reason": reason}}).encode()
    client = Stub(Page(200, "application/json", data))
    with pytest.raises(Failure) as stopped:
        routes.acquire(client, POST, dict(allow=True, public=True, relay=True, disclosed=True))
    assert stopped.value.code == ("gone" if reason == "deleted" else "restricted")
    assert capture.retry_at(stopped.value, 1, db.now()) == 0
    assert client.calls == ["https://api.fxtwitter.com/2/status/20"]


def test_fxembed_authorized_fallback_and_revoke(vm, monkeypatch):
    folder, scope = vm
    item = save(folder, POST)
    path = folder / ("capture-" + db.digest(item.encode()) + ".json")
    grant = dict(
        allow=True,
        public=True,
        relay=True,
        disclosed=True,
        item=item,
        expires_ms=db.now() + 60000,
        url_sha256=db.digest(POST.encode()),
        destination=command(folder, "status")["sync_generation"],
        official=dict(
            data=dict(id="20", text="…", author_id="1"),
            includes=dict(users=[dict(id="1", username="example", protected=False)]),
        ),
    )
    db.write_private(path, db.encode(grant).encode())
    sent = []

    def reply(url, host, *, policy):
        assert policy == url.endswith("/robots.txt")
        assert host == "api.fxtwitter.com"
        sent.append(url)
        if url.endswith("/robots.txt"):
            return Page(200, "text/plain", b"User-agent: *\nAllow: /")
        post = dict(type="status", id="20", url=POST, text=BODY, author={"screen_name": "example"})
        return Page(200, "application/json", db.encode({"code": 200, "status": post}).encode())

    for name in ("https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(net, "_get", reply)
    assert capture.drain(folder, scope) == 2
    assert sent == ["https://api.fxtwitter.com/robots.txt", "https://api.fxtwitter.com/2/status/20"]
    detail = command(folder, "detail", item)
    assert detail["evidence"]["origin"] == "fxembed" and detail["provenance"]["method"] == "fxembed-v2"
    assert detail["content"] == BODY and detail["local_summary"] and not command(folder, "muse-pending")["items"]
    path.unlink()
    revoked = command(folder, "detail", item)
    assert revoked["capture"]["reason"] == "permission_changed" and not revoked["summary"] and not revoked["content"]


def test_no_false_video_or_comment():
    with pytest.raises(Failure, match="incomplete_post"):
        routes.official(
            routes.target("https://youtu.be/abcdefghijk"),
            dict(videoId="abcdefghijk", description=BODY, transcript=BODY),
        )
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.official(
            routes.target("https://youtu.be/abcdefghijk"), dict(videoId="other", transcript=BODY, complete=True)
        )
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.official(
            routes.target("https://reddit.com/r/s/comments/a/title/b/"),
            dict(kind="t3", data=dict(id="a", selftext=BODY)),
        )


def test_dynamic_shell_and_no_wall_fallback():
    calls = []

    def render(url, original, *, dynamic, **kwargs):
        calls.append(dynamic)
        return page(), b"" if dynamic else b"preview"

    shell = page("<html><body><script>render()</script></body></html>")
    result = routes.acquire(Stub(shell), URL, {}, render=render)
    assert result.source["method"] == "browser" and result.cover_kind == "screenshot"
    assert calls == [True, False]
    for guard in (
        "<title>Login</title>",
        '<meta name="robots" content="noarchive">',
        '<link rel="canonical" href="/other">',
        '<input type="password">',
    ):
        raw = f"<html><head>{guard}</head><body><script>render()</script></body></html>"
        with pytest.raises(Failure):
            routes.acquire(Stub(page(raw)), URL, {}, render=render)
    assert calls == [True, False]


def test_og_first_and_ugly_image_fallback():
    hint = '<meta property="og:url" content="' + URL + '"><meta property="og:image" content="/photo.png">'
    html = page(ARTICLE.replace("</head>", hint + "</head>"))
    for good in (True, False):
        out = BytesIO()
        pic = Image.effect_noise((640, 400), 60) if good else Image.new("RGB", (640, 400), "white")
        pic.save(out, "PNG")
        client = Stub(Page(200, "image/png", out.getvalue()))
        client.follow = lambda url, obj: (URL, html)
        result = routes.acquire(client, URL, {}, render=lambda *args, **kwargs: (html, b"screen"))
        assert result.cover_kind == ("og" if good else "screenshot")
        assert result.cover
    assert not publisher.image_hint(
        publisher.document(page(ARTICLE.replace("</head>", hint.replace("photo", "logo") + "</head>"))), URL
    )


def test_issue_and_entry():
    def entry(i):
        return f'<entry><id>e{i}</id><link href="/{i}"/><title>研究報告 {i}</title><content>{BODY}</content></entry>'

    def atom(rows):
        return Page(
            200,
            "application/atom+xml",
            f'<feed xmlns="{publisher.ATOM[1:-1]}"><title>每週摘要</title>{rows}</feed>'.encode(),
        )

    issue = publisher.feed(atom(entry(1) + entry(2)), URL)
    assert issue.candidate.level == 3 and issue.source["used"] == 2
    one = publisher.feed(atom(entry(1) + entry(2)), URL + "#e2")
    assert one.source["entries"][0]["id"] == "e2" and one.candidate.body == BODY
    with pytest.raises(Failure, match="ambiguous_entry"):
        publisher.feed(atom(entry(1) * 2), URL)
    with pytest.raises(Failure, match="feed_miss"):
        publisher.feed(atom(entry(1)), URL + "#e2")
    assert publisher.feed(atom(entry(1).replace("content", "summary")), URL).candidate.level == 1


def test_exact_short_and_negation():
    assert summary.extract("一個沒有壓縮空間的短句。", 2) is None
    local = summary.extract(BODY, 2)
    assert local and len(local["summary"]) < len(BODY)
    assert all(q in BODY for q in local["quotes"]) and "沒有觀察到 23%" in local["summary"]


def test_transaction_fence_retry_restart_and_muse(vm, monkeypatch):
    folder, scope = vm
    clock = [db.now() + 10000]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    item = save(folder)
    assert command(folder, "save", raw=URL.encode())["item_id"] == item
    assert command(folder, "status")["pending"]["total"] == 0
    lost = capture.claim(folder, scope)
    assert lost and not capture.claim(folder, scope)
    clock[0] += capture.LEASE + 1
    job = capture.claim(folder, scope)
    assert job and capture.finish(folder, scope, lost, error=Failure("gone", 410)) == "stale"
    assert (
        capture.finish(folder, scope, job, error=Failure("rate_limited", 429, retry_after="600"), requests=1) == "retry"
    )
    other = save(folder, URL + "2")
    assert not capture.claim(folder, scope)
    clock[0] += 600_001
    # The other item predates the retry. Neither one is lost behind the cooldown.
    job = capture.claim(folder, scope)
    assert job and job["item"] == other
    capture.finish(folder, scope, job, error=Failure("forbidden", 403))
    job = capture.claim(folder, scope)
    assert job and job["item"] == item
    with open_vm(folder, scope) as host:
        host.submit(edit("rename", item, 1, "title", 1, "我的標題"))
    assert capture.finish(folder, scope, job, Result(Candidate("article", "自動標題", BODY))) == "pending"
    job = capture.claim(folder, scope)
    assert job and job["stage"] == "summary"
    assert capture.process(folder, scope, job) == "complete"
    with open_vm(folder, scope) as host:
        card = host.read("detail", id=item)
        assert card["title"] == "我的標題" and card["local_summary"] and not card["analysis"]
        assert card["rev_seq"] == 2 and card["content_rev"] == 2
        ai = dict(content_rev=2, summary="繁中分析", detail="補充", quotes=[BODY[:16]])
        host.evidence("model", item, 2, "analysis", ai, observed_ms=clock[0])
        after = host.read("detail", id=item)
        assert after["local_summary"] == card["local_summary"] and after["summary"] == "繁中分析"
        host.evidence(
            "new",
            item,
            3,
            "document",
            dict(origin="publisher", rights="full", kind="article", obtained_at_ms=clock[0], body=OTHER),
            observed_ms=clock[0],
        )
        current = host.read("detail", id=item)
        assert current["summary"] is None and current["local_summary"] is None


def test_deletion_revocation_and_transfer(vm, tmp_path, monkeypatch):
    folder, scope = vm
    at = db.now()
    monkeypatch.setattr(db, "now", lambda: at)
    monkeypatch.setattr("keepcore.sync.now", lambda: at)
    item = save(folder)
    job = capture.claim(folder, scope)
    assert job
    with open_vm(folder, scope) as host:
        host.submit(edit("del", item, 1, "delete", 2))
        host.submit(edit("restore", item, 2, "restore", 3))
    at -= 5
    result = Result(Candidate("article", "報告", BODY))
    assert capture.finish(folder, scope, job, result) == "stale"
    job = capture.claim(folder, scope)
    assert job
    backup = tmp_path / "move.okvm"
    sha = command(folder, "handoff", backup)["sha256"]
    assert capture.process(folder, scope, job, fetch=lambda *args, **kwargs: result) == "stale"
    new = tmp_path / "other"
    command(new, "restore", backup, "--identity", folder / cli.SCOPE_FILE, "--sha256", sha)
    with pytest.raises(db.Invalid):
        capture.claim(new, scope)
    command(new, "activate", "--sha256", sha)
    assert capture.finish(new, scope, job, result) == "stale"
    assert command(new, "status")["capture"]["pending"] == 1


def test_summary_retry_does_not_refetch(vm, monkeypatch):
    folder, scope = vm
    item = save(folder)
    job = capture.claim(folder, scope)
    capture.finish(folder, scope, job, Result(Candidate("article", "報告", BODY)))
    job = capture.claim(folder, scope)
    assert job and job["stage"] == "summary"
    assert capture.finish(folder, scope, job, error=Failure("summary_failed")) == "retry"
    card = command(folder, "detail", item)
    assert card["content"] == BODY and card["summary"] is None
    monkeypatch.setattr(db, "now", lambda: card["capture"]["next_ms"] + 1)
    job = capture.claim(folder, scope)
    assert job and job["stage"] == "summary"
    assert capture.process(folder, scope, job) == "complete"
    assert command(folder, "detail", item)["summary_method"] == "extractive-v1"


def test_backoff_date_and_stops():
    now = 1700000000000
    when = format_datetime(datetime.fromtimestamp(now / 1000 + 3600, timezone.utc))
    assert capture.retry_at(Failure("upstream", 503, retry_after=when), 1, now) == now + 3600000
    for status in (401, 403, 410, 451):
        assert capture.retry_at(Failure("denied", status), 1, now) == 0
    assert capture.retry_at(Failure("gone", 404), 1, now) > now
    assert capture.retry_at(Failure("gone", 404), 2, now) == 0
    assert capture.retry_at(Failure("dns"), 7, now) == 0


def test_grant_resume_expiry_and_restored_snapshot(vm, tmp_path, monkeypatch):
    folder, scope = vm
    # A remote receipt has no local paste and must still wait for the host grant.
    item = command(
        folder, "receive", "--destination", command(folder, "status")["sync_generation"],
        raw=db.encode({"request_id": "remote", "url": POST}).encode(),
    )["item_id"]
    assert capture.drain(folder, scope) == 1
    blocked = command(folder, "detail", item)
    assert blocked["capture"]["reason"] == "approval_required" and not blocked["capture"]["requests"]
    path = folder / ("capture-" + db.digest(item.encode()) + ".json")
    expires = db.now() + 60000
    grant = dict(
        allow=True,
        expires_ms=expires,
        item=item,
        url_sha256=db.digest(POST.encode()),
        destination=command(folder, "status")["sync_generation"],
        official=dict(
            data=dict(id="20", text=BODY, author_id="1"),
            includes=dict(users=[dict(id="1", username="example", protected=False)]),
        ),
    )
    db.write_private(path, db.encode(grant).encode())
    at = db.now()
    monkeypatch.setattr(db, "now", lambda: at)
    assert command(folder, "detail", item)["capture"]["next_ms"] == 0
    at -= 5
    assert capture.drain(folder, scope) == 2
    card = command(folder, "detail", item)
    assert card["local_summary"] and card["evidence"]["origin"] == "official"
    assert card["capture"]["fetch_attempts"] == 2 and not command(folder, "muse-pending")["items"]
    snapshot = tmp_path / "test.okvm"
    sha = command(folder, "backup", snapshot)["sha256"]
    new = tmp_path / "copy"
    command(new, "restore", snapshot, "--identity", folder / cli.SCOPE_FILE, "--sha256", sha)
    command(new, "activate", "--sha256", sha)
    assert not command(new, "detail", item)["content"]
    monkeypatch.setattr(db, "now", lambda: expires)
    current = command(folder, "detail", item)
    assert current["capture"]["reason"] == "permission_changed" and not current["summary"]
    assert not current["content"] and current["content_rev"] > card["content_rev"]
    with open_vm(folder, scope) as host:
        assert not host.authority.execute("SELECT 1 FROM evidence WHERE body!=''").fetchone()


def test_revoke_before_relay(vm, monkeypatch):
    folder, scope = vm
    for name in ("https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    item = save(folder, POST)
    path = folder / ("capture-" + db.digest(item.encode()) + ".json")
    grant = dict(
        allow=True,
        public=True,
        disclosed=True,
        relay=True,
        item=item,
        expires_ms=db.now() + 60000,
        url_sha256=db.digest(POST.encode()),
        destination=command(folder, "status")["sync_generation"],
    )
    db.write_private(path, db.encode(grant).encode())
    job = capture.claim(folder, scope)
    assert job and job["approval"]
    path.unlink()
    assert capture.process(folder, scope, job) == "stale"
    assert command(folder, "detail", item)["capture"]["reason"] == "permission_changed"


def test_muse_bridge_and_progressive_cards(vm):
    folder, scope = vm
    item = save(folder)
    assert not command(folder, "muse-pending")["items"]
    job = capture.claim(folder, scope)
    result = Result(Candidate("article", "研究報告", BODY), cover=b"screen", cover_kind="screenshot")
    assert capture.finish(folder, scope, job, result) == "pending"
    with open_vm(folder, scope) as host:
        before = host.deck("first", now=db.now())["items"][0]
        assert before["cover"] and not before["summary"]
    assert capture.drain(folder, scope) == 1
    pending = command(folder, "muse-pending")
    assert pending["items"] == [dict(item_id=item, content_rev=2)]
    local = command(folder, "detail", item)["local_summary"]
    with open_vm(folder, scope) as host:
        assert host.deck("first", now=db.now())["items"][0]["summary"] == local["summary"]

    def submit(destination, version=2, quote=BODY[:18]):
        raw = db.encode(
            dict(
                item_id=item,
                destination=destination,
                analysis=dict(content_rev=version, summary="繁中重點", detail="細節", quotes=[quote]),
            )
        ).encode()
        return command(folder, "muse-result", raw=raw)

    dest = pending["destination"]
    for wrong in (("other", 2, BODY[:18]), (dest, 1, BODY[:18]), (dest, 2, "錯誤引文")):
        with pytest.raises(db.Invalid):
            submit(*wrong)
    assert not submit(dest)["replayed"] and submit(dest)["replayed"]
    card = command(folder, "detail", item)
    assert card["local_summary"] == local and card["summary_method"] == "muse"
    assert card["rev_seq"] == 1 and not command(folder, "muse-pending")["items"]


def test_authorized_captions_share_carousel():
    video = "https://facebook.com/reel/123"
    share = "https://facebook.com/share/r/short"
    data: dict[str, Any] = dict(
        permalink_url=video,
        share_url=share,
        complete=True,
        captions=dict(video_id="123", cues=[dict(start_ms=100, text=BODY), dict(start_ms=5000, text=OTHER)]),
    )
    result = routes.acquire(Stub(None), share, dict(allow=True, official=data))
    assert result.candidate.kind == "transcript" and result.candidate.body == BODY + "\n" + OTHER
    assert result.source["object_id"] == "123"
    data["captions"]["video_id"] = "124"
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.acquire(Stub(None), share, dict(allow=True, official=data))
    album = "https://www.instagram.com/p/Ab/"
    slides = [dict(index=i, parent="Ab", type="IMAGE", text=text) for i, text in enumerate([BODY, OTHER], 1)]
    post = dict(permalink=album, complete=True, media_type="CAROUSEL_ALBUM", slides=slides, slide_count=2)
    result = routes.official(routes.target(album), post)
    assert result.candidate.level == 3 and result.candidate.body == BODY + "\n\n" + OTHER
    slides.reverse()
    with pytest.raises(Failure, match="slides_required"):
        routes.official(routes.target(album), post)


def test_proxy_and_offsite_redirect(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    client = routes.Client()
    with pytest.raises(Failure, match="proxy_required"):
        client.follow(URL, None)
    assert not client.requests

    def away(*args, **kwargs):
        raise Failure("redirect", 302, location="https://other.example/post")

    monkeypatch.setattr(client, "read", away)
    with pytest.raises(Failure, match="cross_site_redirect"):
        client.follow(URL, None)


def test_duplicate_cover_and_feed_excerpt():
    hint = f'<meta property="og:url" content="{URL}"><meta property="og:image" content="/photo.png">'
    html = page(ARTICLE.replace("</head>", hint + "</head>"))
    out = BytesIO()
    Image.effect_noise((640, 400), 60).save(out, "PNG")

    class Duplicate(Stub):
        def follow(self, url, obj):
            return url, html

        def duplicate(self, digest):
            return True

    result = routes.acquire(
        Duplicate(Page(200, "image/png", out.getvalue())), URL, {}, render=lambda *args, **kwargs: (html, b"shot")
    )
    assert result.cover_kind == "screenshot" and result.source["og_reason"] == "duplicate_image"
    rss = Page(
        200,
        "application/rss+xml",
        f"""<rss><channel><title>每週摘要</title>
          <item><title>研究報告</title><guid>id1</guid><link>{URL}</link><description>{BODY}</description></item>
          </channel></rss>""".encode(),
    )

    class Feed(Stub):
        def follow(self, url, obj):
            self.calls.append(url)
            return url, page() if url == URL else rss

    client = Feed(None)
    src = "https://paper.example/rss"
    assert routes.acquire(client, src, {}).candidate.level == 1 and client.calls == [src]
    result = routes.acquire(client, src + "#id1", {}, render=lambda *args, **kwargs: (html, b"shot"))
    assert result.candidate.level == 3 and result.source["entry_id"] == "id1"
    assert client.calls == [src, src, URL]


def test_process_death_before_wake_and_after_claim(vm, monkeypatch):
    folder, scope = vm
    script = """
import os,sys
from pathlib import Path
from integrated import capture,cli
folder=Path(sys.argv[1])
if sys.argv[2]=='intake':
    assert cli.run(folder,cli.parser().parse_args(['add',sys.argv[3]]))['status']=='saved'
else:
    assert capture.claim(folder,cli.bound(folder))
os._exit(86)
"""
    for phase in ("intake", "claim"):
        p = subprocess.run(
            [sys.executable, "-B", "-c", script, str(folder), phase, URL],
            timeout=30,
            cwd=Path(__file__).resolve().parents[1],
        )
        assert p.returncode == 86
    item = save(folder)
    info = command(folder, "detail", item)["capture"]
    assert info["state"] == "running" and info["fetch_attempts"] == 1
    monkeypatch.setattr(db, "now", lambda: info["next_ms"] + 1)
    job = capture.claim(folder, scope)
    assert job and job["item"] == item and job["attempts"] == 2
    assert capture.finish(folder, scope, job, Result(Candidate("article", "研究報告", BODY))) == "pending"
    assert capture.drain(folder, scope) == 1
    assert command(folder, "status")["library"] == 1 and command(folder, "detail", item)["summary"]


def test_failed_intake_is_atomic_and_503_recovers(vm, monkeypatch):
    folder, scope = vm
    with open_vm(folder, scope) as host:
        host.authority.execute("""CREATE TRIGGER fail_capture BEFORE INSERT ON captures BEGIN
                                SELECT RAISE(ABORT,'simulate full disk'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction(host.authority):
                content.save(host.authority, "lost", {"url": URL})
        assert not host.authority.execute("SELECT 1 FROM items WHERE id='lost'").fetchone()
        host.authority.execute("DROP TRIGGER fail_capture")
    item = save(folder)
    job = capture.claim(folder, scope)
    assert capture.finish(folder, scope, job, error=Failure("upstream", 503), requests=1) == "retry"
    other = save(folder, "https://other.example/news")
    job = capture.claim(folder, scope)
    assert job and job["item"] == other
    capture.finish(folder, scope, job, error=Failure("gone", 410))
    info = command(folder, "detail", item)["capture"]
    monkeypatch.setattr(db, "now", lambda: info["next_ms"] + 1)
    job = capture.claim(folder, scope)
    assert job and job["item"] == item
    assert capture.finish(folder, scope, job, Result(Candidate("article", "研究報告", BODY))) == "pending"
    assert capture.drain(folder, scope) == 1 and command(folder, "detail", item)["summary"]


def test_robots_redirect_never_becomes_article(monkeypatch):
    for name in ("https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)

    def redirect(url, host, *, policy):
        assert policy and url.endswith("/robots.txt")
        raise Failure("redirect", 302, location=URL)

    monkeypatch.setattr(net, "_get", redirect)
    client = routes.Client()
    with pytest.raises(Failure, match="robots_redirect"):
        client.follow(URL, None)
    assert client.requests == 1


def test_lease_budget_and_optional_image_cooldown(vm, monkeypatch):
    folder, scope = vm
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    item = save(folder)
    for _ in range(len(capture.BACKOFF) + 1):
        assert capture.claim(folder, scope)
        clock[0] += capture.LEASE + 1
    assert not capture.claim(folder, scope)
    assert command(folder, "detail", item)["capture"]["reason"] == "lease_exhausted"
    second = save(folder, URL + "2")
    job = capture.claim(folder, scope)
    result = Result(Candidate("article", "研究報告", BODY))
    assert (
        capture.finish(folder, scope, job, result, requests=3, throttle=Failure("rate_limited", 429, retry_after="900"))
        == "pending"
    )
    save(folder, URL + "3")
    assert capture.drain(folder, scope) == 1
    assert command(folder, "detail", second)["summary"]
    assert command(folder, "status")["capture"]["next_ms"] == clock[0] + 900000


@pytest.mark.parametrize("revoke", ["expire", "remove"])
def test_revoked_frozen_handoff_is_readable_redacted_and_cancellable(vm, tmp_path, monkeypatch, revoke):
    folder, scope = vm
    item = save(folder, POST)
    grant = folder / ("capture-" + db.digest(item.encode()) + ".json")
    expires = db.now() + 60000
    policy = dict(
        item=item,
        url_sha256=db.digest(POST.encode()),
        allow=True,
        expires_ms=expires,
        destination=command(folder, "status")["sync_generation"],
    )
    db.write_private(grant, db.encode(policy).encode())
    job = capture.claim(folder, scope)
    result = Result(Candidate("post", "Licensed title", BODY), "official", cover=b"licensed", cover_kind="og")
    assert capture.finish(folder, scope, job, result) == "pending"
    assert capture.drain(folder, scope) == 1
    assert command(folder, "detail", item)["summary"]
    meta = command(folder, "handoff", tmp_path / "move.okvm")
    source = folder / "core" / db.FILE
    before = db.digest(source.read_bytes())
    if revoke == "expire":
        monkeypatch.setattr(db, "now", lambda: expires)
    else:
        grant.unlink()
    hid = meta["handoff_id"]
    assert command(folder, "status")["handoff_id"] == hid
    assert not command(folder, "pending")["items"] and not command(folder, "failures")["items"]
    with pytest.raises(db.Invalid, match="handoff_read_only"):
        save(folder)
    with pytest.raises(db.Invalid, match="handoff_mismatch"):
        command(folder, "cancel-handoff", "--confirm-no-active-copy", "different")
    with pytest.raises(db.Invalid, match="no_cover"):
        command(folder, "cover", item)
    for n in (1, 2):
        path = tmp_path / f"copy{n}.okvm"
        digest = command(folder, "backup", path)["sha256"]
        assert digest != meta["sha256"]
        assert BODY.encode() not in path.read_bytes() and b"Licensed title" not in path.read_bytes()
    assert (tmp_path / "copy1.okvm").read_bytes() == (tmp_path / "copy2.okvm").read_bytes()
    assert db.digest(source.read_bytes()) == before
    for active in (False, True):
        if active:
            assert command(folder, "cancel-handoff", "--confirm-no-active-copy", hid)["active"]
        card = command(folder, "detail", item)
        assert not any(card[k] for k in ("content", "summary", "cover", "local_summary"))
        assert card["url"] == POST and card["capture"]["reason"] == "permission_changed"
    assert save(folder)


@pytest.mark.parametrize("stage", ["fetch", "summary"])
@pytest.mark.parametrize("move", ["handoff", "backup", "cancel"])
def test_move_refunds_one_reservation_and_fences_old_worker(vm, tmp_path, stage, move):
    folder, scope = vm
    item = save(folder)
    job = capture.claim(folder, scope)
    if stage == "summary":
        assert capture.finish(folder, scope, job, Result(Candidate("article", "Study", BODY))) == "pending"
        job = capture.claim(folder, scope)
    assert job and job["stage"] == stage
    path = tmp_path / "copy.okvm"
    meta = command(folder, "backup" if move == "backup" else "handoff", path)
    if move == "cancel":
        command(folder, "cancel-handoff", "--confirm-no-active-copy", meta["handoff_id"])
        dest = folder
    else:
        dest = tmp_path / "restored"
        command(dest, "restore", path, "--identity", folder / cli.SCOPE_FILE, "--sha256", meta["sha256"])
        command(dest, "activate", "--sha256", meta["sha256"])
    status = command(dest, "detail", item)["capture"]
    assert (status["state"], status["attempts"], status["fetch_attempts"]) == ("pending", 0, int(stage == "summary"))
    next_job = capture.claim(dest, scope)
    assert next_job and next_job["attempts"] == 1 and next_job["stage"] == stage
    assert next_job["lease"] > job["lease"]
    assert capture.finish(dest, scope, job, error=Failure("denied")) == "stale"
    if move != "cancel":
        command(dest, "activate", "--sha256", meta["sha256"])
    assert command(dest, "detail", item)["capture"]["state"] == "running"


@pytest.mark.parametrize("tag", ["og", "canonical", "both"])
def test_tracking_comparison_preserves_real_query_and_raw_url(vm, tag):
    url = URL + "?id=11&utm_source=feed&id=12&UTM_medium=social"
    declared = URL + "?id=11&id=12"
    hints = ""
    if tag != "canonical":
        hints += f'<meta property="og:url" content="{declared}">'
    if tag != "og":
        hints += f'<link rel="canonical" href="{declared}">'
    raw = ARTICLE.replace("</head>", hints + "</head>")
    assert publisher.article(page(raw), url).candidate.level == 3
    for other in (URL, URL + "?id=12&id=11", declared + "&v=2", declared.replace("paper.", "else.")):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace(declared, other)), url)
    folder, _ = vm
    item = save(folder, url)
    card = command(folder, "detail", item)
    assert card["url"] == card["canonical_url"] == url


@pytest.mark.parametrize(
    "form",
    [
        '<footer><form><p>Newsletter</p><input type="email"><button>Sign up</button></form></footer>',
        "<aside><form><h3>Sign up for updates</h3></form></aside>",
        "<nav><form><button>Log in</button></form></nav>",
        "<form><p>Newsletter</p><button>註冊</button></form>",
        "<form><button>登入</button></form>",
        "<form><button>Sign in</button></form>",
        "<footer><form><noscript>Enable JavaScript to submit</noscript></form></footer>",
        "<form><script>const message = 'Login required'</script><button>Subscribe</button></form>",
        "<form><style>label::after { content: 'Login required' }</style></form>",
        "<form><template>Verify you are human</template><span hidden>Login required</span></form>",
        '<form aria-hidden="true"><input type="submit" value="Sign in to keep reading"></form>',
        '<form><div aria-hidden="TRUE">Subscription required</div></form>',
        '<div hidden><form><input type="password">Subscription required</form></div>',
        '<form><input type="hidden" value="Sign-in required"><input type="email"></form>',
        "<form>Subscribe to read our weekly newsletter</form>",
    ],
)
def test_public_article_ignores_optional_account_forms(form):
    expected = publisher.article(page(), URL).candidate
    raw = (
        ARTICLE.replace("</article>", form + "</article>")
        if form.startswith("<form>")
        else ARTICLE.replace("</body>", form + "</body>")
    )
    assert expected.level == 3
    assert publisher.article(page(raw), URL).candidate == expected


def test_capture_with_footer_signup_keeps_article_and_summary(vm, monkeypatch):
    folder, scope = vm
    item = save(folder)
    raw = ARTICLE.replace("</body>", "<footer><form><button>Sign up</button></form></footer></body>")
    monkeypatch.setattr(routes.Client, "follow", lambda self, url, obj: (url, page(raw)))
    monkeypatch.setattr("keep_extract.browser.render", lambda *args, **kwargs: (None, b""))
    assert capture.drain(folder, scope) == 2
    card = command(folder, "detail", item)
    assert card["capture"]["state"] == "complete" and card["evidence_level"] == "L3"
    assert card["title"] == "海拔與降雨" and BODY in card["content"] and card["local_summary"]


@pytest.mark.parametrize("label", ["Subscribe", "Sign up", "註冊", "Log in"])
def test_newsletter_is_excluded_but_access_controls_and_truncation_still_apply(label):
    first = "First paragraph describing an important engineering tradeoff in local-first sync engines."
    second = "Second paragraph describing why durable journals and atomic renames prevent partial state corruption."
    form = (
        '<form action="/subscribe"><p>Newsletter promotion</p><input type="email">'
        f"<span hidden>Login required</span><button>{label}</button></form>"
    )
    note = f"<html><body><article><h1>Tech note</h1><p>{first}</p>{form}<p>{second}</p></article></body></html>"
    result = publisher.article(page(note), URL)
    assert result.source["method"] == "paragraphs" and result.candidate.level == 3
    assert result.candidate.body == first + "\n" + second
    assert (
        "Newsletter"
        not in publisher.article(page(ARTICLE.replace("</article>", form + "</article>")), URL).candidate.body
    )
    for partial in (note.replace(second, second + "…"), note.replace("</html>", ""), note.replace(second, first)):
        assert publisher.article(page(partial), URL).candidate.level < 3


@pytest.mark.parametrize(
    "control",
    [
        '<input type="Password">',
        "Subscribe to continue",
        "登入後閱讀",
        "註冊後閱讀",
        "登入才能查看",
        "<span>Sign up</span><span>to read</span>",
        "<button>Log in to view</button>",
        '<input type="submit" value="Sign in to keep reading">',
        '<input type="SUBMIT" value="Sign in to keep reading">',
        '<input type="BuTtOn" value="Subscription required">',
        '<input type=" PASSWORD ">',
        '<input type="email">Subscription required',
        "Subscription is required",
        "Sign-in required",
        "Sign-in is required",
        "Subscribe to keep reading",
        "Subscribe to read our weekly newsletter. Subscription required",
        "<span>Subscribe</span><span>to keep reading</span>",
        "Sign in<script>ignored</script> to keep reading",
        "Login required",
        "Verify you are human",
    ],
)
def test_form_with_access_restriction_still_blocks_public_looking_prose(control):
    form = f"<form><p>Members</p><div>{control}</div><button>Sign up</button></form>"
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", form + "</article>")), URL)


def test_long_retry_heartbeat_never_opens_vm_and_wake_interrupts_wait(monkeypatch):
    clock = [1000]
    waits = []
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(background, "open_vm", lambda *_: pytest.fail("unnecessary write lease"))
    monkeypatch.setattr(os, "utime", lambda *_: None)
    monkeypatch.setattr(os, "read", lambda *_: b"!")

    def notification(inputs, _write, _exc, seconds):
        waits.append(seconds)
        clock[0] += seconds * 1000
        return (inputs if len(waits) == 3 else [], [], [])

    monkeypatch.setattr(background.select, "select", notification)
    background._wait(1, 2, 86_400_000)
    assert waits == [60, 60, 60]


def test_worker_waits_for_site_lease_but_can_process_other_sites(vm):
    folder, scope = vm
    save(folder)
    first = capture.claim(folder, scope)
    assert first
    save(folder, URL + "/other")
    assert not capture.claim(folder, scope)
    assert command(folder, "status")["capture"]["next_ms"] == first["due"]
    other = save(folder, "https://different.example.org/report")
    second = capture.claim(folder, scope)
    assert second and second["item"] == other


@pytest.mark.parametrize(
    "short,long",
    [
        ("youtu.be/abcdefghijk", "www.youtube.com/watch?v=12345678901"),
        ("www.threads.net/@anna/post/Ab12", "threads.com/@anna/post/Ab13"),
        ("mobile.twitter.com/anna/status/20", "x.com/anna/status/21"),
        ("old.reddit.com/r/demo/comments/abc/topic/", "www.reddit.com/r/demo/comments/def/topic/"),
    ],
)
def test_preview_aliases_share_lease_and_retry_after(vm, short, long):
    folder, scope = vm
    save(folder, "https://" + short)
    first = capture.claim(folder, scope)
    assert first
    second = save(folder, "https://" + long)
    assert capture.claim(folder, scope) is None
    error = Failure("rate_limited", 429, retry_after="300")
    before = db.now()
    assert capture.finish(folder, scope, first, error=error, requests=1) == "retry"
    assert command(folder, "detail", second)["capture"]["next_ms"] >= before + 300_000
    assert capture.claim(folder, scope) is None


def test_expired_worker_crash_is_not_refunded_by_cancelling_a_move(vm, tmp_path, monkeypatch):
    folder, scope = vm
    save(folder)
    job = capture.claim(folder, scope)
    assert job
    monkeypatch.setattr(db, "now", lambda: job["due"] + 1)
    meta = command(folder, "handoff", tmp_path / "move.okvm")
    command(folder, "cancel-handoff", "--confirm-no-active-copy", meta["handoff_id"])
    new = capture.claim(folder, scope)
    assert new and new["attempts"] == 2


@pytest.mark.parametrize("reason", ["browser_unavailable", "timeout", "budget", "truncated"])
def test_page_retry_exhaustion_does_not_block_other_articles(vm, monkeypatch, reason):
    folder, scope = vm
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    failed = save(folder)
    for attempt in range(1, len(capture.BACKOFF) + 2):
        job = capture.claim(folder, scope)
        assert job and job["item"] == failed and job["attempts"] == attempt
        state = capture.finish(folder, scope, job, error=Failure(reason), requests=2)
        info = command(folder, "detail", failed)["capture"]
        if attempt <= len(capture.BACKOFF):
            assert state == "retry" and info["next_ms"] >= clock[0] + capture.BACKOFF[attempt - 1] * 1000
            clock[0] = info["next_ms"]
        else:
            assert state == "stopped" and info["next_ms"] is None
    healthy = save(folder, URL + "/healthy")
    assert not capture.claim(folder, scope)
    assert command(folder, "status")["capture"]["next_ms"] == clock[0] + 1000
    assert command(folder, "detail", healthy)["capture"]["next_ms"] == clock[0] + 1000
    clock[0] += 1000
    job = capture.claim(folder, scope)
    assert job and job["item"] == healthy
    assert capture.finish(folder, scope, job, publisher.article(page(), URL + "/healthy")) == "pending"
    assert capture.drain(folder, scope) == 1 and command(folder, "detail", healthy)["summary"]


def test_page_backoff_allows_another_article_before_retry(vm, monkeypatch):
    folder, scope = vm
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    first = save(folder)
    job = capture.claim(folder, scope)
    assert capture.finish(folder, scope, job, error=Failure("timeout"), requests=1) == "retry"
    other = save(folder, URL + "/other")
    clock[0] += 1000
    assert command(folder, "detail", first)["capture"]["next_ms"] > clock[0]
    claimed = capture.claim(folder, scope)
    assert claimed and claimed["item"] == other


@pytest.mark.parametrize("code,status", [("rate_limited", 429), ("upstream", 503)])
def test_site_delay_visible_during_lease_and_after_last_attempt(vm, monkeypatch, code, status):
    folder, scope = vm
    now = db.now()
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setattr(content, "now", lambda: now)
    save(folder)
    job = capture.claim(folder, scope)
    other = save(folder, URL + "/other")
    assert job
    assert command(folder, "detail", other)["capture"]["next_ms"] == job["due"]
    job["attempts"] = len(capture.BACKOFF) + 1
    assert capture.finish(folder, scope, job, error=Failure(code, status, retry_after="600"), requests=2) == "stopped"
    assert command(folder, "detail", other)["capture"]["next_ms"] == now + 600000
    assert command(folder, "status")["capture"]["next_ms"] == now + 600000
    assert not capture.claim(folder, scope)


@pytest.mark.parametrize("extra", ["", "<pre>example()</pre>"])
@pytest.mark.parametrize(
    "sentence",
    [
        "In the console, sign in to view your deployment history and select a revision.",
        "The following steps show how to sign in to view billing information for a team.",
        "The tutorial explains the label “sign in to view” in the settings menu.",
        "Sign in to view your build results, then select the latest job.",
        "In this tutorial, sign in to view the build details, then select a project.",
        "部署前請先登入管理後台，選取專案並確認目前版本。",
        "部署前請先登入，然後選取要更新的環境。",
        "部署前請先登入，確認自己的帳號和權限。",
        "部署完成後，請先登入 Docker Hub，再上傳映像檔。",
        "看到「請先登入」時，請回到設定畫面，確認同步狀態。",
        "請先登入控制台，接著點選左側的專案設定。",
    ],
)
def test_tutorial_prose_survives_both_parsers(sentence, extra):
    raw = ARTICLE.replace(BODY, sentence + BODY, 1).replace("</article>", extra + "</article>")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3 and sentence in result.candidate.body
    if extra:
        assert result.source["method"] == "paragraphs"


@pytest.mark.parametrize(
    "element",
    [
        "<form><p>Sign in required to leave a comment.</p></form>",
        "<footer><form><p>Sign in required to leave a comment.</p></form></footer>",
        "<dialog><form><input type=password>Sign in required</form></dialog>",
        '<div style="color:blue; DISPLAY : none !important;"><form><input type=password></form></div>',
        '<input style="display:none" type=password>',
    ],
)
def test_optional_controls_do_not_change_public_article(element):
    raw = ARTICLE.replace("<body>", "<body>" + element)
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate


@pytest.mark.parametrize(
    "gate",
    [
        "<dialog open><form><input type=password></form></dialog>",
        '<div style="display:none;display:block"><input type=password></div>',
        "<form>Sign in required to leave a comment. Subscription required.</form>",
        "<p>Please sign in to view this article.</p>",
        "<p>Sign in to view</p>",
        "<p>「請先登入」</p>",
        "<p>Then sign in to view the full article.</p>",
        "<p>You can sign in to view this subscriber-only article.</p>",
        "<p>You can sign in to view the remaining paragraphs.</p>",
        "<p>請先登入 VIP 會員後繼續查看本篇。</p>",
        "<div>請先登入</div>",
        "<p>本篇為會員限定，請先登入以繼續閱讀。</p>",
        "<p>Verify you are human</p>",
    ],
)
def test_real_access_gate_still_stops_article(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", gate + "</article>")), URL)


@pytest.mark.parametrize("relative", ["/news/item", "item", "./item/"])
def test_relative_og_and_slash_keep_article_identity(relative):
    hints = f'<link rel="canonical" href="{URL}/?id=5"><meta property="og:url" content="{relative}?id=5">'
    raw = ARTICLE.replace("</head>", hints + "</head>")
    target = URL + "?id=5&utm_source=example"
    assert publisher.article(page(raw), target).candidate.level == 3
    for bad in ("/news/other", "/news/item//", "//elsewhere.example/news/item", "/news/item?id=6"):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace(f'content="{relative}?id=5"', f'content="{bad}?id=5"')), target)
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(page(raw.replace("<head>", '<head><base href="https://other.example/">')), target)


def test_relative_canonical_and_og_use_the_same_document_base():
    hints = '<base href="/news/"><link rel="canonical" href="item/"><meta property="og:url" content="./item">'
    raw = ARTICLE.replace("</head>", hints + "</head>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    for base in ("https://other.example/news/", "/other/"):
        # An absolute OG declaration cannot override a contradictory canonical.
        mismatch = raw.replace('href="/news/"', f'href="{base}"').replace('content="./item"', f'content="{URL}"')
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(mismatch), URL)


@pytest.fixture
def transport(monkeypatch):
    for key in ("https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.upper(), raising=False)
    responses = {}
    calls = []

    def read(url, host, *, policy):
        assert not policy or url == f"https://{host}/robots.txt"
        assert url.startswith(f"https://{host}/")
        calls.append(url)
        response = responses[url]
        if isinstance(response, Failure):
            raise response
        return response

    monkeypatch.setattr(net, "_get", read)

    def transient(url, host, headers, handle):
        assert handle is routes.embeds.transient_response and headers == {"User-Agent": "OmniKeep-Draft/0.1"}
        return read(url, host, policy=False)

    monkeypatch.setattr(net, "pinned_get", transient)
    return responses, calls


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("status", [301, 302])
def test_www_redirect_checks_each_robots_policy(transport, reverse, status):
    responses, calls = transport
    src, dest = "https://paper.example", "https://www.paper.example"
    if reverse:
        src, dest = dest, src
    start, final = src + "/news/item", dest + "/news/item/"
    responses[src + "/robots.txt"] = Failure("gone", 404)
    responses[start] = Failure("redirect", status, location=final)
    responses[dest + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nDisallow: /news")
    with pytest.raises(Failure, match="^robots$"):
        routes.Client().follow(start, None)
    assert calls == [src + "/robots.txt", start, dest + "/robots.txt"]
    responses[dest + "/robots.txt"] = Failure("gone", 404)
    responses[final] = page()
    assert routes.acquire(routes.Client(), start, {}, render=lambda *a, **kw: (None, b"")).candidate.level == 3
    assert calls[-1] == final


@pytest.mark.parametrize("destination", ["paper.example.evil", "blog.paper.example", "www.www.paper.example"])
def test_www_redirect_does_not_allow_other_hosts(transport, destination):
    responses, calls = transport
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[URL] = Failure("redirect", 301, location=f"https://{destination}/news/item")
    with pytest.raises(Failure, match="cross_site_redirect"):
        routes.Client().follow(URL, None)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "mobile,desktop",
    [
        ("m.paper.example", "www.paper.example"),
        ("m.paper.example", "paper.example"),
        ("amp.paper.example", "www.paper.example"),
        ("en.m.wikipedia.org", "en.wikipedia.org"),
        ("zh-min-nan.m.wikipedia.org", "zh-min-nan.wikipedia.org"),
    ],
)
@pytest.mark.parametrize("code", [302, 308])
def test_mobile_redirect_preserves_article_and_checks_both_hosts(transport, mobile, desktop, code):
    responses, calls = transport
    start = f"https://{mobile}/新聞?id=7"
    final = f"https://{desktop}/%E6%96%B0%E8%81%9E/?id=7"
    robots = f"https://{desktop}/robots.txt"
    responses[f"https://{mobile}/robots.txt"] = Failure("gone", 404)
    responses[start] = Failure("redirect", code, location=final)
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nDisallow: /")
    with pytest.raises(Failure, match="^robots$"):
        routes.Client().follow(start, None)
    assert calls == [f"https://{mobile}/robots.txt", start, robots]
    responses[robots] = Failure("gone", 404)
    responses[final] = page(ARTICLE.replace("</head>", f'<link rel="canonical" href="{start}"></head>'))
    result = routes.acquire(routes.Client(), start, {}, render=lambda *a, **kw: (None, b""))
    assert calls[-1] == final and result.candidate.level == 3
    assert parse.matches_metadata(final, start)


@pytest.mark.parametrize(
    "code,target",
    [
        (302, URL.replace("/item", "/other")),
        (302, URL + "?id=2"),
        (301, URL.replace("/item", "/other")),
        (301, URL + "?id=1"),
        (301, URL.replace("https:", "http:")),
        (301, URL.replace("paper.", "blog.paper.")),
        (301, URL.replace("paper.", "www.www.paper.")),
        (301, URL.replace("paper.", "www.paper.example.evil.")),
    ],
)
def test_mobile_redirect_does_not_widen_origin_or_object(transport, code, target):
    responses, calls = transport
    start = URL.replace("paper.", "m.paper.")
    responses["https://m.paper.example/robots.txt"] = Failure("gone", 404)
    responses[start] = Failure("redirect", code, location=target)
    with pytest.raises(Failure, match="cross_site_redirect"):
        routes.Client().follow(start, None)
    assert calls == list(responses)
    assert not routes.www_redirect("https://en.m.wikipedia.org/a", "https://fr.wikipedia.org/a")
    assert not routes.www_redirect("https://en.m.paper.example/a", "https://en.paper.example/a")


@pytest.mark.parametrize(
    "mobile,desktop",
    [
        ("m.paper.example", "www.paper.example"),
        ("mobile.paper.example", "www.paper.example"),
        ("amp.paper.example", "www.paper.example"),
        ("en.m.wikipedia.org", "en.wikipedia.org"),
    ],
)
def test_mobile_and_desktop_share_lease_and_retry_after(vm, monkeypatch, mobile, desktop):
    folder, scope = vm
    monkeypatch.setattr(db, "now", lambda: 100000)
    monkeypatch.setattr(content, "now", lambda: 100000)
    first = save(folder, f"https://{mobile}/post")
    second = save(folder, f"https://{desktop}/other")
    job = capture.claim(folder, scope)
    assert job and job["item"] == first and not capture.claim(folder, scope)
    capture.finish(folder, scope, job, error=Failure("rate_limited", 429, retry_after="600"), requests=3)
    assert command(folder, "detail", second)["capture"]["next_ms"] == 700000


def test_crawl_delay_paces_article_and_optional_image_then_next_job(vm, monkeypatch, transport):
    folder, scope = vm
    responses, calls = transport
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    monkeypatch.setattr(routes, "monotonic", lambda: clock[0] / 1000)

    def sleep(seconds):
        clock[0] += round(seconds * 1000)

    monkeypatch.setattr(routes, "sleep", sleep, raising=False)
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 2")
    hint = '<meta property="og:url" content="/news/item"><meta property="og:image" content="/photo.png">'
    responses[URL] = page(ARTICLE.replace("</head>", hint + "</head>"))
    responses["https://paper.example/photo.png"] = Failure("gone", 404)
    item = save(folder)
    other = save(folder, URL + "/other")
    start = clock[0]
    assert capture.drain(folder, scope) == 2
    assert calls == list(responses) and clock[0] == start + 4000
    assert command(folder, "detail", item)["summary"]
    assert command(folder, "detail", other)["capture"]["next_ms"] == clock[0] + 2000
    assert command(folder, "status")["capture"]["next_ms"] == clock[0] + 2000
    clock[0] += 2000
    job = capture.claim(folder, scope)
    assert job and job["item"] == other


def test_tutorial_is_stored_verbatim_even_when_login_instruction_starts_the_body(vm):
    folder, scope = vm
    item = save(folder)
    first = "請先登入控制台，接著點選左側的專案設定。"
    raw = ARTICLE.replace(BODY, first + BODY, 1).replace("</article>", "<pre>example()</pre></article>")
    result = publisher.article(page(raw), URL)
    assert result.candidate.body.startswith(first)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["content"] == result.candidate.body and card["summary"]


def test_permanent_www_robots_alias_is_only_a_policy(transport):
    responses, calls = transport
    alias = "https://www.paper.example"
    responses["https://paper.example/robots.txt"] = Failure("redirect", 301, location=alias + "/robots.txt")
    responses[alias + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nDisallow: /private")
    responses[URL] = Failure("redirect", 301, location=alias + "/news/item")
    responses[alias + "/news/item"] = page()
    client = routes.Client()
    assert client.follow(URL, None) == (alias + "/news/item", page())
    with pytest.raises(Failure, match="^robots$"):
        client.read(alias + "/private")
    assert calls == list(responses)


@pytest.mark.parametrize(
    "target",
    [
        "http://www.paper.example/news/item",
        "https://www.paper.example/news/other",
        "https://www.paper.example/news/item?id=2",
    ],
)
def test_www_redirect_cannot_change_article_or_downgrade(transport, target):
    responses, calls = transport
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[URL] = Failure("redirect", 301, location=target)
    with pytest.raises(Failure, match="cross_site_redirect"):
        routes.Client().follow(URL, None)
    assert calls == list(responses)


def test_www_target_shares_publisher_retry_after(vm, transport, monkeypatch):
    folder, scope = vm
    now = db.now()
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setattr(content, "now", lambda: now)
    responses, calls = transport
    alias = "https://www.paper.example"
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[URL] = Failure("redirect", 301, location=alias + "/news/item")
    responses[alias + "/robots.txt"] = Failure("gone", 404)
    responses[alias + "/news/item"] = Failure("rate_limited", 429, retry_after="1800")
    save(folder)
    other = save(folder, alias + "/other")
    assert capture.drain(folder, scope) == 1 and calls == list(responses)
    assert command(folder, "detail", other)["capture"]["next_ms"] == now + 1800000


def test_long_crawl_delay_yields_then_fetches_without_repeating_robots(vm, monkeypatch, transport):
    folder, scope = vm
    responses, calls = transport
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    monkeypatch.setattr(routes, "monotonic", lambda: clock[0] / 1000)
    monkeypatch.setattr(routes, "sleep", lambda _: pytest.fail("blocked worker"))
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 120")
    responses[URL] = page()
    item = save(folder)
    deferred = {}
    assert capture.drain(folder, scope, deferred=deferred) == 1
    assert len(calls) == 1
    due = command(folder, "detail", item)["capture"]["next_ms"]
    assert due == clock[0] + 120000
    clock[0] = due
    assert capture.drain(folder, scope, deferred=deferred) == 2
    assert not deferred and calls == list(responses)
    assert command(folder, "detail", item)["summary"]


def test_long_delay_and_permanent_www_robots_redirect_resume_together(vm, monkeypatch, transport):
    folder, scope = vm
    responses, calls = transport
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    monkeypatch.setattr(routes, "monotonic", lambda: clock[0] / 1000)
    monkeypatch.setattr(routes, "sleep", lambda _: pytest.fail("blocked worker"))
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    alias = "https://www.paper.example"
    responses["https://paper.example/robots.txt"] = Failure("redirect", 301, location=alias + "/robots.txt")
    responses[alias + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 120")
    responses[URL] = Failure("redirect", 301, location=alias + "/news/item/")
    responses[alias + "/news/item/"] = page()
    item = save(folder)
    deferred = {}
    assert capture.drain(folder, scope, deferred=deferred) == 1
    assert calls == list(responses)[:2]
    clock[0] += 120000
    assert capture.drain(folder, scope, deferred=deferred) == 2
    assert calls == list(responses) and not deferred
    assert command(folder, "detail", item)["summary"]


def test_optional_cover_cannot_extend_a_deferred_robots_policy(monkeypatch, transport):
    responses, calls = transport
    clock = [0]
    monkeypatch.setattr(routes, "monotonic", lambda: clock[0])
    monkeypatch.setattr(routes, "sleep", lambda _: pytest.fail("blocked worker"))
    robots = "https://paper.example/robots.txt"
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 120")
    responses[URL] = page()
    deferred = {}
    with pytest.raises(Failure, match="budget"):
        routes.Client(deferred=deferred).read(URL)
    clock[0] += 120
    resumed = routes.Client(deferred=deferred)
    assert resumed.read(URL) == page()
    with pytest.raises(Failure, match="budget"):
        resumed.read("https://paper.example/photo.png")
    clock[0] += 120
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nDisallow: /news")
    with pytest.raises(Failure, match="^robots$"):
        routes.Client(deferred=deferred).read(URL)
    assert calls == [robots, URL, robots]


def test_fractional_delay_and_disallow_still_apply_before_each_get(monkeypatch, transport):
    responses, calls = transport
    responses["https://paper.example/robots.txt"] = Page(
        200, "text/plain", b"User-agent: *\nCrawl-delay: 0.5\nDisallow: /private"
    )
    responses[URL] = page()
    waits = []
    monkeypatch.setattr(routes, "monotonic", lambda: 100)
    monkeypatch.setattr(routes, "sleep", waits.append)
    client = routes.Client()
    assert client.read(URL) == page()
    with pytest.raises(Failure, match="^robots$"):
        client.read("https://paper.example/private")
    assert calls == list(responses) and waits == [1]


def test_permission_rechecked_after_crawl_delay(monkeypatch, transport):
    responses, calls = transport
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 1")
    waits = []
    monkeypatch.setattr(routes, "sleep", waits.append)

    def authorize():
        if waits:
            raise Failure("permission_changed")

    with pytest.raises(Failure, match="permission_changed"):
        routes.Client(before_request=authorize).read(URL)
    assert calls == list(responses)


def test_feed_web_alias_without_channel_link_only_qualifies_embedded_full_text():
    src = "https://feeds.example.org/rss"
    link = "https://www.example.org/news/item"

    def feed(url, field):
        raw = f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>News</title>
        <item><guid>id</guid><title>Report</title><link>{url}</link><{field}>{BODY}</{field}></item></channel></rss>"""
        return Page(200, "application/rss+xml", raw.encode())

    client = Stub(feed(link, "content:encoded"))
    result = routes.acquire(client, src + "#id", {})
    assert result.candidate.body == BODY and result.source["entries"][0]["link"] == link
    assert client.calls == [src]
    for url, field in [
        (link, "description"),
        (link.replace("www.", "blog."), "content:encoded"),
        (link.replace("example.org", "example.org.evil"), "content:encoded"),
    ]:
        client = Stub(feed(url, field))
        with pytest.raises(Failure, match="feed_miss"):
            routes.acquire(client, src + "#id", {})
        assert client.calls == [src]


@pytest.mark.parametrize("tag", ["canonical", "og:url"])
@pytest.mark.parametrize("reverse", [False, True])
def test_public_identity_trims_and_accepts_www_without_redirect(tag, reverse):
    alias = URL.replace("paper.", "www.paper.")
    target, declared = (alias, URL) if reverse else (URL, alias)
    target += "?id=1&fbclid=share&id=2&gclid=ad"
    declared += "/?id=1&id=2#top"
    hint = (
        f'<link rel="canonical" href="  {declared} \t">'
        if tag == "canonical"
        else f'<meta property="og:url" content=" \n{declared}  ">'
    )
    raw = ARTICLE.replace("</head>", hint + "</head>")
    assert publisher.article(page(raw), target).candidate.level == 3
    legacy = declared.replace("https:", "http:")
    assert publisher.article(page(raw.replace(declared, legacy)), target).candidate.level == 3
    assert not routes.same_article(legacy, target) and not routes.www_redirect(target, legacy)
    for other in (
        declared.replace("id=1&id=2", "id=2&id=1"),
        declared.replace("id=1", "ref=1"),
        declared.replace("paper.", "paper.evil."),
        legacy.replace("example/", "example:443/"),
        declared.replace("example/", "example:8443/"),
    ):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace(declared, other)), target)


def test_blank_canonical_does_not_inherit_base_or_override_other_declarations():
    hints = '<base href="/news/"><link rel="canonical" href=" "><meta property="og:url" content=" item#top ">'
    raw = ARTICLE.replace("</head>", hints + "</head>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    for bad in ('<link rel="canonical" href="/elsewhere">', '<meta name="og:url" content="/elsewhere">'):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace("</head>", bad + "</head>")), URL)


@pytest.mark.parametrize("extra", ["", "<pre>example()</pre>"])
@pytest.mark.parametrize(
    "sentence",
    [
        "請先登入你的 AWS 帳號，再選擇專案。",
        "請先登入控制台，閱讀完整日誌或參考本文步驟。",
        "Sign in to view the settings page.",
        "Sign in to view your API keys.",
        "Sign in to access the dashboard.",
        "Sign in to access the admin console.",
        "Sign in to access your project settings.",
    ],
)
def test_more_tutorial_sentences_in_public_prose(sentence, extra):
    raw = ARTICLE.replace(BODY, sentence + " " + BODY, 1).replace("</article>", extra + "</article>")
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and sentence in candidate.body


@pytest.mark.parametrize("title", ["登入流程設計指南", "Sign in with Apple Integration Guide"])
@pytest.mark.parametrize("kind", ["article", "rss", "atom"])
def test_public_tutorial_title_and_opening_survive_capture(vm, monkeypatch, title, kind):
    folder, scope = vm
    opening = "請先登入控制台，閱讀完整日誌或參考本文步驟。"
    body = opening + BODY
    if kind == "article":
        raw = ARTICLE.replace("研究報告", title).replace("海拔與降雨", title).replace(BODY, body, 1)
        response = page(raw)
    elif kind == "rss":
        raw = f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>教學</title>
        <item><title>{title}</title><link>{URL}</link><content:encoded><![CDATA[<p>{body}</p>]]></content:encoded>
        <guid>one</guid></item></channel></rss>"""
        response = Page(200, "application/rss+xml", raw.encode())
    else:
        raw = f"""<feed xmlns="{publisher.ATOM[1:-1]}"><title>教學</title><entry><title>{title}</title>
        <link href="{URL}"/><id>one</id><content>{body}</content></entry></feed>"""
        response = Page(200, "application/atom+xml", raw.encode())
    item = save(folder, URL if kind == "article" else "https://paper.example/feed#one")
    monkeypatch.setattr(routes.Client, "follow", lambda self, url, obj: (url, response))
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    assert capture.drain(folder, scope) == 2
    card = command(folder, "detail", item)
    assert card["title"] == title and body in card["content"] and card["summary"]


@pytest.mark.parametrize(
    "invite",
    [
        "請先登入以留言",
        "請先登入後再發表留言",
        "登入後才能查看評論",
        "Sign in to view comments",
        "Login required to comment",
        "Log in to leave a comment.",
        "<span>Sign in to view</span> <b>comments</b>",
        "<span>請先登入</span><b>以留言</b>",
    ],
)
def test_inline_comment_form_is_optional(invite):
    raw = ARTICLE.replace("</article>", f"<form>{invite}</form></article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate


@pytest.mark.parametrize(
    "gate",
    [
        "<form>Sign in to view comments. Subscription required.</form>",
        "<form>請先登入以留言，訂閱後繼續閱讀。</form>",
        "<div>Sign in to access the full article.</div>",
        "<p>Sign in to view the settings page and unlock this article.</p>",
        "<p>請先登入你的帳號，再閱讀全文。</p>",
        "<p>請先登入控制台，繼續閱讀本文。</p>",
        "<p>請先登入會員，解鎖本篇文章。</p>",
        "<div class='not-hidden'><input type=password></div>",
        "<div class='hidden' style='display:block'><input type=password></div>",
        "<div id='challenge-form'></div>",
        "<form>Join us <strong>Captcha</strong></form>",
    ],
)
def test_article_exceptions_do_not_hide_access_gates(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", gate + "</article>")), URL)


@pytest.mark.parametrize("extra", ["", "<pre>example()</pre>"])
@pytest.mark.parametrize(
    "widget",
    [
        "<footer><form>Login required</form></footer>",
        "<footer><form><input type=password>請先登入以留言</form></footer>",
        "<aside><form>Subscription required</form></aside>",
        "<nav><form>Sign in to view</form></nav>",
        "<div class='modal hidden'><form>Login required<input type=password></form></div>",
        "<div class='widget comments active'><p>Sign in to view comments</p><article>OTHER</article></div>",
        "<section id='comments'><h2>OTHER</h2><p>Comment</p></section>",
        "<iframe src='https://elsewhere.example/widget'>OTHER</iframe>",
        "<video src='/movie'><p>OTHER</p></video>",
        "<div class='related-posts'><article><h1>OTHER</h1><p>More</p></article></div>",
        "<article><h2><a href='/other'>OTHER</a></h2><p>Read this too.</p></article>",
    ],
)
def test_modern_extras_are_not_article_evidence(widget, extra):
    raw = ARTICLE.replace("</article>", extra + "</article>")
    expected = publisher.article(page(raw), URL).candidate
    assert expected.level == 3
    assert publisher.article(page(raw.replace("</article>", widget + "</article>")), URL).candidate == expected


@pytest.mark.parametrize("tag", ["div", "div class='entry-content'", "section role='main'"])
def test_distinct_prose_with_single_heading_without_article_or_main(tag):
    raw = ARTICLE.replace("<article>", f"<{tag}>").replace("</article>", f"</{tag.split()[0]}>")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3 and OTHER in result.candidate.body


def test_related_card_next_to_main_and_ambiguous_siblings():
    card = "<article><h2><a href='/two'>Another story</a></h2></article>"
    raw = ARTICLE.replace("</body>", card + "</body>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    related = "<section><h2>Related</h2><article><h3>Other</h3><p>Short card.</p></article></section>"
    assert (
        publisher.article(page(raw.replace(card, related)), URL).candidate == publisher.article(page(), URL).candidate
    )
    other = f"<article><h1>Another story</h1><p>{OTHER}</p><p>{BODY}</p></article>"
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(raw.replace(card, other)), URL)
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(raw.replace(card, other).replace("article>", "div>")), URL)


def test_embedded_media_does_not_upgrade_a_video_or_teaser():
    raw = ARTICLE.replace("</article>", "<iframe></iframe><video></video></article>")
    assert publisher.article(page(raw), URL, video=True).candidate.level < 3
    for head in ('<meta property="og:type" content="video.movie">', '<meta name="og:type" content="Video">'):
        assert publisher.article(page(raw.replace("</head>", head + "</head>")), URL).candidate.level < 3
    assert publisher.article(page(raw.replace(OTHER, OTHER + "…")), URL).candidate.level < 3
    assert publisher.article(page(raw.replace(OTHER, "")), URL).candidate.level < 3


@pytest.mark.parametrize("end", ["。）」", "。）", "（十二月）", "！』"])
def test_chinese_summary_keeps_closing_punctuation(end):
    first = "第一階段的實驗沒有觀察到預期的成長，所有組別都未達到原定門檻" + end
    second = "研究團隊另外加入十個獨立測站，每天校正儀器並在年底公開最新的統計報告" + end
    body = first + "\n" + second
    result = summary.extract(body, 7)
    assert result and result["quotes"] in ([first], [second]) and result["summary"] in body


def test_http_public_capture_only_tries_https_and_preserves_saved_link(vm, monkeypatch, transport):
    folder, scope = vm
    responses, calls = transport
    raw = URL.replace("https:", "http:") + "?id=1#top"
    item = save(folder, raw)
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[URL + "?id=1"] = page()
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    assert capture.drain(folder, scope) == 2
    card = command(folder, "detail", item)
    assert card["url"] == raw and card["canonical_url"] == raw and card["summary"]
    assert calls == list(responses)


@pytest.mark.parametrize("url", ["http://x.com/a/status/1", "http://paper.example:443/a", "http://host.local/a"])
def test_http_upgrade_is_public_web_only(transport, url):
    with pytest.raises(Failure, match="network_policy"):
        routes.acquire(routes.Client(), url, {})
    assert not transport[1]


@pytest.fixture
def paced(vm, monkeypatch, transport):
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    monkeypatch.setattr(content, "now", lambda: clock[0])
    monkeypatch.setattr(routes, "monotonic", lambda: clock[0] / 1000)
    monkeypatch.setattr(routes, "sleep", lambda _: pytest.fail("worker slept through a long delay"))
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    return clock, *vm, *transport


def test_robots_bad_comment_bytes_do_not_disable_rules(transport, monkeypatch):
    responses, calls = transport
    responses["https://paper.example/robots.txt"] = Page(
        200, "text/plain", b"\xef\xbb\xbf# \xff\nUser-agent: *\nDisallow: /private # \xfe\nCrawl-delay: 1.5"
    )
    responses[URL] = page()
    waits = []
    monkeypatch.setattr(routes, "sleep", waits.append)
    client = routes.Client()
    with pytest.raises(Failure, match="^robots$"):
        client.read("https://paper.example/private")
    assert client.read(URL) == page() and calls == list(responses) and 1.9 < waits[0] <= 2


@pytest.mark.parametrize("feed", [False, True])
@pytest.mark.parametrize("delay", [50, 60, 120])
def test_long_delay_resumes_each_hop_after_restart(paced, delay, feed):
    clock, folder, scope, responses, calls = paced
    responses["https://paper.example/robots.txt"] = Page(
        200, "text/plain", f"User-agent: *\nCrawl-delay: {delay}".encode()
    )
    src = "https://paper.example/feed"
    if feed:
        raw = f"""<rss><channel><title>Journal</title><item><guid>id1</guid><title>研究</title>
        <link>{URL}</link><description>{BODY}</description></item></channel></rss>"""
        responses[src] = Page(200, "application/rss+xml", raw.encode())
    responses[URL] = Failure("redirect", 301, location=URL + "/")
    responses[URL + "/"] = page()
    item = save(folder, src + "#id1" if feed else URL)
    for i in range(1, len(responses)):
        assert capture.drain(folder, scope) == 1
        card = command(folder, "detail", item)
        assert calls == list(responses)[:i] and not card["provenance"]
        assert card["capture"]["next_ms"] == clock[0] + delay * 1000
        assert card["capture"]["attempts"] == 0
        clock[0] += delay * 1000 - 1
        assert not capture.claim(folder, scope)
        clock[0] += 1
    assert capture.drain(folder, scope) == 2
    card = command(folder, "detail", item)
    assert calls == list(responses) and card["summary"] and card["capture"]["requests"] == len(calls)
    if feed:
        assert card["provenance"]["via_feed"] and card["provenance"]["entry_id"] == "id1"


def test_long_delay_checks_disallow_on_every_redirect(paced):
    clock, folder, scope, responses, calls = paced
    responses["https://paper.example/robots.txt"] = Page(
        200, "text/plain", b"User-agent: *\nDisallow: /private\nCrawl-delay: 120"
    )
    responses[URL] = Failure("redirect", 301, location="/private")
    item = save(folder)
    assert capture.drain(folder, scope) == 1
    clock[0] += 120000
    assert capture.drain(folder, scope) == 1
    assert command(folder, "detail", item)["capture"]["reason"] == "robots" and calls == list(responses)


def test_long_delay_does_not_reset_redirect_budget(paced):
    clock, folder, scope, responses, calls = paced
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 120")
    responses[URL] = Failure("redirect", 301, location=URL)
    item = save(folder)
    for _ in range(5):
        assert capture.drain(folder, scope) == 1
        clock[0] += 120000
    assert command(folder, "detail", item)["capture"]["reason"] == "redirect_limit"
    assert calls == [*responses, URL, URL, URL]


def test_long_delay_expires_policy_instead_of_sliding_on_redirect(paced):
    clock, folder, scope, responses, calls = paced
    robots = "https://paper.example/robots.txt"
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 120")
    responses[URL] = Failure("redirect", 301, location=URL + "/")
    item = save(folder)
    assert capture.drain(folder, scope) == 1
    clock[0] += 120000
    assert capture.drain(folder, scope) == 1
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nDisallow: /news")
    clock[0] += 86400000 - 120000
    assert capture.drain(folder, scope) == 1
    assert calls == [robots, URL, robots] and command(folder, "detail", item)["capture"]["reason"] == "robots"


def test_paced_hop_is_private_to_its_lease_and_not_a_portable_grant(paced, tmp_path):
    clock, folder, scope, responses, calls = paced
    robots = "https://paper.example/robots.txt"
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60\nDisallow: /local-only")
    responses[URL] = Failure("redirect", 301, location="/news/next")
    item = save(folder)
    for _ in range(2):
        assert capture.drain(folder, scope) == 1
        clock[0] += 60000
    assert calls == [robots, URL]
    backup = tmp_path / "move.okvm"
    sha = command(folder, "backup", backup)["sha256"]
    assert b"local-only" not in backup.read_bytes() and b"/news/next" not in backup.read_bytes()
    other = tmp_path / "other"
    command(other, "restore", backup, "--identity", folder / cli.SCOPE_FILE, "--sha256", sha)
    command(other, "activate", "--sha256", sha)
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nDisallow: /news")
    assert capture.drain(other, scope) == 1
    assert command(other, "detail", item)["capture"]["reason"] == "robots"
    with open_vm(folder, scope) as host:
        assert host.authority.execute("SELECT item FROM capture_resume").fetchone()[0] == item
        host.submit(edit("del", item, 1, "delete", 2))
        assert not host.authority.execute("SELECT 1 FROM capture_resume").fetchone()
        host.submit(edit("restore", item, 2, "restore", 3))
    assert capture.drain(folder, scope) == 1
    assert command(folder, "detail", item)["capture"]["reason"] == "robots"
    assert calls == [robots, URL, robots, robots]


def test_paced_resume_rechecks_www_policy_and_blocks_unrelated_redirects(paced):
    clock, folder, scope, responses, calls = paced
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    alias = URL.replace("paper.", "www.paper.")
    responses[URL] = Failure("redirect", 308, location=alias)
    responses["https://www.paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 90")
    responses[alias] = Failure("redirect", 301, location="https://elsewhere.example/news/item")
    item = save(folder)
    assert capture.drain(folder, scope) == 1
    clock[0] += 60000
    assert capture.drain(folder, scope) == 1
    assert command(folder, "detail", item)["capture"]["next_ms"] == clock[0] + 90000
    clock[0] += 90000
    assert capture.drain(folder, scope) == 1
    assert calls == list(responses)
    assert command(folder, "detail", item)["capture"]["reason"] == "cross_site_redirect"


def test_paced_resume_rechecks_permissions_after_claim(paced, monkeypatch):
    clock, folder, scope, responses, calls = paced
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    save(folder)
    assert capture.drain(folder, scope) == 1
    clock[0] += 60000
    job = capture.claim(folder, scope)
    assert job and job["resume"]
    monkeypatch.setattr(capture, "authorization", lambda *a: {"allow": True})
    assert capture.process(folder, scope, job) == "stopped"
    assert calls == list(responses)


@pytest.mark.parametrize("gate", ["請先登入帳號才能閱讀全文。", "Sign in to access this story."])
def test_feed_tutorial_exceptions_do_not_waive_paywalls(gate):
    raw = f"""<feed xmlns="{publisher.ATOM[1:-1]}"><title>教學</title><entry><title>登入流程設計指南</title>
    <link href="{URL}"/><id>one</id><content>{gate}{BODY}</content></entry></feed>"""
    with pytest.raises(Failure, match="wall"):
        publisher.feed(Page(200, "application/atom+xml", raw.encode()), URL + "#one")


def test_paced_redirect_survives_worker_death_after_claim(paced):
    clock, folder, scope, responses, calls = paced
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    responses[URL] = Failure("redirect", 301, location=URL + "/")
    responses[URL + "/"] = page()
    item = save(folder)
    for _ in range(2):
        assert capture.drain(folder, scope) == 1
        clock[0] += 60000
    script = """
import os, sys
from pathlib import Path
from integrated import capture, cli
from keepcore import db
folder = Path(sys.argv[1])
db.now = lambda: int(sys.argv[2])
job = capture.claim(folder, cli.bound(folder))
assert job['resume']['url'] == sys.argv[3]
os._exit(86)
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script, str(folder), str(clock[0]), URL + "/"],
        timeout=30,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert proc.returncode == 86
    assert not capture.claim(folder, scope)
    clock[0] += capture.LEASE
    assert capture.drain(folder, scope) == 2
    assert calls == list(responses) and command(folder, "detail", item)["summary"]
    with open_vm(folder, scope) as host:
        assert not host.authority.execute("SELECT 1 FROM capture_resume").fetchone()


def issue_page(kind, *items):
    rows = []
    for uid, link, raw in items:
        if kind == "rss":
            rows.append(
                f"<item><guid>{uid}</guid><link>{link}</link><title>研究報告</title>"
                f"<content:encoded><![CDATA[{raw}]]></content:encoded></item>"
            )
        else:
            rows.append(f'<entry><id>{uid}</id><link href="{link}"/><title>研究報告</title>{raw}</entry>')
    if kind == "rss":
        doc = f'<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>週報</title>{"".join(rows)}</channel></rss>'
    else:
        doc = f'<feed xmlns="{publisher.ATOM[1:-1]}"><title>週報</title>{"".join(rows)}</feed>'
    return Page(200, f"application/{kind}+xml", doc.encode())


@pytest.mark.parametrize("kind", ["atom", "rss"])
@pytest.mark.parametrize(
    "link",
    [
        "http://paper.example/old",
        "http://paper.example:443/old",
        "https://youtube.com/watch?v=abcdef12345",
        POST,
        "https://other.example/post",
        "https://[broken",
        "mailto:editor@example.org",
        "https://paper.example:8443/x",
    ],
)
def test_mixed_issue_skips_ineligible_destinations_without_fanout(kind, link):
    src = "https://paper.example/feed"
    full = f"<content>{BODY}</content>" if kind == "atom" else BODY
    rejected = full.replace(BODY, "Subscribe to read the full article. " + OTHER)
    feed = issue_page(kind, ("bad", link, rejected), ("ok", URL, full))
    for fragment in ("", "#ok", "#" + URL):
        client = Stub(feed)
        result = routes.acquire(client, src + fragment, {})
        assert result.candidate.level == 3 and result.candidate.body == BODY
        assert result.source["total"] == 2 and result.source["used"] == 1
        assert result.source["entries"] == [dict(id="ok", link=URL, title="研究報告", start=0, end=len(BODY))]
        assert client.calls == [src]
    client = Stub(feed)
    # A default-port RSS permalink is now eligible for HTTPS upgrade, so its
    # restriction is checked before any request to the article.
    reason = "wall" if kind == "rss" and link == "http://paper.example/old" else "feed_miss"
    with pytest.raises(Failure, match=reason):
        routes.acquire(client, src + "#bad", {})
    assert client.calls == [src]


def xhtml(body):
    return f'<content type="xhtml">\n<div xmlns="http://www.w3.org/1999/xhtml">{body}</div>\n</content>'


def test_feed_checks_xml_base_and_does_not_guess_between_duplicate_ids():
    full = xhtml(f"<p>{BODY}</p>")
    src = "https://paper.example/feed"
    feed = issue_page("atom", ("one", "story", full), ("two", URL, full))
    data = feed.data.replace(b"<entry>", b'<entry xml:base="https://other.example/">', 1)
    result = publisher.feed(Page(200, feed.mime, data), src)
    assert [row["id"] for row in result.source["entries"]] == ["two"]
    for link in ("/other", "http://paper.example/other", "https://[broken"):
        feed = issue_page("atom", ("same", link, full), ("same", URL, full))
        with pytest.raises(Failure, match="ambiguous_entry"):
            publisher.feed(feed, src + "#same")


def test_mixed_feed_without_eligible_links_keeps_only_channel_title():
    feed = issue_page("rss", ("one", POST, BODY), ("two", "http://paper.example:8443/old", OTHER))
    result = publisher.feed(feed, URL)
    assert result.candidate.level == 1 and result.candidate.title == "週報" and not result.candidate.body


def test_atom_xhtml_clean_paragraphs_ranges_and_quotes():
    raw = (
        "<script>ignored()</script><style>ignored</style><p hidden='hidden'>SECRET</p>"
        f"<p>請先登入並建立新專案。<b>{BODY}</b></p><p>{OTHER}</p><footer>END</footer>"
    )
    first = "請先登入並建立新專案。" + BODY + "\n" + OTHER
    second = (
        "Login credentials should be protected. Access logs are checked for unusual usage each morning. "
        "Each team has a dedicated contact for urgent requests and recovery tasks."
    )
    feed = issue_page("atom", ("one", URL, xhtml(raw)), ("two", "/two", xhtml(f"<p>{second}</p>")))
    result = publisher.feed(feed, URL)
    entries = result.source["entries"]
    assert result.candidate.body == first + "\n\n" + second
    assert [result.candidate.body[r["start"] : r["end"]] for r in entries] == [first, second]
    selected = summary.extract(result.candidate.body, 2, entries=entries)
    assert selected and selected["entry_indexes"] == [0, 1]
    assert all(q in text for q, text in zip(selected["quotes"], [first, second], strict=True))
    assert publisher.feed(feed, URL + "#two").candidate.body == second


@pytest.mark.parametrize(
    "bad",
    [
        xhtml(BODY).replace('type="xhtml"', 'type="xhtml" src="https://elsewhere.example/body"'),
        xhtml(BODY).replace("1999/xhtml", "other"),
        xhtml(BODY).replace("</div>", "</div><div/>"),
        xhtml(BODY).replace("</content>", "more</content>"),
        f'<content type="xhtml">{BODY}</content>',
    ],
)
def test_atom_xhtml_requires_one_inline_xhtml_div(bad):
    feed = issue_page("atom", ("bad", URL, bad))
    assert publisher.feed(feed, URL).candidate.level == 1


@pytest.mark.parametrize(
    "gate",
    [
        "<p>Sign in to read the article</p>",
        '<input type="password"/>',
        "<form>Subscription required</form>",
    ],
)
def test_atom_xhtml_honors_access_controls(gate):
    feed = issue_page("atom", ("one", URL, xhtml(f"<p>{BODY}</p>{gate}")))
    with pytest.raises(Failure, match="wall"):
        publisher.feed(feed, URL + "#one")


@pytest.mark.parametrize("extra", ["", "<pre>example()</pre>"])
@pytest.mark.parametrize(
    "block",
    [
        "<ul><li>404 Not Found indicates that the request has no matching resource.</li></ul>",
        "<h2>Login</h2>",
        "<h3>登入與驗證</h3>",
        "<pre>404 Not Found</pre>",
        "<p>Login credentials should be stored using a password hashing algorithm.</p>",
        "<p>Sign up for a developer account and verify your domain before continuing.</p>",
        "<p>Sign in with your team account and select the project.</p>",
        "<p>CAPTCHA challenges help distinguish human interaction from bots.</p>",
        "<p>請先登入並建立新專案，然後選擇部署區域。</p>",
        "<p>註冊一個新的應用程式後，系統會產生一組識別碼。</p>",
    ],
)
def test_technical_blocks_are_not_access_prompts(block, extra):
    raw = ARTICLE.replace("</p><p>", f"</p>{block}<p>").replace("</article>", extra + "</article>")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3 and OTHER in result.candidate.body
    if extra or "<pre>" in block:
        assert result.source["method"] == "paragraphs"


@pytest.mark.parametrize("title", ["Login Security Architecture", "登入驗證安全指南", "404 Error Handling"])
@pytest.mark.parametrize("opening", ["Login credentials require careful handling. ", "請先登入並建立新專案。"])
def test_technical_title_and_first_paragraph_reach_storage(vm, title, opening):
    folder, scope = vm
    raw = ARTICLE.replace("研究報告", title).replace("海拔與降雨", title).replace(BODY, opening + BODY, 1)
    result = publisher.article(page(raw.replace("</article>", "<pre>code()</pre></article>")), URL)
    item = save(folder)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["title"] == title and card["content"].startswith(opening) and card["summary"]


@pytest.mark.parametrize(
    "gate",
    [
        "<h2>Subscribe to keep reading</h2>",
        "<h3>Login required</h3>",
        "<p>登入才能查看全文</p>",
        "<p>請先登入並解鎖文章</p>",
        "<p>Sign up to continue reading</p>",
        "<p>Verify you are human</p>",
    ],
)
def test_explicit_access_prompt_still_blocks_technical_prose(gate):
    raw = ARTICLE.replace("</article>", f"<h2>Login</h2>{gate}</article>")
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw), URL)


@pytest.mark.parametrize(
    "header",
    [
        "<h1>My Tech Blog</h1>",
        '<div class="auth-modal sr-only"><form><input type="password"></form></div>',
    ],
)
def test_site_header_is_not_part_of_div_story(header):
    raw = ARTICLE.replace("article>", "div>").replace("<body>", f"<body><header>{header}</header>")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3 and result.candidate.title == "海拔與降雨"
    assert "My Tech Blog" not in result.candidate.body


@pytest.mark.parametrize(
    "tag,extra",
    [
        ("div", ""),
        ("article", "<h2>登入與驗證</h2><pre>auth_check()</pre>"),
        ("article", "<p>請先登入並建立新專案，然後選擇部署區域。</p>"),
        ("article", "<p>註冊新的應用程式後，系統會提供識別碼與回呼網址。</p>"),
    ],
)
def test_short_technical_story_uses_complete_prose_not_block_count(tag, extra):
    first = "第一階段在十個測站連續記錄三個月的氣壓與降雨數據，並公開完整資料。第二階段針對高海拔測站的感測器漂移進行逐日校正，建立可重複執行的檢核流程。"
    last = "研究團隊將不同區域的觀測結果與衛星資料比對，分析地形遮蔽對降雨分布的影響。附錄列出所有實驗參數與統計假設，供其他團隊獨立重現分析結果。"
    raw = (
        f"<html><body><header><h1>技術週報</h1></header><{tag}><h1>測站資料</h1>"
        f"<p>{first}</p>{extra}<p>{last}</p></{tag}></body></html>"
    )
    result = publisher.article(page(raw), URL)
    assert result.candidate.title == "測站資料" and result.candidate.level == 3
    assert first in result.candidate.body and last in result.candidate.body and len(result.candidate.body) < 240
    assert summary.extract(result.candidate.body, 1)
    for changed in (
        raw.replace(first, last),
        raw.replace(first, first + "…"),
        raw.replace(last, "尚未完成。"),
        raw.replace("</html>", ""),
        raw.replace(f"<p>{last}", f"<p>未完待續…</p><p>{last}"),
    ):
        assert publisher.article(page(changed), URL).candidate.level < 3


@pytest.mark.parametrize("container", ["article", "main", "div"])
def test_keep_article_header_and_its_access_restrictions(container):
    raw = (
        ARTICLE.replace("article>", container + ">").replace("<h1>", "<header><h1>").replace("</h1>", "</h1></header>")
    )
    assert publisher.article(page(raw), URL).candidate.title == "海拔與降雨"
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</header>", "<p>Subscribe to read this article</p></header>")), URL)
    two_headers = raw.replace("<body>", "<body><header><h1>Site</h1></header>")
    assert publisher.article(page(two_headers), URL).candidate.title == "海拔與降雨"


def test_abbreviations_and_numbered_steps_are_not_sentence_breaks():
    lines = [
        "The research group led by Dr. Smith measured Go 1.22 overhead, e.g. the number of allocations.",
        "1. Configure the local runner before starting the test suite.",
        "2. Compare the reference results with Prof. Lee's published measurements.",
        "Every instrument was independently calibrated before the benchmark.",
    ]
    body = "\n".join(lines)
    assert list(filter(None, summary.sentences_in(body))) == lines
    result = summary.extract(body, 3)
    assert result and all(q in lines for q in result["quotes"])


def test_chinese_heading_with_parenthetical_is_not_a_sentence():
    heading = "高海拔測站氣壓與降雨數據檢核流程（初稿）"
    body = heading + "\n" + "高海拔測站氣壓與降雨數據經過檢核流程，已可公開使用。" + OTHER
    result = summary.extract(body, 3)
    assert result and heading not in result["quotes"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux capture timer")
@pytest.mark.parametrize("race", [False, True])
def test_capture_timer_during_handoff_is_idle_then_resumes(vm, tmp_path, monkeypatch, race):
    folder, scope = vm
    item = save(folder)
    data = {}
    original = capture.drain

    def freeze(*args, **kwargs):
        data.update(command(folder, "handoff", tmp_path / "move.okvm"))
        return original(*args, **kwargs)

    if race:
        monkeypatch.setattr(capture, "drain", freeze)
    else:
        data.update(command(folder, "handoff", tmp_path / "move.okvm"))
    idle = {"idle": True, "reason": "handoff_read_only"}
    assert command(folder, "capture-worker") == idle
    before = command(folder, "detail", item)["capture"]
    assert command(folder, "capture-worker") == idle
    assert command(folder, "detail", item)["capture"] == before and before["requests"] == 0
    with pytest.raises(db.Invalid, match="handoff_read_only"):
        capture.claim(folder, scope)
    monkeypatch.setattr(capture, "drain", original)
    command(folder, "cancel-handoff", "--confirm-no-active-copy", data["handoff_id"])
    monkeypatch.setattr(routes.Client, "follow", lambda self, url, obj: (url, page()))
    monkeypatch.setattr("keep_extract.browser.render", lambda *args, **kwargs: (None, b""))
    assert command(folder, "capture-worker") == {"idle": True}
    assert command(folder, "detail", item)["summary"]


@pytest.mark.parametrize(
    "block",
    [
        "<h2>Access denied for user errors</h2><pre>ERROR 1045: Access denied for user 'dev'</pre>",
        "<p>When login is required for a protected endpoint, return HTTP 401 with a challenge.</p>",
        "<p>In this example developers sign up to access the sandbox dashboard.</p>",
        "<p>一般系統會設計成使用者登入後才能查看個人儀表板與帳單紀錄。</p>",
        "<p>Never force visitors to enable JavaScript to read core prose.</p>",
        '<form><p>訂閱以閱讀每週前端技術電子報</p><input type="email"><button>訂閱</button></form>',
    ],
)
@pytest.mark.parametrize("kind", ["article", "rss"])
def test_public_technical_language_reaches_card(vm, block, kind):
    folder, scope = vm
    item = save(folder)
    if kind == "article":
        result = publisher.article(page(ARTICLE.replace("</h1>", "</h1>" + block)), URL)
    else:
        result = publisher.feed(issue_page("rss", ("one", "/one", block + f"<p>{BODY}</p>")), URL)
    assert result.candidate.level == 3
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["summary"] and BODY in card["content"] and "電子報" not in card["content"]


@pytest.mark.parametrize(
    "prompt",
    [
        "<p>Access denied. You do not have permission to view this page.</p>",
        "<h2>Login is required for access to this content.</h2>",
        "<p>Sign up to access the rest of this post.</p>",
        "<p>登入後才能查看剩餘內容。</p>",
        "<p>Please enable JavaScript to continue.</p>",
        "<form>訂閱以閱讀每週電子報，請先登入才能閱讀全文。</form>",
        "<form>訂閱以閱讀全文及每週電子報</form>",
    ],
)
def test_public_prose_does_not_override_restrictions(prompt):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", prompt + "</article>")), URL)


@pytest.mark.parametrize(
    "bad,reason",
    [
        ("<content>Subscribe to read this article.</content>", "wall"),
        ("<content type='html'>&lt;form&gt;&lt;input type='password'&gt;&lt;/form&gt;</content>", "wall"),
        (xhtml(BODY).replace("<div ", '<div class="hidden" '), "insufficient_evidence"),
        (xhtml(BODY).replace("<div ", '<div class="article-footer" '), "insufficient_evidence"),
    ],
)
def test_unusable_entries_do_not_leak_or_abort_issue(bad, reason):
    src = "https://paper.example/feed"
    feed = issue_page(
        "atom",
        ("one", "/one", xhtml(BODY)),
        ("bad", "/bad", f"<summary>{BODY}</summary>" + bad),
        ("two", "/two", xhtml(OTHER)),
    )
    client = Stub(feed)
    issue = routes.acquire(client, src, {})
    assert issue.candidate.body == BODY + "\n\n" + OTHER
    assert (issue.source["used"], issue.source["total"]) == (2, 3)
    assert [e["id"] for e in issue.source["entries"]] == ["one", "two"]
    with pytest.raises(Failure, match=reason):
        routes.acquire(client, src + "#bad", {})
    assert client.calls == [src, src]


def test_mixed_rss_isolation_and_selection_conflicts():
    src = "https://paper.example/feed"
    entries = [("one", "/one", BODY), ("pay", "/pay", "Sign in to read the full article."), ("two", "/two", OTHER)]
    assert publisher.feed(issue_page("rss", *entries), src).candidate.body == BODY + "\n\n" + OTHER
    for uid, link in (("old", "/another"), ("previous", "/old")):
        feed = issue_page("rss", *entries, ("old", "/old", BODY), (uid, link, OTHER))
        assert publisher.feed(feed, src + "#one").candidate.body == BODY
        with pytest.raises(Failure, match="ambiguous_entry"):
            publisher.feed(feed, src + ("#old" if uid == "old" else "#https://paper.example/old"))
    for uid, link in (("one", "/other"), ("other", "/one")):
        with pytest.raises(Failure, match="ambiguous_entry"):
            publisher.feed(issue_page("rss", *entries, (uid, link, OTHER)), src + "#one")


@pytest.mark.parametrize("kind", ["atom", "rss"])
def test_gated_entry_description_never_triggers_article_fetch(kind):
    src = "https://paper.example/feed"
    form = '<form><input type="password"></form>'
    if kind == "atom":
        bad = f'<summary type="html"><![CDATA[{form}]]></summary>'
        feed = issue_page(kind, ("bad", "/bad", bad), ("ok", URL, xhtml(BODY)))
    else:
        feed = issue_page(kind, ("bad", "/bad", form), ("ok", URL, BODY))
        feed = Page(200, feed.mime, feed.data.replace(b"content:encoded", b"description", 2))
    client = Stub(feed)
    assert routes.acquire(client, src, {}).candidate.body == BODY
    with pytest.raises(Failure, match="wall"):
        routes.acquire(client, src + "#bad", {})
    assert client.calls == [src, src]


@pytest.mark.parametrize("alias", ["feed", "rss", "feeds"])
def test_embedded_aliases_and_generic_channel_title(alias):
    src = f"https://{alias}.paper.example/feed"
    feed = issue_page("atom", ("one", URL, xhtml(BODY)))
    feed = Page(200, feed.mime, feed.data.replace("週報".encode(), b"Home"))
    client = Stub(feed)
    result = routes.acquire(client, src, {})
    assert result.candidate.level == 3 and result.candidate.title == f"{alias}.paper.example"
    assert client.calls == [src]
    for link in (URL, URL.replace("paper.", "blog.paper."), URL.replace("paper.", "paper.evil.")):
        client = Stub(issue_page("atom", ("one", link, f"<summary>{BODY}</summary>")))
        with pytest.raises(Failure, match="feed_miss"):
            routes.acquire(client, src + "#one", {})
        assert client.calls == [src]


@pytest.mark.parametrize("secondary", ["application/json", "application/pdf", "text/html"])
def test_atom_alternate_must_identify_one_html_entry(secondary):
    feed = issue_page("atom", ("one", URL, xhtml(BODY)))
    links = f'<link rel="alternate" type="{secondary}" href="/other"/><link type="text/html; charset=UTF-8" '
    feed = Page(200, feed.mime, feed.data.replace(b"<link ", links.encode()))
    if secondary == "text/html":
        with pytest.raises(Failure, match="ambiguous_entry"):
            publisher.feed(feed, URL + "#one")
    else:
        result = publisher.feed(feed, URL + "#one")
        assert result.candidate.body == BODY and result.source["entries"][0]["link"] == URL


def test_issue_caps_eligible_entries_and_skips_gated_tail():
    text = (
        "This is a completely valid public post with more than one hundred twenty characters of technical explanation."
    )
    rows = [(str(i), f"/{i}", f"<content>{text}</content>") for i in range(4)]
    feed = issue_page("atom", *rows, ("tail", "/tail", "<content>Subscribe to read the article.</content>"))
    issue = publisher.feed(feed, URL)
    assert issue.source["used"] == 4 and issue.source["total"] == 5
    assert issue.candidate.body == "\n\n".join([text] * 4)
    assert publisher.feed(issue_page("rss", ("id", URL, text[:-1] + "…")), URL).candidate.level == 1


@pytest.mark.parametrize("value", ["", "  ", URL, "item/"])
def test_og_template_declarations_only_require_nonblank_values_to_agree(value):
    hint = f'<meta property="og:url" content="{value}">'
    for extra in ("", f'<meta name="og:url" content="{URL}">'):
        raw = ARTICLE.replace("</head>", hint + extra + "</head>")
        assert publisher.article(page(raw), URL).candidate.level == 3
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace("</head>", '<meta name="og:url" content="/other"></head>')), URL)
    if not value.strip():
        raw = ARTICLE.replace("</head>", hint + '<meta property="og:image" content="/unverified.png"></head>')
        assert not publisher.image_hint(publisher.document(page(raw)), URL)


@pytest.mark.parametrize(
    "query",
    [
        "ref=hn",
        "s=20",
        "si=abcd",
        "mc_cid=abc&mc_eid=def",
        "ref=newsletter",
        "ref=twitter",
        "source=rss",
        "igsh=abc123",
        "msclkid=xyz999",
        "s=21",
    ],
)
def test_share_parameters_only_affect_article_metadata_and_permanent_aliases(query):
    target = f"{URL}?id=7&{query}"
    hint = f'<link rel="canonical" href="{URL}?id=7"><meta property="og:url" content="item?id=7">'
    raw = ARTICLE.replace("</head>", hint + "</head>")
    assert publisher.article(page(raw), target).candidate.level == 3
    for other in ("id=8", "id=7&s=search", "id=7&ref=branch", "id=7&id=7"):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace("id=7", other)), target)
    alias = URL.replace("paper.", "www.paper.") + "?id=7"
    assert routes.www_redirect(target, alias)
    assert not routes.www_redirect(alias, target)
    assert not routes.same_article(target, alias)
    assert not routes.same_article(target, URL + "?id=7")


def test_canonical_can_keep_some_but_not_change_share_parameters():
    target = URL + "?id=1&source=rss&ref=newsletter&id=2"
    kept = URL + "?id=1&ref=newsletter&id=2"
    raw = ARTICLE.replace("</head>", f'<link rel="canonical" href="{kept}"></head>')
    assert publisher.article(page(raw), target).candidate.level == 3
    for other in ("id=1&ref=twitter&id=2", "id=1&ref=newsletter", "id=2&ref=newsletter&id=1"):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace(kept, URL + "?" + other)), target)


def test_chinese_permalink_reaches_card_via_www(vm, transport, monkeypatch):
    folder, scope = vm
    responses, calls = transport
    host, alias = "https://paper.example", "https://www.paper.example"
    raw = host + "/台灣指南/?分類=技術&ref=newsletter"
    final = alias + quote("/台灣指南/?分類=技術&ref=newsletter", safe="/?=&").lower()
    declared = alias + quote("/台灣指南?分類=技術", safe="/?=")
    hint = f'<link rel="canonical" href="{declared}"><meta property="og:url" content="{alias}/台灣指南?分類=技術">'
    responses[host + "/robots.txt"] = responses[alias + "/robots.txt"] = Failure("gone", 404)
    responses[raw] = Failure("redirect", 301, location=final)
    responses[final] = page(ARTICLE.replace("</head>", hint + "</head>"))
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    item = save(folder, raw)
    assert capture.drain(folder, scope) == 2
    card = command(folder, "detail", item)
    assert card["url"] == card["canonical_url"] == raw
    assert card["evidence_level"] == "L3" and card["summary"]
    assert calls == [host + "/robots.txt", raw, alias + "/robots.txt", final]


@pytest.mark.parametrize("tag", ["canonical", "og:url"])
def test_legacy_http_metadata_does_not_authorize_downgrade(tag):
    old = "http://paper.example:80/news/台灣?id=1"
    target = "https://paper.example/news/%E5%8F%B0%E7%81%A3?id=1&source=rss"
    hint = f'<link rel="canonical" href="{old}">' if tag == "canonical" else f'<meta property="og:url" content="{old}">'
    raw = ARTICLE.replace("</head>", hint + "</head>")
    assert publisher.article(page(raw), target).candidate.level == 3
    assert not routes.same_article(old, target.split("&")[0])
    for bad in (old.replace(":80", ":443"), old.replace("paper.", "other."), old + "0", old.replace("台灣", "台北")):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace(old, bad)), target)


@pytest.mark.parametrize(
    "left,right",
    [
        ("/a%2Fb", "/a/b"),
        ("/a%3Fb", "/a?b"),
        ("/%252F", "/%2F"),
        ("?q=a%26b", "?q=a&b"),
        ("?q=a+b", "?q=a%20b"),
        ("?source=product", ""),
        ("?ref=123", ""),
        ("?s=22", ""),
    ],
)
def test_distinct_url_components_keep_their_meaning(left, right):
    raw = ARTICLE.replace("</head>", f'<link rel="canonical" href="{URL}{right}"></head>')
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(page(raw), URL + left)


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_encoded_feed_selector_keeps_real_ids_and_checks_collisions(kind):
    src = "https://paper.example/feed"
    link = URL + "/台灣%2F新聞"
    encoded = quote(link, safe=":/%")
    full = xhtml(BODY) if kind == "atom" else BODY
    feed = issue_page(kind, ("編號", encoded, full))
    for selector in [link, encoded.lower(), quote(encoded, safe=""), quote("編號")]:
        result = publisher.feed(feed, src + "#" + selector)
        assert result.source["entries"][0]["id"] == "編號" and result.source["entries"][0]["link"] == encoded
    with pytest.raises(Failure, match="feed_miss"):
        publisher.feed(feed, src + "#" + link.replace("%2F", "/"))
    duplicate = issue_page(kind, ("one", link, full), ("two", encoded, full))
    for fragment in ("#one", "#" + encoded, ""):
        with pytest.raises(Failure, match="ambiguous_entry"):
            publisher.feed(duplicate, src + fragment)


def test_chinese_feed_fragment_selects_embedded_short_post_without_opening_permalink():
    src = "https://paper.example/feed"
    link = URL + quote("/台灣技術指南/")
    post = NOTE_A + "\n" + NOTE_B
    assert 96 <= len(post) < 120
    for text, level in ((post, 3), (post[:-1], 1), (NOTE_A, 1)):
        feed = issue_page("rss", (link, link, text))
        result = publisher.feed(feed, src + "#" + link)
        assert result.candidate.level == level
        if level == 3:
            assert result.candidate.body == post and result.source["method"] == "entry"


@pytest.mark.parametrize(
    "block",
    [
        "<p>管理員請先登入才能查看系統日誌與稽核記錄，確認服務狀態。</p>",
        "<p>進入後台後，請先登入以查看 API 金鑰與設定。</p>",
        "<p>使用者登入後才能繼續設定雙因素驗證與硬體安全金鑰。</p>",
        "<p>Cloudflare returns a Checking your browser interstitial instead of JSON.</p>",
        "<p>Upstream providers flag unusual traffic when containers share an IP.</p>",
        "<p>A subscription is required for cloud sync across devices.</p>",
        "<p>The user clicks Sign in to continue the authorization handshake.</p>",
        "<h2>Access Denied</h2><pre>An error occurred (AccessDenied): Access Denied</pre>",
        "<pre>Access Denied</pre>",
        '<form><p>Sign up to read our weekly newsletter.</p><input type="email"></form>',
        '<form><p>Subscribe to continue receiving weekly engineering updates.</p><input type="email"></form>',
        "<form>訂閱以查看每週電子報<button>訂閱</button></form>",
        "<form>請先登入以發表意見<button>登入</button></form>",
    ],
)
@pytest.mark.parametrize("kind", ["article", "rss"])
def test_technical_examples_and_optional_forms(vm, block, kind):
    folder, scope = vm
    item = save(folder)
    if kind == "article":
        result = publisher.article(page(ARTICLE.replace("</p>", "</p>" + block, 1)), URL)
    else:
        result = publisher.feed(issue_page("rss", ("one", URL, f"<p>{BODY}</p>{block}<p>{OTHER}</p>")), URL)
    assert result.candidate.level == 3
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["summary"] and BODY in card["content"]
    assert ("Access Denied" in card["content"]) == ("Access Denied" in block)
    assert all(text not in card["content"] for text in ("newsletter", "updates", "電子報", "發表意見"))


def test_only_closed_external_login_modal_is_optional():
    modal = '<div class="modal fade"><form><input type="password"><button>Sign in</button></form></div>'
    raw = ARTICLE.replace("</body>", modal + "</body>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    for other in (
        ARTICLE.replace("</article>", modal + "</article>"),
        raw.replace("modal fade", "modal"),
        raw.replace("modal fade", "modal fade show"),
        raw.replace("modal fade", "modal fade in"),
        raw.replace("<div ", '<div style="display:block" '),
        raw.replace("<div ", '<div aria-modal="true" '),
        raw.replace("Sign in", "Sign in to continue reading"),
        raw.replace("</form>", '<input type="submit" value="Sign in to read the article"></form>'),
        raw.replace("<article>", "<div>").replace("</article>", "</div>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(other), URL)


@pytest.mark.parametrize(
    "gate",
    [
        "<p>Access Denied</p>",
        "<p>Access Denied (403)</p>",
        "<p>Checking your browser before accessing the site.</p>",
        "<p>We are checking your browser before accessing this site.</p>",
        "<p>We have detected unusual traffic from your network.</p>",
        "<p>Sorry, we detected unusual traffic.</p>",
        "<p>Sign in to continue.</p>",
        "<p>請先登入才能查看本篇完整內容。</p>",
        "<p>請先登入才能閱讀此文。</p>",
        "<p>登入後才能繼續。</p>",
        "<form>請先登入以發表意見。訂閱以查看完整文章。</form>",
        "<form>Sign up to read our newsletter. Sign in to continue.</form>",
        "<form>Subscribe to continue receiving the full article.</form>",
    ],
)
def test_technical_exceptions_do_not_hide_access_restrictions(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", gate + "</article>")), URL)


@pytest.mark.parametrize("prompt", ["Checking your browser", "Access Denied", "Login required"])
def test_feed_inline_gate_still_blocks_selected_entry(prompt):
    feed = issue_page("rss", ("one", URL, f"{BODY}<br>{prompt}<br>{OTHER}"))
    with pytest.raises(Failure, match="wall"):
        publisher.feed(feed, URL + "#one")


def test_feed_example_does_not_excuse_a_separate_access_prompt():
    html = f"<p>{BODY}</p><pre>Access Denied</pre><p>{OTHER}</p><br>Access Denied"
    with pytest.raises(Failure, match="wall"):
        publisher.feed(issue_page("rss", ("one", URL, html)), URL + "#one")


NOTE_A = "這份短文說明如何在全新的個人環境快速安裝並初始化本機資料庫，整個流程不需要任何雲端帳號或額外權限設定。"
NOTE_B = "完成初始化後即可直接貼上公開文章網址進行背景抓取與本機摘要，所有資料皆保存在私人目錄並支援離線匯出備份。"


@pytest.mark.parametrize(
    "extra",
    [
        '<h2 id="bench"><a href="#bench">#</a> 壓測結論</h2>',
        '<h3 id="結果">壓測結論<a href="#結果" aria-label="Permalink">¶</a></h3>',
        '<figure><a href="/images/arch.png"><img src="/images/arch.png" alt="架構圖"></a></figure>',
    ],
)
def test_short_note_local_links_are_not_more_links(extra):
    raw = f"<html><body><article><h1>安裝指引</h1><p>{NOTE_A}</p>{extra}<p>{NOTE_B}</p></article></body></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and NOTE_A in candidate.body and NOTE_B in candidate.body
    assert ("壓測結論" in candidate.body) == extra.startswith("<h")
    for bad in (
        raw.replace(NOTE_B, NOTE_A),
        raw.replace(NOTE_B, NOTE_B[:-1] + "..."),
        raw.replace(extra, '<h2 id="intro"><a href="#more">#</a> 壓測結論</h2>'),
        raw.replace(extra, '<h2 id="more"><a href="#more">Read more</a></h2>'),
        raw.replace(extra, '<h2 id="more"><a href="/more">#</a></h2>'),
        raw.replace(extra, '<figure><a href="/more"><img src="/i.png"></a></figure>'),
        raw.replace(extra, '<figure><a href="/i.png"><img src="/i.png">Read more</a></figure>'),
        raw.replace(extra, '<a href="/i.png"><img src="/i.png"></a>'),
    ):
        assert publisher.article(page(bad), URL).candidate.level < 3


@pytest.mark.parametrize("extra", ["<p>執行以下指令：</p><pre>ok init</pre>", "<p> </p><p></p>", ""])
def test_complete_short_note_preserves_code_quotes_and_excludes_byline(extra):
    raw = (
        '<html><body><article><header><h1>安裝指引</h1><a href="/authors/alice">Alice</a></header>'
        f"<p>「{NOTE_A}」</p>{extra}<p>（{NOTE_B}）</p></article></body></html>"
    )
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and "Alice" not in candidate.body
    assert ("ok init" in candidate.body) == ("<pre>" in extra)
    for bad in (
        raw.replace(NOTE_A, NOTE_B).replace("「", "（").replace("」", "）"),
        raw.replace(NOTE_B, "只有一句。"),
        raw.replace(NOTE_A, NOTE_A[:-1] + "..."),
        raw.replace("</header>", '</header><a href="/more">Read more</a>'),
        raw.replace("</header>", "</header><p>還有更多：</p>"),
    ):
        assert publisher.article(page(bad), URL).candidate.level < 3


def test_article_list_items_are_prose_but_link_lists_are_not():
    rows = [
        f"Version {i} fixes delays while rebuilding the offline search database for large projects." for i in range(5)
    ]
    intro = "The following changes are available in the latest stable release."
    raw = "<html><article><h1>Release notes</h1><p>" + intro + "</p><ul>"
    raw += "".join(f"<li>{s}</li>" for s in rows) + "</ul><pre>update</pre></article></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and all(candidate.body.count(s) == 1 for s in rows)
    links = raw.replace("<li>", '<li><a href="/else">').replace("</li>", "</a></li>")
    assert publisher.article(page(links), URL).candidate.level < 3


@pytest.mark.parametrize("layout", ["hero", "div", "rust", "go", "web"])
def test_article_title_in_nested_templates(layout):
    title = "<code>async fn</code> in traits is now stable"
    prose = f"<p>{NOTE_A}</p><p>{NOTE_B}</p>"
    hero = f'<header class="post-hero"><h1>{title}</h1></header>'
    teaser = '<article><h3><a href="/other">Other article</a></h3></article>'
    host, template = {
        "hero": ("paper.example", f"{hero}<main><article>{prose}</article>{teaser}</main>"),
        "div": ("paper.example", f'<div class="post">{hero}<div class="content">{prose}</div></div>'),
        "rust": ("blog.rust-lang.org", f'<section><div class="post"><h2>{title}</h2>{prose}</div></section>'),
        "go": (
            "go.dev",
            f'<main><div class="Article"><div class="markdown"><h1>{title}</h1>{prose}</div></div></main>',
        ),
        "web": ("web.dev", f'<article><h1>{title}</h1><div class="devsite-article-body">{prose}</div></article>'),
    }[layout]
    url = f"https://{host}/post"
    raw = f"<html><head><title>The Rust Blog</title></head><body>{template}</body></html>"
    candidate = publisher.article(page(raw), url).candidate
    assert candidate.level == 3 and candidate.title == "async fn in traits is now stable"
    assert NOTE_A in candidate.body and NOTE_B in candidate.body and "Other article" not in candidate.body
    if layout == "hero":
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</header>", "<p>Login required</p></header>")), url)
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(raw.replace(teaser, f"<article>{prose}</article>")), url)


@pytest.mark.parametrize("syntax", ["std::sync::Mutex", "(event) => handle(event)", "{id, slug}"])
def test_technical_prose_still_produces_verbatim_quotes(syntax):
    lines = [
        f"Using {syntax} simplifies configuration sharing in large applications.",
        f"The compiler verifies the types of {syntax} before packaging the module.",
    ]
    result = summary.extract("\n".join(lines), 5)
    assert result and result["quotes"][0] in lines
    code = "// This comment should never be selected for the reader.\nconst callback = (event) => handle(event);"
    assert not summary.extract(code, 5)


def test_company_figure_and_step_boundaries():
    lines = [
        "Acme Corp. and Example Inc. published a joint benchmark in Fig. 2 showing a 40% improvement.",
        "Step 1. Install the runtime package and verify the checksum against the release manifest.",
        "The report covers Linux, macOS, etc. across Python 3.12 and 3.14 environments.",
        "The new vendor is Acme Inc.",
        "Next year we will run a second trial.",
    ]
    assert list(filter(None, summary.sentences_in(" ".join(lines)))) == lines


@pytest.mark.parametrize("extra", ["", "<pre>ok status</pre>"])
def test_html5_optional_end_tags_require_closed_story(extra):
    raw = "<!doctype html>" + ARTICLE.replace("</article></body></html>", extra + "</article>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    for fragment in (raw.removeprefix("<!doctype html>"), raw.removesuffix("</article>"), raw + "<section>"):
        assert publisher.article(page(fragment), URL).candidate.level < 3


def test_site_masthead_cannot_promote_untitled_articles():
    for banner in ("<h1>Site</h1>", '<h1><a href="/">Home</a></h1>'):
        rows = f"<article><p>{BODY}</p><p>{OTHER}</p></article><article><h2>Read next</h2></article>"
        raw = f"<html><body><header>{banner}</header><main>{rows}</main></body></html>"
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(raw), URL)


@pytest.mark.parametrize(
    "example",
    [
        "No subscription is required to read this article or use the editor offline.",
        "No login required to try the example.",
        "Readers no longer need to sign up to read this article.",
        "改版取消了訂閱後才能閱讀全文的限制，大家也不必登入後才能閱讀文章。",
        "In the paid edition a subscription is required to publish components.",
        "The dialog says Sign in to continue using the deployment CLI.",
        'Instead of showing "This page isn\'t available" offer a search field.',
        "Our metrics stayed flat. Unusual traffic spikes exposed a bottleneck.",
        "The study compares “Sign in to read this article” with a shorter button label.",
        "介面研究比較「訂閱才能閱讀全文」和其他按鈕標示對讀者的影響。",
        "監控系統的管理員必須登入後才能查看頁面狀態與健康度。",
        "初次使用時，請先登入後查看完整設定步驟，然後啟動部署。",
    ],
)
def test_editorial_context_survives_capture(vm, example):
    folder, scope = vm
    item = save(folder)
    raw = ARTICLE.replace(OTHER, example + " " + OTHER)
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert example in card["content"] and card["summary"]


@pytest.mark.parametrize("kind", ["article", "rss", "atom"])
@pytest.mark.parametrize(
    "sample", ["Access Denied: S3 refused the operation", "HTTP 403\nAccess Denied", "Access Denied (403)\nupstream"]
)
def test_code_is_checked_in_context_even_after_flattening(vm, kind, sample):
    folder, scope = vm
    item = save(folder)
    markup = f"<pre>{sample}</pre><p>{BODY}</p><p>{OTHER}</p>"
    if kind == "article":
        raw = ARTICLE.replace(f"<p>{BODY}</p><p>{OTHER}</p>", markup)
        result = publisher.article(page(raw), URL)
    else:
        entry = xhtml(markup) if kind == "atom" else markup
        result = publisher.feed(issue_page(kind, ("note", URL, entry)), URL + "#note")
    assert result.candidate.level == 3 and sample in result.candidate.body
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    assert sample in command(folder, "detail", item)["content"]


@pytest.mark.parametrize("tag", ["article", "main", 'div class="post"', 'section itemprop="articleBody"'])
@pytest.mark.parametrize(
    "widget",
    [
        '<div class="modal fade"><h3>請先登入</h3><form><input type="password"><button>登入</button></form></div>',
        '<div class="top-bar"><a href="/">Home</a><form action="/login"><input type="password"></form></div>',
    ],
)
def test_unrelated_account_widgets_need_independent_article_evidence(tag, widget):
    raw = ARTICLE.replace("<article>", f"<{tag}>").replace("</article>", f"</{tag.split()[0]}>")
    raw = raw.replace("<body>", "<body>" + widget)
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (
        raw.replace(OTHER, BODY),
        raw.replace(OTHER, "短文。"),
        raw.replace("</form>", "Login required</form>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize(
    "label",
    [
        "Sign up to continue receiving weekly engineering updates",
        "Subscribe to access our free weekly newsletter",
        "訂閱以繼續接收每週電子報",
        "Sign up to view comments",
    ],
)
def test_optional_form_cannot_mask_a_second_gate(label):
    form = f'<form><p>{label}</p><input type="email"><button>Join</button></form>'
    raw = ARTICLE.replace("</article>", form + "</article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("Join", "Subscribe to read this article")), URL)


@pytest.mark.parametrize(
    "gate",
    [
        '<div class="modal fade show"><button>Sign in to continue</button></div>',
        "<dialog open><strong>訂閱後才能閱讀全文</strong></dialog>",
        '<div role="dialog" aria-modal="true"><button>Log in</button></div>',
        '<div class="paywall"><p>Subscribers only</p></div>',
        '<aside><div class="modal show"><form><input type="password"></form></div></aside>',
        '<div class="login-overlay"><p>Login required</p></div>',
        '<div class="overlay"><p>Subscribe to read this article</p></div>',
        '<div role="alertdialog"><button>Log in</button></div>',
        '<div class="top-bar"><form><input type="password"></form></div>',
        '<div class="modal fade"><form><input type="password"></form><p>Subscribe to keep reading</p></div>',
        '<div class="top-bar"><a href="/">Home</a><form><input type="password"></form><button>Sign in to read</button></div>',
    ],
)
def test_active_or_ambiguous_overlay_outside_article_blocks_both_parsers(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</body>", gate + "</body>")), URL)


@pytest.mark.parametrize(
    "gate",
    [
        "Subscribe to read this full article and unlock remaining paragraphs.",
        "請先登入以閱讀全文，解鎖完整內容。",
        "No subscription is required for previews. Sign in to read this article.",
        "<span>Subscribe</span><b> to read the full article</b>",
        "任何人都能查看目錄。訂閱後才能閱讀全文。",
        "<button>Sign in to continue reading</button>",
        "We have detected unusual traffic from your network.",
        "<span>Sign in</span><span>to read this article.</span>",
        "「請先登入」",
        "<form>Subscribe to view comments. Login required.</form>",
    ],
)
def test_rich_prose_and_code_cannot_hide_an_independent_gate(gate):
    blocked = f"<pre>HTTP 403\nAccess Denied</pre><p>{gate}</p>"
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", blocked + "</article>")), URL)
    with pytest.raises(Failure, match="wall"):
        publisher.feed(issue_page("rss", ("one", URL, f"<p>{BODY}</p><p>{OTHER}</p>{blocked}")), URL + "#one")


@pytest.mark.parametrize(
    "query",
    [
        "igsh=MzRlODBiNWFlZA==",
        "igsh=MzRlODBiNWFlZA%3d%3D",
        "igsh=QWE%3D",
        "&utm_source=reader&&",
        "openExternalBrowser=1",
        "srsltid=AfmBOop1234567890",
        "s=09&t=abc123XYZ",
        "t=xyz&s=09",
        "s=19&t=AbC123_xyZ",
        "t=AbC123_xyZ&s=19",
        "s=20&t=AbC123_xyZ",
        "t=AbC123_xyZ&s=20",
        "s=21&t=AbC123_xyZ",
        "t=AbC123_xyZ&s=21",
        "s=46&t=AbC123_xyZ",
        "t=AbC123_xyZ&s=46",
        "source=post_page-----abc",
        "gi=abcdef123456",
        "_hsmi=987654",
        "ref=substack",
        "r=1a2b3c&triedRedirect=true",
        "twclid=2-abc123XYZ",
        "gbraid=0AAAAAD_abc123",
        "ck_subscriber_id=987654321",
        "ref=email",
        "source=copy_link",
        "ref=reddit",
        "ref=producthunt",
        "source=share",
    ],
)
def test_article_declarations_can_omit_share_fields_only(query):
    target = URL + f"?id=1&{query}&id=2"
    known = URL + "?id=1&id=2"
    tags = f'<link rel="canonical" href="{known}"><meta property="og:url" content="{known}">'
    raw = ARTICLE.replace("</head>", tags + "</head>")
    assert publisher.article(page(raw), target).candidate.level == 3
    assert not routes.same_article(target, known)
    alias = known.replace("paper.", "www.paper.")
    assert routes.www_redirect(target, alias)
    assert not routes.same_article(target, alias)
    for bad in ("id=2&id=1", "id=2", "id=1&id=2&id=2", "id=1&id=2&ref=hn"):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace("id=1&id=2", bad)), target)


@pytest.mark.parametrize(
    "query",
    [
        "t=abc123XYZ",
        "s=09",
        "s=19",
        "t=123&s=19",
        "s=20&t=120",
        "s=21&t=123",
        "t=60&s=46",
        "s=46&id=8&t=abc",
        "s=21&t=abc&s=21",
        "source=post_page-----",
        "source=post_page-----abc%26id%3D2",
        "gi=123456789012",
        "gi=abc",
        "_hsmi=987abc",
        "t=abc&s=22",
        "t=abc&s=19&s=20",
        "s=20&t=abc&t=def",
        "s=19&id=8&t=abc",
        "r=1a2b3c",
        "triedRedirect=true",
        "r=123&triedRedirect=true",
        "r=1a2b3c&triedRedirect=false",
        "r=1a2b3c&r=other&triedRedirect=true",
        "r=1a2b3c&id=2&triedRedirect=true",
        "twclid=abc%26id%3D2",
        "gbraid=",
        "ck_subscriber_id=abc",
        "s=09&t=60",
        "s=09&t=",
        "s=09&t=xyz&t=123",
        "s=09&t=xyz&s=09&t=xyz",
        "s=09&foo=1&t=xyz",
        "igsh=abc===",
        "igsh=a%3Db",
        "igsh=%253D",
        "openExternalBrowser=0",
        "srsltid=",
        "srsltid=a%26id%3D2",
        "id=",
        "flag",
        "=",
        "source=other",
    ],
)
def test_ambiguous_or_functional_query_parts_cannot_disappear(query):
    raw = ARTICLE.replace("</head>", f'<link rel="canonical" href="{URL}"></head>')
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(page(raw), URL + "?" + query)


def test_substack_redirect_flag_alone_is_only_a_post_hint():
    url = "https://news.substack.com/p/hello"
    raw = ARTICLE.replace("</head>", '<link rel="canonical" href="/p/hello"></head>')
    assert publisher.article(page(raw), url + "?triedRedirect=true").candidate.level == 3
    for target in (
        url + "?triedRedirect=false",
        url + "?triedRedirect=true&triedRedirect=true",
        url + "?r=123&triedRedirect=true",
        url.replace(".com", ".com.other") + "?triedRedirect=true",
        url.replace("/p/", "/account/") + "?triedRedirect=true",
    ):
        doc = raw.replace("/p/hello", "/account/hello") if "/account/" in target else raw
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(doc), target)
    partial = raw.replace("/p/hello", "/p/hello?r=abc")
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(page(partial), url + "?r=abc&triedRedirect=true")


def test_metadata_exceptions_compose_without_granting_a_request_alias(vm):
    folder, scope = vm
    url = "https://www.paper.example/wiki/C_(語言)?&id=1&&igsh=YWJjZA%3D%3D&s=09&t=abcXYZ&"
    legacy = "http://paper.example:80/wiki/C_%28%E8%AA%9E%E8%A8%80%29?id=1"
    hint = '<meta property="og:url" content="/wiki/C_(語言)?id=1&igsh=YWJjZA==">'
    raw = ARTICLE.replace("</head>", f'<link rel="canonical" href="{legacy}">{hint}</head>')
    result = publisher.article(page(raw), url)
    item = save(folder, url)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["url"] == card["canonical_url"] == url and card["evidence_level"] == "L3"
    assert not routes.same_article(legacy, url)
    assert not routes.www_redirect(legacy, url)
    assert not routes.same_article(URL + "(x)", URL + "%28x%29")
    for bad in (
        legacy.replace("paper.", "www.www.paper."),
        legacy.replace(":80", ":8080"),
        legacy.replace("paper.", "unrelated."),
        legacy.replace("%28", "%2528"),
        legacy.replace("id=1", "id=2"),
    ):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace(legacy, bad)), url)


@pytest.mark.parametrize("sample", ["<pre>Access Denied (403)</pre>", "<h2>Access Denied</h2>"])
@pytest.mark.parametrize(
    "filler",
    [
        f"<p>{BODY}</p><p>{BODY}</p>",
        f"<p>{BODY}</p><p hidden>{OTHER}</p>",
        f"<p>{BODY}</p><p><a href='/related'>{OTHER}</a></p>",
        f"<p>{BODY}</p><form><p>{OTHER}</p></form>",
    ],
)
def test_code_exception_needs_two_independent_visible_paragraphs(sample, filler):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(f"<html><body><article><h1>Guide</h1>{filler}{sample}</article></body></html>"), URL)


def test_rich_prose_does_not_bypass_publisher_policy():
    for tag, code in (
        ('<meta name="robots" content="noarchive">', "no_store"),
        ('<script type="application/ld+json">{"isAccessibleForFree":false}</script>', "restricted"),
    ):
        with pytest.raises(Failure, match=code):
            publisher.article(page(ARTICLE.replace("</head>", tag + "</head>")), URL)


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_feed_raw_newline_prompt_does_not_inherit_example_context(kind):
    text = f"<p>{BODY}</p><pre>HTTP 403\nAccess Denied</pre><p>{OTHER}</p>Preview\nAccess Denied\nEnd"
    entry = xhtml(text) if kind == "atom" else text
    with pytest.raises(Failure, match="wall"):
        publisher.feed(issue_page(kind, ("one", URL, entry)), URL + "#one")


@pytest.mark.parametrize("part", ["igsh=abc%3D", "srsltid=xyz", "s=09&t=abc", "openExternalBrowser=1"])
def test_no_share_omissions_on_homepage_or_feed_permalinks(part):
    base = "https://paper.example/"
    raw = ARTICLE.replace("</head>", f'<link rel="canonical" href="{base}"></head>')
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(page(raw), base + "?" + part)
    link = f"{URL}?{part}".replace("&", "&amp;")
    with pytest.raises(Failure, match="feed_miss"):
        publisher.feed(issue_page("rss", ("one", link, BODY)), base + "feed#" + URL)


@pytest.mark.parametrize("label", ["Sign in to continue", "登入以管理收藏"])
@pytest.mark.parametrize("button", ["<button>{}</button>", '<input type="submit" value="{}">'])
def test_top_bar_login_action_needs_separate_story_and_no_reading_gate(label, button):
    widget = (
        '<div class="top-bar"><a href="/">Home</a><form><input type="password">'
        + button.format(label)
        + "</form></div>"
    )
    raw = ARTICLE.replace("<body>", "<body>" + widget)
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    assert publisher.article(page(raw.replace(">Home<", "><")), URL).candidate.level == 3
    for other in (
        raw.replace(OTHER, BODY),
        raw.replace(label, "Sign in to continue reading"),
        raw.replace(label, "請先登入以閱讀全文"),
        raw.replace("</form>", "<p>Login required</p></form>"),
        raw.replace("</form>", '<input type="submit" value="Subscribe to read"></form>'),
        raw.replace("</form>", "<span>Captcha</span></form>"),
        raw.replace("top-bar", "top-bar modal show"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(other), URL)


@pytest.mark.parametrize(
    "invite",
    ["每週五寄送技術摘要，歡迎訂閱以獲得最新文章通知。", "Subscribe to read our weekly digest in your inbox."],
)
def test_inline_digest_removes_only_the_invitation(invite):
    widget = f'<form><p>{invite}</p><input type="email"><button>Subscribe</button></form>'
    raw = ARTICLE.replace("</article>", widget + "</article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gate in ("Subscribe to read this article", "訂閱以閱讀全文", "Subscription required"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</form>", f"<p>{gate}</p></form>")), URL)


@pytest.mark.parametrize("og_url", ["/", "https://paper.example/", "https://www.paper.example/"])
@pytest.mark.parametrize("extra", ["", "<pre>example()</pre>"])
def test_verified_article_ignores_homepage_og_as_a_unit(og_url, extra):
    head = (
        '<link rel="canonical" href="item">'
        f'<meta property="og:url" content="{og_url}">'
        '<meta property="og:title" content="Sign in"><meta property="og:description" content="Login required">'
        '<meta property="og:site_name" content="海拔與降雨"><meta property="og:image" content="/wrong.png">'
        '<meta property="og:type" content="video.movie"><meta property="article:published_time" content="1999">'
    )
    doc = page(ARTICLE.replace("</head>", head + "</head>").replace("</article>", extra + "</article>"))
    result = publisher.article(doc, URL)
    assert result.candidate.level == 3 and result.candidate.title == "海拔與降雨"
    assert BODY in result.candidate.body and not result.candidate.cover_candidate
    assert not publisher.image_hint(publisher.document(doc), URL)
    fallback = parse.article(doc, URL, "metadata", False, "article")
    assert fallback.title == result.candidate.title and not fallback.body and not fallback.published


@pytest.mark.parametrize(
    "identity",
    [
        '<meta property="og:url" content="/">',
        '<link rel="canonical" href=" "><meta property="og:url" content="/">',
        '<link rel="canonical" href="/other"><meta property="og:url" content="/">',
        '<link rel="canonical" href="item"><meta property="og:url" content="https://other.example/">',
        '<link rel="canonical" href="item"><meta property="og:url" content="/?id=17">',
        '<link rel="canonical" href="item"><meta name="og:url" content="/"><meta property="og:url" content="/other">',
    ],
)
def test_homepage_og_cannot_override_uncertain_article_identity(identity):
    doc = page(ARTICLE.replace("</head>", identity + "</head>"))
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(doc, URL)
    with pytest.raises(Failure, match="identity_mismatch"):
        parse.article(doc, URL, "full", False, "article")
    with pytest.raises(Failure, match="identity_mismatch"):
        parse.article(doc, URL, "full", False)


@pytest.mark.parametrize(
    "text",
    [
        "使用者點擊授權按鈕後會導回站內畫面，完成登入後繼續。",
        "系統會在逾時後要求使用者請先登入。",
        "登入頁面會提示訪客登入後繼續。",
        "本網站不需要登入才能閱讀全文。",
        "讀者無須登入才能閱讀全文。",
        "「請先登入以閱讀全文」是台灣新聞網站常見提示。",
        "當文章下方跳出『請先登入以閱讀全文』的提示框時，讀者往往會關閉分頁。",
        "Readers don't have to sign in to read the full article.",
        "Visitors do not have to sign in to read this article.",
        "In our audit, the banner displayed 'Sign in to continue reading' even on free essays.",
        "'Sign in to continue reading' appeared on free essays too.",
    ],
)
def test_reported_access_prompt_is_retained_in_public_prose(text):
    raw = ARTICLE.replace(f"<p>{OTHER}", f"<p>{text}</p><p>{OTHER}")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3 and text in result.candidate.body
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace(text, text + " 請先登入以閱讀全文。")), URL)


@pytest.mark.parametrize("label", ["登入後收藏", "登入以追蹤作者", "請先登入以加入書籤", "登入後按讚"])
def test_public_article_actions_do_not_authorize_reading(label):
    for widget in ("<button>{}</button>", "<form><button>{}</button></form>", '<span role="button">{}</span>'):
        raw = ARTICLE.replace("</article>", widget.format(label) + "</article>")
        candidate = publisher.article(page(raw), URL).candidate
        assert candidate.level == 3 and label not in candidate.body
        for suffix in ("並閱讀全文", "。訂閱後才能查看剩餘內容。", "與解鎖文章"):
            with pytest.raises(Failure, match="wall"):
                publisher.article(page(raw.replace(label, label + suffix)), URL)


@pytest.mark.parametrize(
    "sentence",
    [
        "Many publishers require readers to subscribe to read the full article, while others rely on sponsorships.",
        "When users sign in to view this page, the server validates the session cookie.",
        "Access denied to the S3 bucket usually indicates an IAM policy mismatch.",
        "Just a moment ago, the maintainers published a security patch.",
        "目前多數新聞平台會要求讀者訂閱後閱讀全文，這種模式已成為常態。",
        "使用者登入後即可閱讀完整文章內容，這是常見的會員分級架構設計。",
    ],
)
def test_reading_policy_discussion_and_error_explanations(sentence):
    raw = ARTICLE.replace(f"<p>{OTHER}", f"<p>{sentence}</p><p>{OTHER}")
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and sentence in candidate.body
    for gate in ("Please sign in to view this page.", "請先登入後閱讀全文。", "Access denied to this article."):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(sentence, sentence + " " + gate)), URL)


@pytest.mark.parametrize(
    "gate",
    [
        "We require readers to subscribe to read the full article.",
        "Access denied to the requested page.",
        "Just a moment... Checking your browser.",
        "使用者登入後即可閱讀完整文章內容。",
        "本平台要求讀者訂閱後閱讀全文。",
        "請登入後收藏並繼續閱讀。",
    ],
)
def test_reader_facing_access_prompts_are_still_gates(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", f"<p>{gate}</p></article>")), URL)


@pytest.mark.parametrize(
    "example",
    [
        '<pre><code>{"@type":"NewsArticle","isAccessibleForFree":false}</code></pre>',
        '<!-- "isAccessibleForFree":false -->',
        '<script type="application/ld+json">{"@graph":[{"@type":"Article","isAccessibleForFree":true},'
        '{"@type":"Article","name":"Paid Related","isAccessibleForFree":false}]}</script>',
        '<script type="application/ld+json">{"@type":"NewsArticle","url":"/news/related",'
        '"isAccessibleForFree":false}</script>',
        '<script type="application/ld+json">{"@type":"Article","isAccessibleForFree":true,'
        '"relatedLink":{"isAccessibleForFree":false}}</script>',
    ],
)
def test_public_code_and_related_schema_are_not_page_restrictions(example):
    doc = page(ARTICLE.replace(f"<p>{OTHER}", example + f"<p>{OTHER}"))
    candidate = publisher.article(doc, URL).candidate
    assert candidate.level == 3 and OTHER in candidate.body
    assert ("isAccessibleForFree" in candidate.body) == example.startswith("<pre>")
    assert parse.article(doc, URL, "full", False, "article").level >= 2


@pytest.mark.parametrize(
    "schema",
    [
        '{"isAccessibleForFree":"False"}',
        '{"@type":"Article","isAccessibleForFree":false}',
        '{"@graph":[{"@type":"Article","url":"/other","isAccessibleForFree":true},'
        '{"@type":"NewsArticle","mainEntityOfPage":{"@id":"/news/item"},"isAccessibleForFree":false}]}',
        '[{"@type":"WebPage","mainEntity":{"@type":"Article","isAccessibleForFree":false}}]',
        '{"@type":"Article","isAccessibleForFree":true,"hasPart":[{"isAccessibleForFree":false}]}',
        '{"@graph":[{"@type":"Article","name":"Related","isAccessibleForFree":true},'
        '{"@type":"Article","name":"海拔與降雨","isAccessibleForFree":false}]}',
        '[{"@graph":[{"@type":"Article","@id":"/news/item#story","isAccessibleForFree":false}]}]',
        '{"@type":"Article","isAccessibleForFree":false,',
    ],
)
def test_restricted_main_schema_stops_primary_and_fallback(schema):
    tag = f'<script type="Application/LD+JSON; charset=utf-8">{schema}</script>'
    doc = page(ARTICLE.replace("</head>", tag + "</head>"))
    with pytest.raises(Failure, match="restricted"):
        publisher.article(doc, URL)
    with pytest.raises(Failure, match="restricted"):
        parse.article(doc, URL, "full", False, "article")


@pytest.mark.parametrize("extra", ["", "<pre>build --release</pre>"])
def test_long_release_keeps_all_paragraphs_and_summary(extra):
    rows = [f"第 {i} 段說明專案版本變更與相容性測試結果，包含模組細節與實測數據供工程師查閱。" for i in range(520)]
    notes = "".join(f"<p>{row}</p>" for row in rows)
    raw = f"<html><body><article><h1>Release Notes</h1>{extra}{notes}</article></body></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and all(row in candidate.body for row in rows)
    assert summary.extract(candidate.body, 1)
    assert publisher.article(page(raw.removesuffix("</article></body></html>")), URL).candidate.level < 3
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace(rows[-1], "訂閱後閱讀全文。")), URL)


@pytest.mark.parametrize("extra", ["", "<pre>example()</pre>"])
@pytest.mark.parametrize("ending", ["故事還在繼續……", " Stay tuned..."])
def test_finished_prose_before_a_closing_ellipsis(extra, ending):
    raw = ARTICLE.replace(OTHER, OTHER + ending)
    raw = raw.replace("</h1>", "</h1>" + extra)
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and ending.strip() in candidate.body
    for teaser in ("…", " Read more...", " 繼續閱讀……", " unfinished..."):
        doc = raw.replace(ending, teaser)
        if teaser == " unfinished...":
            doc = doc.replace(OTHER, OTHER[:-1])
        assert publisher.article(page(doc), URL).candidate.level < 3


def test_html5_closed_main_and_chart_preserve_only_independent_prose():
    raw = "<!doctype html>" + ARTICLE.replace("article>", "main>").removesuffix("</body></html>")
    raw = raw.replace(f"<p>{OTHER}", f'<canvas id="chart"></canvas><p>{OTHER}')
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and OTHER in candidate.body and "chart" not in candidate.body
    for partial in (raw.removesuffix("</main>"), raw.replace(OTHER, ""), raw.replace(OTHER, OTHER + "…")):
        assert publisher.article(page(partial), URL).candidate.level < 3


def test_short_chinese_article_can_have_a_separate_login_button():
    bar = '<div class="top-bar"><a href="/"><img src="/logo"></a><form><button>請先登入</button></form></div>'
    article = f"<article><h1>設定筆記</h1><p>{NOTE_A}</p><p>{NOTE_B}</p></article>"
    raw = f"<html><body>{bar}{article}</body></html>"
    assert publisher.article(page(raw), URL).candidate.level == 3
    for partial in (raw.replace(NOTE_B, NOTE_A), raw.replace("請先登入", "請先登入以閱讀全文")):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(partial), URL)


@pytest.mark.parametrize(
    "state", ['aria-modal="true"', 'aria-hidden="false"', 'data-state="open"', 'style="opacity:1"', "open"]
)
def test_inactive_modal_requires_unambiguous_classes_and_independent_article(state):
    widget = '<div class="modal opacity-0"><form><input type="password"><button>Sign in</button></form></div>'
    raw = ARTICLE.replace("<body>", "<body>" + widget)
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for active in (
        raw.replace("<div ", f"<div {state} "),
        raw.replace("opacity-0", "opacity-0 opacity-100"),
        raw.replace("Sign in", "Sign in to read the full article"),
        raw.replace(OTHER, BODY),
        ARTICLE.replace("</article>", widget + "</article>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(active), URL)


def test_logo_heading_and_nested_recommendation_are_not_a_second_story():
    banner = '<div class="site-header"><h1>Company</h1></div>'
    teaser = "<article><h2>Related</h2><p>Short summary one.</p><p>Short summary two.</p></article>"
    plain = ARTICLE.replace("article>", "div>").replace("<body>", "<body>" + banner)
    nested = ARTICLE.replace("</article>", f"<section>{teaser}</section></article>")
    for raw in (plain, nested):
        candidate = publisher.article(page(raw), URL).candidate
        assert candidate.title == "海拔與降雨" and candidate.level == 3 and "Short summary" not in candidate.body
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(nested.replace("Short summary one.", BODY)), URL)


@pytest.mark.parametrize(
    "example",
    [
        "<h2>Access Denied (403)</h2>",
        "<table><tr><td>403</td><td>Access Denied</td></tr></table>",
        "<ul><li>Access Denied: 請確認 IAM Role 是否有 S3 讀取權限。</li></ul>",
        "<blockquote>Please sign in to continue reading this article.</blockquote>",
        "<blockquote><p>請先登入才能閱讀全文。</p></blockquote>",
    ],
)
def test_technical_example_requires_independent_prose(example):
    raw = ARTICLE.replace(f"<p>{OTHER}", f"{example}<p>{OTHER}")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3
    assert any(text in result.candidate.body for text in ("Access Denied", "sign in", "請先登入"))
    for blocked in (raw.replace(OTHER, BODY), raw.replace("</article>", "<p>Login required</p></article>")):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


@pytest.mark.parametrize(
    "gate",
    [
        "<p>『請先登入以閱讀全文』</p>",
        "<p>'Sign in to continue reading'</p>",
        "<p>本篇僅開放部分內容，請先登入。</p>",
        "<p>訪客請先登入。</p>",
        "<p>請完成登入後繼續。</p>",
        "<p>當您想看更多時，請先登入。</p>",
        "<p>溫馨提示：請先登入。</p>",
        "<p>欲瀏覽剩餘段落，登入後繼續。</p>",
        "<blockquote><button>Sign in to continue</button></blockquote>",
        "<blockquote><form><input type=password></form></blockquote>",
        "<li>Access Denied: Sign in to read this article.</li>",
        "<td>Access Denied (403). Checking your browser.</td>",
        "<h2>Access Denied (403)</h2><p>Access Denied</p>",
    ],
)
def test_technical_context_does_not_excuse_a_real_prompt(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", gate + "</article>")), URL)


@pytest.mark.parametrize(
    "reference",
    [
        "<table><tr><th>Code</th><th>Message</th></tr><tr><td>403</td><td>Access Denied</td></tr></table>",
        "<ul><li>Access Denied: 請確認 IAM Role 是否有 S3 讀取權限。</li><li>Timeout: 請檢查出站規則。</li></ul>",
    ],
)
def test_short_technical_reference_needs_two_complete_paragraphs(reference):
    first = NOTE_A + "以下說明如何確認執行結果。"
    second = NOTE_B + "若同步失敗，可以先比對錯誤訊息。"
    note = f"<html><article><h1>排錯指南</h1><p>{first}</p><p>{second}</p>{reference}</article></html>"
    candidate = publisher.article(page(note), URL).candidate
    assert candidate.level == 3 and len(candidate.body) < 240 and "Access Denied" in candidate.body
    for bad in (note.replace(second, "簡述。"), note.replace(first, first[:-1] + "…"), note.replace(second, first)):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)
    incomplete = (
        note.replace("Access Denied", "逾時").replace("逾時</td>", "逾時…</td>").replace("規則。</li>", "規則…</li>")
    )
    for bad in (incomplete, note.replace("Access Denied", "網路異常").replace(second, "簡述。")):
        assert publisher.article(page(bad), URL).candidate.level < 3


@pytest.mark.parametrize("query", ["t=opaque&s=20", "s=20&t=opaque", "t=120&s=20", "s=20&t=120"])
def test_declared_time_cannot_drop_just_its_share_partner(query):
    target = URL + "?" + query
    assert parse.matches_metadata(target, target)
    assert not parse.matches_metadata(URL + "?" + next(x for x in query.split("&") if x.startswith("t=")), target)


@pytest.mark.parametrize("encoded_first", [True, False])
def test_pasted_unicode_path_replays_original_spelling(vm, encoded_first):
    folder, _ = vm
    path = "/文章/範例"
    first, other = (quote(path).lower(), path) if encoded_first else (path, quote(path))
    url = URL + first + "?id=1#part"
    saved = command(folder, "add", url)
    again = command(folder, "save", raw=(URL + other + "?id=1#part").encode())
    assert again == dict(saved, replayed=True)
    assert command(folder, "detail", saved["item_id"])["url"] == url
    for distinct in (URL + "/文章%2F範例?id=1#part",
                     url.replace("id=1", "id=2"), url.replace("part", "second"),
                     url.replace("https:", "http:"), url.replace("id=1", "id=1&utm_source=mail")):
        assert save(folder, distinct) != saved["item_id"]


def test_paste_reuses_legacy_literal_receipt_without_relaxing_external_requests(vm):
    folder, _ = vm
    destination = command(folder, "status")["sync_generation"]
    url = URL + "/文章"
    legacy = {"request_id": "url:" + db.digest(url.encode()), "url": url}
    args = ("receive", "--destination", destination)
    first = command(folder, *args, raw=db.encode(legacy).encode())
    assert command(folder, "add", URL + "/" + quote("文章")) == dict(first, replayed=True)
    assert command(folder, "add", url) == dict(first, replayed=True)
    with pytest.raises(ValueError):
        command(folder, *args, raw=db.encode(legacy | {"url": URL + "/different"}).encode())


def test_pasted_url_is_trimmed_before_request_identity(vm):
    folder, _ = vm
    url = URL + "?id=2&id=1#章節"
    padded = " \t　" + url + "  \r\n"
    saved = command(folder, "add", padded)
    assert saved["status"] == "saved" and not saved["replayed"]
    for result in (command(folder, "save", raw=padded.encode()), command(folder, "add", url)):
        assert result == dict(saved, replayed=True)
    assert command(folder, "detail", saved["item_id"])["url"] == url
    for invalid in (" \t　", URL + " path", URL + "\n" + URL, URL + "\x00"):
        with pytest.raises(ValueError, match="invalid_url"):
            command(folder, "save", raw=invalid.encode())
    with pytest.raises(ValueError, match="invalid_url"):
        command(
            folder,
            "receive",
            "--destination",
            command(folder, "status")["sync_generation"],
            raw=db.encode({"request_id": "external", "url": padded}).encode(),
        )


@pytest.mark.parametrize(
    "incoming,declared",
    [
        ("paper.example/posts/guide?ref=hn", "www.paper.example/posts/guide"),
        ("m.paper.example/posts/guide?s=46&t=abc123", "www.paper.example/posts/guide"),
        ("m.paper.example/posts/guide?openExternalBrowser=1", "paper.example/posts/guide"),
        ("mobile.paper.example/posts/guide?id=7&ref=hn", "www.paper.example/posts/guide/?id=7"),
        ("en.m.wikipedia.org/wiki/Python_%28language%29", "en.wikipedia.org/wiki/Python_(language)"),
        ("www.paper.example/書籍_(上)?ref=hn&id=1&id=2", "paper.example/書籍_%28上%29?id=1&id=2"),
    ],
)
@pytest.mark.parametrize("status", [301, 308])
def test_permanent_alias_can_canonicalize_a_shared_article(transport, incoming, declared, status):
    start, final = "https://" + incoming, "https://" + declared
    responses, calls = transport
    responses[f"https://{incoming.split('/')[0]}/robots.txt"] = Failure("gone", 404)
    responses[start] = Failure("redirect", status, location=final)
    robots = f"https://{declared.split('/')[0]}/robots.txt"
    responses[robots] = Page(200, "text/plain", b"User-agent: *\nDisallow: /")
    with pytest.raises(Failure, match="^robots$"):
        routes.Client().follow(start, None)
    assert calls == list(responses)
    responses[robots] = Failure("gone", 404)
    responses[final] = page()
    assert routes.acquire(routes.Client(), start, {}, render=lambda *a, **kw: (None, b"")).candidate.level == 3
    assert calls[-1] == final and parse.matches_metadata(final, start)


@pytest.mark.parametrize(
    "start,final",
    [
        ("mobile.paper.example/a", "blog.paper.example/a"),
        ("paper.example/a", "mobile.paper.example/a"),
        ("mobile.www.paper.example/a", "www.paper.example/a"),
        ("mobile.paper.example/a?ref=hn", "www.paper.example/b"),
        ("paper.example/?ref=hn", "www.paper.example/"),
        ("paper.example/a%2Fb", "www.paper.example/a/b"),
        ("paper.example/a%2528b", "www.paper.example/a(b"),
        ("paper.example/a?q=%28x%29", "www.paper.example/a?q=(x)"),
        ("paper.example/a?id=1&ref=hn&id=2", "www.paper.example/a?id=2&id=1"),
        ("paper.example/a?id=1&ref=hn", "www.paper.example/a?id=2"),
        ("paper.example/a?s=46&t=abc", "www.paper.example/a?s=46"),
        ("paper.example/a?s=46&t=123", "www.paper.example/a"),
        ("m.paper.example/a?ref=hn", "www.paper.example/a?ref=twitter"),
    ],
)
def test_shared_alias_must_keep_functional_parameters_and_path(start, final):
    assert not routes.www_redirect("https://" + start, "https://" + final)


@pytest.mark.parametrize(
    "path,query",
    [
        ("blog.example/guide", "_hsenc=p2ANqtz-abc123XYZ&_hsmi=345678901"),
        ("blog.example/guide", "_hsmi=123&_hsenc=abc_xyz-12"),
        ("demo.substack.com/p/report", "r=1a2b3c&utm_campaign=post&utm_medium=web"),
        ("demo.substack.com/p/report", "publication_id=123&post_id=456&isFreemail=true&r=1a2b&triedRedirect=true"),
        ("newsletter.example.org/p/issue-42/", "triedRedirect=true"),
        ("newsletter.example.org/p/issue-42", "post_id=456&publication_id=123&isFreemail=false&r=abc"),
        ("medium.com/@alice/how-to-write", "source=friends_link"),
        ("medium.com/@alice/how-to-write", "source=collection_home"),
        ("engineering.medium.com/report", "source=friends_link&gi=abcdef123456"),
        ("medium.com/@author/distributed-locks-123456", "source=rss-1234567890ab------2"),
        ("engineering.medium.com/report", "source=rss-abcdef012345------2"),
        ("medium.com/@author/story", "sk=" + "ab12" * 8),
        ("medium.com/my-pub/my-post-abcdef123456", "source=rss----1234567890ab---4"),
        ("publisher.example/my-post-abcdef123456", "source=rss----2615bd06b42e---4"),
        ("engineering.example/my-post-abcdef123456", "source=rss-1234567890ab------2"),
        ("publisher.example/my-post-abcdef123456", "sk=" + "ab12" * 8),
        ("blog.example.org/posts/sqlite-wal/", "ref=daily-tech-newsletter"),
        ("blog.example.org/blog/sqlite-wal", "ref=tldr-newsletter"),
        ("blog.example.org/2026/12/sqlite-wal/", "ref=tldr-newsletter"),
        ("blog.example.org/p/sqlite-wal", "ref=tldr-newsletter"),
        ("blog.example.org/posts/%E6%B8%AC%E8%A9%A6", "ref=daily-newsletter"),
        ("blog.example.org/2026/01/測試", "ref=daily-newsletter"),
        ("blog.example.org/2026/12/31/sqlite-wal-notes/", "ref=tech-newsletter"),
        ("blog.example.org/2024/02/29/實作筆記", "ref=dev-weekly-newsletter"),
    ],
)
def test_newsletter_sharing_metadata_and_redirect_use_same_rules(path, query):
    base = "https://" + path
    incoming = f"{base}?id=12&{query}&id=13"
    known = base + "?id=12&id=13"
    hint = f'<link rel="canonical" href="{known}"><meta property="og:url" content="{known}">'
    assert publisher.article(page(ARTICLE.replace("</head>", hint + "</head>")), incoming).candidate.level == 3
    assert routes.www_redirect(incoming, known.replace("https://", "https://www."))
    assert not parse.matches_metadata(base, incoming)
    assert not parse.matches_metadata(incoming, known)
    assert not parse.matches_metadata(known, incoming + "&extra=1")
    assert not parse.matches_metadata(known + "&id=14", incoming)
    assert not parse.matches_metadata(known.replace("?id", "-other?id"), incoming)
    assert not routes.same_article(incoming, known)


@pytest.mark.parametrize(
    "path,query",
    [
        ("blog.example/blog", "_hsenc=abc%26id%3D2&_hsmi=2"),
        ("blog.example/blog", "_hsenc=&_hsmi=21"),
        ("blog.example/blog", "_hsenc=abc&_hsmi=abc"),
        ("blog.example/blog", "_hsenc=abc&_hsmi=123&_hsenc=other"),
        ("demo.substack.com/p/report", "r=123"),
        ("demo.substack.com/p/report", "r=abc&r=def"),
        ("demo.substack.com/p/report", "post_id=42"),
        ("demo.substack.com/p/report", "publication_id=1&post_id=2&isFreemail=maybe"),
        ("demo.substack.com/p/report", "publication_id=1&post_id=2&post_id=3&isFreemail=true"),
        ("demo.substack.com/p/report", "publication_id=1&post_id=x&isFreemail=true"),
        ("newsletter.example.org/posts/issue", "triedRedirect=true"),
        ("newsletter.example.org/p/issue/other", "triedRedirect=true"),
        ("newsletter.example.org/p/issue", "triedRedirect=false"),
        ("medium.com.example.org/@alice/story", "source=friends_link"),
        ("medium.com/", "source=friends_link"),
        ("medium.com.example.org/@alice/story", "source=rss-abcdef012345------2"),
        ("medium.com/@alice/story", "source=rss-abcdef012345------2&source=share"),
        ("medium.com/@alice/story", "source=rss-abcdef012345------2%26id%3D4"),
        ("medium.com/@alice/story", "source=rss-abcdef012345------3"),
        ("medium.com/@alice/story", "source=rss-abcdef01234g------2"),
        ("medium.com/", "source=rss-abcdef012345------2"),
        ("medium.com/@alice/story", "sk=" + "a" * 31),
        ("medium.com/@alice/story", "sk=" + "g" * 32),
        ("other.example/report", "sk=" + "ab12" * 8),
        ("medium.com/my-pub/story", "source=rss----1234567890ab---2"),
        ("medium.com/my-pub/story", "source=rss----1234567890ab---4&source=rss"),
        ("medium.com.example.org/my-post-abcdef123456", "sk=" + "ab12" * 8),
        ("publisher.example/my-post-abcdef12345", "source=rss----1234567890ab---4"),
        ("publisher.example/my-post-abcdef123456", "source=rss----1234567890ag---4"),
        ("publisher.example/my-post-abcdef123456", "source=collection_home"),
        ("publisher.example/my-post-abcdef123456", "sk=" + "ab12" * 8 + "&SK=other"),
        ("publisher.example/my-post-abcdef123456/other", "sk=" + "ab12" * 8),
        ("publisher.example/my-post%2Fother-abcdef123456", "sk=" + "ab12" * 8),
        ("blog.example/2026/13/slug", "ref=daily-newsletter"),
        ("blog.example/2026/13/01/slug", "ref=daily-newsletter"),
        ("blog.example/2026/01/00/slug", "ref=daily-newsletter"),
        ("blog.example/2026/01/32/slug", "ref=daily-newsletter"),
        ("blog.example/2026/01/1/slug", "ref=daily-newsletter"),
        ("blog.example/2026/01/31/slug/other", "ref=daily-newsletter"),
        ("blog.example/2026/01/31/a%2Fb", "ref=daily-newsletter"),
        ("blog.example/2026/01/31/slug", "ref=daily-newsletter&ref=hn"),
        ("blog.example/p/a%2Fb", "ref=daily-newsletter"),
        ("blog.example/blog/%2E%2E", "ref=daily-newsletter"),
        ("blog.example/posts/a%252Fb", "ref=daily-newsletter"),
        ("blog.example/blog/slug/other", "ref=daily-newsletter"),
        ("blog.example/2026/01/slug", "ref=daily-newsletter&ref=another-newsletter"),
        ("blog.example/posts/item", "ref=daily--tech-newsletter"),
        ("blog.example/posts/item", "ref=daily-tech-newsletter&ref=hn"),
        ("blog.example/posts/item", "ref=daily-tech-newsletter%26id%3D2"),
        ("blog.example/posts/item/other", "ref=daily-tech-newsletter"),
        ("blog.example/", "ref=daily-tech-newsletter"),
        ("medium.com/@alice/story", "sk=" + "ab12" * 8 + "&sk=" + "ab12" * 8),
    ],
)
def test_newsletter_hints_cannot_hide_ambiguous_parameters(path, query):
    base = "https://" + path
    incoming = f"{base}?{query}"
    assert not parse.matches_metadata(base, incoming)
    assert not routes.www_redirect(incoming, base.replace("https://", "https://www."))


@pytest.mark.parametrize(
    "domain,path,query",
    [
        ("medium.com", "/@author/distributed-locks-123456", "source=rss-1234567890ab------2"),
        ("publisher.example", "/distributed-locks-abcdef123456", "source=rss----2615bd06b42e---4"),
        ("publisher.example", "/distributed-locks-abcdef123456", "sk=" + "ab12" * 8),
        ("blog.example", "/posts/%E6%B8%AC%E8%A9%A6", "ref=weekly-newsletter"),
        ("blog.example", "/2026/12/31/storage-notes", "ref=weekly-newsletter"),
    ],
)
@pytest.mark.parametrize("reason", ["", "wall", "restricted", "identity_mismatch"])
def test_medium_rss_capture_preserves_the_original_link(vm, transport, monkeypatch, domain, path, query, reason):
    folder, scope = vm
    responses, calls = transport
    origin = "https://" + domain
    canonical = origin + path
    url = canonical + "?" + query
    now = db.now()
    with open_vm(folder, scope) as host:
        register(host, now, url=origin + "/feed/@author")
        feed = rss(title="海拔與降雨", link=url)
        assert host.tick(lambda *_: Reply(200, {}, feed), now=lambda: now)[0]["added"] == 1
        card = host.deck("medium", now=now)["items"][0]
        host.submit(on_card("show", card, "exposure", now + 1))
        assert host.submit(on_card("keep", card, "save", now + 2))["document"]["status"] == "applied"
        saved = host.read("detail", id=card["id"])
        assert saved["evidence_level"] == "L2" and saved["content"]

    declared = canonical + "-other" if reason == "identity_mismatch" else canonical
    hints = f'<link rel="canonical" href="{declared}"><meta property="og:url" content="{canonical}">'
    raw = ARTICLE.replace("</head>", hints + "</head>")
    if reason == "wall":
        raw = raw.replace("</article>", "<p>Sign in to read this post.</p></article>")
    if reason == "restricted":
        raw = raw.replace("</head>", '<script type="application/ld+json">{"isAccessibleForFree":false}</script></head>')
    responses[origin + "/robots.txt"] = Failure("gone", 404)
    responses[url] = page(raw)
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    assert capture.drain(folder, scope) == (1 if reason else 2)
    assert calls == list(responses)
    detail = command(folder, "detail", card["id"])
    assert detail["url"] == detail["canonical_url"] == url
    if reason:
        assert detail["capture"]["reason"] == reason and detail["evidence_level"] == "L2"
        assert detail["content"] == saved["content"] and not detail["summary"]
    else:
        assert detail["evidence_level"] == "L3" and detail["summary"]
        assert all(line in detail["content"] for line in detail["summary"].splitlines())


@pytest.mark.parametrize("mark", ["\ufeff", "\u200b", "\u200b \t\ufeff　\u200b"])
def test_clipboard_marks_are_removed_only_at_paste_boundaries(vm, mark):
    folder, scope = vm
    url = URL + "?id=7#段落"
    pasted = mark + url + mark + "\r\n"
    saved = command(folder, "add", raw=pasted.encode())
    assert command(folder, "add", url) == command(folder, "save", raw=pasted.encode()) == dict(saved, replayed=True)
    card = command(folder, "detail", saved["item_id"])
    assert card["url"] == card["canonical_url"] == url
    job = capture.claim(folder, scope)
    assert job and job["raw_url"] == job["canonical_url"] == url
    for bad in (url.replace("paper", "pa" + mark + "per"), URL + mark + "/more", url + mark + "後"):
        with pytest.raises(ValueError, match="invalid_url"):
            command(folder, "add", bad)
    with pytest.raises(Failure, match="invalid_url"):
        net.canonical(url + mark)
    with pytest.raises(ValueError, match="invalid_url"):
        command(
            folder, "receive", "--destination", command(folder, "status")["sync_generation"],
            raw=db.encode({"request_id": "marked", "url": url + mark}).encode(),
        )


@pytest.mark.parametrize(
    "widget",
    [
        '<div class="top-bar"><a href="/">Home</a><form><input type="password">'
        '<button>Sign in to continue</button></form></div>',
        '<div class="modal fade"><form><input type="password"><button>Sign in to continue</button></form></div>',
        '<div class="modal invisible pointer-events-none"><form><input type="password"></form></div>',
    ],
)
def test_wordpress_optional_login_requires_an_independent_story(widget):
    raw = ARTICLE.replace("<article>", '<div class="entry-content">').replace("</article>", "</div>")
    doc = raw.replace("<body>", "<body>" + widget)
    assert publisher.article(page(doc), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (
        raw.replace("</h1>", "</h1>" + widget),
        doc.replace(OTHER, BODY),
        doc.replace("</form>", "<p>Subscribe to keep reading</p></form>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize("attr", ['id="paywall"', 'class="paywall"'])
def test_only_empty_passive_paywall_mounts_are_ignored(attr):
    raw = ARTICLE.replace("</body>", f"<div {attr}> \n </div></body>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for child in ("Subscribe", "<form></form>", "<button></button>", "<iframe></iframe>"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(" \n ", child)), URL)


@pytest.mark.parametrize(
    "widget",
    [
        '<div class="paywall-overlay"></div>',
        '<div id="paywall" role="dialog"></div>',
        '<div class="paywall" aria-label="Subscribe to read"></div>',
        '<div class="modal invisible"><form><input type="password"></form></div>',
        '<div class="modal invisible pointer-events-none visible"><form><input type="password"></form></div>',
        '<div class="modal invisible pointer-events-none" style="visibility:visible"><form>'
        '<input type="password"></form></div>',
    ],
)
def test_visible_or_ambiguous_mount_still_blocks_capture(widget):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</body>", widget + "</body>")), URL)


@pytest.mark.parametrize(
    "sentence",
    [
        "Developers log in to access the REST API endpoints and inspect rate limits.",
        "Just a moment later, the database resumed processing events.",
        "Enable JavaScript to run the interactive benchmark widget above.",
        "開發者登入後可以查看更多錯誤紀錄與連線延遲分佈，方便排查問題。",
        "如果系統回應 401，前端會顯示請先登入。這表示目前的憑證已過期。",
    ],
)
def test_technical_paragraphs_survive_but_a_separate_gate_does_not(sentence):
    raw = ARTICLE.replace("</article>", f"<canvas></canvas><p>{sentence}</p></article>")
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and sentence in candidate.body
    for gate in ("Log in to access the rest.", "請先登入以查看更多。", "Enable JavaScript to continue."):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(sentence, sentence + " " + gate)), URL)


@pytest.mark.parametrize(
    "label",
    ["登入後才能收藏這篇文章", "請先登入再收藏", "收藏（請先登入）", "Sign in to access bookmarks"],
)
def test_bookmark_controls_are_not_part_of_the_story(label):
    for control in ("<button>{}</button>", '<span role="button">{}</span>', "<form><button>{}</button></form>"):
        raw = ARTICLE.replace("</article>", control.format(label) + "</article>")
        assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
        for gate in ("並閱讀全文", "。訂閱後才能查看剩餘內容。", ". Log in to access the article."):
            with pytest.raises(Failure, match="wall"):
                publisher.article(page(raw.replace(label, label + gate)), URL)


@pytest.mark.parametrize(
    "related",
    [
        {"headline": "別篇報導"},
        {"headline": "海拔與降雨", "mainEntityOfPage": {"@type": "WebPage", "url": "/elsewhere"}},
    ],
)
def test_schema_type_arrays_and_webpage_urls_do_not_mix_related_stories(related):
    free = {"@type": ["NewsArticle", "Article"], "headline": "海拔與降雨", "url": URL, "isAccessibleForFree": True}
    paid = {"@type": ["Article"], "isAccessibleForFree": False, **related}

    def document(node):
        graph = db.encode({"@graph": [free, node]})
        return page(ARTICLE.replace("</head>", f'<script type="application/ld+json">{graph}</script></head>'))

    assert publisher.article(document(paid), URL).candidate.level == 3
    for restricted in (
        {"@type": ["WebPage", "Article"], "headline": "別篇報導", "isAccessibleForFree": False},
        dict(paid, mainEntityOfPage={"@id": "/elsewhere", "url": URL}),
        dict(paid, mainEntityOfPage={"@id": "bad url", "url": URL}),
        dict(paid, mainEntityOfPage={"@id": URL, "url": "/elsewhere"}),
        dict(paid, mainEntityOfPage={"url": URL}),
        dict(paid, url=URL),
        dict(free, hasPart=[{"isAccessibleForFree": False}]),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(document(restricted), URL)


def test_short_chinese_paragraphs_reach_summary_in_order(vm):
    folder, scope = vm
    rows = [f"第{i}段記錄當日降雨和海拔變化的差異。" for i in range(1, 13)]

    def article(lines):
        body = "".join(f"<p>{line}</p>" for line in lines)
        return publisher.article(page(f"<html><article><h1>降雨日記</h1>{body}</article></html>"), URL)

    result = article(rows)
    assert result.candidate.level == 3 and result.candidate.body.splitlines() == rows
    item = save(folder)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["summary"] and all(sentence in rows for sentence in card["summary"].splitlines())
    for partial in (rows[:2], [rows[0]] * 12, rows[:-1] + ["下期繼續…"], [f'<a href="/next">{s}</a>' for s in rows]):
        assert article(partial).candidate.level < 3
    with pytest.raises(Failure, match="wall"):
        article([*rows, "請先登入才能閱讀完整內容。"])


def test_category_and_summary_are_only_teasers_next_to_a_single_story():
    card = '<article><p class="cat">Web</p><h3><a href="/b">Caching</a></h3><p>Short summary about caching.</p></article>'
    raw = ARTICLE.replace("</body>", f'<section class="more-posts">{card}{card}</section></body>')
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for other in (card.replace("Web", BODY), card.replace("h3", "h1"), card.replace("cat", "intro")):
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(raw.replace(card, other)), URL)


def test_html5_footer_requires_a_closed_article_and_a_closed_footer():
    raw = "<!doctype html>" + ARTICLE.replace("</body></html>", "<footer>Copyright 2026</footer>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (raw.replace("</article>", ""), raw.removesuffix("</footer>"), raw + "<section>"):
        assert publisher.article(page(bad), URL).candidate.level < 3


@pytest.mark.parametrize("ending", ["這就是今天的整理，我們下週見……", "All tests passed. Well, that's all..."])
def test_short_closing_aside_after_completed_paragraphs(ending):
    raw = f"<html><article><h1>工程週報</h1><p>{NOTE_A}</p><p>{NOTE_B}</p><p>{ending}</p></article></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and candidate.body.endswith(ending)
    for teaser in ("明天再說，繼續閱讀……", "Read more...", "這篇還沒有寫完……", "Well, that's..."):
        assert publisher.article(page(raw.replace(ending, teaser)), URL).candidate.level < 3


def test_nested_list_keeps_parent_and_children_once_in_source_order():
    listing = (
        "<ol><li>Parent <em>details</em>:<ul><li>Child one.</li><li>Child two.</li></ul>"
        "Parent conclusion.</li></ol>"
    )
    doc = page(ARTICLE.replace("</article>", listing + "<pre>example()</pre></article>"))
    candidate = publisher.article(doc, URL).candidate
    assert candidate.level == 3
    assert candidate.body.splitlines()[-5:] == [
        "Parent details:", "Child one.", "Child two.", "Parent conclusion.", "example()"
    ]


def test_pasted_newsletter_reaches_a_single_wordpress_card(vm, transport, monkeypatch):
    folder, scope = vm
    responses, calls = transport
    mobile, desktop = "https://mobile.paper.example", "https://www.paper.example"
    url = mobile + "/notes_%28zh%29?_hsenc=abcXYZ-456&_hsmi=123"
    final = desktop + "/notes_(zh)"
    rows = [f"第{i}段記錄當日降雨和海拔變化的差異。" for i in range(1, 13)]
    body = "".join(f"<p>{row}</p>" for row in rows)
    responses[mobile + "/robots.txt"] = Failure("gone", 404)
    responses[url] = Failure("redirect", 301, location=final)
    responses[desktop + "/robots.txt"] = Failure("gone", 404)
    responses[final] = page(
        f'<html><head><link rel="canonical" href="{final}"></head><body>'
        '<div class="top-bar"><a href="/">Home</a><form><input type="password"></form></div>'
        f'<div class="entry-content"><h1>觀測紀錄</h1>{body}<button>收藏（請先登入）</button></div>'
        '<div id="paywall"></div></body></html>'
    )
    monkeypatch.setattr("keep_extract.browser.render", lambda *a, **kw: (None, b""))
    item = save(folder, "\ufeff" + url + "\u200b")
    assert save(folder, url) == item
    assert capture.drain(folder, scope) == 2 and calls == list(responses)
    card = command(folder, "detail", item)
    assert card["url"] == card["canonical_url"] == url and card["content"].splitlines() == rows
    assert card["capture"]["state"] == "complete" and card["evidence_level"] == "L3" and card["summary"]


@pytest.mark.parametrize("mark", ["\u200e", "\u200f", "\u2060"])
def test_clipboard_direction_marks_only_at_edges(vm, mark):
    folder, _ = vm
    saved = command(folder, "add", mark + " " + URL + "\ufeff" + mark)
    assert command(folder, "add", URL) == dict(saved, replayed=True)
    with pytest.raises(ValueError, match="invalid_url"):
        command(folder, "add", URL + mark + "other")


@pytest.mark.parametrize(
    "path,query",
    [
        ("/p/issue", "triedRedirect=true&r=a45"),
        ("/p/issue", "r=1a&publication_id=12&post_id=56&isFreemail=true&triedRedirect=true"),
        ("/?p=123", "ref=hn"),
        ("/post", "_hsmi=123&_hsenc=abc-def="),
        ("/post", "_hsenc=abcd%3d%3D&_hsmi=123"),
        ("/post", "mibextid=Zxz2cZ&wbraid=CjkKCQjw123"),
        ("/post", "ref=x&ref=facebook"),
        ("/post", "s=12&t=abc123"),
        ("/post", "t=abc123&s=61"),
    ],
)
def test_inbound_article_share_fields(path, query):
    url = "https://paper.example" + path
    incoming = url + ("&" if "?" in url else "?") + query
    assert parse.matches_metadata(url, incoming)
    assert routes.www_redirect(incoming, url.replace("paper.", "www.paper."))
    assert not parse.matches_metadata(incoming, url)
    assert not parse.matches_metadata(url, incoming + "&id=9")
    assert not routes.same_article(url, incoming)


@pytest.mark.parametrize(
    "declared,incoming",
    [
        ("/", "/?p=123&ref=hn"),
        ("/?p=122", "/?p=123&ref=hn"),
        ("/?p=123&p=123", "/?p=123&p=123&ref=hn"),
        ("/?p=abc", "/?p=abc&ref=hn"),
        ("/p/a", "/p/a?triedRedirect=true&r=12"),
        ("/p/a", "/p/a?triedRedirect=true&r=abc&r=def"),
        ("/p/a?r=abc", "/p/a?triedRedirect=true&r=abc"),
        ("/post", "/post?_hsenc=abc===&_hsmi=1"),
        ("/post", "/post?_hsenc=abc%3Dd&_hsmi=1"),
        ("/post", "/post?s=12"),
        ("/post", "/post?s=61&t=120"),
        ("/post", "/Post"),
        ("/u/@a?q=+", "/u/%40a?q=%2B"),
        ("/u/@a", "/u/%2540a"),
    ],
)
def test_share_fields_do_not_replace_article_identity(declared, incoming):
    host = "https://paper.example"
    assert not parse.matches_metadata(host + declared, host + incoming)
    assert not routes.www_redirect(host + incoming, "https://www.paper.example" + declared)


@pytest.mark.parametrize("slug", ["@author/post", "wiki/C++", "wiki/Help:Contents"])
def test_publisher_slug_encoding_variants(slug):
    plain, escaped = URL + "/" + slug, URL + "/" + quote(slug)
    assert parse.matches_metadata(plain, escaped) and parse.matches_metadata(escaped, plain)
    assert not routes.same_article(plain, escaped)


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("https://news.ycombinator.com/item?id=42000000", True),
        ("https://paper.example/?p=123&ref=hn", True),
        ("https://paper.example?p=42", True),
        ("https://paper.example/post?p=42", False),
        (URL + "?utm_source=x&utm_content=hero", True),
        (URL + "?utm_campaign=" + quote("工程週報 2026"), True),
        (URL + "?lang=zh-tw", True),
        (URL + "?ref=producthunt", True),
        (URL + "?ref=HN", True),
        (URL + "?utm_source=hn&utm_term=sqlite", True),
        (URL + "?source=rss", True),
        ("https://www.youtube.com/watch?v=abcdefghijk&t=90s", True),
        ("https://youtu.be/abcdefghijk?si=abc123XYZ", True),
        ("https://m.youtube.com/watch?t=60&v=abcdefghijk&si=abc-def_123", True),
        ("https://youtube.com/shorts/abcdefghijk?si=abc_def&t=1h23m45s", True),
        ("https://youtu.be/abcdefghijk?t=5m", True),
        ("https://www.youtube.com/watch?v=abcdefghijk&list=PL12345", True),
        ("https://www.youtube.com/watch?v=abcdefghijk&feature=shared", True),
        ("https://www.youtube.com/watch?v=abcdefghijk&feature=other", False),
        (URL + "?feature=shared", False),
        ("https://youtu.be/abcdefghijk?list=PLabc_123&t=30s", True),
        (URL + "#:~:text=hello%20world", True),
        (URL + "?openExternalBrowser=1&fbclid=IwAR0abc123#:~:text=" + quote("繁中測試"), True),
        (URL + "?openExternalBrowser=0", False),
        (URL + "?fbclid=a&FBCLID=b", False),
        (URL + "?fbclid=a%26private%3D1", False),
        (URL + "?list=PL12345", False),
        ("https://youtube.com/watch?v=bad&list=PL12345", False),
        ("https://youtube.com.evil.example/watch?v=abcdefghijk&list=PL12345", False),
        ("https://youtube.com/watch?v=abcdefghijk&list=PL%26private%3D1", False),
        (URL + "#:~:text=", False),
        (URL + "#:~:text=hello&account=42", False),
        (URL + "#:~:text=hello%26account%3D42", False),
        (URL + "?unrecognized=1#:~:text=hello", False),
        (URL + "?id=42000000", False),
        ("https://news.ycombinator.com.evil.example/item?id=1", False),
        ("https://news.ycombinator.com/item?id=1&id=2", False),
        ("https://paper.example/?p=abc", False),
        (URL + "?lang=zh%26private%3Dyes", False),
        (URL + "?lang=zh&personal=private", False),
        (URL + "?ref=somebody", False),
        (URL + "?source=somebody", False),
        ("https://medium.com/@author/story?source=rss-abcdef012345------2", False),
        ("https://medium.com/@author/story?sk=" + "ab12" * 8, False),
        ("https://publisher.example/my-post-abcdef123456?sk=" + "ab12" * 8, False),
        ("https://publisher.example/my-post-abcdef123456?source=rss----1234567890ab---4", False),
        ("https://blog.example/2026/12/story?ref=weekly-newsletter", False),
        ("https://blog.example/2026/12/31/story?ref=weekly-newsletter", False),
        ("https://blog.example/posts/story?ref=daily-tech-newsletter", False),
        (URL + "?utm_term=alice%40example.com", False),
        (URL + "?ref=hn&REF=reddit", False),
        (URL + "?t=90s", False),
        (URL + "?si=abc123XYZ", False),
        ("https://youtube.com.other.example/watch?v=abcdefghijk&t=90", False),
        ("https://youtube.com/watch?t=90", False),
        ("https://youtube.com/watch?v=bad&t=90", False),
        ("https://youtu.be/abcdefghijk?si=abc%26x%3D123", False),
        ("https://youtu.be/abcdefghijk?si=" + "a" * 65, False),
        ("https://youtu.be/abcdefghijk?t=abc", False),
        ("https://youtu.be/abcdefghijk?t=1s2h", False),
        ("https://youtu.be/abcdefghijk?t=90&t=91", False),
        ("https://youtu.be/abcdefghijk?si=abc&private=1", False),
        ("https://youtu.be/abcdefghijk?si=abc&v=other", False),
        (URL + "?utm_content=alice%40example.com", False),
        (URL + "?_hsenc=abc&_hsmi=99", False),
        (URL + "?lang=en#account=42", False),
    ],
)
def test_sharing_requires_permission_and_public_query_values(vm, url, allowed):
    folder, scope = vm
    item = save(folder, url)
    with open_vm(folder, scope) as host:
        with pytest.raises(ValueError, match="permission"):
            host.output("share", id=item)
        if allowed:
            assert host.output("share", authorized=True, id=item)["url"] == url
        else:
            with pytest.raises(ValueError, match="private_parameters"):
                host.output("share", authorized=True, id=item)


def test_new_capture_ready_despite_backward_clock_step(vm, monkeypatch):
    folder, scope = vm
    at = 1_798_000_000_100
    monkeypatch.setattr(db, "now", lambda: at)
    monkeypatch.setattr(content, "now", lambda: at)
    item = save(folder)
    at -= 2
    job = capture.claim(folder, scope)
    assert job is not None and job["item"] == item
    assert capture.claim(folder, scope) is None


@pytest.mark.parametrize(
    "widget",
    [
        '<form><p>訂閱以獲取每週技術精選</p><input type="email"><button>訂閱</button></form>',
        '<form><p>Subscribe to read more stories like this</p><input type="email"><button>Subscribe</button></form>',
        "<button>登入後即可回覆</button>",
        '<span role="button">請先登入再回覆</span>',
    ],
)
def test_optional_article_controls_leave_original_prose(widget):
    raw = ARTICLE.replace("</article>", widget + "</article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gate in ("<p>訂閱後閱讀全文</p>", "<button>Subscribe to read more</button>"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(widget, widget + gate)), URL)


@pytest.mark.parametrize(
    "widget",
    [
        '<div class="navbar"><a href="/">Home</a>{form}</div>',
        '<header class="site-header"><a href="/">Logo</a>{form}</header>',
        '<div role="dialog" class="login-overlay opacity-0 pointer-events-none">{form}</div>',
    ],
)
def test_account_form_beside_story_inside_main(widget):
    form = '<form><input type="password"><button>登入</button></form>'
    raw = ARTICLE.replace("<body>", "<body><main>" + widget.format(form=form)).replace("</body>", "</main></body>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gated in (raw.replace("登入", "登入後閱讀全文"), raw.replace(BODY, "摘要")):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(gated), URL)


@pytest.mark.parametrize(
    "attr",
    ["data-component='paywall'", "data-state='open'", "data-active='true'", "data-component='paywall' role='dialog'"],
)
def test_empty_paywall_mount_with_data_attributes(attr):
    raw = ARTICLE.replace("</body>", f'<div id="paywall" {attr}></div></body>')
    if attr == "data-component='paywall'":
        assert publisher.article(page(raw), URL).candidate.level == 3
        raw = raw.replace("></div>", ">Subscribe to continue</div>")
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw), URL)


@pytest.mark.parametrize(
    "sentence",
    [
        "如果使用者未登入，系統會跳轉並顯示登入後才能閱讀全文的提示，方便測試流程。",
        "Access Denied to the S3 bucket can happen when IAM policies expire during key rotation.",
    ],
)
def test_reported_error_is_preserved_but_not_a_second_gate(sentence):
    raw = ARTICLE.replace("</article>", f"<p>{sentence}</p></article>")
    result = publisher.article(page(raw), URL)
    assert result.candidate.level == 3 and sentence in result.candidate.body
    for gate in (" 登入後才能閱讀全文。", " Access denied to this article.", " Subscribe to read the rest."):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(sentence, sentence + gate)), URL)


@pytest.mark.parametrize("reversed_scripts", [True, False])
def test_json_ld_recommendations_across_scripts(reversed_scripts):
    free = {"@type": "Article", "url": URL, "headline": "海拔與降雨", "isAccessibleForFree": True}
    paid = {"@type": "Article", "headline": "另一篇報導", "isAccessibleForFree": False}
    raw = ARTICLE.replace("研究報告", "海拔與降雨 | 科學報").replace("海拔與降雨</h1>", "海拔與降雨（2026 更新）</h1>")

    def document(main, other):
        nodes = (other, main) if reversed_scripts else (main, other)
        scripts = "".join(f'<script type="application/ld+json">{db.encode(n)}</script>' for n in nodes)
        return page(raw.replace("</head>", scripts + "</head>"))

    assert publisher.article(document(free, paid), URL).candidate.level == 3
    for main, other in (
        (free, dict(paid, url=URL)),
        (free, dict(paid, headline="海拔與降雨")),
        (free, dict(paid, headline="海拔與降雨（2026 更新）")),
        (free, dict(paid, headline="")),
        (free, dict(paid, url="invalid url")),
        ({"@type": "Article", "isAccessibleForFree": True}, paid),
        (dict(free, url="/another"), paid),
        (dict(free, hasPart=paid), paid),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(document(main, other), URL)


@pytest.mark.parametrize(
    "encoding,codec,text",
    [
        ("big5", "cp950", "河岸觀測報告"),
        ("shift_jis", "cp932", "日本語の技術記事"),
        ("windows-1252", "cp1252", "Here’s a guide"),
        ("ISO-8859-1", "cp1252", "Café — Résumé ©"),
        ("latin1", "cp1252", "Café — Résumé ©"),
    ],
)
def test_legacy_html_charsets_in_header_or_late_meta(encoding, codec, text):
    prefix = "<!doctype html><html><head><!--" + "a" * 4200 + "-->"
    for meta in (True, False):
        tag = f'<meta charset="{encoding}">' if meta else ""
        raw = f"{prefix}{tag}</head><body>{text}</body></html>"
        assert parse.html_text(Page(200, "text/html", raw.encode(codec), charset="" if meta else encoding)) == raw


def test_html5_closed_footer_with_paragraphs():
    raw = "<!doctype html>" + ARTICLE.replace("</body></html>", "<footer><p>Copyright 2026</p></footer>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (raw.replace("</p></footer>", ""), raw.replace("</article>", ""), raw + "<section>"):
        assert publisher.article(page(bad), URL).candidate.level < 3
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(raw + "<article>"), URL)


@pytest.mark.parametrize("charset", ["big5", "CP950", "big-5", ""])
def test_big5_feed_capture_and_entry_excerpt(charset):
    first = "這是一篇以 Big5 編碼發布的台灣公開新聞全文，包含足夠長度的繁體中文段落以確認解析器能正確解碼與抽取。"
    second = "第二段補充說明現場狀況與後續追蹤，確保整篇內容完整可讀。"
    rss = issue_page("rss", ("one", URL, f"<p>{first}</p><p>{second}</p>"))
    declaration = f"<?xml version='1.0' encoding='{charset}'?>" if charset else ""
    data = (declaration + rss.data.decode()).encode("cp950")
    feed = Page(200, rss.mime, data, charset="" if charset else "big5")
    result = publisher.feed(feed, URL + "/feed")
    assert result.candidate.body == first + "\n" + second
    assert parse.feed(feed, URL + "/feed", URL, "excerpt").title == "研究報告"
    for invalid in (
        data[:-2],
        data.replace(b"<rss ", b"<!DOCTYPE rss><rss "),
        data.replace(b"</title>", b"\x81</title>"),
    ):
        with pytest.raises(Failure, match="invalid_feed"):
            publisher.feed(Page(200, rss.mime, invalid, charset=feed.charset), URL)


def test_rss_description_requires_complete_distinct_html_paragraphs():
    def issue(body):
        feed = issue_page("rss", ("one", URL, body))
        return publisher.feed(Page(200, feed.mime, feed.data.replace(b"content:encoded", b"description")), URL)

    full = f"<p>{BODY}</p><p>{OTHER}</p>"
    assert issue(full).candidate.body == BODY + "\n" + OTHER
    for teaser in (BODY, full.replace(OTHER, BODY), full + "<a href='/more'>Read more</a>", full.replace(OTHER, "續…")):
        assert issue(teaser).candidate.level == 1


@pytest.mark.parametrize("state", ["open", "active", "visible"])
def test_login_overlay_with_active_state_still_blocks(state):
    widget = (
        f'<div class="login-overlay opacity-0 pointer-events-none" data-state="{state}">'
        '<form><input type="password"></form></div>'
    )
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</body>", widget + "</body>")), URL)


def test_japanese_shift_jis_paragraphs_survive_capture():
    first = "これはシフトJISで記述された公開技術記事です。システム設計と運用の基礎について詳しく解説しています。"
    second = "二つ目の段落では、障害復旧の手順とログ確認の重要性について具体的な事例を交えて紹介します。"
    raw = f"<html><article><h1>日本語技術記事</h1><p>{first}</p><p>{second}</p></article></html>"
    result = publisher.article(Page(200, "text/html", raw.encode("cp932"), charset="shift_jis"), URL)
    assert result.candidate.level == 3 and result.candidate.body == first + "\n" + second


@pytest.mark.parametrize("status", [303, 307])
def test_other_temporary_www_redirects_stay_blocked(transport, status):
    responses, calls = transport
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[URL] = Failure("redirect", status, location=URL.replace("paper.", "www.paper."))
    with pytest.raises(Failure, match="cross_site_redirect"):
        routes.Client().follow(URL, None)
    assert calls == list(responses)


@pytest.mark.parametrize("prefix,status", [("", 301), ("www.", 308), ("m.", 302)])
def test_wordpress_capture_can_drop_known_share_fields_at_root(transport, prefix, status):
    responses, calls = transport
    origin, desktop = f"https://{prefix}paper.example", "https://paper.example"
    incoming, final = origin + "/?p=42&ref=hn&source=rss", desktop + "/?p=42"
    responses[origin + "/robots.txt"] = Failure("gone", 404)
    responses[incoming] = Failure("redirect", status, location=final)
    responses[desktop + "/robots.txt"] = Failure("gone", 404)
    responses[final] = page(ARTICLE.replace("</head>", f'<link rel="canonical" href="{final}"></head>'))
    result = routes.acquire(routes.Client(), incoming, {}, render=lambda *_a, **_kw: (None, b""))
    assert result.candidate.level == 3 and BODY in result.candidate.body
    assert calls == list(responses)
    assert not routes.same_article(incoming, final)


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_selected_feed_excerpt_uses_wordpress_permalink_for_identity(transport, kind):
    responses, calls = transport
    feed, post = "https://paper.example/feed.xml", "https://paper.example/?p=42"
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    excerpt = "<summary>Brief introduction</summary>" if kind == "atom" else "Brief introduction"
    responses[feed] = issue_page(kind, ("post-42", post, excerpt))
    responses[post] = page(ARTICLE.replace("</head>", f'<link rel="canonical" href="{post}"></head>'))
    result = routes.acquire(routes.Client(), feed + "#post-42", {}, render=lambda *_a, **_kw: (None, b""))
    assert calls == list(responses)
    assert result.candidate.level == 3 and BODY in result.candidate.body
    assert result.source["via_feed"] and result.source["entry_id"] == "post-42" and result.source["link"] == post


def test_wordpress_feed_capture_keeps_only_the_selected_story(paced):
    clock, folder, scope, responses, calls = paced
    feed, post = "https://paper.example/feed.xml", "https://paper.example/?p=42"
    responses["https://paper.example/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    rss = f"""<rss><channel><title>週報</title><item><guid>post-42</guid><link>{post}</link>
    <title>設定筆記</title><description>{NOTE_A}</description></item></channel></rss>"""
    responses[feed] = Page(200, "application/rss+xml", rss.encode())
    responses[post] = page(
        f'<html><head><title>設定筆記｜週報</title><link rel="canonical" href="{post}"></head><body>'
        '<div class="modal fade"><form><p>登入以管理收藏</p><input type="password"><button>請先登入</button></form></div>'
        f"<main><header><h1>設定筆記</h1></header><article><p>{NOTE_A}</p><p>{NOTE_B}</p>"
        '<form><p>訂閱以獲取每週技術精選，隨時可取消。</p><input type="email"><button>訂閱</button></form>'
        "</article></main></body></html>"
    )
    item = save(folder, feed + "#post-42")
    for _ in range(2):
        assert capture.drain(folder, scope) == 1
        clock[0] += 60_000
    assert capture.drain(folder, scope) == 2 and calls == list(responses)
    card = command(folder, "detail", item)
    assert card["title"] == "設定筆記" and card["content"] == NOTE_A + "\n" + NOTE_B
    assert card["evidence_level"] == "L3" and card["summary"]
    assert card["provenance"]["via_feed"] and card["provenance"]["entry_id"] == "post-42"


@pytest.mark.parametrize("kind,host", [("rss", "feeds."), ("atom", "rss."), ("rss", "feed.")])
def test_selected_feed_alias_checks_channel_and_article_robots(transport, kind, host):
    responses, calls = transport
    origin, site = f"https://{host}paper.example", "https://www.paper.example"
    feed, link = origin + "/feed", site + "/posts/42"
    home = f'<link href="{site}/"/>' if kind == "atom" else f"<link>{site}/</link>"
    issue = issue_page(kind, ("post-42", link, "Short excerpt"))

    def channel(homepage):
        return Page(200, issue.mime, issue.data.replace(b"</title>", b"</title>" + homepage.encode(), 1))

    for invalid in ("", home + home, home.replace("www.", "blog."), home.replace("https:", "http:")):
        with pytest.raises(Failure, match="feed_miss"):
            publisher.feed(channel(invalid), feed + "#post-42")
    responses[origin + "/robots.txt"] = Failure("gone", 404)
    responses[feed] = channel(home)
    assert routes.acquire(routes.Client(), feed, {}).candidate.level == 1 and calls == list(responses)
    calls.clear()
    responses[site + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nDisallow: /posts/")
    with pytest.raises(Failure, match="^robots$"):
        routes.acquire(routes.Client(), feed + "#post-42", {})
    assert calls == list(responses)
    calls.clear()
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[link] = page()
    result = routes.acquire(routes.Client(), feed + "#post-42", {}, render=lambda *a, **kw: (None, b""))
    assert calls == list(responses) and result.candidate.level == 3
    assert result.source["via_feed"] and result.source["link"] == link and result.source["entry_id"] == "post-42"


@pytest.mark.parametrize("via_feed", [False, True])
@pytest.mark.parametrize("host,status", [("www.", 301), ("", 308)])
def test_wordpress_pretty_permalink_is_bound_to_the_redirect(paced, via_feed, host, status):
    clock, folder, scope, responses, calls = paced
    site, dest = "https://paper.example", f"https://{host}paper.example"
    feed, post, final = site + "/rss.xml", site + "/?p=42", dest + "/2026/12/wp-article/"
    responses[site + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    if via_feed:
        responses[feed] = issue_page("rss", ("post-42", post, "Short excerpt"))
    responses[post] = Failure("redirect", status, location=final)
    responses[dest + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    responses[final] = page(
        f'<html><head><title>週報｜研究報告</title><link rel="canonical" href="{final}"></head><body>'
        '<main><div class="article-header"><h1>研究報告</h1></div>'
        f"<article><p>{NOTE_A}</p><p>{NOTE_B}</p>"
        '<form><p>訂閱以閱讀每週最新技術文章</p><input type="email"><button>免費訂閱</button></form>'
        '</article><div class="modal fade"><form><p>登入以繼續</p><input type="password"></form></div>'
        "</main></body></html>"
    )
    url = feed + "#post-42" if via_feed else post
    item = save(folder, url)
    for _ in range(2 + int(via_feed)):
        assert capture.drain(folder, scope) == 1
        clock[0] += 60_000
    assert capture.drain(folder, scope) == 2 and calls == list(responses)
    card = command(folder, "detail", item)
    assert card["canonical_url"] == url and card["title"] == "研究報告"
    assert card["evidence_level"] == "L3" and card["summary"] and card["content"] == NOTE_A + "\n" + NOTE_B
    if via_feed:
        source = card["provenance"]
        assert source["via_feed"] and source["link"] == post and source["entry_id"] == "post-42"
    assert not routes.same_article(post, final) and not parse.matches_metadata(final, post)


@pytest.mark.parametrize(
    "source,status,destination",
    [
        ("?p=42", 302, "paper.example/2026/12/wp-article/"),
        ("?p=42", 307, "www.paper.example/2026/12/wp-article/"),
        ("?p=42", 301, "paper.example/2026/12/wp-article/?p=43"),
        ("?p=42", 301, "www.paper.example.evil/2026/12/wp-article/"),
        ("?p=42", 301, "blog.paper.example/2026/12/wp-article/"),
        ("?p=42", 301, "www.paper.example/login"),
        ("?p=42&p=42", 301, "www.paper.example/2026/12/wp-article/"),
        ("?p=42&other=1", 301, "paper.example/2026/12/wp-article/"),
        ("?p=42&utm_source=weekly&p=43", 301, "www.paper.example/my-post/"),
        ("?p=42", 301, "www.paper.example/my-post/?utm_source=weekly&id=other"),
        ("?p=42", 301, "www.paper.example/my-post%2Fother/"),
        ("?p=42", 301, "www.paper.example/2026/12/%2e%2e/"),
        ("?p=42", 301, "www.paper.example/wp-login.php"),
        ("?p=42", 301, "www.paper.example/subscribe/"),
        ("?p=0", 301, "www.paper.example/2026/12/wp-article/"),
    ],
)
def test_wordpress_pretty_redirect_rejects_unverified_aliases(transport, source, status, destination):
    responses, _ = transport
    site = "https://paper.example/"
    feed, post, final = site + "feed", site + source, "https://" + destination
    responses[site + "robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page("rss", ("post-42", post.replace("&", "&amp;"), "Short excerpt"))
    responses[post] = Failure("redirect", status, location=final)
    responses[final] = page()
    with pytest.raises(Failure, match="identity_mismatch|cross_site_redirect"):
        routes.acquire(routes.Client(), feed + "#post-42", {})


@pytest.mark.parametrize("query", ["", "&source=rss"])
def test_wordpress_pretty_redirect_after_matching_www_hop(transport, query):
    responses, calls = transport
    site, dest = "https://paper.example", "https://www.paper.example"
    feed, post, alias = site + "/feed", site + "/?p=42" + query, dest + "/?p=42"
    final = dest + "/2026/12/31/" + quote("年底回顧") + "/"
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page("rss", ("post-42", post.replace("&", "&amp;"), "Short excerpt"))
    responses[post] = Failure("redirect", 301, location=alias)
    responses[dest + "/robots.txt"] = Failure("gone", 404)
    responses[alias] = Failure("redirect", 308, location=final)
    responses[final] = page(ARTICLE.replace("海拔與降雨", "研究報告"))
    result = routes.acquire(routes.Client(), feed + "#post-42", {}, render=lambda *a, **kw: (None, b""))
    assert calls == list(responses) and result.candidate.level == 3 and result.source["link"] == post


@pytest.mark.parametrize("conflict", ["title", "canonical", "second_redirect", "changed_id"])
def test_wordpress_pretty_permalink_rejects_a_different_story(transport, conflict):
    responses, calls = transport
    site = "https://paper.example"
    feed, post, final = site + "/feed", site + "/?p=42", site + "/2026/12/wp-article/"
    responses[site + "/robots.txt"] = Failure("gone", 404)
    issue = issue_page("rss", ("post-42", post, "Short excerpt"))
    responses[feed] = Page(200, issue.mime, issue.data.replace("研究報告".encode(), "期刊｜研究報告".encode()))
    if conflict == "changed_id":
        responses[post] = Failure("redirect", 301, location=site + "/?p=43")
        responses[site + "/?p=43"] = Failure("redirect", 301, location=final)
    else:
        responses[post] = Failure("redirect", 301, location=final)
    if conflict == "second_redirect":
        responses[final] = Failure("redirect", 301, location=site + "/2026/12/other-article/")
    elif conflict == "canonical":
        responses[final] = page(ARTICLE.replace("</head>", '<link rel="canonical" href="/?p=43"></head>'))
    else:
        responses[final] = page(ARTICLE.replace("海拔與降雨", "期刊｜其他文章"))
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.acquire(routes.Client(), feed + "#post-42", {}, render=lambda *a, **kw: (None, b""))
    assert calls == list(responses)


@pytest.mark.parametrize("prefix", ["feed.", "feeds.", "rss."])
def test_selected_feed_alias_shares_article_lease_and_cooldown(paced, prefix):
    clock, folder, scope, responses, calls = paced
    site, host = "https://www.paper.example", f"https://{prefix}paper.example"
    link, feed = site + "/story", host + "/rss.xml"
    responses[host + "/robots.txt"] = Failure("gone", 404)
    raw = f"""<rss><channel><title>News</title><link>{site}/</link>
    <item><guid>id</guid><link>{link}</link><title>Story</title><description>Excerpt</description></item>
    </channel></rss>"""
    responses[feed] = Page(200, "application/rss+xml", raw.encode())
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[link] = Failure("rate_limited", 429, retry_after="1800")
    save(folder, feed + "#id")
    other = save(folder, URL)
    job = capture.claim(folder, scope)
    assert job and capture.claim(folder, scope) is None
    assert capture.process(folder, scope, job) == "retry" and calls == list(responses)
    assert command(folder, "detail", other)["capture"]["next_ms"] == clock[0] + 1_800_000
    assert capture.claim(folder, scope) is None


@pytest.mark.parametrize("other", ["", "?p=43", "?p=42&p=42", "?p=42&ref=hn"])
def test_selected_feed_permalink_still_requires_exact_post(transport, other):
    responses, _ = transport
    home = "https://paper.example/"
    feed, post = home + "feed.xml", home + "?p=42"
    responses[home + "robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page("rss", ("post-42", post, "Short excerpt"))
    responses[post] = Failure("redirect", 301, location=home + other)
    responses[home + other] = page()
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.acquire(routes.Client(), feed + "#post-42", {})


@pytest.mark.parametrize(
    "incoming,final",
    [
        ("?p=42&ref=hn", ""),
        ("?p=42&ref=hn", "?p=43"),
        ("?p=42&ref=hn", "?p=42&ref=x"),
        ("?p=42&ref=hn&p=42", "?p=42"),
        ("?p=42&private=1", "?p=42"),
        ("?p=0&ref=hn", "?p=0"),
        ("?ref=hn", ""),
        ("other", "?p=42"),
    ],
)
def test_root_redirect_cannot_replace_article(transport, incoming, final):
    responses, _ = transport
    root = "https://paper.example/"
    responses[root + "robots.txt"] = Failure("gone", 404)
    responses[root + incoming] = Failure("redirect", 301, location=root + final)
    responses[root + final] = page()
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.acquire(routes.Client(), root + incoming, {})


@pytest.mark.parametrize("captured", [True, False])
def test_summary_claim_after_clock_step_preserves_lease(vm, monkeypatch, captured):
    folder, scope = vm
    at = 1_798_000_000_100
    monkeypatch.setattr(db, "now", lambda: at)
    monkeypatch.setattr(content, "now", lambda: at)
    item = save(folder)
    if captured:
        job = capture.claim(folder, scope)
        assert capture.finish(folder, scope, job, result=publisher.article(page(), URL), requests=1) == "pending"
    else:
        with open_vm(folder, scope) as host:
            host.evidence(
                "manual",
                item,
                1,
                "document",
                dict(kind="article", origin="user", rights="full", obtained_at_ms=at, body=BODY + OTHER),
                observed_ms=at,
            )
    at -= 5
    summary_job = capture.claim(folder, scope)
    assert summary_job and summary_job["stage"] == "summary" and summary_job["item"] == item
    assert capture.claim(folder, scope) is None
    assert capture.finish(folder, scope, summary_job, error=Failure("summary_failed")) == "retry"
    assert capture.claim(folder, scope) is None


@pytest.mark.parametrize(
    "widget",
    [
        '<div class="modal fade"><form><p>Sign in to continue</p><input type="password">'
        "<button>Sign in</button></form></div>",
        '<div class="modal fade"><form><p>登入以管理收藏</p><input type="password">'
        "<button>請先登入</button></form></div>",
        '<div class="site-header"><a href="/"><img src="/logo"></a><form><span>Sign in to continue</span>'
        '<input type="password"><button>Log in</button></form></div>',
        '<div class="top-bar"><a href="/">Home</a><button>請先登入</button></div>',
        '<div class="modal fade"><p>Please sign in to your account</p><button>Sign in to continue</button></div>',
        '<div class="modal fade"><form><p>登入以繼續</p><input type="password"><button>登入</button></form></div>',
        '<div class="modal fade"><form><p>Sign in to access your account</p><input type="password">'
        "<button>Sign in</button></form></div>",
    ],
)
def test_account_prompt_and_action_are_independent_of_public_story(widget):
    raw = ARTICLE.replace("<body>", "<body>" + widget)
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gate in (
        "<p>Sign in</p><p>to read this article</p>",
        "<p>訂閱後才能閱讀全文</p>",
        '<input type="submit" value="Subscription required">',
        "<p>Sign in to continue</p><p>reading</p>",
        "<p>Sign in to continue</p><p>reading the full article</p>",
        "<p>請先登入</p><p>以閱讀全文</p>",
        "<p>登入以繼續</p><p>閱讀本文</p>",
        "<p>Sign in to access your account</p><p>to read the rest of this article</p>",
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</div>", gate + "</div>")), URL)
    for blocked in (raw.replace(OTHER, BODY), raw.replace("<div ", '<div aria-modal="true" ')):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


@pytest.mark.parametrize("wrapped", [False, True])
def test_inactive_modal_beside_main_paragraphs_cannot_supply_story_evidence(wrapped):
    modal = '<div class="modal fade"><form><input type="password"><button>Sign in to continue</button></form></div>'
    main = ARTICLE.replace("article>", "main>")
    if wrapped:
        main = main.replace("<main>", '<main><div class="container mx-auto">').replace("</main>", "</div></main>")
    raw = main.replace("</main>", modal + "</main>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(main), URL).candidate
    for blocked in (
        raw.replace("modal fade", "modal fade show"),
        raw.replace("continue", "continue reading"),
        raw.replace(OTHER, BODY),
        raw.replace(f"<p>{OTHER}</p>", "").replace("<form>", f"<p>{OTHER}</p><form>"),
        raw.replace("<h1>海拔與降雨</h1>", "").replace("<form>", "<h1>海拔與降雨</h1><form>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


@pytest.mark.parametrize("separator", ["｜", " ｜ ", " · ", " • ", " :: ", " | "])
@pytest.mark.parametrize("site_first", [False, True])
def test_title_separator_associates_only_matching_short_story_header(separator, site_first):
    title = "設定筆記"
    document = separator.join(("技術隨筆", title) if site_first else (title, "技術隨筆"))
    raw = (
        f"<html><head><title>{document}</title></head><body>"
        f"<main><header><h1>{title}</h1></header><article><p>{NOTE_A}</p><p>{NOTE_B}</p></article></main></body></html>"
    )
    bar = '<div class="site-header"><a href="/">技術隨筆</a><form><input type="password"></form></div>'
    for doc in (raw, raw.replace("<body>", "<body>" + bar)):
        candidate = publisher.article(page(doc), URL).candidate
        assert candidate.title == title and candidate.level == 3 and candidate.body == NOTE_A + "\n" + NOTE_B
    assert publisher.article(page(raw.replace("<h1>設定筆記", "<h1>其他文章")), URL).candidate.level < 3
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</header>", "<p>訂閱後閱讀全文</p></header>")), URL)
    assert parse.page_title(["技術隨筆", title], "", title + separator + "技術隨筆", "") == title
    assert parse.page_title(["其他文章", title], "", document, "") == title


@pytest.mark.parametrize("header", ["header", 'div class="article-header compact"'])
def test_site_prefix_needs_a_matching_adjacent_story_header(header):
    title = "SQLite 預寫日誌解析"
    end = header.split()[0]
    hero = f"<{header}><h1>{title}</h1></{end}>"
    story = f"<article><p>{NOTE_A}</p><p>{NOTE_B}</p></article>"
    body = f"<main>{hero}{story}</main>" if end == "div" else hero + story
    raw = f"<html><head><title>系統筆記｜{title}</title></head><body>{body}</body></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.title == title and candidate.level == 3 and candidate.body == NOTE_A + "\n" + NOTE_B
    for blocked in (
        raw.replace(f"</{end}>", f"<p>訂閱後閱讀全文</p></{end}>"),
        raw.replace(f"</{end}>", f'<input type="password"></{end}>'),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)
    for other in (
        raw.replace("<h1>", "<h1>其他文章"),
        raw.replace("<h1>", "<h1>站名</h1><h1>"),
        raw.replace("<article>", "<div>其他內容</div><article>"),
        raw.replace("<h1>", '<h1><a href="/">').replace("</h1>", "</a></h1>"),
    ):
        assert publisher.article(page(other), URL).candidate.level < 3
    if end == "div":
        assert publisher.article(page(raw.replace("article-header", "site-header")), URL).candidate.level < 3


@pytest.mark.parametrize("separator", ["｜", " · "])
@pytest.mark.parametrize("site_first", [False, True])
def test_title_separator_does_not_hide_paid_schema_for_same_story(separator, site_first):
    schema = [
        {"@type": "Article", "headline": "設定筆記", "isAccessibleForFree": False},
        {"@type": "Article", "url": URL, "isAccessibleForFree": True},
    ]
    document = separator.join(("技術隨筆", "設定筆記") if site_first else ("設定筆記", "技術隨筆"))
    raw = ARTICLE.replace("研究報告", document).replace("<h1>海拔與降雨</h1>", "")
    raw = raw.replace("</head>", f'<script type="application/ld+json">{db.encode(schema)}</script></head>')
    with pytest.raises(Failure, match="restricted"):
        publisher.article(page(raw), URL)


@pytest.mark.parametrize("home", ["/", "https://paper.example/", "https://paper.example"])
@pytest.mark.parametrize("external", [True, False])
def test_navbar_is_separate_from_a_single_titled_article(home, external):
    nav = (
        f'<div class="navbar"><a href="{home}">Home</a><form action="/login">'
        '<input type="email"><input type="password"><button>登入</button></form></div>'
    )
    heading = "<h1>設定筆記</h1>"
    intro = f"<header>{heading}</header><article>" if external else "<article>" + heading
    raw = (
        f"<html><head><title>設定筆記</title></head><body>{nav}<main>{intro}"
        f"<p>{NOTE_A}</p><p>{NOTE_B}</p></article></main></body></html>"
    )
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.title == "設定筆記" and candidate.level == 3 and candidate.body == NOTE_A + "\n" + NOTE_B
    for blocked in (
        raw.replace(f'href="{home}"', 'href="https://paper.example.evil/"'),
        raw.replace(f'href="{home}"', 'href="https://paper.example/account"'),
        raw.replace("登入", "登入後閱讀全文"),
        raw.replace(NOTE_B, NOTE_A),
        raw.replace(heading, heading + '<input type="password">'),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


@pytest.mark.parametrize(
    "invite",
    [
        '<p>訂閱以獲取每週科技精選</p><input type="email"><button>立即訂閱</button><small>隨時可取消</small>',
        '<p>訂閱以獲取每週技術精選，隨時可取消。</p><input type="email"><button>訂閱</button>',
        '<p>訂閱以接收最新科技文章</p><input type="email"><button>訂閱</button>',
        '<p>訂閱以獲取最新開發筆記</p><input type="email"><button>訂閱</button>',
        '<p>訂閱以閱讀每週最新技術文章</p><input type="email"><button>免費訂閱</button>',
        '<p>訂閱以閱讀每週精選文章，我們不會寄送垃圾信。</p><input type="email"><button>訂閱</button>',
        '<p>訂閱以閱讀最新技術文章</p><input type="email"><button>訂閱</button>',
        '<p>Subscribe to read our weekly newsletter.</p><input type="email"><button>Subscribe</button>',
        '<p>Subscribe to read our weekly newsletter and never miss a post.</p><input type="email"><button>Subscribe</button>',
        '<p>訂閱以接收每週最新技術文章與活動通知</p><input type="email"><button>訂閱</button>',
        '<p>Subscribe to read new articles every week.</p><p>Privacy. <a href="https://paper.example/privacy-policy">Read more</a></p>',
        '<p>Subscribe to read new articles every week.</p><input type="email"><button>Subscribe</button>',
        '<p>Subscribe to read more posts like this.</p><p>We respect your privacy. <a href="/privacy">Read more</a>.</p>'
        '<input type="email"><button>Subscribe</button>',
        "<p>Subscribe to read more stories like this, delivered weekly.</p><button>Subscribe</button>",
        '<p>Subscribe to read more stories like this</p><input type="email"><button>Subscribe</button>'
        "<small>One curated engineering post every Friday. Unsubscribe anytime.</small>",
        '<p>Subscribe to read more stories like this</p><input type="email"><button>Subscribe</button>'
        "<small>We respect your privacy. Learn more about how we handle email addresses.</small>",
        "<p>Subscribe to read more stories like this</p><button>Subscribe</button>"
        "<small>Our weekly reading list features one new article.</small>",
        "<p>Subscribe to read more articles like this</p><p>Free weekly updates</p>"
        '<input type="email"><button>Subscribe</button>',
    ],
)
def test_newsletter_blocks_do_not_mask_a_reading_gate(invite):
    raw = ARTICLE.replace("</article>", f"<form>{invite}</form></article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gate in (
        "<p>訂閱以閱讀全文</p>",
        "<p>Sign in</p><p>to read this article</p>",
        "<small>Subscription required</small>",
        '<input type="submit" value="請先登入">',
        "<p>and unlock the full article</p>",
        "<p>to continue</p><p>reading the remaining paragraphs</p>",
        "<p>to read</p><p>the rest of this post</p>",
        "<p>閱讀</p><p>剩餘內容</p>",
        "<small>即可解鎖全文</small>",
        "<button>Subscribe to read more</button>",
        '<a href="/story">Read more</a>',
        '<a href="https://paper.example/subscribe">Read more</a>',
        '<a href="https://paper.example.evil/privacy">Read more</a>',
        '<a href="https://paper.example/privacy?next=/story">Read more</a>',
        '<a href="/privacy">Read more of this story</a>',
        '<p><a href="/privacy">Read more</a> of this story</p>',
        '<p>Subscribe to <a href="/privacy">Read more</a></p>',
        "<p>訂閱以閱讀每週最新技術文章的剩餘內容</p>",
        "<p>請先登入</p>",
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</form>", gate + "</form>")), URL)


@pytest.mark.parametrize(
    "sentence",
    [
        "讀者訂閱後才能閱讀完整文章的設計在近年越來越普遍，這也改變了獨立媒體的營收結構。",
        "完成初次啟動後，點擊右上角按鈕，請先登入。",
    ],
)
def test_chinese_access_discussion_and_tutorial_are_prose_only(sentence):
    tail = "" if len(sentence) >= 32 else f"<p>{NOTE_B}</p>"
    raw = f"<html><article><h1>設計與操作</h1><p>{NOTE_A}</p><p>{sentence}</p>{tail}</article></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and sentence in candidate.body
    for blocked in (
        raw.replace(sentence, sentence + "請先登入才能閱讀全文。"),
        raw.replace(sentence, f"<button>{sentence}</button>"),
        raw.replace(sentence, "讀者訂閱後才能閱讀完整文章。"),
        raw.replace(sentence, "閱讀剩餘內容，點擊右上角按鈕，請先登入。"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


@pytest.mark.parametrize("charset", ["ISO-8859-1", "latin1"])
def test_legacy_html_uses_windows_latin1_without_corrupting_punctuation(charset):
    first = "Café — la première édition © 2026. " * 5
    second = "Présentation détaillée de nos résultats sur la qualité du réseau." * 3
    raw = (
        f'<html><head><meta http-equiv="Content-Type" content="text/html; charset={charset}"></head>'
        f"<body><article><h1>Résumé</h1><p>{first.strip()}</p><p>{second}</p></article></body></html>"
    )
    candidate = publisher.article(Page(200, "text/html", raw.encode("cp1252")), URL).candidate
    assert candidate.level == 3 and candidate.title == "Résumé" and first.strip() in candidate.body
    with pytest.raises(Failure, match="encoding"):
        parse.html_text(Page(200, "text/html", b"\x81", charset=charset))
    assert parse.html_text(Page(200, "text/html", raw.encode("utf-8-sig"), charset=charset)) == raw


@pytest.mark.parametrize("layout", ["graph", "separate", "reversed"])
@pytest.mark.parametrize("format_", ["Daily | {}", "{}｜Daily", "News | {} | Daily"])
def test_free_schema_needs_story_identity_not_site_name(layout, format_):
    raw = ARTICLE.replace("研究報告", format_.format("海拔與降雨"))
    raw = raw.replace("<body>", '<body><header><h1><a href="/">Daily</a></h1></header>')
    paid = {"@type": "Article", "headline": "另一篇報導", "isAccessibleForFree": False}

    def document(label, other=paid):
        free = {"@type": "Article", "name": label, "isAccessibleForFree": True}
        nodes = [other, free] if layout == "reversed" else [free, other]
        graph = [{"@graph": nodes}] if layout == "graph" else nodes
        scripts = "".join(f'<script type="application/ld+json">{db.encode(n)}</script>' for n in graph)
        return page(raw.replace("</head>", scripts + "</head>"))

    assert publisher.article(document("海拔與降雨"), URL).candidate.level == 3
    for doc in (document("Daily"), document("海拔與降雨", dict(paid, headline="海拔與降雨"))):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(doc, URL)
        with pytest.raises(Failure, match="restricted"):
            parse.article(doc, URL, "full", False, "article")


@pytest.mark.parametrize(
    "title,decorated",
    [
        ("深入理解 SQLite", "專欄 | 深入理解 SQLite | Example"),
        ("Python 3.14 - What's New", "Python 3.14 - What's New | Example"),
    ],
)
def test_multipart_title_keeps_independent_heading(title, decorated):
    raw = (
        f'<html><head><title>{decorated}</title></head><body><main><div class="post-header"><h1>{title}</h1></div>'
        f"<article><p>{NOTE_A}</p><p>{NOTE_B}</p></article></main></body></html>"
    )
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and candidate.title == title
    assert publisher.article(page(raw.replace(f"<h1>{title}", "<h1>Other")), URL).candidate.level < 3


def test_masthead_or_hidden_heading_never_establishes_free_schema():
    schema = [
        {"@type": "Article", "name": "Daily", "isAccessibleForFree": True},
        {"@type": "Article", "headline": "Other", "isAccessibleForFree": False},
    ]
    raw = ARTICLE.replace("研究報告", "Daily | 設定筆記").replace("<h1>海拔與降雨</h1>", "")
    raw = raw.replace("</head>", f'<script type="application/ld+json">{db.encode(schema)}</script></head>')
    for doc in (
        raw,
        raw.replace("<article>", "<article><h1 hidden>Daily</h1>"),
        raw.replace("<article>", "<main><header><h1>Daily</h1></header><article>").replace("</body>", "</main></body>"),
        raw.replace("<article>", "<article><h1>Daily</h1>").replace(
            "</head>", '<meta name="og:site_name" content="Daily"></head>'
        ),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(page(doc), URL)


@pytest.mark.parametrize("via_feed", [True, False])
@pytest.mark.parametrize("path", ["/2026/05/python-3.14-release/", "/my-post-title/", "/技術隨筆/"])
def test_wordpress_tracking_permalink_keeps_post_identity(transport, via_feed, path):
    responses, calls = transport
    origin, site = "https://paper.example", "https://www.paper.example"
    post = origin + "/?utm_source=weekly&p=42&utm_medium=mail"
    feed, final = origin + "/feed", site + path + "?utm_campaign=release"
    responses[origin + "/robots.txt"] = Failure("gone", 404)
    if via_feed:
        responses[feed] = issue_page("rss", ("one", post.replace("&", "&amp;"), "Excerpt"))
    responses[post] = Failure("redirect", 301, location=final)
    responses[site + "/robots.txt"] = Failure("gone", 404)
    raw = ARTICLE.replace("海拔與降雨", "研究報告")
    responses[final] = page(raw.replace("</head>", f'<link rel="canonical" href="{site + path}"></head>'))
    result = routes.acquire(
        routes.Client(), feed + "#one" if via_feed else post, {}, render=lambda *a, **kw: (None, b"")
    )
    assert calls == list(responses) and result.candidate.level == 3
    if via_feed:
        assert result.source["link"] == post and result.source["entry_id"] == "one"
        responses[final] = page()
        with pytest.raises(Failure, match="identity_mismatch"):
            routes.acquire(routes.Client(), feed + "#one", {})


def test_wordpress_home_og_needs_verified_post_canonical(transport):
    site = "https://paper.example/"
    head = '<link rel="canonical" href="/?p=42"><meta property="og:url" content="/"><meta property="og:title" content="Login">'
    raw = ARTICLE.replace("</head>", head + "</head>")
    assert publisher.article(page(raw), site + "?p=42").candidate == publisher.article(page(), URL).candidate
    for query in ("?p=0", "?p=42&p=42", "?id=42"):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace("?p=42", query)), site + query)
    for canonical in ("", "/", "/?p=43"):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(raw.replace("/?p=42", canonical)), site + "?p=42")
    responses, _ = transport
    responses[site + "robots.txt"] = Failure("gone", 404)
    responses[site + "?p=42"] = Failure("redirect", 302, location=site + "my-post/")
    responses[site + "my-post/"] = page()
    with pytest.raises(Failure, match="identity_mismatch"):
        routes.acquire(routes.Client(), site + "?p=42", {})


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize("prefix,site,path", [("www.", "", "/"), ("", "www.", "/blog/"), ("feeds.", "", "/blog/")])
def test_excerpt_alias_respects_channel_subtree(transport, kind, prefix, site, path):
    responses, calls = transport
    feed = f"https://{prefix}paper.example/feed"
    origin = f"https://{site}paper.example"
    home, link = origin + path, origin + path + "hello"
    declaration = f'<link href="{home}"/>' if kind == "atom" else f"<link>{home}</link>"
    issue = issue_page(kind, ("one", link, "Short excerpt"))
    raw = issue.data.replace(b"</title>", b"</title>" + declaration.encode(), 1)
    responses[f"https://{prefix}paper.example/robots.txt"] = Failure("gone", 404)
    responses[feed] = Page(200, issue.mime, raw)
    responses[origin + "/robots.txt"] = Failure("gone", 404)
    responses[link] = page()
    result = routes.acquire(routes.Client(), feed + "#one", {}, render=lambda *a, **kw: (None, b""))
    assert result.candidate.level == 3 and result.source["link"] == link and calls == list(responses)
    for invalid in ("/other/", "/blogger/", path + "?id=42", path + "#section", "/blog/%2e%2e/"):
        bad = raw.replace(declaration.encode(), declaration.replace(home, origin + invalid).encode())
        with pytest.raises(Failure, match="feed_miss"):
            publisher.feed(Page(200, issue.mime, bad), feed + "#one")
    for invalid in ("../other", "%2e%2e/other", "%2Fother", "%252e%252e/other"):
        with pytest.raises(Failure, match="feed_miss"):
            publisher.feed(Page(200, issue.mime, raw.replace(b"hello", invalid.encode())), feed + "#one")


@pytest.mark.parametrize("layout", ["wrapped", "post", "tailwind"])
def test_closed_login_needs_independent_main_prose(layout):
    modal = '<div class="modal fade"><p>登入以繼續</p><form><input type="password"><button>登入</button></form></div>'
    title, body = "<h1>文章</h1>", f"<p>{NOTE_A}</p><p>{NOTE_B}</p>"
    if layout == "wrapped":
        story = f'<main><div class="layout">{title}{body}{modal}</div></main>'
    elif layout == "post":
        story = f'<main><div class="post"><header>{title}</header><div class="entry-content">{body}</div></div>{modal}</main>'
    else:
        modal = modal.replace('fade"', 'opacity-0 invisible pointer-events-none" style="z-index: 50"')
        story = f"<article>{title}{body}</article>{modal}"
    raw = f"<html><body>{story}</body></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and candidate.body == NOTE_A + "\n" + NOTE_B
    for bad in (
        raw.replace("modal ", "modal show "),
        raw.replace("登入以繼續", "登入以繼續閱讀全文"),
        raw.replace(NOTE_B, NOTE_A),
        raw.replace(f"<p>{NOTE_B}</p>", "").replace("<form>", f"<p>{NOTE_B}</p><form>"),
        raw.replace("modal ", "modal opacity-100 "),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)
    if layout == "tailwind":
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("z-index: 50", "z-index: 50; visibility:visible")), URL)


@pytest.mark.parametrize(
    "text",
    [
        "近年來，許多網站開始要求讀者訂閱以閱讀全文，但我們觀察到過早攔截會讓新訪客直接離開。",
        "當讀者免費試閱額度用盡時，頁面會跳出請先登入後閱讀全文的遮罩，藉此引導轉化為付費訂戶。",
        "When a news site requires visitors to sign in to read the full article, bounce rates increase sharply.",
    ],
)
def test_reported_paywall_policy_does_not_excuse_a_gate(text):
    raw = ARTICLE.replace("</article>", f"<p>{text}</p></article>")
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and text in candidate.body
    for bad in (f"<button>{text}</button>", text + " 訂閱以閱讀全文。", text + " Sign in to read this article."):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(text, bad)), URL)


@pytest.mark.parametrize(
    "extra,expected",
    [
        ("<blockquote>簡化狀態機是可靠性的起點。</blockquote>", "簡化狀態機是可靠性的起點。"),
        ('<ul><li>參考文件：<a href="/docs">排程器規格</a>。</li></ul>', "參考文件：排程器規格。"),
        ("<ul><li>修正登入視窗誤判</li><li>支援日期轉址</li></ul>", "修正登入視窗誤判\n支援日期轉址"),
    ],
)
def test_short_note_extras_preserve_order_without_supplying_evidence(extra, expected):
    raw = f"<html><article><h1>排程器</h1><p>{NOTE_A}</p>{extra}<p>{NOTE_B}</p></article></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and candidate.body == "\n".join([NOTE_A, expected, NOTE_B])
    for bad in (
        raw.replace(NOTE_B, "短句。"),
        raw.replace(NOTE_B, NOTE_A),
        raw.replace(extra, f"<blockquote><p>{NOTE_A}</p></blockquote>").replace(f"<p>{NOTE_A}</p>", "", 1),
        raw.replace(extra, "<ul><li>只到這裡…</li></ul>"),
        raw.replace(extra, '<ul><li>其他：<a href="/more">Read more</a>。</li></ul>'),
        raw.replace(extra, '<ul><li>其他：<a href="/more">Read more.</a></li></ul>'),
        raw.replace(extra, '<ul><li><a href="/other">另篇文章</a></li></ul>'),
    ):
        assert publisher.article(page(bad), URL).candidate.level < 3


@pytest.mark.parametrize("suffix", ["</div>", '<script src="/app.js"></script>'])
def test_optional_html_ends_still_require_explicit_story_close(suffix):
    raw = "<!doctype html>" + ARTICLE.replace("</body></html>", suffix)
    if suffix == "</div>":
        raw = raw.replace("<body>", '<body><div class="container">')
    assert publisher.article(page(raw), URL).candidate.level == 3
    for bad in (raw[:-1], raw.replace("</article>", ""), raw + "<section>", raw + '<script src="/more.js">'):
        assert publisher.article(page(bad), URL).candidate.level < 3


@pytest.mark.parametrize("block", ["<pre>SELECT 42</pre>", "<table><tr><td>SQL</td><td>42</td></tr></table>"])
def test_technical_article_keeps_publication_time_in_card(vm, block):
    folder, scope = vm
    stamp = "2026-12-30T10:00:00Z"
    meta = f'<meta property="article:published_time" content="{stamp}"><meta name="author" content="Alice">'
    raw = ARTICLE.replace("</head>", meta + "</head>").replace("</p>", "</p>" + block, 1)
    result = publisher.article(page(raw), URL)
    assert result.source["method"] == "paragraphs" and "42" in result.candidate.body
    item = save(folder)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert (card["published"], card["author"], card["evidence_level"]) == (stamp, "Alice", "L3")
    backup = folder.parent / "tech.okvm"
    target = folder.parent / "restored"
    meta = command(folder, "backup", backup)
    command(target, "restore", backup, "--confirm-instance", scope["instance"], "--sha256", meta["sha256"])
    command(target, "activate", "--sha256", meta["sha256"])
    assert command(target, "detail", item)["published"] == stamp
    home = '<meta property="og:url" content="https://paper.example/"><link rel="canonical" href="/news/item">'
    assert not publisher.article(page(raw.replace("</head>", home + "</head>")), URL).candidate.published


@pytest.mark.parametrize(
    "layout,kind",
    [
        (
            "<main><article>{story}</article><section class='more-posts'>"
            "<article><h2>相關</h2><p>短訊</p></article></section></main>",
            "Article",
        ),
        ("<header class='hero'>{heading}</header><main><article>{body}</article></main>", "NewsArticle"),
        ("<header class='hero'>{heading}</header><main>{body}</main>", "Article"),
        (
            "<header class='hero'>{heading}</header><nav aria-label='breadcrumb'><a href='/'>Home</a></nav>"
            "<main>{body}</main>",
            "WebPage",
        ),
        ("<header class='post-hero'>{heading}</header><article>{body}</article>", "Article"),
        ("<header class='article-hero'>{heading}</header><main>{body}</main>", "Article"),
        ("<header class='site-header'><h1>日報</h1></header><div class='post'>{story}</div>", "BlogPosting"),
        ("<main><div class='entry-header'>{heading}</div><article>{body}</article></main>", "TechArticle"),
        ("<main><div class='article-header'>{heading}</div><article>{body}</article></main>", "Article"),
        ("<main><div class='post-header'>{heading}</div><article>{body}</article></main>", "BlogPosting"),
        ("<div class='post'>{story}</div>", "BlogPosting"),
        ("<article>{story}</article>", "OpinionNewsArticle"),
        ("<article>{story}</article>", "Report"),
        ("<article>{story}</article>", "WebPage"),
        ("<article>{story}</article>", ["ItemPage", "WebPage"]),
        (
            "<header class='hero'>{heading}</header><main>{body}<section class='read-next'>"
            "<article><h3><a href='/other'>其他文章</a></h3><p>短訊</p></article></section></main>",
            ["WebPage", "ItemPage"],
        ),
    ],
)
def test_free_story_layout_requires_visible_main_identity(layout, kind):
    heading = "<h1>海拔與降雨</h1>"
    body = f"<p>{BODY}</p><p>{OTHER}</p>"
    markup = layout.format(story=heading + body, heading=heading, body=body)

    def doc(label="海拔與降雨", paid_title="其他文章", html=markup):
        free = {"@type": kind, "headline": label, "isAccessibleForFree": True}
        paid = {"@type": "Article", "headline": paid_title, "isAccessibleForFree": False}
        scripts = "".join(f'<script type="application/ld+json">{db.encode(node)}</script>' for node in (paid, free))
        head = '<title>海拔與降雨 — 日報</title><meta property="og:site_name" content="日報">'
        return page(f"<html><head>{head}{scripts}</head><body>{html}</body></html>")

    result = publisher.article(doc(), URL).candidate
    assert result.level == 3 and result.title == "海拔與降雨" and "短訊" not in result.body
    for blocked in (
        doc(label="日報"),
        doc(paid_title="海拔與降雨"),
        doc(html=markup.replace("<h1>", "<h1 hidden>")),
        doc(html=markup.replace(heading, "<h1>日報</h1>"), label="日報"),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(blocked, URL)


@pytest.mark.parametrize("path", ["/archives/42", "/blog/my-post/", "/blog/技術隨筆/"])
@pytest.mark.parametrize("code", [301, 308])
def test_wordpress_named_routes_require_bound_id_and_slug(transport, path, code):
    responses, calls = transport
    site = "https://paper.example"
    post = site + "/?utm_medium=feed&p=42"
    final = site + path
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[post] = Failure("redirect", code, location=final)
    responses[final] = page(ARTICLE.replace("</head>", f'<link rel="canonical" href="{final}"></head>'))
    result = routes.acquire(routes.Client(), post, {}, render=lambda *a, **kw: (None, b""))
    assert result.candidate.level == 3 and calls == list(responses)
    for bad in ("/archives/43", "/archives/042", "/blog/login", "/blog/a%2Fb", "/blog/42", "/x/my-post"):
        assert not routes.wordpress_redirect(post, site + bad, code)
    assert not routes.wordpress_redirect(post, final, 302)


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_explicit_feed_redirect_may_only_omit_known_fields(transport, kind):
    responses, _ = transport
    feed = "https://paper.example/feed"
    link = URL + "?id=3&source=rss&id=9"
    excerpt = "<summary>Short</summary>" if kind == "atom" else "Short"
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page(kind, ("a", link.replace("&", "&amp;"), excerpt))

    def acquire(final):
        responses[link] = Failure("redirect", 301, location=final)
        responses[final] = page()
        return routes.acquire(routes.Client(), feed + "#a", {}, render=lambda *a, **kw: (None, b""))

    result = acquire(URL + "?id=3&id=9")
    assert result.candidate.level == 3 and result.source["link"] == link and result.source["entry_id"] == "a"
    for other in ("?id=9&id=3", "?id=3", "?id=3&source=share&id=9", "/other?id=3&id=9"):
        with pytest.raises(Failure, match="identity_mismatch"):
            acquire(URL + other)
    with pytest.raises(Failure, match="feed_miss"):
        publisher.feed(responses[feed], feed + "#" + URL + "?id=3&id=9")


@pytest.mark.parametrize("short", [True, False])
def test_explicit_feed_multipart_wordpress_title(transport, short):
    responses, _ = transport
    site = "https://paper.example"
    feed, post, final = site + "/feed", site + "/?p=42", site + "/blog/report/"
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page("rss", ("story", post, "Excerpt"))
    responses[post] = Failure("redirect", 301, location=final)
    first, second = (NOTE_A, NOTE_B) if short else (BODY, OTHER)
    raw = (
        f'<html><head><title>技術專欄 | 研究報告 — 技術站</title><link rel="canonical" href="{final}"></head>'
        f"<body><article><p>{first}</p><p>{second}</p></article></body></html>"
    )
    responses[final] = page(raw)
    result = routes.acquire(routes.Client(), feed + "#story", {}, render=lambda *a, **kw: (None, b""))
    assert result.candidate.level == 3 and result.source["link"] == post and second in result.candidate.body
    responses[final] = page(raw.replace("</head>", '<meta name="og:site_name" content="研究報告"></head>'))
    preview_result = routes.acquire(routes.Client(), feed + "#story", {})
    assert preview_result.source["method"] == "feed_excerpt" and preview_result.candidate.level < 3
    if short:
        assert publisher.article(page(raw), final).candidate.level < 3
        for preview in (
            raw.replace(second, "片段…"),
            raw.replace('rel="canonical"', 'rel="alternate"'),
        ):
            responses[final] = page(preview)
            assert routes.acquire(routes.Client(), feed + "#story", {}).candidate.level < 3
    for bad in ("技術專欄 | 另一篇 — 技術站", "研究報告 | 另一篇 — 技術站", "技術專欄 | 另一篇 — 研究報告"):
        responses[final] = page(raw.replace("技術專欄 | 研究報告 — 技術站", bad))
        with pytest.raises(Failure, match="identity_mismatch"):
            routes.acquire(routes.Client(), feed + "#story", {}, render=lambda *a, **kw: (None, b""))


@pytest.mark.parametrize(
    "text",
    [
        "If a site asks you to sign in to read the full article, the archiver stops and stores only the link.",
        "This page is not available in high-contrast dark mode yet, so we shipped a fallback theme first.",
        "我們今年正式移除了訂閱後才能閱讀完整文章的限制，現在所有筆記皆公開。",
        "如果來源網站要求登入以閱讀全文，離線擷取器應該立即停止抓取。",
        "In our backend, users must sign in to access the content stored in private project buckets.",
        "Engineers can sign in to access more than 50 internal developer tools with hardware keys.",
        "The journal removed the requirement to subscribe to read the full article from its archives.",
        "Just a moment before traffic shifted to the new cluster, a feature flag expired.",
        "在企業後台架構裡，管理員登入後可查看完整內容審核紀錄並匯出操作軌跡。",
        "管理員登入後可查看完整內容審核紀錄。",
    ],
)
def test_prose_about_restrictions_preserves_independent_gates(text):
    raw = ARTICLE.replace("</article>", f"<p>{text}</p></article>")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and text in result.body
    for bad in (f"<button>{text}</button>", text + " Sign in to read this post.", text + " 訂閱以閱讀全文。"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(text, bad)), URL)


@pytest.mark.parametrize(
    "widget",
    [
        "<button>Sign in to read later</button>",
        "<form><p>Subscribe to read our latest posts.</p><input type='email'><button>Subscribe</button></form>",
        "<button>Sign in to access your bookmarks</button>",
        '<form><p>Subscribe to read weekly engineering articles.</p><input type="email"><button>Subscribe</button></form>',
    ],
)
def test_optional_read_later_and_periodic_articles_are_not_gates(widget):
    raw = ARTICLE.replace("</article>", widget + "</article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in ("Sign in to read later and unlock this post", "Subscribe to read the full article"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</article>", f"<button>{bad}</button></article>")), URL)


@pytest.mark.parametrize(
    "title",
    [
        "登入 — 從零實作 Passkey 與 OAuth2 認證流程",
        "Login - Implementing passkeys",
        "登入 | 如何設計安全的 OAuth 系統",
        "登入｜如何設計安全的 OAuth 系統",
        "註冊 — 企業級多租戶帳號系統設計",
        "Access denied: how to debug Kubernetes RBAC permissions",
    ],
)
def test_login_tutorial_title_keeps_real_login_pages_blocked(title):
    raw = ARTICLE.replace("研究報告", title).replace("海拔與降雨", title)
    assert publisher.article(page(raw), URL).candidate.title == title
    lead = f"<p>{NOTE_A}</p>"
    short = raw.replace(f"<p>{BODY}</p>", lead * 2).replace(OTHER, NOTE_B)
    story = publisher.article(page(short), URL).candidate
    assert story.level == 3 and story.title == title and story.body == "\n".join([NOTE_A, NOTE_A, NOTE_B])
    for partial in (short.replace(NOTE_B, NOTE_A), short.replace(NOTE_B, "短句。"), short.replace(NOTE_B, "片段…")):
        assert publisher.article(page(partial), URL).candidate.level < 3
    for label in ("登入 — 技術站", "登入｜技術站", "登入 — 從零實作登入以閱讀全文", "Sign in | Example"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(title, label)), URL)


@pytest.mark.parametrize("short", [True, False])
@pytest.mark.parametrize("decorated", ["{} - 氣候 - 日報", "日報 | 氣候 | {}", "{}｜氣候｜日報"])
def test_selected_wordpress_three_part_title_never_binds_section(transport, short, decorated):
    responses, _ = transport
    site = "https://paper.example"
    feed, post, final = site + "/feed", site + "/?p=42", site + "/blog/report/"
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[post] = Failure("redirect", 301, location=final)
    first, second = (NOTE_A, NOTE_B) if short else (BODY, OTHER)
    title = decorated.format("研究報告")
    raw = (
        f'<html><head><title>{title}</title><link rel="canonical" href="{final}">'
        '<meta property="og:site_name" content="日報"></head>'
        f"<body><article><p>{first}</p><p>{second}</p></article></body></html>"
    )
    responses[final] = page(raw)

    def select(label):
        feed_page = issue_page("rss", ("story", post, "Excerpt"))
        responses[feed] = Page(200, feed_page.mime, feed_page.data.replace("研究報告".encode(), label.encode()))
        return routes.acquire(routes.Client(), feed + "#story", {}, render=lambda *a, **kw: (None, b""))

    result = select("研究報告")
    assert result.candidate.level == 3 and second in result.candidate.body
    assert not parse.matches_entry_title("氣候", title)
    assert not parse.matches_entry_title(title, "氣候")
    with pytest.raises(Failure, match="identity_mismatch"):
        select("氣候")
    assert select("日報").candidate.level < 3
    if decorated.startswith("{}"):
        with pytest.raises(Failure, match="identity_mismatch"):
            select(title.removeprefix("研究報告").lstrip(" -｜"))
    responses[final] = page(raw.replace('<meta property="og:site_name" content="日報">', "").replace("日報", "週報"))
    assert select("週報").candidate.level < 3
    if decorated.startswith("{}"):
        with pytest.raises(Failure, match="identity_mismatch"):
            select(title.removeprefix("研究報告").lstrip(" -｜").replace("日報", "週報"))
    responses[final] = page(raw.replace("<article>", "<article><h1>另一篇報告</h1>"))
    with pytest.raises(Failure, match="identity_mismatch"):
        select("研究報告")


def test_adjacent_hero_without_article_keeps_story_and_checks_gates():
    raw = (
        '<html><head><title>研究報告 - 日報</title><meta property="article:published_time" content="2026-12-01">'
        '</head><body><header class="hero"><h1>研究報告</h1></header>'
        f"<main><p>{NOTE_A}</p><p>{NOTE_B}</p><pre>SELECT 42;</pre></main>"
        '<div class="modal fade"><form><input type="password"></form></div></body></html>'
    )
    article = publisher.article(page(raw), URL).candidate
    assert article.level == 3 and article.title == "研究報告" and article.published == "2026-12-01"
    assert article.body.endswith("SELECT 42;")
    for blocked in (
        raw.replace("modal fade", "modal fade show"),
        raw.replace("</header>", "<p>訂閱以閱讀全文</p></header>"),
        raw.replace("</header>", '<input type="password"></header>'),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


@pytest.mark.parametrize("query", ["source=rss&p=42", "p=42&ref=hn", "ref=hn&p=42&source=rss"])
@pytest.mark.parametrize("path", ["/archives/42", "/blog/2026/12/report/", "/blog/2026/12/31/report/"])
def test_wordpress_shared_query_preserves_post_id(transport, query, path):
    responses, _ = transport
    site = "https://paper.example"
    post, feed, final = site + "/?" + query, site + "/feed", site + path
    head = '<link rel="canonical" href="/?p=42"><meta property="og:url" content="/">'
    assert publisher.article(page(ARTICLE.replace("</head>", head + "</head>")), post).candidate.level == 3
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page("rss", ("one", post.replace("&", "&amp;"), "Excerpt"))
    responses[post] = Failure("redirect", 301, location=final)
    responses[final] = page(ARTICLE.replace("海拔與降雨", "研究報告"))
    result = routes.acquire(routes.Client(), feed + "#one", {}, render=lambda *a, **kw: (None, b""))
    assert result.candidate.level == 3 and result.source["link"] == post
    for extra in ("&p=42", "&cat=2", "&ref=other", "&source=other", "&id=42"):
        assert not routes.wordpress_redirect(post + extra, final, 301)
    assert not routes.wordpress_redirect(post, site + "/archives/43", 301)
    assert not routes.wordpress_redirect(post, final, 302)


@pytest.mark.parametrize("format_", ["rdf", "guid", "default-guid", "legacy"])
def test_rss_legacy_issue_and_selected_entry_use_original_identity_and_tls(transport, format_):
    responses, calls = transport
    feed = "https://paper.example/rss"
    link = URL.replace("https:", "http:") if format_ == "legacy" else URL
    uid = "urn:article:42" if format_ == "rdf" else link
    mime = "application/rdf+xml" if format_ == "rdf" else "application/rss+xml"
    channel = '<channel><title>週報</title><link>https://paper.example/</link>'
    ns = 'xmlns:content="http://purl.org/rss/1.0/modules/content/"'
    if format_ == "rdf":
        raw = (
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/" '
            f'{ns}>{channel}</channel><item rdf:about="{uid}"><link>{link}</link>'
            "<title>研究報告</title>{content}</item></rdf:RDF>"
        )
    else:
        attr = ' isPermaLink="true"' if format_ == "guid" else ""
        field = f"<link>{link}</link>" if format_ == "legacy" else ""
        raw = (
            f"<rss {ns}>{channel}<item><guid{attr}>{uid}</guid>{field}<title>研究報告</title>"
            "{content}</item></channel></rss>"
        )
    full = raw.format(content=f"<content:encoded>{BODY}</content:encoded>")
    responses["https://paper.example/robots.txt"] = Failure("gone", 404)
    responses[feed] = Page(200, mime, full.encode())
    result = routes.acquire(routes.Client(), feed, {})
    assert result.candidate.level == 3 and result.candidate.body == BODY
    assert result.source["entries"][0]["id"] == uid and result.source["entries"][0]["link"] == link
    assert calls == list(responses)
    responses[feed] = Page(200, mime, raw.format(content="<description>Short</description>").encode())
    responses[URL] = page()
    calls.clear()
    selected = routes.acquire(routes.Client(), feed + "#" + uid, {}, render=lambda *a, **kw: (None, b""))
    assert selected.candidate.level == 3 and calls == list(responses)
    assert selected.source["link"] == link and selected.source["entry_id"] == uid
    if format_ == "legacy":
        with pytest.raises(Failure, match="feed_miss"):
            publisher.feed(responses[feed], feed + "#" + URL)


@pytest.mark.parametrize(
    "field",
    [
        f'<guid isPermaLink="false">{URL}</guid>',
        "<guid>opaque-id</guid>",
        "<guid>/relative</guid>",
        "<guid>https:///relative</guid>",
        "<guid>https://other.example/item</guid>",
        "<guid>http://paper.example:8080/item</guid>",
        f"<guid>{URL}</guid><guid>{URL}/other</guid>",
        f"<guid>{URL}</guid><link>https://other.example/item</link>",
    ],
)
def test_rss_guid_fallback_requires_unique_public_permalink(field):
    raw = (
        '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>週報</title>'
        f"<item>{field}<title>研究報告</title><content:encoded>{BODY}</content:encoded></item></channel></rss>"
    )
    result = publisher.feed(Page(200, "application/rss+xml", raw.encode()), URL + "/feed")
    assert result.candidate.level == 1


@pytest.mark.parametrize(
    "gate",
    [
        "Users must sign in to access the content of this article.",
        "Users must sign in to access more than 50 tools and read the rest of this story.",
        "The journal has not removed the requirement to subscribe to read the full article.",
        "Just a moment before you continue, verify that you are human.",
        "管理員登入後可查看完整內容審核紀錄並閱讀全文。",
        "<button>Sign in to access your bookmarks and unlock this post</button>",
        "<form><p>Subscribe to read our latest posts.</p><p>Continue reading this article</p></form>",
    ],
)
def test_reading_access_remains_required_despite_similar_wording(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", f"<div>{gate}</div></article>")), URL)


@pytest.mark.parametrize("hero", [False, True])
@pytest.mark.parametrize("region,count", [("read-next", 1), ("more-posts", 2)])
@pytest.mark.parametrize("long_card", [False, True])
def test_main_story_owns_prose_before_recommendations(hero, region, count, long_card):
    heading = "<h1>Real Story</h1>"
    title = f'<header class="hero">{heading}</header><main>' if hero else f"<main>{heading}"
    body = f'<div class="post-body"><p>{BODY}</p><p>{OTHER}</p></div>'
    raw = f"<html><head><title>Real Story</title></head><body>{title}{body}</main></body></html>"
    card = '<article><h3><a href="/next">Recommended Other Article</a></h3><p>Other.</p></article>'
    if long_card:
        card = card.replace("<p>Other.</p>", f"<p>Unrelated first {BODY}</p><p>Unrelated second {OTHER}</p>")
    extra = f'<section class="{region}"><h2>Read next</h2>{card * count}</section>'
    marked = raw.replace("</main>", extra + "</main>")
    expected = publisher.article(page(raw), URL).candidate
    assert expected.level == 3 and expected.title == "Real Story" and OTHER in expected.body
    assert publisher.article(page(marked), URL).candidate == expected
    assert publisher.article(page(raw.replace("</main>", "</main>" + extra)), URL).candidate == expected
    assert publisher.article(page(raw.replace("</main>", card * count + "</main>")), URL).candidate == expected
    assert publisher.article(page(marked.replace(body, "")), URL).candidate.level < 3
    for preview in (card, f"<p>{BODY}</p>{card}"):
        candidate = publisher.article(page(raw.replace(body, preview)), URL).candidate
        assert candidate.level < 3 and "Unrelated" not in candidate.body
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(marked.replace(heading, heading + "<p>訂閱以閱讀全文</p>")), URL)
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(marked.replace(extra, f"<article><h1>Other</h1>{body}</article>")), URL)
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(marked.replace("</section>", "<p>訂閱以閱讀全文</p></section>")), URL)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize(
    "site_name,section,headline,document",
    [
        ("Example Blog", "Engineering", "How We Built Caching", "{section} | {headline} - {site}"),
        ("技術部落格", "Rust", "記憶體安全實務指南", "{section} | {headline} - {site}"),
        ("Example Blog", "Engineering", "如何設計高可用快取", "{headline} | {section} - {site}"),
        ("Daily", "Tech", "如何設計 API 快取", "{site}｜{section}｜{headline}"),
        ("Daily", "News", "Engineering Notes", "{site} | {section} | {headline}"),
        ("Example News", "Tech", "Deep Dive Into Linux", "{section} - {headline} - {site}"),
        ("Example News", "Tech", "Deep Dive Into Linux", "{headline} - {section} - {site}"),
        ("Example News", "Tech", "Deep Dive Into Linux", "{site} | {headline} | {section}"),
        ("Example News", "Tech", "Deep Dive Into Linux - Part 2", "{headline} - {section} - {site}"),
        ("技術週報", "深度專欄", "實作細節 - 基礎篇", "{site} | {section} | {headline}"),
        ("技術週報", "深度專欄", "實作細節 - 基礎篇", "{section}｜{headline}｜{site}"),
        ("技術週報", "深度專欄", "效能", "{section} | {headline} - {site}"),
    ],
)
def test_selected_story_title_separates_column_and_headline(transport, short, site_name, section, headline, document):
    responses, _ = transport
    site = "https://paper.example"
    feed, post, final = site + "/feed", site + "/?p=42", site + "/2026/12/story/"
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[post] = Failure("redirect", 301, location=final)
    title = document.format(site=site_name, section=section, headline=headline)
    first, second = (NOTE_A, NOTE_B) if short else (BODY, OTHER)
    raw = (
        f'<html><head><title>{title}</title><link rel="canonical" href="{final}">'
        f'<meta property="og:site_name" content="{site_name}"></head>'
        f"<body><article><p>{first}</p><p>{second}</p></article></body></html>"
    )
    responses[final] = page(raw)

    def select(label):
        issue = issue_page("rss", ("story", post, "Excerpt"))
        responses[feed] = Page(200, issue.mime, issue.data.replace("研究報告".encode(), label.encode()))
        return routes.acquire(routes.Client(), feed + "#story", {}, render=lambda *a, **kw: (None, b""))

    result = select(headline)
    assert result.candidate.level == 3 and result.candidate.title == headline and second in result.candidate.body
    assert result.source["entry_id"] == "story" and result.source["link"] == post
    for other in (section, "Other post", section + " - " + site_name):
        with pytest.raises(Failure, match="identity_mismatch"):
            select(other)
    assert select(site_name).candidate.level < 3
    responses[final] = page(raw.replace("<article>", "<article><h1>Unrelated</h1>"))
    with pytest.raises(Failure, match="identity_mismatch"):
        select(headline)


@pytest.mark.parametrize(
    "document,fragment",
    [
        ("Example News | Tech | Performance", "Performance"),
        ("Tech - Performance - Example News", "Tech"),
        ("Tech - Deep Dive Into Linux - Unknown", "Tech"),
        ("Science News | Caching - Example News", "Science News"),
        ("Tech | 新聞 - Example News", "新聞"),
        ("Rust | 記憶體安全實務指南 - Unknown", "記憶體安全實務指南"),
        ("Example News | How We Built Caching | Tech", "Tech"),
        ("技術週報 | 深度專欄 | 實作細節 - 基礎篇", "基礎篇"),
    ],
)
def test_selected_story_title_rejects_ambiguous_fragments(document, fragment):
    sites = {"example news", "技術週報"}
    assert not parse.matches_entry_title(fragment, document, sites=sites)
    assert not parse.matches_entry_title(document, fragment, sites=sites)
    assert parse.matches_entry_title(document, document, sites=sites)


@pytest.mark.parametrize(
    "sentence",
    [
        "我們在測試環境登入後查看全文搜尋結果，平均延遲低於 20 毫秒。",
        "團隊成員完成帳號註冊後即可解鎖自動化報表與團隊協作功能。",
        "開啟儀表板並登入後可查看更多系統設定與個人化偏好選項。",
        "Developers can register to access the sandbox and learn more about rate limits.",
        "Clients must sign in to access the endpoint before sending a POST request to the webhook gateway.",
        "After users sign in to access their dashboard, the proxy validates the Content-Type header on upload.",
        "Teams can register to access the sandbox environment and run more than ten concurrent pipelines.",
        "開發者在桌面端登入後即可解鎖硬體加速與進階除錯工具，大幅縮短編譯與分析時間。",
        "工程師在管理後台登入後可以查看更多專案執行紀錄與系統指標。",
        "You can sign in to view your reading history across devices.",
        "Subscription is required to run the proprietary plugin, while the core engine remains open source.",
        "This page is not available in your language yet, so we display the English version below.",
        "Enable JavaScript to view the interactive visualization below.",
        "Operators sign in to access their dashboard and view more details about regional latency spikes.",
        "After deployment, operators sign in to access their dashboard and view more details.",
        "The free editor works offline, and you can sign up to unlock dark mode, custom themes, and more.",
        "Access denied (403) occurs when the storage policy omits a required permission.",
        "This page is not available offline unless your service worker precaches the shell assets.",
        "這套工具本機免費使用，登入後即可解鎖雲端同步與多裝置備份功能。",
        "使用者登入後才能查看完整內容的編輯歷史與差異比對紀錄。",
        "Teams sign in to access more compute quota and inspect cluster logs in production.",
        "Developers can sign up to unlock more API requests per minute on the standard tier.",
        "Operators sign in to access more storage quota and continue running jobs.",
        "After configuring OAuth, clients sign in to access POST endpoints and upload telemetry.",
        "Reviewers sign in to view text diffs directly in the browser without cloning.",
        "Checking your browser extensions is the first step when diagnosing slow page loads.",
        "Access denied (403) means the IAM role lacks read permission on the target bucket.",
        "This content is not available in legacy browsers that lack WebGPU support.",
        "這套工具在本機免費提供核心功能，登入後即可解鎖進階排程與自訂網域。",
        "維運人員登入後可查看更多系統指標與效能圖表，方便快速定位系統瓶頸。",
        "專案管理員登入後即可解鎖進階排程與自訂網域。",
        "審核員登入後可查看更多系統指標與錯誤紀錄。",
        "Login is required to configure the production webhook and rotate signing secrets safely.",
        "Engineers sign in to view more logs and trace spans in the Grafana dashboard during incidents.",
        "Developers log in to access the content delivery network settings and purge stale cache keys.",
        "Worker processes subscribe to read text messages from the Redis pub/sub channel asynchronously.",
        "This content is not available in the cached response when Vary headers mismatch between proxies.",
        "Access Denied (403) is a common S3 misconfiguration when bucket policies and KMS grants conflict.",
        "Access denied: check the IAM role policy and bucket ACL before retrying the upload.",
        "Access denied (403) on CloudFront origins is usually caused by a missing Origin Access Control policy.",
        "Users sign in to access more features and customize notification routing in the team console.",
        "Developers sign in to view more information about quota consumption and regional error rates.",
        "Workers sign in to read text files from the staging bucket and emit structured audit logs.",
        "團隊成員在管理介面登入後即可解鎖進階功能與自訂模型路由規則，無須修改程式碼。",
        "初次開啟管理介面時，請先登入。",
    ],
)
def test_public_feature_prose_keeps_restrictions_visible(sentence):
    raw = ARTICLE.replace("</article>", f"<p>{sentence}</p></article>")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and sentence in result.body
    for gate in ("Sign in to read this post.", "登入以查看全文。"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(sentence, sentence + " " + gate)), URL)


@pytest.mark.parametrize(
    "gate",
    [
        "登入後查看全文搜尋結果並閱讀全文。",
        "註冊後即可解鎖協作功能與完整文章。",
        "登入後可查看更多系統設定並解鎖全文。",
        "Sign in to view your reading history and read the rest of this article.",
        "Developers can register to access the sandbox and learn more about this article.",
        "Clients must sign in to access the endpoint, send a POST request and read this post.",
        "Sign in to access the Content-Type header and the rest of this story.",
        "Teams can register to access more than ten pipelines and the full article.",
        "Sign in to access more than ten articles.",
        "Users must sign in to access more than 50 articles.",
        "登入後即可解鎖硬體加速並閱讀完整文章內容。",
        "登入後可以查看更多專案執行紀錄及剩餘段落。",
        "Subscription is required to run the plugin and read the rest.",
        "Enable JavaScript to view the article below.",
        "This page is not available.",
        "Access denied: you must sign in.",
        "Sign in to access more details about this article.",
        "Sign up to unlock dark mode, custom themes, and more articles.",
        "Access denied (403) occurs when you are not a subscriber.",
        "This page is not available offline unless you subscribe.",
        "使用者登入後才能查看完整內容的編輯歷史與剩餘段落。",
        "登入後即可解鎖雲端同步並閱讀全文。",
        "登入後可查看更多系統指標與完整文章內容。",
        "登入後即可解鎖進階排程並繼續閱讀。",
        "登入後即可解鎖進階排程及本篇文章。",
        "登入後可以查看更多系統指標和完整報導。",
        "管理員登入後可查看更多系統指標並閱讀全文。",
        "審核員登入後可查看完整內容審核紀錄與剩餘段落。",
        "Sign in to access more compute quota and premium articles.",
        "Access denied (403) means the user must pay to read this article.",
        "Sign in to access more compute quota and read the rest of this post.",
        "Sign up to unlock more API requests and the remaining paragraphs.",
        "Sign in to access post endpoints and the full article.",
        "Sign in to view text diffs and the full text.",
        "Access denied (403) means you must sign in first.",
        "This content is not available in legacy browsers unless you subscribe.",
        "Checking your browser before accessing this page.",
        "Sign in to access more.",
        "Sign in to view the post.",
        "Sign in to view the text.",
        "登入後即可解鎖完整文章內容。",
        "請先登入以查看更多。",
        "Login is required to configure the production webhook and read the full report.",
        "Login is required to configure the webhook and read premium articles.",
        "Sign in to view more logs and read the full article.",
        "Log in to access the content delivery network settings and the remaining paragraphs.",
        "Subscribe to read text messages and premium stories.",
        "This content is not available in the cached response unless you subscribe.",
        "Access Denied (403) is a common S3 misconfiguration, sign in to continue.",
        "Access denied: check the IAM role policy and sign in to continue.",
        "Access denied: check your membership before reading.",
        "Access denied (403) on this page is usually caused by a missing subscription.",
        "Access denied (403) on CloudFront origins is caused by a missing payment.",
        "Users sign in to access more features and the full report.",
        "Developers sign in to view more information about this article.",
        "Sign in to view more information.",
        "Workers sign in to read text files and the remaining paragraphs.",
        "Sign in to read more text files and premium stories.",
        "Subscribe to read more features.",
        "Sign in to read more information about usage.",
        "Workers sign in to read text files " + "from the staging bucket " * 5 + "and read the full article.",
        "登入後即可解鎖進階功能與完整文章。",
        "登入後解鎖團隊工作區並閱讀剩餘內容。",
        "初次開啟管理介面時，請先登入才能閱讀全文。",
        "初次開啟這篇文章時，請先登入。",
    ],
)
def test_public_feature_prose_still_rejects_reading_requests(gate):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", f"<p>{gate}</p></article>")), URL)


@pytest.mark.parametrize(
    "label",
    [
        "Login is required to configure the webhook.",
        "Sign in to view more logs.",
        "Sign in to read text files.",
        "Sign in to access more features.",
        "Access denied: check the IAM role policy.",
        "Subscribe to read text messages.",
        "登入後解鎖團隊工作區。",
        "初次開啟管理介面時，請先登入。",
    ],
)
def test_technical_instructions_are_not_control_exceptions(label):
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", f"<button>{label}</button></article>")), URL)


@pytest.mark.parametrize("first,second", [(NOTE_A, NOTE_B), (BODY, OTHER)])
@pytest.mark.parametrize(
    "label",
    [
        "Sign in to read more comments.",
        "登入以查看更多留言",
        "Please enable JavaScript to view the comments powered by Disqus.",
    ],
)
def test_discussion_footer_requires_independent_prose(first, second, label):
    raw = ARTICLE.replace(f"<p>{BODY}</p><p>{OTHER}</p>", f"<p>{first}</p><p>{second}</p>")
    marked = raw.replace("</article>", f"<p>{label}</p></article>")
    expected = publisher.article(page(raw), URL).candidate
    assert expected.level == 3 and publisher.article(page(marked), URL).candidate == expected
    for blocked in (
        marked.replace(f"<p>{second}</p>", ""),
        marked.replace(label, label + " Sign in to read the rest of the article."),
        marked.replace(label, label.rstrip(".") + " and read the full article."),
        marked.replace(label, label + "並閱讀全文"),
        marked.replace("</article>", "<p>請先登入才能閱讀全文。</p></article>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


def test_technical_instructions_inside_a_short_setup_note():
    prompt = "初次開啟管理介面時，請先登入。"
    raw = ARTICLE.replace(OTHER, NOTE_B).replace(BODY, f"{NOTE_A}</p><p>{prompt}")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and result.body.splitlines() == [NOTE_A, prompt, NOTE_B]
    for conflict in (raw.replace(NOTE_B, NOTE_A), raw.replace(prompt, "請先登入。"), raw.replace(prompt, "登入以閱讀全文。")):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(conflict), URL)


@pytest.mark.parametrize(
    "label",
    [
        "登入以查看更多留言",
        "登入以加入討論",
        "登入以收藏此篇文章",
        "登入後追蹤此作者",
        "Sign in to access your reading list and bookmarks",
        "Sign in to read more comments",
        "Sign in to view replies",
        "Sign in to access your reading list",
    ],
)
def test_optional_discussion_buttons_cannot_unlock_story(label):
    raw = ARTICLE.replace("</article>", f"<button>{label}</button></article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    gate = "並閱讀全文" if label.startswith("登入") else " and read this article"
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace(label, label + gate)), URL)


@pytest.mark.parametrize("status", [301, 308])
@pytest.mark.parametrize("path", ["/2026/12/new-post/", "/tech/new-post/", "/技術/開發筆記/"])
def test_wordpress_category_and_retained_shares(transport, status, path):
    responses, _ = transport
    site = "https://paper.example"
    feed, post = site + "/feed", site + "/?p=42&ref=hn&source=rss"
    final = site + path + "?ref=hn"
    responses[site + "/robots.txt"] = Failure("gone", 404)
    responses[feed] = issue_page("rss", ("story", post.replace("&", "&amp;"), "Excerpt"))
    responses[post] = Failure("redirect", status, location=final)
    raw = ARTICLE.replace("海拔與降雨", "研究報告").replace("</head>", f'<link rel="canonical" href="{path}"></head>')
    responses[final] = page(raw)
    result = routes.acquire(routes.Client(), feed + "#story", {}, render=lambda *a, **kw: (None, b""))
    assert result.candidate.level == 3 and result.source["link"] == post and result.source["entry_id"] == "story"
    for query in ("p=43", "ref=reddit", "ref=hn&ref=hn", "ref=hn&id=9", "source=rss&ref=hn"):
        assert not routes.wordpress_redirect(post, site + path + "?" + query, status)
    for bad in ("/login/new-post", "/category/news", "/author/me", "/tech/feed", "/tech/42", "/a%2Fb/post"):
        assert not routes.wordpress_redirect(post, site + bad, status)
    assert not routes.wordpress_redirect(post, final, 302)
    assert not routes.wordpress_redirect(post, final.replace("paper.", "other."), status)


def test_main_story_never_uses_site_navigation_as_hero():
    banner = '<header class="hero"><h1>Banner</h1><nav>Site links</nav></header>'
    raw = ARTICLE.replace("<article><h1>海拔與降雨</h1>", banner + "<main>").replace("</article>", "</main>")
    assert publisher.article(page(raw), URL).candidate.title == "研究報告"


@pytest.mark.parametrize("wrapper", ["<aside>{}</aside>", '<section class="related-posts">{}</section>'])
def test_main_story_hero_is_independent_of_sidebar_articles(wrapper):
    rail = wrapper.format(f"<article><h2>Other</h2><p>{OTHER}</p></article>")
    raw = (
        '<html><head><title>Original - Journal</title></head><body><header class="hero"><h1>Original</h1></header>'
        f"<main><p>{BODY}</p><p>{OTHER}</p>{rail}</main></body></html>"
    )
    expected = publisher.article(page(raw.replace(rail, "")), URL).candidate
    assert expected.level == 3 and expected.title == "Original"
    assert publisher.article(page(raw), URL).candidate == expected
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</header>", "<p>訂閱以閱讀全文</p></header>")), URL)


def test_prose_container_beside_inactive_login_needs_independent_evidence():
    modal = '<div class="modal fade"><form><input type="password"><button>Sign in</button></form></div>'
    raw = ARTICLE.replace("<article>", '<main><div class="container">').replace("</h1>", '</h1><div class="prose">')
    raw = raw.replace("</article>", f"</div>{modal}</div></main>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for blocked in (
        raw.replace("fade", "fade show"),
        raw.replace(OTHER, BODY),
        raw.replace("</form>", "<p>訂閱以閱讀全文</p></form>"),
        raw.replace(modal, "").replace("</h1>", "</h1>" + modal.replace("fade", "fade open")),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)


def test_selected_story_survives_capture_and_summary_without_recommendations(paced):
    clock, folder, scope, responses, calls = paced
    site = "https://paper.example"
    feed, post, final = site + "/feed", site + "/?p=42&ref=hn", site + "/tech/caching/?ref=hn"
    responses[site + "/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nCrawl-delay: 60")
    rss = (
        "<rss><channel><title>Example Blog</title><item><guid>story</guid>"
        "<link>https://paper.example/?p=42&amp;ref=hn</link><title>How We Built Caching</title>"
        "<description>Preview</description></item></channel></rss>"
    )
    responses[feed] = Page(200, "application/rss+xml", rss.encode())
    responses[post] = Failure("redirect", 301, location=final)
    responses[final] = page(
        '<html><head><title>Engineering | How We Built Caching - Example Blog</title>'
        '<link rel="canonical" href="/tech/caching/"></head><body>'
        '<main><div class="post-body">'
        f'<p>{BODY}</p><p>{OTHER}</p><button>Sign in to read more comments</button></div>'
        '<section class="read-next"><article><h3><a href="/next">Not this story</a></h3>'
        f"<p>Unrelated lead {BODY}</p><p>Unrelated end {OTHER}</p></article></section></main></body></html>"
    )
    item = save(folder, feed + "#story")
    for _ in range(3):
        assert capture.drain(folder, scope) == 1
        clock[0] += 60_000
    assert capture.drain(folder, scope) == 2 and calls == list(responses)
    card = command(folder, "detail", item)
    assert card["title"] == "How We Built Caching" and card["evidence_level"] == "L3"
    assert card["content"] == BODY + "\n" + OTHER and card["summary"] and "Unrelated" not in card["summary"]
    assert card["provenance"]["entry_id"] == "story" and card["provenance"]["link"] == post


@pytest.mark.parametrize(
    "container,rail",
    [
        ("post", "read-next"), ("entry-content", "more-posts"), ("prose", "related"),
        ("markdown-body", "more"), ("article-content", "suggestions"),
    ],
)
@pytest.mark.parametrize("inside", [False, True])
def test_blog_recommendations_never_reach_saved_text_or_summary(vm, container, rail, inside):
    folder, scope = vm
    raw = ARTICLE.replace("<article>", f'<div class="{container}">').replace("</article>", "</div>")
    extra = (
        f'<section class="{rail}"><h2>Read next</h2><article><h3><a href="/other">Unrelated</a></h3>'
        f"<p>Other lead {OTHER}</p><p>Other conclusion {BODY}</p></article></section>"
    )
    end = "</div>" if inside else "</body>"
    marked = raw.replace(end, extra + end)
    result = publisher.article(page(marked), URL)
    assert result.candidate == publisher.article(page(raw), URL).candidate
    double_marked = marked.replace("<article>", f'<article class="{rail}">')
    assert publisher.article(page(double_marked), URL).candidate == result.candidate
    item = save(folder)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    assert card["evidence_level"] == "L3" and card["title"] == "海拔與降雨"
    assert card["content"] == BODY + "\n" + OTHER
    assert card["summary"] and all(line in card["content"] for line in card["summary"].splitlines())
    preview = publisher.article(page(marked.replace(f"<p>{OTHER}</p>", "")), URL).candidate
    assert preview.level < 3 and "Other" not in preview.body
    conflicting = marked.replace(f"<p>{OTHER}</p>", "").replace("h3", "h1")
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(conflicting), URL)


@pytest.mark.parametrize("container", ["main", "article", 'div class="article-body"'])
@pytest.mark.parametrize(
    "thumbnail",
    [
        '<a href="/other"><img src="/thumb"></a>',
        '<figure><img src="/thumb"></figure>',
        '<figure><img src="/thumb"><figcaption>Photo</figcaption></figure>',
        '<!-- thumbnail --><div class="thumb"><img src="/thumb"></div>',
        '<p class="meta">Dec 30, 2026</p>',
        '<time datetime="2026-12-20">Dec 20, 2026</time>',
    ],
)
def test_thumbnail_recommendations_cannot_complete_a_lead(container, thumbnail):
    end = f"</{container.split()[0]}>"
    raw = ARTICLE.replace("<article>", f"<{container}>").replace("</article>", end)
    card = (
        f'<article class="post-card">{thumbnail}<h3><a href="/other">Other</a></h3>'
        f"<p>Unrelated {OTHER}</p><p>Unrelated {BODY}</p></article>"
    )
    rail = f'<section class="further-reading"><h2>Further Reading</h2>{card}</section>'
    marked = raw.replace(end, rail + end)
    assert publisher.article(page(marked), URL).candidate == publisher.article(page(raw), URL).candidate
    for lead in ("", "<p>Intro only.</p>", f"<p>{BODY}</p>"):
        preview = marked.replace(f"<p>{BODY}</p><p>{OTHER}</p>", lead)
        candidate = publisher.article(page(preview), URL).candidate
        assert candidate.level < 3 and "Unrelated" not in candidate.body
    for other in (card.replace("h3", "h1"), card.replace(thumbnail, f"<p>{BODY}</p>")):
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(marked.replace(card, other)), URL)


@pytest.mark.parametrize("prefix", ['<p class="meta">Dec 30, 2026</p>', '<figure><img src="/thumb"></figure>', ""])
def test_nested_recommendations_preserve_adjacent_gates(prefix):
    rail = (
        f'<section class="read-next"><h2>Read Next</h2><article>{prefix}<h3><a href="/other">Other</a></h3>'
        f"<p>Unrelated {OTHER}</p></article></section>"
    )
    raw = ARTICLE.replace("</article>", rail + "</article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</section>", "<p>訂閱以閱讀全文</p></section>")), URL)
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(raw.replace("h3", "h1")), URL)


@pytest.mark.parametrize("nav", ['aria-label="Breadcrumb"', 'class="breadcrumbs"'])
def test_breadcrumb_between_hero_and_short_story_keeps_title_and_controls(nav):
    hero = '<header class="hero"><h1>快取設計</h1></header>'
    raw = (
        f'<html><head><title>快取設計 - 日報</title></head><body>{hero}<nav {nav}><a href="/">Home</a></nav>'
        f"<main><p>{NOTE_A}</p><p>{NOTE_B}</p></main></body></html>"
    )
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and candidate.title == "快取設計" and candidate.body == NOTE_A + "\n" + NOTE_B
    for header in (hero.replace("hero", "site-header"), hero.replace("</header>", "<nav>Menu</nav></header>")):
        assert publisher.article(page(raw.replace(hero, header)), URL).candidate.level < 3
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</header>", "<p>登入以閱讀全文</p></header>")), URL)


@pytest.mark.parametrize("types", [["WebPage", "Article"], ["NewsArticle", "WebPage"]])
def test_mixed_page_schema_needs_same_url_and_visible_name(types):
    free = {"@type": types, "name": "海拔與降雨", "url": URL, "isAccessibleForFree": True}
    paid = {"@type": "NewsArticle", "headline": "另一篇", "isAccessibleForFree": False}

    def document(node, other=paid):
        graph = db.encode({"@graph": [other, node]})
        return page(ARTICLE.replace("</head>", f'<script type="application/ld+json">{graph}</script></head>'))

    assert publisher.article(document(free), URL).candidate.level == 3
    for blocked in (
        document(dict(free, url="/other")),
        document(dict(free, name="研究報告")),
        document(dict(free, headline="另一篇")),
        document(dict(free, **{"@type": "WebPage"})),
        document({k: v for k, v in free.items() if k != "url"}),
        document(dict(free, isAccessibleForFree=False)),
        document(dict(free, hasPart={"isAccessibleForFree": False})),
        document(free, dict(paid, headline="海拔與降雨")),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(blocked, URL)


@pytest.mark.parametrize("container", ["article", 'div class="article-body"'])
@pytest.mark.parametrize(
    "attrs",
    [
        'role="dialog" class="fixed inset-0 opacity-0 pointer-events-none" data-state="closed"',
        'role="dialog" class="fixed inset-0 invisible pointer-events-none" data-state="closed"',
        'class="overlay opacity-0 pointer-events-none"',
        'class="modal fade"',
    ],
)
def test_closed_account_dialog_requires_separate_story(container, attrs):
    end = f"</{container.split()[0]}>"
    raw = ARTICLE.replace("<article>", f"<{container}>").replace("</article>", end)
    widget = f'<div {attrs}><form><input type="password"><button>Sign in to continue</button></form></div>'
    marked = raw.replace("</body>", widget + "</body>")
    assert publisher.article(page(marked), URL).candidate == publisher.article(page(raw), URL).candidate
    for blocked in (
        raw.replace(end, widget + end),
        marked.replace(OTHER, BODY),
        marked.replace(attrs, attrs.replace('class="', 'class="show ')),
        marked.replace("<form>", "<form><p>Subscribe to read this article</p>"),
        marked.replace("<form>", "<form><p>閱讀全文</p>"),
        marked.replace(attrs, attrs + ' aria-modal="true"'),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(blocked), URL)
    if "pointer-events-none" in attrs:
        for changed in (
            marked.replace("opacity-0", "").replace("invisible", ""),
            marked.replace("pointer-events-none", ""),
            marked.replace("pointer-events-none", "pointer-events-none opacity-100"),
            marked.replace("pointer-events-none", "pointer-events-none pointer-events-auto"),
            marked.replace("pointer-events-none", "pointer-events-none md:visible"),
        ):
            with pytest.raises(Failure, match="wall"):
                publisher.article(page(changed), URL)
    if "closed" in attrs:
        for changed in (marked.replace("closed", "open"), marked.replace('data-state="closed"', "")):
            with pytest.raises(Failure, match="wall"):
                publisher.article(page(changed), URL)


@pytest.mark.parametrize("container", ["prose", "markdown-body", "article-content", "custom-template"])
def test_short_card_beside_blog_never_replaces_body(container):
    raw = ARTICLE.replace("<article>", f'<div class="{container}">').replace("</article>", "</div>")
    rail = '<div class="more"><article><h3><a href="/next">Next</a></h3><p>Other news</p></article></div>'
    marked = raw.replace("</body>", rail + "</body>")
    expected = publisher.article(page(raw), URL).candidate
    assert publisher.article(page(marked), URL).candidate == expected
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(marked.replace("h3", "h1")), URL)
    if container != "custom-template":
        nav = '<div class="navbar"><a href="/">Home</a><form><input type="password"></form></div>'
        assert publisher.article(page(marked.replace("<body>", "<body>" + nav)), URL).candidate == expected


@pytest.mark.parametrize(
    "prefix,heading",
    [
        ('<span class="tag">AI</span>', "h3"),
        ('<div class="meta"><span>2026-12-30</span></div>', "h3"),
        ("", "h4"),
        ('<a class="cat" href="/cat/tech">後端技術</a>', "h3"),
        ('<div class="meta"><a href="/category/db">Databases</a> · <time>2026-12-20</time></div>', "h3"),
        ('<div class="meta"><a href="/category/os">Operating Systems</a> · <time>Dec 20, 2026</time></div>', "h3"),
        ('<div class="author">By Alice Chen</div>', "h3"),
    ],
)
@pytest.mark.parametrize("container", ["main", 'div class="prose"'])
def test_card_metadata_requires_a_separate_linked_headline(prefix, heading, container):
    end = f"</{container.split()[0]}>"
    raw = ARTICLE.replace("<article>", f"<{container}>").replace("</article>", end)
    title = f'<{heading}><a href="/other">Other</a></{heading}>'
    card = f"<article>{prefix}{title}<p>Unrelated {OTHER}</p><p>Unrelated {BODY}</p></article>"
    rail = f'<section class="latest"><h2>更多文章</h2>{card}</section>'
    marked = raw.replace(end, rail + end) if container == "main" else raw.replace(end, end + rail)
    assert publisher.article(page(marked), URL).candidate == publisher.article(page(raw), URL).candidate
    lead = marked.replace(f"<p>{OTHER}</p>", "")
    preview = publisher.article(page(lead), URL).candidate
    assert preview.level < 3 and "Unrelated" not in preview.body
    for conflict in (
        title.replace("/other", "#section"),
        f'<div class="meta"><span>{OTHER}</span></div>{title}',
        f'<div class="meta"><p>Lead</p></div>{title}',
        f'<span class="tag">登入後閱讀全文</span>{title}',
        f'<div class="meta"><button>Enter</button></div>{title}',
        f'{title}<button>Sign in to read the full article.</button>',
        f"<p>{NOTE_A}</p>{title}",
    ):
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(marked.replace(title, conflict)), URL)


@pytest.mark.parametrize(
    "metadata,rail,card",
    [
        (
            '<div class="meta"><a href="/category/databases">Databases</a> · <time>2026-12-20</time></div>',
            "more-from-author",
            "post-card",
        ),
        ('<div class="author">By Alice Chen</div>', "recommended", "card"),
        ('<div class="author">By <span><a href="/author/chen">Alice Chen</a></span></div>', "latest", "card"),
        ('<div class="post-meta"><a href="/cat/db">Systems</a><time>2026-12-20</time></div>', "recommended", "post-card"),
        ('<div class="entry-meta"><a href="/cat/db">資料庫</a><time>2026-12-20</time></div>', "latest", "card"),
        ('<div class="author"><img src="/a.jpg" alt="Alice"><a href="/a">Alice</a></div>', "recommended", "post-card"),
    ],
)
def test_card_metadata_beside_a_titled_article(metadata, rail, card):
    raw = ARTICLE.replace("<body>", "<body><main>").replace("</body>", "</main></body>")
    title = '<h3><a href="/other">Other</a></h3>'
    extra = (
        f'<section class="{rail}"><h2>More</h2><article class="{card}">{metadata}{title}'
        f"<p>Unrelated {OTHER}</p><p>Unrelated {BODY}</p></article></section>"
    )
    marked = raw.replace("</main>", extra + "</main>")
    assert publisher.article(page(marked), URL).candidate == publisher.article(page(raw), URL).candidate
    preview = publisher.article(page(marked.replace(f"<p>{OTHER}</p>", "")), URL).candidate
    assert preview.level < 3 and "Unrelated" not in preview.body
    for conflict in (
        marked.replace(title, "<h3>No link</h3>"),
        marked.replace(title, '<h3><a href="#inside">Other</a></h3>'),
        marked.replace(title, "<h1>Another article</h1>"),
        marked.replace(metadata, f'<div class="author">{OTHER}</div>'),
        marked.replace(metadata, '<div class="meta"><a href="/gate">Login</a> · <time>Today</time></div>'),
        marked.replace(metadata, '<div class="meta"><a role="button" href="/author">Author</a></div>'),
        marked.replace(metadata, '<div class="author"><a href="/gate">請先登入</a></div>'),
        marked.replace(metadata, '<div class="author"><img src="/a"><a href="/gate">Login</a></div>'),
        marked.replace(metadata, '<div class="author"><img src="/a" alt="Login"><a href="/a">Alice</a></div>'),
        marked.replace(metadata, '<div class="post-meta"><a href="/gate">Sign in to read this post</a></div>'),
        marked.replace(metadata, f'<div class="post-meta">{BODY}</div>'),
        marked.replace(metadata, '<div class="meta"><a href="#login">Open</a></div>'),
        marked.replace(metadata, '<div class="meta">Category<time>Login</time></div>'),
        marked.replace(metadata, f'<div class="meta">Category<time>{BODY}</time></div>'),
        marked.replace(title, title + '<form><input type="password"></form>'),
    ):
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(conflict), URL)
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(marked.replace("</h1>", "</h1><p>登入後閱讀全文。</p>")), URL)


@pytest.mark.parametrize(
    "wrapper",
    [
        '<header><h3><a href="/next">Next</a></h3></header>{}',
        '<div class="card-body"><h3><a href="/next">Next</a></h3>{}</div>',
        '<a href="/next"><h3>Next</h3>{}</a>',
    ],
)
@pytest.mark.parametrize("external", [False, True])
def test_wrapped_card_after_story(wrapper, external):
    raw = ARTICLE.replace("研究報告", "海拔與降雨 - 日報")
    if external:
        raw = raw.replace("<article><h1>", '<header class="article-header"><h1>')
        raw = raw.replace("</h1>", "</h1></header><article>")
    else:
        raw = raw.replace("article", "main")
    end = "</article>" if external else "</main>"
    other = wrapper.format(f"<p>Other {OTHER}</p><p>Other {BODY}</p>")
    rail = f"<section><h2>Next up</h2><article>{other}</article></section>"
    marked = raw.replace(end, rail + end)
    assert publisher.article(page(marked), URL).candidate == publisher.article(page(raw), URL).candidate
    for conflict in (other.replace("/next", "#here"), f"<p>{BODY}</p>" + other):
        with pytest.raises(Failure, match="multiple_articles"):
            publisher.article(page(marked.replace(other, conflict)), URL)
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(marked.replace("</h1>", "</h1><p>訂閱後才能閱讀全文。</p>")), URL)


@pytest.mark.parametrize("field", ['name="description"', 'property="og:description"'])
@pytest.mark.parametrize(
    "sentence",
    [
        "本文記錄如何在工作站登入後即可解鎖硬體加速並檢視專案執行紀錄，附完整數據對照。",
        "Teams can sign in to access more than 5 concurrent pipelines on our self-hosted runner fleet.",
        "Teams sign in to access more compute quota and inspect cluster logs in production.",
        "這套工具在本機免費提供核心功能，登入後即可解鎖進階排程與自訂網域。",
        "維運人員登入後可查看更多系統指標與效能圖表，方便快速定位系統瓶頸。",
        "Access denied (403) means the IAM role lacks read permission on the target bucket.",
        "Access denied: verify the bucket policy before attempting the upload.",
        "Access denied (403) on S3 buckets is often caused by an incorrect IAM policy.",
        "Workers sign in to read text files from the staging bucket.",
        "Access Denied (403) is a common S3 misconfiguration when bucket policies conflict with IAM permissions.",
        "Login is required to configure the production webhook.",
        "This content is not available in the cached response when Vary headers mismatch.",
        "Developers log in to access the content delivery network settings.",
        "Engineers sign in to view more logs and trace spans.",
        "Worker processes subscribe to read text messages from the Redis pub/sub channel.",
        "本篇介紹如何在 Next.js 實作 OAuth 驗證，並說明使用者登入後解鎖團隊工作區與更多效能分析功能。",
    ],
)
def test_technical_description_survives_both_article_and_feed(field, sentence):
    raw = ARTICLE.replace("</h1>", f"</h1><p>{sentence}</p>")
    described = raw.replace("</head>", f'<meta {field} content="{sentence}"></head>')
    assert publisher.article(page(described), URL).candidate == publisher.article(page(raw), URL).candidate
    for gate in ("請先登入。", "Subscribe to read this article.", "Login required."):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(described.replace(sentence, sentence + " " + gate, 1)), URL)
        with pytest.raises(Failure, match="wall"):
            extra = f'<meta name="description" content="{gate}"></head>'
            publisher.article(page(described.replace("</head>", extra)), URL)
    for kind in ("rss", "atom"):
        text = sentence if kind == "rss" else f"<summary>{sentence}</summary>"
        feed = issue_page(kind, ("one", URL, text))
        feed = Page(200, feed.mime, feed.data.replace(b"content:encoded", b"description"))
        candidate = publisher.feed(feed, URL + "/feed#one").candidate
        assert candidate.level == 2 and candidate.body == sentence
        assert parse.feed(feed, URL + "/feed", URL, "excerpt").body == sentence
        blocked = Page(200, feed.mime, feed.data.replace(sentence.encode(), (sentence + " 登入後閱讀全文。").encode()))
        with pytest.raises(Failure, match="wall"):
            publisher.feed(blocked, URL + "/feed#one")


@pytest.mark.parametrize("tag", ["ol", "ul"])
@pytest.mark.parametrize("first,second", [(NOTE_A, NOTE_B), (BODY, OTHER)])
@pytest.mark.parametrize(
    "before,login,after",
    [
        ("啟動伺服器並開啟瀏覽器前往管理後台網址。", "請先登入。", "進入系統設定頁面建立第一個專案。"),
        (
            "Start the local server and open the admin console in your browser.",
            "Please sign in to continue.",
            "Configure your first workspace settings.",
        ),
    ],
)
def test_setup_step_needs_a_list_and_independent_prose(tag, first, second, before, login, after):
    steps = f"<{tag}><li>{before}</li><li>{login}</li><li>{after}</li></{tag}>"
    raw = ARTICLE.replace(f"<p>{BODY}</p><p>{OTHER}</p>", f"<p>{first}</p>{steps}<p>{second}</p>")
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and login in candidate.body
    for bad in (
        raw.replace(second, first),
        raw.replace(login, "請先登入才能閱讀全文。"),
        raw.replace(login, "Please sign in to continue reading."),
        raw.replace(login, f"<button>{login}</button>"),
        raw.replace(after, "閱讀全文。"),
        raw.replace(before, "Preview"),
        raw.replace(after, after + " Read the rest of this article."),
        raw.replace(steps, f"<{tag}><li>{login}</li></{tag}>"),
        raw.replace(steps, steps + f"<p>{login}</p>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize("inside", [True, False])
@pytest.mark.parametrize("first,second", [(NOTE_A, NOTE_B), (BODY, OTHER)])
@pytest.mark.parametrize(
    "image",
    [
        '<img src="/cover.jpg" alt="封面">',
        '<picture><source srcset="/small.webp"><img src="/cover.jpg" alt="封面"></picture>',
    ],
)
def test_cover_figure_preserves_verified_external_heading(inside, first, second, image):
    free = {"@type": ["WebPage", "Article"], "name": "設定筆記 - 日報", "url": URL, "isAccessibleForFree": True}
    paid = {"@type": "Article", "headline": "另一篇專題", "isAccessibleForFree": False}
    graph = db.encode({"@graph": [free, paid]})
    header = '<header class="article-header"><h1>設定筆記</h1></header>'
    cover = f'<figure class="cover">{image}</figure>'
    body = f"{header}{cover}<article><p>{first}</p><p>{second}</p></article>"
    if inside:
        body = f"<main>{body}</main>"
    raw = (
        '<html><head><title>設定筆記 - 日報</title><meta property="og:site_name" content="日報">'
        f'<script type="application/ld+json">{graph}</script></head><body>{body}</body></html>'
    )
    expected = publisher.article(page(raw.replace(cover, "")), URL).candidate
    assert expected.level == 3 and expected.title == "設定筆記"
    assert publisher.article(page(raw), URL).candidate == expected
    for conflict in (
        raw.replace("article-header", "site-header"),
        raw.replace(header, header.replace("設定筆記", "其他標題")),
        raw.replace(cover, cover + "<p>另一段正文</p>"),
        raw.replace("</figure>", '<img src="/other.jpg"></figure>'),
        raw.replace("</figure>", "<figcaption>另一張卡</figcaption></figure>"),
        raw.replace("</figure>", '<a href="/another">其他文章</a></figure>'),
        raw.replace("另一篇專題", "設定筆記"),
        raw.replace(graph, db.encode(dict(free, isAccessibleForFree=False))),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(page(conflict), URL)
    for gate in ("<p>訂閱以閱讀全文。</p>", '<input type="password">'):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</header>", gate + "</header>")), URL)


@pytest.mark.parametrize(
    "cover",
    [
        '<div class="featured-image"><img src="/cover.jpg"></div>',
        '<figure><img src="/cover.jpg"><figcaption>Photo by Engineering Team</figcaption></figure>',
        '<figure><img src="/cover.jpg"><figcaption>圖片來源：研究小組</figcaption></figure>',
    ],
)
@pytest.mark.parametrize("code", ["", "<pre>ok init</pre>"])
def test_cover_gap_keeps_short_story_and_schema_in_agreement(cover, code):
    free = {"@type": ["WebPage", "Article"], "name": "設定筆記 - 日報", "url": URL, "isAccessibleForFree": True}
    paid = {"@type": "Article", "headline": "另一篇專題", "isAccessibleForFree": False}
    graph = db.encode({"@graph": [free, paid]})
    raw = (
        '<html><head><title>設定筆記 - 日報</title><meta property="og:site_name" content="日報">'
        '<script type="application/ld+json">' + graph + '</script></head><body><main>'
        '<header class="article-header"><h1>設定筆記</h1></header>'
        f"{cover}<article><p>{NOTE_A}</p>{code}<p>{NOTE_B}</p></article></main></body></html>"
    )
    expected = publisher.article(page(raw.replace(cover, "")), URL).candidate
    assert expected.level == 3 and expected.title == "設定筆記"
    assert publisher.article(page(raw), URL).candidate == expected
    for conflict in (
        raw.replace("article-header", "site-header"),
        raw.replace(graph, db.encode(dict(free, isAccessibleForFree=False))),
        raw.replace(cover, cover + "<p>另一篇文章</p>"),
        raw.replace(cover, cover.replace("<img", '<input type="password"><img')),
        raw.replace(cover, cover.replace("<img", '<a href="/other">Other</a><img')),
        raw.replace(cover, '<figure><img src="/a"><figcaption>Photo by Alice. Sign in to read.</figcaption></figure>'),
        raw.replace(cover, '<figure><img src="/a"><figcaption>圖片來源：登入後閱讀全文</figcaption></figure>'),
        raw.replace(cover, '<figure><img src="/a"><figcaption>Photo by A</figcaption><figcaption>B</figcaption></figure>'),
    ):
        with pytest.raises(Failure, match="restricted|wall"):
            publisher.article(page(conflict), URL)


@pytest.mark.parametrize("caption", ["請先登入後閱讀全文。", "Photo by Alice. Sign in to read more.", "圖片來源：請先登入"])
def test_cover_gap_never_discards_visible_reading_gate(caption):
    header = '<header class="article-header"><h1>研究報告</h1></header>'
    cover = f'<figure><img src="/a.jpg"><figcaption>{caption}</figcaption></figure>'
    raw = ARTICLE.replace("<article><h1>海拔與降雨</h1>", f"{header}{cover}<article>")
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw), URL)


@pytest.mark.parametrize("name", ["海拔與降雨 - 日報", "日報｜海拔與降雨"])
def test_yoast_page_name_requires_verified_site_and_same_story(name):
    free = {
        "@type": ["WebPage", "Article"], "name": name, "url": URL, "@id": URL + "#webpage", "isAccessibleForFree": True,
    }
    paid = {"@type": "Article", "headline": "會員專題", "isAccessibleForFree": False}

    def doc(node, other=paid, site="日報"):
        graph = db.encode({"@graph": [node, other]})
        meta = f'<meta property="og:site_name" content="{site}"><script type="application/ld+json">{graph}</script>'
        return page(ARTICLE.replace("研究報告", name).replace("</head>", meta + "</head>"))

    assert publisher.article(doc(free), URL).candidate.level == 3
    for blocked in (
        doc(free, site=""),
        doc(free, site="錯誤站名"),
        doc(dict(free, name="日報")),
        doc(dict(free, headline="另一篇")),
        doc(dict(free, url="/other")),
        doc(dict(free, **{"@id": "/other"})),
        doc(dict(free, **{"@type": "WebPage"})),
        doc(dict(free, isAccessibleForFree=False)),
        doc(dict(free, hasPart={"isAccessibleForFree": False})),
        doc(free, dict(paid, headline="海拔與降雨")),
        doc(free, dict(paid, headline="海拔與降雨 | 日報")),
    ):
        with pytest.raises(Failure, match="restricted"):
            publisher.article(blocked, URL)


@pytest.mark.parametrize(
    "headline",
    [
        "Login - Debugging JWT expiry in production",
        "Sign up - Building a frictionless SaaS onboarding flow",
        "登入｜提升行動端轉換率的五個表單設計細節",
        "註冊｜電商結帳流程表單驗證實戰",
        "Sign in — Measuring the impact of localized copy",
    ],
)
def test_contextual_headline_is_preserved_but_login_page_stops(headline):
    raw = ARTICLE.replace("海拔與降雨", headline).replace("研究報告", headline + " - Example Blog")
    result = publisher.article(page(raw), URL).candidate
    assert result.title == headline and result.level == 3
    for bad in ("Login", "Sign in | Example Blog", "登入｜會員中心", "Sign in - Read the full article"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(headline, bad)), URL)
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</h1>", '</h1><input type="password">')), URL)


@pytest.mark.parametrize(
    "sentence",
    [
        "Users sign in to view the full report in Grafana and export metrics for planning.",
        "Operators sign in to view the full report on Metabase and export chart data for review.",
        "Login is required to deploy a worker to production environments using the CLI.",
        "Login is required to migrate a database between two isolated staging environments.",
        "You can sign up to access the API playground and see more examples in the interactive sandbox.",
        "在最新改版中，用戶訂閱後可解鎖無廣告體驗與離線下載功能，月費維持不變。",
        "新版本推出之後，使用者登入後可解鎖自動轉檔與跨平台音效調整功能。",
        "在瀏覽器開啟本機管理頁面後，請先登入。",
        "This content is not available on Windows yet because it relies on Linux kernel queues.",
        "Access Denied: 403 Forbidden in Nginx usually happens when directory permissions are missing.",
        "Just a moment to reflect on what our team learned during the migration.",
    ],
)
def test_contextual_prose_needs_independent_evidence_and_checks_every_gate(sentence):
    raw = ARTICLE.replace("</article>", f"<p>{sentence}</p></article>")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and sentence in result.body
    for bad in (
        raw.replace(OTHER, BODY),
        raw.replace(f"<p>{sentence}</p>", f"<button>{sentence}</button>"),
        raw.replace(sentence, sentence + " Sign in to continue reading."),
        raw.replace(sentence, sentence.rstrip(".。") + " and read the rest of this article."),
        raw.replace(sentence, sentence.rstrip(".。") + "，並閱讀全文。"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize("link", [True, False])
@pytest.mark.parametrize(
    "label",
    [
        "Subscribe to read more stories like this.",
        "Subscribe to read our weekly engineering posts.",
        "訂閱以閱讀每週最新技術文章。",
        "Sign in to view comments",
        "登入以收藏此篇文章",
    ],
)
def test_contextual_footer_is_absent_from_the_saved_body(link, label):
    raw = ARTICLE.replace(OTHER, NOTE_B).replace(BODY, NOTE_A)
    prompt = f'<a href="/login">{label}</a>' if link else label
    marked = raw.replace("</article>", f"<p>{prompt}</p></article>")
    result = publisher.article(page(marked), URL).candidate
    assert result.level == 3 and result.body == NOTE_A + "\n" + NOTE_B
    with pytest.raises(Failure, match="wall|insufficient_evidence"):
        publisher.article(page(marked.replace(NOTE_B, NOTE_A)), URL)
    for gate in (" Sign in to read the rest.", " 登入後閱讀全文。"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(marked.replace(label, label + gate)), URL)


def test_contextual_steps_preserve_unlisted_setup_actions():
    steps = (
        "<ol><li>Open the API console in your browser.</li><li>Please sign in to continue.</li>"
        "<li>Click Generate and copy the resulting command into your terminal.</li></ol>"
    )
    raw = ARTICLE.replace("</article>", steps + "</article>")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and "Please sign in" in result.body
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("Click Generate", "Read the rest")), URL)


@pytest.mark.parametrize("first,second", [(NOTE_A, NOTE_B), (BODY, OTHER)])
def test_structural_story_ignores_only_verified_secondary_regions(first, second):
    story = f"<article><h1>Storage</h1><p>{first}</p><p>{second}</p></article>"
    bio = f'<section class="author-bio"><h2>Author</h2><p>Alice {BODY}</p><p>Bob {OTHER}</p></section>'
    rail = (
        '<section class="related"><h2>Related</h2><article><span class="reading-time">5 min read</span>'
        f'<h3><a href="/other">Other</a></h3><p>Extra {BODY}</p><p>{OTHER}</p></article></section>'
    )
    raw = f"<html><body><main>{story}{bio}{rail}</main></body></html>"
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and result.title == "Storage"
    assert first in result.body and second in result.body and "Alice" not in result.body and "Extra" not in result.body
    for bad in (
        raw.replace("author-bio", "second-story"),
        raw.replace("<h2>Author</h2>", "<h1>Second</h1>"),
        raw.replace("/other", "#local"),
        raw.replace("5 min read", "Login required"),
        raw.replace("5 min read", BODY),
        raw.replace("Alice", "Sign in to read the rest."),
        raw.replace("Extra", "Subscription required."),
    ):
        with pytest.raises(Failure, match="multiple_articles|wall"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize("code", ["", "<pre>def load():\n    ...</pre>"])
def test_structural_caption_and_terminal_code_keep_title_and_body(code):
    header = '<header class="article-header"><h1>短文測試</h1></header>'
    caption = "Overview of the asynchronous pipeline."
    cover = f'<figure><img src="/cover"><figcaption>{caption}</figcaption></figure>'
    story = f"<article><p>{NOTE_A}</p><p>{NOTE_B}</p>{code}</article>"
    raw = f"<html><head><title>短文測試 - 日報</title></head><body><main>{header}{cover}{story}</main></body></html>"
    result = publisher.article(page(raw), URL).candidate
    assert result.title == "短文測試" and result.level == 3 and caption not in result.body
    if code:
        assert result.body.endswith("def load():\n    ...")
    for text in ("Sign in to read this article.", "登入後閱讀全文。"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(caption, text)), URL)
    assert publisher.article(page(raw.replace(NOTE_B, NOTE_B[:-1] + "...")), URL).candidate.level < 3


def test_structural_code_cannot_complete_cut_prose():
    raw = ARTICLE.replace("</article>", "<pre><code>return ...</code></pre></article>")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and result.body.endswith("return ...")
    for tail in ("Read more", "繼續閱讀", "..."):
        preview = raw.replace(OTHER, OTHER[:-1] + tail)
        assert publisher.article(page(preview), URL).candidate.level < 3


def test_structural_tables_require_data_and_preserve_references():
    table = '<table><tr><th>Code</th><th>Spec</th></tr><tr><td>301</td><td><a href="/spec">RFC 9110</a></td></tr></table>'
    raw = ARTICLE.replace(OTHER, NOTE_B).replace(BODY, NOTE_A).replace("</article>", table + "</article>")
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and "301 | RFC 9110" in result.body
    for bad in (raw.replace("RFC 9110", "Read more"), raw.replace("RFC 9110", "…"), raw.replace(NOTE_B, "略。")):
        assert publisher.article(page(bad), URL).candidate.level < 3
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("RFC 9110", "Login required")), URL)


@pytest.mark.parametrize("split", ["</div><div>", "<br><br>"])
def test_structural_legacy_paragraphs_toc_headings_and_definitions(split):
    tag = "div" if split.startswith("</div>") else "p"
    blocks = (
        '<div class="toc"><a href="#test">Jump to test</a><a href="#detail">Jump to detail</a></div>'
        f"<{tag}>{NOTE_A}{split}{NOTE_B}</{tag}><h4 id='test'>Mode</h4>"
        "<dl><dt>PASSIVE</dt><dd>Checkpoint available frames.</dd></dl><pre>run()</pre>"
    )
    raw = f"<html><body><article><h1>Log</h1>{blocks}</article></body></html>"
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3
    assert result.body.splitlines() == [NOTE_A, NOTE_B, "Mode", "PASSIVE", "Checkpoint available frames.", "run()"]
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("Jump to test", "Sign in to read this article.")), URL)


def test_structural_hidden_modal_respects_overrides():
    modal = '<div class="modal" style="visibility: hidden"><form><input type="password">Sign in to continue</form></div>'
    raw = ARTICLE.replace("<article>", modal + "<article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (
        raw.replace("<form>", '<form style="visibility: visible">'),
        raw.replace("hidden", "hidden;visibility:visible"),
        raw.replace("hidden", "visible!important;visibility:hidden"),
        raw.replace("modal", "modal show"),
        raw.replace("Sign in to continue", "Sign in to read the rest of this article."),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)


def test_contextual_description_cannot_authorize_page_or_cancel_second_declaration():
    description = "Access Denied: 403 Forbidden in Nginx usually happens when permissions are misconfigured."
    raw = ARTICLE.replace("</head>", f'<meta name="description" content="{description}"></head>')
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (
        raw.replace(OTHER, BODY),
        raw.replace("</head>", '<meta property="og:description" content="Subscribe to read the article."></head>'),
        raw.replace("</article>", "<div class='paywall'>Access required</div></article>"),
    ):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize("kind", ["atom", "rss"])
def test_contextual_invitation_in_feed_cannot_supply_or_erase_full_content(kind):
    label = "Subscribe to read more stories like this."
    description = f"<summary>{label}</summary>" if kind == "atom" else f"<description>{label}</description>"
    story = xhtml(BODY) if kind == "atom" else BODY
    feed = issue_page(kind, ("one", URL, story))
    end = b"</entry>" if kind == "atom" else b"</item>"
    data = feed.data.replace(end, description.encode() + end)
    selected = URL + "/feed#one"
    result = publisher.feed(Page(200, feed.mime, data), selected).candidate
    assert result.level == 3 and BODY == result.body
    blocked = data.replace(label.encode(), (label + " Sign in to read the article.").encode())
    with pytest.raises(Failure, match="wall"):
        publisher.feed(Page(200, feed.mime, blocked), selected)


def test_structural_site_only_title_needs_declared_site_and_marked_header():
    head = '<title>Daily</title><meta property="og:site_name" content="Daily">'
    cover = '<figure><img src="/graph"><figcaption>Sampling plan across the region.</figcaption></figure>'
    header = '<header class="article-header"><h1>Survey results</h1></header>'
    raw = f"<html><head>{head}</head><body><main>{header}{cover}<article><p>{NOTE_A}</p><p>{NOTE_B}</p></article></main></body></html>"
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and result.title == "Survey results"
    for bad in (raw.replace("article-header", "site-header"), raw.replace("<title>Daily", "<title>Other")):
        try:
            fallback = publisher.article(page(bad), URL).candidate
        except Failure as exc:
            assert exc.code == "insufficient_evidence"
        else:
            assert fallback.level < 3 and fallback.title != "Survey results"


def test_contextual_restriction_after_long_feature_description():
    feature = "團隊可在控制台登入後解鎖進階功能" + "並管理遠端工作區和所有協作工具" * 5
    for gate in ("，並閱讀全文。", " and read the rest of this story."):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(ARTICLE.replace("</article>", f"<p>{feature}{gate}</p></article>")), URL)


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize("label", [
    "Subscribe to read our weekly engineering posts.",
    "Access Denied: 403 Forbidden in Nginx usually happens when permissions are misconfigured.",
])
def test_contextual_feed_html_checks_all_blocks_and_never_opens_a_link(kind, label):
    tag = 'summary type="html"' if kind == "atom" else "description"
    summary = f"<{tag}><![CDATA[<p>{label}</p>]]></{tag.split()[0]}>"
    story = xhtml(BODY) if kind == "atom" else BODY
    feed = issue_page(kind, ("one", URL, story))
    end = b"</entry>" if kind == "atom" else b"</item>"
    data = feed.data.replace(end, summary.encode() + end)
    selected = URL + "/feed#one"
    result = publisher.feed(Page(200, feed.mime, data), selected)
    assert result.candidate.level == 3 and result.candidate.body == BODY
    for bad in (
        data.replace(b"</p>]]>", b"</p><p>Sign in to read this article.</p>]]>"),
        data.replace(b"<p>", b"<p>Login required.</p><p>", 1),
        data.replace(BODY.encode(), b"Preview..."),
    ):
        client = Stub(Page(200, feed.mime, bad))
        with pytest.raises(Failure, match="wall"):
            routes.acquire(client, selected, {})
        assert client.calls == [URL + "/feed"]
    excerpt = parse.feed(Page(200, feed.mime, data), URL + "/feed", URL, "excerpt")
    assert excerpt.title == "研究報告" and excerpt.level == 1 and not excerpt.body


@pytest.mark.parametrize("intro,gate", [
    ("在瀏覽器開啟本機管理頁面後，請先登入", " and read the full article."),
    ("Users sign in to view the dashboard", "，並閱讀全文。"),
    ("在瀏覽器開啟本機管理頁面後，請先登入", "，並閱讀全文。"),
    ("Users sign in to view the dashboard", " and read the full article."),
])
def test_contextual_gate_outside_object_window(intro, gate):
    text = intro + ", " + "with additional details about the new interface " * 4 + gate
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(ARTICLE.replace("</article>", f"<p>{text}</p></article>")), URL)


def test_structural_capture_keeps_original_prose_without_invites_or_biography(vm):
    folder, scope = vm
    title = "Login - Debugging JWT expiry in production"
    step = "在瀏覽器開啟本機管理頁面後，請先登入。"
    code = "def collect():\n    ..."
    raw = (
        f"<html><head><title>{title}</title></head><body><main><article><h1>{title}</h1>"
        f"<p>{BODY}</p><p>{step}</p><p>{OTHER}</p><pre>{code}</pre>"
        '<p><a href="/join">Subscribe to read more stories like this.</a></p></article>'
        f'<section class="author-bio"><p>About the author {BODY}</p><p>More work {OTHER}</p></section>'
        "</main></body></html>"
    )
    item = save(folder)
    result = publisher.article(page(raw), URL)
    assert capture.finish(folder, scope, capture.claim(folder, scope), result) == "pending"
    assert capture.drain(folder, scope) == 1
    saved = command(folder, "detail", item)
    assert saved["title"] == title and saved["evidence_level"] == "L3"
    assert saved["content"] == "\n".join([BODY, step, OTHER, code])
    assert saved["summary"] and all(line in BODY + step + OTHER for line in saved["summary"].splitlines())


def test_contextual_paragraphs_cannot_supply_evidence_for_one_another():
    first = "<span>Login</span><span>is required to migrate a database between two isolated staging environments.</span>"
    second = "<span>Access</span><span>Denied: 403 Forbidden usually happens when permissions are misconfigured.</span>"
    raw = ARTICLE.replace(f"<p>{OTHER}</p>", f"<p>{first}</p><p>{second}</p>")
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw), URL)


@pytest.mark.parametrize("gate", [
    "<p>Become a member to keep reading this story and support independent journalism.</p>",
    "<p>Upgrade to paid to read the full post and unlock the complete archive.</p>",
    "<p>This post is for paid subscribers only.</p>",
    "<p>Create a free account to continue reading.</p>",
    "<p>加入會員即可閱讀全文，解鎖完整深度專題。</p>",
    "<p>成為付費會員以解鎖全文。</p>",
    "<p>本篇文章為付費限定內容。</p>",
    '<div class="paywall-cta"><p>This post is for paid subscribers</p><button>Upgrade to paid</button></div>',
    '<div class="meteredContent">Become a member to get the full story on this site.</div>',
    '<div class="locked-banner">加入付費會員即可解鎖完整內容</div>',
    "<div><b>Become a</b> <span>member</span> to unlock this article</div>",
    "<section><p>To continue reading</p><button>Create an account</button></section>",
    "<section><h2>Keep reading</h2>\n    <button>Become a member</button></section>",
    "<button aria-label='Upgrade to paid'></button>",
    "<p>本篇僅限<span>付費</span>會員閱讀</p>",
    "<p>Members-only story</p>",
    "<p>Only subscribers can read the rest of this post.</p>",
    "<button>Upgrade to paid</button>",
    "<div class='metered-content'><a href='/join'>Join now</a></div>",
])
def test_soft_wall_overrides_complete_looking_prose(gate):
    for end in ("</article>", "</body>"):
        raw = ARTICLE.replace(end, gate + end)
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw), URL)


NESTED_GATE = '<h3>Want to keep reading?</h3><div class="actions"><a href="/join">Become a member</a></div>'


@pytest.mark.parametrize("gate", [
    "<p>This story is for members only.</p>",
    f'<div class="gate-card">{NESTED_GATE}</div>',
    '<aside class="member-gate"><form action="/login"><input type=password></form></aside>',
])
def test_soft_wall_never_reaches_summary(vm, gate):
    folder, scope = vm
    item = save(folder)
    raw = ARTICLE.replace("</article>", gate + "</article>")
    status = capture.process(folder, scope, capture.claim(folder, scope),
                             fetch=lambda *_a, **_kw: publisher.article(page(raw), URL))
    detail = command(folder, "detail", item)
    assert status == "stopped" and detail["evidence_level"] == "L0"
    assert not detail["content"] and not detail["summary"] and not capture.claim(folder, scope)
    assert not command(folder, "muse-pending")["items"]


@pytest.mark.parametrize("gate", [
    "<h3>You've reached your limit of free articles this month.</h3><a href='/plans'>Subscribe now</a>",
    "<p>You have reached your monthly article limit.</p>",
    "<p>Start your 14-day free trial to read the full story.</p>",
    "<p>Subscribe for $5/month to read the rest of this article.</p>",
    NESTED_GATE,
    '<h3>Want to keep reading?</h3><div><button>Become a member</button><a href="/login">Sign in</a></div>',
    '<h3>Want to keep reading?</h3><div><a href="/join">Become a member</a><a href="/login">Sign in</a></div>',
    '<h3>Want to keep reading?</h3><button>Subscribe</button>',
    '<aside><form><input type="password">Sign in to leave a comment and read the full story.</form></aside>',
    '<p>To continue reading.</p><div><span><button aria-label="Become a member"></button></span></div>',
    "<p>You've reached the end of the free preview.</p><a href='/plans'>Upgrade your plan</a>",
    "<p>This story is locked. Unlock unlimited access with a digital subscription.</p>",
    "<p>您本月的免費閱讀額度已用完，立即訂閱享有全站無限瀏覽。</p>",
    "<p>免費試閱到此結束。</p><p>立即加入全閱讀，或單篇購買 NT$49 解鎖完整報導。</p>",
    "<p>單篇購買 NT$49 解鎖完整報導。</p>",
    "<p>付費解鎖剩餘 70% 內容，掌握完整數據圖表。</p>",
    '<aside><p>免費試閱到此為止，請輸入帳號密碼登入。</p><form action="/login"><input type=password></form></aside>',
    '<footer><form action="/login"><input type=password><button>Sign in to read the rest</button></form></footer>',
    '<aside><form action="/login"><input type=password></form></aside>',
    '<aside><div class="paywall"><button>Join</button></div></aside>',
    '<div class="comments"><div class="member-gate"><form><input type=password></form></div></div>',
    '<footer><button aria-label="Sign in to read the full article">Continue</button></footer>',
    '<p>「本篇內容僅供付費會員閱讀」</p>',
    '<p><code>This article is for subscribers only</code></p>',
])
def test_meter_or_reading_prompt_blocks_inside_and_beside_story(gate):
    for end in ("</article>", "</body>"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(ARTICLE.replace(end, f"<div>{gate}</div>{end}")), URL)


@pytest.mark.parametrize("extra", [
    '<header class="site-header"><button aria-label="Upgrade to paid">Upgrade</button></header>',
    '<div class="site-header"><button>Upgrade to paid</button></div>',
    '<aside><div class="comments"><p>This article is for subscribers only</p></div></aside>',
    '<aside><form><input type="password">Sign in to leave a comment.</form></aside>',
    '<footer><p>Receive the weekly newsletter.</p><button>Subscribe</button></footer>',
    '<aside class="sidebar"><p>Upgrade to paid</p></aside>',
    '<footer><p>歡迎加入付費會員即可閱讀完整專題與所有會員專屬報導。</p></footer>',
    '<div class="comments"><p>This article is for subscribers only</p></div>',
    '<section id="discussion"><h2>Discussion</h2><article class="comment"><h3>Alice</h3>'
    '<p>This article is for subscribers only</p></article></section>',
    '<div class="related-posts"><a href="/other">Members-only story</a></div>',
])
def test_global_offers_are_not_story_evidence(extra):
    raw = ARTICLE.replace("</body>", extra + "</body>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace("</article>", NESTED_GATE + "</article>")), URL)


@pytest.mark.parametrize("text", [
    "許多媒體會在段落下方標示「本篇內容僅供付費會員閱讀」來引導讀者轉化。",
    'The banner says "This article is for subscribers only" in this example.',
    'The parser checks <code>This article is for subscribers only</code> or <code>Upgrade to paid</code> in banners.',
    'In the hosted tier, teams can create a free account to view the full report for up to 100k monthly events, '
    'or upgrade to a paid plan to access the entire report history.',
    "If you enjoy our free public research, become a member to support our team and keep reading open-access analysis.",
])
def test_editorial_mentions_do_not_hide_other_restrictions(text):
    raw = ARTICLE.replace("</article>", f"<p>{text}</p></article>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    for suffix in (" This story is locked.", " 付費解鎖剩餘內容。", "<button>Upgrade to paid</button>"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(text, text + suffix)), URL)


@pytest.mark.parametrize("code", ["", "<pre>PRAGMA journal_mode=WAL;</pre>"])
def test_short_note_byline_is_not_prose_or_a_continuation(code):
    byline = '<div class="post-meta">作者：<a href="/authors/ada">Ada</a> · <a href="/tags/db">#db</a></div>'
    raw = f"<html><article><h1>日誌設定</h1>{byline}<p>{NOTE_A}</p>{code}<p>{NOTE_B}</p></article></html>"
    candidate = publisher.article(page(raw), URL).candidate
    assert candidate.level == 3 and "Ada" not in candidate.body
    assert ("PRAGMA" in candidate.body) == bool(code)
    for bad in (raw.replace(NOTE_B, "未完……"), raw.replace("#db", "Continue reading")):
        assert publisher.article(page(bad), URL).candidate.level < 3


def test_ssr_requires_a_closed_script_after_a_closed_story():
    raw = "<!doctype html>" + ARTICLE.replace("</body></html>", "<script>self.__next_f=self.__next_f||[];</script>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    for bad in (raw[:-1], raw + "<section>", raw.replace("</article>", ""), raw.replace("</script>", "</script>teaser")):
        assert publisher.article(page(bad), URL).candidate.level < 3
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw + NESTED_GATE), URL)


@pytest.mark.parametrize("text", [
    "This article explains how to create a free account for the staging environment.",
    "Only members can change deployment settings and invite a new operator.",
    "Create a free account to save your settings. You can read the full article anonymously.",
    "You do not need to become a member to read the full story.",
    "本站讀者無須加入會員即可閱讀全文。",
])
def test_soft_wall_requires_a_reader_facing_condition(text):
    raw = ARTICLE.replace("</article>", f"<p>{text}</p></article>")
    assert publisher.article(page(raw), URL).candidate.level == 3
    with pytest.raises(Failure, match="wall"):
        publisher.article(page(raw.replace(text, text + " Upgrade to paid to continue reading.")), URL)


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_soft_wall_selected_feed_checks_late_restriction_before_link(kind):
    html = f"<p>{BODY}</p><pre>Access Denied.</pre><p>{OTHER}</p>"
    value = html if kind == "rss" else f'<content type="html"><![CDATA[{html}]]></content>'
    feed = issue_page(kind, ("one", URL, value))
    source = URL + "/feed"
    assert publisher.feed(feed, source + "#one").candidate.level == 3
    selected = parse.feed(feed, source, URL, "excerpt")
    assert selected.level == 2 and selected.body == BODY + " " + OTHER
    blocked = feed.data.replace(b"]]>", b"<p>This post is for paid subscribers only.</p>]]>")
    client = Stub(Page(200, feed.mime, blocked))
    with pytest.raises(Failure, match="wall"):
        routes.acquire(client, source + "#one", {})
    assert client.calls == [source]


@pytest.mark.parametrize("headline", [
    "登入 – OAuth 2.0 實作筆記", "登入 | 現代網站的身份驗證與密碼安全", "註冊 - 系統會員管理機制設計",
    "Login - Go HTTP Middleware", "Sign in - Password Management Best Practices",
])
def test_public_technical_headings(headline):
    raw = ARTICLE.replace("海拔與降雨", headline).replace("研究報告", headline)
    result = publisher.article(page(raw), URL).candidate
    assert result.level == 3 and result.title == headline
    for label in ("Sign in - Your Password Here", "Login - Member Account Portal", "登入｜會員帳號密碼", "登入｜會員中心"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(headline, label)), URL)


@pytest.mark.parametrize("sentence", [
    "Enable JavaScript to see how hydration behaves without server-side rendering in this benchmark.",
    "Unusual traffic from your Kubernetes cluster can trigger upstream rate limits and circuit breakers.",
    "CAPTCHA verification is increasingly bypassed by multimodal LLMs in automated benchmarks.",
    "Access Denied! That was the first error we hit during our AWS migration last quarter.",
    "In our tutorial app, users sign in to read a post or edit their profile settings.",
    "Users must sign in to view the rest of the dashboard settings after switching workspaces.",
    "Login is required to use the CLI.",
    "在教學範例中，我們設定使用者登入後才能查看文章內容，藉此示範權限中介層的運作方式。",
    "免費版已包含基礎編輯器，這個 App 需要登入後才能解鎖進階排版。",
    "新版監控介面大幅降低查詢延遲，登入後可查看更多統計圖表。",
    "開啟終端機並執行 gh auth login，請先登入。",
    "在開始設定之前，請先登入。",
])
def test_public_technical_scope(sentence):
    raw = ARTICLE.replace("</article>", f"<p>{sentence}</p></article>")
    story = publisher.article(page(raw), URL).candidate
    assert story.level == 3 and sentence in story.body
    for bad in (f"<button>{sentence}</button>", f"<p>{sentence} This post is for paid subscribers.</p>",
                f"<p>{sentence} 登入後才能閱讀全文。</p>"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace(f"<p>{sentence}</p>", bad)), URL)


@pytest.mark.parametrize("extra", [
    '<section class="recommended"><article class="post-card"><h3><a href="/s3">Access Denied: Debugging AWS S3'
    '</a></h3><p>Bucket policies.</p><button type="button">Bookmark</button></article></section>',
    '<section class="author-bio"><h2>About Alice</h2><p>About the author</p><button>Follow</button></section>',
    f'<div class="sponsor-box"><p>Our sponsors {BODY}</p><p>Donations {OTHER}</p></div>',
])
def test_public_auxiliary_regions_do_not_contribute_text(extra):
    raw = ARTICLE.replace("<body>", "<body><main>").replace("</body>", extra + "</main></body>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gate in ("<button>Subscribe to read the article</button>", '<input type="password">',
                 "<p>Become a member to keep reading</p>"):
        index = extra.index("</p>")
        with pytest.raises(Failure, match="wall|multiple_articles"):
            publisher.article(page(raw.replace(extra, extra[:index] + gate + extra[index:])), URL)


def test_public_project_heading_does_not_override_identity():
    project = '<div class="repo-header"><h1>acme / widgets</h1></div>'
    raw = ARTICLE.replace("<body>", "<body><main>" + project).replace("</body>", "</main></body>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    with pytest.raises(Failure, match="identity_mismatch"):
        publisher.article(page(raw.replace("</head>", f'<link rel="canonical" href="{URL}"></head>')),
                          "https://github.com/acme/widgets")
    with pytest.raises(Failure, match="multiple_articles"):
        publisher.article(page(raw.replace(project, "<h1>Another article</h1>")), URL)


@pytest.mark.parametrize("widget", [
    "<form><p>訂閱以接收每週技術新知</p><input type='email'><button>訂閱</button></form>",
    "<form><p>Subscribe to access our free developer guides and templates.</p>"
    "<input type='email'><button>Subscribe</button></form>",
    "<button>Sign in to view your bookmarks</button>", "<button>登入後拍手支持作者</button>",
])
def test_public_controls_have_non_reading_targets(widget):
    raw = ARTICLE.replace("</article>", widget + "</article>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for gate in (" and read the full article", "，並閱讀全文"):
        with pytest.raises(Failure, match="wall"):
            publisher.article(page(raw.replace("</button>", gate + "</button>")), URL)


@pytest.mark.parametrize("image", [
    '<img src="/photo.jpg"><figcaption>Photo by <a href="/alice">Alice</a> on Unsplash</figcaption>',
    '<a href="/photo.jpg"><img src="/photo.jpg"></a>',
])
def test_public_linked_cover_preserves_short_note(image):
    raw = ARTICLE.replace(BODY, NOTE_A, 1).replace(OTHER, NOTE_B).replace(
        "<article><h1>海拔與降雨</h1>", f'<header class="article-header"><h1>研究報告</h1></header>'
        f"<figure>{image}</figure><article>")
    story = publisher.article(page(raw), URL).candidate
    assert story.level == 3 and story.body == NOTE_A + "\n" + NOTE_B
    bad = raw.replace("<a ", '<a role="button" ')
    assert publisher.article(page(bad), URL).candidate.level < 3


@pytest.mark.parametrize("description", ["", "A guide to designing distributed control systems and queues."])
def test_public_spa_without_browser_keeps_only_valid_static_result(description):
    raw = f'<html><head><title>Static title</title><meta name="description" content="{description}"></head>' \
          '<body><div id="root"></div><script>load()</script></body></html>'

    def render(*args, **kwargs):
        raise Failure("browser_unavailable")

    result = routes.acquire(Stub(page(raw)), URL, {}, render=render)
    assert result.candidate.level == (2 if description else 1)
    assert result.candidate.title == "Static title" and result.candidate.body == description
    with pytest.raises(Failure, match="browser_unavailable"):
        routes.acquire(Stub(page(raw.replace("Static title", "").replace(description, ""))), URL, {}, render=render)
    with pytest.raises(Failure, match="wall"):
        routes.acquire(Stub(page(raw)), URL, {}, render=lambda *a, **kw: (page("<title>Login</title>"), b""))


def test_public_blog_index_is_not_an_article_declaration():
    canonical = f'<link rel="canonical" href="{URL}">'
    og = '<meta property="og:url" content="/blog/"><meta property="og:description" content="Wrong page">'
    raw = ARTICLE.replace("</head>", canonical + og + "</head>")
    assert publisher.article(page(raw), URL).candidate == publisher.article(page(), URL).candidate
    for bad in (raw.replace(canonical, ""), raw.replace("/blog/", "/blog/other"),
                raw.replace("/blog/", "https://other.example/blog/"), raw.replace("/blog/", "/blog/?id=23")):
        with pytest.raises(Failure, match="identity_mismatch"):
            publisher.article(page(bad), URL)


@pytest.mark.parametrize("query", ["ref=rss", "ref=hackernews", "source=newsletter", "hl=zh-tw", "gclid=CjwKCAiA1234"])
def test_public_share_and_declaration_are_directional(query):
    from integrated.vm import public_share_url

    base = URL + "?id=42"
    incoming = base + "&" + query
    assert parse.matches_metadata(base, incoming)
    assert not parse.matches_metadata(URL, incoming)
    assert not parse.matches_metadata(base.replace("42", "43"), incoming)
    assert not routes.www_redirect(incoming, "https://www.paper.example/news/other?id=42", status=302)
    link = URL + "?" + query
    assert public_share_url(link)
    assert not public_share_url(link + "&" + query)
    assert not public_share_url(link + "%26extra")
    if not query.startswith("gclid"):
        assert not parse.matches_metadata(incoming, base)
        assert not routes.same_article(incoming, base)
        assert not parse.matches_metadata(base, incoming + "&" + query)


@pytest.mark.parametrize("suffix", ["ref=dailydev", "ref=tech-newsletter", "_bhlid=abc123def456"])
def test_html_newsletter_metadata_still_requires_the_original_post(suffix):
    url = "https://paper.example/2026/12/memory-safety.html"
    assert parse.matches_metadata(url, url + "?" + suffix)
    for bad in (suffix + "&" + suffix, suffix + "%26extra", suffix + "&id=33"):
        assert not parse.matches_metadata(url, url + "?" + bad)
    assert not parse.matches_metadata(url, url.removesuffix(".html") + "?" + suffix)
    assert not parse.matches_metadata(url + "?" + suffix, url)


@pytest.mark.parametrize("path", ["/tech/rust/memory-safety/", "/2026/12/memory-safety.html"])
def test_wordpress_nested_categories_and_html_require_permanent_same_site_move(path):
    site = "https://paper.example"
    post = site + "/?p=42"
    for code in (301, 308):
        assert routes.wordpress_redirect(post, site + path, code)
        for bad in ("/tech/category/post", "/tech/login/post", "/tech/%2F/post", "/tech/rust/login.html",
                    "/tech/rust/intro.pdf", "/tech/rust/topic/other", "/tech/rust/../", "/2026/13/post.html"):
            assert not routes.wordpress_redirect(post, site + bad, code)
    assert not routes.wordpress_redirect(post, site + path, 302)
    assert not routes.wordpress_redirect(post, "https://other.example" + path, 301)


def test_public_readme_share_is_repository_scoped():
    from integrated.vm import public_share_url

    link = "https://github.com/psf/requests?tab=readme-ov-file"
    assert public_share_url(link) and public_share_url(URL + "?ref=dailydev")
    for bad in (link.replace("github.com", "github.com.example"), link.replace("requests", "requests/issues"),
                link.replace("requests", ".."), link + "&tab=readme-ov-file", link + "&next=other", link + "-other"):
        assert not public_share_url(bad)


def test_public_language_and_version_are_bounded():
    assert not parse.matches_metadata(URL + "?hl=en", URL + "?hl=zh-tw")
    assert not parse.matches_metadata(URL, URL + "?hl=zh%26id=23")
    for slug in ("python-3.14-release", "runtime-1.2.3", "python-3%2E14"):
        link = "https://paper.example/2026/12/31/" + slug
        assert parse.matches_metadata(link, link + "?ref=acme-newsletter")
    for slug in ("a..b", "article.pdf", "python-3.%2e14", "a%2fb"):
        link = "https://paper.example/2026/12/31/" + slug
        assert not parse.matches_metadata(link, link + "?ref=acme-newsletter")


@pytest.mark.parametrize(
    "link,host",
    [
        ("https://facebook.com/page/posts/123", "www.facebook.com"),
        ("https://instagram.com/p/Ab12", "www.instagram.com"),
        ("https://youtu.be/abcdefghijk", "www.youtube.com"),
        ("https://threads.net/@anna/post/Ab12", "www.threads.com"),
    ],
)
def test_public_paste_checks_policy_before_preview(vm, transport, link, host):
    folder, scope = vm
    responses, calls = transport
    policy = f"https://{host}/robots.txt"
    responses[policy] = Page(200, "text/plain", b"User-agent: *\nDisallow: /")
    obj = routes.target(link)
    if obj.platform != "youtube":
        api, _ = routes.embeds.meta_urls(routes.preview.endpoint(link, obj), obj)
        responses[api] = Failure("forbidden", 403)
    item = save(folder, link)
    assert capture.drain(folder, scope) == 1
    card = command(folder, "detail", item)
    if obj.platform == "youtube":
        assert card["capture"]["reason"] == "robots" and "站方禁止自動讀取" in card["capture"]["message"]
    else:
        assert card["capture"]["reason"] == "forbidden" and routes.preview.endpoint(link, obj) not in calls
    assert card["evidence_level"] == "L0" and not card["summary"] and not card["cover"] and calls == list(responses)
    assert command(folder, "save", raw=link.encode())["replayed"]
    assert capture.drain(folder, scope) == 0


def test_public_paste_grant_can_resume_but_never_falls_back_on_revoke(vm, transport):
    folder, scope = vm
    responses, calls = transport
    responses[routes.preview.endpoint(POST, routes.target(POST))] = Failure("forbidden", 403)
    item = save(folder, POST)
    assert capture.drain(folder, scope) == 1
    assert command(folder, "detail", item)["capture"]["reason"] == "forbidden"
    path = folder / ("capture-" + db.digest(item.encode()) + ".json")
    grant = dict(
        allow=True, expires_ms=db.now() + 60000, item=item, url_sha256=db.digest(POST.encode()),
        destination=command(folder, "status")["sync_generation"],
        official=dict(data=dict(id="20", text=BODY, author_id="1"),
                      includes=dict(users=[dict(id="1", username="example", protected=False)])),
    )
    db.write_private(path, db.encode(grant).encode())
    assert command(folder, "detail", item)["capture"]["state"] == "pending"
    with capture.writable(folder, scope) as host:
        host.authority.execute("DELETE FROM capture_sites")
    assert capture.drain(folder, scope) == 2
    assert command(folder, "detail", item)["local_summary"]
    path.unlink()
    revoked = command(folder, "detail", item)
    assert not revoked["content"] and revoked["capture"]["reason"] == "permission_changed"
    assert capture.drain(folder, scope) == 0 and len(calls) == 1


def test_youtube_embed_preserves_thumbnail_and_never_becomes_transcript(vm, transport, tmp_path):
    folder, scope = vm
    responses, calls = transport
    thumb = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"
    endpoint = "https://www.youtube.com/oembed?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dabcdefghijk&format=json"
    responses["https://www.youtube.com/robots.txt"] = Failure("gone", 404)
    payload = dict(type="video", title="A day at the observatory", provider_name="YouTube", thumbnail_url=thumb,
                   html='<iframe src="https://www.youtube.com/embed/abcdefghijk?feature=oembed"></iframe>')
    responses[endpoint] = Page(200, "application/json", db.encode(payload).encode())
    responses["https://i.ytimg.com/robots.txt"] = Failure("gone", 404)
    out = BytesIO()
    Image.effect_noise((480, 360), 60).save(out, "JPEG")
    responses[thumb] = Page(200, "image/jpeg", out.getvalue())
    responses["https://www.youtube.com/watch?v=abcdefghijk"] = Failure("no_store", 200)
    item = save(folder, "https://youtu.be/abcdefghijk?t=10&si=abc#part")
    assert capture.drain(folder, scope) == 1 and calls == list(responses)
    card = command(folder, "detail", item)
    assert card["capture"]["reason"] == "transcript_required" and card["evidence_level"] == "L1"
    assert "未取得完整逐字稿" in card["capture"]["message"]
    assert card["provenance"]["transcript_reason"] == "no_store"
    assert card["title"] == payload["title"] and not card["content"] and not card["summary"]
    assert card["cover"]["kind"] == "oembed" and not command(folder, "muse-pending")["items"]
    backup = tmp_path / "preview.okvm"
    sha = command(folder, "backup", backup)["sha256"]
    other = tmp_path / "other"
    command(other, "restore", backup, "--identity", folder / cli.SCOPE_FILE, "--sha256", sha)
    command(other, "activate", "--sha256", sha)
    assert command(other, "cover", item) == command(folder, "cover", item)
    for bad in ({"thumbnail_url": thumb + "?forward=1"}, {"html": payload["html"].replace("abcdefghijk", "a1234567890")}):
        responses[endpoint] = Page(200, "application/json", db.encode(payload | bad).encode())
        with pytest.raises(Failure, match="identity_mismatch"):
            routes.acquire(routes.Client(), "https://youtu.be/abcdefghijk", {}, public_preview=True)
        assert calls[-1] == endpoint


def test_youtube_public_transcript_must_match_the_preview(vm, transport):
    folder, scope = vm
    responses, calls = transport
    original = "https://youtu.be/abcdefghijk?si=abc&t=10"
    watch = "https://www.youtube.com/watch?v=abcdefghijk"
    title = "A day at the observatory"
    endpoint = routes.preview.endpoint(original, routes.target(original))
    payload = dict(type="video", title=title, provider_name="YouTube",
                   html='<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>')
    responses["https://www.youtube.com/robots.txt"] = Failure("gone", 404)
    responses[endpoint] = Page(200, "application/json", db.encode(payload).encode())
    video = {"@type": "VideoObject", "url": watch, "name": title, "isAccessibleForFree": True, "transcript": BODY}

    def watch_page(**changes):
        data = db.encode(video | changes)
        return page(f'<link rel="canonical" href="{watch}"><script type="application/ld+json">{data}</script>')

    responses[watch] = watch_page()
    item = save(folder, original)
    assert capture.drain(folder, scope) == 2 and calls == list(responses)
    card = command(folder, "detail", item)
    assert card["evidence_level"] == "L3" and card["summary"] and card["content"] == BODY
    assert card["provenance"]["video_id"] == "abcdefghijk" and card["evidence"]["origin"] == "publisher"
    for bad in (
        watch_page(name="Another video"), watch_page(url=watch[:-1] + "z"),
        watch_page(isAccessibleForFree=False), watch_page(transcript=""),
        watch_page(description=BODY), watch_page(transcript=BODY + "..."),
        page("<html><p>A description alone.</p></html>"),
    ):
        responses[watch] = bad
        result = routes.acquire(routes.Client(), original, {}, public_preview=True)
        assert result.candidate.level == 1 and result.candidate.title == title
        assert not result.candidate.body and result.source["transcript_reason"]
    responses["https://www.youtube.com/robots.txt"] = Page(200, "text/plain", b"User-agent: *\nDisallow: /watch")
    result = routes.acquire(routes.Client(), original, {}, public_preview=True)
    assert calls[-1] == endpoint and result.source["transcript_reason"] == "robots"


@pytest.mark.parametrize("suffix", ["&lc=", "&lc=comment", "&v=", "&v=other"])
def test_ambiguous_video_never_sends_the_wrong_object(transport, suffix):
    _, calls = transport
    with pytest.raises(Failure, match="unsupported_object"):
        routes.acquire(routes.Client(), "https://www.youtube.com/watch?v=abcdefghijk" + suffix, {}, public_preview=True)
    assert not calls


def test_focal_embed_identity_and_preview_only(transport):
    responses, calls = transport
    for link, host, html in (
        (POST, "publish.x.com", f'<blockquote class="twitter-tweet"><p>{BODY}</p><a href="{POST}">Date</a></blockquote>'),
        ("https://www.reddit.com/r/demo/comments/abc/topic/", "www.reddit.com",
         '<blockquote class="reddit-embed-bq"><a href="https://www.reddit.com/r/demo/comments/abc/topic/">A public post</a></blockquote>'),
    ):
        responses[f"https://{host}/robots.txt"] = Failure("gone", 404)
        endpoint = routes.preview.endpoint(link, routes.target(link))
        responses[endpoint] = Page(200, "application/json", db.encode(dict(type="rich", html=html)).encode())
        extra = "https://api.fxtwitter.com/2/status/20" if link == POST else routes.embeds.reddit_url(endpoint)
        responses[extra] = Failure("timeout")
        result = routes.acquire(routes.Client(), link, {}, public_preview=True, render=lambda *a, **kw: (None, b""))
        assert result.candidate.level == (2 if link == POST else 1) and calls[-2:] == [endpoint, extra]
        bad = html.replace("/20", "/21").replace("/abc/", "/def/")
        responses[endpoint] = Page(200, "application/json", db.encode(dict(type="rich", html=bad)).encode())
        with pytest.raises(Failure, match="identity_mismatch"):
            routes.acquire(routes.Client(), link, {}, public_preview=True)
        assert calls[-1] == endpoint


def test_public_post_needs_identity_without_media_or_access_gate(transport):
    responses, calls = transport
    link = "https://www.threads.com/@anna/post/Ab12"
    responses["https://www.threads.com/robots.txt"] = Failure("gone", 404)
    node = {"@type": "SocialMediaPosting", "url": link, "author": {"alternateName": "@anna"}, "articleBody": BODY}
    head = f'<link rel="canonical" href="{link}"><meta property="og:title" content="Observation report">'
    for extra, level in (({}, 3), ({"image": "photo"}, 1)):
        responses[link] = page(head + '<script type="application/ld+json">' + db.encode(node | extra) + "</script>")
        result = routes.acquire(routes.Client(), link + "?utm_source=share", {}, public_preview=True,
                                render=lambda *a, **kw: (None, b""))
        assert result.candidate.level == level and calls[-1] == link
    for bad in (head.replace("@anna", "@other"), head + '<input type="password">', head + "<title>Sign in</title>"):
        responses[link] = page(bad)
        with pytest.raises(Failure):
            routes.acquire(routes.Client(), link, {}, public_preview=True)


def embed_json(**fields):
    return Page(200, "application/json", db.encode(fields).encode())


def offline_card(url, html, *, dynamic):
    assert not dynamic and url == "https://preview.invalid/"
    assert b"<article>" in html.data and b"<script" not in html.data and b"<iframe" not in html.data
    return html, b"local-card"


@pytest.mark.parametrize(
    "link,markup,widget",
    [
        (
            "https://www.facebook.com/example/posts/123",
            '<div class="fb-post" data-href="{url}"></div>',
            '<div class="userContentWrapper"><a href="/example/posts/123"><span class="timestampContent"></span></a>'
            '<div data-testid="post_message"><p>Focal post.<span class="text_exposed_hide">wrong</span></p>'
            '<p>More text.</p></div><p>Other answer.</p></div>',
        ),
        (
            "https://www.instagram.com/p/Ab12/",
            '<blockquote class="instagram-media" data-instgrm-permalink="{url}"></blockquote>',
            '<div class="Embed" data-permalink="{url}"><div class="Caption">'
            '<a class="CaptionUsername">user</a><br>Focal post.<br>More text.'
            '<div class="CaptionComments">Another comment.</div></div></div>',
        ),
        (
            "https://www.threads.com/@author/post/Ab12",
            '<blockquote class="text-post-media" data-text-post-permalink="https://www.threads.com/t/Ab12?utm_source=embed"></blockquote>',
            '<div class="Embed"><div class="LinkContainer"><a href="{url}"></a></div>'
            '<div class="BodyTextContainer">Focal post.<br>More text.</div><div>123 replies</div></div>',
        ),
    ],
)
def test_meta_widget_identity_and_scoped_text(transport, link, markup, widget):
    responses, calls = transport
    obj = routes.target(link)
    api, frame = routes.embeds.meta_urls(link, obj)
    responses["https://" + link.split("/")[2] + "/robots.txt"] = page("User-agent: *\nDisallow: /")
    data = dict(provider_name=obj.platform.title(), type="rich", html=markup.format(url=link))
    responses[api] = embed_json(**data)
    responses[frame] = page(widget.format(url=link) + "<script>secret()</script>")
    result = routes.acquire(routes.Client(), link + "?utm_source=private", {}, public_preview=True, render=offline_card)
    assert calls == list(responses) and all("private" not in url for url in calls)
    assert result.candidate.body == "Focal post.\nMore text." and result.candidate.title == "Focal post."
    assert result.candidate.level == 2 and result.source["cover_method"] == "text-card"
    assert result.source["preview_reason"] == "robots" and result.cover == b"local-card"
    for bad in (widget.replace("123", "125").format(url=link.replace("Ab12", "Other")), widget + widget):
        responses[frame] = page(bad.format(url=link))
        with pytest.raises(Failure, match="identity_mismatch|multiple_objects"):
            routes.acquire(routes.Client(), link, {}, public_preview=True, render=offline_card)
    responses[api] = embed_json(**(data | {"html": data["html"].replace("123", "125").replace("Ab12", "Other")}))
    with pytest.raises(Failure, match="identity_mismatch|unsupported_object"):
        routes.acquire(routes.Client(), link, {}, public_preview=True)
    assert calls[-1] == api


def test_reddit_only_the_correct_embed_body(transport):
    responses, calls = transport
    link = "https://www.reddit.com/r/cats/comments/abc/animal/"
    api = routes.preview.endpoint(link, routes.target(link))
    widget = routes.embeds.reddit_url(api)
    responses[api] = embed_json(
        type="rich", html=f'<blockquote class="reddit-embed-bq"><a href="{link}">Animals</a></blockquote>'
    )
    header = f'<div id="t3_abc-embed-wrapper"><a id="embed-title" href="{link}">Animals</a>'
    body = '<div id="t3_abc-post-rtjson-content"><p>Important text.</p></div><p>Comment</p></div>'
    responses[widget] = page(header + body)
    result = routes.acquire(routes.Client(), link, {}, public_preview=True, render=offline_card)
    assert result.candidate.title == "Animals" and result.candidate.body == "Important text." and calls == [api, widget]
    for bad in (header.replace("/abc/", "/xyz/") + body, header + body.replace("Important text.", "[removed]")):
        responses[widget] = page(bad)
        with pytest.raises(Failure, match="gone|identity_mismatch"):
            routes.acquire(routes.Client(), link, {}, public_preview=True)
    responses[widget] = Failure("forbidden", 403)
    result = routes.acquire(routes.Client(), link, {}, public_preview=True, render=offline_card)
    assert result.candidate.level == 1 and result.source["preview_reason"] == "forbidden"
    with pytest.raises(Failure, match="approval_required"):
        routes.acquire(routes.Client(), link + "xyz/", {}, public_preview=True)
    assert calls == [api, widget] * 4


def test_cli_public_fx_is_numeric_only_and_retains_oembed_on_outage(transport):
    responses, calls = transport
    endpoint = routes.preview.endpoint(POST, routes.target(POST))
    api = "https://api.fxtwitter.com/2/status/20"
    responses[endpoint] = embed_json(
        type="rich", html=f'<blockquote class="twitter-tweet"><p>Opening.</p><a href="{POST}">Date</a></blockquote>'
    )
    post = dict(type="status", id="20", url=POST, text=BODY, author=dict(screen_name="example", protected=False))
    responses[api] = embed_json(code=200, status=post)
    result = routes.acquire(routes.Client(), POST + "?s=20&t=discard", {}, public_preview=True, render=offline_card)
    assert result.origin == "fxembed" and result.candidate.body == BODY and result.candidate.title in BODY
    assert calls == [endpoint, api]
    for suffix in ("?private=secret", "#fragment"):
        calls.clear()
        result = routes.acquire(routes.Client(), POST + suffix, {}, public_preview=True, render=offline_card)
        assert calls == [endpoint] and result.candidate.level == 2
    for payload in (post | {"id": "21"}, post | {"withheld": True}, {"type": "tombstone", "reason": "deleted"}):
        responses[api] = embed_json(code=200, status=payload)
        with pytest.raises(Failure, match="identity_mismatch|restricted|gone"):
            routes.acquire(routes.Client(), POST, {}, public_preview=True)
    responses[api] = Failure("rate_limited", 429, retry_after="60")
    client = routes.Client()
    result = routes.acquire(client, POST, {}, public_preview=True, render=offline_card)
    assert result.candidate.body == "Opening." and result.source["relay_reason"] == "rate_limited"
    assert client.throttle and client.throttle.retry_after == "60"


def test_embed_cdn_no_outbound_links_or_credential_urls(transport):
    responses, calls = transport
    endpoint = routes.preview.endpoint(POST, routes.target(POST))
    responses[endpoint] = Failure("embed_unavailable")
    for unsafe in ("https://127.0.0.1/x", "https://pbs.twimg.com.evil.test/media/post.jpg",
                   "https://pbs.twimg.com/media/a.jpg?target=foo", "https://pbs.twimg.com/media/../a.jpg"):
        post = dict(type="status", id="20", url=POST, text=BODY, author=dict(screen_name="example", protected=False),
                    media={"all": [{"type": "photo", "url": unsafe}]})
        responses["https://api.fxtwitter.com/2/status/20"] = embed_json(code=200, status=post)
        result = routes.acquire(routes.Client(), POST, {}, public_preview=True, render=offline_card)
        assert result.candidate.level == 2 and result.cover == b"local-card"
        assert result.source["cover_reason"] in {"bad_image", "invalid_url"} and unsafe not in calls
        assert unsafe not in db.encode(result.source)
    for uri in ("https://api.fxtwitter.com/2/status/20", "https://embed.reddit.com/comments/abc/",
                "https://graph.facebook.com/v27.0/oembed_post", "https://www.instagram.com/p/code/embed/captioned/"):
        with pytest.raises(Failure, match="link_only"):
            net.destination(uri)


def test_youtube_player_description_and_public_track(transport):
    responses, calls = transport
    link = "https://youtu.be/abcdefghijk"
    obj = routes.target(link)
    watch = routes.preview.watch_url(obj)
    track = "https://www.youtube.com/api/timedtext?v=abcdefghijk&lang=en"
    responses["https://www.youtube.com/robots.txt"] = page("User-agent: *\nDisallow: /api/")
    responses[routes.preview.endpoint(link, obj)] = embed_json(
        title="Observatory", type="video", provider_name="YouTube",
        html='<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>',
    )

    def watch_page(base=track, key=obj.key, state="OK"):
        data = {"playabilityStatus": {"status": state}, "videoDetails": {
            "videoId": key, "shortDescription": "Publisher description.", "title": "Observatory", "lengthSeconds": "20",
        }, "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [{"baseUrl": base, "languageCode": "en"}]}}}
        return page(f'<html><body><script>var ytInitialPlayerResponse = {db.encode(data)};</script>'
                    '<script>const help = "sign in to continue";</script></body></html>')

    responses[watch] = watch_page()
    responses[track] = Page(200, "text/xml", b'<transcript><text start="0" dur="10">First sentence.</text>'
                                            b'<text start="10" dur="10">Second sentence.</text></transcript>')
    result = routes.acquire(routes.Client(), link, {}, public_preview=True)
    assert result.candidate.kind == "transcript" and result.candidate.body == "First sentence.\nSecond sentence."
    assert calls == list(responses) and result.source["method"] == "public-captions"
    assert result.source["caption_source"] == "watch" and result.source["caption_count"] == 2
    for data, reason in ((b"", "empty_captions"), (b"<transcript></transcript>", "incomplete_post"),
                         (b'<transcript><text start="0" dur="1">A</text><text start="1" dur="1">B</text></transcript>',
                          "incomplete_post"), (b"<!DOCTYPE a><transcript/>", "invalid_captions")):
        responses[track] = Page(200, "text/xml", data)
        result = routes.acquire(routes.Client(), link, {}, public_preview=True)
        assert result.candidate.kind == "description" and result.candidate.body == "Publisher description."
        assert result.source["transcript_reason"] == reason and "timedtext" not in db.encode(result.source)
    for bad in (track.replace("www.youtube.com", "example.org"), track + "&v=bbbbbbbbbbb",
                track.replace("/api/timedtext", "/watch"), track + "&tlang=de"):
        responses[watch] = watch_page(bad)
        result = routes.acquire(routes.Client(), link, {}, public_preview=True)
        assert calls[-1] == watch and result.source["transcript_reason"] == "identity_mismatch"
    for bad in (watch_page(key="zzzzzzzzzzz"), watch_page(state="LOGIN_REQUIRED")):
        responses[watch] = bad
        result = routes.acquire(routes.Client(), link, {}, public_preview=True)
        assert calls[-1] == watch and result.candidate.level == 1 and not result.candidate.body


@pytest.fixture
def youtube_empty(transport, monkeypatch):
    responses, calls = transport
    link = "https://youtu.be/abcdefghijk?t=30&feature=shared"
    obj = routes.target(link)
    watch = routes.preview.watch_url(obj)
    track = "https://www.youtube.com/api/timedtext?v=abcdefghijk&lang=en"
    manual, auto = track + "&fmt=srv3", track + "&fmt=srv3&kind=asr"
    responses["https://www.youtube.com/robots.txt"] = Failure("gone", 404)
    responses[routes.preview.endpoint(link, obj)] = embed_json(
        title="Observatory", type="video", provider_name="YouTube",
        html='<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>',
    )

    def record(base):
        tracks = [dict(baseUrl=base, languageCode="en", vssId=".en"),
                  dict(baseUrl=base + "&kind=asr", languageCode="en", kind="asr", vssId="a.en")]
        return dict(playabilityStatus=dict(status="OK"), videoDetails=dict(
            videoId=obj.key, channelId="channel", shortDescription="Publisher description.",
            title="Observatory", lengthSeconds="60",
        ), captions=dict(playerCaptionsTracklistRenderer=dict(captionTracks=tracks)))

    original, alternate = record(track), record(manual)
    responses[track] = Page(200, "text/xml", b"")
    responses[manual] = Page(200, "text/xml", b'<timedtext format="3"><body><p t="0" d="30000">First.</p>'
                                              b'<p t="30000" d="30000">Second.</p></body></timedtext>')
    responses[auto] = Page(200, "application/xml", b'<timedtext format="3"><head/><body><w t="0"/>'
                           b'<p t="0" d="30000"><s>A &amp; B </s><s t="1000">arrive.</s></p>'
                           b'<p t="30000" a="1">\n</p><p t="30000" d="30000">They leave.</p></body></timedtext>')

    def player(video_id):
        assert video_id == obj.key
        calls.append(net.PLAYER_URL)
        return embed_json(**alternate)

    monkeypatch.setattr(net, "youtube_player", player)

    def acquire(client=None):
        responses[watch] = page(f"<html><script>var ytInitialPlayerResponse = {db.encode(original)};</script></html>")
        return routes.acquire(client or routes.Client(), link, {}, public_preview=True)

    return acquire, original, alternate, track, manual, auto


@pytest.mark.parametrize("partial", [False, True])
def test_youtube_empty_retries_whole_advertised_tracks(youtube_empty, transport, partial):
    acquire, _, _, track, manual, auto = youtube_empty
    responses, calls = transport
    if partial:
        responses[manual] = Page(200, "text/xml", responses[manual].data.replace(b'd="30000"', b'd="500"'))
    client = routes.Client()
    result = acquire(client)
    assert client.requests == len(calls) and calls[3:] == [track, net.PLAYER_URL, manual] + ([auto] if partial else [])
    assert result.candidate.kind == "transcript" and result.candidate.level == 3
    assert result.source["watch_caption_reason"] == "empty_captions"
    assert result.source["caption_count"] == 2 and result.source["caption_source"] == "youtubei"
    assert "timedtext" not in db.encode(result.source)
    if partial:
        assert result.source["caption_kind"] == "asr" and result.source["caption_retry_reason"] == "incomplete_post"
        assert result.candidate.body == "A & B arrive.\nThey leave."
    else:
        assert result.source["caption_kind"] == "manual" and result.candidate.body == "First.\nSecond."


@pytest.mark.parametrize("bad,reason", [
    ("channelId", "identity_mismatch"), ("videoId", "identity_mismatch"), ("title", "identity_mismatch"),
    ("lengthSeconds", "identity_mismatch"), ("isPrivate", "restricted"), ("restricted", "restricted"),
    ("translation", "identity_mismatch"), ("wrong_kind", "identity_mismatch"), ("other_host", "identity_mismatch"),
    ("vssId", "identity_mismatch"), ("missing_asr", "empty_captions"), ("other_language", "empty_captions"),
    ("malformed", "invalid_captions"), ("description", "transcript_required"), ("internal_gap", "incomplete_post"),
])
def test_youtube_alternate_must_match_and_cover_video(youtube_empty, transport, bad, reason):
    acquire, original, alternate, _, manual, auto = youtube_empty
    responses, calls = transport
    tracks = alternate["captions"]["playerCaptionsTracklistRenderer"]["captionTracks"]
    if bad == "restricted":
        alternate["playabilityStatus"]["status"] = "LOGIN_REQUIRED"
    elif bad in ("translation", "wrong_kind"):
        tracks[0]["baseUrl"] += "&tlang=de" if bad == "translation" else "&kind=asr"
    elif bad == "other_host":
        tracks[0]["baseUrl"] = manual.replace("www.youtube.com", "example.org")
    elif bad == "vssId":
        tracks[0]["vssId"] = ".other"
    elif bad in ("missing_asr", "other_language"):
        responses[manual] = Page(200, "text/xml", b" ")
        if bad == "missing_asr":
            original["captions"]["playerCaptionsTracklistRenderer"]["captionTracks"].pop()
        else:
            tracks[1]["languageCode"] = "es"
    elif bad in ("malformed", "description", "internal_gap"):
        data = responses[manual].data
        if bad == "malformed":
            data = data.replace(b"First.", b"<script>First.</script>")
        elif bad == "description":
            data = data.replace(b"First.", b"Publisher").replace(b"Second.", b"description.")
        else:
            data = b'<timedtext format="3"><body><p t="0" d="1000">A.</p><p t="59000" d="1000">B.</p></body></timedtext>'
            original["captions"]["playerCaptionsTracklistRenderer"]["captionTracks"].pop()
        responses[manual] = Page(200, "text/xml", data)
    else:
        alternate["videoDetails"][bad] = "other"
    result = acquire()
    assert auto not in calls and result.candidate.kind == "description" and result.candidate.level == 2
    assert result.source["transcript_reason"] == reason
    assert "caption_source" not in result.source and "timedtext" not in db.encode(result.source)


@pytest.mark.parametrize("reason", ["forbidden", "no_store", "rate_limited", "invalid_captions", "budget"])
def test_youtube_alternate_only_on_empty_success(youtube_empty, transport, reason):
    acquire, _, _, track, _, _ = youtube_empty
    responses, calls = transport
    client = routes.Client()
    if reason == "budget":
        client.prior_requests = 5
    elif reason == "invalid_captions":
        responses[track] = Page(200, "text/xml", b"<invalid>")
    else:
        responses[track] = Failure(reason, 429 if reason == "rate_limited" else 403)
    result = acquire(client)
    assert calls[-1] == track and result.source["transcript_reason"] == reason
    assert bool(client.throttle) == (reason == "rate_limited")


def test_youtube_rechecks_permission_and_limits_player_post(youtube_empty, transport):
    acquire, _, _, track, _, _ = youtube_empty
    _, calls = transport

    def authorize():
        if track in calls:
            raise Failure("permission_changed")

    with pytest.raises(Failure, match="permission_changed"):
        acquire(routes.Client(before_request=authorize))
    assert calls[-1] == track
    with pytest.raises(Failure, match="network_policy"):
        routes.Client()._read(track, player_id="abcdefghijk")


def test_youtube_player_sends_only_fixed_context_and_video_id(monkeypatch):
    def request(url, host, headers, handle, *, body):
        assert url == "https://www.youtube.com/youtubei/v1/player?prettyPrint=false" and host == "www.youtube.com"
        assert set(headers) == {"User-Agent", "Content-Type"} and handle is net._response
        assert db.decode(body) == {"videoId": "abcdefghijk", "context": {
            "client": {"clientName": "ANDROID", "clientVersion": "20.10.38", "hl": "en"},
        }}
        return Page(200)

    monkeypatch.setattr(net, "_pinned_request", request)
    assert net.youtube_player("abcdefghijk").status == 200
    with pytest.raises(Failure, match="unsupported_object"):
        net.youtube_player("abcdefghijk?t=30")


def test_embed_rechecks_permission_before_each_hop(transport):
    responses, calls = transport
    url = "https://www.instagram.com/p/Code/"
    obj = routes.target(url)
    api, widget = routes.embeds.meta_urls(url, obj)
    responses["https://www.instagram.com/robots.txt"] = page("User-agent: *\nDisallow: /")
    responses[api] = embed_json(
        type="rich", provider_name="Instagram",
        html=f'<blockquote class="instagram-media" data-instgrm-permalink="{url}"></blockquote>',
    )

    def authorize():
        if api in calls:
            raise Failure("permission_changed")

    client = routes.Client(before_request=authorize)
    with pytest.raises(Failure, match="permission_changed"):
        routes.acquire(client, url, {}, public_preview=True)
    assert calls == list(responses) and widget not in calls


def test_reddit_widget_transport_pins_address_and_keeps_https(monkeypatch):
    host = "embed.reddit.com"
    ip = "93.184.216.34"
    calls = []

    def connect(destination, *args, **kwargs):
        calls.append(destination)
        raise net.ssl.SSLError("test certificate rejection")

    def resolve(name):
        assert name == host
        return (ip, "2001:4860:4860::8888")

    monkeypatch.setattr(net, "resolve", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(Failure, match="tls"):
        net._get("https://embed.reddit.com/comments/abc/", host)
    assert calls == [(ip, 443)]


def test_embed_document_controls_and_byte_limit(monkeypatch):
    def read(**headers):
        response = net.urllib3.HTTPResponse(body=BytesIO(b"abcdef"), status=200, preload_content=False, headers=headers)
        return routes.embeds.transient_response(response, {}, net.monotonic() + 5)

    assert read(**{"Cache-Control": "no-store"}).data == b"abcdef"
    for flag in ("noarchive", "nosnippet", "none"):
        with pytest.raises(Failure, match="no_store"):
            read(**{"X-Robots-Tag": flag})
    monkeypatch.setattr(net, "LIMIT", 5)
    with pytest.raises(Failure, match="too_large"):
        read(**{"Cache-Control": "no-store"})


def test_devsite_license_is_separate_but_controls_and_competing_articles_still_count():
    footer = f'<devsite-content-footer class="nocontent"><p>{BODY}</p><p>{OTHER}</p></devsite-content-footer>'
    body = f"<main><devsite-content><article><h1>研究報告</h1><p>{BODY}</p><p>{OTHER}</p></article>{footer}</devsite-content></main>"
    assert publisher.article(page("<html>" + body + "</html>"), URL).candidate.level == 3
    for bad in (body.replace("devsite-content-footer", "div"),
                body.replace("</devsite-content-footer>", "<button>Subscribe to read this article</button></devsite-content-footer>")):
        with pytest.raises(Failure, match="multiple_articles|wall"):
            publisher.article(page("<html>" + bad + "</html>"), URL)


def test_django_weblog_rich_rss_stays_bound_to_publisher_and_complete_entry():
    feed = "https://www.djangoproject.com/rss/weblog/"
    link = "https://www.djangoproject.com/weblog/2026/dec/22/report/"
    body = "".join(f"<p><strong>{i}</strong>{BODY}{OTHER}</p>" for i in range(3))

    def issue(raw, url=feed, uid=link):
        item = issue_page("rss", (uid, link, raw))
        return publisher.feed(Page(200, item.mime, item.data.replace(b"content:encoded", b"description")), url)

    assert issue(body).candidate.level == 3
    assert issue(body, feed + "other/").candidate.level == 1
    assert issue(body, uid="different").candidate.level == 1
    for bad in (body + "<p>Read more.</p>", body + "<p>... </p>", body + "<p>Sign in to read more.</p>",
                body + "<script>void(0)</script><p>More.</p>", body.replace("<strong>", "<strong hidden>")):
        assert issue(bad).candidate.level == 1
