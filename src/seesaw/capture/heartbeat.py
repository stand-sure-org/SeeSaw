"""The capture heartbeat on ``seesaw.ops.v1.health.capture`` (AC7.2, AC7.5, AC4.3; K9a slice B).

Core NATS through the ``HealthSink`` port, every ``nats.heartbeat_s`` (30 s), plus one at
start and one at stop, like the gate's (DESIGN 8, ``gate.runner``). ``build_heartbeat`` is
pure: a ``HeartbeatSnapshot`` in, compact JSON bytes out. ``CaptureHeartbeat`` takes the
snapshot from the service and the crop worker on the asyncio thread (their ``counters()``
copy under the GIL or a lock) and never raises.

The document, metadata only (never a title, text or pixels; NFR-S4):

  proc, status (``running``/``stopping``), version, ts_ms, uptime_s,
  permission_missing  the grants missing *now*, on every beat (level-triggered):
                      ``accessibility`` (the service's trust state, K6) and
                      ``screen_recording`` (crops turned off for good, AC4.3)
  crops_enabled       ``crops.enabled``
  outbox              {text, visual}: events waiting, incl. those kept across an outage
  latency_ms          {samples, p50, p95}: focus-settled to acked (NFR-P1), nearest rank
  counters            the service's and the crop worker's, merged (crop keys are prefixed
                      ``crop_``), plus ``heartbeat_error``; ``redactions`` counts scrubber hits
  signals             one-off crop ``HealthSignal``s (AC4.3), kept until the sink accepts a
                      beat carrying them; a failed beat is just missed and the next carries
                      them. Core NATS: accepted means buffered, not delivered (a beat taken
                      while reconnecting is lost if the reconnect fails), so the
                      level-triggered ``permission_missing`` is the durable signal

The heartbeat defines the two views it reads (ISP): ``CaptureStats`` and ``CropStats``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from seesaw.capture.crops import HealthSignal
from seesaw.capture.ports import Clock, HealthSink
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

HEARTBEAT_FAILED = EVENTS.define(
    4032,
    "capture_heartbeat_failed",
    logging.WARNING,
    "capture heartbeat not sent ({error}); {signals} health signal(s) kept for the next",
)

TICK_FAILED = EVENTS.define(
    4033,
    "capture_heartbeat_tick_failed",
    logging.WARNING,
    "capture heartbeat tick hook failed ({error}); heartbeats continue",
)

MAX_SIGNALS = 16
"""Bound on retained crop health signals (in practice one per process: AC4.3 once)."""


class CaptureStats(Protocol):
    """What the heartbeat reads from ``CaptureService``."""

    @property
    def trusted(self) -> bool: ...
    def counters(self) -> Counter[str]: ...
    def latency_ms(self) -> list[float]: ...
    def pending(self) -> int: ...


class CropStats(Protocol):
    """What the heartbeat reads from ``CropService``."""

    @property
    def enabled(self) -> bool: ...
    @property
    def permission_missing(self) -> bool: ...
    def counters(self) -> Counter[str]: ...
    def pending_visuals(self) -> int: ...
    def take_health_signals(self) -> list[HealthSignal]: ...


@dataclass(frozen=True, slots=True)
class HeartbeatSnapshot:
    status: str
    version: str
    ts_ms: int
    uptime_s: float
    accessibility_trusted: bool
    screen_recording_missing: bool
    crops_enabled: bool
    pending: int
    pending_visuals: int
    latency_ms: Sequence[float]
    counters: Mapping[str, int]
    signals: Sequence[HealthSignal]


def percentile(samples: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (``q`` in 0-100); None without samples."""
    if not samples:
        return None
    ordered = sorted(samples)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def build_heartbeat(s: HeartbeatSnapshot) -> bytes:
    missing = []
    if not s.accessibility_trusted:
        missing.append("accessibility")
    if s.screen_recording_missing:
        missing.append("screen_recording")
    doc: dict[str, object] = {
        "proc": "capture",
        "status": s.status,
        "version": s.version,
        "ts_ms": s.ts_ms,
        "uptime_s": s.uptime_s,
        "permission_missing": missing,
        "crops_enabled": s.crops_enabled,
        "outbox": {"text": s.pending, "visual": s.pending_visuals},
        "latency_ms": {
            "samples": len(s.latency_ms),
            "p50": percentile(s.latency_ms, 50),
            "p95": percentile(s.latency_ms, 95),
        },
        "counters": dict(sorted(s.counters.items())),
        "signals": [{"name": g.name, "permission": g.permission} for g in s.signals],
    }
    return json.dumps(doc, separators=(",", ":")).encode()


class CaptureHeartbeat:
    def __init__(
        self,
        *,
        service: CaptureStats,
        crops: CropStats | None,
        sink: HealthSink,
        clock: Clock,
        version: str,
    ) -> None:
        self._service = service
        self._crops = crops
        self._sink = sink
        self._clock = clock
        self._version = version
        self._started_ms = clock.monotonic_ms()
        self._signals: list[HealthSignal] = []
        self._errors = 0

    def snapshot(self, status: str) -> HeartbeatSnapshot:
        crops = self._crops
        counters = Counter(self._service.counters())
        if crops is not None:
            counters.update(crops.counters())
            self._signals.extend(crops.take_health_signals())
            del self._signals[:-MAX_SIGNALS]
        counters["heartbeat_error"] = self._errors
        return HeartbeatSnapshot(
            status=status,
            version=self._version,
            ts_ms=self._clock.now_ms(),
            uptime_s=round((self._clock.monotonic_ms() - self._started_ms) / 1000, 3),
            accessibility_trusted=self._service.trusted,
            screen_recording_missing=crops is not None and crops.permission_missing,
            crops_enabled=crops is not None and crops.enabled,
            pending=self._service.pending(),
            pending_visuals=0 if crops is None else crops.pending_visuals(),
            latency_ms=self._service.latency_ms(),
            counters=counters,
            signals=tuple(self._signals),
        )

    async def beat(self, status: str = "running") -> bool:
        """Send one heartbeat. True if the sink took it; then the signals it carried are
        done (core NATS: taken means buffered, not delivered; ``permission_missing`` repeats
        every beat, so a lost signal is still reported). False (counted, logged) leaves them
        for the next beat. Never raises."""
        try:
            snap = self.snapshot(status)
            await self._sink.publish(build_heartbeat(snap))
        except Exception as exc:
            self._errors += 1
            HEARTBEAT_FAILED(log, error=type(exc).__name__, signals=len(self._signals))
            return False
        sent = len(snap.signals)
        del self._signals[:sent]  # only those it carried: one taken meanwhile stays
        return True

    async def run(
        self,
        interval_s: float,
        stop: asyncio.Event,
        *,
        on_tick: Callable[[], None] = lambda: None,
    ) -> None:
        """Beat at start, every ``interval_s``, and once more (``stopping``) after ``stop``.
        ``on_tick`` runs after each ``running`` beat, sent or not (capture re-runs its flush,
        so events kept across an outage drain on an idle desktop); it never stops the run."""
        while not stop.is_set():
            await self.beat("running")
            try:
                on_tick()
            except Exception as exc:
                TICK_FAILED(log, error=type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval_s)
        await self.beat("stopping")
