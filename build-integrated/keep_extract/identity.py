"""Compare public article declarations and HTTPS aliases without rewriting stored URLs."""

import re
from urllib.parse import unquote, urljoin, urlsplit

from keepcore.urls import LANGUAGE, encoded_key, path_key
from .net import Failure, canonical


def article_query(query: str) -> list[str]:
    if not query:
        return []
    return [
        part
        for part in encoded_key(query).split("&")
        if not re.fullmatch(r"utm_[a-z0-9_]+|fbclid|gclid", part.partition("=")[0], re.I | re.ASCII)
    ]


def article_identity(url: str) -> str:
    """Keep the values, order and multiplicity of functional parameters."""
    url_parts = urlsplit(canonical(url))
    query = "&".join(article_query(url_parts.query))
    return url_parts._replace(path=path_key(url_parts.path), query=query, fragment="").geturl()


def desktop_alias(mobile: str, desktop: str) -> bool:
    """One mobile or AMP prefix, or the language-preserving Wikipedia form."""
    if mobile.startswith(("m.", "mobile.", "amp.")):
        host = mobile.partition(".")[2]
        return (
            "." in host and not host.startswith(("m.", "mobile.", "amp.", "www.")) and desktop in (host, "www." + host)
        )
    wiki = re.fullmatch(r"([a-z][a-z0-9-]*)\.m\.wikipedia\.org", mobile)
    return bool(wiki and desktop == wiki[1] + ".wikipedia.org")


def alias_hosts(left, right):
    if left.scheme != "https" or right.scheme != "https" or left.port is not None or right.port is not None:
        return False
    www = left.netloc.removeprefix("www.") == right.netloc.removeprefix("www.")
    return left.netloc != right.netloc and (www or desktop_alias(left.netloc, right.netloc))


def www_redirect(source, target, *, status: int | None = 301):
    """A 302 can change an HTTPS alias, never bind a new permalink."""
    left, right = urlsplit(canonical(source)), urlsplit(canonical(target))
    if status not in (301, 302, 308):
        return False
    return alias_hosts(left, right) and matches_article_fields(right, left)


def wordpress_post_id(parts) -> str:
    """A single post selector plus only fields that metadata may omit."""
    if parts.path != "/":
        return ""
    fields = article_query(parts.query)
    post = next((field for field in fields if re.fullmatch(r"p=[1-9][0-9]*", field)), "")
    return post[2:] if post and matches_query([post], fields) else ""


def wordpress_post(parts) -> bool:
    return bool(wordpress_post_id(parts))


POST_DATE = r"[0-9]{4}/(?:0[1-9]|1[0-2])/(?:(?:0[1-9]|[12][0-9]|3[01])/)?"
POST_SLUG = re.compile(r"[\w-]+(?:(?<=\d)\.(?=\d)[\w-]+)*")
WP_RESERVED = {
    "login", "signin", "sign-in", "register", "account", "subscribe", "feed", "wp-login", "wp-admin",
    "wp-json", "wp-content", "wp-includes", "archives", "category", "author", "tag", "search", "page",
}


def wordpress_redirect(source: str, target: str, status: int | None) -> bool:
    """Only the publisher's permanent response can bind a post ID to a slug."""
    if status not in (301, 308):
        return False
    left, right = urlsplit(canonical(source)), urlsplit(canonical(target))
    if left.scheme != "https" or right.scheme != "https" or left.port is not None or right.port is not None:
        return False
    if left.netloc.removeprefix("www.") != right.netloc.removeprefix("www."):
        return False
    post_id = wordpress_post_id(left)
    if not post_id:
        return False
    # The selector becomes the path. A retained share field must still be
    # present in the original query with the same value, order and count.
    shares = [field for field in article_query(left.query) if field != "p=" + post_id]
    if not matches_query(article_query(right.query), shares):
        return False
    if right.path.startswith("/archives/"):
        return right.path.removesuffix("/") == "/archives/" + post_id
    post = re.fullmatch(
        rf"/(?:(?:blog/)?({POST_DATE})|([^/]+(?:/[^/]+)?)/)?([^/]+)/?",
        right.path,
    )
    if not post:
        return False
    for segment in post[2].split("/") if post[2] else ():
        category = unquote(segment).casefold()
        if not re.fullmatch(r"[^\W\d_][\w-]+", category) or category in WP_RESERVED:
            return False
    slug = unquote(post[3]).removesuffix(".html")
    # Only the final slug may carry an HTML suffix. Check the stem too.
    if not POST_SLUG.fullmatch(slug):
        return False
    return slug.casefold() not in WP_RESERVED and (bool(post[1]) or any(c.isalpha() for c in slug))


def same_article(source, target):
    """Keep strict identities for feed permalinks and non-article declarations."""
    left, right = urlsplit(article_identity(source)), urlsplit(article_identity(target))
    return left == right or (alias_hosts(left, right) and left._replace(netloc=right.netloc) == right)


# Only known (name, value) pairs or opaque share identifiers may be omitted.
# Never decode an entire query, turn "+" into a space, or sort duplicate keys.
SHARE_VALUES = {
    "ref": {"hn", "hackernews", "rss", "newsletter", "twitter", "reddit", "producthunt", "email", "substack",
            "facebook", "x", "dailydev"},
    "source": {"rss", "newsletter", "share", "copy_link"},
    "s": {"20", "21", "46"},
    "openexternalbrowser": {"1"},
}
SHARE_IDS = {"si", "mc_cid", "mc_eid", "msclkid", "srsltid", "twclid", "gbraid", "wbraid", "mibextid"}
X_SHARE_CODES = SHARE_VALUES["s"] | {"09", "12", "19", "61"}
OPAQUE = re.compile(r"[a-zA-Z0-9_-]+")


def metadata_query(query: str) -> list[str]:
    fields = []
    for field in article_query(query):
        if not field:
            continue
        name, _, value = field.partition("=")
        if name.lower() in {"igsh", "_hsenc"}:
            # Only allow Base64 padding at the end of these two values.
            value = value.replace("%3D", "=")
            if valid_padded_id(value):
                field = name + "=" + value
        fields.append(field)
    return fields


def valid_padded_id(value: str) -> bool:
    data = value.rstrip("=")
    return len(value) - len(data) <= 2 and bool(OPAQUE.fullmatch(data))


def share_field(field: str) -> bool:
    name, _, value = field.partition("=")
    name = name.lower()
    if name == "igsh":
        return valid_padded_id(value)
    if name in SHARE_IDS:
        return bool(OPAQUE.fullmatch(value))
    if name in {"ck_subscriber_id", "_hsmi"}:
        return value.isascii() and value.isdecimal()
    if name == "gi":
        return bool(re.fullmatch("[0-9a-fA-F]{12}", value)) and not value.isdecimal()
    if name == "source" and value.startswith("post_page-----"):
        return bool(re.fullmatch("post_page-----[a-zA-Z0-9][a-zA-Z0-9_-]*", value))
    return value.lower() in SHARE_VALUES.get(name, ())


def share_pair(first: str, second: str) -> bool:
    if first.startswith("r=") and second == "triedRedirect=true":
        # Outside a post route, a lone referral key may select a resource.
        return bool(re.fullmatch("[a-z0-9]+", first[2:])) and not first[2:].isdecimal()
    share, opaque = first, second
    if share.startswith("t="):
        share, opaque = opaque, share
    if not share.startswith("s=") or share[2:] not in X_SHARE_CODES or not opaque.startswith("t="):
        return False
    value = opaque[2:]
    return bool(OPAQUE.fullmatch(value)) and not value.isdecimal()


def newsletter_path(path: str) -> bool:
    # Decode only a single slug, after matching the literal path separators.
    # Version dots are allowed in the stem, only HTML as a file suffix.
    post = re.fullmatch(rf"/(?:(?:posts|blog|p)/|{POST_DATE})?([^/]+)/?", path)
    return bool(post and POST_SLUG.fullmatch(unquote(post[1]).removesuffix(".html")))


def medium_custom_post(parts) -> bool:
    """A custom publication must also have Medium's single-slug post ID."""
    return (
        parts.scheme == "https"
        and parts.port is None
        and ".medium.com." not in "." + parts.netloc
        and bool(re.fullmatch(r"/[\w-]+-[0-9a-f]{12}/?", unquote(parts.path)))
    )


def newsletter_omissions(target, names, kept, article):
    """Treat identifying fields as a group. Unknown or partial groups must match exactly."""
    omitted = set()

    def unique(name, pattern):
        return names.count(name) == 1 and re.fullmatch(pattern, target[names.index(name)])

    if unique("_hsmi", r"_hsmi=[0-9]+") and unique("_hsenc", r"_hsenc=[a-zA-Z0-9_-]+={0,2}"):
        if "_hsenc" not in kept:
            omitted.add(names.index("_hsenc"))
    if article is None:
        return omitted
    if "hl" not in kept and unique("hl", "hl=" + LANGUAGE.pattern):
        omitted.add(names.index("hl"))
    if "_bhlid" not in kept and unique("_bhlid", r"_bhlid=[a-zA-Z0-9_-]{1,128}"):
        omitted.add(names.index("_bhlid"))
    host, path = article.netloc, article.path
    medium = path != "/" and (host == "medium.com" or host.endswith(".medium.com"))
    if medium or medium_custom_post(article):
        if "source" not in kept and (
            unique("source", r"source=rss(?:-[0-9a-f]{12}------2|----[0-9a-f]{12}---4)")
            or (medium and unique("source", r"source=(?:friends_link|collection_home)"))
        ):
            omitted.add(names.index("source"))
        if "sk" not in kept and unique("sk", r"sk=[0-9a-fA-F]{32}"):
            omitted.add(names.index("sk"))
    if "ref" not in kept and unique("ref", r"ref=[a-z0-9]+(?:-[a-z0-9]+)*-newsletter") and newsletter_path(path):
        omitted.add(names.index("ref"))
    # Custom Substack domains use the same single-slug post route.
    if re.fullmatch(r"/p/[a-zA-Z0-9_-]+/?", path) and ".substack.com." not in "." + host:
        # Post links may interleave referral fields with the publication fields.
        referral = {"r": r"r=[0-9]*[a-z][a-z0-9]*", "triedredirect": "triedRedirect=true"}
        present = referral.keys() & set(names)
        if present.isdisjoint(kept) and all(unique(key, referral[key]) for key in present):
            omitted.update(names.index(key) for key in present)
        mail = {"publication_id", "post_id", "isfreemail"}
        if (
            mail.isdisjoint(kept)
            and unique("publication_id", r"publication_id=[1-9][0-9]*")
            and unique("post_id", r"post_id=[1-9][0-9]*")
            and unique("isfreemail", r"isFreemail=(?:true|false)")
        ):
            omitted.update(names.index(key) for key in mail)
    return omitted


def matches_query(declared: list[str], target: list[str], *, article=None) -> bool:
    """Ordered subsequence, permitting omissions only from the incoming URL."""
    # Outside newsletter routes, paired fields must be unique and adjacent.
    # A partial declaration cannot silently drop its partner.
    names = [field.partition("=")[0].lower() for field in target]
    kept = {field.partition("=")[0].lower() for field in declared}
    # Distinct known referrers may be chained. A duplicated pair must
    # survive the declaration with its original multiplicity.
    repeated = set()
    for key in ("ref", "source"):
        values = [field.casefold() for name, field in zip(names, target, strict=True) if name == key]
        if len(set(values)) != len(values):
            repeated.add(key)
    omitted = newsletter_omissions(target, names, kept, article)
    for keys in ({"s", "t"}, {"r", "triedredirect"}):
        positions = [i for i, name in enumerate(names) if name in keys]
        if len(positions) != 2 or not keys.isdisjoint(kept):
            continue
        first, last = positions
        if last == first + 1 and share_pair(target[first], target[last]):
            omitted.update(positions)
    # In the presence of t, even s=20 must be kept or omitted with its partner.
    has_t = "t" in names
    required = iter(declared)
    expected = next(required, None)
    for i, field in enumerate(target):
        if i in omitted:
            continue
        if field == expected:
            expected = next(required, None)
        elif names[i] in repeated or (has_t and names[i] == "s") or not share_field(field):
            return False
    return expected is None


def metadata_path(path: str) -> str:
    # These slug characters only. Keep path separators, case, queries and feed IDs intact.
    return re.sub(r"%(?:28|29|40|2B|3A)", lambda m: chr(int(m[0][1:], 16)), path_key(path))


def matches_article_fields(hint, parts) -> bool:
    if metadata_path(hint.path) != metadata_path(parts.path):
        return False
    required, incoming = metadata_query(hint.query), metadata_query(parts.query)
    if parts.path == "/":
        # A WordPress query permalink identifies an article even at the root.
        ids = [field for field in incoming if field.partition("=")[0].lower() == "p"]
        if len(ids) != 1 or not re.fullmatch("p=[1-9][0-9]*", ids[0]):
            return required == incoming
    return matches_query(required, incoming, article=parts)


def matches_metadata(declared: str, target: str) -> bool:
    hint, parts = urlsplit(canonical(declared)), urlsplit(canonical(target))
    if hint.scheme == "http" and parts.scheme == "https":
        if hint.port is not None or parts.port is not None:
            return False
        # An old declaration can also use the one www alias accepted below.
        # This is never a request destination.
        hint = hint._replace(scheme="https")
    # A declaration can name either variant. The request itself is one-way.
    same_origin = hint.scheme == parts.scheme and hint.netloc == parts.netloc
    return (same_origin or alias_hosts(hint, parts) or alias_hosts(parts, hint)) and matches_article_fields(hint, parts)


def matching_og(values, target, base="", *, article=True):
    try:
        origin = urljoin(target, base.strip())
        compare = matches_metadata if article else same_article
        return all(compare(urljoin(origin, value.strip()), target) for value in values if value.strip())
    except (Failure, ValueError):
        return False
