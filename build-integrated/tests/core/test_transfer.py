"""Synthetic migration, restoration and CLI tests. No dependency on the private exports."""

import base64
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from keepcore.backup import backup, restore
from keepcore.db import Invalid, decode, digest, encode, install, open_store, rebind
from keepcore.legacy import FILES, project, stage
from keepcore.sync import deliver
from keepcore.views import read
from test_core import HERE, SAVE, SCOPE, event


class Transfer(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=HERE)))
        self.vm = self.root / "vm"
        self.copy = self.root / "copy"
        self.full = self.root / "full.okbackup"
        self.delta = self.root / "tail.okdelta"

    def test_isolation_missing_ids_and_case_sensitive_alias(self):
        item = {
            "item_id": "first",
            "rev_seq": 31,
            "source_type": "note",
            "content_md": "不丟筆記",
            "title": "Instagram",
            "read_state": "read",
            "read_progress_pct": 81,
            "is_starred": 1,
            "lifecycle_status": "archived",
            "created_at_ms": 123,
            "updated_at_ms": 456,
            "extra": "historical",
        }
        reel = {**item, "item_id": "second", "raw_url": "https://www.instagram.com/reel/AbCd/", "source_type": "video"}
        items = [item, reel]
        queue = {
            "wrapper": "kept",
            "ops": [
                {"id": 38, "op": "discovery_request", "itemId": ""},
                {"id": 41, "op": "read", "itemId": "ig-AbCd"},
                {"id": 42, "op": "unknown", "itemId": "ig-abcd"},
            ],
        }
        for name, value in zip(FILES, (items, queue), strict=True):
            (self.root / name).write_text(encode(value), encoding="utf-8")
        install(self.vm, SCOPE)
        with open_store(self.vm) as db, self.assertRaises(Invalid):
            stage(db, self.root)
        install(self.copy, SCOPE, stage=True)
        with open_store(self.copy) as db:
            result = stage(db, self.root)
            self.assertEqual(result["gaps"], [[39, 40]])
            self.assertEqual([x["candidate_only"] for x in result["operations"]], [False, True, False])
            self.assertEqual(stage(db, self.root)["inserted_files"], 0)
            with self.assertRaises(Invalid):
                deliver(db, SCOPE, SAVE)
            self.assertEqual(db.execute("SELECT count(*) FROM items").fetchone()[0], 0)
            project(db)
            with self.assertRaises(Invalid):
                project(db)
            self.assertIsNone(read(db, SCOPE, "state")["received_through"])
            row = read(db, SCOPE, "detail", id="first")
            self.assertEqual(
                (row["title"], row["rev_seq"], row["note"], row["read_progress_pct"]), ("", 31, "不丟筆記", 81)
            )
            self.assertTrue(row["archived"] and row["starred"] and row["read"] and not row["finished"])
            for table in ("aliases", "inbox", "jobs", "signals"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            alias = {"platform": "ig", "kind": "reel", "external_id": "AbCd"}
            self.assertEqual(deliver(db, SCOPE, event(1, 31, "confirm_alias", alias, "second"))["status"], "applied")
            self.assertEqual(deliver(db, SCOPE, event(2, 31, "confirm_alias", alias, "first"))["status"], "rejected")
            self.assertEqual(read(db, SCOPE, "alias", **alias)["id"], "second")
            (self.root / FILES[0]).write_text(encode([item]), encoding="utf-8")
            with self.assertRaises(Invalid):
                stage(db, self.root)
            self.assertEqual(read(db, SCOPE, "detail", id="second")["rev_seq"], 32)

    def test_full_delta_and_replay_without_original_database(self):
        raw = bytes(range(256))
        pending = event(4, 3, "like", after="op-3")
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            source = Path(tmp) / "source"
            install(source, SCOPE, contiguous=True)
            with open_store(source) as db:
                first = deliver(db, SCOPE, SAVE)
                deliver(
                    db, SCOPE, event(2, 1, "attachment", {"name": "test.bin", "base64": base64.b64encode(raw).decode()})
                )
                deliver(db, SCOPE, pending)
                early = backup(db, self.full)
                deliver(db, SCOPE, event(3, 2, "tag_add", "晚到"))
                self.assertEqual(deliver(db, SCOPE, pending)["status"], "applied")
                deliver(db, SCOPE, event(5, 1, "note", "兩稿"))
                deliver(db, SCOPE, event(6, 0, "profile_patch", {"set": {"topic:歷史": 8}, "remove": []}, "@profile"))
                tail = backup(db, self.delta, base=self.full)
                with self.assertRaises(FileExistsError):
                    backup(db, self.full)
        self.assertFalse(source.exists())
        self.assertEqual(restore(self.full, self.vm)["snapshot_sha256"], early["snapshot_sha256"])
        with open_store(self.vm) as db:
            with self.assertRaises(Invalid):
                read(db, SCOPE, "library")
            with self.assertRaises(Invalid):
                deliver(db, SCOPE, SAVE)
            with self.assertRaises(Invalid):
                rebind(db, {**SCOPE, "instance": "elsewhere"})
            rebind(db, SCOPE)
            self.assertEqual(read(db, SCOPE, "state")["waiting"], 1)
        report = restore(self.full, self.copy, delta=self.delta)
        self.assertEqual(report["snapshot_sha256"], tail["snapshot_sha256"])
        with open_store(self.copy) as db:
            rebind(db, SCOPE)
            self.assertEqual(deliver(db, SCOPE, SAVE), first)
            self.assertEqual(read(db, SCOPE, "profile")["weights"], {"topic:歷史": 8})
            self.assertEqual(read(db, SCOPE, "state")["received_through"], 6)
            self.assertEqual(read(db, SCOPE, "state")["waiting"], 0)
            card = read(db, SCOPE, "detail", id="book")
            self.assertEqual(card["tags"], ["晚到"])
            self.assertEqual(card["conflicts"][0]["proposed"], "兩稿")
            self.assertEqual(db.execute("SELECT data FROM attachments").fetchone()[0], raw)
            another = self.root / "again.okbackup"
            self.assertEqual(backup(db, another)["snapshot_sha256"], tail["snapshot_sha256"])
            with self.assertRaises(Invalid):
                restore(another, self.root / "third", delta=self.delta)
        with self.assertRaises(FileExistsError):
            restore(self.full, self.copy)

    def test_backup_excludes_concurrent_uncommitted_change(self):
        install(self.vm, SCOPE)
        with open_store(self.vm) as writer, open_store(self.vm) as reader:
            deliver(writer, SCOPE, SAVE)
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE items SET note='uncommitted',rev=2")
            backup(reader, self.full)
            writer.rollback()
        restore(self.full, self.copy)
        with open_store(self.copy) as db:
            rebind(db, SCOPE)
            self.assertEqual(read(db, SCOPE, "detail", id="book")["note"], SAVE["value"]["note"])

    def test_restore_checks_schema_hash_manifest_and_no_partial_publication(self):
        install(self.vm, SCOPE)
        with open_store(self.vm) as db:
            deliver(db, SCOPE, SAVE)
            deliver(db, SCOPE, event(2, 1, "attachment", {"name": "note.bin", "base64": "YWJj"}))
            backup(db, self.full)
        raw = self.full.read_bytes()
        broken = self.root / "broken.okbackup"
        for content in (raw[:50], raw.replace(b"YWJj", b"YWJk")):
            broken.write_bytes(content)
            with self.assertRaises(ValueError):
                restore(broken, self.copy)
        for fault in ("future", "missing", "extra", "blob", "enabled", "missing_version", "receipt", "cut", "foreign"):
            package = decode(raw)
            payload = package["payload"]
            tables = payload["tables"]
            if fault == "future":
                payload["version"] = 999
            elif fault == "missing":
                del tables["aliases"]
            elif fault == "extra":
                tables["unexpected"] = []
            elif fault == "blob":
                tables["attachments"][0][-1] = "YWJk"
            elif fault == "enabled":
                tables["binding"][0][2] = 1
            elif fault == "missing_version":
                tables["evidence"] = []
            elif fault == "receipt":
                tables["inbox"][0][-1] = tables["inbox"][1][-1]
            elif fault == "foreign":
                tables["tags"].append(["unknown", "orphan"])
            else:
                payload["cut"] += 1
            package["sha256"] = digest(encode(payload).encode())
            broken.write_text(encode(package), encoding="utf-8")
            with self.assertRaises((Invalid, sqlite3.IntegrityError), msg=fault):
                restore(broken, self.copy)
            self.assertFalse(self.copy.exists())

    def test_cli_roundtrip(self):
        options = ["--owner", "demo", "--instance", "lab", "--generation", "first"]

        def run(*args, data=None):
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "keepcore", *args],
                cwd=HERE,
                input=encode(data).encode(),
                capture_output=True,
                check=True,
            )
            return decode(proc.stdout)

        run("init", self.vm, *options)
        request = {"method": "sync", "params": {"events": [SAVE, SAVE]}}
        first, second = run("call", self.vm, *options, data=request)["results"]
        self.assertEqual(first, second)
        run("backup", self.vm, self.full)
        run("restore", self.copy, self.full)
        run("rebind", self.copy, *options)
        profile = self.root / "rules.profile.json"
        run("export-profile", self.copy, profile, *options)
        self.assertEqual(decode(profile.read_bytes())["weights"], {})
        result = run("call", self.copy, *options, data={"method": "library", "params": {"q": "繁體"}})
        self.assertEqual(result["total"], 1)
