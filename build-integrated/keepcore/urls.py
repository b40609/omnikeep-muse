"""Canonical HTTP identity shared across authority, subscriptions, extraction and presentation.
Always retain the original string separately. Access policy is applied after normalization.
"""

import ipaddress
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit


LANGUAGE = re.compile("[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8}){0,2}")
CLIPBOARD_MARKS = "\ufeff\u200b\u200e\u200f\u2060"
SOCIAL_HOSTS = {
    "facebook": ("facebook.com", "fb.watch", "fb.com"),
    "instagram": ("instagram.com", "instagr.am"),
    "x": ("x.com", "twitter.com"),
    "youtube": ("youtube.com", "youtu.be"),
    "threads": ("threads.com", "threads.net"),
    "reddit": ("reddit.com", "redd.it"),
}


def social_platform(host: str) -> str:
    site = re.sub(r"^(?:www|m|mobile|old)\.", "", host)
    return next((key for key, aliases in SOCIAL_HOSTS.items() if site in aliases), "web")


def capture_site(host: str) -> str:
    """Public previews for all aliases of one platform use the same request budget."""
    aliases = SOCIAL_HOSTS.get(social_platform(host))
    return aliases[0] if aliases else host


def clipboard_text(text: str) -> str:
    """Discard padding only at paste boundaries. Wire URLs stay strict."""
    start, end = 0, len(text)
    while start < end and (text[start].isspace() or text[start] in CLIPBOARD_MARKS):
        start += 1
    while end > start and (text[end - 1].isspace() or text[end - 1] in CLIPBOARD_MARKS):
        end -= 1
    return text[start:end]


def paste_spellings(text: str) -> tuple[str, ...]:
    """Canonical replay key first, then possible literal pre-upgrade keys.

    Only decode runs of non-ASCII bytes. Never decode a delimiter, an
    escaped percent sign, the authority, a query or a fragment.
    """
    raw = clipboard_text(text)
    canonical(raw)
    path = urlsplit(raw).path
    if not path:
        return (raw,)
    start = raw.index("/", raw.index("://") + 3)
    prefix, suffix = raw[:start], raw[start + len(path):]
    escaped = encoded_key(path)
    try:
        literal = re.sub(r"(?:%[89A-F][0-9A-F])+", lambda m: unquote(m[0], errors="strict"), escaped)
    except UnicodeDecodeError:
        literal = path
    return tuple(dict.fromkeys((prefix + escaped + suffix, raw, prefix + literal + suffix)))


def pasted_url(text: str) -> str:
    """Compare UTF-8 path spellings without changing the stored link."""
    return paste_spellings(text)[0]


def encoded_key(value: str) -> str:
    """Compare literal Unicode and UTF-8 escapes without decoding delimiters."""
    escaped = re.sub(r"[^\x00-\x7f]+", lambda m: quote(m[0]), value)
    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m[0].upper(), escaped)


def feed_site(host: str) -> str:
    """One publisher prefix for embedded articles, redirects and refill budgets."""
    return re.sub(r"^(?:www|feeds?|rss)\.", "", host)


def path_key(path: str) -> str:
    """For publisher aliases only. Never rewrite stored URLs or entry IDs."""
    if path != "/" and path.endswith("/") and not path.endswith("//"):
        path = path[:-1]
    return encoded_key(path)


def canonical(raw: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > 8192
        or re.search(rf"[\s\\\x00-\x1f\x7f{CLIPBOARD_MARKS}]", raw)
    ):
        raise ValueError("invalid_url")
    try:
        u = urlsplit(raw)
        if u.scheme not in {"http", "https"} or not u.hostname or u.username is not None or "%" in u.hostname:
            raise ValueError("invalid_url")
        host = u.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host)}]"
        elif not host or not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ValueError("invalid_url")
        if u.port is not None and u.port != (443 if u.scheme == "https" else 80):
            host += f":{u.port}"
        return urlunsplit((u.scheme, host, u.path or "/", u.query, u.fragment))
    except ValueError as exc:
        raise ValueError("invalid_url") from exc
