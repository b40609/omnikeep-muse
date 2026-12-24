"""Kept merged-design tests: alias dedup, SSRF ranges, doctor, install.sh verification."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnikeep.db import OmniKeepDB
from omnikeep.fetcher import assert_ssrf_safe


class TestMergedFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = OmniKeepDB(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_alias_dedup_redirects_client_id(self) -> None:
        first_id, created = self.db.add_item(
            title="Original",
            canonical_url="https://example.org/a",
            domain="example.org",
            content_md="body",
            tags=["one"],
        )
        self.assertTrue(created)
        dup_id, created2 = self.db.add_item(
            title="Dup",
            canonical_url="https://example.org/a",
            domain="example.org",
            content_md="body",
            tags=["merged-tag"],
            client_item_id="client-uuid-dup",
        )
        self.assertFalse(created2)
        self.assertEqual(dup_id, first_id)
        fetched = self.db.get_item("client-uuid-dup")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["item_id"], first_id)
        self.assertIn("merged-tag", fetched["tags"])
        # Tagging via the alias lands on the canonical item.
        self.db.add_tags("client-uuid-dup", ["via-alias"])
        self.assertIn("via-alias", self.db.get_tags(first_id))

    def test_ssrf_allows_sentinel_fake_ip_and_blocks_cgnat_and_private(self) -> None:
        # Muse Sentinel Fake-IP range (198.18.0.0/15) must be allowed
        assert_ssrf_safe("http://198.18.0.1/")
        assert_ssrf_safe("https://198.19.255.254/page")

        for bad in (
            "http://100.64.0.1/",
            "http://127.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
        ):
            with self.assertRaises(ValueError, msg=bad):
                assert_ssrf_safe(bad)

    def test_doctor_checks_sqlite_and_fts_integrity(self) -> None:
        self.db.add_item(title="Note", content_md="hello")
        doc = self.db.doctor()
        self.assertEqual(doc["integrity_check"], "ok")
        self.assertEqual(doc["fts_integrity_check"], "ok")
        self.assertEqual(doc["total_items"], 1)
        self.assertNotIn("deferred_ops", doc)
        self.assertNotIn("vec_extra_installed", doc)

    def test_install_sh_placeholder_aborts_and_syntax_ok(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "install.sh"
        script = script_path.read_text(encoding="utf-8")
        self.assertIn("refusing to install unverified code", script)
        self.assertLess(
            script.index("refusing to install unverified code"),
            script.index("SHA-256 verified"),
        )
        self.assertIn("workspace/custom-skills", script)
        self.assertIn(".local/bin", script)
        self.assertIn("releases/download", script)
        self.assertNotIn("sha256sum", script)
        subprocess.run(["bash", "-n", str(script_path)], check=True)


if __name__ == "__main__":
    unittest.main()
