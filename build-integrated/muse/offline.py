"""Entry point in an extracted draft kit. Does not install the enclosed VM."""

import hashlib
import sys
from pathlib import Path


def run():
    root = Path(__file__).resolve().parent.parent
    package = root / "omnikeep.pyz"
    raw = package.read_bytes()
    if hashlib.sha256(raw).hexdigest() != (root / "installer.sha256").read_text(encoding="ascii").split()[0]:
        raise SystemExit("unexpected package bytes")
    sys.path[:0] = [str(package), str(root)]
    from verify_space import main

    main(raw)


if __name__ == "__main__":
    run()
