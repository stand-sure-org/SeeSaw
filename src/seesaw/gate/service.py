"""The gate core: raw event -> validate -> re-scrub -> decide -> payload -> memo -> ack.

Ordering invariant, per event id: the payload is stored before its memo is published, and
the raw delivery is acked only after the memo is published. A redelivered event whose
payload is already stored is never decided again; its memo is rebuilt from the stored bytes
(DESIGN 8). Held events (aggregation, parked ``visual`` events) stay unacked until the
model releases them, so a gate crash loses nothing: the server redelivers.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError

from seesaw.contracts.models import RawEvent, Redaction
from seesaw.gate.build import build_payload, memo_from_payload
from seesaw.gate.ports import (
    Clock,
    CropInspector,
    DecisionModel,
    Delivery,
    Drop,
    Hold,
    MemoPublisher,
    PayloadStore,
    Publish,
    Release,
    Scrubber,
)
from seesaw.log import EVENTS
from seesaw.nats.topology import TOPOLOGY

MAX_DELIVER = TOPOLOGY.gate.max_deliver
NAK_DELAY_S = 2.0
TEXT_LIMIT = 16384  # RawEvent/Payload text max_length
WINDOW_LIMITS = {"title": 1024, "document": 1024, "url": 2048}  # Title / Url max_length

log = logging.getLogger(__name__)

POISON = EVENTS.define(
    2001, "gate_poison", logging.WARNING, "raw message seq {raw_seq} is not a valid raw event"
)
DROPPED = EVENTS.define(2002, "gate_dropped", logging.DEBUG, "raw event {raw_id} dropped: {reason}")
PUBLISHED = EVENTS.define(
    2003,
    "gate_published",
    logging.DEBUG,
    "memo {memo_id} published (aggregate {aggregate_count}, republished {republished})",
)
RETRY = EVENTS.define(
    2004,
    "gate_retry",
    logging.WARNING,
    "raw event {raw_id} failed ({error}); delivery {delivered}, retrying",
)
GAVE_UP = EVENTS.define(
    2005,
    "gate_gave_up",
    logging.ERROR,
    "raw event {raw_id} failed ({error}) on delivery {delivered}; terminated",
)
TICK_FAILED = EVENTS.define(
    2008, "gate_tick_failed", logging.ERROR, "decision model tick failed ({error})"
)
RELEASE_MISSING = EVENTS.define(
    2006, "gate_release_missing", logging.WARNING, "release for {raw_id}, which is not held"
)


SETTLE_FAILED = EVENTS.define(
    2007,
    "gate_settle_failed",
    logging.WARNING,
    "{op} for raw event {raw_id} failed ({error}); the server will redeliver it",
)


class _CropMissing(Exception):
    """A ``visual`` event's crop no longer exists."""


@dataclass(slots=True)
class _Held:
    event: RawEvent
    redactions: list[Redaction]
    delivery: Delivery
    decision_ms: int


class GateService:
    """One gate. Call ``handle`` and ``tick`` from a single task, one at a time (G4's loop).

    Two deliveries of the same id must not be in flight at once: both would miss the stored
    payload and reach ``decide``. A durable pull consumer with one fetch loop guarantees it.
    """

    def __init__(
        self,
        *,
        model: DecisionModel,
        store: PayloadStore,
        publisher: MemoPublisher,
        scrubber: Scrubber,
        crops: CropInspector,
        clock: Clock,
    ) -> None:
        self._model = model
        self._store = store
        self._publisher = publisher
        self._scrubber = scrubber
        self._crops = crops
        self._clock = clock
        self._held: dict[str, _Held] = {}
        self.counters: Counter[str] = Counter()

    @property
    def held(self) -> int:
        return len(self._held)

    async def handle(self, delivery: Delivery) -> None:
        """Process one raw delivery. Never raises; every path settles or holds the delivery."""
        try:
            event = RawEvent.model_validate_json(delivery.data)
        except ValidationError:
            self.counters["poison"] += 1
            POISON(log, raw_seq=delivery.stream_seq)
            await self._settle(delivery, "term", f"seq:{delivery.stream_seq}")
            return

        held = self._held.get(event.id)
        if held is not None:  # redelivered while held (ack_wait passed): keep the newest handle
            held.delivery = delivery
            self.counters["held_redelivered"] += 1  # a hold outlived ack_wait: should not happen
            return

        if event.window.private:
            await self._drop(event.id, delivery, "private_window")
            return

        try:
            stored = await self._store.get(event.id)
            if stored is not None:
                await self._publish_memo(stored, republished=True)
                await self._settle(delivery, "ack", event.id)
                return

            try:
                event, redactions = self._rescrub(event)
            except Exception:  # fail closed: any scrubber error drops the event
                await self._drop(event.id, delivery, "scrub_failure", counter="scrub_failure")
                return

            started = self._clock.monotonic_ms()
            decision = self._model.decide(event, self._clock.now_ms())
            decision_ms = round(self._clock.monotonic_ms() - started)

            if isinstance(decision, Drop):
                await self._drop(event.id, delivery, decision.reason)
            elif isinstance(decision, Hold):
                self._held[event.id] = _Held(event, redactions, delivery, decision_ms)
                self.counters["held"] += 1
            else:
                await self._store_and_publish(
                    event,
                    redactions,
                    raw_seq=delivery.stream_seq,
                    decision=decision,
                    aggregate_count=1,
                    decision_ms=decision_ms,
                )
                await self._settle(delivery, "ack", event.id)
        except _CropMissing:
            await self._drop(event.id, delivery, "crop_missing")
        except Exception as exc:
            await self._retry(event.id, delivery, exc)

    async def tick(self) -> None:
        """Settle what the model releases (flushed buckets, resolved parked events).

        Never raises: a failing model tick is counted and held events stay held (unacked,
        so the server redelivers them if no later tick releases them).
        """
        try:
            releases = list(self._model.tick(self._clock.now_ms()))
        except Exception as exc:
            self.counters["tick_error"] += 1
            TICK_FAILED(log, error=type(exc).__name__)
            return
        for release in releases:
            await self._release(release)

    async def abandon_held(self) -> int:
        """Hand every held event back to the server (nak, no delay) on shutdown.

        The next gate gets them at once instead of after ``ack_wait`` and decides them again
        (no payload is stored for a held event). Returns how many were handed back.
        """
        held, self._held = list(self._held.values()), {}
        for h in held:
            self.counters["abandoned"] += 1
            await self._settle(h.delivery, "nak0", h.event.id)
        return len(held)

    async def _release(self, release: Release) -> None:
        winner = self._held.get(release.winner_id)
        if winner is None:
            self.counters["release_missing"] += 1
            RELEASE_MISSING(log, raw_id=release.winner_id)
            return
        settled = [self._held.pop(i) for i in release.held_ids if i in self._held]
        if release.winner_id not in release.held_ids:
            settled.append(self._held.pop(release.winner_id))
        try:
            payload = await self._store_payload(
                winner.event,
                winner.redactions,
                raw_seq=winner.delivery.stream_seq,
                decision=Publish(
                    release.classification, release.related_id, release.second_opinion
                ),
                aggregate_count=release.aggregate_count,
                decision_ms=winner.decision_ms,
            )
        except _CropMissing:
            for h in settled:
                await self._drop(h.event.id, h.delivery, "crop_missing")
            return
        except Exception as exc:  # nothing stored: every held event is retried
            for h in settled:
                await self._retry(h.event.id, h.delivery, exc)
            return
        try:
            await self._publish_memo(payload, republished=False)
        except Exception as exc:
            # The winner's payload (with aggregate_count) is stored, so its redelivery
            # republishes the memo; the non-winners are done. Retrying them would decide them
            # again and publish a second memo for the same burst.
            for h in settled:
                if h is winner:
                    await self._retry(h.event.id, h.delivery, exc)
                else:
                    await self._settle(h.delivery, "ack", h.event.id)
            return
        for h in settled:
            await self._settle(h.delivery, "ack", h.event.id)

    async def _store_and_publish(
        self,
        event: RawEvent,
        redactions: list[Redaction],
        *,
        raw_seq: int,
        decision: Publish,
        aggregate_count: int,
        decision_ms: int,
    ) -> None:
        payload = await self._store_payload(
            event,
            redactions,
            raw_seq=raw_seq,
            decision=decision,
            aggregate_count=aggregate_count,
            decision_ms=decision_ms,
        )
        await self._publish_memo(payload, republished=False)

    async def _store_payload(
        self,
        event: RawEvent,
        redactions: list[Redaction],
        *,
        raw_seq: int,
        decision: Publish,
        aggregate_count: int,
        decision_ms: int,
    ) -> bytes:
        """Build and store the payload; return the bytes now in KV (a racing writer's win)."""
        crop = None
        if event.crop_ref is not None:
            crop = await self._crops.describe(event.crop_ref)
            if crop is None:
                raise _CropMissing
        payload = build_payload(
            event,
            raw_seq=raw_seq,
            classification=decision.classification,
            aggregate_count=aggregate_count,
            related_id=decision.related_id,
            crop=crop,
            decision_ms=decision_ms,
            scrubber=self._scrubber.version,
            redactions=redactions,
            second_opinion=decision.second_opinion,
        )
        if not await self._store.create(event.id, payload):
            payload = await self._store.get(event.id) or payload  # the stored payload wins
        return payload

    async def _publish_memo(self, payload: bytes, *, republished: bool) -> None:
        memo = memo_from_payload(payload, self._clock.now_ms())
        await self._publisher.publish(memo.subject, memo.data, memo.msg_id)
        self.counters["republished" if republished else "published"] += 1
        PUBLISHED(
            log,
            memo_id=memo.msg_id,
            aggregate_count=int(json.loads(memo.data)["aggregate_count"]),
            republished=republished,
        )

    def _rescrub(self, event: RawEvent) -> tuple[RawEvent, list[Redaction]]:
        counts: Counter[str] = Counter()

        def scrub(value: str | None) -> str | None:
            if value is None:
                return None
            clean, found = self._scrubber.scrub(value)
            counts.update(found)
            return clean

        doc = event.model_dump(mode="json", by_alias=True)
        window = doc["window"]
        for key, limit in WINDOW_LIMITS.items():
            value = scrub(window[key])
            # redaction markers can lengthen a field; cutting after redaction only shortens a marker
            window[key] = value[:limit] if value is not None else None
        if doc["text"] is not None:
            text = scrub(doc["text"]["value"]) or ""
            if len(text) > TEXT_LIMIT:  # redaction markers can lengthen text
                text, doc["text"]["truncated"] = text[:TEXT_LIMIT], True
            doc["text"]["value"] = text
            doc["text"]["chars"] = len(text)  # in step with the value the gate publishes
        return RawEvent.model_validate(doc), _merge(event.privacy.redactions, counts)

    async def _drop(
        self, raw_id: str, delivery: Delivery, reason: str, *, counter: str | None = None
    ) -> None:
        self.counters[counter or f"drop_{reason}"] += 1
        DROPPED(log, raw_id=raw_id, reason=reason)
        await self._settle(delivery, "ack", raw_id)

    async def _settle(self, delivery: Delivery, op: str, raw_id: str) -> None:
        """Ack, nak or term; a failure (e.g. a lost connection) is counted, never raised.

        An unsettled message is redelivered after ``ack_wait``, and a redelivered event whose
        payload is stored is republished, not decided again, so nothing is lost or doubled.
        """
        try:
            await _settle_op(delivery, op)
        except Exception as exc:
            self.counters["settle_error"] += 1
            SETTLE_FAILED(log, op=op, raw_id=raw_id, error=type(exc).__name__)

    async def _retry(self, raw_id: str, delivery: Delivery, exc: Exception) -> None:
        error = type(exc).__name__  # the type only: messages can quote captured text
        if delivery.num_delivered >= MAX_DELIVER:
            self.counters["drop_max_deliver"] += 1
            GAVE_UP(log, raw_id=raw_id, error=error, delivered=delivery.num_delivered)
            await self._settle(delivery, "term", raw_id)
        else:
            self.counters["retry"] += 1
            RETRY(log, raw_id=raw_id, error=error, delivered=delivery.num_delivered)
            await self._settle(delivery, "nak", raw_id)


async def _settle_op(delivery: Delivery, op: str) -> None:
    if op == "ack":
        await delivery.ack()
    elif op == "nak":
        await delivery.nak(NAK_DELAY_S)
    elif op == "nak0":
        await delivery.nak(0)
    else:
        await delivery.term()


def _merge(first: list[Redaction], more: Mapping[str, int]) -> list[Redaction]:
    """Capture's redactions plus the gate's, summed per rule, in first-seen order."""
    totals: dict[str, int] = {}
    for r in first:
        totals[r.rule] = totals.get(r.rule, 0) + r.count
    for rule, count in more.items():
        if count:
            totals[rule] = totals.get(rule, 0) + count
    return [Redaction(rule=rule, count=count) for rule, count in totals.items()]
