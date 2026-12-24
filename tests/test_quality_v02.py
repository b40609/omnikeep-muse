"""v0.2 quality package regressions: extractor, fuzzy search, analyze gate."""

from __future__ import annotations

import http.server
import logging
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnikeep.db import EXCERPT_MAX_CHARS, OmniKeepDB, make_excerpt
from omnikeep.extractor import _DOMParser, extract_html, html_to_markdown
from omnikeep.fetcher import fetch_url
from omnikeep.mcp_server import handle_rpc_message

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


class _LocalHTTP:
    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalHTTP":
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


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
        res = extract_html(html)
        self.assertFalse(res.body_found)
        self.assertIn("local-first search design", res.content_md)

    def test_pathological_html_nested_divs_blockquotes_unclosed_and_script_tags(self) -> None:
        # 1) 3,000 nested divs
        deep_divs = (
            "<html><head><title>Deep Divs</title></head><body>"
            + "<div>" * 3000
            + "<p>This core paragraph sits inside three thousand nested divs, and must survive extraction intact.</p>"
            + "</div>" * 3000
            + "</body></html>"
        )
        t0 = time.perf_counter()
        _, md_divs = html_to_markdown(deep_divs)
        elapsed_divs = time.perf_counter() - t0
        self.assertLess(elapsed_divs, 1.0)
        self.assertIn("three thousand nested divs", md_divs)

        # 2) 100 nested blockquotes with preceding text
        deep_quotes = (
            "<html><head><title>Deep Quotes</title></head><body><article>"
            "<p>Leading paragraph before nested blockquotes must never be lost during rendering.</p>"
            + "<blockquote>" * 100
            + "<p>Innermost quoted insight at depth one hundred must remain intact.</p>"
            + "</blockquote>" * 100
            + "</article></body></html>"
        )
        t0 = time.perf_counter()
        _, md_quotes = html_to_markdown(deep_quotes)
        elapsed_quotes = time.perf_counter() - t0
        self.assertLess(elapsed_quotes, 1.0)
        self.assertIn("Leading paragraph before nested blockquotes", md_quotes)
        self.assertIn("Innermost quoted insight at depth one hundred", md_quotes)

        # 3) Unclosed tags
        unclosed = (
            "<html><head><title>Unclosed</title></head><body><main>"
            + "<div><p>First unclosed paragraph with enough detail to be scored as article content, clearly." * 2
            + "<div><section><span>Second unclosed segment that must still appear in the extracted Markdown output."
        )
        t0 = time.perf_counter()
        _, md_unclosed = html_to_markdown(unclosed)
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertIn("First unclosed paragraph", md_unclosed)
        self.assertIn("Second unclosed segment", md_unclosed)

        # 4) Script containing tag-like text
        script_tags = """
        <html><head><title>Script Tags</title></head><body>
        <script>
          const tpl = "<div class='fake'><p>Fake script content should never leak</p></div>";
          if (a < b && c > d) { document.write("<article>Not real</article>"); }
        </script>
        <article>
          <h1>Real Article</h1>
          <p>Genuine article body after script containing tag-like strings, commas, and code examples.</p>
        </article>
        </body></html>
        """
        t0 = time.perf_counter()
        _, md_script = html_to_markdown(script_tags)
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertIn("Genuine article body", md_script)
        self.assertNotIn("Fake script content", md_script)

    def test_markdown_href_sanitization_parentheses_spaces_and_control_chars(self) -> None:
        html = (
            "<html><head><title>Links</title></head><body><article>"
            '<p>See <a href="https://en.wikipedia.org/wiki/Foo_(bar)">Foo (bar)</a> for details, '
            'and check <a href="https://example.com/path with space\n\t\x07end">Weird Link</a> '
            "in this sufficiently long paragraph so readability keeps it.</p>"
            "</article></body></html>"
        )
        _, md = html_to_markdown(html)
        self.assertIn("[Foo (bar)](https://en.wikipedia.org/wiki/Foo_%28bar%29)", md)
        self.assertIn("[Weird Link](https://example.com/path%20with%20space%0A%09%07end)", md)
        # Ensure no raw unencoded space or newline inside markdown URL parentheses
        self.assertNotIn("](https://en.wikipedia.org/wiki/Foo_(bar))", md)

    def test_tech_doc_headings_and_forum_short_comments(self) -> None:
        doc_html = """
        <html><head><title>SQLite FTS5</title></head><body>
        <nav><a href="/">Home</a><a href="/docs">Docs</a></nav>
        <main class="prose">
          <h1>SQLite FTS5 Extension</h1>
          <h2>History</h2>
          <p>FTS5 was introduced to improve ranking flexibility, auxiliary functions, and tokenizer composability over FTS4.</p>
          <h2>Search</h2>
          <p>Queries support phrase matching, prefix queries, column filters, and boolean operators with BM25 scoring.</p>
        </main>
        </body></html>
        """
        _, md_doc = html_to_markdown(doc_html)
        self.assertIn("## History", md_doc)
        self.assertIn("## Search", md_doc)

        forum_html = """
        <html><head><title>Issue #42: WAL lock</title></head><body>
        <header><nav><a href="/login">Sign in</a><a href="/explore">Explore</a></nav></header>
        <div class="sidebar"><p>Trending sidebar links that should not win.</p></div>
        <main>
          <div class="comments">
            <div class="comment"><p>Reproduced on macOS 15.</p></div>
            <div class="comment"><p>Try setting busy_timeout=5000.</p></div>
            <div class="comment"><p>That fixed it for me!</p></div>
            <div class="comment"><p>Works on Linux too, thanks.</p></div>
            <div class="comment"><p>Shipped in v0.2.1 patch.</p></div>
          </div>
        </main>
        <footer><p>Copyright Example Forum Inc.</p></footer>
        </body></html>
        """
        _, md_forum = html_to_markdown(forum_html)
        self.assertIn("Reproduced on macOS 15.", md_forum)
        self.assertIn("Try setting busy_timeout=5000.", md_forum)
        self.assertIn("Shipped in v0.2.1 patch.", md_forum)
        self.assertNotIn("Trending sidebar links", md_forum)
        self.assertNotIn("Copyright Example Forum", md_forum)

    def test_js_shell_and_long_paywall_marked_fetch_blocked_with_meta_fallback(self) -> None:
        js_shell_html = (
            '<html><head><title>App Shell</title>'
            '<meta name="description" content="Fallback description for SPA shell page.">'
            '</head><body><div id="__next"></div>'
            '<noscript>You need to enable JavaScript to run this app.</noscript>'
            '</body></html>'
        )
        paywall_html = (
            '<html><head><title>Exclusive Report</title>'
            '<meta property="og:description" content="Summary of the exclusive semiconductor supply chain report.">'
            '</head><body><article>'
            '<h1>Exclusive Report</h1>'
            '<p>This article is for subscribers only. Subscribe now to unlock unlimited access to all investigative reports, archives, and weekly briefings across every device.</p>'
            '<p>Already a subscriber? Sign in to continue reading this article or start your free trial today to become a member.</p>'
            '</article></body></html>'
        )

        class WallHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                body = (js_shell_html if self.path == "/spa" else paywall_html).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with _LocalHTTP(WallHandler) as srv:
            base = f"http://127.0.0.1:{srv.port}"
            with mock.patch("omnikeep.fetcher.assert_ssrf_safe", return_value=None):
                fr_spa = fetch_url(f"{base}/spa")
                self.assertEqual(fr_spa.fetch_status, "fetch_blocked")
                self.assertEqual(fr_spa.blocked_reason, "js_shell")
                self.assertIn("Fallback description for SPA shell page.", fr_spa.content_md)

                fr_wall = fetch_url(f"{base}/paywall")
                self.assertEqual(fr_wall.fetch_status, "fetch_blocked")
                self.assertEqual(fr_wall.blocked_reason, "login_wall")
                self.assertIn("semiconductor supply chain report", fr_wall.content_md)

    def test_duplicate_meta_and_parse_error_observability(self) -> None:
        dup_meta_html = (
            '<html><head>'
            '<title>Meta Test</title>'
            '<meta property="og:description" content="   ">'
            '<meta property="og:description" content="Correct OG description value.">'
            '<meta name="description" content="Fallback standard description.">'
            '</head><body><article><p>Short body.</p></article></body></html>'
        )
        res = extract_html(dup_meta_html)
        self.assertIn("Correct OG description value.", res.content_md)

        # Simulate parse error partway through feed: partial DOM retained & error observable.
        real_feed = _DOMParser.feed

        def flaky_feed(self_p: _DOMParser, data: str) -> None:
            real_feed(self_p, "<html><head><title>Partial OK</title></head><body><article><p>Parsed before crash, with enough text and commas to survive cleanly.</p></article>")
            raise RuntimeError("simulated parser crash")

        with mock.patch.object(_DOMParser, "feed", flaky_feed):
            with self.assertLogs("omnikeep.extractor", level=logging.WARNING) as logs:
                res_err = extract_html("<html>ignored</html>")
        self.assertEqual(res_err.title, "Partial OK")
        self.assertIn("Parsed before crash", res_err.content_md)
        self.assertIsNotNone(res_err.parse_error)
        self.assertIn("simulated parser crash", res_err.parse_error)
        self.assertTrue(any("simulated parser crash" in msg for msg in logs.output))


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

    def test_typo_search_recalls_and_tight_4char_english(self) -> None:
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
        # 4-char English word must NOT false-positive on 1-edit neighbors (e.g. "Mota" -> "Meta").
        self.assertEqual(self.db.search("Mota"), [])

    def test_excerpt_skips_chrome_cleans_code_tables_and_truncates_consistently(self) -> None:
        item = self.db.get_item(self.item_id)
        self.assertNotIn("Skip to content", item["excerpt"])
        self.assertIn("設計系統", item["excerpt"])
        self.assertTrue(make_excerpt("# Title\n\nShort.\n\n" + "Real prose here. " * 10))

        # Pure code / table / heading fallback must not leak raw ``` or # or |---
        code_ex = make_excerpt("```python\ndef compute(x):\n    return x * 2\n```")
        self.assertNotIn("```", code_ex)
        self.assertIn("def compute(x):", code_ex)

        table_ex = make_excerpt("# Metrics\n| Name | Value |\n| --- | --- |\n| Latency | 12ms |")
        self.assertNotIn("#", table_ex)
        self.assertNotIn("|", table_ex)
        self.assertNotIn("---", table_ex)
        self.assertIn("Latency", table_ex)

        # >400-char summary: excerpt must be <=400 and identical across get/list/search/fuzzy
        long_summary = (
            "Astryx 是 Meta 推出的開源設計系統，提供完整元件庫與主題切換機制。" * 20
        )
        self.assertGreater(len(long_summary), EXCERPT_MAX_CHARS)
        self.db.submit_analysis(
            self.item_id,
            summary=long_summary,
            key_points=["React 19+", "MIT 授權"],
            tags=["astryx"],
        )
        ex_get = self.db.get_item(self.item_id)["excerpt"]
        ex_list = self.db.list_items()[0]["excerpt"]
        ex_exact = self.db.search("Astryx")[0]["excerpt"]
        ex_fuzzy = self.db.search("Astrix")[0]["excerpt"]
        self.assertLessEqual(len(ex_get), EXCERPT_MAX_CHARS)
        self.assertEqual(ex_get, ex_list)
        self.assertEqual(ex_get, ex_exact)
        self.assertEqual(ex_get, ex_fuzzy)

    def test_analyze_gate_and_v01_breaking_migration_message(self) -> None:
        brief = self.db.item_brief(self.item_id)
        self.assertTrue(brief["needs_analysis"])
        with self.assertRaises(ValueError) as ctx_empty:
            self.db.submit_analysis(self.item_id, summary="", key_points=["p"])
        self.assertIn("--summary", str(ctx_empty.exception))

        # v0.1-style summary-only call must fail with clear migration instructions.
        with self.assertRaises(ValueError) as ctx_pts:
            self.db.submit_analysis(self.item_id, summary="摘要", key_points=[])
        self.assertIn("key_points", str(ctx_pts.exception))
        self.assertIn("--points", str(ctx_pts.exception))

        # Untagged item without tags must also fail with migration instructions.
        untagged_id, _ = self.db.add_item(title="Untagged note", content_md="Some note body here.")
        with self.assertRaises(ValueError) as ctx_tags:
            self.db.submit_analysis(untagged_id, summary="摘要", key_points=["重點一"])
        self.assertIn("tags", str(ctx_tags.exception))
        self.assertIn("--tags", str(ctx_tags.exception))

        # MCP v0.1-style call (summary only, omitting key_points) returns isError with migration hint.
        mcp_resp = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "omnikeep_submit_analysis",
                    "arguments": {"item_id": self.item_id, "summary": "Legacy summary only"},
                },
            },
        )
        self.assertTrue(mcp_resp["result"]["isError"])
        err_text = mcp_resp["result"]["content"][0]["text"]
        self.assertIn("key_points", err_text)
        self.assertIn("Migration", err_text)

        ok = self.db.submit_analysis(
            self.item_id,
            summary="Astryx 是 Meta 開源設計系統，150+ 元件。",
            key_points=["React 19+", "MIT 授權"],
            tags=["astryx"],
        )
        self.assertTrue(ok)
        self.assertFalse(self.db.item_brief(self.item_id)["needs_analysis"])
        self.assertEqual(self.db.get_item(self.item_id)["excerpt"],
                         "Astryx 是 Meta 開源設計系統，150+ 元件。")
        self.assertEqual(self.db.search("Astryx")[0]["excerpt"],
                         "Astryx 是 Meta 開源設計系統，150+ 元件。")
        self.assertEqual(self.db.list_items()[0]["excerpt"],
                         "Astryx 是 Meta 開源設計系統，150+ 元件。")

    def test_large_corpus_fuzzy_performance_and_recall(self) -> None:
        # 1,000 long CJK+English documents (each >= 10KB)
        cjk_block = (
            "分散式系統與本地知識庫架構設計需要兼顧索引效率、交易一致性與查詢延遲。"
            "在現代開發流程中，工程師經常需要從大量的技術規格書與會議紀錄中快速檢索關鍵資訊。"
        )
        en_block = (
            "Local-first software architectures rely on embedded storage engines such as SQLite "
            "with WAL journaling and trigram full-text indexing to deliver responsive search latency. "
        )
        long_body = (cjk_block * 40) + "\n\n" + (en_block * 40)
        self.assertGreaterEqual(len(long_body.encode("utf-8")), 10_000)

        with self.db.transaction():
            for i in range(1000):
                self.db.add_item(
                    title=f"系統架構筆記 #{i} Architecture Note",
                    canonical_url=f"https://corpus.example.com/doc/{i}",
                    domain="corpus.example.com",
                    content_md=f"Document {i}\n\n{long_body}",
                    tags=["corpus"],
                )

        # Nonexistent 4-char CJK, 5-char CJK, 6-char CJK, and nonexistent English word: each < 500ms
        for q in ("不存在詞", "完全不存在", "絕對查無此詞", "Qzxwvutrq"):
            t0 = time.perf_counter()
            hits = self.db.search(q)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(hits, [], f"Unexpected hit for {q}")
            self.assertLess(elapsed_ms, 500.0, f"Query {q} took {elapsed_ms:.1f}ms (>= 500ms)")

        # Typo recall still works on the 1,001-doc corpus
        t0 = time.perf_counter()
        hits_typo = self.db.search("Astrix")
        elapsed_typo_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(hits_typo), 1)
        self.assertEqual(hits_typo[0]["item_id"], self.item_id)
        self.assertLess(elapsed_typo_ms, 500.0)


if __name__ == "__main__":
    unittest.main()
