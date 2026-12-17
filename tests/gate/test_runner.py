"""GateRunner: the gate's one loop (fetch -> handle -> tick -> heartbeat) against fakes.

The runner owns the only task that touches ``GateService``, so ``handle`` and ``tick`` never
overlap (DESIGN 8). Time comes from the fake clock, which the fake source advances while
"waiting" for messages.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from gate_fakes import (
    Boom,
    FakeClock,
    FakeCrops,
    FakePublisher,
    FakeScrubber,
    FakeStore,
    Journal,
    ScriptedModel,
    assert_ordered,
    classification,
    delivery,
    raw_event,
    ulid,
)

from seesaw.gate.ports import Delivery, Hold, Publish, Release
from seesaw.gate.runner import GateRunner, LoopConfig
from seesaw.gate.service import GateService

T0 = 1796290000000


@dataclass
class FakeSource:
    clock: FakeClock
    batches: list[list[Delivery] | Exception] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    on_fetch: Callable[[int], None] | None = None
    """Called with the fetch number before answering (to stop the runner, change the model)."""

    async def fetch(self, batch: int, timeout_s: float) -> Sequence[Delivery]:
        self.timeouts.append(timeout_s)
        if self.on_fetch is not None:
            self.on_fetch(len(self.timeouts))
        if self.batches:
            item = self.batches.pop(0)
            if isinstance(item, Exception):
                raise item
            assert len(item) <= batch
            return item
        self.clock.mono += timeout_s * 1000  # nothing arrived: the wait used the whole timeout
        self.clock.now += round(timeout_s * 1000)
        return []


@dataclass
class FakeHealth:
    sent: list[dict[str, Any]] = field(default_factory=list)
    failures: int = 0

    async def publish(self, data: bytes) -> None:
        if self.failures:
            self.failures -= 1
            raise Boom("heartbeat publish failed")
        self.sent.append(json.loads(data))


class Rig:
    def __init__(self, *answers: Any, config: LoopConfig | None = None) -> None:
        self.journal = Journal()
        self.clock = FakeClock(now=T0, mono=0.0)
        self.model = ScriptedModel(list(answers) or [Hold()], clock=self.clock)
        self.store = FakeStore(self.journal)
        self.publisher = FakePublisher(self.journal)
        self.gate = GateService(
            model=self.model,
            store=self.store,
            publisher=self.publisher,
            scrubber=FakeScrubber(),
            crops=FakeCrops(),
            clock=self.clock,
        )
        self.source = FakeSource(self.clock)
        self.health = FakeHealth()
        self.ticks: list[float] = []
        original_tick = self.model.tick

        def counting_tick(now_ms: int) -> Sequence[Release]:
            self.ticks.append(self.clock.mono)
            return original_tick(now_ms)

        self.model.tick = counting_tick  # type: ignore[method-assign]
        self.runner = GateRunner(
            gate=self.gate,
            source=self.source,
            health=self.health,
            clock=self.clock,
            config=config
            or LoopConfig(
                tick_interval_s=0.25, heartbeat_interval_s=30.0, fetch_batch=16, error_backoff_s=0
            ),
            version="0.1.0",
            stats=lambda: {"reconnects": 3},
        )

    def stop_at_mono(self, ms: float) -> None:
        def check(_: int) -> None:
            if self.clock.mono >= ms:
                self.runner.stop()

        self.source.on_fetch = check


async def test_ticks_on_cadence_while_idle():
    rig = Rig()
    rig.stop_at_mono(1000)
    await rig.runner.run()
    # one tick at start, then one every 250 ms of (fake) waiting, plus the final shutdown tick
    gaps = [b - a for a, b in itertools_pairwise(rig.ticks[:-1])]
    assert gaps
    assert all(g == pytest.approx(250, abs=1) for g in gaps)
    assert all(0.05 <= t <= 0.25 for t in rig.source.timeouts)


def itertools_pairwise(xs: list[float]) -> list[tuple[float, float]]:
    return list(itertools.pairwise(xs))


async def test_fetch_timeout_is_floored_above_the_nats_expires_deduction():
    """The fetch timeout is floored at 150 ms. nats-py 2.17 deducts only 100 us for
    ``expires``; the floor guards a client that deducts up to 100 ms, where a shorter fetch
    would leave a pull request that never expires (review round 1). It also stops spinning."""
    rig = Rig(config=LoopConfig(tick_interval_s=0.01, heartbeat_interval_s=30.0, fetch_batch=4))
    rig.stop_at_mono(600)
    await rig.runner.run()
    assert LoopConfig(0.25, 30.0, 16).min_fetch_s >= 0.15
    assert min(rig.source.timeouts) >= 0.15


async def test_a_slow_batch_still_ticks_between_messages():
    """Each handle blocks 1 s (a stalled KV): the tick may slip by one handle, never by a
    whole batch, so held events are not left past ack_wait (review round 1)."""
    rig = Rig(Publish(classification()))
    slow_get = rig.store.get

    async def stalled_get(key: str) -> bytes | None:
        rig.clock.mono += 1000
        return await slow_get(key)

    rig.store.get = stalled_get  # type: ignore[method-assign]
    rig.source.batches = [[delivery(rig.journal, raw_event(n), seq=n) for n in range(1, 17)]]
    rig.source.on_fetch = lambda n: rig.runner.stop() if n == 1 else None
    await rig.runner.run()
    assert len(rig.publisher.memos()) == 16
    gaps = [b - a for a, b in itertools_pairwise(rig.ticks)]
    assert len(rig.ticks) >= 16
    assert max(gaps) <= 250 + 1000 + 10  # one tick interval plus one handle


async def test_held_events_are_released_by_a_later_tick_in_order():
    rig = Rig(Hold())
    docs = [raw_event(n) for n in (1, 2)]
    rig.source.batches = [[delivery(rig.journal, d, seq=i + 1) for i, d in enumerate(docs)]]

    def on_fetch(n: int) -> None:
        if n == 2:  # after both were handled (held), the model releases them on the next tick
            rig.model.releases = [
                Release(
                    winner_id=ulid(2),
                    held_ids=(ulid(1), ulid(2)),
                    aggregate_count=2,
                    classification=classification("terminal_output"),
                )
            ]
        if rig.clock.mono >= 1000:
            rig.runner.stop()

    rig.source.on_fetch = on_fetch
    await rig.runner.run()
    assert [m["id"] for m in rig.publisher.memos()] == [ulid(2)]
    assert rig.journal.ops(ulid(1)) == ["ack"]
    assert rig.journal.ops(ulid(2)) == ["kv", "memo", "ack"]
    assert_ordered(rig.journal)
    assert rig.gate.held == 0


async def test_heartbeats_carry_counters_latency_and_stop_status():
    rig = Rig(
        Publish(classification()),
        config=LoopConfig(tick_interval_s=0.25, heartbeat_interval_s=1.0, fetch_batch=16),
    )
    rig.source.batches = [[delivery(rig.journal, raw_event(1), seq=1)]]
    rig.stop_at_mono(2600)
    await rig.runner.run()
    beats = rig.health.sent
    assert [b["status"] for b in beats] == ["running", "running", "running", "stopping"]
    last = beats[-1]
    assert last["proc"] == "gate"
    assert last["version"] == "0.1.0"
    assert last["counters"]["published"] == 1
    assert last["handled"] == 1
    assert last["held"] == 0
    assert last["reconnects"] == 3
    assert sum(last["handle_ms"].values()) == 1
    assert set(last["handle_ms"]) == {"le_5", "le_25", "le_100", "le_250", "le_1000", "gt_1000"}
    assert isinstance(last["ts_ms"], int)
    assert last["uptime_s"] >= 2


async def test_heartbeat_has_no_captured_text():
    rig = Rig(Publish(classification()))
    rig.source.batches = [
        [delivery(rig.journal, raw_event(1, text="secret-ish words here"), seq=1)]
    ]
    rig.stop_at_mono(500)
    await rig.runner.run()
    assert "secret-ish" not in json.dumps(rig.health.sent)


async def test_shutdown_runs_a_final_tick_then_naks_what_is_still_held():
    rig = Rig(Hold())
    docs = [raw_event(n, title=f"w{n}") for n in (1, 2, 3)]
    rig.source.batches = [[delivery(rig.journal, d, seq=i + 1) for i, d in enumerate(docs)]]

    def on_fetch(n: int) -> None:
        if n == 2:
            rig.runner.stop()
            # due at shutdown: the final tick publishes 1; 2 and 3 are still in open buckets
            rig.model.releases = [
                Release(ulid(1), (ulid(1),), 1, classification("terminal_output"))
            ]

    rig.source.on_fetch = on_fetch
    await rig.runner.run()
    assert rig.journal.ops(ulid(1)) == ["kv", "memo", "ack"]
    assert rig.journal.ops(ulid(2)) == ["nak:0"]
    assert rig.journal.ops(ulid(3)) == ["nak:0"]
    assert rig.gate.held == 0
    assert rig.health.sent[-1]["status"] == "stopping"
    assert rig.health.sent[-1]["counters"]["abandoned"] == 2


async def test_a_batch_in_hand_is_finished_before_stopping():
    rig = Rig(Publish(classification()))
    docs = [raw_event(n) for n in (1, 2, 3)]
    rig.source.batches = [[delivery(rig.journal, d, seq=i + 1) for i, d in enumerate(docs)]]
    rig.source.on_fetch = lambda n: rig.runner.stop() if n == 1 else None
    await rig.runner.run()
    assert [rig.journal.ops(ulid(n)) for n in (1, 2, 3)] == [["kv", "memo", "ack"]] * 3
    assert len(rig.source.timeouts) == 1


async def test_fetch_errors_are_counted_and_the_loop_continues():
    rig = Rig(Publish(classification()))
    rig.source.batches = [Boom("connection closed"), [delivery(rig.journal, raw_event(1))]]
    rig.stop_at_mono(500)
    await rig.runner.run()
    assert rig.runner.counters["fetch_error"] == 1
    assert rig.journal.ops(ulid(1)) == ["kv", "memo", "ack"]


async def test_heartbeat_failure_is_counted_not_fatal():
    rig = Rig(config=LoopConfig(tick_interval_s=0.25, heartbeat_interval_s=0.5, fetch_batch=16))
    rig.health.failures = 1
    rig.stop_at_mono(1100)
    await rig.runner.run()
    assert rig.runner.counters["heartbeat_error"] == 1
    assert rig.health.sent[-1]["counters"]["heartbeat_error"] == 1


class Crash(BaseException):
    """A process death in the middle of a call (not an error the gate may handle)."""


async def test_a_crash_inside_handle_escapes_the_loop_without_settling():
    rig = Rig(Publish(classification()))
    rig.source.batches = [[delivery(rig.journal, raw_event(1))]]

    async def die(subject: str, data: bytes, msg_id: str) -> None:
        raise Crash

    rig.publisher.publish = die  # type: ignore[method-assign]
    with pytest.raises(Crash):
        await rig.runner.run()
    assert rig.journal.ops(ulid(1)) == ["kv"]  # stored, never acked: the server redelivers


async def test_stop_is_idempotent_and_safe_before_run():
    rig = Rig()
    rig.runner.stop()
    rig.runner.stop()
    await rig.runner.run()
    assert rig.health.sent[-1]["status"] == "stopping"
    assert rig.runner.stop_requested


async def test_abandon_held_naks_without_delay_and_counts_failures():
    rig = Rig(Hold())
    ok = delivery(rig.journal, raw_event(1, title="a"), seq=1)
    broken = delivery(rig.journal, raw_event(2, title="b"), seq=2, fail=frozenset({"nak"}))
    await rig.gate.handle(ok)
    await rig.gate.handle(broken)
    assert rig.gate.held == 2
    assert await rig.gate.abandon_held() == 2
    assert rig.gate.held == 0
    assert rig.journal.ops(ulid(1)) == ["nak:0"]
    assert rig.gate.counters["settle_error"] == 1
    assert rig.gate.counters["abandoned"] == 2


async def test_extra_counters_join_the_heartbeat_counters():
    """The second opinion counts on its own (julia-eval DESIGN 9.5); doctor reads one map."""
    rig = Rig([])
    runner = GateRunner(
        gate=rig.gate,
        source=rig.source,
        health=rig.health,
        clock=rig.clock,
        config=LoopConfig(tick_interval_s=0.25, heartbeat_interval_s=30.0, fetch_batch=16),
        version="0.1.0",
        extra_counters=lambda: {"second_opinion_asked": 2},
    )
    rig.gate.counters["published"] = 1
    assert runner.snapshot("running")["counters"] == {"published": 1, "second_opinion_asked": 2}
