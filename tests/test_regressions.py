"""Comprehensive regression tests covering all v0.1 slimming and mandatory defect fixes."""

from __future__ import annotations

import gzip
import http.server
import io
import json
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnikeep.cli import main as cli_main
from omnikeep.db import OmniKeepDB, count_words
from omnikeep.dna import _display_width, _pick_archetype, _truncate_display, export_dna_card, render_dna_svg
from omnikeep.fetcher import SSRFError, assert_ssrf_safe, canonicalize_url, fetch_url
from omnikeep.importer import MAX_ZIP_UNCOMPRESSED_BYTES, import_file, parse_bookmarks_html_text
from omnikeep.mcp_server import handle_rpc_message, serve_stdio

REPO_ROOT = Path(__file__).resolve().parents[1]


class _LocalTestServer:
    """Tiny local HTTP server for testing redirects, gzip, content-type, and charsets."""

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalTestServer":
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class TestV01Regressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "reg.db"
        self.db = OmniKeepDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # -- 0. Slimming verification --

    def test_slimming_removed_crdt_keys_highlights_ghost_extras(self) -> None:
        self.assertFalse((REPO_ROOT / "src" / "omnikeep" / "keys.py").exists())
        tables = {
            r[0]
            for r in self.db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for removed in ("deferred_ops", "crdt_oplog", "sync_state", "item_highlights"):
            self.assertNotIn(removed, tables)
        self.assertIn("item_id_alias", tables)

        item_cols = {r[1] for r in self.db.conn.execute("PRAGMA table_info(items)").fetchall()}
        for col in item_cols:
            self.assertFalse(col.endswith("_hlc"), f"Unexpected HLC column: {col}")
        self.assertFalse(hasattr(self.db, "apply_remote_op"))
        self.assertFalse(hasattr(self.db, "add_highlight"))

        net_cols = {r[1] for r in self.db.conn.execute("PRAGMA table_info(net_audit_log)").fetchall()}
        self.assertNotIn("bytes_sent", net_cols)

        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn("sqlite-vec", pyproject)
        self.assertNotIn("trafilatura", pyproject)
        self.assertIn('omnikeep-muse = "omnikeep.cli:main"', pyproject)

        skill = (REPO_ROOT / "skills" / "omnikeep" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn(".enex", skill)
        self.assertNotIn("1.2 MiB", skill)
        self.assertNotIn("ok highlight", skill)
        self.assertNotIn("ok key", skill)

    # -- 1. CLI fixes --

    def test_cli_flags_before_and_after_subcommand(self) -> None:
        for argv in (
            ["--db", str(self.db_path), "--json", "stats"],
            ["--json", "--db", str(self.db_path), "stats"],
            ["stats", "--db", str(self.db_path), "--json"],
            ["--db", str(self.db_path), "stats", "--json"],
            ["--json", "stats", "--db", str(self.db_path)],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(argv)
            self.assertEqual(rc, 0, f"Failed for argv={argv}")
            parsed = json.loads(buf.getvalue())
            self.assertIn("total", parsed)

    def test_cli_add_empty_refuses_blank_note_without_traceback(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--db", str(self.db_path), "add"])
        self.assertEqual(rc, 1)
        self.assertIn("Error:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual(self.db.stats()["total"], 0)

    def test_cli_catches_file_not_found_and_value_error_cleanly(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--db", str(self.db_path), "--json", "import", "/nonexistent/path/pocket.csv"])
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err.getvalue())
        payload = json.loads(err.getvalue())
        self.assertFalse(payload["ok"])

        bad_file = Path(self.tmp.name) / "notes.enex"
        bad_file.write_text("<en-export/>", encoding="utf-8")
        err2 = io.StringIO()
        with redirect_stderr(err2):
            rc2 = cli_main(["--db", str(self.db_path), "import", str(bad_file)])
        self.assertEqual(rc2, 1)
        self.assertNotIn("Traceback", err2.getvalue())

    def test_cli_catches_integrity_error_cleanly(self) -> None:
        err = io.StringIO()
        with mock.patch.object(OmniKeepDB, "add_item", side_effect=sqlite3.IntegrityError("CHECK constraint failed")):
            with redirect_stderr(err):
                rc = cli_main(["--db", str(self.db_path), "add", "hello", "--source", "bad_type"])
        self.assertEqual(rc, 1)
        self.assertIn("CHECK constraint failed", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    # -- 2. Fetcher fixes --

    def test_fetcher_canonicalize_keeps_s_t_ref_sorts_params_strips_creds(self) -> None:
        url = "https://user:secret@Example.com:443/watch?z=2&utm_source=x&t=120&s=query&ref=main&a=1&fbclid=abc"
        canon, dom = canonicalize_url(url)
        self.assertEqual(dom, "example.com")
        self.assertNotIn("user", canon)
        self.assertNotIn("secret", canon)
        self.assertEqual(canon, "https://example.com/watch?a=1&ref=main&s=query&t=120&z=2")

    def test_fetcher_ssrf_sentinel_allowed_fail_closed_and_ipv4_mapped_blocked(self) -> None:
        # Muse Sentinel Fake-IP allowed
        assert_ssrf_safe("http://198.18.0.1/test")
        assert_ssrf_safe("https://198.19.12.34/test")

        # IPv4-mapped IPv6 blocked
        for bad in (
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:10.0.0.1]/",
            "ftp://example.com/file.txt",
        ):
            with self.assertRaises(SSRFError, msg=bad):
                assert_ssrf_safe(bad)

        # Fail-closed on DNS failure
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("DNS failed")):
            with self.assertRaises(SSRFError):
                assert_ssrf_safe("https://nonexistent.invalid/page")

    def test_fetcher_redirect_ssrf_ftp_pdf_gzip_charset_and_final_url(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                if self.path == "/redir-local":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9999/secret")
                    self.end_headers()
                elif self.path == "/redir-ftp":
                    self.send_response(302)
                    self.send_header("Location", "ftp://example.com/secret.txt")
                    self.end_headers()
                elif self.path == "/redir-ok":
                    self.send_response(302)
                    self.send_header("Location", "/final?b=2&a=1&utm_source=x")
                    self.end_headers()
                elif self.path.startswith("/final"):
                    body = gzip.compress(b"<html><head><title>Final Page</title></head><body><p>Gzipped OK</p></body></html>")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=bogus-charset-999")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/doc.pdf":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.end_headers()
                    self.wfile.write(b"%PDF-1.4 fake pdf")
                else:
                    self.send_response(404)
                    self.end_headers()

        # Patch assert_ssrf_safe to allow 127.0.0.1 ONLY for our initial synthetic public host alias,
        # while still calling real assert_ssrf_safe for redirect targets.
        real_assert = assert_ssrf_safe
        with _LocalTestServer(Handler) as srv:
            base = f"http://127.0.0.1:{srv.port}"

            # 1) Redirect to loopback blocked (exception NOT swallowed)
            call_count = {"n": 0}
            def allow_first_only(u: str) -> None:
                call_count["n"] += 1
                if call_count["n"] == 1:
                    return
                real_assert(u)

            with mock.patch("omnikeep.fetcher.assert_ssrf_safe", side_effect=allow_first_only):
                with self.assertRaises(SSRFError):
                    fetch_url(f"{base}/redir-local")

            # 2) Redirect to ftp:// blocked (exception NOT swallowed)
            call_count["n"] = 0
            with mock.patch("omnikeep.fetcher.assert_ssrf_safe", side_effect=allow_first_only):
                with self.assertRaises(SSRFError):
                    fetch_url(f"{base}/redir-ftp")

            # 3) PDF Content-Type rejected (exception NOT swallowed)
            with mock.patch("omnikeep.fetcher.assert_ssrf_safe", return_value=None):
                with self.assertRaises(ValueError) as ctx:
                    fetch_url(f"{base}/doc.pdf")
                self.assertIn("application/pdf", str(ctx.exception))

            # 4) Valid redirect + gzip + unknown charset + final canonical URL recorded
            with mock.patch("omnikeep.fetcher.assert_ssrf_safe", return_value=None):
                fr = fetch_url(f"{base}/redir-ok")
                self.assertEqual(fr.title, "Final Page")
                self.assertIn("Gzipped OK", fr.content_md)
                self.assertEqual(fr.canonical_url, f"{base}/final?a=1&b=2")

    # -- 3. DB fixes --

    def test_db_multi_term_and_like_escape_tombstone_revive_and_cjk_word_count(self) -> None:
        id1, _ = self.db.add_item(
            title="輝達 Blackwell 架構深度解析",
            canonical_url="https://example.com/nvda",
            domain="example.com",
            content_md="輝達新世代 GPU 互連頻寬分析",
            tags=["gpu"],
        )
        self.db.add_item(
            title="輝達財報會議紀錄",
            canonical_url="https://example.com/nvda-earnings",
            domain="example.com",
            content_md="本季營收成長 50% 以上",
            tags=["finance"],
        )
        self.db.add_item(
            title="foo_bar naming guide",
            canonical_url="https://example.com/naming",
            domain="example.com",
            content_md="Use snake_case in Python",
        )

        # Multi-word AND search (2-char CJK + English)
        hits = self.db.search("輝達 Blackwell")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["item_id"], id1)

        # Searching % must NOT match items without literal %
        pct_hits = self.db.search("%")
        self.assertEqual(len(pct_hits), 1)
        self.assertIn("50%", pct_hits[0]["content_md"] if "content_md" in pct_hits[0] else self.db.get_item(pct_hits[0]["item_id"])["content_md"])

        # Searching _ must NOT match items without literal _
        us_hits = self.db.search("_")
        self.assertEqual(len(us_hits), 1)
        self.assertIn("foo_bar", us_hits[0]["title"])

        # CJK word count
        self.assertEqual(count_words("輝達 Blackwell 架構"), 5)
        item = self.db.get_item(id1)
        self.assertGreater(item["word_count"], 5)

        # Delete -> unsearchable -> re-add same URL -> revives active & searchable
        self.db.set_lifecycle(id1, "tombstone")
        self.assertEqual(len(self.db.search("Blackwell", include_archived=True)), 0)

        revived_id, created = self.db.add_item(
            title="輝達 Blackwell 架構深度解析 (Updated)",
            canonical_url="https://example.com/nvda",
            domain="example.com",
        )
        self.assertEqual(revived_id, id1)
        self.assertFalse(created)
        revived = self.db.get_item(id1)
        self.assertEqual(revived["lifecycle_status"], "active")
        self.assertEqual(len(self.db.search("Blackwell")), 1)

    # -- 4. Importer fixes --

    def test_importer_bom_timestamps_macosx_zip_limit_and_folder_stack(self) -> None:
        # UTF-8-SIG BOM + 10/13/16 digit timestamps
        csv_path = Path(self.tmp.name) / "bom.csv"
        csv_content = (
            "\ufefftitle,url,time_added,tags,status\n"
            '"Sec",https://example.com/s,1700000000,t1,unread\n'
            '"Ms",https://example.com/m,1700000000123,t2,unread\n'
            '"Us",https://example.com/u,1700000000123456,t3,archive\n'
        )
        csv_path.write_bytes(csv_content.encode("utf-8"))
        summary = import_file(self.db, csv_path)
        self.assertEqual(summary.imported_new, 3)

        items = {it["canonical_url"]: it for it in self.db.list_items(status="active") + self.db.list_items(status="archived")}
        self.assertEqual(items["https://example.com/s"]["created_at_ms"], 1700000000000)
        self.assertEqual(items["https://example.com/m"]["created_at_ms"], 1700000000123)
        self.assertEqual(items["https://example.com/u"]["created_at_ms"], 1700000000123)

        # __MACOSX skipped in zip
        zip_path = Path(self.tmp.name) / "mac.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("__MACOSX/._part.csv", "garbage\x00\x01")
            zf.writestr("part.csv", "title,url,time_added,tags,status\n\"Real\",https://example.com/real,1700000000,ok,unread\n")
        zsum = import_file(self.db, zip_path)
        self.assertEqual(zsum.imported_new, 1)
        self.assertEqual(zsum.total_seen, 1)

        # ZIP > 50 MiB rejected
        big_zip = Path(self.tmp.name) / "bomb.zip"
        with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("huge.csv", b"a" * (MAX_ZIP_UNCOMPRESSED_BYTES + 1024))
        with self.assertRaises(ValueError):
            import_file(self.db, big_zip)

        # Bookmark folder stack (root + nested + empty H3 + sibling)
        bm_html = """
        <DL>
          <DT><A HREF="https://example.com/root">Root Link</A>
          <DT><H3>EmptyFolder</H3>
          <DT><A HREF="https://example.com/after-empty">After Empty</A>
          <DT><H3>Parent</H3>
          <DL>
            <DT><A HREF="https://example.com/p1">In Parent</A>
            <DT><H3>Child</H3>
            <DL>
              <DT><A HREF="https://example.com/c1">In Child</A>
            </DL>
            <DT><A HREF="https://example.com/p2">Back In Parent</A>
          </DL>
          <DT><A HREF="https://example.com/tail">Back At Root</A>
        </DL>
        """
        recs = {r.url: r.tags for r in parse_bookmarks_html_text(bm_html)}
        self.assertEqual(recs["https://example.com/root"], [])
        self.assertEqual(recs["https://example.com/after-empty"], [])
        self.assertEqual(recs["https://example.com/p1"], ["Parent"])
        self.assertEqual(recs["https://example.com/c1"], ["Child"])
        self.assertEqual(recs["https://example.com/p2"], ["Parent"])
        self.assertEqual(recs["https://example.com/tail"], [])

    # -- 5. MCP server fixes --

    def test_mcp_tool_errors(self) -> None:
        request = {"method": "tools/call", "id": 7, "params": {"name": "omnikeep_get"}}
        missing = handle_rpc_message(self.db, request)
        assert missing is not None
        self.assertTrue(missing["result"]["isError"])
        self.assertIn("item_id", missing["result"]["content"][0]["text"])

        request["params"] = {"name": "omnikeep_stats"}
        with mock.patch.object(self.db, "stats", side_effect=sqlite3.OperationalError("private path")):
            with self.assertLogs("omnikeep.mcp_server", level="ERROR") as logs:
                failed = handle_rpc_message(self.db, request)
        assert failed is not None
        self.assertEqual(failed["id"], 7)
        self.assertTrue(failed["result"]["isError"])
        self.assertIn("OperationalError", logs.output[0])
        self.assertNotIn("private path", str(failed) + str(logs.output))

        with mock.patch.object(self.db, "stats", side_effect=RuntimeError("unexpected bug")):
            with self.assertRaises(RuntimeError):
                handle_rpc_message(self.db, request)

    def test_mcp_protocol_negotiation_nondict_limits_status_truncate_archive_delete_source(self) -> None:
        # Protocol negotiation
        r1 = handle_rpc_message(
            self.db,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        self.assertEqual(r1["result"]["protocolVersion"], "2025-03-26")

        r2 = handle_rpc_message(
            self.db,
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
        )
        self.assertEqual(r2["result"]["protocolVersion"], "2024-11-05")

        # Non-dict JSON returns -32700 without crashing
        for bad in ([], 123, "hello", None):
            resp = handle_rpc_message(self.db, bad)
            self.assertEqual(resp["error"]["code"], -32700)

        # serve_stdio handles malformed + non-dict lines gracefully
        fake_in = io.StringIO("not-json\n[1, 2, 3]\n{\"jsonrpc\":\"2.0\",\"id\":9,\"method\":\"ping\"}\n")
        fake_out = io.StringIO()
        with mock.patch.object(sys, "stdin", fake_in), mock.patch.object(sys, "stdout", fake_out):
            serve_stdio(self.db_path)
        lines = [json.loads(ln) for ln in fake_out.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["error"]["code"], -32700)
        self.assertEqual(lines[2]["id"], 9)

        # source_type preserved when saving URL
        save_r = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "omnikeep_save",
                    "arguments": {
                        "url": "https://example.com/newsletter/1",
                        "title": "Newsletter",
                        "content_md": "X" * 500,
                        "source_type": "email",
                        "fetch": False,
                    },
                },
            },
        )
        item_id = json.loads(save_r["result"]["content"][0]["text"])["item_id"]

        # get truncates at max_chars & preserves source_type
        get_r = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "omnikeep_get", "arguments": {"item_id": item_id, "max_chars": 100}},
            },
        )
        got = json.loads(get_r["result"]["content"][0]["text"])
        self.assertEqual(got["source_type"], "email")
        self.assertTrue(got["content_truncated"])
        self.assertEqual(got["content_total_chars"], 500)
        self.assertEqual(len(got["content_md"]), 100)

        # list status whitelist rejects invalid status
        bad_list = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "omnikeep_list", "arguments": {"status": "tombstone"}},
            },
        )
        self.assertTrue(bad_list["result"]["isError"])

        # limit clamp 1..100
        ok_list = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "omnikeep_list", "arguments": {"limit": 9999}},
            },
        )
        self.assertFalse(ok_list["result"]["isError"])

        # archive and delete tools
        arch_r = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "omnikeep_archive", "arguments": {"item_id": item_id}},
            },
        )
        self.assertFalse(arch_r["result"]["isError"])
        self.assertEqual(self.db.get_item(item_id)["lifecycle_status"], "archived")

        del_r = handle_rpc_message(
            self.db,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "omnikeep_delete", "arguments": {"item_id": item_id}},
            },
        )
        self.assertFalse(del_r["result"]["isError"])
        self.assertEqual(self.db.get_item(item_id)["lifecycle_status"], "tombstone")

    # -- 6. DNA fixes --

    def test_dna_cjk_width_archetype_exact_threshold_handle_truncate_and_html(self) -> None:
        self.assertEqual(_display_width("繁體中文"), 8)
        self.assertLessEqual(_display_width(_truncate_display("這是一個非常非常長的使用者代號名稱測試超出邊界", 20)), 20)

        # Exact tag matching: "email" must NOT trigger "ai", "html" must NOT trigger "ml"
        arch, _ = _pick_archetype(10, 10, [("blog.example.com", 10)], [("email", 8), ("html", 6)])
        self.assertEqual(arch, "Curious Synthesizer")

        # Ratio threshold: 1 github item out of 10 (10% < 25%) must NOT trigger Deep Systems Builder
        arch2, _ = _pick_archetype(10, 10, [("github.com", 1), ("news.example.com", 9)], [])
        self.assertEqual(arch2, "Curious Synthesizer")

        # 3 github items out of 10 (30% >= 25%) DOES trigger Deep Systems Builder
        arch3, _ = _pick_archetype(10, 10, [("github.com", 3), ("news.example.com", 7)], [])
        self.assertEqual(arch3, "Deep Systems Builder")

        # Render with long handle + CJK tags & verify HTML companion card
        self.db.add_item(title="測試", canonical_url="https://example.com/1", domain="example.com", tags=["人工智慧應用筆記"])
        svg_path = Path(self.tmp.name) / "card.svg"
        long_handle = "SuperLongUserHandleNameThatWouldOverflowTheSVGCardRightEdge123456"
        dna = export_dna_card(self.db, svg_path, handle=long_handle)
        svg = render_dna_svg(dna, handle=long_handle)
        self.assertNotIn(long_handle, svg)
        self.assertIn("…", svg)
        html_path = svg_path.with_suffix(".html")
        self.assertTrue(html_path.exists())
        html_text = html_path.read_text(encoding="utf-8")
        self.assertIn("canvas.toDataURL", html_text)
        self.assertIn("reading-dna.png", html_text)

    # -- 7. Examples & docs --

    def test_sample_pocket_csv_imports_cleanly_and_readme_anchors(self) -> None:
        sample_csv = REPO_ROOT / "examples" / "sample_pocket.csv"
        self.assertTrue(sample_csv.exists())
        summary = import_file(self.db, sample_csv)
        self.assertEqual(summary.imported_new, 5)
        self.assertEqual(summary.skipped_invalid, 0)

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("io.github.b40609/omnikeep-muse", readme)
        self.assertIn("Cursor", readme)
        self.assertIn("Codex", readme)
        self.assertIn("Pre-Action Recall", readme)
        self.assertTrue((REPO_ROOT / "LICENSE").exists())
        self.assertTrue((REPO_ROOT / ".github" / "workflows" / "ci.yml").exists())


if __name__ == "__main__":
    unittest.main()
