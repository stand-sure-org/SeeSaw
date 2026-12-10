"""Raw event builder: extraction -> sanitise URLs -> scrub -> clip -> ``seesaw.raw/1`` bytes.

Every adapter's output passes here, so URL handling sits here too (K4): the ``url`` goes
through ``display_url`` and ``sanitize_url``; URL-shaped words in the title and document go
through ``display_url`` as well, because an untitled page is titled with its URL and a browser
without its own adapter publishes the page URL as ``AXDocument``.

Order matters. Scrubbing runs before clipping: clipping first could cut a secret so no rule
matches it any more and leave its prefix behind. The scrubber fails closed (any exception,
or output that is not valid UTF-8, e.g. a lone surrogate the scrubber let through, raises
``ScrubFailed``), and the finished document is checked against the producer model, so
capture never emits what the contract rejects.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Any

from seesaw import __version__
from seesaw.capture.ports import AppAdapter, AppInfo, Extraction, Scrubber
from seesaw.contracts.models import EventType, RawEvent
from seesaw.privacy.url import display_url, sanitize_url, sanitize_urls_in_text

RAW_SUBJECT = "seesaw.raw.v1.{event_type}"


class ScrubFailed(Exception):
    """The scrubber raised or returned unusable text: drop the frame, count ``scrub_error``."""


class InvalidEvent(Exception):
    """The event does not serialise or validate: drop it, count ``invalid_event``."""


@dataclass(frozen=True, slots=True)
class Limits:
    """FR-009 limits, applied after scrubbing."""

    text_bytes: int = 8192
    title_chars: int = 512
    document_chars: int = 1024
    url_chars: int = 2048


@dataclass(frozen=True, slots=True)
class Built:
    id: str
    subject: str
    data: bytes
    redactions: int = 0
    """How many redactions the scrubber made in this event (all rules), for the heartbeat's
    ``redactions`` counter (AC7.2). The per-rule counts are in ``privacy.redactions``."""


def _scrub(scrubber: Scrubber, value: str, counts: Counter[str], *, kind: str) -> str | None:
    """Sanitise URLs (``url``: the whole value; ``meta``: URL-shaped words in a title or
    document; ``text``: none, rewriting URLs in code or prose would change it), then scrub.
    Returns None only for a ``url`` that does not parse, which is then left out."""
    try:
        value.encode("utf-8")  # strict: a lone surrogate fails the frame, not just a field
        if kind == "url":  # userinfo, query values and fragment go first (DESIGN 5 stage 5)
            shown = display_url(value)
            if shown is None:
                return None
            value = sanitize_url(shown)
        elif kind == "meta":
            value = sanitize_urls_in_text(value)
        out, found = scrubber.scrub(value)
        out.encode("utf-8")  # strict: a lone surrogate never leaves capture
    except Exception as exc:
        raise ScrubFailed(type(exc).__name__) from None
    counts.update({rule: n for rule, n in found.items() if n > 0})
    return out


def _clip_bytes(value: str, limit: int, *, keep_end: bool = False) -> tuple[str, bool]:
    """Clip to ``limit`` UTF-8 bytes. A terminal tail keeps its end (the newest output); the
    adapter already capped it at 8 KiB, so this only bites when scrubbing lengthened it."""
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value, False
    kept = raw[-limit:] if keep_end else raw[:limit]
    return kept.decode("utf-8", "ignore"), True


def build_raw_event(
    *,
    event_id: str,
    ts_ms: int,
    event_type: EventType,
    app: AppInfo,
    adapter: AppAdapter,
    extraction: Extraction,
    scrubber: Scrubber,
    debounced_from: int,
    elapsed_ms: int,
    limits: Limits = Limits(),
) -> Built:
    ex = extraction
    counts: Counter[str] = Counter()

    def field(value: str | None, limit: int, *, kind: str = "meta") -> str | None:
        if value is None:
            return None
        out = _scrub(scrubber, value, counts, kind=kind)
        return None if out is None else out[:limit]

    title = field(ex.title, limits.title_chars)
    document = field(ex.document, limits.document_chars)
    url = field(ex.url, limits.url_chars, kind="url")

    text: dict[str, Any] | None = None
    if ex.text and ex.text_source != "none":
        scrubbed = _scrub(scrubber, ex.text, counts, kind="text")
        if scrubbed is None:  # unreachable: only a url can be left out
            raise ScrubFailed("text")
        value, clipped = _clip_bytes(
            scrubbed,
            limits.text_bytes,
            keep_end=ex.text_source == "terminal_tail",
        )
        text = {
            "value": value,
            "source": ex.text_source,
            "truncated": ex.truncated or clipped,
            "chars": len(value),
        }

    doc: dict[str, Any] = {
        "schema": "seesaw.raw/1",
        "id": event_id,
        "ts_ms": ts_ms,
        "event_type": event_type,
        "app": {"bundle_id": app.bundle_id, "name": app.name, "pid": app.pid},
        "window": {"title": title, "document": document, "url": url, "private": False},
        "adapter": {"id": adapter.adapter_id, "version": adapter.version},
        "text": text,
        "ax": {
            "health": ex.health,
            "reasons": list(ex.reasons),
            "elapsed_ms": elapsed_ms,
            "nodes_visited": ex.nodes_visited,
        },
        "crop_ref": None,
        "related_id": None,
        "privacy": {
            "secure_input": False,
            "redactions": [{"rule": k, "count": v} for k, v in sorted(counts.items())],
            "scrubber": scrubber.version,
        },
        "capture": {"version": __version__, "debounced_from": debounced_from},
    }
    try:
        data = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        RawEvent.model_validate_json(data)
    except Exception as exc:
        raise InvalidEvent(type(exc).__name__) from None
    return Built(
        event_id,
        RAW_SUBJECT.format(event_type=event_type),
        data,
        redactions=sum(counts.values()),
    )
