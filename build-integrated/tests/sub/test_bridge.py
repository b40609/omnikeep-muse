"""The integration package must include its own copy of the core."""

import importlib
from functools import partial
from pathlib import Path

import pytest

from samples import xml
from subfeed.bridge import from_core, promotion, reflect, social_link
from subfeed.ranking import recommend
from subfeed.signals import history, record
from subfeed.store import store
from subfeed.transport import Reply
from subfeed.worker import DAY, tick

AT = 1800000000000


def test_unsupported_scope(db, scope):
    with pytest.raises(ValueError, match="scope_mismatch"):
        from_core(db, scope | {"instance": "other"}, None, "plan", now=AT)
    with pytest.raises(ValueError, match="unbound"):
        from_core(db, scope | {"private": False}, None, "plan", now=AT)


def test_stale_revision(db, scope, rss):
    tick(db, lambda *_: Reply(200, {}, xml("rss", (1,))), now=lambda: AT)
    picked = recommend(db, "plan", now=AT)["items"][0]["id"]
    tick(db, lambda *_: Reply(200, {}, xml("rss", (1,), change="edited")), now=lambda: AT + DAY)
    with pytest.raises(ValueError, match="stale_candidate"):
        promotion(db, scope, "plan", picked, event_id="e", seq=1)


def test_real_adjacent_core(db, rss, scope, folder, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root))
    core = importlib.import_module("keepcore.db")
    sync = importlib.import_module("keepcore.sync")
    views = importlib.import_module("keepcore.views")
    assert Path(core.__file__ or "").resolve().is_relative_to(root)
    vm = folder / "isolated"
    core.install(vm, scope, contiguous=True)
    with core.open_store(vm) as authority:
        read = partial(views.read, authority, scope)
        deliver = partial(sync.deliver, authority, scope)
        plan = partial(from_core, db, scope, partial(views.read, authority), now=AT)
        other = scope | {"instance": "other"}
        with store(other) as foreign, pytest.raises(ValueError, match="unbound"):
            from_core(foreign, other, partial(views.read, authority), "other", now=AT)
        assert plan("empty")["items"] == []
        tick(db, lambda *_: Reply(200, {}, xml("rss", (1,))), now=lambda: AT)
        card = plan("picked")["items"][0]
        item = card["id"]
        assert not card["saved"] and read("library")["total"] == 0
        record(db, "show", "picked", item, "exposure", AT)
        promote = partial(promotion, db, scope, "picked", item)
        apply = partial(reflect, db, scope, "picked", matches=sync.matches, observed_ms=AT)
        save = promote(event_id="save", seq=1)
        receipt = deliver(save)
        with pytest.raises(ValueError, match="unconfirmed"):
            apply(save, receipt | {"rev": 99})
        assert apply(save, receipt) == "applied"
        assert apply(save, deliver(save)) == "duplicate"
        proof = promote(event_id="proof", seq=2, document=True)
        assert sync.matches(proof, deliver(proof))
        assert read("library")["total"] == 1
        assert read("detail", id=item)["evidence_level"] == "L2"
        assert not plan("cooling-after-save", now=AT + DAY - 1)["items"]
        plan = partial(plan, now=AT + DAY)
        assert plan("saved")["items"][0]["quality"] == "Q2"

        def event(n, action, value=None):
            return save | {"seq": n, "event_id": f"event-{n}", "action": action, "base_rev": n - 1, "value": value}

        like = event(3, "like")
        assert apply(like, deliver(like)) == "applied"
        again = event(4, "like")
        assert apply(again, deliver(again)) == "duplicate_signal"
        retract = event(5, "retract", "event-3")
        assert apply(retract, deliver(retract)) == "applied"
        assert read("profile")["behavior"]["counts"] == {}
        assert deliver(event(6, "title", "讀者修訂"))["status"] == "applied"
        assert plan("manual")["items"][0]["title"] == "讀者修訂"
        assert deliver(event(7, "delete"))["status"] == "applied"
        assert not plan("removed")["items"]
        assert deliver(event(8, "restore"))["status"] == "applied"
        assert plan("restored")["items"][0]["saved"]
        assert history(db, AT).preference
        assert read("state")["received_through"] == 8
        link = "https://www.instagram.com/reel/CaseSensitive/"
        intent = social_link(db, scope, link, item_id="social", event_id="manual", seq=9)
        assert sync.matches(intent, deliver(intent))
        detail = read("detail", id="social")
        assert detail["url"] == link and detail["evidence_level"] == "L0" and not detail["content"]
        assert [x["id"] for x in plan("social-link")["items"]] == [item]
        # An action taken in the library hides the card without inventing an impression.
        dislike = event(9, "dislike") | {"seq": 10}
        assert sync.matches(dislike, deliver(dislike))
        assert not plan("feedback-outside-deck")["items"]
        cancel = event(10, "retract", dislike["event_id"]) | {"seq": 11}
        assert sync.matches(cancel, deliver(cancel))
        assert plan("recovered")["items"][0]["id"] == item
        skip = event(11, "skip") | {"seq": 12}
        assert sync.matches(skip, deliver(skip))
        until = read("detail", id=item)["cooldown_until_ms"]
        assert not plan("cooling", now=until - 1)["items"]
        assert plan("cooled", now=until)["items"][0]["id"] == item
