"""Follow a single received link through the release CLI and the V5 Python boundary."""

import os
from pathlib import Path
from typing import Any

from integrated import cli
from integrated.storage import open_vm
from keep_extract.net import Page
from keepcore.db import Invalid, encode
from lab import FEED, LINK, edit, on_card, rss
from subfeed import signals, worker
from subfeed.transport import Reply


def command(folder: Path, *args: str, raw=b"") -> dict[str, Any]:
    return cli.run(folder, cli.parser().parse_args(args), raw)


def release_flow(root: Path):
    # Match cli.main's private file modes without changing the caller's later tests.
    mask = os.umask(0o077)
    try:
        return _exercise(root)
    finally:
        os.umask(mask)


def _exercise(root: Path):
    store, target = root / "inbox", root / "new-inbox"
    assert command(store, "init")["blank"]
    raw = encode({"request_id": "inbox-1", "url": LINK}).encode()
    destination = command(store, "status")["sync_generation"]
    queued = ("receive", "--destination", destination)
    received = command(store, *queued, raw=raw)
    assert received["status"] == "saved" and not received["replayed"] and received["rev"] == 1
    assert command(store, *queued, raw=raw) == dict(received, replayed=True)
    item = received["item_id"]
    feeds = {
        FEED: LINK,
        "https://fern.example/feed": "https://fern.example/1",
        "https://sky.example/feed": "https://sky.example/1",
    }
    for url in feeds:
        assert command(store, "subscribe", "rss", url)["active"]

    def fetch(src, headers, limit):
        data = rss("Station " + src.host, feeds[src.url])
        assert not headers and len(data) <= limit
        return Reply(200, {}, data)

    scope = cli.bound(store)
    attempts = cli.refill(store, scope, fetch)["attempts"]
    assert len(attempts) == 3 and all(r["status"] == "ok" and r["added"] == 1 for r in attempts)
    status = command(store, "status")
    assert status["library"] == 1 and status["candidates"] == 3
    with open_vm(store, scope) as vm:
        assert vm.read("detail", id=item)["evidence_level"] == "L0"
        at = worker.clock()
        page = Page(
            200, "text/html", b'<head><meta property="og:title" content="River report"></head><h1>Articles</h1>'
        )
        enriched = vm.enrich("publisher", item, 1, LINK, page, rights="metadata", observed_ms=at)
        assert enriched["receipt"]["rev"] == 2 and vm.read("detail", id=item)["evidence_level"] == "L1"
        deck = vm.deck("mixed", now=at)
        cards = {c["url"]: c for c in deck["items"]}
        assert deck["arm"] == "baseline" and len(deck["items"]) == 3 and set(cards) == set(feeds.values())
        assert all(c["why"] and c["cover"] is None for c in cards.values())
        saved = cards[LINK]
        assert saved["saved"] and saved["id"] == item and saved["title"] == "River report"
        for card in cards.values():
            exposure = on_card(f"seen-{card['position']}", card, "exposure", at)
            assert vm.submit(exposure, destination=destination)["status"] == "applied"
        basis = vm.read("basis", id=item)
        assert basis["sync_generation"] == destination and basis["base_rev"] == 2
        swipe = edit("swipe", item, 2, "like", at + 1, batch_id="mixed", base_event=basis["base_event"])
        liked = vm.submit(swipe, destination=destination)
        assert liked["reflection"] == "applied" and not signals.history(vm.feed, at + 1).warm
        candidate = cards["https://fern.example/1"]
        assert vm.submit(on_card("read", candidate, "read", at + 2), destination=destination)["status"] == "applied"
        assert vm.submit(on_card("second", candidate, "like", at + 3), destination=destination)["status"] == "applied"
        metrics = signals.metrics(vm.feed, at + 3)
        assert metrics["baseline"]["exposures"] == 3 and metrics["baseline"]["like"] == 2
        assert signals.history(vm.feed, at + 3).warm and not vm.deck("mixed", now=at + 3)["items"]
        detail = vm.read("detail", id=item)
        assert detail["url"] == LINK and "like" in detail["feedback"]

    path = str(root / "inbox.okvm")
    before = command(store, "backup", path)
    sha = before["sha256"]
    restored = command(target, "restore", path, "--identity", str(store / cli.SCOPE_FILE), "--sha256", sha)
    assert not restored["bound"]
    try:
        command(target, "status")
    except Invalid as exc:
        assert str(exc) == "unbound"
    else:
        raise AssertionError("restore readable before activation")
    assert command(target, "activate", "--sha256", sha)["active"]
    active = command(target, "status")["sync_generation"]
    assert active != destination
    try:
        command(target, *queued, raw=raw)
    except Invalid as exc:
        assert str(exc) == "resync_required"
    else:
        raise AssertionError("old queue accepted after restore")
    # Only replay known completed requests after checking their receipts on the restored copy.
    with open_vm(target, cli.bound(target)) as vm:
        assert vm.read("receipt", event_id=received["event_id"])["receipt"]["sha256"] == received["sha256"]
        assert vm.read("receipt", event_id=liked["receipt"]["event_id"])["receipt"] == liked["receipt"]
        assert vm.submit(swipe, destination=active) == liked and vm.read("detail", id=item) == detail
        assert vm.sources() == status["sources"] and signals.metrics(vm.feed, at + 3) == metrics
    replayed = command(target, "receive", "--destination", active, raw=raw)
    assert replayed == dict(received, replayed=True, current_rev=detail["rev_seq"], capture=detail["capture"])
    after = command(target, "backup", str(root / "inbox-replay.okvm"))
    assert before == after
    with open_vm(target, cli.bound(target)) as vm:
        assert not vm.deck("before-expiry", now=at + worker.DAY - 1)["items"]
        next_deck = vm.deck("expiry", now=at + worker.DAY)
        returned = {c["id"]: c for c in next_deck["items"]}
        assert next_deck["arm"] == "personal" and returned[item]["saved"]
        assert returned[candidate["id"]]["read"] and not returned[candidate["id"]]["saved"]
    return {
        "receive": {"id": item, "seq": received["seq"], "replayed_once": True},
        "refill": {"added": len(attempts), "library": status["library"], "overlapping_urls": 1},
        "recommend": {"cards": len(cards), "arm": deck["arm"], "saved_id": saved["id"], "title": saved["title"]},
        "swipe": {"metrics": metrics, "saved_signal": liked["receipt"]["signal_id"]},
        "restore": {
            "blocked_before_activation": True,
            "generation_rotated": True,
            "old_destination_refused": True,
            "before": before,
            "after_receive_and_swipe_replay": after,
            "visible_one_ms_before_expiry": 0,
            "arm_at_expiry": next_deck["arm"],
            "candidate_read_preserved": True,
        },
    }
