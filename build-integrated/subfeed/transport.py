"""Opt-in transport for independently approved direct HTTPS environments only."""

import os
import re
from dataclasses import dataclass, field

from keep_extract import net

from .parser import Rejected, channel_feed
from .policy import HANDLE, Source, source


@dataclass(frozen=True)
class Reply:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    wire_bytes: int = 0
    channel: Source | None = None


def direct_https(src: Source, validators: dict[str, str], limit: int) -> Reply:
    """One authorized HTTPS request. The worker owns any subsequent redirect."""
    if any(os.getenv(k) or os.getenv(k.upper()) for k in ("https_proxy", "http_proxy", "all_proxy")):
        raise Rejected("proxy_required")
    if source(src.kind, src.url) != src:
        raise Rejected("invalid_endpoint")
    if limit < 1 or validators.keys() - {"If-None-Match", "If-Modified-Since"}:
        raise Rejected("invalid_request")
    if any(not v.isascii() or not v.isprintable() or len(v) > 1024 for v in validators.values()):
        raise Rejected("invalid_request")

    resolving = src.kind == "youtube-channel" and HANDLE.fullmatch(src.url) is not None

    def receive(response, headers, end):
        if response.status != 200:
            return Reply(response.status, dict(response.headers))
        if resolving:
            # Only public identity leaves this request. Discard the HTML,
            # cookies and validators even when the page would be cacheable.
            if response.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "text/html":
                raise net.Failure("wrong_channel", 200)
            if re.search(r"\b(?:noarchive|nosnippet)\b", response.headers.get("X-Robots-Tag", ""), re.I):
                raise net.Failure("no_store", 200)
            body, received = net.read_body(response, end, limit - 1, storable=False)
            try:
                channel = channel_feed(src, body)
            except Rejected as exc:
                # pinned_get maps ValueError (including Rejected) to a network failure.
                raise net.Failure("wrong_channel", 200) from exc
            return Reply(200, wire_bytes=max(received, len(body)), channel=channel)
        # A feed at the reservation boundary has always counted as truncated.
        body, received = net.read_body(response, end, limit - 1)
        return Reply(200, dict(response.headers), body, received)

    try:
        return net.pinned_get(src.url, src.host, {"User-Agent": "OmniKeep-SubDraft/1", **validators}, receive)
    except net.Failure as exc:
        reason = {"network_policy": "invalid_endpoint", "too_large": "truncated", "encoding": "unsupported_encoding"}
        if exc.code in reason or exc.code in {"truncated", "no_store", "wrong_channel"}:
            raise Rejected(reason.get(exc.code, exc.code)) from exc
        raise OSError("transport_error") from exc
