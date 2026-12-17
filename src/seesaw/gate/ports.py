"""The ports the gate core consumes. The gate defines them; adapters (G4) and models (G2) fit them.

Ack ownership: every raw delivery belongs to the gate core. The model never sees a
delivery; it answers ``decide`` per event and announces ``Release``s from ``tick``, and the
core acks, naks or terminates accordingly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from seesaw.contracts.models import Classification, Crop, RawEvent, SecondOpinion


class Delivery(Protocol):
    """One raw message from the durable consumer ``seesaw-gate`` on ``SEESAW_RAW``."""

    @property
    def data(self) -> bytes: ...
    @property
    def stream_seq(self) -> int: ...
    @property
    def num_delivered(self) -> int: ...

    async def ack(self) -> None: ...
    async def nak(self, delay_s: float) -> None: ...
    async def term(self) -> None: ...


class PayloadStore(Protocol):
    """KV bucket ``ax_contexts``."""

    async def get(self, key: str) -> bytes | None: ...

    async def create(self, key: str, value: bytes) -> bool:
        """Store ``value`` unless ``key`` exists. True if stored, False if it already existed."""
        ...


class MemoPublisher(Protocol):
    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        """JetStream publish (acked) with ``Nats-Msg-Id: msg_id``."""
        ...


class Scrubber(Protocol):
    """The privacy scrubber (DESIGN 5.1). Any exception means: drop the event (fail closed)."""

    @property
    def version(self) -> str: ...

    def scrub(self, value: str) -> tuple[str, Mapping[str, int]]:
        """Scrubbed text and the number of redactions per rule id."""
        ...


class CropInspector(Protocol):
    async def describe(self, ref: str) -> Crop | None:
        """Mime, size and dimensions of a stored crop; None if it does not exist (expired)."""
        ...


class Clock(Protocol):
    def now_ms(self) -> int: ...
    def monotonic_ms(self) -> float: ...


# --- what the decision model answers ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class Publish:
    classification: Classification
    related_id: str | None = None
    second_opinion: SecondOpinion | None = None


@dataclass(frozen=True, slots=True)
class Drop:
    reason: str
    """A counter suffix: ``low_info``, ``duplicate``, ... (metadata only, never text)."""


@dataclass(frozen=True, slots=True)
class Hold:
    """Keep the event unacked; the model will name it in a later ``Release``.

    Used for aggregation buckets and for ``visual`` events parked until their related
    event's bucket flushes (DESIGN 8). Held deliveries stay within ``max_ack_pending``.
    """


Decision = Publish | Drop | Hold


@dataclass(frozen=True, slots=True)
class Release:
    """Publish ``winner_id`` (one of the held events) and settle every id in ``held_ids``."""

    winner_id: str
    held_ids: tuple[str, ...]
    aggregate_count: int
    classification: Classification
    related_id: str | None = None
    second_opinion: SecondOpinion | None = None
    """On the winner, like ``classification``."""


class DecisionModel(Protocol):
    """The gate's view of a decision model.

    G2's heuristic (and a later Julia-backed model) answer the DESIGN 8 questions
    (``disposition``, ``label``, ``actionable``) behind this port; bucket and
    disposition-map state live in the model, ack state in the gate.
    """

    def decide(self, event: RawEvent, now_ms: int) -> Decision: ...

    def tick(self, now_ms: int) -> Sequence[Release]: ...
