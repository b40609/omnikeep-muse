"""Offline distribution invariants. Native handler tests run separately with Bun."""

import csv
import io
import json
import shutil
import zipfile

import pytest

import bundle
import native_kit as kit


def test_blank_kit_is_complete_and_reproducible():
    backend = bundle.build()
    archive = kit.space_kit(backend, bundle.ASSETS["LICENSE"])
    assert archive == kit.space_kit(backend, bundle.ASSETS["LICENSE"])
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        assert z.testzip() is None
        files = {path: z.read(path) for path in z.namelist()}
        assert len(files) == len(z.namelist()) == 30
    assert files.pop("SHA256SUMS") == kit.sums(files)
    assert files.pop("omnikeep.pyz") == backend
    for name, raw in kit.reviewed_source().items():
        assert files.pop("space/" + name) == raw
    assert set(files) == {
        "contract/SCHEMAS.json", "contract/FIELDS.csv", "contract/ACTIONS.csv",
        "INSTALL-SPACE.md", "installer.sha256", "LICENSE",
    }
    original = (kit.ROOT / "proof/space-kit-20261231/export.sha256").read_text().splitlines()
    for row in original:
        sha, name = row.split("  ", 1)
        if name not in {"client/src/covers.ts", "server/src/actions.ts", "drizzle/meta/_journal.json"}:
            assert kit.digest((kit.SOURCE / name).read_bytes()) == sha


def test_sdk_declarations_match_field_index():
    schemas = json.loads((kit.CONTRACT / "SCHEMAS.json").read_bytes())
    tables = kit.contract(schemas, kit.reviewed_source())
    actions = list(csv.DictReader(io.StringIO(tables["contract/ACTIONS.csv"].decode())))
    fields = list(csv.DictReader(io.StringIO(tables["contract/FIELDS.csv"].decode())))
    assert len(actions) == 15
    assert {r["reported_name"] for r in actions if r["reported_name"]} == kit.REPORTED
    assert [r["action"] for r in actions if not r["reported_name"]] == ["repairCoversAndTags"]
    assert sum(r["app_tsx_call"] == "True" for r in actions) == 7
    assert len(fields) == 120
    assert sum(row["direction"] == "request" for row in fields) == 46
    original = kit.reviewed_source()
    changed = {**original, "server/src/actions.ts": original["server/src/actions.ts"] + b"\n"}
    assert kit.contract_stamp(original, tables) != kit.contract_stamp(changed, tables)
    for row in fields:
        node = schemas[row["action"]][row["direction"]]
        for part in row["schema_pointer"][1:].split("/"):
            node = node[part]
        assert isinstance(node, dict)
    schemas.pop("getState")
    with pytest.raises(ValueError, match="inventory"):
        kit.contract(schemas, kit.reviewed_source())


def test_no_unreviewed_files_or_changed_components(tmp_path):
    root = shutil.copytree(kit.SOURCE, tmp_path / "copy")
    (root / "local.db").write_bytes(b"test")
    assert "local.db" not in kit.reviewed_source(root)
    (root / "client/src/App.tsx").write_bytes(b"test")
    with pytest.raises(ValueError, match="checksum"):
        kit.reviewed_source(root)
    with pytest.raises(ValueError, match="installer"):
        kit.space_kit(b"test", bundle.ASSETS["LICENSE"])
