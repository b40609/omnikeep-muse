"""Run the standalone offline demonstration and the producer-side Space contract audit."""

import argparse
import json
import platform
import socket
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from audit_contract import reconcile, write_csv
from integrated import cli, recovery
from integrated.storage import open_vm
from keepcore import db, sync, views
from keepcore.db import Invalid, decode, digest, encode
from lab import DESCRIPTION, FEED, LINK, PARA, SCOPE, edit, intent, on_card, page, register, rss
from samples import TARGETS, xml
from subfeed import signals, worker
from subfeed.transport import Reply
from verify_release import release_flow


def source_states(vm):
    # Compare every public row with the same source before and after refill/pause.
    states = vm.sources()
    rows = vm.feed.execute("SELECT id,kind,active,gap,status,last_ok,due,failures FROM sources ORDER BY id")
    for state, row in zip(states, rows, strict=True):
        expected = dict(row)
        expected["source_id"] = expected.pop("id")
        for flag in ("active", "gap"):
            assert expected[flag] in (0, 1)
            expected[flag] = expected[flag] == 1
        assert encode(state) == encode(expected)
    return states


def scenario(root):
    samples, actions = [], {}
    folder, second, backup = root / "vm", root / "restore", root / "cut.okvm"
    t = worker.clock() - 2 * worker.DAY
    report = {
        "scope": "synthetic offline Python VM adapter",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "observed_ms": t,
    }
    with open_vm(folder, SCOPE, create=True) as vm:
        empty = {
            "library": vm.read("library"),
            "state": vm.read("state"),
            "profile": vm.read("profile"),
            "sources": source_states(vm),
            "deck": vm.deck("empty", now=t),
            "tags": vm.read("tags"),
            "changes": vm.read("changes"),
            "receipt(event_id)": vm.read("receipt", event_id="unknown"),
        }
        assert empty["library"] == {"total": 0, "items": []} and not empty["state"]["change_cursor"]
        assert not empty["profile"]["weights"] and not empty["sources"] and not empty["deck"]["items"]
        assert empty["receipt(event_id)"] == {"receipt": None, "received": False}
        samples.append(empty)
        source = register(vm, t)
        assert source["state"]["last_ok"] is None and source["state"]["active"] is True
        sid = source["source"]["source_id"]
        for other in ("fern", "sky"):
            register(vm, t, other, f"https://{other}.example/feed")
        samples.append({"source": source["source"], "sources": source_states(vm)})
        actions["登記訂閱"] = "四類合成來源，登記 pending、last_ok 為 null，逐一核對 source_id"

        def fetch(src, headers, limit):
            data = rss() if src.url == FEED else rss("另一測站 " + src.host, src.url + "/1")
            assert not headers and len(data) < limit
            return Reply(200, {"ETag": '"issue-1"'}, data)

        ticks = vm.tick(fetch, now=lambda: t)
        inventory = list(worker.inventory(vm.feed))
        assert len(inventory) == len(ticks) == 3 and all(x["added"] == 1 and x["status"] == "ok" for x in ticks)
        assert vm.read("library")["total"] == 0
        assert all(x["excerpt"] == DESCRIPTION and x["rights"] == "excerpt" for x in inventory)
        samples.append(
            {
                "tick": ticks,
                "inventory": inventory,
                "sources": source_states(vm),
            }
        )
        report["refill"] = {
            "sources": len(ticks),
            "added": len(inventory),
            "saved_before_intent": 0,
            "excerpt_sha256": digest(DESCRIPTION.encode()),
            "fetch_bytes": sum(x["bytes"] for x in ticks),
        }
        actions["補貨"] = "四類來源首輪新增、304 無新增、503 保留上次成功時間，無重疊時 gap 為真"
        deck = vm.deck("candidates", now=t + 1)
        assert deck == vm.deck("candidates", now=t + 2) and signals.metrics(vm.feed, t + 2) == {}
        assert len(deck["items"]) == deck["eligible"] == 3 and all(c["why"] for c in deck["items"])
        card = next(c for c in deck["items"] if c["source"] == sid)
        item = card["id"]
        assert card["url"] == LINK and vm.excerpt("candidates", item, card["revision"]) == DESCRIPTION
        samples.append({"deck": deck})
        actions["取得推薦"] = "空庫 0 張，補貨 3 張，同批重取完全一致，曝光 0"
        actions["開啟候選"] = "核對來源與版本後，節錄和 RSS 逐字相同"
        for c in deck["items"]:
            show = on_card("view-" + str(c["position"]), c, "exposure", t + 3)
            assert vm.submit(show) == vm.submit(show)
        assert signals.metrics(vm.feed, t + 4)["baseline"]["exposures"] == 3
        other = next(c for c in deck["items"] if c["id"] != item)
        assert vm.submit(on_card("other-like", other, "like", t + 4))["status"] == "applied"
        actions["卡片可見"] = "3 筆可見事件各送兩次，僅記 3 次"
        promote = on_card("promote", card, "save", t + 4)
        kept = vm.submit(promote)
        assert kept == vm.submit(promote) and kept["reflection"] == "applied"
        assert kept["receipt"]["rev"] == 1 and kept["document"]["rev"] == 2
        detail = vm.read("detail", id=item)
        assert detail["evidence_level"] == "L2" and detail["content"] == DESCRIPTION and detail["url"] == LINK
        assert not detail["analysis"] and not detail["read"] and not detail["finished"]
        samples.append({"detail": detail, "library": vm.read("library")})
        actions["收藏候選"] = "同 ID 的 save v1、document v2 與重送回執相同"
        actions["開啟已存詳情"] = "L2 節錄、分析 null、已讀及讀完皆 false"
        full = vm.enrich("full", item, 2, LINK, page(), rights="full", observed_ms=t + 5)
        assert full["receipt"]["rev"] == 3
        current = vm.read("detail", id=item)
        assert current["evidence_level"] == "L3" and PARA in current["content"] and current["summary"] is None
        assert not vm.deck("cooling", now=t + 6)["items"]
        t += worker.DAY
        saved = vm.deck("saved", now=t + 6)
        projected = next(c for c in saved["items"] if c["id"] == item)
        assert projected["saved"] and projected["quality"] == "Q3" and projected["revision"] == 3
        assert projected["why"] and projected["cover"] is None and projected["url"] == LINK
        assert projected["published"] == detail["published"]
        samples.append({"deck": saved})
        report["promotion"] = {
            "item_id": item,
            "candidate_revision": card["revision"],
            "steps": [
                {"action": r["action"], "seq": r["seq"], "rev": r["rev"], "sha256": r["sha256"], "level": level}
                for r, level in zip(
                    (kept["receipt"], kept["document"], full["receipt"]), ("L0", "L2", "L3"), strict=True
                )
            ],
            "html_sha256": digest(current["content"].encode()),
            "raw_url": current["url"],
            "canonical": current["canonical_url"],
        }
        report["card"] = projected
        vm.submit(on_card("saved-shown", projected, "exposure", t + 7))
        t += worker.DAY
        feature = "source:" + sid.removeprefix("sub:")

        def weight():
            return round(signals.history(vm.feed, t + 30).preference.get(feature, 0), 6)

        def feedback(iid, rev, action, delta, value=None):
            dest = vm.destination
            seen = vm.read("detail", id=item)
            assert seen["rev_seq"] == rev
            request = edit(iid, item, rev, action, t + delta, value, batch_id="saved", base_event=seen["base_event"])
            result = vm.submit(request, destination=dest)
            assert result == vm.submit(request, destination=dest) and result["reflection"] == "applied"
            return result["receipt"]

        positive = weight()
        dislike = feedback("negative", 3, "dislike", 8)
        negative = weight()
        assert positive > 0 > negative
        assert not any(c["id"] == item for c in vm.deck("hidden", now=t + 9)["items"])
        assert vm.read("library")["total"] == 1
        undo = feedback("undo", 4, "retract", 10, dislike["signal_id"])
        assert undo["withdrawn"] == dislike["signal_id"] and weight() == positive
        like = feedback("liked", 5, "like", 11)
        profile = vm.read("profile")
        assert profile["behavior"]["counts"] == {"like": 1} and profile["weights"] == {}
        actions["喜歡"] = "已存重送只記一次，未存連點回原事件且不收藏"
        actions["不感興趣"] = "已存權重轉負、收藏保留，未存負評也退出推薦"
        actions["撤回滑卡"] = "已存用原 signal_id 恢復權重，未存同批以 target 逐一撤回"
        patched = edit("manual", "@profile", 0, "profile_patch", t + 12, {"set": {feature: 8}, "remove": []})
        assert vm.submit(patched)["receipt"]["rev"] == 1
        updated = vm.read("profile")
        ranked = vm.deck("updated", now=t + 13)
        top = ranked["items"][0]
        assert top["id"] == item and any("明示偏好" in x for x in top["why"])
        assert ranked["arm"] == "personal" and any("回饋" in x for x in top["why"]) and ranked["profile_rev"] == 1
        assert updated["behavior"] == profile["behavior"]
        report["feedback"] = {
            "source_weight_before": positive,
            "after_dislike": negative,
            "after_retract": weight(),
            "like_signal": like["signal_id"],
            "behavior": updated["behavior"],
            "weights": updated["weights"],
            "next_batch": ranked["batch_id"],
            "arm": ranked["arm"],
            "top_item": top["id"],
            "why": top["why"],
            "metrics": signals.metrics(vm.feed, t + 13),
        }
        actions["主題局部更新"] = "明示來源 +8 進入理由，原行為不變"
        samples.append({"profile": updated, "deck": ranked})
        attachment = {"name": "sample.bin", "base64": "YWJj"}
        assert vm.evidence("asset", item, 6, "attachment", attachment, observed_ms=t + 14)["status"] == "applied"
        # Replay the first generation while it is still current. A restored VM must refuse it.
        original_batch = replay_dispatch(vm, samples)
        meta = recovery.snapshot(vm, backup)
        original = vm.read("detail", id=item)
        original_sources = vm.sources()
        metrics = signals.metrics(vm.feed, t + 13)
        original_inventory = list(worker.inventory(vm.feed))

    restored = recovery.restore(backup, second, expected_sha256=meta["sha256"])
    assert restored["bound"] is False
    try:
        with open_vm(second, SCOPE):
            raise AssertionError("restored VM was readable before rebind")
    except Invalid as exc:
        assert str(exc) == "unbound"
    recovery.rebind(second, SCOPE, expected_sha256=meta["sha256"])
    with open_vm(second, SCOPE) as copy:
        check = recovery.snapshot(copy, root / "readback.okvm")
        assert check == meta and copy.read("detail", id=item) == original
        assert copy.sources() == original_sources and copy.read("profile") == updated
        assert signals.metrics(copy.feed, t + 13) == metrics and list(worker.inventory(copy.feed)) == original_inventory
        assert copy.submit(promote) == kept and copy.submit(patched)["receipt"]["rev"] == 1
        assert recovery.snapshot(copy, root / "replayed.okvm") == meta
        report["backup"] = {
            "before": meta,
            "after": check,
            "blocked_before_rebind": True,
            "identical_after_replay": True,
        }
        exercise(copy, item, sid, t + 20, samples, actions)
        report["sync_replay"] = {
            "before_restore": original_batch,
            "after_restore": replay_dispatch(copy, samples, previous=original_batch),
            "old_generation_refused": original_batch,
        }
    with open_vm(root / "feed-cases", SCOPE, create=True) as vm:
        exercise_candidates(vm, t, samples)
    with open_vm(root / "drafts", SCOPE, create=True) as vm:
        exercise_drafts(vm, root / "handoff.okvm", t, samples, actions)
    exercise_contiguous(root / "separate-core", samples)
    field_rows, action_rows = reconcile(samples, actions)
    states = Counter(row["本機範圍"] for row in action_rows)
    report["contract"] = {
        "producer_fields": len(field_rows),
        "actions": len(action_rows),
        "local_actions": states["本機通過"],
        "output_preparation": states["僅準備資料"],
        "host_only": states["宿主未驗"],
        "actual_v5_verified": sum(r["實際 V5"] == "通過" for r in field_rows + action_rows),
    }
    report["release_flow"] = release_flow(root)
    report["ok"] = True
    return report, field_rows, action_rows


def exercise_drafts(vm, path, at, samples, actions):
    """Use an actual editor snapshot, queue, conflict, private review and read-only handoff."""
    dest = vm.destination
    saved = vm.submit(edit("initial", "x", 0, "save", at, {"note": "初稿"}), destination=dest)
    seen = vm.read("detail", id="x")
    assert (seen["rev_seq"], seen["base_event"]) == (saved["receipt"]["rev"], saved["receipt"]["sha256"])
    private_note = "離線原稿"
    draft = edit("mine", "x", seen["rev_seq"], "note", at, private_note, base_event=seen["base_event"])
    vm.enqueue(draft, destination=dest)
    queued = vm.read("state")
    assert queued["sync_generation"] == dest and queued["handoff_id"] is None
    assert queued["pending"]["total"] == 1 and queued["waiting"] == queued["unresolved_failures"] == 0
    samples.append({"detail": seen, "state": queued, "failures": vm.failures_page()})

    # An attachment changes the revision without writing a competing user field.
    asset = {"name": "basis.bin", "base64": "YWJj"}
    assert vm.evidence("basis-asset", "x", 1, "attachment", asset, observed_ms=at)["status"] == "applied"
    delete = dict(draft, intent_id="old-delete", action="delete", value=None)
    assert vm.submit(delete, destination=dest)["status"] == "conflict"
    other = dict(draft, intent_id="theirs", value="對方原稿")
    merged = vm.submit(other, destination=dest)["receipt"]
    assert (merged["base_rev"], merged["previous_rev"], merged["rev"]) == (1, 2, 3)
    result = vm.resume()["mine"]
    assert result["status"] == "conflict"
    state = vm.read("state")
    assert state["pending"]["total"] == 0 and state["unresolved_failures"] == 2
    assert private_note not in encode(state)
    samples.append({"state": state})
    replay_dispatch(vm, samples)

    # Cross the real 100-row boundary without manufacturing a cursor or logging any bodies.
    for n in range(99):
        bad = dict(draft, intent_id=f"refused-{n}", action="starred", value=True, batch_id="absent")
        assert vm.submit(bad, destination=dest)["status"] == "refused"
    page = vm.failures_page()
    assert len(page["items"]) == 100 and page["next_row"] is not None
    mine, deletion = page["items"][:2]
    assert mine["original"] == draft and mine["authority"] == {"action": "note", "value": other["value"], "rev": 3}
    assert deletion["original"] == delete and deletion["authority"] is None
    assert vm.read("state")["unresolved_failures"] == 101
    try:
        vm.acknowledge_failure("mine")
    except Invalid as exc:
        assert str(exc) == "confirmation_required"
    else:
        raise AssertionError("implicit acknowledgement")
    assert vm.failures_page() == page
    ack = vm.acknowledge_failure("mine", confirm=True)
    assert ack == {"intent_id": "mine", "acknowledged": True}
    assert vm.acknowledge_failure("mine", confirm=True) == ack
    assert vm.submit(draft, destination=dest) == result and vm.read("detail", id="x")["note"] == other["value"]
    last = vm.failures_page(after_row=page["next_row"])
    assert last["next_row"] is None and [r["intent_id"] for r in last["items"]] == ["refused-98"]
    samples.extend([{"failures": page}, {"failures": last, "ack_failure": ack}])

    meta = recovery.handoff(vm, path)
    frozen = vm.read("state")
    assert frozen["handoff_id"] == meta["handoff_id"] and frozen["unresolved_failures"] == 100
    assert vm.failures_page()["items"][0] == deletion
    try:
        vm.acknowledge_failure("old-delete", confirm=True)
    except Invalid as exc:
        assert str(exc) == "handoff_read_only"
    else:
        raise AssertionError("acknowledgement on retired VM")
    samples.append({"state": frozen})
    actions["取回失敗原稿"] = "待送清空後保留雙稿，101 筆分頁，唯讀舊機仍可查閱"
    actions["確認失敗原稿"] = "拒絕未確認與唯讀寫入，重複確認只減一筆，重送仍回原回執"


def exercise_contiguous(folder, samples):
    """Only a producer guaranteeing consecutive sequences may enable this core-only mode."""
    db.install(folder, SCOPE, contiguous=True)
    with db.open_store(folder) as core:

        def read(method, **params):
            return views.read(core, SCOPE, method, **params)

        def event(seq, action, value, **extra):
            return dict(
                v=1,
                scope=SCOPE,
                seq=seq,
                event_id=f"ordered-{seq}",
                item_id="ordered",
                base_rev=seq - 1,
                action=action,
                value=value,
                **extra,
            )

        first = event(1, "save", {"note": "範例"})
        second = event(2, "starred", True, after=first["event_id"])
        third = event(3, "archived", True, after=second["event_id"])
        for entry, through in ((first, 1), (third, 1), (second, 3)):
            batch = sync.batch(core, SCOPE, [entry])
            state = read("state")
            receipt = read("receipt", event_id=entry["event_id"])
            assert state["received_through"] == through
            if entry == third:
                assert state["waiting"] == 1 and receipt == {"receipt": None, "received": True}
                assert batch["results"][0]["status"] == "retry_dependency"
            samples.append({"event": entry, "core_state": state, "sync": batch, "receipt(event_id)": receipt})
        resumed = sync.resume(core, SCOPE)
        assert sync.matches(third, resumed["results"][0]) and read("state")["waiting"] == 0
        item = read("detail", id="ordered")
        assert item["starred"] and item["archived"] and item["rev_seq"] == 3
        samples.append({"detail": item, "changes": read("changes")})


def exercise_candidates(vm, at, samples):
    for kind, target in TARGETS.items():
        request = intent(kind, "source", "subscribe", at, kind=kind, target=target)
        result = vm.submit(request, authorized=True)
        assert result["state"]["status"] == "pending" and result["state"]["last_ok"] is None
        assert result["source"]["source_id"] == result["state"]["source_id"]
        samples.append({"source": result["source"]})

    ticks = vm.tick(lambda src, *_: Reply(200, {"ETag": '"one"'}, xml(src.kind, (1,))), now=lambda: at)
    assert len(ticks) == 4 and all(r["added"] == 1 and r["status"] == "ok" for r in ticks)
    docs = list(worker.inventory(vm.feed))
    assert len(docs) == 4 and all(d["published_ms"] == 0 and d["published"] == "" for d in docs)
    deck = vm.deck("atom-only", platform="atom", now=at, limit=1)
    (card,) = deck["items"]
    assert not card["read"] and not card["published"] and card["created"]
    samples.append({"tick": ticks, "sources": source_states(vm), "inventory": docs, "deck": deck})
    assert vm.submit(on_card("shown", card, "exposure", at))["status"] == "applied"
    assert vm.submit(on_card("read", card, "read", at + 1))["status"] == "applied"
    due = at + worker.DAY
    assert not vm.deck("atom-only", platform="atom", now=due - 1, limit=1)["items"]
    assert vm.deck("atom-only", platform="atom", now=due, limit=1) == deck
    # Exercise delayed taps after exposure expires so it cannot mask skip/dislike failures.
    for index, action in enumerate(("like", "skip", "dislike")):
        tapped = due + 3 * index
        result = vm.submit(on_card(action, card, action, tapped))
        again = vm.submit(on_card(action + "-again", card, action, tapped + 1))
        assert result["status"] == "applied" and again == {"status": "duplicate", "event_id": result["event_id"]}
        if action != "like":
            assert not vm.deck("hidden-" + action, platform="atom", now=tapped + 1)["items"]
        undo = on_card("undo-" + action, card, "retract", tapped + 2, target=again["event_id"])
        assert vm.submit(undo)["status"] == "applied"
        assert vm.deck("atom-only", platform="atom", now=tapped + 2, limit=1) == deck
    fresh = vm.deck("next-atom", platform="atom", now=due + 9)
    assert fresh["items"][0]["read"] is True and not vm.read("library")["total"]
    samples.append({"deck": fresh})
    for index, code in enumerate((304, 503), 1):
        now = at + index * worker.DAY + 10
        ticks = vm.tick(lambda *_args, code=code: Reply(code), now=lambda now=now: now)
        expected = "not_modified" if code == 304 else "http_503"
        assert len(ticks) == 4 and all(r["status"] == expected and r["added"] == 0 for r in ticks)
        states = source_states(vm)
        assert all(s["last_ok"] == due + 10 and s["status"] == expected for s in states)
        samples.append({"tick": ticks, "sources": states})
    changed = vm.tick(lambda src, *_: Reply(200, {}, xml(src.kind, (2,))), now=lambda: at + 3 * worker.DAY)
    states = source_states(vm)
    assert len(changed) == 4 and all(r["gap"] is True and r["added"] == 1 for r in changed)
    assert all(s["gap"] is True for s in states) and not vm.read("library")["total"]
    samples.append({"tick": changed, "sources": states})

    # A backend URL is all this interface accepts. A native share handoff is outside this test.
    data = {"request_id": "inbound", "url": LINK}
    destination = vm.destination
    saved = cli.receive(vm, data, destination=destination)
    assert saved["status"] == "saved" and cli.receive(vm, data, destination=destination) == dict(saved, replayed=True)
    assert vm.read("library")["total"] == 1


def exercise(vm, item, sid, at, samples, actions):
    """The remaining local paths on the restored, still disposable copy."""
    destination = vm.destination

    def change(iid, action, value=None, *, subject=item, rev=None, **context):
        if rev != 0:
            basis = vm.read("basis", id=subject)
            assert rev is None or rev == basis["base_rev"]
            rev = basis["base_rev"]
            context["base_event"] = basis["base_event"]
        result = vm.submit(edit(iid, subject, rev, action, at, value, **context), destination=destination)
        assert result["status"] == "applied", (action, result)
        return result["receipt"]

    def detail():
        return vm.read("detail", id=item)

    def denied(method, subject, reason, **params):
        try:
            vm.output(method, id=subject, authorized=True, **params)
        except Invalid as exc:
            assert str(exc) == reason
        else:
            raise AssertionError((method, "unexpected output"))

    link = edit("link", "link", 0, "save", at, {"url": "https://manual.example/path#page"})
    saved = vm.submit(link, destination=destination)
    assert vm.submit(link, destination=destination) == saved and saved["receipt"]["rev"] == 1
    assert vm.read("detail", id="link")["evidence_level"] == "L0"
    actions["手動存連結"] = "重送回原回執，保留 L0 與網址片段"
    private = "私人筆記第一行"
    change("note-only", "save", {"note": private}, subject="note", rev=0)
    assert vm.read("library", q=private)["total"] == 1 and private not in encode(vm.deck("private", now=at))
    note = vm.read("detail", id="note")
    assert note["url"] == note["title"] == note["published"] == "" and note["note"] == private
    denied("share", "note", "no_link")
    samples.append({"detail": note})
    actions["無網址筆記"] = "可搜尋且未洩漏首行"
    change("title", "title", "人工觀測")
    assert detail()["title"] == "人工觀測"
    actions["改標題"] = "人工值優先"
    base = detail()
    change("n1", "note", "保留稿")
    draft = edit("n2", item, base["rev_seq"], "note", at, "衝突稿", base_event=base["base_event"])
    stale = vm.submit(draft, destination=destination)
    assert stale["status"] == "conflict" and detail()["conflicts"][0]["authority"] == "保留稿"
    samples.append({"detail": detail()})
    actions["改筆記"] = "舊版改寫回 conflict，保全兩稿"
    change("resolve", "resolve_note", {"conflict": stale["receipt"]["event_id"], "note": "合併稿"})
    assert not detail()["conflicts"] and detail()["note"] == "合併稿"
    actions["解決筆記衝突"] = "用新事件結案，筆記變合併稿"
    change("tag1", "tag_add", "觀測")
    change("tag2", "tag_add", "研究", after_intent="tag1")
    assert set(detail()["tags"]) == {"觀測", "研究"}
    actions["加標籤"] = "串行新增兩個標籤"
    change("drop-tag", "tag_remove", "研究")
    tags = vm.read("tags")
    assert tags == {"tags": ["觀測"]}
    samples.append({"tags": tags})
    actions["移除標籤"] = "只移除研究"
    before = vm.read("state")
    hits = vm.read("library", q="河岸", tag="觀測")
    pages = [vm.read("library", offset=n, limit=1)["items"][0]["id"] for n in range(3)]
    assert len(set(pages)) == 3 and vm.read("state") == before and hits["total"] == 1 and hits["items"][0]["id"] == item
    actions["搜尋及翻頁"] = "標籤交集命中 1 筆，同切點 3 頁 ID 相異"
    change("open", "read")
    assert detail()["read"] and not detail()["finished"]
    actions["標記已讀"] = "已存不代送讀完。未存曝光冷卻 24 小時，期滿同批保留快照，新批同版已讀且不代存"
    change("whole", "progress", 100)
    assert detail()["read_progress_pct"] == 100 and not detail()["finished"]
    base = vm.read("basis", id=item)
    lower = vm.submit(
        edit("lower", item, base["base_rev"], "progress", at, 99, base_event=base["base_event"]),
        destination=destination,
    )
    assert lower["status"] == "rejected" and detail()["read_progress_pct"] == 100
    actions["更新進度"] = "100% 仍未讀完，倒退至 99 遭拒"
    change("finish", "finish")
    assert detail()["finished"] and detail()["read"]
    actions["明確讀完"] = "已讀、已完成且進度為 100"
    star = change("star", "starred", True, batch_id="saved")
    assert detail()["starred"] and not detail()["archived"]
    assert sum(group.get("starred", 0) for group in signals.metrics(vm.feed, at).values()) == 1
    actions["加星"] = "加星後仍在一般清單"
    change("archive", "archived", True)
    assert not vm.read("library", q="人工觀測")["items"]
    archived = vm.read("library", view="archived")
    assert vm.read("library", view="starred")["items"] == archived["items"] != []
    samples.append({"detail": detail(), "library": archived})
    actions["封存"] = "封存和星號區均命中，一般清單排除"
    change("unarchive", "archived", False)
    assert vm.read("library", q="人工觀測")["total"] == 1
    actions["取消封存"] = "回到一般清單"
    change("unstar", "starred", False, batch_id="saved", target=star["signal_id"])
    assert not detail()["starred"] and "like" in detail()["feedback"]
    assert all("starred" not in group for group in signals.metrics(vm.feed, at).values())
    actions["取消星號"] = "指定原加星 ID，同批星號已撤，喜歡仍在"
    skipped = change("later", "skip")
    until = detail()["cooldown_until_ms"]
    assert abs(until - worker.clock() - worker.DAY) < 5000
    assert item not in {x["id"] for x in vm.deck("cool", now=until - 1)["items"]}
    assert item in {x["id"] for x in vm.deck("after", now=until)["items"]}
    change("cancel-skip", "retract", skipped["signal_id"])
    actions["跳過"] = "已存冷卻 24 小時，到期可見。未存跳過可撤回"
    analysis = {
        "summary": "觀測水位",
        "detail": "比較兩站測量條件",
        "quotes": [PARA],
        "content_rev": detail()["content_rev"],
    }
    assert (
        vm.evidence("analysis", item, detail()["rev_seq"], "analysis", analysis, observed_ms=at)["status"] == "applied"
    )
    assert detail()["summary"] == analysis["summary"] and detail()["analysis"] == analysis
    samples.append({"detail": detail(), "library": vm.read("library"), "deck": vm.deck("analyzed", now=at)})
    share = vm.output("share", id=item, authorized=True)
    download = vm.output("download", id=item, authorized=True)
    asset = vm.output("attachment", id=item, name="sample.bin", authorized=True)
    assert share == {"url": LINK, "title": "人工觀測"} and asset["base64"] == "YWJj"
    assert download["media_type"] == "text/plain; charset=utf-8"
    assert download["text"] == "\n\n".join(["人工觀測", LINK, "合併稿", detail()["content"]])
    samples.append({"share": share, "download": download, "attachment": asset})
    actions.update(
        {
            "分享出去": "只準備原網址和標題，無網址及刪除後拒絕",
            "文字下載": "比對 UTF-8 文字區塊及順序",
            "附件下載": "解碼比對 3 位元組與清冊摘要",
            "接收系統分享": "合成網址收件重送只存一次，未驗原生分享、喚醒及權限",
        }
    )
    base = vm.read("basis", id=item)
    tombstone = change("trash", "delete")
    deleted = detail()
    assert set(deleted) == {"id", "lifecycle_status", "rev_seq"} and deleted["lifecycle_status"] == "deleted"
    denied("share", item, "deleted")
    denied("download", item, "deleted")
    denied("attachment", item, "missing_attachment", name="sample.bin")
    assert vm.read("tags")["tags"] == [] and item not in {x["id"] for x in vm.deck("analyzed", now=at)["items"]}
    late = edit("late", item, tombstone["rev"] - 1, "title", at, "late", base_event=base["base_event"])
    assert vm.submit(late, destination=destination)["status"] == "tombstone"
    actions["列標籤"] = "刪除後不列唯一標籤"
    actions["刪除"] = "只回墓碑三欄，撤下舊卡，拒絕晚到修改"
    change("restore", "restore", rev=tombstone["rev"])
    assert detail()["title"] == "人工觀測"
    actions["復原"] = "用同一墓碑版本復原"
    samples.append({"detail(deleted)": deleted})
    pause = intent("pause", "source", "set_active", at, source_id=sid, expected=True, active=False, epoch=0)
    assert vm.submit(pause, destination=destination)["state"]["status"] == "paused"
    assert not any(d["source"] == sid for d in worker.inventory(vm.feed)) and detail()["saved"]
    samples.append({"sources": source_states(vm)})
    actions["暫停訂閱"] = "來源離開有效庫，已存項仍可查"
    wake = intent("restart", "source", "set_active", at + 1, source_id=sid, expected=False, active=True, epoch=1)
    assert vm.submit(wake, authorized=True, destination=destination)["state"]["status"] == "pending"
    vm.submit(pause, destination=destination)
    assert next(s for s in vm.sources() if s["source_id"] == sid)["active"]
    samples.append({"sources": source_states(vm)})
    actions["恢復訂閱"] = "重新驗權，重送舊暫停不反轉"
    profile = vm.read("profile")
    topic_base = vm.read("basis", id="@profile")
    patch_value = {"set": {"topic:河岸": 2}, "remove": []}
    change("topic", "profile_patch", patch_value, subject="@profile", rev=profile["rev"])
    stale_topic = edit(
        "older-topic",
        "@profile",
        profile["rev"],
        "profile_patch",
        at,
        {"set": {}, "remove": ["topic:河岸"]},
        base_event=topic_base["base_event"],
    )
    assert vm.submit(stale_topic, destination=destination)["status"] == "conflict"
    amended = vm.read("profile")
    assert amended["weights"] == profile["weights"] | patch_value["set"]
    assert amended["behavior"] == profile["behavior"]
    samples.append({"profile": amended})
    change(
        "replace",
        "profile_replace",
        amended | {"weights": {"topic:河岸": 5}, "behavior": {}},
        subject="@profile",
        rev=amended["rev"],
    )
    assert vm.read("profile")["behavior"] == profile["behavior"] and vm.read("profile")["weights"] == {"topic:河岸": 5}
    actions["明示匯入"] = "只換明示規則，行為統計不變"
    job = change("find", "discovery_request", {"platform": sid}, subject="@discovery", rev=0)
    jid = job["job_id"]
    pending = vm.read("job", job_id=jid)
    assert pending["result"] is None and pending["job_status"] == "pending"
    actions["要求探索"] = "收件 pending，結果 null"
    lease = sync.claim(vm.authority, SCOPE, jid)
    running = vm.read("job", job_id=jid)
    assert running["result"] is None and running["job_status"] == "running"
    sync.complete(vm.authority, SCOPE, jid, lease["lease_rev"], [])
    done = vm.read("job", job_id=jid)
    assert done["result"] == [] and done["job_status"] == "complete"
    assert [j["rev"] for j in (pending, running, done)] == [1, 2, 3]
    actions["查探索"] = "同一工作 pending、running、complete 逐版讀回，完成才回空陣列"
    samples.extend(
        [
            {"job": pending},
            {"job": running},
            {
                "job": done,
                "receipt(event_id)": vm.read("receipt", event_id=jid),
                "state": vm.read("state"),
                "changes": vm.read("changes", limit=100),
            },
        ]
    )


def replay_dispatch(vm, samples, *, previous=0):
    """Check actual batch responses without changing the generation on any stored event."""
    events, receipts = [], []
    for row in vm.feed.execute("SELECT event,receipt FROM dispatch ORDER BY seq"):
        event, result = decode(row[0]), decode(row[1])
        if len(events) >= previous:
            assert event["sync_generation"] == vm.destination
        if result["status"] == "applied":
            assert sync.matches(event, result)
        assert vm.read("receipt", event_id=event["event_id"])["receipt"] == result
        events.append(event)
        receipts.append(result)
    before = vm.read("state")
    replay = sync.batch(vm.authority, SCOPE, events)
    assert vm.read("state") == before and len(events) > previous
    assert replay["results"][:previous] == [
        {"index": i, "status": "refused", "reason": "resync_required"} for i in range(previous)
    ]
    assert replay["results"][previous:] == receipts[previous:]
    if previous:
        assert {r["status"] for r in receipts} == {"applied", "conflict", "tombstone", "rejected"}
    samples.extend({"event": event} for event in events[previous:])
    samples.append({"sync": replay})
    return len(events) - previous


def run():
    if not __debug__:
        raise RuntimeError("verification requires Python assertions")
    with (
        TemporaryDirectory() as root,
        patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS")),
    ):
        return scenario(Path(root))


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--out", type=Path, help="new evidence directory only")
    args = cli.parse_args()
    report, fields, actions = run()
    data = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode()
    if args.out:
        args.out.mkdir(exist_ok=False)
        (args.out / "e2e.json").write_bytes(data)
        write_csv(args.out / "fields.csv", fields)
        write_csv(args.out / "actions.csv", actions)
        write_csv(args.out / "differences.csv", [row for row in fields if row["映射"] != "直取"])
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    main()
