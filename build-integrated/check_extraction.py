"""Offline replay of the December 30 review, optionally comparing a fresh probe directory."""

import csv
import json
import sys
from collections import Counter
from itertools import permutations
from pathlib import Path
from urllib.parse import urlsplit

from keep_extract.covers import candidate_url, verified_digest


def records(folder, name):
    return [json.loads(line) for line in (folder / name).read_text(encoding="utf-8").splitlines()]


def replay(folder):
    _, *pages = records(folder, "pages.jsonl")
    rows = {p["id"]: p for p in pages}
    assert len(pages) == len(rows) == len({p["url"] for p in pages}) == 64
    controls = {c["id"]: c for c in records(folder, "controls.jsonl")}
    images = {k: g for g in records(folder, "images.jsonl") for k in g["ids"]}
    uses = Counter(i["sha256"] for i in images.values() if i["result"] == "decoded")

    def hint(key, urls):
        row = rows[key]
        page = row["page"]
        control = controls.get(key, {})
        confirmed = control.get("videos") == 1 and control["url"] == row["url"] and control.get("same_body")
        posters = [control.get("poster")] if confirmed else []
        return candidate_url(row["url"], row["kind"], page["og_urls"], page["canonical"], urls, posters)

    selected = {}
    for key, row in rows.items():
        assert row["saved"] and row["cover"] is None
        assert row["rev"] == (1 if row["level"] == "L0" else 2)
        assert row["fetch_calls"] == int(row["outcome"] != "link_only")
        if key not in images:
            continue
        image = images[key]
        candidate = hint(key, row["page"]["og_images"])
        # A live parser may have seen additional conflicting tags omitted by the old probe.
        if row.get("cover_candidate", candidate) != candidate:
            continue
        if digest := verified_digest(candidate, image, uses):
            selected[key] = digest
    swaps = 0
    for a, b in permutations(selected, 2):
        if urlsplit(images[a]["url"]).hostname == urlsplit(images[b]["url"]).hostname:
            assert hint(a, [images[b]["url"]]) is None, (a, b)
            swaps += 1
    print(dict(Counter(p["level"] for p in pages)), "candidates", sorted(selected), "swaps rejected", swaps)
    return rows, controls, selected, swaps


def check(review: Path, live: Path | None = None):
    old, _, matches, swaps = replay(review)
    with (review / "labels.tsv").open(encoding="utf-8") as f:
        labels = {r["id"]: r["visual"] for r in csv.DictReader(f, delimiter="\t")}
    assert len(matches) == 14 and swaps == 96 and all(labels[k] == "match" for k in matches)
    if live is None:
        return
    new, controls, selected, _ = replay(live)
    assert old.keys() == new.keys()
    terms = {"A06": "slices", "A07": "1.22", "V05": "spring"}
    for key, row in new.items():
        changed = [k for k in ("level", "title", "body_sha256", "outcome") if row[k] != old[key][k]]
        if changed:
            print(key, *changed, row["level"], row["outcome"])
        # Flag source and transport changes for review as well as parser regressions.
        stable = ["url", "kind", "scope", "outcome", "fetch_calls", "http"]
        if key != "A08":
            stable.extend(["level", "evidence", "body_sha256"])
        if key not in terms and key != "R11":
            stable.append("title")
        for field in stable:
            assert row[field] == old[key][field], (key, field)
    for key, term in terms.items():
        assert term in new[key]["title"].casefold() and new[key]["level"] == "L2"
    assert new["R11"]["title"] in (old["R11"]["title"], new["R11"]["page"]["og_title"])
    assert new["A08"]["level"] == "L1" and new["A08"]["chars"] == 0
    assert controls["rust_control"]["chars"] == 0 and "1.86.0" in controls["rust_control"]["title"]
    assert new["A10"]["level"] == "L2" and new["A10"]["evidence"] == "excerpt"
    print("candidate digests requiring new review", sorted(k for k, v in selected.items() if matches.get(k) != v))


if __name__ == "__main__":
    check(*map(Path, sys.argv[1:]))
