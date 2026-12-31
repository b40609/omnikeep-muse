"""Trusted Python boundary for one synthetic/private instance. No server or default network client."""

import base64
import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from keep_extract.identity import SHARE_VALUES
from keep_extract.net import Failure
from keepcore import db as core, sync, views
from keepcore.db import decode, encode, fields, ident, number, require
from keepcore.urls import LANGUAGE
from subfeed import signals, worker
from subfeed.store import transaction

from . import cards, dispatch, evidence
from .storage import FAILED, PENDING, UNRESOLVED, check_queued, verify_side

VM_ONLY = {"document", "analysis", "attachment"}
USER = (sync.ITEM - VM_ONLY - {"confirm_alias"}) | sync.PROFILE | {"discovery_request"}
COMMON = ("v", "intent_id", "stream", "action", "observed_ms")


def validate(i, trusted):
    require(isinstance(i, dict) and set(COMMON) <= i.keys(), "invalid_intent")
    number(i["v"], 1, 1)
    ident(i["intent_id"])
    number(i["observed_ms"])
    action, stream = ident(i["action"]), ident(i["stream"])
    if stream in {"core", "vm"}:
        fields(i, (*COMMON, "item_id", "base_rev", "value"), ("batch_id", "after_intent", "target", "base_event"))
        number(i["base_rev"], 0, 2**53 - 2)
        if "base_event" in i:
            require(i["base_rev"] and ident(i["base_event"]), "invalid_base")
        if i["item_id"] not in ("@profile", "@discovery"):
            ident(i["item_id"])
        require(action in (VM_ONLY if trusted else USER) and (stream == "vm") == trusted, "forbidden_action")
        if "batch_id" in i:
            ident(i["batch_id"])
            require(action in dispatch.FEEDBACK, "not_feedback")
        if "target" in i:
            require("batch_id" in i and action == "starred" and i["value"] is False, "unexpected_target")
            ident(i["target"])
        if "after_intent" in i:
            require(ident(i["after_intent"]) != i["intent_id"], "self_dependency")
        if action == "save":
            require(not i["item_id"].startswith("entry:"), "reserved_entry")
            fields(i["value"], (), ("url", "title", "kind", "note", "source"))
            require(not ident(i["value"].get("source", "user")).startswith("sub:"), "reserved_source")
    elif stream in {"promotion", "signal"}:
        fields(i, (*COMMON, "item_id", "batch_id", "candidate_revision"), ("target",))
        ident(i["item_id"])
        ident(i["batch_id"])
        number(i["candidate_revision"], 1)
        allowed = {"save"} if stream == "promotion" else {"exposure", "read", "like", "skip", "dislike", "retract"}
        require(action in allowed and ("target" in i) == (action == "retract"), "wrong_signal_stream")
        if "target" in i:
            ident(i["target"])
    elif stream == "source":
        if action == "subscribe":
            fields(i, (*COMMON, "kind", "target"))
            ident(i["kind"])
            core.string(i["target"], 2048)
        else:
            fields(i, (*COMMON, "source_id", "expected", "active", "epoch"))
            ident(i["source_id"])
            number(i["epoch"])
            require(action == "set_active" and type(i["expected"]) is bool and type(i["active"]) is bool)
    else:
        raise ValueError("unknown_stream")
    raw = encode(i)
    require(len(raw.encode()) <= 2_097_152, "intent_size")
    return raw


def public_share_url(url: str) -> bool:
    """Output retains every parameter. Allow only known public fields and values."""
    parts = urlsplit(url)
    if parts.fragment.startswith(":~:text="):
        # Only a single plain text directive. Encoded separators must not
        # smuggle additional fragment fields into the explicit share.
        text = unquote(parts.fragment.removeprefix(":~:text="))
        if not text.strip() or not re.fullmatch(r"[\w .,'’~+!?，。！？、：；（）()-]{1,512}", text):
            return False
    elif "=" in unquote(parts.fragment):
        return False
    seen = set()
    if not parts.query:
        return True
    for field in parts.query.split("&"):
        key, _, value = field.partition("=")
        key = key.lower()
        if key in seen:
            return False
        seen.add(key)
        if (key == "id" and parts.hostname == "news.ycombinator.com" and parts.path == "/item") or (
            key == "p" and parts.path in {"", "/"}
        ):
            valid = re.fullmatch("[1-9][0-9]{0,19}", value)
        elif key in {"lang", "hl"}:
            valid = LANGUAGE.fullmatch(value)
        elif key in {"ref", "source", "openexternalbrowser"}:
            valid = value.isascii() and value.lower() in SHARE_VALUES[key]
        elif key == "tab":
            valid = (parts.scheme == "https" and parts.netloc == "github.com" and value == "readme-ov-file"
                     and re.fullmatch(r"/[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/(?!\.{1,2}/?$)[a-zA-Z0-9_.-]{1,100}/?", parts.path))
        elif key in {"fbclid", "gclid"}:
            valid = re.fullmatch("[a-zA-Z0-9_-]{1,256}", value)
        elif key == "list":
            valid = re.fullmatch("[a-zA-Z0-9_-]{3,100}", value)
        elif key == "feature":
            valid = value == "shared"
        elif key == "t":
            valid = re.fullmatch(r"[0-9]{1,8}s?|(?=[0-9])(?:[0-9]{1,4}h)?(?:[0-9]{1,4}m)?(?:[0-9]{1,4}s)?", value)
        elif key == "si":
            valid = re.fullmatch("[a-zA-Z0-9_-]{1,64}", value)
        elif key == "v":
            valid = re.fullmatch("[a-zA-Z0-9._~-]{1,100}", value)
        elif key in {"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}:
            valid = re.fullmatch(r"[\w. ~+-]{1,100}", unquote(value))
        else:
            return False
        if not valid:
            return False
    if seen.intersection({"si", "t", "list", "feature"}):
        # Load extraction routes only for shares that need video identification.
        from keep_extract.routes import target as capture_target

        try:
            video = capture_target(url)
        except Failure:
            return False
        return video.platform == "youtube" and ("v" not in seen or parts.path == "/watch")
    return True


@dataclass
class VM:
    authority: sqlite3.Connection
    feed: sqlite3.Connection
    scope: dict
    frozen_source: tuple[sqlite3.Connection, list] | None = None

    def set_query_only(self, enabled):
        for connection in (self.authority, self.feed):
            connection.execute("PRAGMA query_only=ON" if enabled else "PRAGMA query_only=OFF")

    def check(self, *, write=False):
        binding = core.verify(self.authority, self.scope, read_only=not write)
        require(binding["mode"] == "live", "inactive_core")
        verify_side(self.feed, self.scope)
        return binding

    def read(self, method, **params):
        binding = self.check()
        require(method not in {"share", "download", "attachment"}, "explicit_output_required")
        result = views.read(self.authority, self.scope, method, **params)
        if method == "state":
            result["pending"] = self.pending()
            result["handoff_id"] = core.handoff_id(binding)
            result["unresolved_failures"] = self.feed.execute(
                f"SELECT count(*) FROM intents WHERE {UNRESOLVED}"
            ).fetchone()[0]
        return result

    def output(self, method, *, authorized=False, **params):
        self.check()
        require(authorized is True and method in {"share", "download", "attachment"}, "output_permission_required")
        data = views.read(self.authority, self.scope, method, **params)
        if method == "share":
            # Unknown query parameters require separate review. Do not silently strip them.
            require(public_share_url(data["url"]), "private_parameters")
        if method == "attachment":
            raw = base64.b64decode(data["base64"], validate=True)
            manifest = self.read("detail", id=params["id"])["attachments"]
            require(
                data["sha256"] == core.digest(raw)
                and {"name": data["name"], "sha256": data["sha256"], "bytes": len(raw)} in manifest,
                "bad_attachment",
            )
        return data

    def sources(self):
        self.check()
        return [
            {
                "source_id": r["id"],
                "active": bool(number(r["active"], 0, 1)),
                "gap": bool(number(r["gap"], 0, 1)),
                **{k: r[k] for k in ("kind", "status", "last_ok", "due", "failures")},
            }
            for r in self.feed.execute("SELECT id,kind,active,gap,status,last_ok,due,failures FROM sources ORDER BY id")
        ]

    def epoch(self, sid):
        self.check()
        return cards.epochs(self.feed).get(sid, 0)

    def tick(self, fetch, *, now=worker.clock, limits=None, maximum=10):
        self.check(write=True)
        limits = limits or worker.Limits()
        return worker.tick(self.feed, fetch, now=now, limits=limits, maximum=maximum, prepare=evidence.prepare_entry)

    def deck(self, batch_id, **options):
        self.check(write=True)
        return cards.deck(self, batch_id, **options)

    def excerpt(self, batch_id, item_id, revision):
        self.check()
        doc = cards.candidate(self.feed, batch_id, item_id, revision)
        require(not self._owned(item_id), "stale_candidate")
        return doc["excerpt"] if doc["rights"] == "excerpt" else ""

    def _owned(self, item):
        try:
            self.read("detail", id=item)
        except core.Invalid as exc:
            if str(exc) != "missing_item":
                raise
            return False
        return True  # Tombstones also prevent a candidate from reappearing.

    @property
    def destination(self):
        return core.sync_generation(core.verify(self.authority, self.scope, read_only=True))

    def submit(self, intent, *, destination=None, authorized=False) -> dict[str, Any]:
        """Queued clients must retain the independently obtained destination from before going offline."""
        return self._submit(intent, authorized=authorized, destination=destination)

    def enqueue(self, intent, *, destination) -> dict[str, Any]:
        """Pin a client operation to this verified private queue without delivering it."""
        require(destination == self.destination, "resync_required")
        return self._submit(intent, destination=destination, defer=True)

    def evidence(self, iid, item, rev, action, value, *, observed_ms) -> dict[str, Any]:
        """VM-only evidence/analysis/attachment producer. Not a Space intent."""
        return self._submit(
            dict(
                v=1,
                stream="vm",
                intent_id=iid,
                item_id=item,
                base_rev=rev,
                action=action,
                value=value,
                observed_ms=observed_ms,
            ),
            trusted=True,
        )

    def enrich(self, iid, item, rev, source_url, page, *, rights, observed_ms) -> dict[str, Any]:
        self.check(write=True)
        item_view = self.read("detail", id=item)
        try:
            doc = evidence.article(item_view, source_url, page, rights, observed_ms)
        except Failure as exc:
            return {"status": "not_applied", "reason": exc.code}
        return self.evidence(iid, item, rev, "document", doc, observed_ms=observed_ms)

    def _source(self, i, authorized):
        at = i["observed_ms"]
        if i["action"] == "subscribe":
            src = worker.subscribe(self.feed, i["kind"], i["target"], authorized=authorized, now=at)
            sid = src.source_id
            result = {"source": asdict(src)}
        else:
            sid = i["source_id"]
            current = next((r for r in self.sources() if r["source_id"] == sid), None)
            require(current and current["active"] == i["expected"] and self.epoch(sid) == i["epoch"], "stale_source")
            worker.set_active(self.feed, sid, i["active"], now=at, authorized=authorized)
            result = {}
        state = next(r for r in self.sources() if r["source_id"] == sid)
        return {"status": "applied", "state": state, "epoch": self.epoch(sid), **result}

    def _signal(self, i):
        batch, item, action = i["batch_id"], i["item_id"], i["action"]
        slot = cards.lookup(self.feed, batch, item)
        require(slot["revision"] == i["candidate_revision"], "stale_candidate")
        if action == "retract":
            # A later promotion does not move an earlier candidate vote into the core stream.
            # signals.record verifies the exact batch, item, target, observation time and liveness.
            require(not slot["saved"], "wrong_signal_stream")
        elif action != "exposure":
            require(not slot["saved"] and not self._owned(item), "wrong_signal_stream")
            cards.candidate(self.feed, batch, item, slot["revision"])
        elif not slot["saved"]:
            cards.candidate(self.feed, batch, item, slot["revision"])
        if action in signals.RETRACTABLE:
            # Two taps can carry different intent IDs. Return the original target so
            # one undo neutralizes the signal. Never redirect an undo to another batch.
            prior = self.feed.execute(
                """SELECT e.id,e.at FROM events e JOIN events view ON e.batch=view.batch AND e.item=view.item
                   WHERE e.batch=? AND e.item=? AND e.action=? AND view.action='exposure' AND view.at<=?
                   AND NOT EXISTS (SELECT 1 FROM events u WHERE u.target=e.id)
                   ORDER BY e.at DESC LIMIT 1""",
                (batch, item, action, i["observed_ms"]),
            ).fetchone()
            if prior:
                age = i["observed_ms"] - prior["at"]
                if action != "skip" or age < worker.DAY:
                    return {"status": "duplicate", "event_id": prior["id"]}
        eid = dispatch.event_id(i["intent_id"])
        try:
            status = signals.record(self.feed, eid, batch, item, action, i["observed_ms"], target=i.get("target"))
        except ValueError as exc:
            if str(exc) == "exposure_required":
                return {"status": "exposure_required"}
            if str(exc) in {"before_exposure", "not_planned", "already_exposed"}:
                return {"status": "refused", "reason": str(exc)}
            raise
        return {"status": status, "event_id": eid}

    def _submit(
        self, i, *, authorized=False, trusted=False, destination=None, recovering=False, defer=False
    ) -> dict[str, Any]:
        self.check(write=True)
        if destination is not None:
            require(destination == self.destination, "resync_required")
        raw = validate(i, trusted)
        i = decode(raw)
        iid, stream = i["intent_id"], i["stream"]
        require(not defer or stream == "core", "not_queueable")
        with transaction(self.feed):
            row = self.feed.execute("SELECT * FROM intents WHERE id=?", (iid,)).fetchone()
            pinned = self.destination
            if row:
                original = decode(row["original"])
                # Only a locally persisted row may carry this field. validate() rejects it on input.
                pinned = original.pop("_destination", None)
                require(encode(original) == raw, "intent_collision")
                if row["result"]:
                    cached = decode(row["result"])
                    cached.pop("_acknowledged", None)
                    return cached
                check_queued(self.authority, self.scope, row["original"])
            if not recovering and not trusted:
                # Legacy, immediate local calls are only valid on the original installation.
                restored = "activation" in core.verify(self.authority, self.scope).keys()
                if restored or destination is not None:
                    require(destination == self.destination, "resync_required")
                    if "base_event" not in i and (i.get("base_rev") or "after_intent" in i):
                        dispatch.check_parent(self.feed, i, pinned)
            # Recovery may replay a pinned generation, never a different edit at the same revision.
            if "base_event" in i:
                require(
                    i["base_event"] == sync.base_event(self.authority, i["item_id"], i["base_rev"]),
                    "resync_required",
                )
            if recovering:
                require(row and stream != "source", "not_recoverable")
            i["_destination"] = pinned
            if not row:
                self.feed.execute("INSERT INTO intents VALUES(?,?,NULL)", (iid, encode(i)))
            if defer:
                return {"status": "queued", "intent_id": iid}
            if stream in {"source", "signal"}:
                result = self._source(i, authorized) if stream == "source" else self._signal(i)
                if result["status"] != "exposure_required":
                    self.feed.execute("UPDATE intents SET result=? WHERE id=?", (encode(result), iid))
                return result
        try:
            result = dispatch.apply(self, i)
        except ValueError as exc:
            if str(exc) not in {"stale_candidate", "wrong_signal_stream", "not_planned", "event_size"}:
                raise
            result = {"status": "refused", "reason": str(exc)}
        if result["status"] != "retry_dependency":
            with transaction(self.feed):
                self.feed.execute("UPDATE intents SET result=? WHERE id=?", (encode(result), iid))
        return result

    def _pending(self, after_row=0):
        """Classify each intent once, including the two commits on either side of core delivery."""
        rows = self.feed.execute(PENDING, (number(after_row),))
        for row in rows:
            i = decode(row["original"])
            if i["stream"] == "source":
                # Source changes and their receipts normally commit in one transaction.
                yield row, "authorization_required"
            elif row["result"] or i["stream"] == "signal":
                yield row, "pending_reflection"
            elif (
                "after_intent" in i
                and not self.feed.execute(
                    "SELECT 1 FROM intents WHERE id=? AND result IS NOT NULL", (i["after_intent"],)
                ).fetchone()
            ):
                yield row, "waiting_dependency"
            else:
                step = self.feed.execute(
                    "SELECT step,receipt FROM dispatch WHERE intent=? ORDER BY seq DESC LIMIT 1", (row["id"],)
                ).fetchone()
                if not step or (step["receipt"] and step["step"] == "main" and i["stream"] == "promotion"):
                    yield row, "pending_dispatch"
                    continue
                eid = dispatch.event_id(row["id"], step["step"])
                record = self.authority.execute("SELECT receipt FROM inbox WHERE event_id=?", (eid,)).fetchone()
                if not record:
                    yield row, "pending_dispatch"
                elif not record[0]:
                    yield row, "waiting_dependency"
                else:
                    yield row, "pending_receipt"

    def pending(self):
        self.check()
        counts = dict(
            waiting_dependency=0, pending_dispatch=0, pending_receipt=0, pending_reflection=0, authorization_required=0
        )
        for _, state in self._pending():
            counts[state] += 1
        return {"total": sum(counts.values()), **counts}

    def pending_page(self, *, after_row=0):
        """Expose progress and dependencies without returning unsent draft bodies."""
        self.check()
        items = []
        cursor = None
        for row, stage in self._pending(after_row):
            if len(items) == 100:
                return {"items": items, "next_row": cursor}
            i = decode(row["original"])
            items.append({"intent_id": row["id"], "stage": stage, "after_intent": i.get("after_intent")})
            cursor = row["rowid"]
        return {"items": items, "next_row": None}

    def failures_page(self, *, after_row=0):
        """Explicit private read. A lost terminal reply must never be the only copy of a draft."""
        self.check()
        rows = self.feed.execute(
            f"SELECT rowid,* FROM intents WHERE rowid>? AND {UNRESOLVED} ORDER BY rowid LIMIT 101",
            (number(after_row),),
        )
        items = []
        cursor = None
        for row in rows:
            if len(items) == 100:
                return {"items": items, "next_row": cursor}
            original, result = decode(row["original"]), decode(row["result"])
            original.pop("_destination", None)
            receipt = result.get("receipt", {})
            # Report the refused feedback here. The cached core receipt stays applied.
            reflection_failed = result["status"] == "applied"
            entry = {
                "intent_id": row["id"],
                "original": original,
                "status": "refused" if reflection_failed else result["status"],
                "reason": result["reflection"] if reflection_failed else result.get("reason", receipt.get("reason")),
            }
            if result["status"] == "conflict":
                base = receipt["base_rev"] if receipt else result["conflict_base"]
                rev = receipt["rev"] if receipt else result["conflict_rev"]
                entry["authority"] = sync.competing_change(self.authority, {**original, "base_rev": base}, rev)
            items.append(entry)
            cursor = row["rowid"]
        return {"items": items, "next_row": None}

    def acknowledge_failure(self, intent_id, *, confirm=False):
        """Mark the local review complete without deleting the intent or changing its public receipt."""
        self.check(write=True)
        require(confirm is True, "confirmation_required")
        with transaction(self.feed):
            row = self.feed.execute(
                f"SELECT result FROM intents WHERE id=? AND {FAILED}", (ident(intent_id),)
            ).fetchone()
            require(row, "missing_failure")
            result = decode(row[0])
            result["_acknowledged"] = True
            self.feed.execute("UPDATE intents SET result=? WHERE id=?", (encode(result), intent_id))
        return {"intent_id": intent_id, "acknowledged": True}

    def resume(self, *, after_row=0):
        return self.recover(after_row=after_row)["results"]

    def recover(self, *, after_row=0):
        """Scan past missing prerequisites. A cursor also permits paging past delayed reflections."""
        self.check(write=True)
        ready = {}
        next_row = None
        for row, state in self._pending(after_row):
            if state == "authorization_required":
                continue
            # A queued predecessor will be delivered first. Dispatch still checks its actual receipt.
            if state == "waiting_dependency" and decode(row["original"]).get("after_intent") not in ready:
                continue
            if state == "pending_reflection":
                i = decode(row["original"])
                if (
                    i["action"] != "exposure"
                    and not self.feed.execute(
                        "SELECT 1 FROM events WHERE batch=? AND item=? AND action='exposure'",
                        (i["batch_id"], i["item_id"]),
                    ).fetchone()
                ):
                    continue
            if len(ready) == 100:
                next_row = next(reversed(ready.values()))["rowid"]
                break
            ready[row["id"]] = row
        results = {}
        for row in ready.values():
            i = decode(row["original"])
            if row["result"]:
                check_queued(self.authority, self.scope, row["original"])
                with transaction(self.feed):
                    result = dispatch.resume_reflection(self, i, decode(row["result"]))
                    self.feed.execute("UPDATE intents SET result=? WHERE id=?", (encode(result), row["id"]))
            else:
                try:
                    i.pop("_destination", None)
                    result = self._submit(i, trusted=i["stream"] == "vm", recovering=True)
                except ValueError as exc:
                    if str(exc) not in {"stale_candidate", "inactive_signal", "wrong_signal_stream", "not_planned"}:
                        raise
                    result = {"status": "refused", "reason": str(exc)}
                    with transaction(self.feed):
                        self.feed.execute("UPDATE intents SET result=? WHERE id=?", (encode(result), row["id"]))
            results[row["id"]] = result
        return {"results": results, "next_row": next_row}
