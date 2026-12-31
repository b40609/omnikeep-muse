"""Run all private adapter actions against a disposable RC5 VM. Record field shapes, never original data."""

import argparse
import base64
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import audit_contract as audit
from integrated import cli, space
from integrated.storage import bound, open_vm
from keepcore import db
from lab import DESCRIPTION, FEED, LINK, PARA, page, rss
from subfeed import worker
from subfeed.transport import Reply

HERE = Path(__file__).resolve().parent
ACTIONS = {
    "取得推薦": "deck",
    "卡片可見": "exposure",
    "開啟已存詳情": "detail",
    "開啟候選": "excerpt",
    "標記已讀": "read",
    "更新進度": "progress",
    "明確讀完": "finish",
    "手動存連結": "save_link",
    "無網址筆記": "save_note",
    "收藏候選": "promote",
    "改標題": "title",
    "改筆記": "note",
    "解決筆記衝突": "resolve_note",
    "取回失敗原稿": "failures_page",
    "確認失敗原稿": "acknowledge_failure",
    "加標籤": "tag_add",
    "移除標籤": "tag_remove",
    "加星": "star",
    "取消星號": "unstar",
    "封存": "archive",
    "取消封存": "unarchive",
    "搜尋及翻頁": "library",
    "列標籤": "tags",
    "刪除": "delete",
    "復原": "restore",
    "喜歡": "swipe_like",
    "跳過": "swipe_skip",
    "不感興趣": "swipe_dislike",
    "撤回滑卡": "swipe_reset",
    "登記訂閱": "subscribe",
    "暫停訂閱": "pause",
    "恢復訂閱": "resume",
    "補貨": "tick",
    "主題局部更新": "profile_patch",
    "明示匯入": "profile_replace",
    "要求探索": "discovery_request",
    "查探索": "job",
    "分享出去": "share",
    "文字下載": "download",
    "附件下載": "attachment",
    "接收系統分享": "receive",
}
INTERNAL = {"event", "sync", "receipt(event_id)", "inventory[]"}


def entry_mode(op):
    return "request" if op in space.QUERIES | space.OUTPUTS | {"failures_page", "acknowledge_failure"} else "enqueue"


def shapes(records):
    keys = {}
    for record in records:
        for key, value in record.items():
            keys.setdefault(key, set()).add(audit.TYPES[type(value)])
    return " / ".join(f"{key} ({'|'.join(sorted(types))})" for key, types in sorted(keys.items()))


def worksheets(samples, observed):
    events = {x["event_id"]: x for x in audit.values(samples, "event", {})}
    fields, actions = [], []
    for i, row in enumerate(audit.read("FIELDS.csv"), 1):
        path = row["來源欄"]
        projected = path.replace("sources.id", "sources.source_id").replace("sources.", "sources[].")
        root, rest = projected.split(".", 1)
        items = audit.values(samples, projected, events)
        expected = audit.MAPPINGS.get(path, (row["合成樣本型別"], ""))[0].split(" / ")
        if path.endswith(".cover"):
            expected.append("object")
        types = {audit.TYPES[type(x)] for x in items}
        allowed = set(expected) | ({"integer"} if "number" in expected else set())
        assert items and types <= allowed, (path, types, allowed)
        if root in INTERNAL:
            route = f"{audit.PRODUCERS[root]}.{rest}"
            if root == "sync":
                route = "VM.read('receipt').receipt." + rest.removeprefix("results[].")
            scope = "VM 內部核對"
        else:
            route = "data." + projected.replace("detail(deleted)", "detail")
            scope = "轉接回應"
        fields.append(
            {
                "編號": f"F{i:03}",
                "來源欄": path,
                "轉接路徑": route,
                "範圍": scope,
                "實測型別": " / ".join(sorted(types)),
                "觀察次數": len(items),
                "null": sum(x is None for x in items),
                "空字串": items.count(""),
                "空陣列": items.count([]),
                "false": sum(x is False for x in items),
                "原生V5": "待驗",
            }
        )
    for i, row in enumerate(audit.read("ACTIONS.csv"), 1):
        name = row["定版意圖"]
        op = ACTIONS[name]
        samples_for_op = observed[op]
        assert samples_for_op
        mode = entry_mode(op)
        actions.append(
            {
                "編號": f"A{i:02}",
                "定版意圖": name,
                "轉接入口": mode,
                "op": op,
                "目的端": row["目的端方法或動詞"],
                "本機成功次數": len(samples_for_op),
                "宿主另行授權": "是" if any(grant for _, _, grant in samples_for_op) else "否",
                "payload 鍵與型別": shapes(p for p, _, _ in samples_for_op),
                "回應鍵與型別": shapes(result for _, result, _ in samples_for_op),
                "原生V5": "待驗",
            }
        )
    assert len({r["來源欄"] for r in fields}) == len(fields) == 213
    assert len({r["op"] for r in actions}) == len(actions) == len(ACTIONS) == 41
    return fields, actions


def scenario(folder, *, javascript=False):
    cli.initialize(folder)
    scope = bound(folder)
    with open_vm(folder, scope) as vm:
        destination = vm.destination

    def deliver(entry, grant):
        return space.call(folder, scope, entry, granted=grant, fetch=lambda *_: Reply(200, {}, rss()))

    if not javascript:
        return exercise(folder, scope, destination, lambda entry, grant, status: deliver(entry, grant)["data"])

    with subprocess.Popen(
        ["node", "muse/contract.mjs"],
        cwd=HERE,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as node:
        incoming, outgoing = node.stdout, node.stdin
        assert incoming is not None and outgoing is not None
        print(db.encode({"destination": destination}), file=outgoing, flush=True)

        def through_host(entry, grant, status):
            mode = entry_mode(entry["op"])
            print(db.encode(dict(request=entry, grant=grant, status=status, mode=mode)), file=outgoing, flush=True)
            actual = None
            while True:
                line = incoming.readline()
                assert line, ("host closed", entry["op"])
                reply = db.decode(line)
                if "entry" not in reply:
                    break
                received = reply["entry"]
                response = deliver(received, reply["granted"])
                if mode == "request" or received["id"] == entry["id"]:
                    assert received["op"] == entry["op"] and received["itemId"] == entry["itemId"]
                    assert db.decode(received["payload"]) == db.decode(entry["payload"]) and reply["granted"] == grant
                    actual = response["data"]
                print(db.encode(response), file=outgoing, flush=True)
            assert actual is not None
            if status:
                assert reply == {"retained": entry["id"]}
                return actual
            assert reply["data"] == actual, ("host readback", entry["op"])
            return reply["data"]

        output = exercise(folder, scope, destination, through_host)
        outgoing.close()
        assert node.wait(timeout=10) == 0
        return output


def exercise(folder, scope, destination, transport):
    samples, observed = [], {}

    def send(op, item=None, payload=None, *, grant=False, status=None):
        p = payload or {}
        entry = dict(
            id=len(samples) + 1, op=op, createdAtMs=db.now(), itemId=item, payload=db.encode(p), destination=destination
        )
        data = transport(entry, grant, status)
        if status:
            assert data["status"] == status
        else:
            assert data.get("status", "applied") in ("applied", "duplicate"), (op, data.get("status"))
            observed.setdefault(op, []).append((p, data, grant))
        if op == "detail" and data["detail"]["lifecycle_status"] == "deleted":
            samples.append({"detail(deleted)": data["detail"]})
        else:
            samples.append(data)
        return data

    assert send("state")["state"]["pending"]["total"] == 0
    assert send("deck")["deck"]["items"] == []
    sub = send("subscribe", payload={"kind": "rss", "target": FEED}, grant=True)
    sid = sub["source"]["source_id"]
    assert sub["sources"][0]["active"] and sub["sources"][0]["last_ok"] is None
    tick = send("tick", grant=True)
    assert tick["tick"][0]["added"] == len(tick["deck"]["items"]) == 1
    found = send("discovery_request", payload={"kind": "platform", "value": "rss"})
    job = send("job", payload={"job_id": found["receipt"]["job_id"]})["job"]
    card = found["deck"]["items"][0]
    item = card["id"]
    assert job["result"] == [item] and job["job_status"] == "complete" and job["rev"] == 3
    assert send("discovery_request", payload={"platform": "x"})["job"]["result"] == []
    assert send("excerpt", item, {"batch_id": card["batch_id"], "revision": card["revision"]})["excerpt"] == DESCRIPTION
    candidate = {"batch_id": card["batch_id"], "candidate_revision": card["revision"]}
    send("exposure", item, candidate)
    send("read", item, candidate)
    for op in ("swipe_like", "swipe_skip", "swipe_dislike"):
        signal = send(op, item, candidate)
        send("swipe_reset", item, {**candidate, "target": signal["event_id"]})
    assert send("library")["library"]["total"] == 0
    promoted = send("promote", item, candidate)
    assert promoted["receipt"]["rev"] == 1 and promoted["current"]["rev_seq"] == 2
    assert send("detail", item)["detail"]["content"] == DESCRIPTION
    send("save_link", "link", {"url": "https://links.example/post#heading", "title": "人工指定的測站標題"})
    send("save_note", "note", {"note": "不放上卡片的筆記"})
    assert send("receive", payload={"url": "https://share.example/path"}, grant=True)["received"]["status"] == "saved"

    def basis():
        d = send("detail", item)["detail"]
        return {"base_rev": d["rev_seq"], "base_event": d["base_event"]}

    def edit(op, value=None):
        return send(op, item, {**basis(), **({"value": value} if value is not None else {})})

    stale = basis()
    assert edit("title", "人工觀測")["current"]["title"] == "人工觀測"
    merged = send("note", item, {**stale, "value": "保留稿"})
    assert merged["receipt"]["previous_rev"] > stale["base_rev"]
    conflict = send("note", item, {**stale, "value": "異動稿"}, status="conflict")
    failures = send("failures_page", grant=True)["failures"]["items"]
    assert failures[0]["intent_id"] == conflict["intent_id"] and failures[0]["original"]["value"] == "異動稿"
    detail = send("detail", item)["detail"]
    edit("resolve_note", {"conflict": detail["conflicts"][0]["event_id"], "note": "合併稿"})
    assert send("detail", item)["detail"]["note"] == "合併稿"
    ack = send("acknowledge_failure", payload={"intent_id": conflict["intent_id"], "confirm": True}, grant=True)
    assert ack["ack_failure"]["acknowledged"] and not send("failures_page", grant=True)["failures"]["items"]
    assert edit("read")["current"]["read"]
    assert not edit("progress", 100)["current"]["finished"]
    assert edit("finish")["current"]["finished"]
    tag = edit("tag_add", "觀測")
    assert send("tags")["tags"]["tags"] == ["觀測"]
    assert send("library", payload={"tag": "觀測", "q": "觀測", "offset": 0, "limit": 1})["library"]["total"] == 1
    assert edit("tag_remove", "觀測")["current"]["tags"] == []
    assert edit("star")["current"]["starred"] and edit("archive")["current"]["archived"]
    assert not edit("unarchive")["current"]["archived"] and not edit("unstar")["current"]["starred"]
    assert tag["receipt"]["rev"] < basis()["base_rev"]
    for op in ("swipe_like", "swipe_skip", "swipe_dislike"):
        vote = edit(op)["receipt"]["signal_id"]
        assert edit("swipe_reset", vote)["receipt"]["withdrawn"] == vote

    with open_vm(folder, scope) as vm:
        rev = vm.read("detail", id=item)["rev_seq"]
        assert vm.enrich("full", item, rev, LINK, page(), rights="full", observed_ms=db.now())["status"] == "applied"
        analysis = {
            "summary": "觀測水位",
            "detail": "兩站對比",
            "quotes": [PARA],
            "content_rev": vm.read("detail", id=item)["content_rev"],
        }
        vm.evidence("analysis", item, rev + 1, "analysis", analysis, observed_ms=db.now())
        vm.evidence("asset", item, rev + 2, "attachment", {"name": "a.bin", "base64": "YWJj"}, observed_ms=db.now())
    assert send("detail", item)["detail"]["analysis"] == analysis
    assert send("share", item, grant=True)["share"] == {"title": "人工觀測", "url": LINK}
    content = send("download", item, grant=True)["download"]["text"]
    assert PARA in content and "合併稿" in content
    asset = send("attachment", item, {"name": "a.bin"}, grant=True)["attachment"]
    assert base64.b64decode(asset["base64"], validate=True) == b"abc"
    tombstone = edit("delete")
    assert set(send("detail", item)["detail"]) == set(space.TOMBSTONE)
    proof = space.pick(tombstone["basis"], ("base_rev", "base_event"))
    assert send("restore", item, proof)["current"]["title"] == "人工觀測"
    assert not send("pause", payload={"source_id": sid, "epoch": 0})["sources"][0]["active"]
    assert send("resume", payload={"source_id": sid, "epoch": 1}, grant=True)["sources"][0]["active"]
    patched = send("profile_patch", payload={"base_rev": 0, "value": {"set": {"topic:觀測": 5}, "remove": []}})
    profile = patched["profile"]
    assert profile["weights"] == {"topic:觀測": 5}
    replaced = send(
        "profile_replace",
        payload={
            "base_rev": profile["rev"],
            "base_event": profile["base_event"],
            "value": {"format": profile["format"], "version": 1, "weights": {}},
        },
        grant=True,
    )
    assert replaced["profile"]["weights"] == {}
    assert send("changes")["changes"]["next"] > 0
    assert send("state")["state"]["pending"]["total"] == 0
    with open_vm(folder, scope) as vm:
        samples.append({"inventory": list(worker.inventory(vm.feed))})
        receipts = []
        for original, raw in vm.feed.execute("SELECT event,receipt FROM dispatch ORDER BY seq"):
            event = db.decode(original)
            receipt = vm.read("receipt", event_id=event["event_id"])
            assert receipt["received"] and receipt["receipt"] == db.decode(raw)
            samples.append({"event": event, "receipt(event_id)": receipt})
            receipts.append(receipt["receipt"])
        samples.append({"sync": {"results": receipts}})
    return worksheets(samples, observed)


def node_trial(root, raw):
    package = root / "omnikeep.pyz"
    package.write_bytes(raw)
    folder = root / ".omnikeep-vm"
    cli.initialize(folder)
    with open_vm(folder, bound(folder)) as vm:
        from lab import register
        from samples import xml

        register(vm, db.now())
        assert vm.tick(lambda *_: Reply(200, {}, xml("rss", ids=(1, 2, 3, 4))))[0]["added"] == 4
        destination = vm.destination
    result = subprocess.run(
        ["node", "muse/acceptance.mjs", str(root), sys.executable, destination],
        cwd=HERE,
        env={**os.environ, "HOME": str(root), "USERPROFILE": str(root), "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return {**json.loads(result.stdout), "package_bytes": len(raw), "package_sha256": db.digest(raw)}


def main(package=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("requires assertions")
    with (
        TemporaryDirectory() as root,
        patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS")),
    ):
        fields, actions = scenario(Path(root) / "contract", javascript=True)
        if package is None:
            from bundle import build

            package = build()
            assert package == build()
        assert db.digest(package) == (HERE / "installer.sha256").read_text(encoding="ascii").split()[0]
        trial = node_trial(Path(root), package)
    report = {
        "base_fix26": "06ba15a",
        "scope": "local adapter and isolated SQLite host",
        "fields": len(fields),
        "observations": sum(x["觀察次數"] for x in fields),
        "vm_internal": sum(x["範圍"] == "VM 內部核對" for x in fields),
        "actions": len(actions),
        "through_bindV5": len(actions),
        "native_verified": False,
        "node": trial,
    }
    raw = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.mkdir(exist_ok=False)
        audit.write_csv(args.out / "fields.csv", fields)
        audit.write_csv(args.out / "actions.csv", actions)
        (args.out / "e2e.json").write_text(raw, encoding="utf-8")
    print(raw)


if __name__ == "__main__":
    main()
