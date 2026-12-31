"""Use the public player record for this video only. No script execution or session replay."""

import json
import math
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from keepcore.db import decode
from . import net
from .net import Failure, canonical
from .parse import trusted

PLAYER = re.compile(r"^\s*(?:var\s+)?ytInitialPlayerResponse\s*=\s*")


def player(tree, obj, title):
    records = []
    for script in tree.xpath("//script[not(@src)]/text()"):
        match = PLAYER.match(script)
        if match:
            data, _ = json.JSONDecoder().raw_decode(script, match.end())
            records.append(data)
    if len(records) != 1:
        raise Failure("transcript_required" if not records else "multiple_objects")
    return _player_record(records[0], obj, title)


def _player_record(item, obj, title):
    details = item.get("videoDetails", {})
    if item.get("error") or item.get("playabilityStatus", {}).get("status") != "OK" or any(
        details.get(key) for key in ("isPrivate", "isUnpluggedCorpus", "isLive", "isUpcoming")
    ):
        raise Failure("restricted")
    if details.get("videoId") != obj.key or trusted(details.get("title", "")) != title:
        raise Failure("identity_mismatch")
    tracks = item.get("captions", {}).get("playerCaptionsTracklistRenderer", {}).get("captionTracks", [])
    return details, tracks


def _track_url(track, obj):
    link = canonical(track["baseUrl"])
    u = urlsplit(link)
    params = parse_qs(u.query, keep_blank_values=True, max_num_fields=64)
    lang = track.get("languageCode", "")
    if (
        u.scheme != "https"
        or u.netloc != "www.youtube.com"
        or u.path != "/api/timedtext"
        or u.fragment
        or params.get("v") != [obj.key]
        or params.get("lang") != [lang]
        or track.get("kind", "") not in {"", "asr"}
        or params.get("kind", [""]) != [track.get("kind", "")]
        or not re.fullmatch(r"[a-zA-Z-]{2,24}", lang)
        or any(k.casefold() in {"tlang", "access_token", "api_key"} for k in params)
    ):
        raise Failure("identity_mismatch")
    return link


def _srv3(body):
    for cue in body:
        if cue.tag == "w" and not len(cue) and not (cue.text or "").strip():
            continue  # Window positioning.
        if cue.tag != "p" or any(part.tag != "s" or len(part) for part in cue):
            raise Failure("invalid_captions")
        text = "".join(cue.itertext()).strip()
        if not text and cue.get("a") == "1" and not len(cue):
            continue  # An ASR line break, sometimes without a duration.
        start, length = cue.get("t", ""), cue.get("d", "")
        if not re.fullmatch(r"[0-9]{1,8}", start) or not re.fullmatch(r"[0-9]{1,8}", length):
            raise Failure("invalid_captions")
        yield int(start) / 1000, int(length) / 1000, text


def _cues(root):
    if root.tag == "timedtext" and root.get("format") == "3":
        if [node.tag for node in root] not in (["body"], ["head", "body"]):
            raise Failure("invalid_captions")
        yield from _srv3(root[-1])
    elif root.tag == "transcript":
        for cue in root:
            if cue.tag != "text" or len(cue):
                raise Failure("invalid_captions")
            yield float(cue.get("start", "nan")), float(cue.get("dur", "nan")), unescape(cue.text or "").strip()
    else:
        raise Failure("invalid_captions")


def transcript(page, duration):
    if not page.data.strip():
        raise Failure("empty_captions")
    if page.mime not in {"text/xml", "application/xml"}:
        raise Failure("unsupported_type")
    try:
        root = ElementTree.fromstring(page.data, forbid_dtd=True)
    except (DefusedXmlException, ParseError) as exc:
        raise Failure("invalid_captions") from exc
    if not 0 < duration <= 14_400:
        raise Failure("incomplete_post")
    lines = []
    last = -1.0
    end = 0.0
    for start, length, text in _cues(root):
        if (
            len(lines) >= 20_000 or not text or not math.isfinite(start + length)
            or not 0 <= start <= duration or start < last or length <= 0 or start + length > duration + 3
        ):
            raise Failure("incomplete_post")
        if start - end > 30:
            raise Failure("incomplete_post")
        lines.append(text)
        last = start
        end = max(end, start + length)
    if len(lines) < 2 or duration - end > min(30, duration * 0.15):
        raise Failure("incomplete_post")
    return "\n".join(lines), len(lines)


def _same_language(tracks, language):
    selected = {}
    for track in tracks:
        if track.get("languageCode") == language:
            selected.setdefault(track.get("kind", ""), track)
    return selected


def _alternate_tracks(client, obj, title, details):
    page = client._read(net.PLAYER_URL, player_id=obj.key)
    if page.mime != "application/json":
        raise Failure("unsupported_type")
    other, tracks = _player_record(decode(page.data), obj, title)
    if other.get("channelId") != details["channelId"] or other.get("lengthSeconds") != details["lengthSeconds"]:
        raise Failure("identity_mismatch")
    return tracks


def public_track(client, obj, title, details, tracks, source):
    if not tracks:
        raise Failure("transcript_required")
    duration = int(details["lengthSeconds"])
    if not 0 < duration <= 14_400:
        raise Failure("incomplete_post")
    # Prefer publisher captions. Never ask for a translation or mix partial tracks.
    track = min(tracks, key=lambda t: (t.get("kind") == "asr", t.get("languageCode") != "en"))
    link = _track_url(track, obj)
    language = source["caption_language"] = track["languageCode"]
    page = client._read(link)
    if page.data.strip():
        text, count = transcript(page, duration)
        return text, {"caption_source": "watch", "caption_kind": track.get("kind") or "manual", "caption_count": count}

    # Only a successful but empty response allows the second, fixed same-site query.
    if not isinstance(details.get("channelId"), str) or not details["channelId"].strip():
        raise Failure("empty_captions")
    source["watch_caption_reason"] = "empty_captions"
    alternatives = _alternate_tracks(client, obj, title, details)
    # At most one publisher track and one automatic track, both advertised on the watch page.
    advertised = _same_language(tracks, language)
    available = _same_language(alternatives, language)
    for kind in ("", "asr"):
        if kind not in advertised or kind not in available:
            continue
        if advertised[kind] is not track:
            _track_url(advertised[kind], obj)
        if advertised[kind].get("vssId") != available[kind].get("vssId"):
            raise Failure("identity_mismatch")
        url = _track_url(available[kind], obj)
        if url == link:
            continue
        page = client._read(url)
        try:
            text, count = transcript(page, duration)
        except Failure as exc:
            if exc.code not in {"empty_captions", "incomplete_post"}:
                raise
            source["caption_retry_reason"] = exc.code
            continue
        return text, {"caption_source": "youtubei", "caption_kind": kind or "manual", "caption_count": count}
    raise Failure(source.get("caption_retry_reason", "empty_captions"))
