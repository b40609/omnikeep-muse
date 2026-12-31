"""Anonymous GETs and a fixed YouTube player query. No cookie jar, proxy, redirect or request replay."""

import http.client
import ipaddress
import json
import re
import socket
import ssl
import zlib
from contextlib import closing
from dataclasses import dataclass
from time import monotonic
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from keepcore.urls import canonical as normalize

import urllib3
from urllib3 import exceptions as http_error

LIMIT = 2 * 1024 * 1024
PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
OEMBED = re.compile(r"(?:^|/)oembed(?:[./;]|$)", re.I)
CHARSET = re.compile(r"""(?:^|;)\s*charset\s*=\s*["']?([a-z0-9._-]+)""", re.I)
BLOCKED = """
facebook.com fb.com fb.watch fb.me instagram.com instagr.am threads.net threads.com
x.com twitter.com t.co reddit.com redd.it tiktok.com youtube.com youtu.be youtube-nocookie.com
linkedin.com pinterest.com snapchat.com weibo.com xiaohongshu.com xhslink.com bsky.app
rsshub.app rsshub.org fxtwitter.com vxtwitter.com fixupx.com twitfix.com fxembed.com
""".split()


class Failure(Exception):
    def __init__(self, code: str, status: int | None = None, *, retry_after="", location=""):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.location = location


def canonical(raw: str) -> str:
    try:
        return normalize(raw)
    except ValueError as exc:
        raise Failure("invalid_url") from exc


def initial_https(url: str) -> str:
    """Upgrade an initial public URL, never a redirect or a nonstandard port."""
    parts = urlsplit(canonical(url))
    if parts.scheme == "http" and parts.port is None:
        parts = parts._replace(scheme="https")
    return parts.geturl()


def destination(url: str) -> str:
    u = urlsplit(canonical(url))
    host = u.hostname or ""
    if any(host == name or host.endswith("." + name) for name in BLOCKED):
        raise Failure("link_only")
    if (
        u.scheme != "https"
        or u.port is not None
        or "." not in host
        or host.endswith((".local", ".internal", ".localhost"))
    ):
        raise Failure("network_policy")
    if OEMBED.search(unquote(u.path)) or any(
        key.casefold() == "oembed"
        or (key.casefold() in {"format", "output", "type", "action", "rest_route"} and OEMBED.search(value))
        for key, value in parse_qsl(u.query, keep_blank_values=True)
    ):
        raise Failure("embed_only")
    return host


def resolve(host: str) -> tuple[str, ...]:
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(str(a[4][0])) for a in addresses]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback for ip in ips):
        raise Failure("network_policy")
    # Only consider the other family from this same, fully vetted DNS answer.
    first = ips[0]
    alternate = next((ip for ip in ips if ip.version != first.version), None)
    return (str(first), str(alternate)) if alternate else (str(first),)


@dataclass(frozen=True)
class Page:
    status: int
    mime: str = ""
    data: bytes = b""
    etag: str = ""
    modified: str = ""
    charset: str = ""


XML_ENCODING = re.compile(rb"""^<\?xml\s+[^?>]*?\bencoding\s*=\s*["']([a-zA-Z0-9._-]+)["']""")


# Only dispatch known codecs. HTML maps Latin-1 labels to Windows-1252,
# whereas an XML declaration of ISO-8859-1 denotes actual Latin-1.
LEGACY_CODECS = {
    "big5": "cp950",
    "big-5": "cp950",
    "cp950": "cp950",
    "gbk": "gbk",
    "gb2312": "gbk",
    "gb18030": "gb18030",
    "windows-1252": "cp1252",
    "cp1252": "cp1252",
    "shift_jis": "cp932",
    "shift-jis": "cp932",
    "shiftjis": "cp932",
    "sjis": "cp932",
    "cp932": "cp932",
}
LATIN1 = {"iso-8859-1", "iso8859-1", "latin1", "latin-1"}


def feed_bytes(data: bytes, charset: str = "") -> bytes:
    """Give Expat and feedparser the same strict UTF-8 transcoding before XML validation."""
    if data.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        return data
    declaration = XML_ENCODING.match(data, 0, 1024)
    if declaration:
        charset = declaration[1].decode("ascii")
    label = charset.casefold()
    codec = "latin-1" if label in LATIN1 else LEGACY_CODECS.get(label)
    if not codec:
        return data
    if declaration:
        data = data[: declaration.start(1)] + b"utf-8" + data[declaration.end(1) :]
    return data.decode(codec).encode("utf-8")


def fetch(url: str, etag: str = "", modified: str = "") -> Page:
    host = destination(url)
    return _get(url, host, etag, modified)


def _get(url: str, host: str, etag: str = "", modified: str = "", *, policy: bool = False) -> Page:
    headers = {"User-Agent": "OmniKeep-Draft/0.1"}
    for name, value in (("If-None-Match", etag), ("If-Modified-Since", modified)):
        if re.fullmatch(r"[ -~]{1,512}", value):
            headers[name] = value
    # Only the policy reader may consume non-storable rules. A pasted URL,
    # image or redirect to the same path is still subject to no-store.
    if policy and url != f"https://{host}/robots.txt":
        raise Failure("network_policy")
    handle = _policy_response if policy else _response
    return pinned_get(url, host, headers, handle)


def pinned_get(url, host, headers, handle):
    return _pinned_request(url, host, headers, handle)


def youtube_player(video_id):
    """The only POST. No pasted URL, session, playback flags or data from the watch page."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise Failure("unsupported_object")
    payload = {
        "context": {"client": {"clientName": "ANDROID", "clientVersion": "20.10.38", "hl": "en"}},
        "videoId": video_id,
    }
    headers = {"User-Agent": "OmniKeep-Draft/0.1", "Content-Type": "application/json"}
    return _pinned_request(PLAYER_URL, "www.youtube.com", headers, _response, body=json.dumps(payload).encode())


def _pinned_request(url, host, headers, handle, *, body=None):
    """Transport only. Callers must authorize the exact destination before each hop."""
    if body is not None and url != PLAYER_URL:
        raise Failure("network_policy")
    parts = urlsplit(canonical(url))
    if parts.scheme != "https" or parts.hostname != host or parts.port is not None:
        raise Failure("network_policy")
    path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    if parts.query:
        path += "?" + quote(parts.query, safe="/?:@!$&'()*+,;=-._~%")
    headers = {**headers, "Host": host, "Accept-Encoding": "identity"}
    try:
        end = monotonic() + 15
        ips = resolve(host)
        try:
            return _request(ips[0], host, path, headers, end, handle, body)
        except http_error.ConnectTimeoutError:
            # Includes urllib3 NewConnectionError. No HTTP response, TLS
            # failure, or interrupted body may trigger a second request.
            if len(ips) == 1:
                raise
            return _request(ips[1], host, path, headers, end, handle, body)
    except socket.gaierror as exc:
        raise Failure("dns") from exc
    except (http_error.SSLError, ssl.SSLError) as exc:
        raise Failure("tls") from exc
    except (http_error.TimeoutError, TimeoutError) as exc:
        raise Failure("timeout") from exc
    except http_error.ProtocolError as exc:
        raise Failure("truncated") from exc
    except (http_error.HTTPError, OSError, ValueError) as exc:
        raise Failure("transport") from exc


def _request(ip, host, path, headers, end, handle, body):
    remaining = end - monotonic()
    if remaining <= 0:
        raise Failure("timeout")
    if host == "embed.reddit.com":
        return _reddit_widget(ip, host, path, headers, end, handle)
    with urllib3.HTTPSConnectionPool(
        ip,
        port=443,
        server_hostname=host,
        assert_hostname=host,
        cert_reqs=ssl.CERT_REQUIRED,
        timeout=urllib3.Timeout(connect=5, read=8, total=remaining),
    ) as pool:
        with pool.urlopen(
            "GET" if body is None else "POST", path, body=body, headers=headers, redirect=False, retries=False,
            preload_content=False, decode_content=False,
        ) as r:
            return handle(r, headers, end)


def _reddit_widget(ip, host, path, headers, end, handle):
    """One stdlib HTTPS request. Pin the TCP peer, keep the original TLS hostname."""
    class Pinned(http.client.HTTPSConnection):
        def connect(self):
            # HTTPConnection assigns this hook in __init__. Leave certificate
            # validation and SNI to the standard HTTPSConnection implementation.
            self._create_connection = lambda address, *a, **kw: socket.create_connection((ip, 443), *a, **kw)
            super().connect()

    try:
        with closing(Pinned(host, timeout=min(5, end - monotonic()))) as connection:
            connection.request(
                "GET", path, headers={"Host": host, "User-Agent": headers["User-Agent"], "Connection": "close"}
            )
            with connection.getresponse() as response, urllib3.HTTPResponse(
                body=response, original_response=response, headers=urllib3.HTTPHeaderDict(response.getheaders()),
                status=response.status, preload_content=False, decode_content=False,
            ) as reader:
                return handle(reader, headers, end)
    except http.client.HTTPException as exc:
        raise Failure("truncated") from exc


def _brotli_chunk(decoder, chunk, data, limit):
    import brotli

    # Brotli can retain output even after consuming the entire input buffer.
    # Drain in bounded pieces and reject excess before appending it.
    try:
        while True:
            bound = min(65536, limit + 1 - len(data))
            part = decoder.process(chunk, output_buffer_limit=bound)
            if len(data) + len(part) > limit:
                raise Failure("too_large", 200)
            data.extend(part)
            if decoder.is_finished() or (decoder.can_accept_more_data() and len(part) < bound):
                return
            chunk = b""
    except brotli.error as exc:
        raise Failure("encoding", 200) from exc


def _policy_response(r, headers, end):
    return _response(r, headers, end, storable=False)


def _response(r, headers, end, *, storable=True):
    if r.status == 304 and ("If-None-Match" in headers or "If-Modified-Since" in headers):
        return Page(304)
    if r.status != 200:
        code = {
            401: "auth",
            403: "forbidden",
            404: "gone",
            410: "gone",
            429: "rate_limited",
            451: "restricted",
            206: "truncated",
            304: "unexpected_304",
            408: "timeout",
        }.get(r.status)
        if not code:
            code = "redirect" if 300 <= r.status < 400 else "upstream" if r.status >= 500 else "http_error"
        raise Failure(
            code,
            r.status,
            retry_after=r.headers.get("Retry-After", "")[:128],
            location=r.headers.get("Location", "")[:8193],
        )
    data, _ = read_body(r, end, LIMIT, storable=storable)
    content_type = r.headers.get("Content-Type", "")
    charset = CHARSET.search(content_type)
    return Page(
        200,
        content_type.partition(";")[0].strip().lower(),
        data,
        r.headers.get("ETag", ""),
        r.headers.get("Last-Modified", ""),
        charset[1].lower() if charset else "",
    )


def read_body(r, end, limit: int, *, storable=True) -> tuple[bytes, int]:
    """Read one 200 response within both wire and decoded byte limits, storable unless told otherwise."""
    if storable and "no-store" in r.headers.get("Cache-Control", "").lower():
        raise Failure("no_store", 200)
    if storable and re.search(r"\b(?:noarchive|nosnippet)\b", r.headers.get("X-Robots-Tag", ""), re.I):
        raise Failure("no_store", 200)
    encoding = r.headers.get("Content-Encoding", "").strip().lower() or "identity"
    if r.length_remaining is not None and r.length_remaining > limit:
        raise Failure("too_large", 200)

    # Some origins ignore Accept-Encoding: identity. Bound both the wire
    # bytes and decoded content. Don't accept stacked or unfinished streams.
    decoder = br = None
    if encoding in ("gzip", "x-gzip", "deflate"):
        decoder = zlib.decompressobj(zlib.MAX_WBITS + (0 if encoding == "deflate" else 16))
    elif encoding == "br":
        import brotli

        br = brotli.Decompressor()
    elif encoding != "identity":
        raise Failure("encoding", 200)
    data = bytearray()
    received = 0
    while chunk := r.read1(min(65536, limit + 1 - received), decode_content=False):
        received += len(chunk)
        if received > limit:
            raise Failure("too_large", 200)
        if decoder:
            try:
                chunk = decoder.decompress(chunk, limit + 1 - len(data))
            except zlib.error as exc:
                raise Failure("encoding", 200) from exc
            if decoder.unused_data:
                raise Failure("encoding", 200)
        if br:
            if br.is_finished():
                raise Failure("encoding", 200)
            _brotli_chunk(br, chunk, data, limit)
        else:
            data.extend(chunk)
        if len(data) > limit:
            raise Failure("too_large", 200)
        if monotonic() > end:
            raise Failure("timeout", 200)
    if r.length_remaining or (decoder and not decoder.eof) or (br and not br.is_finished()):
        raise Failure("truncated", 200)
    return bytes(data), received
