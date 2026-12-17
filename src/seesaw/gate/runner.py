"""The gate's loop: fetch -> handle -> tick -> heartbeat, all from one task.

``GateService`` must see ``handle`` and ``tick`` one call at a time (DESIGN 8), so the tick
does not get its own task: the loop fetches with a timeout no longer than the time to the next
tick, handles what arrived (ticking between messages when one is due), then ticks and
heartbeats when they are due. A bucket therefore closes at most one tick interval plus one
``handle`` late.

The runner defines the two ports it consumes beyond the gate's own: ``RawSource`` (the durable
pull consumer) and ``HealthSink`` (core NATS heartbeats).

Shutdown (``stop``): finish the batch in hand, run one last tick (buckets already past their
close are published rather than handed back), nak every event still held with no delay so the
next gate gets them at once instead of after ``ack_wait``, then send a final heartbeat with
status ``stopping``. Closing the connection is the caller's job.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from seesaw.gate.ports import Clock, Delivery
from seesaw.gate.service import GateService
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

FETCH_FAILED = EVENTS.define(
    3001, "gate_fetch_failed", logging.WARNING, "fetch from the raw consumer failed ({error})"
)
HEARTBEAT_FAILED = EVENTS.define(
    3002, "gate_heartbeat_failed", logging.WARNING, "heartbeat publish failed ({error})"
)
STOPPING = EVENTS.define(
    3003,
    "gate_stopping",
    logging.INFO,
    "gate stopping: {held} held event(s) handed back, {handled} handled",
)

HANDLE_MS_BOUNDS = (5, 25, 100, 250, 1000)
"""Upper bounds of the handle-latency histogram (NFR-P2: decision-to-memo p95 <= 250 ms)."""
HANDLE_MS_KEYS = (*(f"le_{b}" for b in HANDLE_MS_BOUNDS), f"gt_{HANDLE_MS_BOUNDS[-1]}")


class RawSource(Protocol):
    async def fetch(self, batch: int, timeout_s: float) -> Sequence[Delivery]:
        """Up to ``batch`` deliveries; empty when none arrived within ``timeout_s``."""
        ...


class HealthSink(Protocol):
    async def publish(self, data: bytes) -> None: ...


@dataclass(frozen=True, slots=True)
class LoopConfig:
    tick_interval_s: float
    heartbeat_interval_s: float
    fetch_batch: int
    min_fetch_s: float = 0.15
    """Floor on the fetch timeout, so a due tick can never make the loop spin. Above 100 ms
    so a pull request's ``expires`` (the timeout less nats-py's deduction: 100 us in 2.17,
    100 ms in some clients) always stays positive and the server expires it."""
    error_backoff_s: float = 1.0
    """Pause after a failed fetch (e.g. while reconnecting)."""


class GateRunner:
    def __init__(
        self,
        *,
        gate: GateService,
        source: RawSource,
        health: HealthSink,
        clock: Clock,
        config: LoopConfig,
        version: str,
        stats: Callable[[], Mapping[str, int]] | None = None,
        extra_counters: Callable[[], Mapping[str, int]] | None = None,
    ) -> None:
        self._gate = gate
        self._source = source
        self._health = health
        self._clock = clock
        self._cfg = config
        self._version = version
        self._stats = stats
        self._extra_counters = extra_counters
        self._stop = asyncio.Event()
        self.counters: Counter[str] = Counter()
        self.handled = 0
        self._handle_ms = [0] * len(HANDLE_MS_KEYS)
        self._started_ms = clock.monotonic_ms()

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        """Ask the loop to stop after the batch in hand. Safe to call more than once."""
        self._stop.set()

    async def wait_stop_requested(self) -> None:
        await self._stop.wait()

    async def run(self) -> None:
        """Run until ``stop``. Exceptions from the gate never escape (it settles everything);
        a ``BaseException`` (cancellation, a simulated crash) does, leaving events unacked."""
        tick_ms = self._cfg.tick_interval_s * 1000
        beat_ms = self._cfg.heartbeat_interval_s * 1000
        next_tick = next_beat = self._clock.monotonic_ms()
        while not self._stop.is_set():
            now = self._clock.monotonic_ms()
            if now >= next_tick:
                await self._gate.tick()
                next_tick = now + tick_ms
            if now >= next_beat:
                await self._heartbeat("running")
                next_beat = now + beat_ms
            wait_s = max(self._cfg.min_fetch_s, (next_tick - self._clock.monotonic_ms()) / 1000)
            try:
                batch = await self._source.fetch(self._cfg.fetch_batch, wait_s)
            except Exception as exc:
                self.counters["fetch_error"] += 1
                FETCH_FAILED(log, error=type(exc).__name__)
                if not self._stop.is_set():
                    await self._pause(self._cfg.error_backoff_s)
                continue
            for delivery in batch:  # the whole batch, even if stop arrived meanwhile
                started = self._clock.monotonic_ms()
                await self._gate.handle(delivery)
                done = self._clock.monotonic_ms()
                self._observe(done - started)
                if done >= next_tick:  # a slow batch delays the tick by one handle, not all
                    await self._gate.tick()
                    next_tick = done + tick_ms
        await self._shutdown()

    async def _shutdown(self) -> None:
        await self._gate.tick()
        held = await self._gate.abandon_held()
        STOPPING(log, held=held, handled=self.handled)
        await self._heartbeat("stopping")

    async def _pause(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with contextlib.suppress(TimeoutError):  # wake early on stop
            await asyncio.wait_for(self._stop.wait(), seconds)

    def _observe(self, elapsed_ms: float) -> None:
        self.handled += 1
        self._handle_ms[bisect_left(HANDLE_MS_BOUNDS, elapsed_ms)] += 1

    def snapshot(self, status: str) -> dict[str, object]:
        """The heartbeat document: metadata and counters only, never captured text."""
        counters = Counter(self._gate.counters)
        counters.update(self.counters)
        if self._extra_counters is not None:
            counters.update(self._extra_counters())
        doc: dict[str, object] = {
            "proc": "gate",
            "status": status,
            "version": self._version,
            "ts_ms": time.time_ns() // 1_000_000,
            "uptime_s": round((self._clock.monotonic_ms() - self._started_ms) / 1000, 3),
            "handled": self.handled,
            "held": self._gate.held,
            "counters": dict(sorted(counters.items())),
            "handle_ms": dict(zip(HANDLE_MS_KEYS, self._handle_ms, strict=True)),
        }
        if self._stats is not None:
            doc.update(self._stats())
        return doc

    async def _heartbeat(self, status: str) -> None:
        try:
            data = json.dumps(self.snapshot(status), separators=(",", ":")).encode()
            await self._health.publish(data)
        except Exception as exc:
            self.counters["heartbeat_error"] += 1
            HEARTBEAT_FAILED(log, error=type(exc).__name__)
