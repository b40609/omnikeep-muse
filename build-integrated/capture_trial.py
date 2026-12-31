"""Opt-in live acceptance on an empty non-root Linux HOME. No direct worker calls."""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from bundle import build

# The final entry of each channel is the negative control. No incident URLs or personal samples.
CASES = {
    "facebook": [
        "https://www.facebook.com/share/r/165M9sVrKY/",
        "https://www.facebook.com/smithsonian.serc/posts/4713851741967001",
        "https://www.facebook.com/NASA/",
    ],
    "instagram": [
        "https://www.instagram.com/p/CTpze12Jlj1/",
        "https://www.instagram.com/reel/DcuQVFLvJMX/",
        "https://www.instagram.com/nasa/",
    ],
    "x": [
        "https://x.com/OpenAI/status/2065225362544726371",
        "https://x.com/eladgil/status/2133665154470683001",
        "https://x.com/jack/status/20",
    ],
    "youtube": [
        "https://www.youtube.com/watch?v=w3jLJU7DT5E",
        "https://www.youtube.com/shorts/p4m6LUgD_Hk",
        "https://www.youtube.com/channel/UC_x5XG1OV2P6uZZ5FSM9Ttw",
    ],
    "threads": [
        "https://www.threads.net/@zuck/post/DFNf73PJxOQ",
        "https://www.threads.com/@mosseri/post/DS76UiklIDf",
        "https://www.threads.net/@instagram",
    ],
    "reddit": [
        "https://www.reddit.com/r/IAmA/comments/z1c9z/i_am_barack_obama_president_of_the_united_states/",
        "https://www.reddit.com/r/IAmA/comments/z1c9z/comment/c60mkfj/",
        "https://www.reddit.com/r/IAmA/",
    ],
    "web": [
        "https://developer.mozilla.org/zh-TW/docs/Glossary/HTTP",
        "https://go.dev/blog/go1.22",
        "https://blog.rust-lang.org/2025/02/20/Rust-1.85.0/",
        "https://web.dev/articles/vitals",
        "https://developer.mozilla.org/zh-TW/docs/Web/JavaScript/Guide/Introduction",
        "https://web.dev/articles/optimize-lcp",
        "https://example.org/",
    ],
    "feed": [
        "https://wordpress.org/news/feed/",
        "https://blog.rust-lang.org/feed.xml",
        "https://simonwillison.net/atom/everything/",
        "https://blog.rust-lang.org/feed.xml#https://blog.rust-lang.org/2026/12/24/Rust-1.101.0/",
        "https://feeds.bbci.co.uk/news/technology/rss.xml",
    ],
}

# Fixed review anchors for this run, checked against article bodies and the
# matching feed entries. A changing feed must be reviewed again on a miss.
ANCHORS = {
    "https://go.dev/blog/go1.22": "math/rand/v2",
    "https://blog.rust-lang.org/2025/02/20/Rust-1.85.0/": "RPIT",
    "https://web.dev/articles/vitals": "web-vitals",
    "https://developer.mozilla.org/zh-TW/docs/Web/JavaScript/Guide/Introduction": "原型",
    "https://web.dev/articles/optimize-lcp": "First Contentful Paint",
    "https://wordpress.org/news/feed/": "Firefox",
    "https://blog.rust-lang.org/feed.xml": "rustup",
    "https://blog.rust-lang.org/feed.xml#https://blog.rust-lang.org/2026/12/24/Rust-1.101.0/": "Cargo",
}


def run(home, wheels):
    app = home / ".omnikeep-cli/omnikeep"

    def call(*args, raw=b""):
        p = subprocess.run(
            args, input=raw, cwd=home, env={**os.environ, "HOME": str(home)}, capture_output=True, timeout=240
        )
        if p.returncode:
            raise RuntimeError(f"CLI failed: {args[1]}, exit {p.returncode}")
        return json.loads(p.stdout)

    package = home / "omnikeep.pyz"
    package.write_bytes(build())
    install = call(sys.executable, "-I", package, "install", *(["--wheels", wheels] if wheels else []))
    blank = call(app, "init")
    assert blank["blank"] and blank == call(app, "blank")
    started = time.time()
    records = {}
    for channel, urls in CASES.items():
        for i, url in enumerate(urls):
            t0 = time.monotonic()
            got = call(app.with_name("ok"), "add", raw=url.encode())
            latency = round(1000 * (time.monotonic() - t0))
            replay = call(app, "save", raw=url.encode())
            item = got["item_id"]
            assert got["status"] == "saved" and got["wake_requested"] and not got["replayed"]
            assert replay["item_id"] == item and replay["replayed"] and got["sha256"] == replay["sha256"]
            records[item] = dict(
                channel=channel,
                url=url,
                negative=i == len(urls) - 1,
                save_ms=latency,
                first_state=got["capture"]["state"],
                first_stage=got["capture"]["stage"],
            )
    while True:
        status = call(app, "status")
        counts = status["capture"]["counts"]
        if time.time() - started >= 180 or not counts.get("pending") and not counts.get("running"):
            break
        time.sleep(1)
    assert status["library"] == len(records) and not status["pending"]["total"] and not status["sources"]
    for item, record in records.items():
        card = call(app, "detail", item)
        assert card["id"] == item and card["url"] == record["url"]
        local = card["local_summary"]
        assert not card["analysis"]
        source = card.get("provenance") or {}
        if record["negative"]:
            assert not local
        if record["channel"] not in {"web", "feed"}:
            if card["evidence"]["origin"] == "fxembed":
                assert source["platform"] == "x" and source["method"] == "fxembed-v2"
            if record["negative"]:
                assert not local
            if source.get("method") in {"oembed", "open-graph"}:
                assert not local and card["evidence_level"] in {"L1", "L2"}
        if local:
            assert card["evidence_level"] == "L3" and local["content_rev"] == card["content_rev"]
            assert local["summary"] == card["summary"] == "\n".join(local["quotes"])
            assert all(q in card["content"] for q in local["quotes"])
            assert 0 < len(card["summary"]) < len(card["content"])
            assert all(q not in card["title"] for q in local["quotes"])
            if "entries" in source:
                for quote, index in zip(local["quotes"], local["entry_indexes"], strict=True):
                    entry = source["entries"][index]
                    assert quote in card["content"][entry["start"] : entry["end"]]
                record.update(used=source["used"], total=source["total"], quoted=local["quoted_entries"])
                if "#" in record["url"]:
                    assert source["method"] == "entry" and source["entries"][0]["id"] == record["url"].split("#", 1)[1]
            record["summary_sha256"] = hashlib.sha256(local["summary"].encode()).hexdigest()
            anchor = ANCHORS.get(record["url"])
            record["fact_checked"] = bool(anchor and anchor not in card["title"] and anchor in local["summary"])
        if card["cover"]:
            cover = call(app, "cover", item)
            image = base64.b64decode(cover["base64"], validate=True)
            assert image.startswith(b"\xff\xd8") and hashlib.sha256(image).hexdigest() == card["cover"]["sha256"]
        record.update(
            level=card["evidence_level"],
            method=card["summary_method"],
            ver=card["content_rev"],
            source=(card.get("provenance") or {}).get("method"),
            cover=(card["cover"] or {}).get("kind"),
            cover_reason=(card.get("provenance") or {}).get("cover_reason"),
            body_chars=len(card["content"]),
            summary_chars=len(card["summary"] or ""),
            progress_ms=card["capture"]["updated_ms"] - int(datetime.fromisoformat(card["created"]).timestamp() * 1000),
            **{k: card["capture"][k] for k in ("state", "reason", "requests", "fetch_attempts", "attempts")},
        )
    assert len(records) == sum(map(len, CASES.values()))
    assert all(r["first_state"] == "pending" and r["first_stage"] == "fetch" for r in records.values())
    assert len(call(app, "muse-pending")["items"]) == sum(bool(r["method"]) for r in records.values())
    return dict(
        install=install,
        blank=blank,
        started_ms=int(started * 1000),
        elapsed_s=round(time.time() - started, 1),
        saved=len(records),
        checks=["save", "replay", "raw_url", "same_item", "quoted_spans", "cover_readback"],
        all_channels_passed=all(r["negative"] or r.get("fact_checked", False) for r in records.values()),
        results=list(records.values()),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or os.getuid() == 0:
        raise SystemExit("requires non-root Linux")
    with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
        print(json.dumps(run(Path(folder), args.wheels), indent=2))
