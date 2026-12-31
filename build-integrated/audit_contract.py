"""Check the V5 draft against observed producer paths and exercised operations."""

import csv
import json
import math
from pathlib import Path

from integrated.vm import USER

HERE = Path(__file__).resolve().parent
FIELD_COUNT = 213
ACTION_COUNT = 41
TYPES = {
    str: "string",
    list: "array",
    dict: "object",
    int: "integer",
    bool: "boolean",
    float: "number",
    type(None): "null",
}
# The worksheet describes observed producer samples, including three raw SQLite columns.
# Check the actual VM projection, keeping the original path and type in the report.
MAPPINGS = {
    "sources.id": ("string", "id → source_id"),
    "sources.active": ("boolean", "僅接受整數 0/1，轉布林"),
    "sources.gap": ("boolean", "僅接受整數 0/1，轉布林"),
    "sources.last_ok": ("integer / null", "尚未補貨成功為 null"),
    "deck.items[].summary": ("null / string", "同版分析完成才有字串"),
    "library.items[].summary": ("null / string", "同版分析完成才有字串"),
    "receipt(event_id).receipt": ("null / object", "尚無最終回執為 null，另看 received"),
    "event.value": ("object / boolean / string / null / integer", "按動詞核對，progress 才用整數"),
    "state.received_through": ("null / integer", "預設 null，僅獨立連號來源測得整數"),
}
PRODUCERS = {
    "deck": "VM.deck()",
    "detail(deleted)": "VM.read('detail')",
    "source": "VM.submit(source.subscribe).source",
    "sources[]": "VM.sources()[]",
    "tick[]": "VM.tick()[]",
    "inventory[]": "worker.inventory()[]",
    "event": "dispatch.event",
    "sync": "sync.batch()",
    "receipt(event_id)": "VM.read('receipt')",
    "failures": "VM.failures_page(after_row=…)",
    "ack_failure": "VM.acknowledge_failure(intent_id, confirm=True)",
}
CALLS = {
    "bridge.from_core": "VM.deck(batch_id, now, limit, platform?)",
    "signals.record": "VM.submit(signal.exposure)",
    "inventory": "VM.excerpt(batch_id, item_id, revision)",
    "bridge.promotion": "VM.submit(promotion.save) → save → document",
    "subscribe": "VM.submit(source.subscribe, authorized=True)",
    "set_active": "VM.submit(source.set_active, expected, active, epoch)，恢復需重新授權",
    "tick": "VM.tick(fetch) → VM.sources()",
    "failures_page": "VM.failures_page(after_row=0) → next_row",
    "acknowledge_failure": "VM.acknowledge_failure(intent_id, confirm=True)",
    "宿主能力待驗": "原生入口待驗，僅測 cli.receive 的網址收件",
}
OUTPUTS = {"share", "download", "attachment"}


def read(name):
    with (HERE / "contract" / name).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def event_types():
    schema = json.loads((HERE / "contract/event.schema.json").read_text(encoding="utf-8"))
    result = {}
    for branch in schema["allOf"]:
        condition = branch["if"]["properties"]["action"]
        value = branch["then"]["properties"]["value"]
        if "$ref" in value:
            value = schema["$defs"][value["$ref"].split("/")[-1]]
        for action in condition.get("enum", [condition.get("const")]):
            result[action] = value["type"]
    assert set(result) == set(schema["properties"]["action"]["enum"])
    return result


def applicable(path, parent, events):
    if path == "event.after":
        return "after" in parent
    if path == "event.base_event":
        return parent["base_rev"] > 0
    if path == "failures.items[].authority":
        return parent["status"] == "conflict"
    if path == "tick[].gap":
        return parent["status"] in {"ok", "empty", "filtered", "not_modified"}
    if path.startswith("sync.results[]."):
        key = path.split(".")[-1]
        if parent["status"] == "refused":
            return key == "status"
        if key == "rev":
            return parent["status"] in {"applied", "conflict", "tombstone"}
        if key == "previous_rev":
            if parent["status"] != "applied" or parent["rev"] == parent["base_rev"] + 1:
                return False
            assert parent.get(key) == parent["rev"] - 1 > parent["base_rev"] > 0, (path, "invalid merge")
            return True
        if key in {"signal_id", "withdrawn", "job_id", "job_status"}:
            if parent["status"] != "applied":
                return False
            action = parent["action"]
            if key == "signal_id":
                return action in {"like", "skip", "dislike", "finish"} or (
                    action == "starred" and events[parent["event_id"]]["value"] is True
                )
            return action == ("retract" if key == "withdrawn" else "discovery_request")
    return True


def values(samples, path, events):
    # Each scenario captures only certain roots. Once a root is captured, every
    # applicable child is required on every row, even when another row has it.
    keys = path.split(".")
    nodes = [sample for sample in samples if keys[0].removesuffix("[]") in sample]
    for index, key in enumerate(keys):
        expand = key.endswith("[]")
        name = key.removesuffix("[]")
        children = []
        for parent in nodes:
            if parent is None and path.startswith("detail.analysis.") and index == 2:
                continue
            assert isinstance(parent, dict), (path, "expected object")
            if index == len(keys) - 1 and not applicable(path, parent, events):
                assert name not in parent, (path, "unexpected field")
                continue
            assert name in parent, (path, "missing field")
            child = parent[name]
            if expand:
                assert isinstance(child, list), (path, "expected array")
                children.extend(child)
            else:
                children.append(child)
        nodes = children
    return nodes


def scope(root, path):
    if path in {"state.pending.total", "state.unresolved_failures", "state.handoff_id"}:
        return "同步狀態"
    if path == "detail.base_event":
        return "僅轉接"
    if root in {"failures", "ack_failure"}:
        return "私人原稿"
    if root in {"event", "sync", "receipt(event_id)", "changes", "state", "inventory[]"}:
        return "僅轉接"
    if root in OUTPUTS:
        return "授權輸出"
    if root == "detail":
        return "按需詳情"
    return "後端投影"


def field_row(row, samples, events):
    path = row["來源欄"]
    projected = path.replace("sources.id", "sources.source_id").replace("sources.", "sources[].")
    root, rest = projected.split(".", 1)
    if root in OUTPUTS:
        producer = f"VM.output('{root}')"
    else:
        producer = PRODUCERS.get(root, f"VM.read('{root}')")
    expected, mapping = MAPPINGS.get(path, (row["合成樣本型別"], "直取"))
    if path in {"event.base_event", "event.sync_generation"}:
        # Standalone core events bypass VM dispatch and have no queue destination.
        samples = [s for s in samples if "core_state" not in s]
    items = values(samples, projected, events)
    # The separate contiguous core has no VM queue. Never excuse a missing VM field
    # just because the same key is absent from a core-only response.
    if root == "state" and rest in {"mode", "received_through", "waiting", "change_cursor", "sync_generation"}:
        assert items, (path, "no VM evidence")
        items.extend(values(samples, f"core_state.{rest}", events))
    observed = {TYPES.get(type(x), "invalid") for x in items}
    allowed = set(expected.split(" / "))
    covered = observed.copy()
    if "number" in allowed and "integer" in covered:
        covered.remove("integer")
        covered.add("number")
    assert items, (path, "no evidence")
    assert covered == allowed and all(not isinstance(x, float) or math.isfinite(x) for x in items), (
        path,
        "type mismatch",
        observed,
        allowed,
    )
    if path in {"state.pending.total", "state.unresolved_failures"}:
        assert all(x >= 0 for x in items), (path, "negative count")
    if path in {
        "state.handoff_id",
        "detail.base_event",
        "event.base_event",
        "state.sync_generation",
        "event.sync_generation",
        "changes.sync_generation",
        "failures.items[].intent_id",
        "ack_failure.intent_id",
    }:
        assert all(x is None or x.strip() for x in items), (path, "empty identifier")
    if path == "failures.next_row":
        assert all(x is None or x > 0 for x in items), (path, "invalid cursor")
    if path == "ack_failure.acknowledged":
        assert all(x is True for x in items), (path, "unconfirmed")
    if path == "failures.items":
        for page in items:
            assert len(page) <= 100, (path, "oversized page")
            for entry in page:
                assert isinstance(entry, dict) and entry.get("status") in {
                    "conflict",
                    "rejected",
                    "refused",
                    "tombstone",
                    "blocked_dependency",
                }, (path, "invalid failure")
                original = entry.get("original")
                assert isinstance(original, dict) and "_destination" not in original, (path, "invalid original")
                assert original.get("intent_id") == entry.get("intent_id"), (path, "wrong intent")
    return {
        "案例": row["案例"],
        "用途": row["用途"],
        "來源欄": path,
        "原樣本": row["合成樣本型別"],
        "用途範圍": scope(root, path),
        "後端取值": f"{producer}.{rest}",
        "映射": mapping,
        "後端型別": expected,
        "觀察型別": " / ".join(sorted(observed)),
        "觀察值數": len(items),
        "null": sum(x is None for x in items),
        "空字串": items.count(""),
        "空陣列": items.count([]),
        "false": sum(x is False for x in items),
        "核對規則": row["核對規則"],
        "本機供應端": "通過",
        "實際 V5": "未驗",
    }


def endpoint(verb):
    if verb in CALLS:
        return CALLS[verb]
    if verb in OUTPUTS:
        return f"VM.output('{verb}', authorized=True)"
    if verb in {"detail", "library", "tags", "job"}:
        return f"VM.read('{verb}')"
    assert verb in USER, ("unmapped action", verb)
    call = f"VM.submit(core.{verb})"
    if verb in {"read", "like", "skip", "dislike", "retract"}:
        call += f" 或 VM.submit(signal.{verb})"
    return call


def reconcile(samples, actions):
    expected = event_types()
    events = {}
    for event in values(samples, "event", {}):
        assert "value" in event and TYPES.get(type(event["value"])) == expected[event["action"]], (
            "event.value",
            event["action"],
            "type mismatch",
        )
        events[event["event_id"]] = event
    field_rows = [field_row(row, samples, events) for row in read("FIELDS.csv")]
    exercised = {event["action"] for event in events.values()}
    action_rows = []
    for row in read("ACTIONS.csv"):
        label = row["定版意圖"]
        verb = row["目的端方法或動詞"]
        if verb in USER:
            assert verb in exercised, (label, verb, "missing event")
        status = "宿主未驗" if verb == "宿主能力待驗" else "僅準備資料" if verb in OUTPUTS else "本機通過"
        assert actions.get(label), (label, "no evidence")
        action_rows.append(
            {
                "案例": row["案例"],
                "定版意圖": label,
                "目的端": verb,
                "後端入口": endpoint(verb),
                "必要輸入或驗證": row["必要輸入或驗證"],
                "核對結果": row["核對結果"],
                "本機範圍": status,
                "核對證據": actions[label],
                "實際 V5": "未驗",
            }
        )
    assert len(field_rows) == len({r["來源欄"] for r in field_rows}) == FIELD_COUNT
    assert {r["定版意圖"] for r in action_rows} == set(actions)
    assert len(action_rows) == len(actions) == ACTION_COUNT
    return field_rows, action_rows


def write_csv(path, rows):
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
