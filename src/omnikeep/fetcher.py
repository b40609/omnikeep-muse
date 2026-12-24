"""SSRF-safe URL canonicalizer, lightweight fetcher, and HTML-to-Markdown extractor."""

from __future__ import annotations

import gzip
import io
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Callable

TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "igshid", "mc_cid", "mc_eid", "ref_src",
}
MAX_FETCH_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap per page
ALLOWED_CONTENT_TYPES = ("application/xhtml+xml", "application/json")


class SSRFError(ValueError):
    """Raised when a URL or redirect target violates SSRF protection."""


def canonicalize_url(raw_url: str) -> tuple[str, str]:
    """Strip credentials and tracking query params, sort remaining params, and return (canonical_url, domain)."""
    parsed = urllib.parse.urlsplit(raw_url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {scheme}")

    host = parsed.hostname
    if not host:
        raise ValueError("URL missing hostname")
    host = host.lower()

    port = parsed.port
    host_part = f"[{host}]" if ":" in host else host
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host_part
    else:
        netloc = f"{host_part}:{port}"

    q_items = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    filtered = [
        (k, v)
        for k, v in q_items
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    filtered.sort(key=lambda kv: (kv[0], kv[1]))
    clean_query = urllib.parse.urlencode(filtered, doseq=True)

    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    canonical = urllib.parse.urlunsplit((scheme, netloc, path, clean_query, ""))
    return canonical, host


# Muse Sentinel uses 198.18.0.0/15 as its Fake-IP range; must NOT be blocked.
_SENTINEL_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

# Explicitly blocked even where ipaddress.is_global semantics vary by Python version:
# CGNAT, IETF protocol assignments, documentation nets, reserved.
_EXTRA_BLOCKED_NETS = [
    ipaddress.ip_network(n)
    for n in (
        "100.64.0.0/10",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "240.0.0.0/4",
    )
]


def _ip_blocked(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    # Allow Muse Sentinel Fake-IP range (198.18.0.0/15)
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _SENTINEL_FAKE_IP_NET:
        return False
    if not ip_obj.is_global:
        return True
    return any(ip_obj.version == net.version and ip_obj in net for net in _EXTRA_BLOCKED_NETS)


def assert_ssrf_safe(url: str) -> None:
    """Fail-closed SSRF guard: only http/https, blocks non-global/mapped IPs, allows Sentinel Fake-IP."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise SSRFError(f"SSRF blocked scheme: {scheme}")

    host = parsed.hostname
    if not host:
        raise SSRFError("URL missing hostname")
    host_l = host.lower().rstrip(".")
    if host_l in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host_l.endswith(".local"):
        raise SSRFError(f"SSRF blocked host: {host}")

    # Direct IP literal check (strip optional IPv6 zone ID)
    host_no_zone = host_l.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(host_no_zone)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _ip_blocked(ip_obj):
            raise SSRFError(f"SSRF blocked non-global IP: {host}")
        return

    # Fail-closed DNS resolution check
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80))
    except socket.gaierror as exc:
        raise SSRFError(f"SSRF blocked unresolved host: {host}") from exc
    if not infos:
        raise SSRFError(f"SSRF blocked host with no DNS records: {host}")

    for info in infos:
        ip_str = info[4][0].split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if _ip_blocked(ip_obj):
            raise SSRFError(f"SSRF blocked resolved non-global IP: {ip_str} ({host})")


def detect_source_type(domain: str, url: str) -> str:
    d = domain.lower()
    if d in ("youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com"):
        return "youtube"
    if d in ("x.com", "www.x.com", "twitter.com", "www.twitter.com"):
        return "x_post"
    if d in ("threads.net", "www.threads.net", "threads.com", "www.threads.com"):
        return "threads"
    if d in ("github.com", "www.github.com"):
        return "github"
    if urllib.parse.urlsplit(url).path.lower().endswith(".pdf"):
        return "pdf"
    return "web"


class _SimpleHTMLToMarkdown(HTMLParser):
    """Minimal, zero-dependency HTML-to-Markdown extractor."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "aside"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3"):
            self.chunks.append("\n\n" + "#" * int(t[1]) + " ")
        elif t in ("p", "div", "section", "article", "br"):
            self.chunks.append("\n")
        elif t == "li":
            self.chunks.append("\n- ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3", "p"):
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.chunks.append(data)

    def result(self) -> tuple[str, str]:
        title = " ".join("".join(self.title_parts).split()).strip()
        raw = "".join(self.chunks)
        lines = [line.strip() for line in raw.splitlines()]
        compact = re.sub(r"\n{3,}", "\n\n", "\n".join(line for line in lines if line))
        return title, compact.strip()


def html_to_markdown(html_text: str) -> tuple[str, str]:
    parser = _SimpleHTMLToMarkdown()
    parser.feed(html_text)
    return parser.result()


def _is_allowed_content_type(content_type: str) -> bool:
    ct = content_type.strip().lower()
    if not ct:
        return True
    return ct.startswith("text/") or ct in ALLOWED_CONTENT_TYPES


@dataclass
class FetchResult:
    canonical_url: str
    domain: str
    source_type: str
    title: str
    content_md: str
    fetch_status: str
    http_status: int
    bytes_recv: int


def fetch_url(
    raw_url: str,
    *,
    timeout: float = 12.0,
    audit_cb: Callable[..., None] | None = None,
) -> FetchResult:
    canonical, domain = canonicalize_url(raw_url)
    assert_ssrf_safe(canonical)
    source_type = detect_source_type(domain, canonical)

    req = urllib.request.Request(
        canonical,
        headers={
            "User-Agent": "OmniKeep/0.1 (+https://github.com/b40609/omnikeep-muse)",
            "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9",
            "Accept-Encoding": "gzip",
        },
        method="GET",
    )

    class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req_, fp, code, msg, headers, newurl):
            resolved = urllib.parse.urljoin(req_.full_url, newurl)
            parsed_new = urllib.parse.urlsplit(resolved)
            if parsed_new.scheme.lower() not in ("http", "https"):
                raise SSRFError(f"SSRF blocked redirect scheme: {parsed_new.scheme}")
            assert_ssrf_safe(resolved)
            return super().redirect_request(req_, fp, code, msg, headers, resolved)

    opener = urllib.request.build_opener(_GuardedRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            content_type = resp.headers.get_content_type() if resp.headers else ""
            if not _is_allowed_content_type(content_type):
                raise ValueError(f"Unsupported Content-Type: {content_type}")

            raw_data = resp.read(MAX_FETCH_BYTES + 1)
            if len(raw_data) > MAX_FETCH_BYTES:
                raw_data = raw_data[:MAX_FETCH_BYTES]

            final_url = resp.geturl() or canonical
            final_canonical, final_domain = canonicalize_url(final_url)
            final_source_type = detect_source_type(final_domain, final_canonical)

            if audit_cb:
                audit_cb(
                    domain=final_domain,
                    method="GET",
                    bytes_recv=len(raw_data),
                    http_status=status,
                    purpose="fetch_url",
                )

            encoding = (resp.headers.get("Content-Encoding") or "").lower().strip() if resp.headers else ""
            if encoding == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(raw_data)) as gz:
                    data = gz.read(MAX_FETCH_BYTES + 1)
                    if len(data) > MAX_FETCH_BYTES:
                        data = data[:MAX_FETCH_BYTES]
            else:
                data = raw_data

            charset = (resp.headers.get_content_charset() if resp.headers else None) or "utf-8"
            try:
                text = data.decode(charset, errors="replace")
            except LookupError:
                text = data.decode("utf-8", errors="replace")

            ct_lower = (content_type or "").lower()
            if ct_lower in ("text/plain", "application/json"):
                title, md = final_domain, text.strip()
            else:
                title, md = html_to_markdown(text)

            return FetchResult(
                canonical_url=final_canonical,
                domain=final_domain,
                source_type=final_source_type,
                title=title or final_domain,
                content_md=md,
                fetch_status="fetched" if md else "fetch_blocked",
                http_status=status,
                bytes_recv=len(raw_data),
            )
    except (SSRFError, ValueError):
        raise
    except urllib.error.HTTPError as err:
        if audit_cb:
            audit_cb(
                domain=domain,
                method="GET",
                bytes_recv=0,
                http_status=err.code,
                purpose="fetch_url",
            )
        f_status = "fetch_blocked" if err.code in (401, 403, 429, 451) else "fetch_failed"
        return FetchResult(
            canonical_url=canonical,
            domain=domain,
            source_type=source_type,
            title=domain,
            content_md="",
            fetch_status=f_status,
            http_status=err.code,
            bytes_recv=0,
        )
    except (urllib.error.URLError, OSError, TimeoutError, gzip.BadGzipFile):
        return FetchResult(
            canonical_url=canonical,
            domain=domain,
            source_type=source_type,
            title=domain,
            content_md="",
            fetch_status="fetch_failed",
            http_status=0,
            bytes_recv=0,
        )
