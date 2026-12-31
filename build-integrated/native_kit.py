"""Package a reviewed Muse export. No adapter, test data or runtime state."""

import argparse
import csv
import hashlib
import io
import json
import re
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SLUG_SHA256 = "ab3bd59ce2bbadf58f5c3c88bc0338bcef83c66f679331c59ea49e553aa4067e"
REPORTED = frozenset(
    "addclientitem additem applyclientpatch bulkdelete edittags getstate importdeck importitems "
    "listsyncqueue marksynced mutateitem requestdiscovery saveprefs savethemes".split()
)
SOURCE = ROOT / "space"
CONTRACT = ROOT / "native-contract"


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sums(files: dict[str, bytes]) -> bytes:
    return "".join(f"{digest(data)}  {path}\n" for path, data in sorted(files.items())).encode()


def reviewed_source(root: Path = SOURCE) -> dict[str, bytes]:
    """Only the pinned files in this export may enter the kit."""
    files = {}
    for row in (ROOT / "space.sha256").read_text(encoding="utf-8").splitlines():
        sha, name = row.split("  ", 1)
        path = root / name
        if (path.resolve() != root.resolve() / name or not path.resolve().is_relative_to(root.resolve())
                or path.is_symlink() or not path.is_file() or not re.fullmatch(r"[\w./-]+", name)):
            raise ValueError("invalid Space path")
        raw = path.read_bytes()
        if digest(raw) != sha or name in files:
            raise ValueError(f"Space source checksum mismatch: {name}")
        files[name] = raw
    meta = json.loads(files["space.json"])
    if (meta.get("runtime") != "typescript" or meta.get("entry") != "client/dist/index.html"
            or digest(meta.get("slug", "").encode()) != SLUG_SHA256):
        raise ValueError("wrong Space identity or entry point")
    entries = json.loads(files["drizzle/meta/_journal.json"])["entries"]
    if not entries or any(not files.get(f"drizzle/{row['tag']}.sql", b"").strip() for row in entries):
        raise ValueError("missing Space migrations")
    return files


def export_schemas(source: Path) -> dict:
    result = subprocess.run(
        ["bun", "--no-env-file", "--no-install", str(ROOT / "export-actions.mjs")],
        cwd=source, capture_output=True, timeout=60, check=False,
    )
    if result.returncode:
        raise ValueError("cannot load native Actions and SDK from reviewed Space")
    return json.loads(result.stdout)


def fields(schema: dict, pointer: str = ""):
    """Index schema declarations by JSON Pointer, preserving variants and local definitions."""
    for key in ("properties", "$defs", "definitions", "patternProperties"):
        for name, child in schema.get(key, {}).items():
            escaped = name.replace("~", "~0").replace("/", "~1")
            target = f"{pointer}/{key}/{escaped}"
            if not isinstance(child, dict):
                raise ValueError("unsupported field schema")
            if key == "properties":
                kind = child.get("type") or child.get("$ref")
                if not kind:
                    kind = "|".join(item["type"] for item in child["anyOf"])
                if kind == "array":
                    kind += f"[{child['items']['type']}]"
                yield target, kind, name in schema.get("required", [])
            yield from fields(child, target)
    for key in ("items", "additionalProperties", "anyOf", "oneOf", "allOf", "prefixItems"):
        child = schema.get(key)
        if isinstance(child, dict):
            yield from fields(child, f"{pointer}/{key}")
        elif isinstance(child, list):
            for index, variant in enumerate(child):
                yield from fields(variant, f"{pointer}/{key}/{index}")


def contract(schemas: dict, files: dict[str, bytes]) -> dict[str, bytes]:
    source_names = set(re.findall(rb"^  (\w+): defineAction\(", files["server/src/actions.ts"], re.M))
    callers = set(re.findall(rb"\bapi\.(\w+)\(", files["client/src/App.tsx"]))
    if (not isinstance(schemas, dict) or {n.encode() for n in schemas} != source_names
            or not callers <= source_names or len(schemas) != 15
            or {n.lower() for n in schemas} != REPORTED | {"repaircoversandtags"}):
        raise ValueError("native action inventory changed")
    actions, columns = io.StringIO(), io.StringIO()
    index, rows = csv.writer(actions, lineterminator="\n"), csv.writer(columns, lineterminator="\n")
    index.writerow(["action", "reported_name", "app_tsx_call", "request_fields", "response_fields"])
    rows.writerow(["action", "direction", "schema_pointer", "type", "required_in_parent"])
    total = 0
    for action, pair in sorted(schemas.items()):
        counts = []
        for side in ("request", "response"):
            schema = pair.get(side)
            if not isinstance(schema, dict) or not schema:
                raise ValueError("missing native schema")
            declarations = sorted(fields(schema))
            total += len(declarations)
            counts.append(len(declarations))
            for declaration in declarations:
                rows.writerow((action, side, *declaration))
        index.writerow([action, action.lower() if action.lower() in REPORTED else "", action.encode() in callers, *counts])
    if not total:
        raise ValueError("empty native field contract")
    return {
        "contract/SCHEMAS.json": (json.dumps(schemas, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode(),
        "contract/ACTIONS.csv": actions.getvalue().encode(),
        "contract/FIELDS.csv": columns.getvalue().encode(),
    }


def contract_stamp(source: dict[str, bytes], generated: dict[str, bytes]) -> bytes:
    """Tie the offline contract to the exact tree used during SDK extraction."""
    return sums({"../space.sha256": sums(source), **{Path(k).name: v for k, v in generated.items()}})


def space_kit(installer: bytes, license_path: Path) -> bytes:
    snapshot = reviewed_source()
    files = {f"space/{path}": data for path, data in snapshot.items()}
    files["omnikeep.pyz"] = installer
    for path in [license_path, ROOT / "INSTALL-SPACE.md", ROOT / "installer.sha256"]:
        files[path.name] = path.read_bytes().replace(b"\r\n", b"\n")
    if files["installer.sha256"] != sums({"omnikeep.pyz": installer}):
        raise ValueError("stale installer digest")
    schemas = json.loads((CONTRACT / "SCHEMAS.json").read_bytes())
    generated = contract(schemas, snapshot)
    if (CONTRACT / "SHA256SUMS").read_bytes() != contract_stamp(snapshot, generated):
        raise ValueError("Space source or schema changed. Recheck with native_kit.py")
    for name, raw in generated.items():
        if raw != (CONTRACT / Path(name).name).read_bytes():
            raise ValueError("stale native contract")
        files[name] = raw
    files["SHA256SUMS"] = sums(files)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, raw in sorted(files.items()):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, raw)
    return out.getvalue()


def main():
    parser = argparse.ArgumentParser(description="Check or regenerate the contract from an isolated trusted SDK copy")
    parser.add_argument("space", type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    files = reviewed_source()
    for name, raw in files.items():
        if name not in {"package.json", "bun.lock"} and (args.space / name).read_bytes() != raw:
            raise SystemExit(f"SDK copy differs: {name}")
    generated = contract(export_schemas(args.space), files)
    generated["SHA256SUMS"] = contract_stamp(files, generated)
    for name, raw in generated.items():
        path = CONTRACT / Path(name).name
        if args.write:
            CONTRACT.mkdir(exist_ok=True)
            path.write_bytes(raw)
        if raw != path.read_bytes():
            raise SystemExit(f"stale native contract: {name}")
        print(digest(raw), name)


if __name__ == "__main__":
    main()
