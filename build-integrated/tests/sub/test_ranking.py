from collections import Counter
from datetime import datetime, timezone

import pytest

from samples import CHANNEL, xml
from subfeed.policy import quality
from subfeed.ranking import recommend
from subfeed.signals import correction, decay, history, metrics, record
from subfeed.transport import Reply
from subfeed.worker import DAY, set_active, subscribe, tick

NOW = 1800000000000


def saved(n, days: float = 0, **kw):
    return {
        "id": f"saved-{n}",
        "source": f"site{n}",
        "url": f"https://u{n}.example/story",
        "title": f"閱讀 {n}",
        "tags": [f"topic{n}"],
        "kind": "link",
        "rev_seq": 1,
        "created": datetime.fromtimestamp((NOW - days * DAY) / 1000, timezone.utc).isoformat(),
        "saved": True,
        "archived": False,
        "author": "",
    } | kw


def seed(db, owned):
    batch = recommend(db, "cold", now=NOW, owned=owned, mode="experiment")
    assert batch["arm"] == "baseline"
    for i, x in enumerate(batch["items"][:3]):
        record(db, f"view{i}", "cold", x["id"], "exposure", NOW)
    item = batch["items"][0]["id"]
    record(db, "like", "cold", item, "like", NOW)
    record(db, "second", "cold", batch["items"][1]["id"], "like", NOW)
    return item


def test_no_fill_no_social_and_no_technical_signal(db):
    assert not recommend(db, "blank", now=NOW)["items"]
    cards = [
        saved(1, title="Instagram"),
        saved(2, url="https://www.facebook.com/story"),
        saved(3, saved=False),
        saved(4, archived=True),
        saved(5),
        saved(6, kind="note", url="", note="一句話", title=""),
    ]
    plan = recommend(db, "mine", now=NOW, owned=cards)
    # V5 forbids substituting the first line of a private note for its missing title.
    assert {x["id"] for x in plan["items"]} == {"saved-5"}
    assert "一句話" not in str(plan)
    assert history(db, NOW).preference == {} and metrics(db, NOW) == {}
    with pytest.raises(ValueError, match="batch_exists"):
        recommend(db, "mine", now=NOW, owned=cards)


def test_eligibility_before_ranking(db):
    owned = [saved(i) for i in range(150)]
    out = recommend(db, "scoped", owned=owned, now=NOW, platform="site149", limit=1)
    assert out["items"][0]["id"] == "saved-149" and out["eligible"] == 1
    assert not recommend(db, "blocked", owned=owned, now=NOW, platform="site149", blocked={"site149"})["items"]


def test_channel_identity_rotation_and_cap(db):
    for channel in (CHANNEL, "UC" + "b" * 22):
        subscribe(db, "youtube-channel", channel, authorized=True, now=NOW)

    def fixture(s, *_):
        channel = s.url.split("=")[-1]
        offset = 10 if channel == CHANNEL else 20
        return Reply(200, {}, xml(s.kind, range(offset, offset + 6), channel=channel))

    tick(db, fixture, now=lambda: NOW)
    plan = recommend(db, "rotate", now=NOW)
    sources = [x["source"] for x in plan["items"]]
    assert len(set(sources[:2])) == 2 and sources[0] == sources[2] and sources[1] == sources[3]
    assert sorted(Counter(sources).values()) == [2, 2] and plan["eligible"] == 12


def test_duplicate_and_manual_title(db, rss):
    other = subscribe(db, "rss", "https://other.example/rss", authorized=True, now=0)
    tick(db, lambda *_: Reply(200, {}, xml("rss", (1,))), now=lambda: NOW)
    owned = saved(0, url="https://ARTICLE.example:443/rss/1", title="人工標題")
    plan = recommend(db, "manual", now=NOW, owned=[owned])
    assert plan["eligible"] == 1 and plan["items"][0]["title"] == "人工標題"
    assert set(plan["items"][0]["sources"]) == {rss.source_id, other.source_id, "site0"}
    assert not recommend(db, "archive", now=NOW, owned=[owned | {"archived": True}])["items"]
    set_active(db, rss.source_id, False, now=NOW)
    assert recommend(db, "single", now=NOW)["items"][0]["sources"] == [other.source_id]


def test_order_independent_and_exposure_fairness(db):
    cards = [saved(i) for i in range(6)]
    initial = recommend(db, "one", now=NOW, owned=cards)["items"]
    assert [c["id"] for c in initial] == [c["id"] for c in recommend(db, "two", now=NOW, owned=cards[::-1])["items"]]
    first = initial[0]["id"]
    record(db, "show", "one", first, "exposure", NOW)
    remaining = recommend(db, "three", now=NOW, owned=cards)["items"]
    assert {c["id"] for c in remaining} == {c["id"] for c in initial[1:]}
    assert recommend(db, "later", now=NOW + DAY, owned=cards)["items"][-1]["id"] == first


def test_event_identity_and_completion(db):
    item = saved(1)
    recommend(db, "b", now=NOW, owned=[item])
    args = ("b", item["id"])
    with pytest.raises(ValueError, match="exposure_required"):
        record(db, "false", *args, "like", NOW)
    assert record(db, "show", *args, "exposure", NOW) == "applied"
    assert record(db, "show", *args, "exposure", NOW) == "duplicate"
    with pytest.raises(ValueError, match="already_exposed"):
        record(db, "again", *args, "exposure", NOW)
    with pytest.raises(ValueError, match="event_collision"):
        record(db, "show", *args, "like", NOW)
    record(db, "open", *args, "read", NOW)
    assert not history(db, NOW).preference
    with pytest.raises(ValueError, match="confirmation"):
        record(db, "done", *args, "finish", NOW)
    record(db, "done", *args, "finish", NOW, confirmed=True)
    capped = history(db, NOW).preference
    for action in ("save", "like", "starred"):
        record(db, action, *args, action, NOW, confirmed=True)
    assert capped == history(db, NOW).preference
    record(db, "undo-star", *args, "unstar", NOW, target="starred", confirmed=True)
    assert "starred" not in metrics(db, NOW)["baseline"]
    assert metrics(db, NOW)["baseline"]["per_100_exposures"]["finish"] == 100


def test_position_propensity_decay_and_sample_shrinkage(db):
    assert (correction(1), correction(10), decay(30 * DAY)) == (1, 2, 0.5)
    cards = [saved(i) for i in range(5)]
    plan = recommend(db, "p", now=NOW, owned=cards)
    for n in [0, 4]:
        item = plan["items"][n]
        record(db, f"shown{n}", "p", item["id"], "exposure", NOW)
        record(db, f"liked{n}", "p", item["id"], "like", NOW)
    a, b = ["source:" + plan["items"][n]["source"] for n in (0, 4)]
    initial = history(db, NOW).preference
    assert initial[a] == pytest.approx(3 / 5) and initial[b] == pytest.approx(6 / 6)
    assert history(db, NOW + 30 * DAY).preference[a] < initial[a]
    for day, batch in enumerate(("s1", "s2", "s3"), 1):
        at = NOW + day * DAY
        recommend(db, batch, now=at, owned=cards)
        record(db, "v" + batch, batch, plan["items"][0]["id"], "exposure", at)
    assert history(db, NOW + 3 * DAY).preference[a] < initial[a]


def test_cooldown_dislike_retraction(db):
    owned = [saved(1), saved(2), saved(3)]
    recommend(db, "view", now=NOW, owned=owned)
    for i, action in ((1, "skip"), (2, "dislike")):
        record(db, f"v{i}", "view", f"saved-{i}", "exposure", NOW)
        record(db, action, "view", f"saved-{i}", action, NOW)
    assert recommend(db, "hidden", now=NOW + DAY - 1, owned=owned)["eligible"] == 1
    assert recommend(db, "later", now=NOW + DAY, owned=owned)["eligible"] == 2
    with pytest.raises(ValueError, match="inactive_signal"):
        record(db, "cross", "view", "saved-1", "retract", NOW, target="dislike")
    record(db, "undo", "view", "saved-2", "retract", NOW + DAY, target="dislike")
    assert recommend(db, "again", now=NOW + DAY, owned=owned)["eligible"] == 3
    assert "source:site2" not in history(db, NOW + DAY).preference
    assert history(db, NOW).preference["source:site2"] < 0
    with pytest.raises(ValueError, match="inactive_signal"):
        record(db, "twice", "view", "saved-2", "retract", NOW + DAY, target="dislike")


def test_same_pool_experiment_and_reason(db):
    cards = [saved(i, days=40 + i) for i in range(14)]
    item = seed(db, cards)
    ref = recommend(db, "ref", owned=cards, now=NOW + DAY, mode="baseline")
    trial = recommend(db, "trial", owned=cards, now=NOW + DAY, mode="experiment")
    assert ref["eligible"] == trial["eligible"] == 14
    assert Counter(x["lane"] for x in trial["items"]) == {"personal": 7, "fresh": 2, "explore": 1}
    assert all(x["why"] and x["quality"] == "Q1" for x in trial["items"])
    liked = next(c for c in trial["items"] if c["id"] == item)
    assert liked["position"] <= 2 and "喜歡" in " ".join(liked["why"])
    assert "回饋" in " ".join(liked["why"]) and "曝光校正" not in " ".join(liked["why"])
    assert "重溫舊藏" in trial["items"][-1]["why"]
    record(db, "undo", "cold", item, "retract", NOW, target="like")
    assert len(history(db, NOW).feedback) == 1
    assert recommend(db, "reset", now=NOW, owned=cards, mode="experiment")["arm"] == "baseline"


def test_explicit_rules_survive_undo_and_explore_can_be_empty(db):
    cards = [saved(i) for i in range(12)]
    first = seed(db, cards)
    profile = {"rev": 2, "weights": {"tag:topic11": 7}}
    trial = recommend(db, "trial", now=NOW + DAY, owned=cards, profile=profile, mode="experiment")
    assert trial["items"][0]["id"] == "saved-11" and trial["profile_rev"] == 2
    assert len(trial["items"]) == 9 and not any(x["lane"] == "explore" for x in trial["items"])
    record(db, "undo", "cold", first, "retract", NOW, target="like")
    assert recommend(db, "reset", now=NOW + DAY, owned=cards, profile=profile)["items"][0]["id"] == "saved-11"


def test_quality_by_evidence_type():
    assert quality("Facebook |", "long" * 500) == "Q0"
    assert quality("看風景", "37 則留言") == "Q1"
    assert quality("看風景", "影片說明", kind="video", evidence="body", verified=True, full_text="描述" * 500) == "Q2"
    assert (
        quality("看風景", "影片說明", kind="video", evidence="transcript", verified=True, full_text="完整逐字稿")
        == "Q3"
    )
    assert quality("測試", kind="repository", evidence="readme", verified=False, full_text="一段文字") == "Q1"
    assert quality("測試", kind="repository", evidence="readme", verified=True, full_text="說明") == "Q3"


def test_guid_survives_changed_url(db, rss):
    tick(db, lambda *_: Reply(200, {}, xml("rss", (1,))), now=lambda: NOW)
    original = recommend(db, "original", now=NOW)["items"][0]
    item = original["id"]
    mine = saved(1, url=original["url"], id=item, title="我的標題")
    tick(db, lambda *_: Reply(200, {}, xml("rss", (1,), base="https://new.example")), now=lambda: NOW + DAY)
    merged = recommend(db, "changed", now=NOW + DAY, owned=[mine])
    assert len(merged["items"]) == 1 and merged["items"][0]["title"] == "我的標題"
    record(db, "seen", "original", item, "exposure", NOW)
    record(db, "no", "original", item, "dislike", NOW)
    assert recommend(db, "suppress", now=NOW + DAY)["eligible"] == 0


def test_ineligible_local_link_does_not_block_other_cards(db):
    result = recommend(db, "safe", now=NOW, owned=[saved(1, url="http://localhost/path"), saved(2)])
    assert [x["id"] for x in result["items"]] == ["saved-2"]


def test_exposure_cools_canonical_and_stable_id_from_actual_view(db):
    original = saved(1)
    variants = [saved(2, url="https://U1.example:443/story"), saved(1, url="https://new.example/story")]
    recommend(db, "preload", now=NOW, owned=[original])
    assert recommend(db, "next", now=NOW + DAY, owned=[original])["eligible"] == 1
    record(db, "shown", "preload", original["id"], "exposure", NOW + DAY)
    profile = {"rev": 1, "weights": {"source:site1": 100, "source:site2": 100}}
    assert not recommend(db, "early", now=NOW + 2 * DAY - 1, owned=variants, profile=profile)["items"]
    assert recommend(db, "due", now=NOW + 2 * DAY, owned=variants)["eligible"] == 2
    assert recommend(db, "zero", now=NOW + 2 * DAY, owned=variants, limit=0)["items"] == []
    assert metrics(db, NOW + 2 * DAY)["baseline"]["exposures"] == 1


def test_warmup_counts_distinct_active_feedback_and_impressions(db):
    cards = [saved(i) for i in range(4)]
    recommend(db, "plan", now=NOW, owned=cards)
    for i in (0, 1):
        record(db, f"shown{i}", "plan", f"saved-{i}", "exposure", NOW)
        record(db, f"like{i}", "plan", f"saved-{i}", "like", NOW)
    assert not history(db, NOW).warm
    record(db, "undo", "plan", "saved-1", "retract", NOW, target="like1")
    record(db, "star", "plan", "saved-0", "starred", NOW, confirmed=True)
    record(db, "third", "plan", "saved-2", "exposure", NOW)
    record(db, "opened", "plan", "saved-2", "read", NOW)
    assert recommend(db, "cold", now=NOW, owned=cards)["arm"] == "baseline"
    record(db, "skip", "plan", "saved-2", "skip", NOW + 1)
    warm = recommend(db, "warm", now=NOW + DAY, owned=cards)
    assert warm["arm"] == "personal" and warm["eligible"] == 3
    record(db, "cancel", "plan", "saved-2", "retract", NOW + DAY, target="skip")
    assert not history(db, NOW + DAY).warm
    assert not history(db, NOW + DAY - 1, excluded=frozenset(history(db, NOW).feedback)).warm


def test_retracted_skip_does_not_clear_exposure_or_create_a_preference(db):
    cards = [saved(1)]
    recommend(db, "view", now=NOW, owned=cards)
    record(db, "seen", "view", "saved-1", "exposure", NOW)
    record(db, "skip", "view", "saved-1", "skip", NOW + 10)
    record(db, "undo", "view", "saved-1", "retract", NOW + 20, target="skip")
    assert not history(db, NOW + 20).preference
    assert not recommend(db, "early", now=NOW + DAY - 1, owned=cards)["items"]
    assert recommend(db, "due", now=NOW + DAY, owned=cards)["eligible"] == 1


def test_platform_only_weight_score_floor_and_no_filler(db):
    cards = [saved(i, days=i, tags=[]) for i in range(3)]
    plan = recommend(db, "initial", now=NOW, owned=cards)
    for c in plan["items"]:
        record(db, c["id"], "initial", c["id"], "exposure", NOW)
    record(db, "no", "initial", "saved-0", "dislike", NOW)
    record(db, "yes", "initial", "saved-1", "like", NOW)
    # First slot: -6 / (4 + 1) * 0.25 = -0.3. At 16 1/3 days freshness is exactly 0.3.
    targets = [saved(3, days=49 / 3, source="site0"), saved(4, days=40, source="site0")]
    for mode in ("personal", "experiment"):
        plan = recommend(db, mode, now=NOW, owned=targets, mode=mode)
        assert plan["arm"] == mode and plan["eligible"] == 0 and not plan["items"]
    assert recommend(db, "rotate", now=NOW, owned=targets, mode="baseline")["eligible"] == 2
    profile = {"rev": 1, "weights": {"tag:topic3": 1}}
    result = recommend(db, "rule", now=NOW, owned=targets, profile=profile)
    assert [x["score"] for x in result["items"]] == [0]
    assert "明示偏好" in "".join(result["items"][0]["why"])
    assert not recommend(db, "block", now=NOW, owned=targets, profile=profile, blocked={"site0"})["items"]
    fresh = recommend(db, "fresh", now=NOW, owned=[saved(5, source="site0"), saved(6)])["items"]
    assert fresh[1]["score"] == 0.7 and "同平台的負向回饋" in "".join(fresh[1]["why"])
    assert "依收藏時間排序" in fresh[0]["why"] and "回饋" not in "".join(fresh[0]["why"])


def test_weak_content_and_title_only_video_limit(db):
    promo = "免費下載工具箱 https://ad.example 限時優惠"
    prose = "逐步比較兩種資料庫查詢方式的記憶體使用量。"
    cards = [
        saved(1, url="", summary=prose),
        saved(2, url="", content="閱讀 2 https://link.example/only"),
        saved(3, url="", kind="note", note="私人草稿"),
        saved(4, url="", content=prose),
        saved(5, kind="youtube", content=promo, fetch_status="fetch_blocked"),
        saved(6, kind="youtube", evidence={"kind": "legacy_fetch_blocked"}),
        saved(7, kind="video", fetch_status="fetch_blocked"),
        saved(
            8,
            kind="youtube",
            fetch_status="fetch_blocked",
            content=promo + "\n" + prose,
            evidence_level="L3",
            evidence={"kind": "transcript", "rights": "full"},
        ),
        saved(9, kind="github", source="github"),
    ]
    plan = recommend(db, "limited", now=NOW, owned=cards)
    selected = {c["id"]: "".join(c["why"]) for c in plan["items"]}
    assert plan["eligible"] == 6 and len(selected) == 5
    assert "筆記" in selected["saved-3"] and "未附原址" in selected["saved-4"]
    assert "GitHub" in selected["saved-9"] and "受阻" not in selected["saved-8"]
    assert "私人草稿" not in str(plan) and "尚未看過" not in str(plan) and prose not in str(plan)
    blocked = [k for k in ("saved-6", "saved-7") if k in selected]
    assert len(blocked) == 1 and "逐字稿" in selected[blocked[0]]
    record(db, "show", "limited", blocked[0], "exposure", NOW)
    second = recommend(db, "remaining", now=NOW, owned=cards)
    assert {c["id"] for c in second["items"]} - selected.keys() == {"saved-6", "saved-7"} - set(blocked)


def test_promotional_subscription_excerpt_stays_out_of_deck(db, rss):
    feed = xml("rss", (1,)).replace("本期節錄".encode(), b"Free download https://ad.example")
    tick(db, lambda *_: Reply(200, {}, feed), now=lambda: NOW)
    assert db.execute("SELECT count(*) FROM entries").fetchone()[0] == 1
    assert recommend(db, "unfilled", now=NOW)["items"] == []
