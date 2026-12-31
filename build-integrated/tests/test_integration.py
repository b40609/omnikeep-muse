"""Contract boundaries that individual drafts cannot prove."""

import json
import os
import sqlite3
import socket
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from integrated import cli, dispatch, recovery
from integrated.storage import open_vm
from keep_extract import net, store
from keepcore import content, db, sync
from keepcore.db import Invalid, decode, encode
from keepcore.urls import canonical
from lab import LINK, SCOPE, edit, intent, on_card, page, register, rss, seed
from samples import TARGETS, xml
from subfeed import policy, ranking, signals, worker
from subfeed.transport import Reply
from verify import run

AT = 1800000000000


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("unexpected network")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)


@pytest.fixture
def tmp_path():
    with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
        yield Path(folder)


@pytest.fixture
def vm(tmp_path):
    with open_vm(tmp_path / "sandbox", SCOPE, create=True) as instance:
        yield instance


def test_full_flow():
    report, fields, actions = run()
    assert report["ok"] and report["backup"]["before"] == report["backup"]["after"]
    flow = report["release_flow"]
    assert flow["receive"]["id"] == flow["recommend"]["saved_id"]
    assert flow["restore"]["before"] == flow["restore"]["after_receive_and_swipe_replay"]
    assert flow["restore"]["arm_at_expiry"] == "personal"
    assert flow["restore"]["generation_rotated"] and flow["restore"]["old_destination_refused"]
    replay = report["sync_replay"]
    assert replay["old_generation_refused"] == replay["before_restore"] > 0 and replay["after_restore"] > 0
    assert len(fields) == report["contract"]["producer_fields"] == 213
    assert len(actions) == report["contract"]["actions"] == 41
    assert report["contract"]["local_actions"] == 37
    assert all(x["實際 V5"] == "未驗" for x in fields + actions)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://News.Example.:443/Case?utm_source=Z&v=2&v=1#AB", "https://news.example/Case?utm_source=Z&v=2&v=1#AB"),
        ("http://Example.org:80", "http://example.org/"),
        ("https://中文.example/繁體#標題", "https://xn--fiq228c.example/繁體#標題"),
        ("https://[2001:0db8::1]:443/Path", "https://[2001:db8::1]/Path"),
        ("http://local:8080/data", "http://local:8080/data"),
    ],
)
def test_shared_identity_across_three_modules(vm, raw, expected):
    assert canonical(raw) == content.canonical(raw) == net.canonical(raw) == policy.canonical(raw) == expected
    assert canonical(expected) == expected
    assert ranking.identity({"url": raw}) == ranking.identity({"url": expected})
    with closing(store.connect(memory=True)) as db:
        view = store.detail(db, store.save(db, url=raw))
        assert view["url"] == raw and view["canonical_url"] == expected
    vm.submit(edit("save", "a", 0, "save", AT, {"url": raw, "title": "主標題"}))
    detail = vm.read("detail", id="a")
    assert detail["url"] == raw and detail["canonical_url"] == expected


@pytest.mark.parametrize(
    "url",
    [
        "ftp://bad.example",
        "http://user@bad.example/",
        "https://host.example:99999/",
        "http://host.example/ space",
        "https://a.example\\no",
        "https://bad%2eexample/",
    ],
)
def test_invalid_url(url):
    for func in (content.canonical, net.canonical, policy.canonical):
        with pytest.raises((ValueError, net.Failure)):
            func(url)


def test_query_fragment_and_original_card_are_not_collapsed(vm):
    urls = [LINK, LINK.split("#")[0], LINK.replace("reader", "home"), "https://RIVER.example:443/Survey#SectionA"]
    for n, url in enumerate(urls):
        vm.submit(edit(str(n), str(n), 0, "save", AT, {"url": url, "title": "自訂標題"}))
    deck = vm.deck("a", now=AT)
    assert deck["eligible"] == 4 and len(deck["items"]) == 2
    assert all(c["url"] == urls[int(c["id"])] for c in deck["items"])
    with pytest.raises(Invalid, match="batch_collision"):
        vm.deck("a", now=AT, limit=1)


def test_pending_signal_without_forged_exposure(vm):
    card = seed(vm, AT)
    like = on_card("liked", card, "like", AT + 3)
    assert vm.submit(like)["status"] == "exposure_required"
    assert signals.metrics(vm.feed, AT + 3) == {}
    vm.submit(on_card("visible", card, "exposure", AT + 2))
    received = vm.resume()["liked"]
    assert received == vm.submit(like)
    assert signals.metrics(vm.feed, AT + 3)["baseline"]["like"] == 1
    assert not vm.read("library")["total"] and not vm.read("profile")["behavior"]["counts"]
    vm.submit(on_card("reset", card, "retract", AT + 4, target=received["event_id"]))
    assert not signals.history(vm.feed, AT + 4).preference
    with pytest.raises(Invalid, match="intent_collision"):
        vm.submit(like | {"action": "skip"})


def test_recover_duplicate_exposure_cannot_poison_later_save(vm):
    card = seed(vm, AT)
    assert vm.submit(on_card("first", card, "exposure", AT + 1))["status"] == "applied"
    duplicate = on_card("second", card, "exposure", AT + 2)
    with vm.feed:
        vm.feed.execute(
            "INSERT INTO intents VALUES(?,?,NULL)", ("second", encode(duplicate | {"_destination": vm.destination}))
        )
    vm.enqueue(edit("good", "item", 0, "save", AT + 3, {"url": LINK}), destination=vm.destination)
    results = vm.recover()["results"]
    assert results["second"] == {"status": "refused", "reason": "already_exposed"}
    assert results["good"]["status"] == "applied" and not vm.pending()["total"]
    assert vm.read("detail", id="item")["url"] == LINK
    assert vm.feed.execute("SELECT count(*) FROM events WHERE action='exposure'").fetchone()[0] == 1
    assert vm.failures_page()["items"][0]["original"] == duplicate
    vm.acknowledge_failure("second", confirm=True)
    assert vm.submit(duplicate) == results["second"] and not vm.resume() and not vm.failures_page()["items"]


def test_immutable_delivery_and_delayed_reflection(vm):
    card = seed(vm, AT)
    req = on_card("keep", card, "save", AT + 4)
    result = vm.submit(req)
    assert result["reflection"] == "exposure_required" and vm.read("library")["total"] == 1
    vm.submit(on_card("visible", card, "exposure", AT + 1))
    assert vm.resume()["keep"]["reflection"] == "applied"
    assert vm.submit(req)["document"] == result["document"] and vm.resume() == {}
    tag = vm.submit(edit("tag", card["id"], 2, "tag_add", AT + 5, "研究", after_intent="keep"))
    assert tag["receipt"]["rev"] == 3
    assert vm.deck("initial", now=AT + 5)["items"] == []
    assert not vm.deck("cooling", now=AT + worker.DAY, platform="rss")["items"]
    later = AT + worker.DAY
    saved = vm.deck("next", now=later + 1, platform="rss")["items"][0]
    assert saved["saved"] and saved["id"] == card["id"]
    with pytest.raises(Invalid, match="wrong_signal_stream"):
        vm.submit(on_card("wrong", saved, "like", later + 8))
    vm.submit(on_card("seen", saved, "exposure", later + 7))
    liked = vm.submit(edit("swipe", saved["id"], 3, "like", later + 8, batch_id="next"))
    again = vm.submit(edit("repeat", saved["id"], 4, "like", later + 9, batch_id="next"))
    assert again["receipt"]["signal_id"] == liked["receipt"]["signal_id"]
    assert again["reflection"] == "duplicate_signal"
    assert vm.feed.execute("SELECT count(*) FROM events WHERE action='like'").fetchone()[0] == 1


@pytest.mark.parametrize(
    "description",
    [
        "本文記錄如何在工作站登入後即可解鎖硬體加速並檢視專案執行紀錄，附完整數據對照。",
        "Teams can sign in to access more than 5 concurrent pipelines on the new fleet.",
        "Teams sign in to access more compute quota and inspect cluster logs in production.",
        "這套工具在本機免費提供核心功能，登入後即可解鎖進階排程與自訂網域。",
        "維運人員登入後可查看更多系統指標與效能圖表，方便快速定位系統瓶頸。",
        "本篇介紹如何在 Next.js 實作 OAuth 驗證，並說明使用者登入後解鎖團隊工作區與更多效能分析功能。",
        "Access Denied (403) is a common S3 misconfiguration when bucket policies conflict with IAM permissions.",
        "Access denied: check the IAM role policy and bucket ACL before retrying the upload.",
        "Access denied (403) on CloudFront origins is usually caused by a missing Origin Access Control policy.",
        "Users sign in to access more features and customize notifications in the team console.",
        "Developers sign in to view more information about quota consumption and error rates.",
        "Workers sign in to read text files from the staging bucket and emit structured audit logs.",
        "Login is required to configure the production webhook and rotate the signing key.",
        "登入後即可解鎖進階功能與自訂模型路由規則，無須修改程式碼。",
    ],
)
def test_technical_description_survives_refill_and_save(vm, description):
    register(vm, AT)
    assert vm.tick(lambda *_: Reply(200, {}, rss(description=description)), now=lambda: AT)[0]["added"] == 1
    card = vm.deck("initial", now=AT)["items"][0]
    vm.submit(on_card("show", card, "exposure", AT + 1))
    assert vm.submit(on_card("keep", card, "save", AT + 2))["document"]["status"] == "applied"
    saved = vm.read("detail", id=card["id"])
    assert saved["title"] == "河口觀測紀錄" and saved["content"] == description
    assert saved["evidence_level"] == "L2" and not saved["summary"]


@pytest.mark.parametrize(
    "body",
    [
        "Login",
        "請先登入。",
        "Login is required to configure the webhook and read the full article.",
        "Access Denied (403) is a common S3 misconfiguration. Sign in to continue.",
        "登入後即可解鎖進階功能並閱讀完整文章。",
    ],
)
@pytest.mark.parametrize("kind", ["article", "release", "video"])
def test_publisher_excerpt_is_checked_again_on_save(vm, body, kind):
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK, "kind": kind}))
    doc = dict(kind="excerpt", body=body, origin="publisher", rights="excerpt", obtained_at_ms=AT)
    result = vm.evidence("excerpt", "x", 1, "document", doc, observed_ms=AT + 1)
    assert result["status"] == "rejected" and result["receipt"]["reason"] == "insufficient_content"
    assert vm.read("detail", id="x")["evidence_level"] == "L0"


@pytest.mark.parametrize("source", TARGETS)
@pytest.mark.parametrize("excerpt", ["", "Access Denied (403) is a common S3 misconfiguration when policies conflict."])
def test_publisher_candidate_keeps_its_evidence_on_save(vm, source, excerpt):
    title = "Login — Building Passkey Authentication"
    feed = xml(source, (1,)).decode().replace("離線觀測 1", title)
    feed = feed.replace("本期節錄", excerpt).replace("影片描述", excerpt)
    vm.submit(intent("add", "source", "subscribe", AT, kind=source, target=TARGETS[source]), authorized=True)
    assert vm.tick(lambda *_: Reply(200, {}, feed.encode()), now=lambda: AT)[0]["added"] == 1
    (card,) = vm.deck("initial", now=AT)["items"]
    assert card["title"] == title and card["quality"] == ("Q2" if excerpt else "Q1")
    vm.submit(on_card("show", card, "exposure", AT + 1))
    save = on_card("keep", card, "save", AT + 2)
    result = vm.submit(save)
    assert result["status"] == result["document"]["status"] == "applied"
    assert vm.submit(save) == result
    saved = vm.read("detail", id=card["id"])
    assert saved["title"] == title and saved["content"] == excerpt
    assert saved["evidence_level"] == ("L2" if excerpt else "L1")
    assert not saved["summary"] and not vm.failures_page()["items"]


@pytest.mark.parametrize("kind", ["article", "release", "video"])
def test_publisher_metadata_is_checked_again_on_save(vm, kind):
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK, "kind": kind}))
    doc = dict(kind="metadata", title="Login — Member Area", origin="publisher", rights="metadata", obtained_at_ms=AT)
    result = vm.evidence("title", "x", 1, "document", doc, observed_ms=AT + 1)
    assert result["status"] == "rejected" and result["receipt"]["reason"] == "untrusted_metadata"
    assert vm.read("detail", id="x")["evidence_level"] == "L0"


@pytest.mark.parametrize("exposure_first", [True, False])
def test_late_exposure_preserves_applied_save_and_document(vm, exposure_first):
    card = seed(vm, AT)
    show = on_card("show", card, "exposure", AT + 2)
    save = on_card("keep", card, "save", AT + 1)
    if exposure_first:
        vm.submit(show)
    result = vm.submit(save)
    if not exposure_first:
        assert result["reflection"] == "exposure_required"
        assert not vm.resume() and vm.pending()["pending_reflection"] == 1
        vm.submit(show)
        assert vm.resume() == {"keep": {**result, "reflection": "before_exposure"}}
    final = vm.submit(save)
    assert final == {**result, "reflection": "before_exposure"}
    assert final["status"] == "applied" and final["document"]["status"] == "applied"
    assert not vm.resume() and vm.pending()["total"] == 0
    assert vm.read("detail", id=card["id"])["rev_seq"] == 2
    assert "save" not in signals.metrics(vm.feed, AT + 3)["baseline"]
    assert vm.failures_page()["items"] == [
        {"intent_id": "keep", "original": save, "status": "refused", "reason": "before_exposure"}
    ]


def test_delayed_reflection_and_failure_receipt_commit_together(vm):
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK, "title": "Test"}))
    card = vm.deck("batch", now=AT)["items"][0]
    undo = edit("undo", "x", 1, "starred", AT + 1, False, batch_id="batch", target="missing")
    initial = vm.submit(undo)
    assert initial["reflection"] == "exposure_required" and not vm.resume()
    vm.submit(on_card("show", card, "exposure", AT + 1))
    vm.feed.execute("""CREATE TEMP TRIGGER interrupt BEFORE UPDATE OF result ON intents
                       BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        vm.resume()
    vm.feed.execute("DROP TRIGGER interrupt")
    assert vm.feed.execute("SELECT reflection FROM dispatch WHERE intent='undo'").fetchone()[0] == "exposure_required"
    assert vm.submit(undo) == initial and not vm.failures_page()["items"]
    assert vm.resume() == {"undo": {**initial, "reflection": "inactive_signal"}}
    assert vm.read("state")["unresolved_failures"] == 1
    assert vm.pending()["total"] == 0 and not vm.resume()


def test_inactive_reflections_do_not_starve_recovery_after_restore(tmp_path):
    src, dst = tmp_path / "old", tmp_path / "new"
    call(src, "init")
    with opened(src) as vm:
        vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK, "title": "Test"}))
        card = vm.deck("batch", now=AT)["items"][0]
        vm.submit(on_card("show", card, "exposure", AT))
        undos = [
            edit(f"undo-{n}", "x", n + 1, "starred", AT + 1, False, batch_id="batch", target="inactive")
            for n in range(100)
        ]
        for undo in undos:
            result = vm.submit(undo)
            assert result["status"] == "applied" and result["reflection"] == "inactive_signal"
        cached = vm.submit(undos[-1])
        vm.enqueue(edit("next", "y", 0, "save", AT, {"note": "later"}), destination=vm.destination)
    activate(dst, cut(src, tmp_path / "cut.okvm"))
    assert call(dst, "recover")["results"] == {"next": "applied"}
    assert call(dst, "recover")["results"] == {}
    state = call(dst, "status")
    assert state["pending"]["total"] == 0 and state["unresolved_failures"] == 100
    assert call(dst, "failures")["items"][-1] == {
        "intent_id": "undo-99",
        "original": undos[-1],
        "status": "refused",
        "reason": "inactive_signal",
    }
    call(dst, "ack-failure", "undo-99", "--confirm")
    with opened(dst) as vm:
        assert vm.submit(undos[-1]) == cached
        assert vm.read("state")["unresolved_failures"] == 99
        assert vm.read("detail", id="x")["rev_seq"] == 101
        assert not vm.resume()


def test_clock_skew_before_planning_refuses_feedback_without_inventing_an_exposure(vm):
    card = seed(vm, AT)
    vote = on_card("vote", card, "like", AT - 1)
    refused = {"status": "refused", "reason": "not_planned"}
    assert vm.submit(vote) == refused
    assert vm.failures_page()["items"] == [{"intent_id": "vote", "original": vote, **refused}]
    assert vm.pending()["total"] == 0 and not vm.resume()
    assert not vm.feed.execute("SELECT 1 FROM events").fetchone()
    vm.acknowledge_failure("vote", confirm=True)
    assert vm.submit(vote) == refused and vm.read("state")["unresolved_failures"] == 0


def test_terminal_feedback_failures_remain_visible_after_restore(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    call(src, "init")
    with opened(src) as vm:
        vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK, "title": "Test"}))
        card = vm.deck("batch", now=AT)["items"][0]
        vm.submit(on_card("view", card, "exposure", AT))
        star = vm.submit(edit("star", "x", 1, "starred", AT + 1, True, batch_id="batch"))
        assert star["reflection"] == "applied"
        undo = edit("undo", "x", 2, "starred", AT + 2, False, batch_id="batch", base_event=star["receipt"]["sha256"])
        early = edit("early", "x", 3, "like", AT - 1, batch_id="batch", after_intent="undo")
        for draft in (undo, early):
            vm.enqueue(draft, destination=vm.destination)
        results = vm.resume()
        assert results["undo"]["reflection"] == "target_required_or_unexpected"
        assert results["early"]["reflection"] == "not_planned"
        assert all(r["status"] == r["receipt"]["status"] == "applied" for r in results.values())
        assert vm.pending()["total"] == 0 and vm.read("state")["unresolved_failures"] == 2
        cursor = vm.read("state")["change_cursor"]
    activate(dst, cut(src, tmp_path / "cut.okvm"))
    with opened(dst) as vm:
        assert not vm.resume()
        assert vm.failures_page()["items"] == [
            {"intent_id": "undo", "original": undo, "status": "refused", "reason": "target_required_or_unexpected"},
            {"intent_id": "early", "original": early, "status": "refused", "reason": "not_planned"},
        ]
        for draft in (undo, early):
            iid = draft["intent_id"]
            vm.acknowledge_failure(iid, confirm=True)
            assert vm.submit(draft, destination=vm.destination) == results[iid]
        assert not vm.failures_page()["items"] and vm.read("state")["unresolved_failures"] == 0
        assert vm.read("state")["change_cursor"] == cursor and not vm.read("detail", id="x")["starred"]
        assert not vm.feed.execute("SELECT 1 FROM events WHERE action IN ('unstar','like')").fetchone()


def test_out_of_order_and_blocked_dependency(vm):
    child = edit("star", "x", 1, "starred", AT + 1, True, after_intent="parent")
    assert vm.submit(child)["status"] == "retry_dependency"
    vm.submit(edit("parent", "x", 0, "save", AT, {"note": "繁中"}))
    assert vm.resume()["star"]["receipt"]["rev"] == 2
    assert vm.submit(edit("bad", "x", 1, "note", AT + 2, "分歧"))["status"] == "conflict"
    assert (
        vm.submit(edit("blocked", "x", 2, "note", AT + 3, "不能蓋掉", after_intent="bad"))["status"]
        == "blocked_dependency"
    )
    assert vm.read("detail", id="x")["note"] == "繁中"


def test_revocation_and_changed_candidate(vm):
    old = seed(vm, AT)
    vm.tick(lambda *_: Reply(200, {}, rss(title="已更新")), now=lambda: AT + worker.DAY)
    with pytest.raises(ValueError, match="stale_candidate"):
        vm.excerpt("initial", old["id"], 1)
    assert vm.submit(on_card("keep-old", old, "save", AT + 1))["reason"] == "stale_candidate"
    assert not vm.deck("initial", now=AT + worker.DAY)["items"]
    current = vm.deck("revision2", now=AT + worker.DAY)["items"][0]
    pause = intent(
        "stop",
        "source",
        "set_active",
        AT + worker.DAY,
        source_id=current["source"],
        active=False,
        expected=True,
        epoch=0,
    )
    vm.submit(pause)
    resume = pause | dict(intent_id="resume", expected=False, active=True, epoch=1)
    with pytest.raises(ValueError, match="permission"):
        vm.submit(resume)
    vm.submit(resume, authorized=True)
    assert vm.submit(on_card("revoked", current, "save", AT + worker.DAY + 1))["reason"] == "stale_candidate"
    assert not vm.read("library")["total"]
    with pytest.raises(ValueError, match="stale_source"):
        vm.submit(pause | {"intent_id": "later-stop"})


def test_no_implicit_authority_or_output(vm):
    for change in ({"scope": SCOPE}, {"action": "document"}, {"stream": "vm", "action": "analysis"}, {"seq": 99}):
        with pytest.raises(ValueError):
            vm.submit(edit("bad", "x", 0, "save", AT, {"note": "A"}) | change)
    vm.submit(edit("safe", "x", 0, "save", AT, {"url": "https://private.example/page?personal=private"}))
    with pytest.raises(ValueError, match="private_parameters"):
        vm.output("share", id="x", authorized=True)
    with pytest.raises(ValueError, match="permission"):
        vm.output("download", id="x")
    assert (
        vm.enrich("missing", "x", 1, vm.read("detail", id="x")["url"], page(), rights="none", observed_ms=AT)["reason"]
        == "scope_required"
    )
    assert vm.read("detail", id="x")["evidence_level"] == "L0"


def test_capture_version_and_human_precedence(vm):
    vm.submit(edit("manual", "x", 0, "save", AT, {"url": LINK, "title": "自訂"}))
    assert vm.enrich("full", "x", 1, LINK, page(), rights="full", observed_ms=AT)["status"] == "applied"
    assert vm.read("detail", id="x")["title"] == "自訂"
    assert vm.enrich("stale", "x", 1, LINK, page("另附資料。"), rights="full", observed_ms=AT)["status"] == "conflict"
    with pytest.raises(ValueError, match="source_mismatch"):
        vm.enrich("alien", "x", 2, "https://different.example/", page(), rights="full", observed_ms=AT)
    manual = dict(
        kind="document", title="上傳", body="人工提供有權保存的資料", origin="user", rights="full", obtained_at_ms=AT
    )
    vm.evidence("user", "x", 2, "document", manual, observed_ms=AT)
    with pytest.raises(Invalid, match="user_priority"):
        vm.enrich("replace", "x", 3, LINK, page(), rights="full", observed_ms=AT)
    assert vm.read("detail", id="x")["content"] == manual["body"]


def test_cross_store_loss_after_commit_and_idempotent_resume(tmp_path, monkeypatch):
    path = tmp_path / "active"
    with open_vm(path, SCOPE, create=True) as vm:
        card = seed(vm, AT)
        vm.submit(on_card("expose", card, "exposure", AT))
        request = on_card("promote", card, "save", AT + 1)
        original = sync.deliver

        def lost(*args):
            original(*args)
            raise ConnectionError("lost reply")

        with monkeypatch.context() as m:
            m.setattr(sync, "deliver", lost)
            with pytest.raises(ConnectionError):
                vm.submit(request)
        assert vm.read("detail", id=card["id"])["rev_seq"] == 1
        info = recovery.snapshot(vm, tmp_path / "pending.okvm")
    copy = tmp_path / "standby"
    recovery.restore(tmp_path / "pending.okvm", copy, expected_sha256=info["sha256"])
    with pytest.raises(ValueError):
        recovery.rebind(copy, SCOPE | {"generation": "new"}, expected_sha256=info["sha256"])
    recovery.rebind(copy, SCOPE, expected_sha256=info["sha256"])
    with open_vm(copy, SCOPE) as vm:
        assert vm.resume()["promote"]["document"]["rev"] == 2
        assert vm.submit(request)["receipt"]["rev"] == 1
        assert vm.read("library")["total"] == 1 and vm.resume() == {}
        assert signals.metrics(vm.feed, AT + 2)["baseline"]["save"] == 1
        assert vm.feed.execute("SELECT count(*) FROM dispatch").fetchone()[0] == 2


def test_save_survives_revocation_between_steps(vm, monkeypatch):
    card = seed(vm, AT)
    sender = dispatch.send

    def interrupt(instance, i, step="main"):
        if step == "document":
            raise ConnectionError("stop before evidence")
        return sender(instance, i, step)

    with monkeypatch.context() as m:
        m.setattr(dispatch, "send", interrupt)
        with pytest.raises(ConnectionError):
            vm.submit(on_card("keep", card, "save", AT + 1))
    vm.submit(
        intent("pause", "source", "set_active", AT + 2, source_id=card["source"], expected=True, active=False, epoch=0)
    )
    result = vm.resume()["keep"]
    assert result["status"] == "applied" and result["document"]["status"] == "stale_candidate"
    assert vm.read("detail", id=card["id"])["evidence_level"] == "L0"


def test_damaged_or_mixed_package(vm, tmp_path):
    register(vm, AT)
    file = tmp_path / "base.okvm"
    meta = recovery.snapshot(vm, file)
    with pytest.raises(FileExistsError):
        recovery.snapshot(vm, file)
    data = decode(file.read_bytes())
    data["payload"]["feed"]["sources"].clear()
    bad = tmp_path / "bad.okvm"
    bad.write_bytes(encode(data).encode())
    with pytest.raises(Invalid, match="damaged_backup"):
        recovery.restore(bad, tmp_path / "failed", expected_sha256=meta["sha256"])
    data["sha256"] = recovery.checksum(data["payload"])
    bad.write_bytes(json.dumps(data).encode())
    with pytest.raises(Invalid, match="damaged_backup"):
        recovery.restore(bad, tmp_path / "failed", expected_sha256=meta["sha256"])
    assert not (tmp_path / "failed").exists()


def test_binding_and_durable_settings(tmp_path):
    path = tmp_path / "instance"
    with open_vm(path, SCOPE, create=True) as vm:
        for connection in (vm.feed, vm.authority):
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 3
        assert vm.read("state")["change_cursor"] == 0
    for changed in ({"instance": "other"}, {"owner": "other"}, {"generation": "other"}, {"private": False}):
        with pytest.raises(Invalid), open_vm(path, SCOPE | changed):
            pytest.fail("cross-partition access")
    with pytest.raises(FileExistsError), open_vm(path, SCOPE, create=True):
        pytest.fail("overwrote existing VM")


def test_forged_receipt_stops_before_reflection(vm, monkeypatch):
    card = seed(vm, AT)
    vm.submit(on_card("show", card, "exposure", AT))
    deliver = sync.deliver

    def wrong(*args):
        return deliver(*args) | {"rev": 500}

    with monkeypatch.context() as m:
        m.setattr(sync, "deliver", wrong)
        with pytest.raises(Invalid, match="receipt_mismatch"):
            vm.submit(on_card("keep", card, "save", AT + 1))
    assert "save" not in signals.metrics(vm.feed, AT + 1)["baseline"]
    assert vm.feed.execute("SELECT result FROM intents WHERE id='keep'").fetchone()[0] is None
    assert vm.resume()["keep"]["receipt"]["rev"] == 1
    assert signals.metrics(vm.feed, AT + 2)["baseline"]["save"] == 1


def test_star_undo_and_cross_batch_retraction(vm):
    vm.submit(edit("save", "x", 0, "save", AT, {"title": "標題", "url": LINK}))
    # Two prefetched batches can both be visible before either event arrives.
    cards = [vm.deck(name, now=AT)["items"][0] for name in ("first", "second")]
    for card in cards:
        vm.submit(on_card("show-" + card["batch_id"], card, "exposure", AT))
    assert not vm.deck("second", now=AT)["items"]
    like = vm.submit(edit("like", "x", 1, "like", AT + 1, batch_id="first"))
    star = vm.submit(edit("star", "x", 2, "starred", AT + 2, True, batch_id="first"))
    undo = vm.submit(
        edit("unstar", "x", 3, "starred", AT + 3, False, batch_id="first", target=star["receipt"]["signal_id"])
    )
    assert undo["reflection"] == "applied" and vm.read("profile")["behavior"]["counts"] == {"like": 1}
    other = vm.submit(edit("cross", "x", 4, "retract", AT + 4, like["receipt"]["signal_id"], batch_id="second"))
    assert other["status"] == "applied" and other["reflection"] == "inactive_signal"
    assert vm.read("profile")["behavior"]["counts"] == {}
    assert vm.feed.execute("SELECT count(*) FROM events WHERE action='retract'").fetchone()[0] == 0


def test_no_stale_analysis_after_html_update(vm):
    vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK}))
    vm.enrich("v2", "x", 1, LINK, page(), rights="full", observed_ms=AT + 1)
    view = vm.read("detail", id="x")
    analysis = dict(content_rev=2, quotes=[view["content"][:12]], summary="本機範例", detail="測試")
    assert vm.evidence("analysis", "x", 2, "analysis", analysis, observed_ms=AT + 2)["status"] == "applied"
    assert vm.deck("with", now=AT + 3)["items"][0]["summary"] == analysis["summary"]
    assert vm.enrich("v3", "x", 3, LINK, page("更新證據。"), rights="full", observed_ms=AT + 4)["status"] == "applied"
    assert vm.read("detail", id="x")["analysis"] is None and vm.deck("with", now=AT + 5)["items"] == []
    assert vm.deck("without", now=AT + 5)["items"][0]["summary"] is None


def test_low_evidence_and_no_automatic_social_fetch(vm):
    register(vm, AT)
    vm.tick(lambda *_: Reply(200, {}, rss(description="簡述")), now=lambda: AT)
    short = vm.deck("short", now=AT)["items"][0]
    assert short["quality"] == "Q1" and vm.excerpt("short", short["id"], 1) == ""
    vm.submit(on_card("manual", short, "save", AT + 1))
    assert vm.read("detail", id=short["id"])["evidence_level"] == "L1"
    url = "https://www.instagram.com/reel/Case/"
    vm.submit(edit("link", "social", 0, "save", AT, {"url": url}))
    assert vm.enrich("no", "social", 1, url, page(), rights="full", observed_ms=AT)["reason"] == "link_only"
    assert vm.read("detail", id="social")["evidence_level"] == "L0"


# Field checks for client generation, queue recovery and conflict notifications.
BODY = b'{"request_id":"one","url":"https://reading.example/story","note":"offline"}'


@pytest.fixture(autouse=True)
def private():
    mask = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(mask)


def call(folder, *args, raw=b"") -> dict[str, Any]:
    return cli.run(folder, cli.parser().parse_args([str(arg) for arg in args]), raw)


def opened(folder):
    return open_vm(folder, cli.bound(folder))


def cut(folder, path):
    with opened(folder) as vm:
        return path, vm.scope, recovery.snapshot(vm, path)["sha256"]


def activate(folder, args):
    path, scope, sha = args
    recovery.restore(path, folder, expected_scope=scope, expected_sha256=sha)
    recovery.rebind(folder, scope, expected_sha256=sha)


def test_same_version_on_two_histories_never_overwrites(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    call(old, "init")
    item = call(old, "save", raw=b"https://reading.example/story")["item_id"]
    args = cut(old, tmp_path / "cut.okvm")
    with opened(old) as vm:
        vm.submit(edit("same-id", item, 1, "note", AT, "舊版"))
        cursor = vm.read("state")["change_cursor"]
        old_base = vm.read("basis", id=item)
        offline = edit("offline", item, 2, "note", AT + 1, "舊裝置離線稿", base_event=old_base["base_event"])
        assert vm.submit(offline, destination=vm.destination)["status"] == "applied"
        old_event = db.decode(vm.feed.execute("SELECT event FROM dispatch WHERE seq=3").fetchone()[0])
    activate(new, args)
    with opened(new) as vm:
        generation = vm.destination
        assert generation != old_base["sync_generation"]
        with pytest.raises(db.Invalid, match="resync_required"):
            vm.read("changes", after=cursor, sync_generation=generation)
        base = vm.read("basis", id=item)
        draft = edit("same-id", item, 1, "note", AT, "換機後新稿", base_event=base["base_event"])
        assert vm.submit(draft, destination=generation)["receipt"]["rev"] == 2
        assert vm.read("state")["change_cursor"] == cursor == 2
        for params in ({}, {"sync_generation": old_base["sync_generation"]}):
            with pytest.raises(db.Invalid, match="resync_required"):
                vm.read("changes", after=cursor, **params)
        assert not vm.read("changes", after=cursor, sync_generation=generation)["changes"]
        for destination in (None, old_base["sync_generation"], generation):
            with pytest.raises(db.Invalid, match="resync_required"):
                vm.submit(offline, destination=destination)
        with pytest.raises(db.Invalid, match="resync_required"):
            vm.submit(edit("unsigned", item, 2, "note", AT, "late"))
        for event in (old_event, dict(old_event, sync_generation=generation)):
            with pytest.raises(db.Invalid, match="resync_required"):
                sync.deliver(vm.authority, vm.scope, event)
        assert vm.read("detail", id=item)["note"] == "換機後新稿"
        assert vm.pending()["total"] == 0
        assert vm.authority.execute("SELECT count(*) FROM inbox").fetchone()[0] == 2
        assert vm.feed.execute("SELECT count(*) FROM intents").fetchone()[0] == 2
    # A second activation of the same cut elsewhere must have an independent generation.
    twin = tmp_path / "twin"
    activate(twin, args)
    assert call(twin, "status")["sync_generation"] not in {generation, old_base["sync_generation"]}


def test_ready_after_100_missing_dependencies_and_pending_reflection(tmp_path):
    src, dst = tmp_path / "original", tmp_path / "restored"
    call(src, "init")
    with opened(src) as vm:
        for n in range(100):
            child = edit(f"waiting-{n}", f"item-{n}", 1, "read", AT, after_intent=f"lost-{n}")
            assert vm.submit(child)["status"] == "retry_dependency"
        assert (
            vm.submit(edit("child", "x", 1, "note", AT + 1, "later", after_intent="parent"))["status"]
            == "retry_dependency"
        )
        vm.submit(edit("parent", "x", 0, "save", AT, {"note": "first"}))
        card = seed(vm, AT)
        vm.submit(on_card("promotion", card, "save", AT + 1))
        pending = vm.read("state")["pending"]
        assert pending["waiting_dependency"] == 100 and pending["pending_dispatch"] == 1
        assert pending["pending_reflection"] == 1 and pending["total"] == 102
    activate(dst, cut(src, tmp_path / "cut.okvm"))
    blocked = call(dst, "pending")
    assert len(blocked["items"]) == 100 and blocked["items"][0]["after_intent"] == "lost-0"
    ready = call(dst, "pending", "--after-row", blocked["next_row"])
    assert [i["stage"] for i in ready["items"]] == ["pending_dispatch", "pending_reflection"]
    assert ready["next_row"] is None and "later" not in db.encode(ready)
    with opened(dst) as vm:
        vm.submit(on_card("seen", card, "exposure", AT), destination=vm.destination)
        page = vm.resume()
        assert page["child"]["status"] == "applied" and page["promotion"]["reflection"] == "applied"
        assert vm.read("detail", id="x")["note"] == "later"
        assert not vm.resume() and vm.pending()["total"] == 100


def test_conflict_increment_and_terminal_deleted_receipt(tmp_path):
    src = tmp_path / "source"
    call(src, "init")
    queued = ("receive", "--destination", call(src, "status")["sync_generation"])
    first = call(src, *queued, raw=BODY)
    item = first["item_id"]
    with opened(src) as vm:
        vm.submit(edit("desk", item, 1, "note", AT, "甲"))
        cursor = vm.read("state")["change_cursor"]
        other = edit("phone", item, 1, "note", AT + 1, "乙")
        result = vm.submit(other)
        assert result["status"] == "conflict" and vm.submit(other) == result
        page = vm.read("changes", after=cursor, sync_generation=vm.destination)
        (change,) = page["changes"]
        assert change["target"] == item and change["rev"] == 2 and change["conflict_count"] == 1
        assert "conflicts" not in change["current"] and "note" not in change["current"]
        (conflict,) = vm.read("detail", id=item)["conflicts"]
        assert (conflict["authority"], conflict["proposed"]) == ("甲", "乙")
        merge = edit("merge", item, 2, "resolve_note", AT + 2, {"conflict": conflict["event_id"], "note": "甲乙"})
        assert vm.submit(merge) == vm.submit(merge)
        (resolved,) = vm.read("changes", after=page["next"], sync_generation=vm.destination)["changes"]
        assert resolved["rev"] == 3 and resolved["conflict_count"] == 0
        vm.submit(edit("trash", item, 3, "delete", AT + 3))
    assert first["capture"]["state"] == "pending"
    assert call(src, *queued, raw=BODY) == dict(first, replayed=True, status="deleted", current_rev=4, capture=None)
    assert call(src, "status")["library"] == 0


def test_deferred_before_dispatch_and_explicit_pagination(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "restored"
    call(src, "init")
    with opened(src) as vm:
        generation = vm.destination
        for n in range(101):
            i = edit(f"save-{n}", f"item-{n}", 0, "save", AT, {"note": str(n)})
            assert vm.enqueue(i, destination=generation)["status"] == "queued"
        forged = edit("forged", "x", 0, "save", AT, {"note": "forged"}, _destination=generation)
        with pytest.raises(db.Invalid, match="invalid_fields"):
            vm.enqueue(forged, destination=generation)
    activate(dst, cut(src, tmp_path / "cut.okvm"))
    page = call(dst, "recover")
    assert len(page["results"]) == 100 and page["pending"]["total"] == 1
    last = call(dst, "recover", "--after-row", page["next_row"])
    assert last["next_row"] is None and last["results"] == {"save-100": "applied"}
    with opened(dst) as vm:
        assert vm.destination != generation and vm.read("library")["total"] == 101
        assert {db.decode(r[0])["sync_generation"] for r in vm.feed.execute("SELECT event FROM dispatch")} == {
            generation
        }


@pytest.mark.parametrize("restore", [False, True])
def test_offline_chain_uses_receipts_in_the_pinned_queue(tmp_path, restore):
    src = tmp_path / "source"
    call(src, "init")
    chain = [
        edit("save", "x", 0, "save", AT, {"url": LINK}),
        edit("write", "x", 1, "note", AT + 1, "離線原稿", after_intent="save"),
        edit("star", "x", 2, "starred", AT + 2, True, after_intent="write"),
    ]
    with opened(src) as vm:
        generation = vm.destination
        for i in chain:
            assert vm.enqueue(i, destination=generation)["status"] == "queued"
        assert vm.submit(chain[1], destination=generation)["status"] == "retry_dependency"
        assert vm.pending()["waiting_dependency"] == 2
    dst = tmp_path / "restored" if restore else src
    if restore:
        activate(dst, cut(src, tmp_path / "chain.okvm"))
    with opened(dst) as vm:
        if restore:
            with pytest.raises(Invalid, match="resync_required"):
                vm.submit(chain[2], destination=generation)
            # A new operation in the new generation cannot borrow an old pending parent.
            with pytest.raises(Invalid, match="resync_required"):
                vm.enqueue(dict(chain[2], intent_id="late"), destination=vm.destination)
        results = vm.recover()["results"]
        assert list(results) == ["save", "write", "star"]
        assert [r["receipt"]["rev"] for r in results.values()] == [1, 2, 3]
        assert vm.pending()["total"] == 0 and not vm.resume()
        detail = vm.read("detail", id="x")
        assert detail["note"] == "離線原稿" and detail["starred"]
        events = [decode(r[0]) for r in vm.feed.execute("SELECT event FROM dispatch ORDER BY seq")]
        for parent, event in zip(("save", "write"), events[1:], strict=True):
            proof = results[parent]["receipt"]
            assert (event["after"], event["base_event"]) == (proof["event_id"], proof["sha256"])
            assert event["sync_generation"] == generation


def test_restored_orphan_cannot_borrow_a_new_generations_receipt(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "restored"
    call(src, "init")
    draft = edit("child", "x", 1, "note", AT, "舊佇列原稿", after_intent="parent")
    with opened(src) as vm:
        # Old, out-of-order local submissions could be backed up without their parent.
        assert vm.submit(draft)["status"] == "retry_dependency"
    activate(dst, cut(src, tmp_path / "orphan.okvm"))
    with opened(dst) as vm:
        parent = edit("parent", "x", 0, "save", AT + 1, {"note": "還原後的新稿"})
        vm.submit(parent, destination=vm.destination)
        assert vm.resume()["child"]["status"] == "blocked_dependency"
        assert vm.read("detail", id="x")["note"] == "還原後的新稿"
        assert vm.failures_page()["items"][0]["original"] == draft
        assert not vm.resume()


def test_implicit_basis_requires_a_matching_local_parent(vm):
    dest = vm.destination
    vm.enqueue(edit("parent", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    child = edit("c", "x", 1, "title", AT, "原稿", after_intent="parent")
    for change in (
        {"after_intent": "missing"},
        {"item_id": "y"},
        {"base_rev": 0},
        {"base_rev": 2},
        {"base_event": "wrong"},
    ):
        with pytest.raises(Invalid, match="resync_required"):
            vm.enqueue(child | change, destination=dest)
    assert vm.pending()["total"] == 1
    assert vm.submit(child, destination=dest)["status"] == "retry_dependency"
    assert vm.resume()["c"]["status"] == "applied"
    assert vm.submit(child, destination=dest)["receipt"]["rev"] == 2


def test_recovery_checks_the_original_parent_revision_even_when_the_merged_revision_matches(vm):
    proof = vm.submit(edit("save", "x", 0, "save", AT, {"note": "original"}))["receipt"]["sha256"]
    # A legacy local submission can arrive before its parent and skip enqueue-time validation.
    child = edit("child", "x", 3, "note", AT, "offline", after_intent="parent")
    assert vm.submit(child)["status"] == "retry_dependency"
    vm.submit(edit("online", "x", 1, "note", AT, "online", base_event=proof))
    parent = vm.submit(edit("parent", "x", 1, "starred", AT, True, base_event=proof))
    assert parent["receipt"]["rev"] == child["base_rev"] and parent["receipt"]["previous_rev"] == 2
    assert vm.resume()["child"]["status"] == "blocked_dependency"
    assert vm.read("detail", id="x")["note"] == "online"
    assert vm.failures_page()["items"][0]["original"] == child
    assert not vm.resume()


def test_recovery_rechecks_explicit_basis_before_preparing_dispatch(vm):
    proof = vm.submit(edit("save", "x", 0, "save", AT, {"note": "original"}))["receipt"]["sha256"]
    draft = edit("draft", "x", 1, "note", AT, "offline", base_event=proof)
    vm.enqueue(draft, destination=vm.destination)
    with vm.feed:
        vm.feed.execute("UPDATE intents SET original=json_set(original,'$.base_event','wrong') WHERE id='draft'")
    with pytest.raises(Invalid, match="resync_required"):
        vm.recover()
    assert not vm.feed.execute("SELECT 1 FROM dispatch WHERE intent='draft'").fetchone()
    assert vm.pending()["total"] == 1 and vm.read("detail", id="x")["note"] == "original"


def test_implicit_parent_must_match_its_authoritative_receipt(vm):
    dest = vm.destination
    parent = edit("s", "x", 0, "save", AT, {"note": "first"})
    child = edit("child", "x", 1, "note", AT, "second", after_intent="s")
    vm.enqueue(parent, destination=dest)
    vm.enqueue(child, destination=dest)
    result = vm.submit(parent, destination=dest)
    result["receipt"]["sha256"] = "invalid"
    with vm.feed:
        vm.feed.execute("UPDATE intents SET result=? WHERE id='s'", (encode(result),))
    assert vm.resume()["child"]["status"] == "blocked_dependency"
    assert vm.read("detail", id="x")["note"] == "first"
    assert vm.failures_page()["items"][0]["original"] == child
    assert vm.authority.execute("SELECT count(*) FROM inbox").fetchone()[0] == 1


def test_lost_conflict_receipt_recovered_after_restore_uses_original_cut(tmp_path, monkeypatch):
    src, dst = tmp_path / "source", tmp_path / "target"
    call(src, "init")
    with opened(src) as vm:
        dest = vm.destination
        vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK}), destination=dest)
        seen = vm.read("detail", id="x")
        assert seen["base_event"] == vm.read("basis", id="x")["base_event"]
        draft = edit("mine", "x", seen["rev_seq"], "title", AT, "離線稿", base_event=seen["base_event"])
        vm.enqueue(draft, destination=dest)
        vm.submit(dict(draft, intent_id="other", value="當時的標題"), destination=dest)
        deliver = sync.deliver

        def lose_reply(*args):
            assert deliver(*args)["status"] == "conflict"
            raise ConnectionError("lost reply")

        with monkeypatch.context() as m:
            m.setattr(sync, "deliver", lose_reply)
            with pytest.raises(ConnectionError):
                vm.recover()
        assert vm.pending()["pending_receipt"] == 1
        basis = vm.read("basis", id="x")
        vm.submit(edit("new", "x", 2, "title", AT, "後來的標題", base_event=basis["base_event"]), destination=dest)
    activate(dst, cut(src, tmp_path / "pending.okvm"))
    assert call(dst, "recover")["results"] == {"mine": "conflict"}
    assert not call(dst, "recover")["results"]
    (failure,) = call(dst, "failures")["items"]
    assert failure["original"] == draft
    assert failure["authority"] == {"action": "title", "rev": 2, "value": "當時的標題"}
    assert call(dst, "library")["items"][0]["title"] == "後來的標題"


@pytest.mark.parametrize("overlap", [False, True])
def test_dependency_chain_does_not_hide_concurrent_edits(vm, overlap):
    dest = vm.destination
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    vm.enqueue(edit("a", "x", 1, "starred", AT, True, base_event=proof), destination=dest)
    vm.enqueue(edit("b", "x", 2, "tag_add", AT, "甲", after_intent="a"), destination=dest)
    vm.enqueue(edit("c", "x", 3, "title", AT, "我的標題", after_intent="b"), destination=dest)
    action, value = ("title", "他端標題") if overlap else ("tag_add", "乙")
    vm.submit(edit("other", "x", 1, action, AT, value, base_event=proof), destination=dest)
    results = vm.resume()
    assert results["a"]["receipt"]["rev"] == 3 and results["b"]["receipt"]["rev"] == 4
    detail = vm.read("detail", id="x")
    if overlap:
        assert results["c"]["status"] == "conflict" and detail["title"] == "他端標題"
        (draft,) = vm.failures_page()["items"]
        assert draft["authority"]["value"] == "他端標題" and draft["original"]["value"] == "我的標題"
    else:
        assert results["c"]["receipt"]["rev"] == 5 and detail["title"] == "我的標題"
        assert set(detail["tags"]) == {"甲", "乙"}


def test_finish_subsumes_progress_but_tag_and_lifecycle_conflicts_remain(vm):
    dest = vm.destination
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    for iid, action, value in [
        ("add", "tag_add", "甲"),
        ("remove", "tag_remove", "甲"),
        ("other", "tag_add", "乙"),
        ("done", "finish", None),
        ("pct", "progress", 30),
    ]:
        vm.enqueue(edit(iid, "x", 1, action, AT, value, base_event=proof), destination=dest)
    assert [r["status"] for r in vm.resume().values()] == ["applied", "conflict", "applied", "applied", "applied"]
    assert vm.read("detail", id="x")["read_progress_pct"] == 100
    for action in ("delete", "restore"):
        basis = vm.read("basis", id="x")
        vm.submit(edit(action, "x", basis["base_rev"], action, AT, base_event=basis["base_event"]), destination=dest)
    draft = edit("edit", "x", 1, "note", AT, "原稿", base_event=proof)
    assert vm.submit(draft, destination=dest)["status"] == "conflict"
    assert vm.read("detail", id="x")["note"] == ""
    assert [r["authority"]["action"] for r in vm.failures_page()["items"]] == ["tag_add", "restore"]


@pytest.mark.parametrize("enriched", [False, True])
def test_independent_queued_fields_keep_their_proofs_and_survive_restore(tmp_path, enriched):
    src = tmp_path / "source"
    call(src, "init")
    with opened(src) as vm:
        dest = vm.destination
        vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
        proof = vm.read("basis", id="x")["base_event"]
        changes = [("starred", True), ("title", "自訂"), ("tag_add", "甲"), ("archived", True), ("note", "筆記")]
        for action, value in changes:
            vm.enqueue(edit(action, "x", 1, action, AT, value, base_event=proof), destination=dest)
        if enriched:
            doc = dict(kind="metadata", origin="publisher", rights="metadata", obtained_at_ms=AT, title="Publisher")
            assert vm.evidence("ev", "x", 1, "document", doc, observed_ms=AT)["status"] == "applied"
            # Stale background work is not a user's failed draft.
            assert vm.evidence("old", "x", 1, "document", doc, observed_ms=AT)["status"] == "conflict"
            assert not vm.failures_page()["items"]
        results = vm.resume()
        assert [r["status"] for r in results.values()] == ["applied"] * 5
        for action, _ in changes:
            event = decode(vm.feed.execute("SELECT event FROM dispatch WHERE intent=?", (action,)).fetchone()[0])
            receipt = results[action]["receipt"]
            assert sync.matches(event, receipt) and sync.deliver(vm.authority, vm.scope, event) == receipt
            assert not sync.matches(event, dict(receipt, rev=receipt["rev"] + 1))
            if receipt["rev"] > 2:
                assert receipt["previous_rev"] == receipt["rev"] - 1
                assert not sync.matches(event, dict(receipt, previous_rev=True))
                assert not sync.matches(event, {k: v for k, v in receipt.items() if k != "previous_rev"})
        assert not vm.resume() and vm.read("state")["unresolved_failures"] == 0
    dst = tmp_path / "restored"
    activate(dst, cut(src, tmp_path / "fields.okvm"))
    with opened(dst) as vm:
        item = vm.read("detail", id="x")
        assert item["starred"] and item["archived"] and item["tags"] == ["甲"]
        assert item["title"] == "自訂" and item["note"] == "筆記" and not item["conflicts"]
        assert item["rev_seq"] == 6 + enriched


def test_failed_drafts_are_private_and_survive_ack_and_restore(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "target"
    call(src, "init")
    with opened(src) as vm:
        dest = vm.destination
        vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
        proof = vm.read("basis", id="x")["base_event"]
        for action in ("note", "title"):
            vm.enqueue(edit(action, "x", 1, action, AT, "PRIVATE-" + action, base_event=proof), destination=dest)
        vm.submit(edit("del", "x", 1, "delete", AT, base_event=proof), destination=dest)
        vm.enqueue(edit("bad", "y", 0, "save", AT, {"note": "", "title": "PRIVATE-bad"}), destination=dest)
        vm.enqueue(edit("child", "y", 1, "note", AT, "PRIVATE-child", after_intent="bad"), destination=dest)
    page = call(src, "recover")
    assert page["results"] == {
        "note": "tombstone",
        "title": "tombstone",
        "bad": "rejected",
        "child": "blocked_dependency",
    }
    assert not call(src, "recover")["results"] and not call(src, "pending")["items"]
    state = call(src, "status")
    assert state["unresolved_failures"] == 4 and state["pending"]["total"] == 0
    assert "PRIVATE" not in encode([state, page, call(src, "library")])
    with opened(src) as vm:
        basis = vm.read("basis", id="x")
        restore = edit("undo", "x", basis["base_rev"], "restore", AT, base_event=basis["base_event"])
        assert vm.submit(restore, destination=vm.destination)["status"] == "applied"
        assert vm.read("detail", id="x")["note"] == vm.read("detail", id="x")["title"] == ""
    drafts = call(src, "failures")
    assert [d["original"]["value"] for d in drafts["items"]] == [
        "PRIVATE-note",
        "PRIVATE-title",
        {"note": "", "title": "PRIVATE-bad"},
        "PRIVATE-child",
    ]
    assert "_destination" not in encode(drafts)
    with pytest.raises(Invalid, match="confirmation_required"):
        call(src, "ack-failure", "note")
    assert call(src, "failures") == drafts
    for _ in range(2):
        assert call(src, "ack-failure", "note", "--confirm")["acknowledged"]
    activate(dst, cut(src, tmp_path / "drafts.okvm"))
    assert call(dst, "failures")["items"] == drafts["items"][1:]
    assert call(dst, "status")["unresolved_failures"] == 3
    with opened(dst) as vm:
        assert vm.submit(drafts["items"][0]["original"], destination=vm.destination)["status"] == "tombstone"
        assert vm.read("state")["unresolved_failures"] == 3


def test_failed_drafts_paging_and_refusal(vm):
    dest = vm.destination
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    refused = edit("refused", "x", 1, "starred", AT, True, base_event=proof, batch_id="missing")
    vm.enqueue(refused, destination=dest)
    assert vm.resume()["refused"] == {"status": "refused", "reason": "not_planned"}
    for n in range(100):
        vm.enqueue(edit(f"bad-{n}", "x", 1, "title", AT, [n], base_event=proof), destination=dest)
    assert len(vm.resume()) == 100 and vm.read("state")["unresolved_failures"] == 101
    page = vm.failures_page()
    assert len(page["items"]) == 100 and page["items"][0]["original"] == refused
    with pytest.raises(Invalid, match="missing_failure"):
        vm.acknowledge_failure("save", confirm=True)
    vm.acknowledge_failure("refused", confirm=True)
    last = vm.failures_page(after_row=page["next_row"])
    assert last["next_row"] is None and [r["intent_id"] for r in last["items"]] == ["bad-99"]
    assert vm.read("state")["unresolved_failures"] == 100


@pytest.mark.parametrize(
    ("action", "first", "second"),
    [
        ("note", "他端", "本機"),
        ("title", "他端", "本機"),
        ("starred", True, False),
        ("archived", True, False),
    ],
)
def test_conflict_keeps_both_values_even_after_another_edit(vm, action, first, second):
    dest = vm.destination
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    draft = edit("mine", "x", 1, action, AT, second, base_event=proof)
    vm.enqueue(draft, destination=dest)
    vm.submit(edit("theirs", "x", 1, action, AT, first, base_event=proof), destination=dest)
    result = vm.resume()["mine"]
    assert result["status"] == "conflict"
    proof = vm.read("basis", id="x")["base_event"]
    vm.submit(edit("later", "x", 2, action, AT, second, base_event=proof), destination=dest)
    (failure,) = vm.failures_page()["items"]
    assert failure["original"] == draft and failure["authority"]["value"] == first
    assert vm.submit(draft, destination=dest) == result
    assert vm.read("state")["unresolved_failures"] == 1


def test_recovery_never_grants_source_consent(tmp_path):
    src = tmp_path / "source"
    call(src, "init")
    with opened(src) as vm:
        i = dict(
            v=1,
            intent_id="source",
            stream="source",
            action="subscribe",
            observed_ms=AT,
            kind="rss",
            target="https://example.org/feed",
        )
        with pytest.raises(db.Invalid, match="not_queueable"):
            vm.enqueue(i, destination=vm.destination)
        with vm.feed:
            vm.feed.execute("INSERT INTO intents VALUES(?,?,NULL)", ("source", db.encode(i)))
        assert not vm.resume() and vm.pending()["authorization_required"] == 1
        assert vm.sources() == []


def test_conflict_and_cursor_rollback_together(tmp_path):
    src = tmp_path / "source"
    call(src, "init")
    with opened(src) as vm:
        vm.submit(edit("save", "x", 0, "save", AT, {"note": "initial"}))
        vm.submit(edit("edit", "x", 1, "note", AT, "first"))
        vm.authority.execute("""CREATE TRIGGER fail BEFORE UPDATE OF receipt ON inbox
                                BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            vm.submit(edit("conflict", "x", 1, "note", AT, "second"))
        assert not vm.read("detail", id="x")["conflicts"] and vm.read("state")["change_cursor"] == 2
        vm.authority.execute("DROP TRIGGER fail")
        assert vm.resume()["conflict"]["status"] == "conflict"
        assert vm.read("state")["change_cursor"] == 3 and not vm.resume()


def test_only_pending_at_the_cut_can_cross_a_generation(tmp_path):
    a, b, restored = tmp_path / "a", tmp_path / "b", tmp_path / "restored"
    call(a, "init")
    call(b, "init")
    activate(restored, cut(a, tmp_path / "empty.okvm"))
    assert call(restored, "blank")["blank"]
    with opened(a) as vm:
        intent = edit("late", "late-item", 0, "save", AT, {"note": "private"})
        vm.enqueue(intent, destination=vm.destination)
        late = vm.feed.execute("SELECT * FROM intents").fetchone()
    for folder in (b, restored):
        with opened(folder) as vm:
            with vm.feed:
                vm.feed.execute("INSERT INTO intents VALUES(?,?,?)", tuple(late))
            with pytest.raises(db.Invalid, match="resync_required"):
                vm.resume()
            assert vm.read("library")["total"] == 0
            assert vm.feed.execute("SELECT count(*) FROM dispatch").fetchone()[0] == 0


def test_candidate_vote_can_be_withdrawn_once_after_promotion(tmp_path):
    folder = tmp_path / "source"
    call(folder, "init")
    with opened(folder) as vm:
        card = seed(vm, AT)
        vm.submit(on_card("show", card, "exposure", AT + 1))
        vote = vm.submit(on_card("down", card, "dislike", AT + 2))
        vm.submit(on_card("keep", card, "save", AT + 3))
        # Before undo, dislike alone still hides the promoted item after exposure expires.
        due = AT + 1 + worker.DAY
        assert card["id"] in signals.history(vm.feed, due).hidden_ids
        assert signals.metrics(vm.feed, AT + 4)["baseline"]["dislike"] == 1
        undo = on_card("undo", card, "retract", AT + 4, target=vote["event_id"])
        with pytest.raises(ValueError, match="inactive_signal"):
            vm.submit(dict(undo, target="unknown"))
        result = vm.submit(undo)
        assert result["status"] == "applied" and vm.submit(undo) == result
        with pytest.raises(ValueError, match="inactive_signal"):
            vm.submit(dict(undo, intent_id="twice"))
        metrics = signals.metrics(vm.feed, AT + 5)["baseline"]
        assert "dislike" not in metrics and metrics["withdrawn"] == metrics["exposures"] == 1
        assert card["id"] in signals.history(vm.feed, due - 1).hidden_ids
        assert card["id"] not in signals.history(vm.feed, due).hidden_ids
        assert vm.read("library")["total"] == 1
        assert vm.feed.execute("SELECT count(*) FROM events WHERE action='retract'").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("first", "second", "progress"),
    [
        *(
            (pair, pair, 0)
            for pair in [
                ("starred", True),
                ("starred", False),
                ("archived", True),
                ("tag_add", "甲"),
                ("tag_remove", "甲"),
                ("note", "相同"),
                ("title", "相同"),
                ("like", None),
                ("skip", None),
                ("dislike", None),
                ("read", None),
            ]
        ),
        (("finish", None), ("finish", None), 100),
        (("finish", None), ("read", None), 100),
        (("read", None), ("finish", None), 100),
        (("progress", 80), ("progress", 50), 80),
        (("progress", 30), ("progress", 40), 40),
        (("progress", 80), ("finish", None), 100),
    ],
)
def test_concurrent_convergent_edits_are_replayable(vm, first, second, progress):
    dest = vm.destination
    vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    for iid, (action, value) in zip(("one", "two"), (first, second), strict=True):
        vm.enqueue(edit(iid, "x", 1, action, AT, value, base_event=proof), destination=dest)
    results = vm.resume()
    assert [r["status"] for r in results.values()] == ["applied", "applied"]
    event = decode(vm.feed.execute("SELECT event FROM dispatch WHERE intent='two'").fetchone()[0])
    receipt = results["two"]["receipt"]
    assert sync.matches(event, receipt) and sync.deliver(vm.authority, vm.scope, event) == receipt
    detail = vm.read("detail", id="x")
    assert detail["rev_seq"] == 3 and detail["read_progress_pct"] == progress
    assert not detail["conflicts"] and not vm.failures_page()["items"]
    assert all(count == 1 for count in vm.read("profile")["behavior"]["counts"].values())
    assert not vm.resume()


def test_conflict_skips_only_independent_edits_across_restore(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    call(src, "init")
    with opened(src) as vm:
        dest = vm.destination
        vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK}), destination=dest)
        proof = vm.read("basis", id="x")["base_event"]
        draft = edit("n", "x", 1, "note", AT, "我的", base_event=proof)
        vm.enqueue(draft, destination=dest)
        vm.enqueue(edit("tag", "x", 2, "tag_add", AT, "甲", after_intent="n"), destination=dest)
        vm.enqueue(edit("star", "x", 3, "starred", AT, True, after_intent="tag"), destination=dest)
        vm.enqueue(edit("again", "x", 4, "note", AT, "後稿", after_intent="star"), destination=dest)
        vm.enqueue(edit("direct", "x", 2, "note", AT, "依賴稿", after_intent="n"), destination=dest)
        vm.enqueue(edit("archive", "x", 3, "archived", AT, True, after_intent="direct"), destination=dest)
        vm.enqueue(edit("delete", "x", 2, "delete", AT, after_intent="n"), destination=dest)
        vm.enqueue(edit("late-delete", "x", 4, "delete", AT, after_intent="star"), destination=dest)
        vm.submit(edit("other", "x", 1, "note", AT, "他端", base_event=proof), destination=dest)
        assert vm.submit(draft, destination=dest)["status"] == "conflict"
    activate(dst, cut(src, tmp_path / "queue.okvm"))
    with opened(dst) as vm:
        results = vm.resume()
        assert results["tag"]["status"] == results["star"]["status"] == "applied"
        assert results["direct"]["status"] == results["delete"]["status"] == "blocked_dependency"
        assert results["late-delete"]["status"] == "blocked_dependency"
        assert results["archive"]["status"] == "applied"
        assert results["again"]["status"] == "conflict"
        item = vm.read("detail", id="x")
        assert item["note"] == "他端" and item["starred"] and item["tags"] == ["甲"]
        failures = vm.failures_page()["items"]
        assert item["archived"]
        assert [f["intent_id"] for f in failures] == ["n", "again", "direct", "delete", "late-delete"]
        assert failures[0]["original"] == draft and failures[0]["authority"]["value"] == "他端"
        assert not vm.resume() and vm.pending()["total"] == 0


def test_conflict_and_delayed_star_feedback_survive_handoff(tmp_path):
    src, dst, path = tmp_path / "old", tmp_path / "new", tmp_path / "cut.okvm"
    call(src, "init")
    with opened(src) as vm:
        dest, scope = vm.destination, vm.scope
        vm.submit(edit("save", "x", 0, "save", AT, {"url": LINK, "title": "Test"}), destination=dest)
        card = vm.deck("batch", now=AT)["items"][0]
        basis = vm.read("detail", id="x")
        note = edit("note", "x", basis["rev_seq"], "note", AT, "我的", base_event=basis["base_event"])
        star = edit("star", "x", 2, "starred", AT + 1, True, after_intent="note", batch_id="batch")
        vm.enqueue(note, destination=dest)
        vm.enqueue(star, destination=dest)
        vm.submit(dict(note, intent_id="other", value="他端"), destination=dest)
        first = vm.resume()
        assert first["note"]["status"] == "conflict"
        receipt = first["star"]["receipt"]
        assert receipt["previous_rev"] == 2 and receipt["rev"] == 3
        assert vm.pending()["pending_reflection"] == 1 and not vm.resume()
        vm.submit(on_card("view", card, "exposure", AT + 2), destination=dest)
    handoff = call(src, "handoff", path)
    with pytest.raises(Invalid, match="handoff_read_only"):
        call(src, "recover")
    activate(dst, (path, scope, handoff["sha256"]))
    with opened(dst) as vm:
        assert vm.resume() == {"star": {**first["star"], "reflection": "before_exposure"}}
        state = vm.read("state")
        assert state["pending"]["total"] == 0 and state["unresolved_failures"] == 2
        conflict, feedback = vm.failures_page()["items"]
        assert conflict["original"] == note and conflict["authority"]["value"] == "他端"
        assert feedback == {"intent_id": "star", "original": star, "status": "refused", "reason": "before_exposure"}
        vm.acknowledge_failure("star", confirm=True)
        assert vm.failures_page()["items"] == [conflict] and not vm.resume()
        assert vm.read("receipt", event_id=receipt["event_id"])["receipt"] == receipt
        item = vm.read("detail", id="x")
        assert item["rev_seq"] == 3 and item["starred"] and item["note"] == "他端"
    assert call(src, "status")["pending"]["pending_reflection"] == 1


def test_skipped_conflict_cannot_hide_a_second_concurrent_field(vm):
    dest = vm.destination
    vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    vm.enqueue(edit("n", "x", 1, "note", AT, "我的", base_event=proof), destination=dest)
    vm.enqueue(edit("t", "x", 2, "tag_add", AT, "甲", after_intent="n"), destination=dest)
    vm.enqueue(edit("a", "x", 3, "title", AT, "我的標題", after_intent="t"), destination=dest)
    vm.enqueue(edit("b", "x", 4, "starred", AT, True, after_intent="a"), destination=dest)
    vm.submit(edit("note", "x", 1, "note", AT, "他端", base_event=proof), destination=dest)
    vm.submit(
        edit("title", "x", 2, "title", AT, "他端標題", base_event=vm.read("basis", id="x")["base_event"]),
        destination=dest,
    )
    assert [r["status"] for r in vm.resume().values()] == ["conflict", "applied", "conflict", "applied"]
    assert vm.read("detail", id="x")["title"] == "他端標題"
    assert [f["authority"]["value"] for f in vm.failures_page()["items"]] == ["他端", "他端標題"]


def test_same_value_merge_uses_latest_overlap_without_crossing_restore(vm):
    dest = vm.destination
    vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]

    def submit(iid, action, value=None):
        basis = vm.read("basis", id="x")
        return vm.submit(
            edit(iid, "x", basis["base_rev"], action, AT, value, base_event=basis["base_event"]), destination=dest
        )

    submit("old", "note", "原文")
    submit("new", "note", "新文")
    same = edit("same", "x", 1, "note", AT, "新文", base_event=proof)
    assert vm.submit(same, destination=dest)["status"] == "applied"
    assert vm.submit(dict(same, intent_id="stale", value="原文"), destination=dest)["status"] == "conflict"
    submit("delete", "delete")
    submit("restore", "restore")
    submit("again", "note", "新文")
    assert vm.submit(dict(same, intent_id="across"), destination=dest)["status"] == "conflict"
    assert [f["authority"]["action"] for f in vm.failures_page()["items"]] == ["note", "note"]


def test_corrupted_conflict_proof_cannot_release_an_independent_edit(vm):
    dest = vm.destination
    vm.submit(edit("s", "x", 0, "save", AT, {"url": LINK}), destination=dest)
    proof = vm.read("basis", id="x")["base_event"]
    vm.submit(edit("first", "x", 1, "note", AT, "A", base_event=proof), destination=dest)
    result = vm.submit(edit("second", "x", 1, "note", AT, "B", base_event=proof), destination=dest)
    assert result["status"] == "conflict"
    vm.enqueue(edit("star", "x", 2, "starred", AT, True, after_intent="second"), destination=dest)
    result["receipt"]["sha256"] = "invalid"
    with vm.feed:
        vm.feed.execute("UPDATE intents SET result=? WHERE id='second'", (encode(result),))
    assert vm.resume()["star"]["status"] == "blocked_dependency"
    assert not vm.read("detail", id="x")["starred"]


@pytest.mark.parametrize("source", TARGETS)
@pytest.mark.parametrize(
    "description",
    [
        "Subscribe to see more videos every week!",
        "歡迎訂閱以查看更多開源工具與系統教學影片！",
        "Access Denied: 403 Forbidden in Nginx usually happens when permissions are misconfigured.",
        "Subscribe to read more stories like this.",
    ],
)
def test_contextual_description_keeps_title_through_save(vm, source, description):
    from integrated.evidence import prepare_entry
    from subfeed.parser import parse

    title = "Login - Fix OAuth state mismatch on Safari 18"
    raw = xml(source, (1,)).decode().replace("離線觀測 1", title)
    feed = raw.replace("本期節錄", description).replace("影片描述", description).encode()
    entries, _, _ = parse(policy.source(source, TARGETS[source]), feed, 1)
    (entry,) = entries.values()
    for doc in (entry, prepare_entry(entry | {"excerpt": description, "rights": "excerpt"})):
        assert (doc["title"], doc["excerpt"], doc["quality"], doc["rights"]) == (title, "", "Q1", "metadata")
    vm.submit(intent("add", "source", "subscribe", AT, kind=source, target=TARGETS[source]), authorized=True)
    assert vm.tick(lambda *_: Reply(200, {}, feed), now=lambda: AT)[0]["added"] == 1
    (card,) = vm.deck("initial", now=AT)["items"]
    assert card["quality"] == "Q1" and card["title"] == title
    vm.submit(on_card("show", card, "exposure", AT + 1))
    result = vm.submit(on_card("keep", card, "save", AT + 2))
    assert result["document"]["status"] == "applied"
    saved = vm.read("detail", id=card["id"])
    assert saved["title"] == title and saved["evidence_level"] == "L1"
    assert not saved["content"] and not saved["summary"]


@pytest.mark.parametrize("gate", ["Sign in to continue.", "請先登入才能閱讀全文。", "Checking your browser."])
@pytest.mark.parametrize("first", [True, False])
def test_contextual_description_never_overrides_gate(gate, first):
    from integrated.evidence import prepare_entry
    from subfeed.parser import parse

    promo = "Subscribe to see more videos every week!"
    excerpt = f"{gate} {promo}" if first else f"{promo} {gate}"
    raw = xml("rss", (1,)).decode().replace("本期節錄", excerpt)
    docs, _, _ = parse(policy.source("rss", TARGETS["rss"]), raw.encode(), 1)
    (entry,) = docs.values()
    direct = entry | {"title": "Public preview", "excerpt": excerpt, "rights": "excerpt"}
    for doc in (entry, prepare_entry(direct)):
        assert doc["quality"] == "Q0" and not doc["title"] and not doc["excerpt"]


@pytest.mark.parametrize("gate", ["Login", "Sign in to read this article.", "請先登入才能閱讀全文。"])
def test_contextual_description_checks_sentence_and_length_boundaries(gate):
    from subfeed.parser import parse

    for pad in ("", "additional notes " * 80):
        excerpt = f"Subscribe to see more videos every week! {pad}. {gate}"
        raw = xml("rss", (1,)).decode().replace("本期節錄", excerpt)
        docs, _, _ = parse(policy.source("rss", TARGETS["rss"]), raw.encode(), 1)
        (entry,) = docs.values()
        assert entry["quality"] == "Q0" and not entry["title"] and not entry["excerpt"]


@pytest.mark.parametrize("source", ["rss", "atom"])
@pytest.mark.parametrize("sample", [
    "<pre>Access Denied.</pre>", "<pre>Error: Login required to access API.</pre>",
    "<blockquote>Please sign in to read the full article.</blockquote>",
    "<ol><li>Open console.</li><li>Please sign in to continue.</li><li>Generate a new application.</li></ol>",
    "<ol><li>開啟瀏覽器前往管理後台</li><li>請先登入</li><li>建立部署金鑰並貼回設定檔</li></ol>",
    "<p><code>Access Denied.</code></p>",
])
def test_public_feed_examples_leave_only_prose_at_save(vm, source, sample):
    from subfeed.parser import parse

    first = "This tutorial explains why uploads to the test bucket failed."
    second = "Changing the application permissions resolved the error."
    html = f"<p>{first}</p>{sample}<p>{second}</p>"
    feed = xml(source, (1,)).decode().replace("<summary>", '<summary type="html">')
    data = feed.replace("本期節錄", f"<![CDATA[{html}]]>").encode()
    vm.submit(intent("add", "source", "subscribe", AT, kind=source, target=TARGETS[source]), authorized=True)
    assert vm.tick(lambda *_: Reply(200, {}, data), now=lambda: AT)[0]["added"] == 1
    (card,) = vm.deck("initial", now=AT)["items"]
    assert card["quality"] == "Q2"
    vm.submit(on_card("show", card, "exposure", AT + 1))
    vm.submit(on_card("keep", card, "save", AT + 2))
    saved = vm.read("detail", id=card["id"])
    assert saved["content"] == first + " " + second and saved["evidence_level"] == "L2" and not saved["summary"]
    for gate in ("<p>Become a member to keep reading.</p>", "<p>本篇為付費限定內容。</p>",
                 "<li>Please sign in to read this article.</li>", "<p>Login required.</p>"):
        blocked = data.replace(b"]]>", (gate + "]]>").encode())
        docs, _, _ = parse(policy.source(source, TARGETS[source]), blocked, 1)
        assert next(iter(docs.values()))["quality"] == "Q0"


@pytest.mark.parametrize("text", [
    "In OAuth 2.0, login is required when the refresh token expires or is revoked by the authorization server.",
    "免費版已支援多數基本編輯功能，這個 App 需要登入後才能解鎖進階排版。",
    "新版儀表板大幅降低查詢延遲，登入後可查看更多統計圖表。",
])
def test_public_feed_feature_scope(text):
    from integrated.evidence import prepare_entry
    from subfeed.parser import parse

    src = policy.source("rss", TARGETS["rss"])
    docs, _, _ = parse(src, rss(description=text), 1)
    doc = prepare_entry(next(iter(docs.values())))
    assert doc["quality"] == "Q2" and doc["excerpt"] == text
    for suffix in (" Please sign in to continue.", " 登入後即可閱讀全文。", " This story is for paid members only."):
        assert policy.publisher_fields("Project update", text + suffix) == ("", "")


@pytest.mark.parametrize("mention", [
    'A banner saying "This article is for subscribers only" is a common example in this study.',
    'If you enjoy our free public research, become a member to support our team and keep reading open-access analysis.',
    'The parser recognizes <code>This article is for subscribers only</code> as a signal.',
])
def test_embedded_report_keeps_clean_summary_but_not_real_walls(mention):
    from subfeed.parser import parse

    src = policy.source("rss", TARGETS["rss"])
    raw = rss().decode().replace("<rss ", '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" ')
    original = next(iter(parse(src, raw.encode(), 1)[0].values()))

    def entry(gate):
        body = f"<p>Independent public research on publishing and media subscriptions.</p><p>{mention}</p>{gate}"
        data = raw.replace("</item>", f"<content:encoded><![CDATA[{body}]]></content:encoded></item>")
        return next(iter(parse(src, data.encode(), 1)[0].values()))

    assert entry("") == original and original["quality"] == "Q2"
    for gate in ("<p>付費解鎖剩餘 70% 內容。</p>", "<h3>Keep reading?</h3><div><a href='/join'>Become a member</a></div>",
                 '<aside class="member-gate"><form action="/login"><input type="password"></form></aside>'):
        assert entry("x" * 600 + gate)["quality"] == "Q0"


def test_public_feed_checks_content_even_with_short_summary():
    from subfeed.parser import parse

    src = policy.source("rss", TARGETS["rss"])
    raw = rss().decode().replace("<rss ", '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" ')
    body = "<p>Read the following deployment notes for a working example.</p><pre>Access Denied.</pre>"
    data = raw.replace("</item>", f"<content:encoded><![CDATA[{body}]]></content:encoded></item>")
    for feed in (data, data[:data.index("<description>")] + data[data.index("<content:encoded>"):]):
        entries, _, _ = parse(src, feed.encode(), 1)
        doc = next(iter(entries.values()))
        assert doc["quality"] == "Q2" and "Denied" not in doc["excerpt"]
        gate = "Text. " * 200 + "<p>Create a free account to continue reading.</p>"
        entries, _, _ = parse(src, feed.replace("]]>", gate + "]]>").encode(), 1)
        assert next(iter(entries.values()))["quality"] == "Q0"


@pytest.mark.parametrize("endpoint", [
    "hnrss.org/frontpage?points=100", "blog.example/?feed=rss2&tag=node.js",
    "blog.example/?feed=rss2&tag=c%2B%2B", "blog.example/feed?type=rss",
])
def test_public_feed_selector_preserves_wire_identity(endpoint):
    url = "https://" + endpoint
    assert policy.source("rss", url).url == url
    assert policy.source("rss", url).source_id != policy.source("rss", url.partition("?")[0]).source_id


@pytest.mark.parametrize("endpoint", [
    "evil.example/frontpage?points=100", "hnrss.org/frontpage?points=1&points=2", "hnrss.org/frontpage?points=-1",
    "blog.example/?feed=rss2&tag=node..js", "blog.example/?feed=rss2&tag=c++",
    "blog.example/?feed=rss2&tag=c%252B", "blog.example/feed?type=proxy",
])
def test_public_feed_selector_rejects_ambiguous_values(endpoint):
    with pytest.raises(ValueError, match="feed_query"):
        policy.source("rss", "https://" + endpoint)


def test_release_report_keeps_independent_news_but_not_download_ads():
    title = "Blender 4.2 正式發布：免費下載與 EEVEE Next 新功能解析"
    body = "Blender 4.2 LTS 帶來全新光線追蹤引擎與效能改進，開發者可從官網免費下載最新版本。"
    assert not policy.weak_card("article", LINK, title, body)
    for ad in ("立即免費下載最新版，限時優惠", "Blender 4.2 正式發布，點擊下載", "新增優惠碼，免費下載"):
        assert policy.weak_card("article", LINK, title, ad)


def test_public_share_keeps_original_fields_and_requires_permission(vm):
    url = "https://paper.example/posts/1?gclid=abc-123&ref=rss&source=newsletter&hl=zh-tw"
    vm.submit(edit("keep", "story", 0, "save", AT, {"url": url}))
    with pytest.raises(ValueError, match="output_permission_required"):
        vm.output("share", id="story")
    assert vm.output("share", authorized=True, id="story")["url"] == url
    for index, field in enumerate(("private=1", "ref=other", "hl=en", "gclid=abcd")):
        key = f"extra-{index}"
        vm.submit(edit(key, key, 0, "save", AT, {"url": url + "&" + field}))
        with pytest.raises(ValueError, match="private_parameters"):
            vm.output("share", authorized=True, id=key)
