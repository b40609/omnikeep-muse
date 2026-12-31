"""Run the compiled V5 interface against isolated local handlers, without a listener."""

import argparse
import json
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Route, sync_playwright

ROOT = Path(__file__).resolve().parent


def check(space: Path, schemas: Path):
    with sync_playwright() as playwright:
        browser = playwright.webkit.launch()
        for label, options in [
            ("iPhone", playwright.devices["iPhone 15 Pro"]),
            ("desktop", {"viewport": {"width": 1366, "height": 880}}),
        ]:
            check_profile(browser, options, label, space, schemas)
        browser.close()


def check_profile(browser, options, label, space, schemas):
    page = browser.new_page(**options)
    calls, errors = [], []
    process = subprocess.Popen(
        ["bun", "--no-env-file", "--no-install", str(ROOT / "verify-native.mjs"), str(space),
         str(schemas), "--stdio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
    )

    def call(action, args):
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("missing local handler")
        process.stdin.write(json.dumps({"action": action, "args": args}) + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    def handle(route: Route):
        url = urlparse(route.request.url)
        if url.netloc != "fixture.invalid":
            errors.append("unexpected external request")
            return route.abort()
        if url.path == "/actions":
            body = route.request.post_data_json
            if not isinstance(body, dict):
                raise ValueError("missing action request")
            calls.append(body["action"])
            return route.fulfill(json=call(body["action"], body["args"]))
        asset = space / "smoke" / (url.path[1:] or "index.html")
        if not asset.is_file() or asset.parent != space / "smoke":
            return route.abort()
        route.fulfill(path=asset)

    page.route("**/*", handle)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        for turn in range(2):
            if turn:
                page.reload()
            else:
                page.goto("https://fixture.invalid/")
            page.wait_for_timeout(5000)  # Preferences are polled every four seconds.
            state = call("getState", {})["data"]
            queue = call("listSyncQueue", {})["data"]
            if (state["items"] or state["pendingSync"] or queue["ops"] or errors
                    or calls.count("getState") != turn + 1
                    or "還沒有收藏" not in page.locator("body").inner_text()
                    or page.evaluate("document.documentElement.scrollWidth > innerWidth")):
                raise RuntimeError(f"{label} blank check failed: {calls}, {errors}")
        print(json.dumps({"profile": label, "opens": 2, "items": 0, "pending": 0, "calls": calls}))
    finally:
        page.close()
        if process.stdin:
            process.stdin.close()
        process.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("space", type=Path)
    parser.add_argument("schemas", type=Path)
    args = parser.parse_args()
    check(args.space.resolve(), args.schemas.resolve())
