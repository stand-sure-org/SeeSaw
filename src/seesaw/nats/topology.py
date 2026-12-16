"""JetStream topology of the SEESAW account (DESIGN 9.1), declared once.

``seesaw provision`` creates or updates exactly these items; tests and docs read them from here.
"""

from __future__ import annotations

from dataclasses import dataclass

MiB = 1024 * 1024
MINUTE = 60.0
HOUR = 60 * MINUTE

RAW_SUBJECTS = "seesaw.raw.v1.>"
MEMO_SUBJECTS = "seesaw.memo.v1.>"
HEALTH_CAPTURE = "seesaw.ops.v1.health.capture"
HEALTH_GATE = "seesaw.ops.v1.health.gate"


@dataclass(frozen=True, slots=True)
class StreamSpec:
    name: str
    subjects: tuple[str, ...]
    max_age_s: float
    max_bytes: int
    duplicate_window_s: float


@dataclass(frozen=True, slots=True)
class KvSpec:
    bucket: str
    ttl_s: float
    max_bytes: int
    history: int = 1

    @property
    def stream(self) -> str:
        return f"KV_{self.bucket}"


@dataclass(frozen=True, slots=True)
class ObjectStoreSpec:
    bucket: str
    ttl_s: float
    max_bytes: int

    @property
    def stream(self) -> str:
        return f"OBJ_{self.bucket}"


@dataclass(frozen=True, slots=True)
class ConsumerSpec:
    stream: str
    durable: str
    ack_wait_s: float
    max_deliver: int
    max_ack_pending: int


@dataclass(frozen=True, slots=True)
class Topology:
    raw: StreamSpec
    memos: StreamSpec
    payloads: KvSpec
    crops: ObjectStoreSpec
    gate: ConsumerSpec
    ypka: ConsumerSpec
    """Pre-created here so the consumer user never needs consumer-create rights (DESIGN 9.2)."""
    schaumbett: ConsumerSpec
    """Schaumbett's own durable (its D6), pre-created for the same reason; independent of ypka.
    Unlimited deliveries (``max_deliver`` -1): Schaumbett settles poison messages with ``term``."""

    @property
    def total_max_bytes(self) -> int:
        return sum(s.max_bytes for s in (self.raw, self.memos, self.payloads, self.crops))


TOPOLOGY = Topology(
    raw=StreamSpec(
        name="SEESAW_RAW",
        subjects=(RAW_SUBJECTS,),
        max_age_s=1 * HOUR,
        max_bytes=256 * MiB,
        duplicate_window_s=2 * MINUTE,
    ),
    memos=StreamSpec(
        name="SEESAW_MEMOS",
        subjects=(MEMO_SUBJECTS,),
        max_age_s=24 * HOUR,
        max_bytes=64 * MiB,
        # >= raw max_age: a raw event redelivered within raw retention cannot make a second memo.
        duplicate_window_s=1 * HOUR,
    ),
    payloads=KvSpec(bucket="ax_contexts", ttl_s=24 * HOUR, max_bytes=512 * MiB),
    crops=ObjectStoreSpec(bucket="SEESAW_CROPS", ttl_s=24 * HOUR, max_bytes=512 * MiB),
    gate=ConsumerSpec(
        stream="SEESAW_RAW",
        durable="seesaw-gate",
        ack_wait_s=30.0,
        max_deliver=5,
        max_ack_pending=64,
    ),
    ypka=ConsumerSpec(
        stream="SEESAW_MEMOS",
        durable="ypka",
        ack_wait_s=30.0,
        max_deliver=5,
        max_ack_pending=64,
    ),
    schaumbett=ConsumerSpec(
        stream="SEESAW_MEMOS",
        durable="schaumbett",
        # Schaumbett naks with backoff on transient KV/NATS errors and terms poison messages
        # itself; a capped max_deliver would let a short outage silently drop memos.
        ack_wait_s=60.0,
        max_deliver=-1,
        max_ack_pending=64,
    ),
)
