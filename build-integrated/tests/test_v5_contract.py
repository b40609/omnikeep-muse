"""Offline regression probes for the V5 producer and the row-by-row audit."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from audit_contract import endpoint, field_row, read, reconcile, values
from integrated.storage import open_vm
from keepcore.db import Invalid
from lab import SCOPE, edit, intent, on_card, register, rss, seed
from samples import STAMP, TARGETS, xml
from subfeed import signals, worker
from subfeed.transport import Reply

AT = 1_800_000_000_000


@pytest.fixture
def vm():
    with TemporaryDirectory() as root, open_vm(Path(root) / "vm", SCOPE, create=True) as instance:
        yield instance


def check(path, samples):
    row = next(row for row in read("FIELDS.csv") if row["來源欄"] == path)
    return field_row(row, samples, {})


def test_rc3_worksheets_cover_vm_boundary_without_claiming_native_bindings():
    fields = read("FIELDS.csv")
    actions = read("ACTIONS.csv")
    assert len(fields) == len({r["來源欄"] for r in fields}) == 213
    assert len(actions) == len({r["定版意圖"] for r in actions}) == 41
    assert all(row["判定"] == "未驗" and not row["證據代號"] for row in fields + actions)
    verbs = {r["定版意圖"]: r["目的端方法或動詞"] for r in actions}
    assert endpoint(verbs["取回失敗原稿"]).startswith("VM.failures_page(")
    assert endpoint(verbs["確認失敗原稿"]) == "VM.acknowledge_failure(intent_id, confirm=True)"


@pytest.mark.parametrize("path", ["state.pending.total", "state.unresolved_failures"])
def test_queue_counts_are_required_on_each_vm_sample_only(path):
    samples = [{"core_state": {"waiting": 1}}, {"state": {"pending": {"total": 0}, "unresolved_failures": 0}}]
    row = check(path, samples)
    assert row["後端取值"].startswith("VM.read('state').") and row["用途範圍"] == "同步狀態"
    with pytest.raises(AssertionError, match="missing field"):
        check(path, [*samples, {"state": {"waiting": 0}}])
    for bad in [True, -1, None]:
        with pytest.raises(AssertionError, match="type mismatch|negative count"):
            check(path, [*samples, {"state": {"pending": {"total": bad}, "unresolved_failures": bad}}])


def test_handoff_requires_both_live_and_frozen_vm_evidence():
    samples = [{"state": {"handoff_id": None}}, {"state": {"handoff_id": "transfer"}}]
    row = check("state.handoff_id", samples)
    assert row["null"] == 1 and row["用途範圍"] == "同步狀態"
    for invalid in [samples[:1], samples + [{"state": {}}], samples + [{"state": {"handoff_id": ""}}]]:
        with pytest.raises(AssertionError):
            check("state.handoff_id", invalid)


def test_edit_basis_and_merged_receipt_are_bound_to_the_displayed_revision(vm):
    dest = vm.destination
    saved = vm.submit(edit("save", "x", 0, "save", AT, {"note": "初稿"}), destination=dest)
    seen = vm.read("detail", id="x")
    assert seen["base_event"] == saved["receipt"]["sha256"]
    row = check("detail.base_event", [{"detail": seen}])
    assert row["觀察型別"] == "string" and row["用途範圍"] == "僅轉接"
    draft = edit("mine", "x", seen["rev_seq"], "note", AT, "離線筆記", base_event=seen["base_event"])
    with pytest.raises(Invalid, match="resync_required"):
        vm.enqueue(dict(draft, base_event="wrong"), destination=dest)
    vm.enqueue(draft, destination=dest)
    vm.submit(dict(draft, intent_id="star", action="starred", value=True), destination=dest)
    receipt = vm.resume()["mine"]["receipt"]
    assert (receipt["base_rev"], receipt["previous_rev"], receipt["rev"]) == (1, 2, 3)
    path = "sync.results[].previous_rev"
    assert check(path, [{"sync": {"results": [saved["receipt"], receipt]}}])["觀察值數"] == 1
    with pytest.raises(AssertionError, match="invalid merge"):
        check(path, [{"sync": {"results": [receipt, dict(receipt, previous_rev=1)]}}])
    with pytest.raises(AssertionError, match="missing field"):
        check("event.base_event", [{"event": draft}, {"event": {"base_rev": 1}}])


def test_private_draft_fields_and_explicit_confirmation(vm):
    dest = vm.destination
    vm.submit(edit("save", "x", 0, "save", AT, {"note": "初稿"}), destination=dest)
    seen = vm.read("detail", id="x")
    mine = edit("mine", "x", seen["rev_seq"], "note", AT, "私人原稿", base_event=seen["base_event"])
    vm.submit(dict(mine, intent_id="other", value="對方原稿"), destination=dest)
    result = vm.submit(mine, destination=dest)
    page = vm.failures_page()
    (failure,) = page["items"]
    assert failure["original"] == mine and failure["authority"]["value"] == "對方原稿"
    assert check("failures.items[].original", [{"failures": page}])["用途範圍"] == "私人原稿"
    assert vm.read("state")["pending"]["total"] == 0 and vm.read("state")["unresolved_failures"] == 1
    with pytest.raises(Invalid, match="confirmation_required"):
        vm.acknowledge_failure("mine")
    assert vm.failures_page() == page
    ack = vm.acknowledge_failure("mine", confirm=True)
    assert ack == {"intent_id": "mine", "acknowledged": True}
    assert vm.read("state")["unresolved_failures"] == 0 and vm.failures_page() == {"items": [], "next_row": None}
    assert vm.submit(mine, destination=dest) == result
    assert vm.read("detail", id="x")["note"] == "對方原稿"
    with pytest.raises(AssertionError, match="unconfirmed"):
        check("ack_failure.acknowledged", [{"ack_failure": {"acknowledged": False}}])


def test_only_conflicts_return_authority_and_no_private_routing_data_is_exposed():
    path = "failures.items[].authority"
    conflict = {"status": "conflict", "authority": None}
    rejected = {"status": "rejected"}
    assert values([{"failures": {"items": [conflict, rejected]}}], path, {}) == [None]
    with pytest.raises(AssertionError, match="missing field"):
        values([{"failures": {"items": [conflict, {"status": "conflict"}]}}], path, {})
    with pytest.raises(AssertionError, match="unexpected field"):
        values([{"failures": {"items": [dict(rejected, authority=None)]}}], path, {})
    leaked = dict(rejected, intent_id="id", original={"intent_id": "id", "_destination": "private"})
    with pytest.raises(AssertionError, match="invalid original"):
        check("failures.items", [{"failures": {"items": [leaked]}}])


@pytest.mark.parametrize(
    ("row", "error"),
    [({}, "missing field"), ({"read": 0}, "type mismatch"), ({"read": None}, "type mismatch")],
)
def test_one_good_card_cannot_mask_a_bad_sibling(row, error):
    with pytest.raises(AssertionError, match=error):
        check("deck.items[].read", [{"deck": {"items": [{"read": False}, row]}}])


def test_nullable_parent_does_not_make_its_children_optional():
    samples = [{"detail": {"analysis": None}}, {"detail": {"analysis": {"summary": "摘要"}}}]
    assert check("detail.analysis.summary", samples)["觀察值數"] == 1
    with pytest.raises(AssertionError, match="missing field"):
        check("detail.analysis.summary", samples + [{"detail": {"analysis": {}}}])
    with pytest.raises(AssertionError, match="no evidence"):
        check("detail.analysis.summary", samples[:1])


def test_sources_are_checked_at_the_boundary_and_not_as_sqlite_rows():
    with pytest.raises(AssertionError, match="missing field"):
        check("sources.id", [{"sources": [{"id": "source"}]}])
    with pytest.raises(AssertionError, match="type mismatch"):
        check("sources.active", [{"sources": [{"active": 1}]}])
    with pytest.raises(AssertionError, match="expected array"):
        check("sources.active", [{"sources": {"active": True}}])
    states = [{"sources": [{"active": False, "last_ok": None}, {"active": True, "last_ok": 0}]}]
    assert check("sources.active", states)["false"] == 1
    assert check("sources.last_ok", states)["null"] == 1
    assert check("sources.last_ok", states)["false"] == 0
    with pytest.raises(AssertionError, match="type mismatch"):
        check("sources.last_ok", [{"sources": [{"last_ok": None}]}])


def test_gap_and_receipt_requirements_are_conditional_per_row():
    assert values([{"tick": [{"status": "http_503"}, {"status": "ok", "gap": False}]}], "tick[].gap", {}) == [False]
    with pytest.raises(AssertionError, match="missing field"):
        values([{"tick": [{"status": "not_modified"}]}], "tick[].gap", {})
    with pytest.raises(AssertionError, match="unexpected field"):
        values([{"tick": [{"status": "http_503", "gap": False}]}], "tick[].gap", {})
    success = {"status": "applied", "action": "like", "signal_id": "s"}
    rejected = {"status": "rejected", "action": "like"}
    samples = [{"sync": {"results": [success, rejected]}}]
    assert values(samples, "sync.results[].signal_id", {}) == ["s"]
    rejected["status"] = "applied"
    with pytest.raises(AssertionError, match="missing field"):
        values(samples, "sync.results[].signal_id", {})


@pytest.mark.parametrize(("action", "value"), [("progress", True), ("starred", 1), ("read", False), ("note", None)])
def test_event_value_is_typed_per_verb(action, value):
    with pytest.raises(AssertionError, match="event.value"):
        reconcile([{"event": {"action": action, "value": value}}], {})


@pytest.mark.parametrize(("flag", "bad"), [("active", 2), ("gap", -1), ("active", None), ("gap", "false")])
def test_invalid_source_flags_are_not_coerced(vm, flag, bad):
    register(vm, AT)
    vm.feed.execute(f"UPDATE sources SET {flag}=?", (bad,))
    with pytest.raises(Invalid, match="invalid_integer"):
        vm.sources()


def test_candidate_read_tracks_source_revision_without_marking_a_save(vm):
    card = seed(vm, AT)
    vm.submit(on_card("show", card, "exposure", AT))
    vm.submit(on_card("read", card, "read", AT + 1))
    assert vm.read("library")["total"] == 0 and not signals.history(vm.feed, AT + 2).preference
    later = AT + worker.DAY
    assert not vm.deck("initial", now=AT + 2)["items"]
    assert not vm.deck("cooling", now=later - 1)["items"]
    # Expiry reveals the frozen plan, while a new plan projects the read event.
    assert vm.deck("initial", now=later)["items"] == [card] and card["read"] is False
    same = vm.deck("same-version", now=later)["items"][0]
    assert same["id"] == card["id"] and same["revision"] == card["revision"] and same["read"] is True
    vm.tick(lambda *_: Reply(200, {}, rss(title="另一版")), now=lambda: later)
    updated = vm.deck("new-version", now=later)["items"][0]
    assert updated["id"] == card["id"] and updated["revision"] == 2 and updated["read"] is False
    vm.submit(on_card("show2", updated, "exposure", later))
    vm.submit(on_card("read2", updated, "read", later))
    vm.submit(on_card("save", updated, "save", later))
    assert not vm.deck("promoted-cooling", now=later + worker.DAY - 1)["items"]
    saved = vm.deck("saved", now=later + worker.DAY)["items"][0]
    assert saved["saved"] and saved["revision"] == updated["revision"] and saved["read"] is False


@pytest.mark.parametrize("action", ["like", "skip", "dislike"])
def test_two_taps_one_target_and_one_undo(vm, action):
    card = seed(vm, AT)
    vm.submit(on_card("show", card, "exposure", AT))
    first = vm.submit(on_card("first", card, action, AT + 1))
    second = on_card("second", card, action, AT + 2)
    assert vm.submit(second) == {"status": "duplicate", "event_id": first["event_id"]}
    vm.submit(on_card("undo", card, "retract", AT + 3, target=first["event_id"]))
    assert vm.submit(second)["status"] == "duplicate"
    assert action not in signals.metrics(vm.feed, AT + 3)["baseline"]
    assert not signals.history(vm.feed, AT + 3).preference
    assert vm.submit(on_card("third", card, action, AT + 4))["status"] == "applied"
    assert vm.read("library")["total"] == 0


def test_deduplication_waits_for_exposure_even_on_resume(vm):
    card = seed(vm, AT)
    early = on_card("early", card, "like", AT + 1)
    assert vm.submit(early)["status"] == "exposure_required"
    assert vm.submit(on_card("pending", card, "like", AT + 3))["status"] == "exposure_required"
    vm.submit(on_card("show", card, "exposure", AT + 2))
    applied = vm.submit(on_card("later", card, "like", AT + 4))
    # A later exposure cannot validate an earlier tap, even as a duplicate.
    refused = {"status": "refused", "reason": "before_exposure"}
    assert vm.resume() == {
        "early": refused,
        "pending": {"status": "duplicate", "event_id": applied["event_id"]},
    }
    assert vm.submit(early) == refused and not vm.resume()
    assert vm.pending_page()["items"] == []
    assert vm.failures_page()["items"] == [{"intent_id": "early", "original": early, **refused}]
    vm.acknowledge_failure("early", confirm=True)
    assert not vm.failures_page()["items"] and vm.submit(early) == refused
    assert vm.submit(on_card("early-again", card, "like", AT + 1)) == refused
    assert vm.pending()["total"] == 0 and not vm.resume()
    assert signals.metrics(vm.feed, AT + 4)["baseline"]["like"] == 1


@pytest.mark.parametrize("published", ["", "2025-10-31T03:01:00Z"])
def test_atom_updated_is_not_publication_time(vm, published):
    register_atom = intent("sub", "source", "subscribe", AT, kind="atom", target=TARGETS["atom"])
    vm.submit(register_atom, authorized=True)
    body = xml("atom", (1,))
    if published:
        body = body.replace(b"</entry>", f"<published>{published}</published></entry>".encode())
    assert STAMP.encode() in body
    vm.tick(lambda *_: Reply(200, {}, body), now=lambda: AT)
    (doc,) = worker.inventory(vm.feed)
    assert bool(doc["published_ms"]) == bool(published)
    card = vm.deck("atom", now=AT)["items"][0]
    assert card["published"] == doc["published"] == published
    vm.submit(on_card("save", card, "save", AT))
    assert vm.read("detail", id=card["id"])["published"] == published
