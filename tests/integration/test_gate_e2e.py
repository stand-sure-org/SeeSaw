"""PLAN G4 exit criterion: the gate end to end against an ephemeral nats-server.

Raw events go in as ``seesaw-capture``; memos and payloads are read back as ``seesaw-consumer``
(ypka's durable and direct KV gets). The expected output comes from an oracle: the same raw
documents run through the in-memory gate (G2 harness) with the same model configuration.

Timing is scaled down from the production topology so a restart test takes seconds. The
scaled values keep the production ordering (asserted in ``test_scaled_timing_chain``):
ack_wait < old 2 min memo duplicate window (scaled) < downtime < raw max_age
<= memo duplicate_window (the DESIGN 9.1 invariant) <= memo max_age.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest
from gate_fakes import (
    Boom,
    FakeClock,
    FakeCrops,
    FakePublisher,
    FakeStore,
    Journal,
    delivery,
    jpeg_bytes,
    raw_event,
    ulid,
)
from harness import Conn, Server, connect

from seesaw.contracts.models import Crop, Memo, Payload
from seesaw.gate.app import close
from seesaw.gate.config import check_timing
from seesaw.gate.model import ModelConfig, heuristic_model
from seesaw.gate.nats_ports import SystemClock, nats_ports
from seesaw.gate.ports import MemoPublisher
from seesaw.gate.runner import GateRunner, LoopConfig
from seesaw.gate.service import MAX_DELIVER, GateService
from seesaw.nats.accounts import CAPTURE, CONSUMER, GATE
from seesaw.nats.provision import provision
from seesaw.nats.topology import TOPOLOGY, Topology
from seesaw.privacy.scrubber import GitleaksScrubber

E2E = replace(
    TOPOLOGY,
    raw=replace(TOPOLOGY.raw, max_age_s=20.0, duplicate_window_s=2.0),
    memos=replace(TOPOLOGY.memos, duplicate_window_s=20.0),
    gate=replace(TOPOLOGY.gate, ack_wait_s=6.0),
)
MODEL = ModelConfig(window_ms=1000, park_ms=2000)
LOOP = LoopConfig(
    tick_interval_s=0.05, heartbeat_interval_s=30.0, fetch_batch=16, error_backoff_s=0.1
)
OLD_MEMO_DUP_WINDOW_S = 7.0
"""DESIGN v1.2's memo duplicate_window (2 min), scaled: shorter than the outage below."""
DOWNTIME_S = 8.0
CROP_W, CROP_H = 800, 600
REQUEST_TIMEOUT_S = 0.5
"""A local server answers in ms; small enough that the scaled ack_wait covers a stall."""

SCRUBBER = GitleaksScrubber(budget_ms=5000)
"""The real scrubber; a generous budget so a slow CI runner never turns into scrub_failure."""


def test_scaled_timing_chain():
    assert E2E.gate.ack_wait_s < OLD_MEMO_DUP_WINDOW_S < DOWNTIME_S < E2E.raw.max_age_s
    assert E2E.raw.max_age_s <= E2E.memos.duplicate_window_s <= E2E.memos.max_age_s
    assert E2E.raw.duplicate_window_s <= E2E.raw.max_age_s  # the server refuses otherwise
    assert E2E.gate.max_deliver == MAX_DELIVER  # the gate reads it from the default topology
    check_timing(LOOP.tick_interval_s, REQUEST_TIMEOUT_S, E2E, MODEL)


# --- the 100 raw events ----------------------------------------------------------------

SINGLES = [*range(1, 31), *range(96, 101)]  # 35 events, each its own window
BURSTS = [list(range(31 + 5 * b, 36 + 5 * b)) for b in range(4)]  # 4 x 5 in one window each
DUPLICATES = list(range(51, 71))  # 20 repeats of singles 1..20
LOW_INFO = list(range(71, 90))  # 19 short texts
PRIVATE = 90
VISUALS = list(range(91, 96))  # crops related to singles 21..25


def single(n: int) -> dict[str, Any]:
    kind = n % 3
    if kind == 0:
        return raw_event(
            n, pid=1000 + n, title=f"build {n}", text=f"compiling module {n} finished, 0 warnings"
        )
    if kind == 1:
        return raw_event(
            n,
            bundle_id="com.google.Chrome",
            app="Chrome",
            adapter="browser",
            pid=1000 + n,
            title=f"Scheduler guide {n}",
            url=f"https://docs.example.org/guide/{n}",
            text=f"chapter {n} explains how the scheduler balances work across queues",
            text_source="web_excerpt",
        )
    return raw_event(
        n,
        bundle_id="com.apple.dt.Xcode",
        app="Xcode",
        adapter="generic",
        pid=1000 + n,
        title=f"Model{n}.swift",
        document=f"/Users/dev/src/Model{n}.swift",
        text=f"struct Model{n} {{ let id: Int; var name: String; var tags: [String] }}",
        text_source="focused_value",
    )


def hundred() -> list[dict[str, Any]]:
    docs: dict[int, dict[str, Any]] = {n: single(n) for n in SINGLES}
    for b, burst in enumerate(BURSTS):
        for i, n in enumerate(burst):
            docs[n] = raw_event(
                n,
                bundle_id="com.apple.TextEdit",
                app="TextEdit",
                adapter="generic",
                pid=2000 + b,
                title=f"letter {b}.txt",
                text=f"draft {i} of letter {b}: the paragraph keeps growing " + "word " * i,
                text_source="focused_value",
            )
    for n in DUPLICATES:
        docs[n] = {**single(n - 50), "id": ulid(n)}
    for n in LOW_INFO:
        docs[n] = raw_event(n, pid=3000 + n, title=f"x{n}", text="ok")
    docs[PRIVATE] = raw_event(PRIVATE, pid=4000, title="private tab", text="a private browsing tab")
    docs[PRIVATE]["window"]["private"] = True
    for n in VISUALS:
        t = single(n - 70)
        docs[n] = raw_event(
            n,
            event_type="visual",
            pid=t["app"]["pid"],
            bundle_id=t["app"]["bundle_id"],
            app=t["app"]["name"],
            adapter=t["adapter"]["id"],
            title=t["window"]["title"],
            text=None,
            related_id=t["id"],
        )
        docs[n]["ax"] = {
            "health": "degraded",
            "reasons": ["no_text_role"],
            "elapsed_ms": 9,
            "nodes_visited": 4,
        }
    assert sorted(docs) == list(range(1, 101))
    return [docs[n] for n in range(1, 101)]


# --- oracle: the in-memory gate on the same input ------------------------------------------


def summary(memo: dict[str, Any]) -> tuple[Any, ...]:
    return (
        memo["event_type"],
        memo["bundle_id"],
        memo["classification"],
        memo["aggregate_count"],
        memo["has_crop"],
        memo["related_id"],
        memo["preview"],
    )


async def oracle(docs: list[dict[str, Any]], crop_bytes: int) -> dict[str, tuple[Any, ...]]:
    journal = Journal()
    clock = FakeClock(now=1796290000000)
    publisher = FakePublisher(journal)
    crops = FakeCrops()
    for d in docs:
        if d["crop_ref"]:
            crops.crops[d["crop_ref"]] = Crop(
                ref=d["crop_ref"], mime="image/jpeg", width=CROP_W, height=CROP_H, bytes=crop_bytes
            )
    gate = GateService(
        model=heuristic_model(MODEL),
        store=FakeStore(journal),
        publisher=publisher,
        scrubber=SCRUBBER,
        crops=crops,
        clock=clock,
    )
    for i, d in enumerate(docs):
        await gate.handle(delivery(journal, d, seq=i + 1))
    for t in range(0, 4000, 50):
        clock.now = 1796290000000 + t
        await gate.tick()
    assert gate.held == 0
    return {m["id"]: summary(m) for m in publisher.memos()}


# --- the real gate ----------------------------------------------------------------------


class Crash(BaseException):
    """The gate process dying mid-call: not an error the gate may catch and settle."""


@dataclass
class CrashAfterPublish:
    """Publishes, then dies before anything is acked (kill after memo publish, before ack)."""

    inner: MemoPublisher
    victim: str

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        await self.inner.publish(subject, data, msg_id)
        if msg_id == self.victim:
            raise Crash


@dataclass
class FailFirstPublish:
    inner: MemoPublisher
    target: str
    failed: int = 0

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        if msg_id == self.target and not self.failed:
            self.failed += 1
            raise Boom("memo publish failed")
        await self.inner.publish(subject, data, msg_id)


_RUNNING: list[Gate] = []


@pytest.fixture(autouse=True)
async def _teardown_gates():
    """A failed assertion must not leave a gate task running (the loop would never close)."""
    yield
    while _RUNNING:
        g = _RUNNING.pop()
        if not g.task.done():
            g.task.cancel()
            with contextlib.suppress(BaseException):
                await g.task
        if not g.conn.nc.is_closed:
            await g.conn.nc.close()


@dataclass
class Gate:
    conn: Conn
    service: GateService
    runner: GateRunner
    task: asyncio.Task[None]

    async def stop(self) -> None:
        self.runner.stop()
        await asyncio.wait_for(self.task, 10)
        await close(self.conn.nc)  # never drain a pull subscription (seesaw.gate.app.close)


async def start_gate(
    server: Server, wrap: Callable[[MemoPublisher], MemoPublisher] | None = None
) -> Gate:
    conn = await connect(server, GATE)
    ports = await nats_ports(conn.nc, E2E, request_timeout_s=REQUEST_TIMEOUT_S)
    clock = SystemClock()
    service = GateService(
        model=heuristic_model(MODEL),
        store=ports.store,
        publisher=wrap(ports.publisher) if wrap else ports.publisher,
        scrubber=SCRUBBER,
        crops=ports.crops,
        clock=clock,
    )
    runner = GateRunner(
        gate=service,
        source=ports.source,
        health=ports.health,
        clock=clock,
        config=LOOP,
        version="test",
    )
    gate = Gate(conn, service, runner, asyncio.create_task(runner.run()))
    _RUNNING.append(gate)
    return gate


async def setup(server: Server, topology: Topology, docs: list[dict[str, Any]]) -> bytes:
    gate = await connect(server, GATE)
    await provision(gate.nc.jetstream(), topology)
    await gate.nc.close()
    cap = await connect(server, CAPTURE)
    js = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2)
    crop = jpeg_bytes(CROP_W, CROP_H, body=20_000)
    obs = await js.object_store(topology.crops.bucket)
    for d in docs:
        if d["crop_ref"]:
            await obs.put(d["crop_ref"].rsplit("/", 1)[1], crop)
    for d in docs:
        ack = await js.publish(
            f"seesaw.raw.v1.{d['event_type']}",
            json.dumps(d).encode(),
            stream=topology.raw.name,
            headers={"Nats-Msg-Id": d["id"]},
        )
        assert not ack.duplicate
    assert cap.violations() == []
    await cap.nc.close()
    return crop


async def wait_settled(server: Server, topology: Topology, memos: int, timeout: float = 20) -> None:
    """Every raw event settled (nothing pending or unacked) and ``memos`` memos stored, stable."""
    conn = await connect(server, GATE)
    js = conn.nc.jetstream(timeout=2)
    deadline = time.monotonic() + timeout
    stable = 0
    try:
        while True:
            ci = await js.consumer_info(topology.gate.stream, topology.gate.durable)
            si = await js.stream_info(topology.memos.name)
            done = ci.num_pending == 0 and ci.num_ack_pending == 0
            stable = stable + 1 if done and si.state.messages >= memos else 0
            if stable >= 5:
                return
            if time.monotonic() > deadline:
                pytest.fail(
                    f"not settled: {ci.num_pending=} {ci.num_ack_pending=} {si.state.messages=}"
                )
            await asyncio.sleep(0.1)
    finally:
        await conn.nc.close()


async def read_back(server: Server) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """As ypka: every memo on the durable (acked), and each memo's payload by direct get."""
    conn = await connect(server, CONSUMER)
    js = conn.nc.jetstream(prefix=CONSUMER.api_prefix, timeout=2)
    sub = await js.pull_subscribe_bind(durable="ypka", stream="SEESAW_MEMOS")
    memos: list[dict[str, Any]] = []
    while True:
        try:
            batch = await sub.fetch(64, timeout=0.5)
        except TimeoutError:
            break
        for m in batch:
            Memo.model_validate_json(m.data)
            memos.append(json.loads(m.data))
            await m.ack()
    kv = await js.key_value("ax_contexts")
    payloads = {}
    for memo in memos:
        raw = (await kv.get(memo["id"])).value
        Payload.model_validate_json(raw)
        payloads[memo["id"]] = json.loads(raw)
    assert conn.violations() == []
    await conn.nc.close()
    return memos, payloads


def check_memos_match_payloads(memos: list[dict[str, Any]], payloads: dict[str, Any]) -> None:
    for m in memos:
        p = payloads[m["id"]]
        assert m["related_id"] == p["lineage"]["related_id"]
        assert m["aggregate_count"] == p["gate"]["aggregate_count"]
        assert m["classification"] == p["classification"]["label"]
        assert m["has_crop"] == (p["crop"] is not None)
        assert m["payload_ref"] == f"ax_contexts/{m['id']}"


# --- tests ------------------------------------------------------------------------------


async def test_hundred_raw_events_in_expected_memos_and_payloads_out(server: Server):
    docs = hundred()
    crop = await setup(server, E2E, docs)
    expected = await oracle(docs, len(crop))
    assert len(expected) == 44  # 35 singles + 4 aggregates + 5 visuals

    gate = await start_gate(server)
    await wait_settled(server, E2E, len(expected))
    await gate.stop()

    memos, payloads = await read_back(server)
    ids = [m["id"] for m in memos]
    assert len(ids) == len(set(ids))
    assert {m["id"]: summary(m) for m in memos} == expected
    check_memos_match_payloads(memos, payloads)

    by_id = {m["id"]: m for m in memos}
    for burst in BURSTS:
        assert by_id[ulid(burst[-1])]["aggregate_count"] == 5
    for n in VISUALS:  # G2 (a) end to end: T then V for one window, with a crop in the store
        memo, payload = by_id[ulid(n)], payloads[ulid(n)]
        assert memo["classification"] == "visual_only"
        assert memo["has_crop"] is True
        assert memo["related_id"] == payload["lineage"]["related_id"] == ulid(n - 70)
        assert ulid(n - 70) in by_id
        assert payload["crop"] == {
            "ref": f"obj://SEESAW_CROPS/{ulid(n)}.jpg",
            "mime": "image/jpeg",
            "width": CROP_W,
            "height": CROP_H,
            "bytes": len(crop),
        }
    c = gate.service.counters
    assert c["drop_duplicate"] == len(DUPLICATES)
    assert c["drop_low_info"] == len(LOW_INFO)
    assert c["drop_private_window"] == 1
    assert c["published"] == len(expected)
    for key in ("retry", "poison", "scrub_failure", "settle_error", "held_redelivered"):
        assert c[key] == 0, key


async def test_forced_restart_after_memo_publish_before_ack_gives_one_memo_per_id(server: Server):
    """PLAN G4: kill after the memo publish and before the ack, stay down past the old memo
    duplicate window (scaled), restart: exactly one memo per id, and the same memos as an
    uninterrupted run. The victim is the first single-event release (no visual names it)."""
    docs = hundred()
    crop = await setup(server, E2E, docs)
    expected = await oracle(docs, len(crop))
    victim = ulid(1)

    first = await start_gate(server, wrap=lambda p: CrashAfterPublish(p, victim))
    with pytest.raises(Crash):
        await asyncio.wait_for(first.task, 15)
    await first.conn.nc.close()  # no drain: the process is gone, nothing more is acked
    await asyncio.sleep(DOWNTIME_S)

    second = await start_gate(server)
    await wait_settled(server, E2E, len(expected))
    await second.stop()

    memos, payloads = await read_back(server)
    ids = [m["id"] for m in memos]
    assert len(ids) == len(set(ids)), "a memo id was published twice"
    assert {m["id"]: summary(m) for m in memos} == expected
    check_memos_match_payloads(memos, payloads)
    assert second.service.counters["republished"] >= 1  # the victim, from its stored payload


async def test_restart_control_short_memo_duplicate_window_duplicates(server: Server):
    """Mutation check for the test above: with the old (shorter than the outage) memo
    duplicate window, the same crash does publish the victim's memo twice."""
    short = replace(E2E, memos=replace(E2E.memos, duplicate_window_s=OLD_MEMO_DUP_WINDOW_S))
    docs = [single(1)]
    await setup(server, short, docs)

    async def run(wrap: Callable[[MemoPublisher], MemoPublisher] | None) -> Gate:
        conn = await connect(server, GATE)
        ports = await nats_ports(conn.nc, short, request_timeout_s=REQUEST_TIMEOUT_S)
        service = GateService(
            model=heuristic_model(MODEL),
            store=ports.store,
            publisher=wrap(ports.publisher) if wrap else ports.publisher,
            scrubber=SCRUBBER,
            crops=ports.crops,
            clock=SystemClock(),
        )
        runner = GateRunner(
            gate=service,
            source=ports.source,
            health=ports.health,
            clock=SystemClock(),
            config=LOOP,
            version="test",
        )
        gate = Gate(conn, service, runner, asyncio.create_task(runner.run()))
        _RUNNING.append(gate)
        return gate

    first = await run(lambda p: CrashAfterPublish(p, ulid(1)))
    with pytest.raises(Crash):
        await asyncio.wait_for(first.task, 15)
    await first.conn.nc.close()
    await asyncio.sleep(DOWNTIME_S)
    second = await run(None)
    await wait_settled(server, short, 2)
    await second.stop()
    memos, _ = await read_back(server)
    assert [m["id"] for m in memos] == [ulid(1), ulid(1)]


async def test_crash_after_an_aggregate_memo_adds_a_memo_for_the_rest_of_the_burst(server: Server):
    """Known gap (DESIGN 8, still open): the winner's memo is published, the crash loses the
    non-winners' acks, and after the restart they form a new bucket with a new winner. Still
    one memo per id, but the burst now has two memos. Pinned here so a fix flips this test."""
    burst = BURSTS[0]
    docs = [d for d in hundred() if d["id"] in {ulid(n) for n in burst}]
    await setup(server, E2E, docs)
    winner = ulid(burst[-1])

    first = await start_gate(server, wrap=lambda p: CrashAfterPublish(p, winner))
    with pytest.raises(Crash):
        await asyncio.wait_for(first.task, 15)
    await first.conn.nc.close()
    await asyncio.sleep(DOWNTIME_S)
    second = await start_gate(server)
    await wait_settled(server, E2E, 2)
    await second.stop()

    memos, _ = await read_back(server)
    assert [(m["id"], m["aggregate_count"]) for m in memos] == [
        (winner, 5),
        (ulid(burst[-2]), 4),
    ]


async def test_redelivered_visual_keeps_its_stored_related_id_after_a_restart(server: Server):
    """PLAN G4 (issue #6): the memo publish fails after the KV put for a V whose T is mapped;
    the disposition map is cleared (a new gate); the redelivered V is republished from the
    stored payload, so memo ``related_id`` == payload ``lineage.related_id`` == T (non-null)."""
    t = single(21)
    v = hundred()[90]
    assert v["related_id"] == t["id"]
    await setup(server, E2E, [t, v])

    first = await start_gate(server, wrap=lambda p: FailFirstPublish(p, v["id"]))
    deadline = time.monotonic() + 10
    while first.service.counters["retry"] == 0:  # V stored, its memo publish failed, nak'd
        assert time.monotonic() < deadline, dict(first.service.counters)
        await asyncio.sleep(0.05)
    assert first.service.counters["published"] == 1  # T only
    await first.stop()

    second = await start_gate(server)  # fresh model: T is unknown to it
    await wait_settled(server, E2E, 2)
    await second.stop()
    assert second.service.counters["republished"] == 1

    memos, payloads = await read_back(server)
    assert [m["id"] for m in memos] == [t["id"], v["id"]]
    vm = memos[1]
    assert vm["related_id"] == payloads[v["id"]]["lineage"]["related_id"] == t["id"]
