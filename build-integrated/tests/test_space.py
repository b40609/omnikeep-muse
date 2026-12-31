"""Headless V5 adapter. No production store, live subscription or external credentials."""

import os
import socket
from unittest.mock import patch

import pytest

from integrated import cards, cli, space
from integrated.storage import bound, open_vm
from keepcore import db, sync
from lab import FEED, SCOPE, edit, register, rss, seed
from subfeed import worker
from subfeed.transport import Reply
from verify_space import scenario


@pytest.fixture(autouse=True)
def private_offline(monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("network during local binding test")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.fixture
def vm(tmp_path):
    with open_vm(tmp_path / "vm", SCOPE, create=True) as instance:
        yield instance


def row(vm, op, item=None, payload=None, index=1):
    return {
        "destination": vm.destination,
        "op": op,
        "id": index,
        "createdAtMs": db.now(),
        "itemId": item,
        "payload": db.encode(payload or {}),
    }


def test_contract_rows(tmp_path):
    fields, actions = scenario(tmp_path / "vm")
    assert len(fields) == 213 and len(actions) == 41
    assert all(r["原生V5"] == "待驗" for r in fields + actions)


def test_discovery_domain_live_and_replayed_after_delete(vm):
    for uid, url in (("other", "https://notgithub.com/code/release"), ("wanted", "https://github.com/team/code")):
        vm.submit(edit(uid, uid, 0, "save", db.now(), {"url": url, "title": "新版本功能說明與相容性"}))
    request = row(vm, "discovery_request", payload={"kind": "platform", "value": "GitHub"})
    found = space.execute(vm, request)
    assert found["job"]["result"] == ["wanted"]
    assert found == space.execute(vm, request)
    assert found["basis"]["wanted"]["base_rev"] == 1
    assert vm.feed.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    assert vm.authority.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    vm.submit(edit("del", "wanted", 1, "delete", db.now()))
    retry = space.execute(vm, request)
    assert retry["job"] == found["job"] and not retry["deck"]["items"]


def test_discovery_candidate_revoked_after_plan(vm):
    card = seed(vm, db.now())
    request = row(vm, "discovery_request", payload={"platform": card["source"]})
    result = space.execute(vm, request)
    assert result["job"]["result"] == [card["id"]]
    vm.submit(
        {
            "v": 1,
            "stream": "source",
            "action": "set_active",
            "intent_id": "pause",
            "observed_ms": db.now(),
            "source_id": card["source"],
            "epoch": 0,
            "expected": True,
            "active": False,
        }
    )
    assert space.execute(vm, request)["deck"]["items"] == []
    assert vm.read("library")["total"] == 0


def test_interrupted_job_reuses_plan_and_fences_old_lease(vm):
    card = seed(vm, db.now())
    request = row(vm, "discovery_request", payload={"platform": "rss"})
    with patch.object(sync, "_finish_job", side_effect=OSError("interrupted")), pytest.raises(OSError):
        space.execute(vm, request)
    job_id = vm.authority.execute("SELECT id FROM jobs").fetchone()[0]
    assert vm.read("job", job_id=job_id)["job_status"] == "running"
    with pytest.raises(db.Invalid, match="unavailable"):
        cards.discover(vm, job_id)
    with patch.object(sync, "now", return_value=db.now() + 61_000):
        result = space.execute(vm, request)
    assert result["job"]["rev"] == 4 and result["job"]["result"] == [card["id"]]
    assert vm.feed.execute("SELECT count(*) FROM plans WHERE batch LIKE 'discovery:%'").fetchone()[0] == 1
    with pytest.raises(db.Invalid, match="expired_lease"):
        sync.complete(vm.authority, vm.scope, job_id, 2, [])


def test_replenish_excludes_existing_slots_and_validates_batch(vm):
    card = seed(vm, db.now())
    request = row(vm, "deck", payload={"omit": [card["id"]]})
    assert space.execute(vm, request)["deck"]["items"] == []
    with pytest.raises(db.Invalid, match="batch_collision"):
        space.execute(vm, {**request, "payload": {}})
    with pytest.raises(db.Invalid, match="invalid_omit"):
        space.execute(vm, {**request, "payload": {"omit": "oops"}})


def test_entry_cannot_assert_owner_destination_or_grant(vm):
    request = row(vm, "subscribe", payload={"kind": "rss", "target": FEED})
    for invalid in (
        {"destination": "foreign"},
        {"granted": True},
        {"owner": SCOPE["owner"]},
        {"id": False},
        {"payload": '{"kind":"rss","kind":"atom"}'},
    ):
        with pytest.raises(ValueError):
            space.execute(vm, {**request, **invalid}, granted=True)
    with pytest.raises(db.Invalid, match="explicit_permission_required"):
        space.execute(vm, request)
    assert not vm.sources()
    with pytest.raises(db.Invalid, match="unsupported_op"):
        space.execute(vm, row(vm, "document", "x", {}))
    with pytest.raises(db.Invalid, match="output_permission_required"):
        space.execute(vm, row(vm, "download", "x"))
    with pytest.raises(db.Invalid, match="explicit_permission_required"):
        space.execute(vm, row(vm, "failures_page"))


def test_offline_dependency_replay_collision_and_readback(vm):
    first = row(vm, "save_note", "a", {"note": "離線草稿"}, 12)
    second = row(vm, "star", "a", {"base_rev": 1, "after": 12}, 19)
    with pytest.raises(db.Invalid, match="resync_required"):
        space.execute(vm, second)
    saved = space.execute(vm, first)
    marked = space.execute(vm, second)
    assert marked["current"]["starred"] and marked["current"]["rev_seq"] == 2
    assert space.execute(vm, first)["receipt"] == saved["receipt"]
    assert space.execute(vm, second) == marked
    assert "離線草稿" not in db.encode(marked)
    assert "scope" not in saved["receipt"]
    with pytest.raises(db.Invalid, match="intent_collision"):
        space.execute(vm, {**first, "payload": {"note": "被覆寫的草稿"}})
    assert vm.read("detail", id="a")["note"] == "離線草稿"


def test_conflict_needs_explicit_matching_review(vm):
    initial = space.execute(vm, row(vm, "save_note", "a", {"note": "原稿"}))
    proof = space.pick(initial["basis"], ("base_rev", "base_event"))
    space.execute(vm, row(vm, "note", "a", {**proof, "value": "甲"}, 2))
    conflict = row(vm, "note", "a", {**proof, "value": "乙"}, 3)
    result = space.execute(vm, conflict)
    assert result["status"] == "conflict" and result["acknowledged"] is False
    ack = row(vm, "acknowledge_failure", payload={"intent_id": result["intent_id"], "confirm": False})
    with pytest.raises(db.Invalid, match="confirmation_required"):
        space.execute(vm, ack, granted=True)
    assert space.execute(vm, conflict) == result
    vm.acknowledge_failure(result["intent_id"], confirm=True)
    assert space.execute(vm, conflict) == {**result, "acknowledged": True}
    assert vm.read("detail", id="a")["note"] == "甲"


def test_out_of_order_promotion_reflection(vm):
    card = seed(vm, db.now())
    payload = {"batch_id": card["batch_id"], "candidate_revision": card["revision"]}
    seen = row(vm, "exposure", card["id"], payload, 2)
    promote = row(vm, "promote", card["id"], payload, 3)
    assert space.execute(vm, promote)["status"] == "pending_reflection"
    space.execute(vm, seen)
    confirmed = space.execute(vm, promote)
    assert confirmed["status"] == "applied" and confirmed["current"]["rev_seq"] == 2
    assert vm.pending()["total"] == 0 and vm.read("library")["total"] == 1
    assert vm.feed.execute("SELECT count(*) FROM events WHERE action='save'").fetchone()[0] == 1


def test_tick_replay_and_invalid_input_do_not_start_another_fetch(tmp_path):
    folder = tmp_path / "vm"
    cli.initialize(folder)
    scope = bound(folder)
    with open_vm(folder, scope) as vm:
        register(vm, db.now())
        request = row(vm, "tick")
    with patch.object(cli, "refill", side_effect=AssertionError("unexpected fetch")):
        with pytest.raises(db.Invalid, match="refill_permission_required"):
            space.call(folder, scope, request)
        with pytest.raises(db.Invalid, match="invalid_integer"):
            space.call(folder, scope, {**request, "payload": {"limit": 200}}, granted=True)
    first = space.call(folder, scope, request, granted=True, fetch=lambda *_: Reply(200, {}, rss()))
    with patch.object(cli, "refill", side_effect=AssertionError("repeat")):
        retry = space.call(folder, scope, request, granted=True)
    assert retry["data"]["deck"] == first["data"]["deck"]
    with open_vm(folder, scope) as vm:
        assert len(list(worker.inventory(vm.feed))) == 1
