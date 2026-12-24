"""Core automated test suite for OmniKeep v0.1 (unittest & pytest compatible)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnikeep.cli import main as cli_main
from omnikeep.db import OmniKeepDB
from omnikeep.dna import export_dna_card
from omnikeep.fetcher import assert_ssrf_safe, canonicalize_url, html_to_markdown
from omnikeep.importer import import_file
from omnikeep.mcp_server import handle_rpc_message


class TestOmniKeepV01(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = OmniKeepDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_1_fts5_trigram_and_2char_cjk_fallback(self) -> None:
        self.db.add_item(
            title="輝達 Blackwell 架構深度解析",
            canonical_url="https://example.com/nvda",
            domain="example.com",
            content_md="本文分析輝達新世代 GPU 互連頻寬與快取層級。",
            tags=["硬體", "gpu"],
        )
        self.db.add_item(
            title="台積 2nm 製程良率觀察",
            canonical_url="https://example.com/tsmc",
            domain="example.com",
            content_md="晶圓代工先進封裝與 CoWoS 產能更新。",
            tags=["半導體"],
        )

        # >= 3 chars -> FTS5 trigram
        r3 = self.db.search("Blackwell")
        self.assertEqual(len(r3), 1)
        self.assertEqual(r3[0]["search_route"], "fts5_trigram")

        # 2-char CJK -> LIKE fallback
        r2 = self.db.search("輝達")
        self.assertEqual(len(r2), 1)
        self.assertEqual(r2[0]["search_route"], "like_short_fallback")
        self.assertIn("輝達", r2[0]["title"])

        r2_tsmc = self.db.search("台積")
        self.assertEqual(len(r2_tsmc), 1)
        self.assertIn("台積", r2_tsmc[0]["title"])

    def test_2_canonical_dedup_and_tombstone_purges_fts(self) -> None:
        c1, d1 = canonicalize_url("https://Example.com/post/?utm_source=x&fbclid=123&id=42")
        c2, d2 = canonicalize_url("https://example.com/post?id=42&utm_medium=social")
        self.assertEqual(c1, c2)
        self.assertEqual(d1, "example.com")

        id1, created1 = self.db.add_item(title="Original", canonical_url=c1, domain=d1, content_md="Hello world " * 50)
        id2, created2 = self.db.add_item(title="Dup", canonical_url=c2, domain=d2, tags=["extra"])
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(id1, id2)
        self.assertIn("extra", self.db.get_tags(id1))

        # Tombstone must immediately purge FTS so deleted items never appear in search
        self.assertEqual(len(self.db.search("Original")), 1)
        self.db.set_lifecycle(id1, "tombstone")
        self.assertEqual(len(self.db.search("Original", include_archived=True)), 0)

    def test_3_ssrf_guard_blocks_private_and_metadata_ips(self) -> None:
        for bad in (
            "http://127.0.0.1/admin",
            "http://localhost:8080/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://[::1]/loopback",
        ):
            with self.assertRaises(ValueError):
                assert_ssrf_safe(bad)

        title, md = html_to_markdown(
            "<html><head><title>Hi</title><script>alert(1)</script></head>"
            "<body><h1>Head</h1><p>Body text</p></body></html>"
        )
        self.assertEqual(title, "Hi")
        self.assertNotIn("alert(1)", md)
        self.assertIn("# Head", md)

    def test_4_pocket_csv_zip_and_bookmarks_import_bulk_quota_guard(self) -> None:
        csv_lines = ["title,url,time_added,tags,status"]
        for i in range(12):
            status = "archive" if i % 3 == 0 else "unread"
            csv_lines.append(f'"Article {i}",https://github.com/org/repo-{i},1700000000,ai|systems,{status}')
        zip_path = Path(self.tmp.name) / "pocket.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("part_000000.csv", "\n".join(csv_lines))

        summary = import_file(self.db, zip_path, extra_tags=["pocket"])
        self.assertEqual(summary.source_format, "pocket_zip")
        self.assertEqual(summary.imported_new, 12)
        self.assertEqual(self.db.stats()["pending_analysis"], 0)

        bm_html = Path(self.tmp.name) / "bookmarks.html"
        bm_html.write_text(
            '<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><DT><H3>Reading</H3><DL>'
            '<DT><A HREF="https://sqlite.org/fts5.html" ADD_DATE="1700000100">SQLite FTS5</A>'
            "</DL></DL>",
            encoding="utf-8",
        )
        bm_summary = import_file(self.db, bm_html)
        self.assertEqual(bm_summary.imported_new, 1)
        hits = self.db.search("SQLite FTS5")
        self.assertEqual(len(hits), 1)
        self.assertIn("reading", hits[0]["tags"])

    def test_5_reading_dna_svg_html_card_and_audit_net(self) -> None:
        self.db.add_item(title="A", canonical_url="https://github.com/a/b", domain="github.com", tags=["ai"])
        self.db.add_item(title="B", canonical_url="https://arxiv.org/abs/1", domain="arxiv.org", tags=["ai"], lifecycle_status="archived")
        svg_path = Path(self.tmp.name) / "dna.svg"
        dna = export_dna_card(self.db, svg_path, handle="<KAI & Team>")
        self.assertEqual(dna.total_items, 2)
        self.assertEqual(dna.completion_pct, 50)
        svg_text = svg_path.read_text(encoding="utf-8")
        self.assertTrue(svg_text.startswith("<svg"))
        self.assertIn("&lt;KAI &amp; Team&gt;", svg_text)
        html_path = svg_path.with_suffix(".html")
        self.assertTrue(html_path.exists())
        self.assertIn("Download PNG", html_path.read_text(encoding="utf-8"))

        self.db.log_net_event(domain="example.com", method="GET", bytes_recv=4096, http_status=200, purpose="fetch_url")
        audit = self.db.audit_net(window_hours=24)
        self.assertEqual(audit["summary"][0]["domain"], "example.com")
        self.assertEqual(audit["summary"][0]["req_count"], 1)
        self.assertEqual(audit["last_1h_by_domain"][0]["req_count"], 1)
        self.assertNotIn("sentinel_budget_bytes_per_hour", audit)

    def test_6_universal_stdio_mcp_protocol(self) -> None:
        init_resp = handle_rpc_message(self.db, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "omnikeep-muse")

        list_resp = handle_rpc_message(self.db, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertIn("omnikeep_search", tool_names)
        self.assertIn("omnikeep_submit_analysis", tool_names)
        self.assertIn("omnikeep_archive", tool_names)
        self.assertIn("omnikeep_delete", tool_names)
        self.assertNotIn("omnikeep_highlight", tool_names)

        save_resp = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "omnikeep_save",
                    "arguments": {"title": "MCP Note", "content_md": "減脂飲食重點：高蛋白", "tags": ["health"]},
                },
            },
        )
        saved = json.loads(save_resp["result"]["content"][0]["text"])
        self.assertTrue(saved["created"])

        search_resp = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "omnikeep_search", "arguments": {"query": "減脂"}},
            },
        )
        found = json.loads(search_resp["result"]["content"][0]["text"])
        self.assertEqual(found["count"], 1)

    def test_7_cli_end_to_end(self) -> None:
        rc = cli_main(["--db", str(self.db_path), "--json", "add", "記住這條規則：不要過度工程", "--tags", "design"])
        self.assertEqual(rc, 0)
        rc2 = cli_main(["--db", str(self.db_path), "--json", "search", "過度工程"])
        self.assertEqual(rc2, 0)
        rc3 = cli_main(["--db", str(self.db_path), "--json", "stats"])
        self.assertEqual(rc3, 0)
        rc4 = cli_main(["stats", "--db", str(self.db_path), "--json"])
        self.assertEqual(rc4, 0)


if __name__ == "__main__":
    unittest.main()
