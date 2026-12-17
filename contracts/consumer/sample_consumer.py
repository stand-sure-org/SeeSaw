"""Sample SeeSaw consumer (contract pack v1): fetch memos, hydrate payloads, read crops.

Copy this file into a consumer such as ypka. It depends on nats-py only (no ``seesaw`` import),
so it restates the few names it needs; SeeSaw's tests keep them in step with the producer.

What it shows, as ``seesaw-consumer`` (see ``contracts/README.md`` for the permissions):

1. Bind to the durable pull consumer ``ypka`` on ``SEESAW_MEMOS`` (``seesaw provision``
   creates it; this user may not create consumers) and fetch memos.
2. Hydrate each memo's payload with a KV get on ``payload_ref``, plus its expiry. Not found
   is a normal outcome (payloads live 24 h), never a retry.
3. Optionally read a crop with direct gets (``read_crop``); nats-py's ``ObjectStore.get``
   is refused for this user because it creates a consumer.

Settling: ack after the handler; nak with a delay when the handler or KV fails (redelivered,
at most ``MAX_DELIVER`` times in all); term on the last delivery and on poison messages. A
memo can arrive more than once, so make the handler idempotent on ``memo["id"]``.

Shut down with ``close`` (flush, then close), **never** ``nc.drain()``: nats-py's drain stalls
for its 30 s timeout on a pull subscription, and deliveries made in that window go unread.

Run it: ``SEESAW_NATS_CONSUMER_PASSWORD=... python sample_consumer.py`` (with fnox:
``fnox exec -- python sample_consumer.py``).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import re
import signal
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Literal, Protocol

import nats
from nats.aio.client import Client
from nats.errors import Error as NatsError
from nats.js import JetStreamContext, api
from nats.js.errors import NotFoundError

log = logging.getLogger("seesaw_sample_consumer")

# --- SeeSaw names (DESIGN 9.1-9.2); SeeSaw's tests check these against its own source ---------

DEFAULT_URL = "nats://127.0.0.1:4222"
USER = "seesaw-consumer"
PASSWORD_ENV = "SEESAW_NATS_CONSUMER_PASSWORD"  # noqa: S105 - the variable's name, not a secret
INBOX_PREFIX = "_INBOX_seesaw_consumer"
API_PREFIX = "JS.SEESAW.API"
STREAM = "SEESAW_MEMOS"
MEMO_SUBJECTS = "seesaw.memo.v1.>"
DURABLE = "ypka"
ACK_WAIT_S = 30.0
MAX_DELIVER = 5
KV_BUCKET = "ax_contexts"
CROP_BUCKET = "SEESAW_CROPS"
MAX_CROP_BYTES = 16 * 1024 * 1024

RETRY_DELAY_S = 5.0
"""Nak delay after a failed handler or KV read: well inside the 24 h retention."""

DEFAULT_BATCH = 4
"""Memos per fetch. ``ack_wait`` starts for the whole batch when the fetch returns; ``run``
refreshes the waiting ones before each memo, so a batch only has to beat one handler's time."""

# --- v1 consumer policy (DESIGN 7.4; the same answers as seesaw.contracts.policy) ------------

MEMO_SCHEMA = "seesaw.memo/1"
KNOWN_EVENT_TYPES = frozenset({"focus", "selection", "content", "visual"})
KNOWN_LABELS = frozenset(
    {
        "error_output",
        "code",
        "terminal_output",
        "web_page",
        "prose",
        "form_or_chat",
        "visual_only",
        "other",
    }
)


def should_handle(memo: Mapping[str, Any]) -> bool:
    """A v1 memo with a known ``event_type``. Anything else is acked and skipped, never an
    error: another major, or an event type newer than this code."""
    return memo.get("schema") == MEMO_SCHEMA and memo.get("event_type") in KNOWN_EVENT_TYPES


def label(memo: Mapping[str, Any]) -> str:
    """The classification, with values newer than this code read as ``other``."""
    value = memo.get("classification")
    return value if value in KNOWN_LABELS else "other"


def alt_label(memo: Mapping[str, Any]) -> str | None:
    """A second model's label where it differs from ``label``, else None. Neither is marked as
    right; a consumer may use both, or ignore this one."""
    value = memo.get("alt_classification")
    if value is None:
        return None
    alt = value if value in KNOWN_LABELS else "other"
    return None if alt == label(memo) else alt  # two unknown labels both read as ``other``


def split_payload_ref(ref: str) -> tuple[str, str]:
    """``payload_ref`` is ``<bucket>/<key>``."""
    bucket, sep, key = ref.partition("/")
    if not (sep and bucket and key) or "/" in key:
        raise ValueError(f"malformed payload_ref: {ref!r}")
    return bucket, key


# --- connecting --------------------------------------------------------------------------------


async def connect(url: str, password: str, **options: Any) -> Client:
    """Connect as ``seesaw-consumer``. The inbox prefix is required: the user may subscribe
    only below its own prefix, so the default ``_INBOX`` gets every reply refused."""
    return await nats.connect(
        url,
        user=USER,
        password=password,
        inbox_prefix=INBOX_PREFIX,
        name=DURABLE,
        **options,
    )


class KeyValueGet(Protocol):
    async def get(self, key: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class Memos:
    nc: Client
    js: JetStreamContext
    sub: Any
    """The bound pull subscription (``fetch``)."""
    kv: KeyValueGet


async def open_memos(nc: Client) -> Memos:
    """Bind to the provisioned durable and open the payload bucket.

    ``JS.SEESAW.API`` is the JetStream API prefix: the user's account has no JetStream of its
    own and reaches SeeSaw's through imports, so the default ``$JS.API`` fails."""
    js = nc.jetstream(prefix=API_PREFIX)
    sub = await js.pull_subscribe_bind(durable=DURABLE, stream=STREAM)
    kv = await js.key_value(KV_BUCKET)
    return Memos(nc=nc, js=js, sub=sub, kv=kv)


async def close(nc: Client) -> None:
    """Flush pending acks, then close. Never ``drain()`` a connection with a pull subscription."""
    with contextlib.suppress(NatsError, TimeoutError):
        await nc.flush(timeout=5)
    await nc.close()


# --- hydrating -----------------------------------------------------------------------------------

Status = Literal["ok", "expired", "missing"]


async def _no_progress() -> None:
    """``progress`` for a memo hydrated outside a delivery: nothing to extend."""


@dataclass(frozen=True, slots=True)
class Hydrated:
    memo: dict[str, Any]
    payload: dict[str, Any] | None
    status: Status
    """``ok``: the payload is here. ``expired``: not found, and past ``expires_at_ms``.
    ``missing``: not found before ``expires_at_ms`` (evicted early, when the bucket is full,
    or deleted). Both not-found statuses are normal outcomes: use the memo alone."""
    expires_at_ms: int
    """Capture time + 24 h, from the memo (the payload carries the same value)."""
    now_ms: int
    num_delivered: int = 1
    progress: Callable[[], Awaitable[None]] = _no_progress
    """Extend the ack deadline (the delivery's ``in_progress``). Call it at least every
    ``ACK_WAIT_S`` (30 s) during long work, or the memo is redelivered while still in hand."""

    @property
    def expires_in_ms(self) -> int:
        """Negative once past the advertised expiry. The KV entry's TTL runs from the gate's
        put, a little after capture, so a payload can still be found briefly after it."""
        return self.expires_at_ms - self.now_ms

    @property
    def label(self) -> str:
        return label(self.memo)

    @property
    def alt_label(self) -> str | None:
        return alt_label(self.memo)


async def hydrate(
    kv: KeyValueGet,
    memo: dict[str, Any],
    *,
    now_ms: int | None = None,
    num_delivered: int = 1,
) -> Hydrated:
    """The memo's payload (KV get on ``payload_ref``) and its expiry.

    Raises ValueError for a ``payload_ref`` that is malformed or names another bucket, and
    lets transport errors through (the caller retries)."""
    bucket, key = split_payload_ref(memo["payload_ref"])
    if bucket != KV_BUCKET:
        raise ValueError(f"payload_ref names bucket {bucket!r}, not {KV_BUCKET!r}")
    now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    expires_at_ms = int(memo["expires_at_ms"])
    try:
        entry = await kv.get(key)
    except NotFoundError:  # absent, aged out, or deleted (KeyNotFoundError / KeyDeletedError)
        status: Status = "expired" if now >= expires_at_ms else "missing"
        return Hydrated(memo, None, status, expires_at_ms, now, num_delivered)
    payload = json.loads(entry.value)
    return Hydrated(memo, payload, "ok", expires_at_ms, now, num_delivered)


# --- settling one delivery -----------------------------------------------------------------------

Handler = Callable[[Hydrated], Awaitable[None]]
Outcome = Literal["handled", "skipped", "poison", "retry", "gave_up"]


def _memo(data: bytes) -> dict[str, Any] | None:
    try:
        doc = json.loads(data)
    except ValueError:  # not JSON, or not UTF-8
        return None
    return doc if isinstance(doc, dict) else None


def _well_formed(memo: Mapping[str, Any]) -> bool:
    try:
        bucket, _ = split_payload_ref(memo["payload_ref"])
    except (KeyError, TypeError, AttributeError, ValueError):
        return False
    return (
        bucket == KV_BUCKET
        and isinstance(memo.get("id"), str)
        and isinstance(expires := memo.get("expires_at_ms"), int)
        and not isinstance(expires, bool)  # bool is an int; true is not a timestamp
    )


async def process(
    msg: Any,
    kv: KeyValueGet,
    handler: Handler,
    *,
    now_ms: int | None = None,
    retry_delay_s: float = RETRY_DELAY_S,
) -> Outcome:
    """Decode, filter, hydrate, hand over, settle. Returns what happened to the delivery.

    - ``skipped``: not a v1 memo with a known event type; acked.
    - ``poison``: not a JSON object, or a v1 memo without a usable ``payload_ref``; terminated.
    - ``handled``: the handler returned (whatever the payload status); acked.
    - ``retry``: the KV read or the handler raised; nak'd with ``retry_delay_s``.
    - ``gave_up``: the same on the last delivery; terminated (log it: the memo is lost).
    """
    memo = _memo(msg.data)
    if memo is None:
        log.warning("poison memo terminated (not a JSON object)")
        await msg.term()
        return "poison"
    if not should_handle(memo):
        log.info(
            "memo skipped: schema=%s event_type=%s", memo.get("schema"), memo.get("event_type")
        )
        await msg.ack_sync()
        return "skipped"
    if not _well_formed(memo):
        log.warning("poison memo terminated (no usable payload_ref): id=%s", memo.get("id"))
        await msg.term()
        return "poison"
    delivered = msg.metadata.num_delivered
    try:
        hydrated = replace(
            await hydrate(kv, memo, now_ms=now_ms, num_delivered=delivered),
            progress=msg.in_progress,
        )
        await handler(hydrated)
    except Exception as exc:
        if delivered >= MAX_DELIVER:
            log.error(
                "memo dropped after %d deliveries: id=%s (%s)",
                delivered,
                memo["id"],
                type(exc).__name__,
            )
            await msg.term()
            return "gave_up"
        log.warning("memo retry: id=%s delivery=%d (%s)", memo["id"], delivered, type(exc).__name__)
        await msg.nak(delay=retry_delay_s)
        return "retry"
    await msg.ack_sync()
    return "handled"


async def run(
    memos: Memos,
    handler: Handler,
    *,
    stop: asyncio.Event,
    batch: int = DEFAULT_BATCH,
    fetch_timeout_s: float = 1.0,
    retry_delay_s: float = RETRY_DELAY_S,
) -> Counter[str]:
    """Fetch and process until ``stop`` is set; returns a count of outcomes.

    ``ack_wait`` (30 s) starts for every memo of a batch when the fetch returns. So before
    each memo is handled, the memos still waiting behind it get ``in_progress``: a batch
    then only has to beat one handler's time, not the sum. A handler whose own work may
    outlast ``ACK_WAIT_S`` calls ``h.progress()`` (see ``Hydrated.progress``)."""
    outcomes: Counter[str] = Counter()
    while not stop.is_set():
        try:
            msgs = await memos.sub.fetch(batch, timeout=fetch_timeout_s)
        except TimeoutError:
            continue  # idle
        except NatsError as exc:
            log.warning("fetch failed (%s); retrying in 1 s", type(exc).__name__)
            await asyncio.sleep(1.0)
            continue
        for i, msg in enumerate(msgs):
            try:
                for waiting in msgs[i:]:  # this one and those behind it
                    await waiting.in_progress()
                outcomes[await process(msg, memos.kv, handler, retry_delay_s=retry_delay_s)] += 1
            except (NatsError, TimeoutError) as exc:  # the ack itself failed: redelivered later
                log.warning("settle failed (%s)", type(exc).__name__)
                outcomes["settle_error"] += 1
    return outcomes


# --- crops (optional): direct gets only, never a consumer ----------------------------------------

CROP_REF = re.compile(r"^obj://(?P<bucket>[A-Za-z0-9_-]+)/(?P<name>[^/]+)$")


class CropReadError(RuntimeError):
    """The crop exists but is too large, malformed, or fails its size or digest check."""


async def read_crop(
    js: JetStreamContext, ref: str, *, max_bytes: int = MAX_CROP_BYTES
) -> bytes | None:
    """The bytes of a payload's ``crop.ref`` (``obj://SEESAW_CROPS/<ulid>.jpg``), or None when
    it has expired. Reads the object's meta (direct get, last by subject), then each chunk
    (direct get, next by subject), and checks the size and the SHA-256 digest."""
    m = CROP_REF.match(ref)
    if m is None:
        raise ValueError(f"not an object reference: {ref!r}")
    bucket, name = m["bucket"], m["name"]
    stream = f"OBJ_{bucket}"
    meta_subject = f"$O.{bucket}.M.{base64.urlsafe_b64encode(name.encode()).decode()}"
    try:
        meta = await js.get_msg(stream, subject=meta_subject, direct=True)
    except NotFoundError:
        return None
    info = api.ObjectInfo.from_response(json.loads(meta.data or b"{}"))
    if info.deleted:
        return None
    size = info.size or 0
    if size > max_bytes:
        raise CropReadError(f"{ref}: {size} bytes is over the {max_bytes} limit")
    chunk_subject = f"$O.{bucket}.C.{info.nuid}"
    digest, out, seq = sha256(), bytearray(), 1
    for _ in range(info.chunks or 0):
        try:
            msg = await js.get_msg(stream, seq=seq, subject=chunk_subject, next=True, direct=True)
        except NotFoundError:
            return None  # expired while reading
        data = msg.data or b""
        if len(out) + len(data) > size:
            raise CropReadError(f"{ref}: chunks exceed the declared size")
        digest.update(data)
        out += data
        seq = (msg.seq or seq) + 1
    expected = (info.digest or "").removeprefix("SHA-256=").removeprefix("sha-256=")
    try:
        want = base64.urlsafe_b64decode(expected)
    except (binascii.Error, ValueError):
        raise CropReadError(f"{ref}: malformed digest") from None
    if len(out) != size or want != digest.digest():
        raise CropReadError(f"{ref}: size or digest mismatch")
    return bytes(out)


# --- main ----------------------------------------------------------------------------------------


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        log.error("%s is not set (fnox exec -- python sample_consumer.py)", PASSWORD_ENV)
        return 2
    nc = await connect(os.environ.get("SEESAW_NATS_URL", DEFAULT_URL), password)
    memos = await open_memos(nc)

    async def handler(h: Hydrated) -> None:
        crop = None
        if h.payload is not None and h.payload.get("crop"):
            crop = await read_crop(memos.js, h.payload["crop"]["ref"])
        log.info(
            "memo %s %s/%s label=%s payload=%s expires_in=%ds crop=%s delivery=%d",
            h.memo["id"],
            h.memo["event_type"],
            h.memo.get("app"),
            h.label,
            h.status,
            h.expires_in_ms // 1000,
            None if crop is None else len(crop),
            h.num_delivered,
        )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        outcomes = await run(memos, handler, stop=stop)
    finally:
        await close(nc)
    log.info("stopped: %s", dict(outcomes))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
