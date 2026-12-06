"""In-memory stand-ins for the gate's ports.

Every fake writes to one shared ``Journal`` so tests can assert the order of side effects
across ports (payload stored -> memo published -> raw acked), per event id.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from seesaw.contracts.models import Classification, Crop, Memo, Payload, RawEvent
from seesaw.gate.ports import Decision, Release

FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"


def fixture(scenario: str, name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / scenario / f"{name}.json").read_text())


@dataclass
class Journal:
    entries: list[tuple[str, str]] = field(default_factory=list)

    def add(self, op: str, key: str) -> None:
        self.entries.append((op, key))

    def ops(self, key: str) -> list[str]:
        return [op for op, k in self.entries if k == key]


class Boom(RuntimeError):
    """An injected infrastructure failure."""


@dataclass
class FakeDelivery:
    data: bytes
    stream_seq: int
    num_delivered: int
    journal: Journal
    key: str
    fail: frozenset[str] = frozenset()
    """Settle operations ("ack", "nak", "term") that raise, as a lost connection would."""

    def _settle(self, op: str, entry: str) -> None:
        if op in self.fail:
            raise Boom(f"{op} failed")
        self.journal.add(entry, self.key)

    async def ack(self) -> None:
        self._settle("ack", "ack")

    async def nak(self, delay_s: float) -> None:
        self._settle("nak", f"nak:{delay_s:g}")

    async def term(self) -> None:
        self._settle("term", "term")


def delivery(
    journal: Journal,
    raw: dict[str, Any] | bytes,
    *,
    seq: int = 1,
    delivered: int = 1,
    fail: frozenset[str] = frozenset(),
) -> FakeDelivery:
    if isinstance(raw, bytes):
        return FakeDelivery(raw, seq, delivered, journal, key=f"seq:{seq}", fail=fail)
    data = json.dumps(raw).encode()
    return FakeDelivery(data, seq, delivered, journal, key=raw["id"], fail=fail)


@dataclass
class FakeStore:
    journal: Journal
    data: dict[str, bytes] = field(default_factory=dict)
    fail_create: bool = False

    async def get(self, key: str) -> bytes | None:
        return self.data.get(key)

    async def create(self, key: str, value: bytes) -> bool:
        if self.fail_create:
            raise Boom("kv down")
        Payload.model_validate_json(value)  # every stored payload meets the producer contract
        if key in self.data:
            return False
        self.data[key] = value
        self.journal.add("kv", key)
        return True


@dataclass
class FakePublisher:
    journal: Journal
    sent: list[tuple[str, bytes, str]] = field(default_factory=list)
    failures: int = 0

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        if self.failures:
            self.failures -= 1
            raise Boom("memo publish failed")
        Memo.model_validate_json(data)  # every memo meets the producer contract
        self.sent.append((subject, data, msg_id))
        self.journal.add("memo", msg_id)

    def memos(self) -> list[dict[str, Any]]:
        return [json.loads(d) for _, d, _ in self.sent]


@dataclass
class FakeScrubber:
    version: str = "gitleaks-8.30.1+seesaw-1"
    secret: str | None = None
    explode: bool = False

    def scrub(self, value: str) -> tuple[str, dict[str, int]]:
        if self.explode:
            raise UnicodeEncodeError("utf-8", value, 0, 1, "surrogates not allowed")
        if self.secret and self.secret in value:
            return value.replace(self.secret, "[REDACTED:test-rule]"), {"test-rule": 1}
        return value, {}


@dataclass
class FakeCrops:
    crops: dict[str, Crop] = field(default_factory=dict)

    async def describe(self, ref: str) -> Crop | None:
        return self.crops.get(ref)


@dataclass
class FakeClock:
    now: int = 0
    mono: float = 0.0

    def now_ms(self) -> int:
        return self.now

    def monotonic_ms(self) -> float:
        return self.mono


@dataclass
class ScriptedModel:
    """Answers from a script; records every decide() call and changes its mind if asked."""

    answers: list[Decision | Callable[[RawEvent], Decision]]
    clock: FakeClock | None = None
    decide_ms: float = 2.0
    calls: list[str] = field(default_factory=list)
    releases: list[Release] = field(default_factory=list)

    def decide(self, event: RawEvent, now_ms: int) -> Decision:
        self.calls.append(event.id)
        if self.clock is not None:
            self.clock.mono += self.decide_ms
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return answer(event) if callable(answer) else answer

    def tick(self, now_ms: int) -> Sequence[Release]:
        out, self.releases = self.releases, []
        return out


def classification(label: str = "web_page", confidence: float = 0.9) -> Classification:
    return Classification(
        label=label, confidence=confidence, method="heuristic-v1", scores={label: confidence}
    )


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid(n: int) -> str:
    """A valid, sortable ULID for test event ``n`` (same 6-char time prefix as the fixtures)."""
    tail = ""
    for _ in range(20):
        n, r = divmod(n, 32)
        tail = _CROCKFORD[r] + tail
    return "01M8XK" + tail


def raw_event(
    n: int,
    *,
    ts_ms: int = 1796290000000,
    event_type: str = "content",
    bundle_id: str = "com.mitchellh.ghostty",
    app: str = "Ghostty",
    pid: int = 4242,
    adapter: str = "terminal",
    title: str | None = "zsh",
    document: str | None = None,
    url: str | None = None,
    text: str | None = "lorem ipsum dolor sit amet",
    text_source: str = "terminal_tail",
    related_id: str | None = None,
    crop_ref: str | None = None,
) -> dict[str, Any]:
    """A valid ``seesaw.raw/1`` document; ``visual`` events default to a crop and no text."""
    eid = ulid(n)
    if event_type == "visual" and crop_ref is None:
        crop_ref = f"obj://SEESAW_CROPS/{eid}.jpg"
    doc: dict[str, Any] = {
        "schema": "seesaw.raw/1",
        "id": eid,
        "ts_ms": ts_ms,
        "event_type": event_type,
        "app": {"bundle_id": bundle_id, "name": app, "pid": pid},
        "window": {"title": title, "document": document, "url": url, "private": False},
        "adapter": {"id": adapter, "version": "1.0.0"},
        "text": None
        if text is None
        else {"value": text, "source": text_source, "truncated": False, "chars": len(text)},
        "ax": {"health": "ok", "reasons": [], "elapsed_ms": 5, "nodes_visited": 3},
        "crop_ref": crop_ref,
        "related_id": related_id,
        "privacy": {
            "secure_input": False,
            "redactions": [],
            "scrubber": "gitleaks-8.30.1+seesaw-1",
        },
        "capture": {"version": "0.1.0", "debounced_from": 1},
    }
    return doc


def event(n: int, **kw: Any) -> RawEvent:
    return RawEvent.model_validate(raw_event(n, **kw))


def jpeg_bytes(
    width: int = 800, height: int = 600, *, sof: int = 0xC0, body: int = 4096, app0: bool = True
) -> bytes:
    """A minimal baseline JPEG: SOI, optional APP0 (JFIF), SOFn with the dimensions, SOS, EOI.

    Only the header is meaningful; the scan data is filler (a fake crop for the gate).
    """

    def segment(marker: int, payload: bytes) -> bytes:
        return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload

    out = b"\xff\xd8"
    if app0:
        out += segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    comps = b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    out += segment(
        sof, bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03" + comps
    )
    out += segment(0xDA, b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00")
    return out + bytes(body) + b"\xff\xd9"


def assert_ordered(journal: Journal) -> None:
    """For every id: payload stored before its memo, memo before its ack."""
    seen: dict[str, list[str]] = {}
    for op, key in journal.entries:
        seen.setdefault(key, []).append(op)
    for key, ops in seen.items():
        if "memo" in ops:
            assert "kv" in ops, (key, ops)
            assert ops.index("kv") < ops.index("memo"), (key, ops)
            if "ack" in ops:
                assert ops.index("memo") < ops.index("ack"), (key, ops)
