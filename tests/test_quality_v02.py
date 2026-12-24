"""v0.2 quality package regressions: extractor, fuzzy search, analyze gate."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnikeep.db import OmniKeepDB, make_excerpt
from omnikeep.fetcher import html_to_markdown

GITHUB_LIKE = """
<html><head><title>GitHub - acme/widget: A widget toolkit · GitHub</title>
<meta property="og:description" content="A widget toolkit for agents."></head>
<body>
<a href="#start">Skip to content</a>
<header class="global-header"><nav><h2>Navigation Menu</h2>
<a href="/login">Sign in</a><a href="/join">Sign up</a></nav></header>
<main>
<div class="repository-content">
<div class="Layout-sidebar"><h2>About</h2><p>Sidebar blurb that must not pollute the body text at all.</p>
<h3>Stars</h3><p>1 star</p></div>
<article class="markdown-body">
<h1>Widget</h1>
<p>Widget is a local-first toolkit that keeps every note in one SQLite file, so your agent can recall what you saved instead of starting from zero each time.</p>
<p>It ships with full-text search, typo tolerance, and a summary gate, because a second brain that shows navigation chrome as content is not a second brain at all.</p>
<h2>Install</h2>
<pre>pip install widget</pre>
<ul><li>Zero server</li><li>Zero API keys</li></ul>
</article>
</div>
</main>
<footer><p>Footer legal text that must be dropped from the extraction output.</p></footer>
</body></html>
"""

NEWS_LIKE = """
<html><head><title>晶片出口管制再升級 - 科技日報</title>
<meta name="description" content="新一輪出口管制涵蓋先進封裝設備。"></head>
<body>
<header><nav><a href="/">首頁</a><a href="/login">登入</a></nav></header>
<div class="cookie-banner"><p>我們使用 Cookie 提升體驗，繼續瀏覽即代表同意。</p></div>
<article class="story-body">
<h1>晶片出口管制再升級</h1>
<p>新一輪出口管制正式上路，涵蓋先進封裝設備與高頻寬記憶體，業者評估短期內供應鏈將重新洗牌，台廠訂單能見度成為市場關注焦點。</p>
<p>分析師指出，封裝產能集中在少數供應商手中，管制範圍擴大後，客戶可能加速第二來源認證，相關設備廠的交期也將被拉長。</p>
<div class="share-buttons"><a href="https://example.com/share">分享到社群</a></div>
<div class="related-posts"><p>相關新聞：另一篇不該混進正文的推薦文章標題與摘要文字。</p></div>
</article>
<aside><p>側欄廣告與推薦內容，不應出現在正文提取結果裡面。</p></aside>
</body></html>
"""


class TestExtractor(unittest.TestCase):
    def test_github_page_keeps_readme_drops_chrome(self) -> None:
        title, md = html_to_markdown(GITHUB_LIKE)
        self.assertIn("widget", title)
        self.assertTrue(md.startswith("# Widget"), md[:120])
        self.assertIn("local-first toolkit", md)
        self.assertIn("pip install widget", md)
        for noise in ("Skip to content", "Navigation Menu", "Sign in",
                      "Sidebar blurb", "Footer legal", "1 star"):
            self.assertNotIn(noise, md)

    def test_news_page_cjk_article(self) -> None:
        _, md = html_to_markdown(NEWS_LIKE)
        self.assertIn("新一輪出口管制正式上路", md)
        self.assertIn("第二來源認證", md)
        for noise in ("Cookie", "相關新聞", "側欄廣告", "登入"):
            self.assertNotIn(noise, md)

    def test_login_wall_falls_back_to_meta_description(self) -> None:
        html = (
            '<html><head><title>Members only</title>'
            '<meta property="og:description" content="A deep dive into local-first search design and ranking.">'
            '</head><body><form><p>Sign in to continue reading this article.</p></form></body></html>'
        )
        _, md = html_to_markdown(html)
        self.assertIn("local-first search design", md)


class TestFuzzySearchAndGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = OmniKeepDB(Path(self.tmp.name) / "test.db")
        self.item_id, _ = self.db.add_item(
            title="Meta Astryx 開源設計系統",
            canonical_url="https://example.com/astryx",
            domain="example.com",
            content_md="Skip to content\n\nAstryx 是 Meta 的設計系統，包含一百五十個 UI 元件與主題系統，支援深色模式與無障礙設計規範。",
            tags=["design-system"],
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_typo_search_recalls(self) -> None:
        hits = self.db.search("Astrix")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["search_route"], "fuzzy_typo")
        self.assertEqual(hits[0]["fuzzy_matches"]["Astrix"].lower(), "astryx")
        # Multi-term with one typo term still recalls.
        self.assertEqual(len(self.db.search("Meta Astrix")), 1)
        # Exact search keeps its original route.
        self.assertEqual(self.db.search("Astryx")[0]["search_route"], "fts5_trigram")
        # Unrelated typo finds nothing (no fuzzy noise).
        self.assertEqual(self.db.search("Zqxwv"), [])

    def test_excerpt_skips_chrome_and_prefers_summary(self) -> None:
        item = self.db.get_item(self.item_id)
        self.assertNotIn("Skip to content", item["excerpt"])
        self.assertIn("設計系統", item["excerpt"])
        self.assertTrue(make_excerpt("# Title\n\nShort.\n\n" + "Real prose here. " * 10))

    def test_analyze_gate(self) -> None:
        brief = self.db.item_brief(self.item_id)
        self.assertTrue(brief["needs_analysis"])
        with self.assertRaises(ValueError):
            self.db.submit_analysis(self.item_id, summary="", key_points=["p"])
        with self.assertRaises(ValueError):
            self.db.submit_analysis(self.item_id, summary="摘要", key_points=[])
        ok = self.db.submit_analysis(
            self.item_id,
            summary="Astryx 是 Meta 開源設計系統，150+ 元件。",
            key_points=["React 19+", "MIT 授權"],
            tags=["astryx"],
        )
        self.assertTrue(ok)
        self.assertFalse(self.db.item_brief(self.item_id)["needs_analysis"])
        # Excerpt is the summary everywhere, including search results.
        self.assertEqual(self.db.get_item(self.item_id)["excerpt"],
                         "Astryx 是 Meta 開源設計系統，150+ 元件。")
        self.assertEqual(self.db.search("Astryx")[0]["excerpt"],
                         "Astryx 是 Meta 開源設計系統，150+ 元件。")
        self.assertEqual(self.db.list_items()[0]["excerpt"],
                         "Astryx 是 Meta 開源設計系統，150+ 元件。")


if __name__ == "__main__":
    unittest.main()
