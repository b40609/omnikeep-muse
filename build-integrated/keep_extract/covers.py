"""Offline cover checks. A candidate is never permission to fetch, cache or display."""

import re
from collections.abc import Mapping, Sequence

from .net import LIMIT

FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
REPO = r"/[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}(?:/|$))[A-Za-z0-9_.-]+"


def candidate_url(
    target: str,
    kind: str,
    og_urls: Sequence[str],
    canonicals: Sequence[str],
    images: Sequence[str],
    posters: Sequence[str | None],
) -> str | None:
    """Use exact declarations, including one poster slot per video (even when absent)."""
    if tuple(og_urls) != (target,) or tuple(canonicals) not in ((), (target,)) or len(images) != 1:
        return None
    image = images[0]
    if not image or max(len(target), len(image)) > 8192:
        return None
    # Match the whole URL so userinfo, alternate ports, queries and fragments cannot qualify.
    if kind in {"repo", "post"}:
        path = REPO if kind == "repo" else REPO + r"/issues/[1-9][0-9]*"
        match = re.fullmatch(r"https://github\.com(" + path + ")", target)
        if match and re.fullmatch(r"https://opengraph\.githubassets\.com/[a-f0-9]{64}" + re.escape(match[1]), image):
            return image
    elif kind == "video" and re.fullmatch(r"https://media\.ccc\.de/v/[\w-]+", target, re.ASCII):
        if tuple(posters) == (image,) and re.fullmatch(
            r"https://static\.media\.ccc\.de/media/(?:[\w-]+/)+[\w-]+_preview\.jpg", image, re.ASCII
        ):
            return image
    elif kind == "article" and re.fullmatch(r"https://web\.dev/articles/[a-z0-9-]+", target):
        path = target.removeprefix("https://web.dev")
        if image == f"https://web.dev/static{path}/image/thumbnail.png":
            return image
    return None


def verified_digest(candidate: str | None, image: Mapping, uses: Mapping[str, int]) -> str | None:
    """Require a trusted static-image decoder report and counts across *all* items in scope."""
    digest = image.get("sha256")
    width, height, size = (image.get(k) for k in ("width", "height", "size"))
    if (
        not candidate
        or image.get("url") != candidate
        or image.get("result") != "decoded"
        or image.get("http") != 200
        or image.get("animated", False) is not False
        or (image.get("format"), image.get("mime")) not in FORMATS.items()
        or type(width) is not int
        or type(height) is not int
        or type(size) is not int
        or not 0 < size <= LIMIT
        or min(width, height) < 180
        or width * height > 12_000_000
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
        or uses.get(digest) != 1
    ):
        return None
    return digest
