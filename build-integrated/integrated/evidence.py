"""Reuse the extractor on the already authorized native feed. Never follow item URLs on refill."""

from keep_extract.net import Failure, LIMIT, Page, canonical, destination
from keepcore.db import number, require
from subfeed.policy import publisher_fields, quality


def prepare_entry(doc):
    from keep_extract.parse import partial, trusted

    # feedparser has already selected the entry by GUID, bounded and stripped the text.
    # Use the same rights, wall, title, length and short-excerpt gates as keep_extract.feed.
    title, text = publisher_fields(doc["title"], doc["excerpt"])
    try:
        candidate = partial(title, text, doc["rights"], "feed_excerpt", "excerpt")
        title, text = candidate.title, candidate.body
    except Failure:
        title, text = "", ""
    return doc | {
        "title": title,
        "author": trusted(doc["author"], 300),
        "excerpt": text,
        "rights": "excerpt" if text else "metadata",
        "quality": quality(title, text, kind=doc["kind"]),
    }


def article(detail, source_url: str, page: Page, rights: str, observed_ms: int):
    from keep_extract.parse import parse

    """A separately authorized, bounded response supplied by the VM only. No inferred full rights."""
    require(detail.get("saved") and detail["url"] == source_url, "source_mismatch")
    require(detail["evidence_level"] == "L0" or detail["evidence"]["origin"] != "user", "user_priority")
    require(page.status == 200 and 0 < len(page.data) <= LIMIT, "bad_page")
    destination(source_url)
    url = canonical(source_url)
    candidate = parse(page, url, url, rights, item_kind=detail["kind"])
    return {
        "kind": candidate.kind,
        "title": candidate.title,
        "author": candidate.author,
        "body": candidate.body,
        "published": candidate.published,
        "origin": "publisher",
        "rights": rights,
        "obtained_at_ms": number(observed_ms, 1),
    }
