"""Build the deterministic, data-free Linux installer from an explicit file list."""

import argparse
import hashlib
import io
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULES = {
    "integrated": "cards cli dispatch evidence recovery storage vm capture background permissions space",
    "keepcore": "access backup content db profile sync urls views",
    "keep_extract": "covers identity net parse preview embeds captions routes publisher summary browser",
    "subfeed": "bridge parser policy ranking signals store transport worker",
}
ASSETS = {
    "VERSION": ROOT / "VERSION",
    "__main__.py": ROOT / "installer.py",
    "LICENSE": ROOT.parent / "LICENSE",
    "requirements-linux.lock": ROOT / "requirements-linux.lock",
    "omnikeep-refill.service": ROOT / "omnikeep-refill.service",
    "omnikeep-refill.timer": ROOT / "omnikeep-refill.timer",
    "omnikeep-capture.timer": ROOT / "omnikeep-capture.timer",
    "omnikeep-capture.service": ROOT / "omnikeep-capture.service",
}
for package, modules in MODULES.items():
    for name in ["__init__", *modules.split()]:
        rel = f"{package}/{name}.py"
        ASSETS[rel] = ROOT / rel


def build():
    files = {}
    for name, src in ASSETS.items():
        if src.is_symlink() or src.parent.is_symlink() or not src.is_file():
            raise ValueError("invalid_asset")
        files[name] = src.read_bytes().replace(b"\r\n", b"\n")
    manifest = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
    files["manifest.json"] = json.dumps(manifest, sort_keys=True).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, files[name])
    return out.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--space-kit", action="store_true", help="build the reviewed native V5 Space kit")
    args = parser.parse_args()
    if args.space_kit:
        from native_kit import space_kit

        raw = space_kit(build(), ASSETS["LICENSE"])
    else:
        raw = build()
    if not args.check:
        with args.path.open("xb") as dest:
            dest.write(raw)
    if args.path.is_symlink() or args.path.read_bytes() != raw:
        raise SystemExit("unexpected package bytes")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        count = len(archive.namelist())
    print(
        json.dumps(
            {
                "version": ASSETS["VERSION"].read_text(encoding="ascii").strip(),
                "files": count,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
            }
        )
    )


if __name__ == "__main__":
    main()
