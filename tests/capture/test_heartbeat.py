"""K9a slice B: the capture heartbeat on ``seesaw.ops.v1.health.capture`` (AC7.2, AC7.5, AC4.3).

``build_heartbeat`` is pure (a snapshot in, bytes out); ``CaptureHeartbeat`` reads the
service and the crop worker, keeps crop health signals until a beat carrying them is out,
and never raises. Metadata only: no title, text or pixels ever.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from capture_fakes import TERMINAL, FakeAdapter, FakePublisher, extraction, rig
from crop_fakes import crop_rig, request
from planted import github_pat, seeded

from seesaw import __version__
from seesaw.capture.crops import HealthSignal
from seesaw.capture.heartbeat import (
    CaptureHeartbeat,
    HeartbeatSnapshot,
    build_heartbeat,
    percentile,
)
from seesaw.capture.ports import HealthSink
from seesaw.privacy.scrubber import GitleaksScrubber


def snapshot(**overrides: object) -> HeartbeatSnapshot:
    base: dict[str, object] = {
        "status": "running",
        "version": "0.1.0",
        "ts_ms": 1796290000000,
        "uptime_s": 12.5,
        "accessibility_trusted": True,
        "screen_recording_missing": False,
        "crops_enabled": False,
        "pending": 0,
        "pending_visuals": 0,
        "latency_ms": (),
        "counters": {},
        "signals": (),
    }
    base.update(overrides)
    return HeartbeatSnapshot(**base)  # type: ignore[arg-type]


# --- the pure builder ---------------------------------------------------------------------------


def test_the_payload_shape() -> None:
    doc = json.loads(
        build_heartbeat(
            snapshot(
                accessibility_trusted=False,
                screen_recording_missing=True,
                crops_enabled=True,
                pending=3,
                pending_visuals=1,
                latency_ms=[float(n) for n in range(1, 101)],
                counters={"published": 7, "redactions": 2, "crop_published": 1},
                signals=[HealthSignal("permission_missing", "screen_recording")],
            )
        )
    )
    assert doc == {
        "proc": "capture",
        "status": "running",
        "version": "0.1.0",
        "ts_ms": 1796290000000,
        "uptime_s": 12.5,
        "permission_missing": ["accessibility", "screen_recording"],
        "crops_enabled": True,
        "outbox": {"text": 3, "visual": 1},
        "latency_ms": {"samples": 100, "p50": 50.0, "p95": 95.0},
        "counters": {"crop_published": 1, "published": 7, "redactions": 2},
        "signals": [{"name": "permission_missing", "permission": "screen_recording"}],
    }


def test_a_healthy_beat_still_says_no_permission_is_missing() -> None:
    """Level-triggered: every beat states the permission state, not only a change."""
    doc = json.loads(build_heartbeat(snapshot()))
    assert doc["permission_missing"] == []
    assert doc["signals"] == []
    assert doc["latency_ms"] == {"samples": 0, "p50": None, "p95": None}


def test_counters_are_sorted_and_compact_json() -> None:
    data = build_heartbeat(snapshot(counters={"b": 1, "a": 2}))
    assert b'"counters":{"a":2,"b":1}' in data
    assert b" " not in data


@pytest.mark.parametrize(
    ("samples", "q", "want"),
    [
        ([], 50, None),
        ([7.0], 50, 7.0),
        ([7.0], 95, 7.0),
        ([3.0, 1.0, 2.0], 50, 2.0),
        ([1.0, 2.0, 3.0, 4.0], 50, 2.0),  # nearest rank: ceil(0.5 * 4) = 2nd
        ([1.0, 2.0, 3.0, 4.0], 95, 4.0),
        ([float(n) for n in range(1, 21)], 95, 19.0),
    ],
)
def test_percentile_is_nearest_rank(samples: list[float], q: float, want: float | None) -> None:
    assert percentile(samples, q) == want


# --- the loop object -----------------------------------------------------------------------------


class Sink:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.fail = False

    async def publish(self, data: bytes) -> None:
        if self.fail:
            raise ConnectionError("disconnected")
        self.sent.append(json.loads(data))


def heartbeat(sink: HealthSink, *, crops: bool = True, **rig_kw: object):  # type: ignore[no-untyped-def]
    r = rig(**rig_kw)  # type: ignore[arg-type]
    c = crop_rig() if crops else None
    clock = r.clock
    hb = CaptureHeartbeat(
        service=r.service,
        crops=None if c is None else c.crops,
        sink=sink,
        clock=clock,
        version=__version__,
    )
    return hb, r, c


async def test_a_beat_reads_service_and_crop_counters_latency_and_depth() -> None:
    sink = Sink()
    hb, r, _ = heartbeat(sink)
    for n in range(2):
        r.service.on_launch(TERMINAL)
        r.service.signal(TERMINAL.pid, "activate")
        r.clock.advance(1000)
        r.service.step()
        if n == 0:
            r.clock.advance(250)
            assert await r.service.flush(FakePublisher()) == 1
    r.clock.advance(1250)
    assert await hb.beat() is True
    [doc] = sink.sent
    assert doc["latency_ms"] == {"samples": 1, "p50": 1250.0, "p95": 1250.0}
    assert doc["proc"] == "capture"
    assert doc["version"] == __version__
    assert doc["ts_ms"] == r.clock.now_ms()
    assert doc["uptime_s"] == 3.5
    assert doc["outbox"] == {"text": 1, "visual": 0}
    counters = doc["counters"]
    assert isinstance(counters, dict)
    assert counters["queued"] == 2
    assert counters["published"] == 1
    assert counters["crop_queue_overflow"] == 0  # the crop worker's counters are merged in
    assert counters["heartbeat_error"] == 0
    assert doc["crops_enabled"] is True
    assert doc["permission_missing"] == []


async def test_accessibility_missing_is_reported_on_every_beat() -> None:
    sink = Sink()
    hb, r, _ = heartbeat(sink, trusted=lambda: False)
    r.service.step()  # the hint says revoked
    for _ in range(3):
        assert await hb.beat()
    assert [d["permission_missing"] for d in sink.sent] == [["accessibility"]] * 3


async def test_screen_recording_missing_is_reported_on_every_beat() -> None:
    sink = Sink()
    hb, _, c = heartbeat(sink)
    c.screen.on = False
    c.crops.request(request())
    c.crops.run_once()
    assert c.crops.permission_missing
    for _ in range(3):
        assert await hb.beat()
    assert [d["permission_missing"] for d in sink.sent] == [["screen_recording"]] * 3
    # the one-off signal (AC4.3) rides the first beat only
    assert [len(d["signals"]) for d in sink.sent] == [1, 0, 0]  # type: ignore[arg-type]


async def test_a_signal_is_kept_until_a_beat_carrying_it_is_out() -> None:
    sink = Sink()
    hb, _, c = heartbeat(sink)
    c.screen.on = False
    c.crops.request(request())
    c.crops.run_once()
    sink.fail = True
    assert await hb.beat() is False  # missed: disconnected
    assert await hb.beat() is False
    sink.fail = False
    assert await hb.beat() is True
    assert await hb.beat() is True
    want = [{"name": "permission_missing", "permission": "screen_recording"}]
    assert [d["signals"] for d in sink.sent] == [want, []]
    assert sink.sent[0]["counters"]["heartbeat_error"] == 2  # type: ignore[index]


async def test_a_failed_beat_is_counted_and_logged_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    sink = Sink()
    sink.fail = True
    hb, _, _ = heartbeat(sink)
    assert await hb.beat() is False
    [rec] = [x for x in caplog.records if getattr(x, "event", "") == "capture_heartbeat_failed"]
    assert rec.fields == {"error": "ConnectionError", "signals": 0}  # type: ignore[attr-defined]


async def test_without_crops_the_beat_still_goes_out() -> None:
    sink = Sink()
    hb, _, _ = heartbeat(sink, crops=False)
    assert await hb.beat()
    [doc] = sink.sent
    assert doc["crops_enabled"] is False
    assert doc["outbox"] == {"text": 0, "visual": 0}
    assert doc["signals"] == []


async def test_redactions_are_counted_and_no_text_reaches_the_heartbeat() -> None:
    """AC7.2: the scrubber's redactions are a heartbeat counter (counted when the event is
    queued); the beat carries the count, never the secret or the text."""
    rng = seeded(92)
    secrets = [github_pat(rng) for _ in range(3)]
    sink = Sink()
    hb, r, _ = heartbeat(
        sink,
        adapter=FakeAdapter(
            result=extraction(
                title=f"t {secrets[0]}", text=f"a {secrets[1]} b {secrets[2]} FAIL src"
            )
        ),
        scrubber=GitleaksScrubber(),
    )
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")
    r.clock.advance(1000)
    assert r.service.step() == 1
    assert r.service.counters()["redactions"] == 3
    assert await hb.beat()
    raw = json.dumps(sink.sent)
    assert sink.sent[0]["counters"]["redactions"] == 3  # type: ignore[index]
    for s in [*secrets, "FAIL src", "npm test"]:
        assert s not in raw


async def test_run_beats_at_start_every_interval_and_once_when_stopping() -> None:
    sink = Sink()
    hb, _, _ = heartbeat(sink)
    stop = asyncio.Event()
    task = asyncio.create_task(hb.run(0.02, stop))
    await asyncio.sleep(0.07)
    stop.set()
    await asyncio.wait_for(task, 1)
    statuses = [d["status"] for d in sink.sent]
    assert statuses[0] == "running"
    assert statuses[-1] == "stopping"
    assert statuses.count("running") >= 3


async def test_run_survives_failed_beats() -> None:
    sink = Sink()
    sink.fail = True
    hb, _, _ = heartbeat(sink)
    stop = asyncio.Event()
    task = asyncio.create_task(hb.run(0.01, stop))
    await asyncio.sleep(0.05)
    sink.fail = False
    await asyncio.sleep(0.03)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert sink.sent
    assert sink.sent[-1]["status"] == "stopping"


async def test_on_tick_follows_every_running_beat_even_a_failed_one() -> None:
    """K9a slice C: capture notifies its flush on each tick, so events kept across an outage
    drain on an idle desktop. Not after the ``stopping`` beat (the stop path flushes)."""
    sink = Sink()
    sink.fail = True
    hb, _, _ = heartbeat(sink)
    stop = asyncio.Event()
    ticks: list[int] = []
    attempts = 0
    real_beat = hb.beat

    async def counting_beat(status: str = "running") -> bool:
        nonlocal attempts
        if status == "running":
            attempts += 1
        return await real_beat(status)

    hb.beat = counting_beat  # type: ignore[method-assign]
    task = asyncio.create_task(hb.run(0.01, stop, on_tick=lambda: ticks.append(attempts)))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert len(ticks) >= 3
    assert ticks == list(range(1, len(ticks) + 1))  # one tick per running beat, after it


async def test_a_raising_on_tick_does_not_stop_the_heartbeat(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = Sink()
    hb, _, _ = heartbeat(sink)
    stop = asyncio.Event()

    def boom() -> None:
        raise RuntimeError("never logged")

    task = asyncio.create_task(hb.run(0.01, stop, on_tick=boom))
    await asyncio.sleep(0.04)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert [d["status"] for d in sink.sent].count("running") >= 2
    assert sink.sent[-1]["status"] == "stopping"
    assert "never logged" not in caplog.text
