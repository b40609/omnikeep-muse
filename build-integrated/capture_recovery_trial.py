"""Opt-in Linux fault trial, separate from anonymous acceptance. Use an empty disposable HOME."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bundle import build

ARTICLE = "https://go.dev/blog/go1.22"

# Simulate a worker dying immediately after committing a transient failure.
INTERRUPT = """
import os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from integrated import capture,cli
from keep_extract.net import Failure
folder=Path.home()/".omnikeep-vm"
scope=cli.bound(folder)
saved=cli.run(folder,cli.parser().parse_args(["add",sys.argv[2]]))
job=capture.claim(folder,scope)
assert job and job["item"]==saved["item_id"]
assert capture.finish(folder,scope,job,error=Failure("upstream",503),requests=1)=="retry"
os._exit(86)
"""


def trial(home, wheels):
    env = {**os.environ, "HOME": str(home)}
    package = home / "omnikeep.pyz"
    package.write_bytes(build())
    root = home / ".omnikeep-cli"
    app = root / "ok"

    def call(*args, raw=b""):
        p = subprocess.run(args, cwd=home, env=env, input=raw, capture_output=True, check=True, timeout=240)
        return json.loads(p.stdout)

    installation = call(sys.executable, "-I", package, "install", *(["--wheels", wheels] if wheels else []))
    assert call(app, "init")["blank"]
    crash = subprocess.run(
        [root / "bin/python", "-I", "-B", "-c", INTERRUPT, package, ARTICLE], cwd=home, env=env, timeout=30
    )
    assert crash.returncode == 86
    (first,) = call(app, "library")["items"]
    assert first["url"] == ARTICLE and first["capture"]["state"] == "retry"
    due = first["capture"]["next_ms"]
    # An unrelated, link-only save wakes a fresh worker. Do not resubmit the article
    # or invoke a worker manually. Leave it alone for the actual backoff interval.
    assert call(app, "add", raw=b"https://x.com/jack/status/20")["wake_requested"]
    time.sleep(max(0, due / 1000 - time.time()))
    end = time.monotonic() + 65
    while True:
        card = call(app, "detail", first["id"])
        if card["capture"]["state"] == "complete" or time.monotonic() > end:
            break
        time.sleep(1)
    assert card["url"] == ARTICLE and card["id"] == first["id"] and card["capture"]["fetch_attempts"] == 2
    assert card["evidence"]["obtained_at_ms"] >= due
    assert card["summary_method"] == "extractive-v1" and all(
        q in card["content"] for q in card["local_summary"]["quotes"]
    )
    assert call(app, "status")["library"] == 2
    return dict(
        sha256=installation["sha256"],
        injected_status=503,
        interrupted_exit=crash.returncode,
        wake="unrelated_add",
        same_id=True,
        fetch_attempts=2,
        backoff_ms=due - first["capture"]["updated_ms"],
        after_due_ms=card["evidence"]["obtained_at_ms"] - due,
        level=card["evidence_level"],
        method=card["summary_method"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or os.getuid() == 0:
        raise SystemExit("requires non-root Linux")
    with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
        print(json.dumps(trial(Path(tmp), args.wheels), indent=2))
