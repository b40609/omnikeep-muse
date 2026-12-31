"""Publisher metadata regressions. No live responses or network required."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from check_extraction import replay
from integrated.storage import open_vm
from keep_extract.covers import candidate_url, verified_digest
from keep_extract.net import Failure, Page
from keep_extract.parse import parse
from lab import SCOPE, edit

TARGET = "https://news.example/story"
SLOGAN = "Empowering everyone to build reliable and efficient software."
REPO = "https://github.com/org/project"
IMAGE = "https://opengraph.githubassets.com/" + "a" * 64 + "/org/project"
POSTER = "https://static.media.ccc.de/media/event/2026/123-abc_preview.jpg"


def test_recorded_batch_and_swaps():
    rows, controls, selected, swaps = replay(Path(__file__).resolve().parents[2] / "proof" / "extraction")
    assert set(selected) == set("A12 V01 V02 V03 R01 R02 R04 R05 R06 R07 R09 S06 S07 S08".split())
    assert swaps == 96
    assert rows["A08"]["level"] == "L1" and controls["rust_control"]["chars"] == 0
    assert rows["A10"]["level"] == "L2" and rows["A10"]["evidence"] == "excerpt"
    assert sum(r["level"] == "L0" for r in rows.values()) == 19


def page(head, body=""):
    return Page(200, "text/html", f"<html><head>{head}</head><body>{body}</body></html>".encode())


def og(key, value):
    return f'<meta property="og:{key}" content="{value}">'


@pytest.mark.parametrize("title", ["Go Slices: usage and internals", "Go 1.22 is released!"])
def test_blog_masthead(title):
    head = og("url", TARGET) + og("title", title + " - The Go Programming Language")
    body = f"<main><h1>The Go Blog</h1><h1>{title}</h1></main>"
    assert parse(page(head, body), TARGET, TARGET, "full").title == title
    assert parse(page(head, "<h1>The Go Blog</h1>"), TARGET, TARGET, "full").title.startswith(title)
    assert parse(page(head, body.replace("The Go Blog", "Publisher banner")), TARGET, TARGET, "full").title == title


def test_navigation_and_identity():
    head = og("title", "Spring - Blender Studio") + og("url", TARGET)
    doc = "<title>Local title</title>"
    nav = "<h1>Articles</h1>"
    assert parse(page(head, nav), TARGET, TARGET, "excerpt", item_kind="video").title == "Spring - Blender Studio"
    assert parse(page(head + og("site_name", "Studio"), "<h1>Studio</h1>"), TARGET, TARGET, "full").title.startswith(
        "Spring"
    )
    assert parse(page(head, "<h1>Actual heading</h1>"), TARGET, TARGET, "full").title == "Actual heading"
    assert parse(page(doc + head + og("url", TARGET + "2"), nav), TARGET, TARGET, "full").title == "Local title"
    with pytest.raises(Failure, match="identity_mismatch"):
        parse(page(head + '<link rel="canonical" href="/elsewhere">', nav), TARGET, TARGET, "full")
    with pytest.raises(Failure, match="wall"):
        parse(page(head, "<h1>Log in to continue</h1>"), TARGET, TARGET, "full")


@pytest.mark.parametrize("version", ["1.85.0", "1.86.0"])
def test_site_description_is_not_an_excerpt(version):
    url = f"https://blog.rust-lang.org/releases/{version}/"
    title = f"Announcing Rust {version} | Rust Blog"
    head = og("title", title) + og("description", SLOGAN)
    result = parse(page(head), url, url, "full")
    assert (result.title, result.level, result.body) == (title, 1, "")
    specific = f"Rust {version} ships new stable language features and libraries."
    assert parse(page(og("title", title) + og("description", specific)), url, url, "excerpt").body == specific
    assert parse(page(head), TARGET, TARGET, "excerpt").body == SLOGAN


def test_cover_hint_is_ephemeral_and_manual_title_wins():
    head = og("url", REPO) + og("image", IMAGE) + og("title", "Project overview")
    response = page(head, "<h1>Articles</h1>")
    assert parse(response, REPO, REPO, "excerpt", item_kind="repo").cover_candidate == IMAGE
    with TemporaryDirectory() as folder, open_vm(Path(folder) / "vm", SCOPE, create=True) as vm:
        saved = {"url": REPO, "title": "我的標題", "kind": "repo"}
        vm.submit(edit("save", "x", 0, "save", 1, saved))
        assert vm.enrich("doc", "x", 1, REPO, response, rights="excerpt", observed_ms=2)["status"] == "applied"
        for card in (vm.read("detail", id="x"), vm.read("library")["items"][0]):
            assert card["title"] == "我的標題" and card["cover"] is None and IMAGE not in str(card)


@pytest.mark.parametrize(
    "extra",
    [og("image", IMAGE), og("image:url", IMAGE + "/other"), og("image:secure_url", IMAGE + "?v=2"), og("url", REPO)],
)
def test_ambiguous_image_declarations(extra):
    head = og("url", REPO) + og("image", IMAGE) + "<title>Project overview</title>"
    assert parse(page(head + extra), REPO, REPO, "excerpt", item_kind="repo").cover_candidate is None


def test_video_requires_one_independent_poster_and_same_page():
    url = "https://media.ccc.de/v/new-talk"
    head = og("url", url) + og("image", POSTER) + '<link rel="canonical" href="/v/new-talk">'
    body = f'<h1>Talk title</h1><video poster="{POSTER}"></video>'

    def hint(head, body):
        return parse(page(head, body), url, url, "excerpt", item_kind="video").cover_candidate

    assert hint(head, body) == POSTER
    assert hint(head + '<base href="https://other.example/">', body) is None
    assert hint(head, body + "<video></video>") is None
    assert hint(head, body.replace("123-abc", "456-def")) is None


def test_item_identity():
    issue, card = REPO + "/issues/42", IMAGE + "/issues/42"
    assert candidate_url(issue, "post", [issue], [], [card], []) == card
    assert candidate_url(issue, "repo", [issue], [], [card], []) is None
    assert candidate_url(issue, "post", [issue], [], [card + "1"], []) is None
    assert candidate_url(REPO, "repo", [], [], [IMAGE], []) is None
    assert candidate_url(REPO, "repo", [REPO], [issue], [IMAGE], []) is None
    for bad in [IMAGE + "?a", IMAGE + "#x", IMAGE.replace("https://", "https://user@"), IMAGE.replace("org/", "Org/")]:
        assert candidate_url(REPO, "repo", [REPO], [], [bad], []) is None
    video = "https://media.ccc.de/v/new-talk"
    assert candidate_url(video, "video", [video], [video], [POSTER], [POSTER]) == POSTER
    for posters in ([], [None], [POSTER, None], [POSTER + "2"]):
        assert candidate_url(video, "video", [video], [], [POSTER], posters) is None
    article = "https://web.dev/articles/new-item"
    image = "https://web.dev/static/articles/new-item/image/thumbnail.png"
    assert candidate_url(article, "article", [article], [], [image], []) == image
    assert candidate_url(article, "article", [article], [], [image.replace("new-item", "other")], []) is None


def test_decoder_report_and_reuse():
    digest = "f" * 64
    report = dict(
        url=IMAGE,
        result="decoded",
        http=200,
        format="PNG",
        mime="image/png",
        width=360,
        height=180,
        size=512,
        sha256=digest,
    )
    assert verified_digest(IMAGE, report, {digest: 1}) == digest
    for uses in ({}, {digest: 2}):
        assert verified_digest(IMAGE, report, uses) is None
    for change in (
        dict(url=IMAGE + "2"),
        dict(result="unverified"),
        dict(http=301),
        dict(mime="image/jpeg"),
        dict(width=179),
        dict(height=40_000),
        dict(size=2_097_153),
        dict(animated=True),
        dict(sha256=""),
    ):
        assert verified_digest(IMAGE, report | change, {digest: 1}) is None
