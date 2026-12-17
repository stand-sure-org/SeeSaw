"""Build the KV payload from a raw event, and the memo from the stored payload bytes.

The memo is derived only from payload bytes (``memo_from_payload``), whether the gate just
built them or found them already stored after a redelivery, so memo and payload can never
disagree (DESIGN 8, idempotence rule).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from seesaw.contracts.models import (
    Classification,
    Crop,
    Memo,
    Payload,
    RawEvent,
    Redaction,
    SecondOpinion,
)
from seesaw.nats.topology import TOPOLOGY

MAX_PAYLOAD_BYTES = 64 * 1024
"""DESIGN 7.2: the payload is UTF-8 JSON of at most 64 KiB (memo ``payload_bytes`` le 65536)."""

PREVIEW_CHARS = 160
RAW_STREAM = TOPOLOGY.raw.name
PAYLOAD_TTL_MS = int(TOPOLOGY.payloads.ttl_s * 1000)

_SLUG_DROP = re.compile(r"[^a-z0-9-]")


def encode(doc: dict[str, Any]) -> bytes:
    """Compact UTF-8 JSON, the wire form of payloads and memos."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()


def app_slug(bundle_id: str) -> str:
    """Last bundle-id token, lowercased, restricted to ``[a-z0-9-]`` (DESIGN 7.3)."""
    return _SLUG_DROP.sub("", bundle_id.rsplit(".", 1)[-1].lower()) or "unknown"


def preview(text: str | None) -> str | None:
    """Whitespace collapsed, at most 160 chars, cut at the last word boundary when possible."""
    if text is None:
        return None
    flat = " ".join(text.split())
    if not flat:
        return None
    if len(flat) <= PREVIEW_CHARS:
        return flat
    cut = flat.rfind(" ", 0, PREVIEW_CHARS + 1)
    return flat[:cut] if cut > 0 else flat[:PREVIEW_CHARS]


def build_payload(
    event: RawEvent,
    *,
    raw_seq: int,
    classification: Classification,
    aggregate_count: int,
    related_id: str | None,
    crop: Crop | None,
    decision_ms: int,
    scrubber: str,
    redactions: Sequence[Redaction],
    second_opinion: SecondOpinion | None = None,
) -> bytes:
    """The ``seesaw.payload/1`` bytes for an (already re-scrubbed) raw event."""
    doc: dict[str, Any] = {
        "schema": "seesaw.payload/1",
        "id": event.id,
        "ts_ms": event.ts_ms,
        "event_type": event.event_type,
        "source": {
            "app": event.app.name,
            "bundle_id": event.app.bundle_id,
            "adapter": f"{event.adapter.id}@{event.adapter.version}",
        },
        "window": {
            "title": event.window.title,
            "document": event.window.document,
            "url": event.window.url,
        },
        "content": None,
        "crop": crop.model_dump(mode="json") if crop else None,
        "classification": classification.model_dump(mode="json"),
        "gate": {
            "decision": "publish",
            "aggregate_count": aggregate_count,
            "decision_ms": decision_ms,
        },
        "privacy": {
            "redactions": [r.model_dump(mode="json") for r in redactions],
            "scrubber": scrubber,
        },
        "lineage": {
            "raw_stream": RAW_STREAM,
            "raw_seq": raw_seq,
            "raw_id": event.id,
            "related_id": related_id,
        },
        "expires_at_ms": event.ts_ms + PAYLOAD_TTL_MS,
    }
    if second_opinion is not None:  # absent, never null
        doc["second_opinion"] = second_opinion.model_dump(mode="json")
    if event.text is not None:
        doc["content"] = _content(event.text.value, event.text.source, event.text.truncated)
    data = encode(doc)
    if len(data) > MAX_PAYLOAD_BYTES and doc["content"] is not None:
        data = _fit(doc)
    Payload.model_validate_json(data)  # never emit what the producer contract rejects
    return data


def _content(text: str, source: str, truncated: bool) -> dict[str, Any]:
    return {
        "text": text,
        "text_source": source,
        "truncated": truncated,
        "word_count": len(text.split()),
    }


def _fit(doc: dict[str, Any]) -> bytes:
    """Trim content text (keeping its start) until the payload fits; binary search on chars."""
    text: str = doc["content"]["text"]
    source = doc["content"]["text_source"]
    lo, hi = 0, len(text)
    best = b""
    while lo <= hi:
        mid = (lo + hi) // 2
        doc["content"] = _content(text[:mid], source, True)
        data = encode(doc)
        if len(data) <= MAX_PAYLOAD_BYTES:
            best, lo = data, mid + 1
        else:
            hi = mid - 1
    return best


@dataclass(frozen=True, slots=True)
class OutgoingMemo:
    subject: str
    data: bytes
    msg_id: str


def memo_from_payload(payload: bytes, now_ms: int) -> OutgoingMemo:
    """The ``seesaw.memo/1`` for stored payload bytes; ``ts_ms`` is the publish time."""
    p = Payload.model_validate_json(payload)
    doc: dict[str, Any] = {
        "schema": "seesaw.memo/1",
        "id": p.id,
        "ts_ms": now_ms,
        "event_type": p.event_type,
        "app": p.source.app,
        "bundle_id": p.source.bundle_id,
        "classification": p.classification.label,
        "confidence": p.classification.confidence,
        "preview": preview(p.content.text if p.content else None),
        "aggregate_count": p.gate.aggregate_count,
        "has_crop": p.crop is not None,
        "related_id": p.lineage.related_id,
        "payload_ref": f"{TOPOLOGY.payloads.bucket}/{p.id}",
        "payload_bytes": len(payload),
        "expires_at_ms": p.expires_at_ms,
        "gate": {"method": p.classification.method, "decision": "publish"},
    }
    second = p.second_opinion
    if second is not None and second.label != p.classification.label:
        doc["alt_classification"] = second.label
    data = encode(doc)
    Memo.model_validate_json(data)
    subject = f"seesaw.memo.v1.{p.event_type}.{app_slug(p.source.bundle_id)}"
    return OutgoingMemo(subject=subject, data=data, msg_id=p.id)
