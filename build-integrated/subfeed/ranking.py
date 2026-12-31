"""Private candidate retrieval, evidence gating, scoring and constrained selection."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .policy import SOCIAL, VIDEO, canonical, key, public_url, quality, under, weak_card
from .signals import History, history
from .store import encode, transaction
from .worker import DAY, inventory

MODES = {"baseline", "personal", "experiment"}
PLATFORM_WEIGHT = 0.25
PLATFORM_LABELS = {
    "youtube": "YouTube",
    "youtube-channel": "YouTube",
    "github": "GitHub",
    "github-releases": "GitHub",
}
FEEDBACK_LABELS = {"like": "喜歡", "save": "收藏", "starred": "加星", "finish": "讀完", "skip": "跳過"}


def _owned(card):
    """Project a keepcore detail without persisting its note, full text or analysis."""
    if card.get("saved") is not True:
        return None
    try:
        url = public_url(card["url"]) if card["url"] else ""
    except ValueError:
        # Core accepts some personal links (e.g. intranet hosts) outside this draft's URL policy.
        return None
    host = urlsplit(url).hostname or ""
    kind = card["kind"]
    if under(host, SOCIAL):
        kind = "social"
    elif under(host, VIDEO) or kind in ("youtube", "reel"):
        kind = "video"
    elif kind == "link":
        kind = "article"
    elif kind in ("repo", "github"):
        kind = "repository"
    title = card["title"]
    evidence = card.get("evidence", {})
    proof = str(evidence.get("kind", ""))
    level = card.get("evidence_level", "L0")
    body = card.get("content", "")
    excerpt = body if level == "L2" and evidence.get("rights") in {"excerpt", "full"} else ""
    grade = quality(
        title,
        excerpt,
        kind=kind,
        evidence={"article": "body", "document": "body"}.get(proof, proof),
        verified=level == "L3" and evidence.get("rights") == "full",
        full_text=body,
    )
    source = card["source"] if card["source"] != "user" else (host or "user")
    return {
        "item_id": card["id"],
        "url": card["url"],
        "title": title,
        "tags": card["tags"],
        "kind": kind,
        "author": card["author"],
        "revision": card["rev_seq"],
        "quality": grade,
        "weak": weak_card(kind, url, title, body),
        "blocked_video": kind == "video"
        and grade == "Q1"
        and (proof == "legacy_fetch_blocked" or card.get("fetch_status") == "fetch_blocked"),
        "source": source,
        "platform": card["source"],
        "first_ms": int(datetime.fromisoformat(card["created"]).timestamp() * 1000),
        "saved": True,
        "archived": card["archived"],
        "disliked": "dislike" in card.get("feedback", {}),
        "cooldown": card.get("cooldown_until_ms", 0),
        "starred": card.get("starred", False),
        "read": card.get("read", False),
        "published": card.get("published", ""),
        "summary": card.get("summary"),
        "analysis_status": card.get("analysis_status", "needs_content"),
    }


def identity(item):
    return key("url", canonical(item["url"])) if item["url"] else key("item", item["item_id"])


PLATFORM_DOMAINS = {
    "github": ("github.com",),
    "youtube": VIDEO,
    "instagram": ("instagram.com",),
    "reddit": ("reddit.com", "redd.it"),
    "tiktok": ("tiktok.com",),
    "facebook": ("facebook.com", "fb.com", "fb.watch"),
    "x": ("x.com", "twitter.com"),
}


def _matches(item, platform):
    if not platform or platform in (item["platform"], item["source"]):
        return True
    domains = PLATFORM_DOMAINS.get(platform.casefold())
    return bool(domains and under(urlsplit(item["url"]).hostname or "", domains))


def eligible_items(db, owned, blocked, platform, suppressed, now):
    # A manual title has priority even if the user supplied only a link.
    groups = defaultdict(list)
    saved_ids = {}
    platforms = dict(db.execute("SELECT id,kind FROM sources"))
    for card in owned:
        item = _owned(card)
        if item:
            item["platform"] = platforms.get(item["source"], item["platform"])
            if item["archived"]:
                suppressed.add(identity(item))
            groups[identity(item)].append(item)
            saved_ids[item["item_id"]] = identity(item)
    for item in inventory(db):
        # A GUID can survive an upstream URL edit. Never return that stable ID twice.
        digest = saved_ids.get(item["item_id"], identity(item))
        weak = weak_card(item["kind"], item["url"], item["title"], item["excerpt"])
        groups[digest].append(item | {"saved": False, "weak": weak})
    for digest, group in groups.items():
        if digest in suppressed or any(x.get("disliked") or x.get("cooldown", 0) > now for x in group):
            continue
        allowed = [x for x in group if x["source"] not in blocked and _matches(x, platform)]
        if not allowed:
            continue
        chosen = min(allowed, key=lambda x: (not x["saved"], x["weak"], -int(x["quality"][1]), x["item_id"]))
        if chosen["quality"] == "Q0" or chosen["weak"]:
            continue
        yield chosen | {"canonical": digest, "sources": sorted({x["source"] for x in allowed})}


def _features(item):
    tags = {tag.casefold().strip() for tag in item["tags"] if tag.strip()}
    source = item["source"].removeprefix("sub:")
    features = {"source:" + source}
    if item["author"]:
        features.add("author:" + item["author"].casefold())
    for tag in tags:
        features.update({"tag:" + tag, "topic:" + tag})
    return sorted(features)


def _score(item, hist: History, weights, now):
    features = _features(item)
    explicit = {f: weights[f] for f in features if weights.get(f)}
    learned = {f: hist.preference[f] for f in features if hist.preference.get(f)}
    manual = sum(explicit.values())
    behavior = sum(learned.values()) / max(1, len(learned))
    # Legacy sources can denote an entire platform, unlike a specific subscription or host.
    platform_source = item["source"] == item["platform"] and not item["source"].startswith("sub:")
    if platform_source and learned.keys() == {"source:" + item["source"]}:
        behavior *= PLATFORM_WEIGHT
    date = item.get("published_ms") or item["first_ms"]
    if date > now:
        date = min(now, item["first_ms"])
    age = max(0, now - date)
    fresh = 1 / (1 + age / (7 * DAY))
    score = round(behavior + fresh, 6)
    return item | {
        "features": features,
        "manual": manual,
        "explicit": explicit,
        "learned": learned,
        "platform_source": platform_source,
        "feedback": hist.feedback.get(item["canonical"]),
        "personal": score,
        "age": age,
        "date_label": "發布"
        if item.get("published_ms") and item["published_ms"] <= now
        else ("收藏" if item["saved"] else "收錄"),
        "fresh": round(fresh, 6),
        "seen": hist.views[item["canonical"]],
        "source_views": hist.source_views[item["source"]],
        "host": urlsplit(item["url"]).hostname or "",
    }


def _lane(arm, pos):
    if arm == "baseline":
        return "rotate"
    if arm == "experiment":
        if pos % 10 == 0:
            return "explore"
        if pos % 10 in {4, 8}:
            return "fresh"
    return "personal"


def _explain_feature(feature, item):
    kind, value = feature.split(":", 1)
    if kind == "source":
        return "同平台" if item["platform_source"] else "同來源"
    return {"tag": "標籤", "topic": "主題", "author": "作者"}[kind] + "「" + value + "」"


def _reasons(item, lane, source_count):
    platform = item["platform"]
    label = PLATFORM_LABELS.get(platform, item["host"] or platform)
    if item["kind"] == "note":
        origin = "你的筆記"
    elif not item["url"]:
        origin = "本機收藏，有可讀文字但未附原址"
    else:
        kind = {"repository": "專案", "video": "影片", "release": "版本更新"}.get(item["kind"], "文章")
        origin = ("收藏的" if item["saved"] else "訂閱的") + f" {label} {kind}"
    why = [origin]
    if lane == "rotate":
        why.append(f"來源輪替，本批同來源第 {source_count} 張")
    elif lane == "explore":
        why.append("重溫舊藏" if item["saved"] else "低曝光訂閱")
    elif lane == "personal" and item["learned"]:
        feature = max(item["learned"], key=lambda f: abs(item["learned"][f]))
        direction = "正向" if item["learned"][feature] > 0 else "負向"
        why.append(f"參考{_explain_feature(feature, item)}的{direction}回饋")
        if item["feedback"]:
            why.append("你曾對這張卡選擇「" + FEEDBACK_LABELS[item["feedback"]] + "」")
    else:
        why.append(f"依{item['date_label']}時間排序")
    if item["manual"]:
        direction = "提高順位" if item["manual"] > 0 else "降低順位"
        rules = "、".join(_explain_feature(f, item) for f in sorted(item["explicit"]))
        why.append(f"依明示偏好，{rules}{direction}")
    if item.get("blocked_video"):
        why.append("擷取受阻，僅依標題推薦，尚無可核對的逐字稿")
    return why


def _select(pool, arm, limit):
    sources, domains, picked = Counter(), Counter(), set()
    blocked_video_picked = False
    for pos in range(1, limit + 1):
        lane = _lane(arm, pos)

        def order(x, lane=lane):
            sid = x["source"]
            fairness = (sources[sid], x["seen"] > 0, domains[x["host"]], x["source_views"])
            if lane == "rotate":
                criteria = fairness + (x["age"],)
            elif lane == "explore":
                criteria = (x["source_views"], x["seen"], -x["age"])
            else:
                criteria = (-x[lane],) + fairness
            return (-x["manual"], *criteria, x["canonical"])

        available = [
            x
            for x in pool
            if x["canonical"] not in picked
            and sources[x["source"]] < 2
            and not (blocked_video_picked and x.get("blocked_video"))
        ]
        if lane == "explore":
            available = [
                x
                for x in available
                if (x["saved"] and x["age"] >= 30 * DAY) or (not x["saved"] and x["source_views"] < 3)
            ]
        if not available:
            if lane == "explore":
                continue
            break
        item = min(available, key=order)
        picked.add(item["canonical"])
        sources[item["source"]] += 1
        domains[item["host"]] += 1
        if item.get("blocked_video"):
            blocked_video_picked = True
        why = _reasons(item, lane, sources[item["source"]])
        score = (
            item["personal"] if lane == "personal" else item["fresh"] if lane != "explore" else -item["source_views"]
        )
        yield item | {"lane": lane, "why": why, "score": score}


def recommend(
    db,
    batch: str,
    *,
    now: int,
    owned=(),
    profile=None,
    limit=10,
    mode="personal",
    platform=None,
    blocked=(),
    suppressed=(),
    omit=(),
):
    """Plan once with a fresh batch ID. A plan does not count as exposure."""
    if not batch or mode not in MODES or type(limit) is not int or not 0 <= limit <= 100:
        raise ValueError("bad_plan")
    profile = profile or {"weights": {}, "rev": 0}
    weights = {k.casefold(): v for k, v in profile["weights"].items()}
    if any(type(v) is not int or abs(v) > 100 for v in weights.values()):
        raise ValueError("bad_weight")
    with transaction(db):
        if db.execute("SELECT 1 FROM batches WHERE id=?", (batch,)).fetchone():
            raise ValueError("batch_exists")
        excluded = set(suppressed)
        items = list(eligible_items(db, owned, set(blocked), platform, excluded, now))
        hist = history(db, now, excluded=frozenset(excluded))
        arm = mode if hist.warm else "baseline"
        pool = [
            _score(x, hist, weights, now)
            for x in items
            if x["canonical"] not in hist.hidden and x["item_id"] not in hist.hidden_ids and x["item_id"] not in omit
        ]
        if arm != "baseline":
            pool = [x for x in pool if x["personal"] > 0 or x["manual"] > 0]
        candidates = sorted((x["item_id"], x["revision"], x["source"]) for x in pool)
        db.execute("INSERT INTO batches VALUES(?,?,?,?,?)", (batch, now, arm, profile["rev"], encode(candidates)))
        cards = []
        for pos, x in enumerate(_select(pool, arm, limit), 1):
            db.execute(
                "INSERT INTO slots VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch,
                    pos,
                    x["item_id"],
                    x["canonical"],
                    x["source"],
                    encode(x["features"]),
                    x["lane"],
                    x["score"],
                    encode(x["why"]),
                    x["revision"],
                    x["quality"],
                ),
            )
            card = {
                k: x[k]
                for k in (
                    "url",
                    "title",
                    "kind",
                    "author",
                    "tags",
                    "saved",
                    "source",
                    "sources",
                    "revision",
                    "quality",
                    "lane",
                    "score",
                    "why",
                )
            }
            published = x.get("published", "")
            if not published and x.get("published_ms"):
                published = datetime.fromtimestamp(x["published_ms"] / 1000, timezone.utc).isoformat()
            cards.append(
                card
                | {
                    "id": x["item_id"],
                    "position": pos,
                    "batch_id": batch,
                    "cover": None,
                    "summary": x.get("summary"),
                    "published": published,
                    "created": datetime.fromtimestamp(x["first_ms"] / 1000, timezone.utc).isoformat(),
                    "starred": x.get("starred", False),
                    "archived": False,
                    # A saved card always uses the core flag. Candidate reads are version-specific.
                    "read": x.get("read", False) if x["saved"] else (x["item_id"], x["revision"]) in hist.read_versions,
                    "analysis_status": x.get("analysis_status", "needs_content"),
                }
            )
    return {"batch_id": batch, "arm": arm, "profile_rev": profile["rev"], "eligible": len(pool), "items": cards}
