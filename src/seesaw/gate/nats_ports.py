"""nats-py adapters for the gate's ports (``seesaw.gate.ports``) and the runner's.

All run as ``seesaw-gate`` (account ``SEESAW``, account-wide rights) against the topology
``seesaw provision`` created; nothing here creates or changes a stream or consumer. The raw
consumer is bound (``pull_subscribe_bind``), not created, and crops are read with direct gets
(``seesaw.nats.objstore``), so the gate never makes an ephemeral consumer either.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass

import nats.errors
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.js import JetStreamContext
from nats.js.errors import (
    FetchDisconnectedError,
    KeyNotFoundError,
    KeyWrongLastSequenceError,
    NotFoundError,
)
from nats.js.kv import KeyValue

from seesaw.contracts.models import Crop
from seesaw.gate.jpeg import jpeg_dimensions
from seesaw.gate.ports import Delivery
from seesaw.log import EVENTS
from seesaw.nats.objstore import CROP_REF, MAX_OBJECT_BYTES, ObjectReadError, read_object
from seesaw.nats.topology import HEALTH_GATE, TOPOLOGY, Topology

log = logging.getLogger(__name__)

CROP_UNUSABLE = EVENTS.define(
    3010,
    "gate_crop_unusable",
    logging.WARNING,
    "crop {name} cannot be used ({reason}); treated as missing",
)


class GateNotProvisionedError(RuntimeError):
    """The raw consumer (or another topology item) does not exist: run ``seesaw provision``."""


class JsDelivery:
    """One message from the durable pull consumer."""

    __slots__ = ("_ack_timeout_s", "_msg", "_num_delivered", "_stream_seq")

    def __init__(self, msg: Msg, ack_timeout_s: float) -> None:
        meta = msg.metadata
        self._msg = msg
        self._stream_seq = meta.sequence.stream
        self._num_delivered = meta.num_delivered
        self._ack_timeout_s = ack_timeout_s

    @property
    def data(self) -> bytes:
        return self._msg.data

    @property
    def stream_seq(self) -> int:
        return self._stream_seq

    @property
    def num_delivered(self) -> int:
        return self._num_delivered

    async def ack(self) -> None:
        # Synchronous: the server confirms, so a lost ack is seen (settle_error), not silent.
        await self._msg.ack_sync(timeout=self._ack_timeout_s)

    async def nak(self, delay_s: float) -> None:
        await self._msg.nak(delay=delay_s if delay_s > 0 else None)

    async def term(self) -> None:
        await self._msg.term()


class PullSource:
    """The runner's ``RawSource`` on the bound durable ``seesaw-gate``."""

    def __init__(self, sub: JetStreamContext.PullSubscription, ack_timeout_s: float) -> None:
        self._sub = sub
        self._ack_timeout_s = ack_timeout_s

    async def fetch(self, batch: int, timeout_s: float) -> Sequence[Delivery]:
        try:
            msgs = await self._sub.fetch(batch, timeout=timeout_s)
        except FetchDisconnectedError:
            raise  # not idle: the connection dropped (the runner backs off)
        except nats.errors.TimeoutError:
            return []
        return [JsDelivery(m, self._ack_timeout_s) for m in msgs]


class KvPayloadStore:
    """``PayloadStore`` on the KV bucket ``ax_contexts``."""

    def __init__(self, kv: KeyValue) -> None:
        self._kv = kv

    async def get(self, key: str) -> bytes | None:
        try:
            entry = await self._kv.get(key)
        except KeyNotFoundError:  # also deleted or purged
            return None
        return entry.value

    async def create(self, key: str, value: bytes) -> bool:
        try:
            await self._kv.create(key, value)
        except KeyWrongLastSequenceError:
            return False
        return True


class JsMemoPublisher:
    """``MemoPublisher``: an acked JetStream publish with ``Nats-Msg-Id``.

    A republish inside the stream's duplicate window comes back as a duplicate ack, which is
    success: the memo is already stored once.
    """

    def __init__(self, js: JetStreamContext, stream: str) -> None:
        self._js = js
        self._stream = stream

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        await self._js.publish(subject, data, stream=self._stream, headers={"Nats-Msg-Id": msg_id})


class ObjectStoreCrops:
    """``CropInspector`` on the Object Store: size from the object, dimensions from the JPEG.

    A crop that is gone (expired) is None. So is one that can never become usable: not a
    JPEG, over ``max_bytes``, or failing its size/digest check. Retrying cannot fix those,
    so the gate drops the event as ``crop_missing`` at once rather than after five deliveries.
    Transport errors (timeouts) still raise, and the gate retries.
    """

    def __init__(self, js: JetStreamContext, *, max_bytes: int = MAX_OBJECT_BYTES) -> None:
        self._js = js
        self._max_bytes = max_bytes

    async def describe(self, ref: str) -> Crop | None:
        m = CROP_REF.match(ref)
        if m is None:  # the raw contract pins the form, so this is unreachable in practice
            return None
        try:
            data = await read_object(self._js, m["bucket"], m["name"], max_bytes=self._max_bytes)
        except ObjectReadError:
            CROP_UNUSABLE(log, name=m["name"], reason="size_or_integrity")
            return None
        if data is None:
            return None
        dims = jpeg_dimensions(data)
        if dims is None:
            CROP_UNUSABLE(log, name=m["name"], reason="not_jpeg")
            return None
        return Crop(ref=ref, mime="image/jpeg", width=dims[0], height=dims[1], bytes=len(data))


class CoreHealth:
    """``HealthSink``: core NATS (no JetStream) on ``seesaw.ops.v1.health.gate`` (DESIGN 9.1)."""

    def __init__(self, nc: Client, subject: str = HEALTH_GATE) -> None:
        self._nc = nc
        self._subject = subject

    async def publish(self, data: bytes) -> None:
        await self._nc.publish(self._subject, data)


class SystemClock:
    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000

    def monotonic_ms(self) -> float:
        return time.monotonic() * 1000


@dataclass(frozen=True, slots=True)
class NatsPorts:
    source: PullSource
    store: KvPayloadStore
    publisher: JsMemoPublisher
    crops: ObjectStoreCrops
    health: CoreHealth


async def nats_ports(
    nc: Client,
    topology: Topology = TOPOLOGY,
    *,
    request_timeout_s: float,
    crop_max_bytes: int = MAX_OBJECT_BYTES,
) -> NatsPorts:
    """Bind every adapter; raises ``GateNotProvisionedError`` if the topology is missing."""
    js = nc.jetstream(timeout=request_timeout_s)
    try:
        await js.consumer_info(topology.gate.stream, topology.gate.durable)
        kv = await js.key_value(topology.payloads.bucket)
    except NotFoundError as exc:
        raise GateNotProvisionedError(
            f"{topology.gate.stream}/{topology.gate.durable} or {topology.payloads.bucket} is "
            "missing; run seesaw provision"
        ) from exc
    sub = await js.pull_subscribe_bind(durable=topology.gate.durable, stream=topology.gate.stream)
    return NatsPorts(
        source=PullSource(sub, ack_timeout_s=request_timeout_s),
        store=KvPayloadStore(kv),
        publisher=JsMemoPublisher(js, topology.memos.name),
        crops=ObjectStoreCrops(js, max_bytes=crop_max_bytes),
        health=CoreHealth(nc),
    )
