"""Fresh, offline Chromium. The document and optional assets come from the vetted reader."""

from io import BytesIO
from urllib.parse import urljoin, urlsplit

from PIL import Image, ImageStat
from playwright.sync_api import Error as BrowserError, sync_playwright

from .covers import FORMATS
from .net import LIMIT, Failure, Page
from .parse import html_text


def choose(client, url):
    try:
        return decode_cover(client.read(url))
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise Failure("bad_image") from exc


def decode_cover(page):
    with Image.open(BytesIO(page.data), formats=list(FORMATS)) as image:
        w, h = image.size
        if (
            not image.format
            or FORMATS[image.format] != page.mime
            or min(w, h) < 240
            or w * h > 12_000_000
            or not 0.7 <= w / h <= 2.6
            or getattr(image, "is_animated", False)
        ):
            raise Failure("bad_image")
        image.thumbnail((960, 640))
        rgba = image.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        # Flat placeholders have little variation. A diagram may have few
        # colours but high contrast, especially after compositing alpha.
        spread = max(ImageStat.Stat(rgb).stddev)
        entropy = rgb.convert("L").entropy()
        if spread < 12 or entropy < 1 or (entropy < 2.2 and spread < 45):
            raise Failure("low_detail")
        out = BytesIO()
        rgb.save(out, "JPEG", quality=84)
        return out.getvalue()


def assets(tree, url, client):
    """Only literal same-origin static scripts. Never fetch URLs chosen by running JS."""
    result = {}
    if tree.xpath("//base[@href]"):
        return result
    for src in tree.xpath("//script[@src]/@src")[:3]:
        path = urljoin(url, src)
        parts = urlsplit(path)
        if (
            parts.netloc == urlsplit(url).netloc
            and not parts.query
            and not parts.fragment
            and parts.path.endswith((".js", ".mjs"))
        ):
            page = client.read(path)
            if page.mime in ("application/javascript", "text/javascript"):
                result[path] = page
    return result


def render(url, page, *, dynamic, scripts=None):
    policy = (
        "default-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'; "
        "style-src 'unsafe-inline'; img-src data:; sandbox"
        + (" allow-scripts; script-src 'unsafe-inline' https:" if dynamic else "")
    )
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                chromium_sandbox=True,
                timeout=8000,
                args=[
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                    "--disable-background-networking",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                ],
            )
            try:
                ctx = browser.new_context(
                    offline=True,
                    service_workers="block",
                    accept_downloads=False,
                    java_script_enabled=dynamic,
                    viewport={"width": 1040, "height": 600},
                )
                tab = ctx.new_page()
                tab.set_default_timeout(4000)
                initial = []

                def intercept(route):
                    req = route.request
                    if not initial and req.resource_type == "document" and req.frame == tab.main_frame:
                        initial.append(req.url)
                        route.fulfill(
                            body=html_text(page).encode("utf-8"),
                            content_type="text/html; charset=utf-8",
                            headers={"Content-Security-Policy": policy},
                        )
                    elif req.resource_type == "script" and scripts and req.url in scripts:
                        route.fulfill(body=scripts[req.url].data, content_type="text/javascript")
                    else:
                        route.abort()

                ctx.route("**/*", intercept)
                tab.goto(url, wait_until="domcontentloaded")
                if dynamic:
                    tab.wait_for_timeout(650)
                if not initial or tab.url != initial[0]:
                    raise Failure("browser_navigation")
                raw = tab.content().encode()
                if len(raw) > LIMIT:
                    raise Failure("too_large")
                if dynamic:
                    # Serialized DOM is UTF-8 even if the original meta tag survives.
                    return Page(200, "text/html", raw, charset="utf-8"), b""
                region = tab.locator(
                    ".reference-layout__body, .devsite-article-body, section .post, .Article .markdown"
                ).first
                if not region.count():
                    region = (
                        tab.locator("article").first if tab.locator("article").count() else tab.locator("main").first
                    )
                if not region.count() or not region.is_visible():
                    raise Failure("missing_region")
                region.evaluate("node => node.scrollIntoView({block:'start'})")
                screenshot = tab.screenshot(type="jpeg", quality=82, animations="disabled")
                with Image.open(BytesIO(screenshot)) as check:
                    if check.convert("L").entropy() < 0.15:
                        raise Failure("blank_screenshot")
                return page, screenshot
            finally:
                browser.close()
    except (BrowserError, OSError) as exc:
        raise Failure("browser_unavailable") from exc
