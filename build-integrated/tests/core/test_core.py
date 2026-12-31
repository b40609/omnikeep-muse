"""Offline authority contract and failure injection. Only synthetic inputs."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from keepcore.db import Invalid, decode, encode, install, open_store
from keepcore.sync import batch, claim, complete, deliver, matches, resume
from keepcore.views import read

HERE = Path(__file__).resolve().parents[2]
SCOPE = {"owner": "demo", "instance": "lab", "generation": "first", "private": True}


def event(seq, base, action, value=None, item="book", **extra):
    return {
        "v": 1,
        "scope": SCOPE,
        "event_id": f"op-{seq}",
        "item_id": item,
        "seq": seq,
        "base_rev": base,
        "action": action,
        "value": value,
        **extra,
    }


SAVE = event(1, 0, "save", {"note": "離線繁體收藏", "url": "https://Example.org/Case?a=B", "source": "site"})


class Authority(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=HERE))
        self.folder = Path(tmp) / "vm"
        install(self.folder, SCOPE, contiguous=True)
        self.db = self.enterContext(open_store(self.folder))

    def send(self, *args, **kwargs):
        return deliver(self.db, SCOPE, event(*args, **kwargs))

    def view(self, method="detail", **params):
        if method == "detail":
            params.setdefault("id", "book")
        return read(self.db, SCOPE, method, **params)

    def test_no_network_save_search_page_and_tag(self):
        with patch("socket.socket", side_effect=AssertionError("network")):
            self.assertEqual(self.view("library")["total"], 0)
            deliver(self.db, SCOPE, SAVE)
            self.send(2, 0, "save", {"note": "離線筆記"}, "other")
            self.send(3, 1, "tag_add", "☆標籤")
            self.assertEqual(self.view()["canonical_url"], "https://example.org/Case?a=B")
            self.assertEqual(self.view()["url"], SAVE["value"]["url"])
            self.assertEqual(self.view("library", q="離線", limit=1, offset=1)["total"], 2)
            for query in ("繁體", "標籤", "EXAMPLE.org", "case?a=B"):
                response = self.view("library", q=query)
                self.assertEqual(response["total"], 1)
                self.assertFalse({"note", "content", "conflicts", "attachments"} & response["items"][0].keys())
            self.assertEqual(self.view("library", q="%")["total"], 0)
            self.assertEqual(self.view("library", tag="☆標籤")["total"], 1)
            self.send(4, 2, "archived", True)
            self.assertEqual(self.view("library", view="archived")["total"], 1)
            self.send(5, 3, "tag_remove", "☆標籤")
            self.assertEqual(self.view("tags")["tags"], [])
            page = self.view("changes", limit=2)
            self.assertEqual(page["next"], 2)
            with self.assertRaisesRegex(Invalid, "resync_required"):
                self.view("changes", after=2)
            self.assertEqual(self.view("changes", after=2, sync_generation=page["sync_generation"])["next"], 5)

    def test_identity_before_read_write_and_replay(self):
        receipt = deliver(self.db, SCOPE, SAVE)
        for key in SCOPE:
            wrong = {**SCOPE, key: False if key == "private" else "elsewhere"}
            with self.assertRaises(Invalid):
                read(self.db, wrong, "library")
            with self.assertRaises(Invalid):
                deliver(self.db, wrong, SAVE)
            with self.assertRaises(Invalid):
                deliver(self.db, SCOPE, {**SAVE, "scope": wrong})
        self.assertTrue(matches(SAVE, receipt))
        for key in ("scope", "event_id", "item_id", "rev", "seq", "action", "base_rev", "sha256", "status", "v"):
            self.assertFalse(matches(SAVE, {**receipt, key: None}))
        for changes in ({"value": {"note": "collision"}}, {"event_id": "another"}):
            with self.assertRaises(Invalid):
                deliver(self.db, SCOPE, {**SAVE, **changes})
        self.assertEqual(self.view()["rev_seq"], 1)

    def test_concurrent_redelivery(self):
        def worker(_):
            with open_store(self.folder) as db:
                return deliver(db, SCOPE, SAVE)

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(worker, range(8)))
        self.assertEqual(len(set(map(encode, replies))), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox").fetchone()[0], 1)
        self.assertEqual(self.view("state")["change_cursor"], 1)

    def test_sql_failure_rolls_back_business_and_cursor(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE OF receipt ON inbox
                           BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            deliver(self.db, SCOPE, SAVE)
        for table in ("items", "evidence", "inbox", "changes"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.view("state")["received_through"], 0)
        self.db.execute("DROP TRIGGER fail")
        self.assertEqual(deliver(self.db, SCOPE, SAVE)["rev"], 1)

    def test_gaps_dependency_and_independent_items(self):
        late = event(3, 1, "starred", True, after="op-1")
        self.assertEqual(deliver(self.db, SCOPE, late)["status"], "retry_dependency")
        self.assertEqual(self.view("state")["received_through"], 0)
        self.assertEqual(self.view("state")["waiting"], 1)
        self.assertIsNone(self.view("receipt", event_id="op-3")["receipt"])
        deliver(self.db, SCOPE, SAVE)
        self.assertEqual(self.view("state")["received_through"], 1)
        with self.assertRaises(Invalid):
            deliver(self.db, SCOPE, {**late, "value": False})
        results = batch(
            self.db, SCOPE, [None, event(2, 0, "unknown"), late, event(4, 0, "save", {"note": "ok"}, "new")]
        )
        self.assertEqual([r["status"] for r in results["results"]], ["refused", "rejected", "applied", "applied"])
        self.assertEqual(self.view("state")["received_through"], 4)
        self.assertEqual(self.view("state")["waiting"], 0)
        self.assertTrue(self.view()["starred"])

    def test_restart_resumes_only_dependencies_already_received(self):
        self.send(2, 1, "read", after="missing")
        self.send(3, 1, "tag_add", "接續", after="op-1")
        deliver(self.db, SCOPE, SAVE)
        with open_store(self.folder) as reopened:
            ready = resume(reopened, SCOPE, limit=1)["results"]
            self.assertEqual([r["event_id"] for r in ready], ["op-3"])
            self.assertEqual(resume(reopened, SCOPE)["results"], [])
        self.assertEqual(self.view("state")["waiting"], 1)
        self.assertEqual(self.view()["tags"], ["接續"])

    def test_share_download_and_attachment_are_local_and_respect_deletion(self):
        self.send(1, 0, "save", {"note": "文字"})
        with self.assertRaises(Invalid):
            self.view("share", id="book")
        self.assertEqual(self.view("download", id="book")["text"], "文字")
        self.send(2, 1, "attachment", {"name": "raw.bin", "base64": "AQID"})
        self.assertEqual(self.view("attachment", id="book", name="raw.bin")["base64"], "AQID")
        self.send(3, 2, "delete")
        with self.assertRaises(Invalid):
            self.view("attachment", id="book", name="raw.bin")
        with self.assertRaises(Invalid):
            self.view("download", id="book")

    def test_conflict_resolution_tombstone_and_recovery(self):
        deliver(self.db, SCOPE, SAVE)
        self.send(2, 1, "note", "甲")
        self.assertEqual(self.send(3, 1, "note", "乙")["status"], "conflict")
        self.assertEqual(self.send(4, 2, "read", after="op-3")["status"], "blocked_dependency")
        conflict = self.view()["conflicts"][0]
        self.assertEqual((conflict["authority"], conflict["proposed"]), ("甲", "乙"))
        self.assertEqual(self.send(5, 2, "resolve_note", {"conflict": "op-3", "note": None})["status"], "rejected")
        self.assertEqual(len(self.view()["conflicts"]), 1)
        self.send(6, 2, "resolve_note", {"conflict": "op-3", "note": "甲乙"})
        self.assertEqual(self.view()["conflicts"], [])
        self.send(7, 3, "delete")
        self.assertEqual(self.view("library", view="all")["total"], 0)
        self.assertEqual(self.send(8, 3, "note", "old")["status"], "tombstone")
        self.assertEqual(self.send(9, 3, "restore")["status"], "conflict")
        self.assertEqual(self.view(), {"id": "book", "rev_seq": 4, "lifecycle_status": "deleted"})
        self.assertTrue(all(r["current"] == self.view() for r in self.view("changes")["changes"]))
        self.send(10, 4, "restore")
        self.assertEqual(self.view()["note"], "甲乙")

    def test_document_types_and_version_bound_analysis(self):
        self.send(1, 0, "save", {"url": "https://example.org", "kind": "video", "title": "自訂標題"})
        self.assertEqual(self.view()["evidence_level"], "L0")
        data = {"kind": "metadata", "origin": "publisher", "rights": "metadata", "obtained_at_ms": 17}
        seq = 1
        for title in ("Instagram", "12 comments", "Log in to continue", "登入", "Facebook |"):
            seq += 1
            self.assertEqual(self.send(seq, 1, "document", {**data, "title": title})["status"], "rejected")
        self.send(7, 1, "document", {**data, "title": "官方名稱"})
        self.assertEqual(self.view()["evidence_level"], "L1")
        self.assertEqual(self.view()["title"], "自訂標題")
        description = {**data, "kind": "description", "rights": "full", "body": "影片描述"}
        self.send(8, 2, "document", description)
        self.assertEqual(self.view()["evidence_level"], "L2")
        analysis = {"content_rev": 3, "quotes": ["影片描述"], "summary": "摘要", "detail": "說明"}
        self.assertEqual(self.send(9, 3, "analysis", analysis)["reason"], "full_text_required")
        self.assertEqual(
            self.send(10, 3, "document", {**description, "kind": "article"})["reason"], "transcript_required"
        )
        transcript = {**description, "kind": "transcript", "body": "這是逐字稿"}
        self.assertEqual(self.send(11, 3, "document", {**transcript, "rights": "excerpt"})["reason"], "no_permission")
        self.send(12, 3, "document", transcript)
        self.assertEqual(self.view()["evidence_level"], "L3")
        self.assertEqual(self.send(13, 4, "analysis", analysis)["reason"], "stale_content")
        analysis.update(content_rev=4)
        self.assertEqual(self.send(14, 4, "analysis", analysis)["reason"], "unsupported_quote")
        analysis.update(quotes=["逐字稿"])
        self.send(15, 4, "analysis", analysis)
        self.assertEqual(self.view()["summary"], "摘要")
        self.assertEqual(self.send(16, 5, "document", description)["reason"], "weaker_evidence")
        self.assertEqual(self.send(17, 5, "document", transcript)["reason"], "unchanged_content")
        self.send(18, 5, "document", {**transcript, "body": "第二版逐字稿"})
        self.assertIsNone(self.view()["summary"])
        self.assertIsNone(self.view()["cover"])
        self.assertEqual(self.view()["title"], "自訂標題")

    def test_preference_version_export_and_retract(self):
        deliver(self.db, SCOPE, SAVE)
        self.send(2, 1, "read")
        self.assertFalse(self.view()["finished"])
        self.assertEqual(self.view("profile")["behavior"]["counts"], {})
        self.send(3, 2, "like")
        self.assertEqual(self.send(4, 3, "like")["signal_id"], "op-3")
        self.assertEqual(self.view("profile")["behavior"]["counts"], {"like": 1})
        patch_data = {"set": {"topic:閱讀": 75}, "remove": []}
        self.send(5, 0, "profile_patch", patch_data, "@profile")
        self.assertEqual(self.send(6, 0, "profile_patch", patch_data, "@profile")["status"], "conflict")
        self.send(7, 4, "retract", "op-3")
        self.assertEqual(self.send(8, 5, "retract", "op-3")["reason"], "inactive_signal")
        self.send(9, 5, "starred", True)
        self.send(10, 6, "starred", False)
        self.send(11, 7, "finish")
        self.assertTrue(self.view()["finished"])
        exported = self.view("profile")
        self.assertEqual(exported["behavior"]["counts"], {"finish": 1})
        self.assertEqual(exported["weights"], patch_data["set"])
        for value in ("Example.org", "離線繁體", "op-3", "book"):
            self.assertNotIn(value, encode(exported))
        self.send(12, 1, "profile_patch", {"set": {}, "remove": ["topic:閱讀"]}, "@profile")
        self.assertEqual(self.view("profile")["weights"], {})
        self.send(13, 2, "profile_replace", decode(encode(exported)), "@profile")
        self.assertEqual(self.view("profile")["weights"], patch_data["set"])
        for seq, change in enumerate(
            ({"version": 2}, {"weights": {"topic:https://example.org": 3}}, {"weights": {"topic:書": True}}), 14
        ):
            self.assertEqual(
                self.send(seq, 3, "profile_replace", {**exported, **change}, "@profile")["status"], "rejected"
            )
        self.assertEqual(self.view("profile")["rev"], 3)

    def test_jobs_fenced_and_separate_from_receipts(self):
        deliver(self.db, SCOPE, SAVE)
        result = self.send(2, 0, "discovery_request", {"platform": "site"}, "@discovery")
        job = result["job_id"]
        self.assertEqual(result["job_status"], "pending")
        with patch("keepcore.sync.now", return_value=100):
            first = claim(self.db, SCOPE, job)
            with self.assertRaises(Invalid):
                claim(self.db, SCOPE, job)
        second = claim(self.db, SCOPE, job)
        with self.assertRaises(Invalid):
            complete(self.db, SCOPE, job, first["lease_rev"], [])
        with self.assertRaises(Invalid):
            complete(self.db, SCOPE, job, second["lease_rev"], ["foreign"])
        complete(self.db, SCOPE, job, second["lease_rev"], ["book"])
        self.assertEqual(self.view("job", job_id=job)["result"], ["book"])
        self.assertEqual(self.view("receipt", event_id=job)["receipt"], result)

    def test_local_discovery_honors_cooldown_and_dislike(self):
        deliver(self.db, SCOPE, SAVE)
        self.send(2, 0, "discovery_request", {"platform": "site"}, "@discovery")
        lease = claim(self.db, SCOPE, "op-2")["lease_rev"]
        for seq, action in ((3, "skip"), (5, "dislike")):
            self.send(seq, seq - 2, action)
            self.assertEqual(self.view()["feedback"][action], f"op-{seq}")
            with self.assertRaises(Invalid):
                complete(self.db, SCOPE, "op-2", lease, ["book"])
            self.send(seq + 1, seq - 1, "retract", f"op-{seq}")
        self.assertEqual(complete(self.db, SCOPE, "op-2", lease, ["book"])["result"], ["book"])

    def test_bad_input_does_not_set_unrelated_state(self):
        for seq, url in enumerate(("file:///etc/hosts", "https://user@example.org", "javascript:bad", "http://[no"), 1):
            self.assertEqual(self.send(seq, 0, "save", {"url": url})["status"], "rejected")
        self.send(5, 0, "save", {"note": "x"})
        self.assertEqual(self.send(6, 1, "starred", {"value": True, "note": "override"})["status"], "rejected")
        self.assertEqual(self.view()["note"], "x")
        self.assertFalse(self.view()["starred"])
        with self.assertRaises(Invalid):
            decode('{"a":1,"a":2}')
        with self.assertRaises(FileExistsError):
            install(self.folder, SCOPE)
