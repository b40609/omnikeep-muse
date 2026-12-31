"""Opt-in acceptance for the installed Linux ok CLI, using public links and a fresh HOME."""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

CASES = {
    "facebook": [
        "https://www.facebook.com/zuck/posts/10104413015393571",
        "https://www.facebook.com/zuck/posts/10104146268321841",
        "https://www.facebook.com/NASA/posts/pfbid02agzdfha1rfxszzJ1uK6TnN5oyL5wwNMNTrrUTyzj1aQZF9oZ2qfw3bLoHeJwhgw1l",
    ],
    "instagram": [
        "https://www.instagram.com/p/BsOGulcndj-/",
        "https://www.instagram.com/p/CmUv48DLvxd/",
        "https://www.instagram.com/p/fA9uwTtkSN/",
    ],
    "x": [
        "https://x.com/NASA/status/1546621144358391808",
        "https://x.com/NASA/status/1546984126565187584",
        "https://x.com/OpenAI/status/1639297361729191936",
    ],
    "youtube": [
        "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        "https://www.youtube.com/watch?v=R9OHn5ZF4Uo",
        "https://www.youtube.com/watch?v=aircAruvnKk",
    ],
    "threads": [
        "https://www.threads.net/@mosseri/post/C7CXVYIpI0G",
        "https://www.threads.com/@threads/post/C6wWS4SOFMV",
        "https://www.threads.com/@mosseri/post/C7mhi9BPBqW",
    ],
    "reddit": [
        "https://www.reddit.com/r/IAmA/comments/z1c9z/i_am_barack_obama_president_of_the_united_states/",
        "https://www.reddit.com/r/IAmA/comments/2tzjp7/hi_reddit_im_bill_gates_and_im_back_for_my_third/",
        "https://www.reddit.com/r/IAmA/comments/9fagqy/im_nasa_astronaut_scott_tingle_ask_me_anything/",
    ],
    "web": [
        "https://go.dev/blog/go1.22",
        "https://blog.rust-lang.org/2025/02/20/Rust-1.85.0/",
        "https://web.dev/articles/vitals",
    ],
    "rss": [
        "https://wordpress.org/news/feed/",
        "https://www.djangoproject.com/rss/weblog/",
        "https://www.w3.org/blog/feed/",
        "https://ghost.org/changelog/rss/",
    ],
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def inspect_card(call, item, url):
    card = call("detail", item)
    assert card["id"] == item and card["url"] == url and card["saved"] and not card["analysis"]
    local, source, cover = card["local_summary"], card.get("provenance") or {}, card["cover"]
    body, summary = card["content"], card["summary"] or ""
    assert bool(local) == bool(summary)
    if source.get("title_method") == "opening-text":
        assert card["title"] and " ".join(body.split()).startswith(card["title"].removesuffix("…"))
    if source.get("method") in {"public-embed", "player-description"}:
        assert body.strip() and card["evidence_level"] == "L2" and not summary
    if source.get("method") == "public-captions":
        assert card["evidence"]["kind"] == "transcript" and source["video_id"] == source["object_id"]
        assert card["evidence_level"] == "L3" and source["caption_count"] >= 2
        assert source["caption_kind"] in {"manual", "asr"} and source["caption_source"] in {"watch", "youtubei"}
        assert "timedtext" not in json.dumps(source) and "transcript_reason" not in source
    if local:
        assert card["evidence_level"] == "L3" and local["content_rev"] == card["content_rev"]
        assert local["summary"] == summary == "\n".join(local["quotes"]) and len(summary) < len(body)
        assert all(q and q in body and q not in card["title"] for q in local["quotes"])
        if "entries" in source:
            for q, index in zip(local["quotes"], local["entry_indexes"], strict=True):
                entry = source["entries"][index]
                assert q in body[entry["start"] : entry["end"]]
    if cover:
        raw = base64.b64decode(call("cover", item)["base64"], validate=True)
        assert raw.startswith(b"\xff\xd8") and digest(raw) == cover["sha256"]
        if source.get("cover_method") == "text-card":
            assert cover["kind"] == "text-card"
    return {
        "saved": True,
        "title": card["title"],
        "level": card["evidence_level"],
        "cover": cover,
        "source": {
            k: source[k]
            for k in ("method", "used", "total", "cover_method", "cover_reason", "title_method", "preview_method",
                      "preview_reason", "transcript_reason", "caption_language", "relay_reason", "watch_caption_reason",
                      "caption_source", "caption_kind", "caption_count", "caption_retry_reason")
            if k in source
        },
        "body_kind": card["evidence"]["kind"],
        "body_chars": len(body),
        "body_sha256": digest(body.encode()) if body else None,
        "summary_method": card["summary_method"],
        "summary_chars": len(summary),
        "summary_sha256": digest(summary.encode()) if summary else None,
        "quotes_verified": len(local["quotes"]) if local else 0,
        **{k: card["capture"][k] for k in ("state", "reason", "requests", "fetch_attempts", "updated_ms")},
    }


def run(home, package, wheels, cases=CASES, *, youtube_only=False):
    assert cases.keys() == CASES.keys() and all(len(set(urls)) >= 3 for urls in cases.values())
    if youtube_only:
        cases = {"youtube": cases["youtube"]}
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    for key in ("PLAYWRIGHT_BROWSERS_PATH", "LD_LIBRARY_PATH", "FONTCONFIG_FILE", "SSL_CERT_FILE"):
        if key in os.environ:
            env[key] = os.environ[key]
    ok = home / ".omnikeep-cli/ok"

    def call(*args, raw=b""):
        cmd = [sys.executable, "-I", package, *args] if args[0] == "install" else [ok, *args]
        result = subprocess.run(cmd, cwd=home, env=env, input=raw, capture_output=True, timeout=240)
        if result.returncode:
            raise RuntimeError(f"{args[0]} exited {result.returncode}")
        return json.loads(result.stdout)

    installed = call("install", "--wheels", wheels)
    blank = call("init")
    assert blank["blank"] and blank == call("blank") and not blank["space_bound"]
    start = datetime.now(timezone.utc).isoformat()
    records = {}
    for channel, urls in cases.items():
        for url in urls:
            receipt = call("add", raw=(url + "\n").encode())
            assert receipt["status"] == "saved" and receipt["wake_requested"] and not receipt["replayed"]
            item = receipt["item_id"]
            assert item not in records
            records[item] = {"channel": channel, "url": url, "receipt_sha256": receipt["sha256"]}
    deadline = time.monotonic() + 240
    while True:
        status = call("status")
        counts = status["capture"]["counts"]
        if not counts.get("pending") and not counts.get("running"):
            break
        if time.monotonic() > deadline:
            raise TimeoutError(counts)
        time.sleep(1)
    assert status["library"] == len(records) and not status["sources"] and not status["pending"]["total"]
    assert not list((home / ".omnikeep-vm").glob("capture-*.json"))
    for item, row in records.items():
        row.update(inspect_card(call, item, row["url"]))
        print(row["channel"], row["level"], row["reason"], row["title"][:60], file=sys.stderr, flush=True)
    return {
        "package_sha256": digest(package.read_bytes()),
        "browser": installed["browser"],
        "blank": blank,
        "started_utc": start,
        "read_back_utc": datetime.now(timezone.utc).isoformat(),
        "library": status["library"],
        "sources": len(status["sources"]),
        "counts": counts,
        "results": list(records.values()),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("package", type=Path)
    parser.add_argument("--wheels", type=Path, required=True)
    parser.add_argument("--cases", type=Path, help="public URL lists keyed by the eight channel names")
    parser.add_argument("--youtube-only", action="store_true", help="only submit the YouTube links in the case list")
    args = parser.parse_args()
    if sys.platform != "linux" or os.getuid() == 0 or not __debug__:
        raise SystemExit("requires non-root Linux and enabled assertions")
    cases = json.loads(args.cases.read_text(encoding="utf-8")) if args.cases else CASES
    with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
        report = run(Path(folder), args.package.resolve(), args.wheels.resolve(), cases, youtube_only=args.youtube_only)
        print(json.dumps(report, indent=2, ensure_ascii=False))
