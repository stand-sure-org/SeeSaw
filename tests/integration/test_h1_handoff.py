"""PLAN H1 exit criterion: the contract pack's sample consumer against an ephemeral nats-server.

The round trip is the real one: ``seesaw provision``, the real gate (nats-py adapters, the
heuristic model, the scrubber, ``GateRunner``), raw events published as ``seesaw-capture``,
then ``contracts/consumer/sample_consumer.py`` as ``seesaw-consumer``. It receives the memos,
hydrates each payload and its expiry from KV, and reads the crop with direct gets.

Timing is scaled as in the G4 end-to-end tests (window 1 s, park 2 s), and the payload TTL is
shortened where the test needs a real expiry.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any

import pytest
from gate_fakes import jpeg_bytes, raw_event, ulid
from harness import SAMPLE_PATH, Conn, Server, connect, load_sample
from nats.js.errors import NotFoundError

from seesaw.contracts.models import Memo, Payload
from seesaw.gate.app import close
from seesaw.gate.model import ModelConfig, heuristic_model
from seesaw.gate.nats_ports import SystemClock, nats_ports
from seesaw.gate.runner import GateRunner, LoopConfig
from seesaw.gate.service import GateService
from seesaw.nats.accounts import CAPTURE, CONSUMER, GATE
from seesaw.nats.objstore import read_object
from seesaw.nats.provision import provision
from seesaw.nats.topology import TOPOLOGY, Topology
from seesaw.privacy.scrubber import GitleaksScrubber

sc = load_sample()

H1 = replace(TOPOLOGY, gate=replace(TOPOLOGY.gate, ack_wait_s=6.0))
MODEL = ModelConfig(window_ms=1000, park_ms=2000)
LOOP = LoopConfig(
    tick_interval_s=0.05, heartbeat_interval_s=30.0, fetch_batch=16, error_backoff_s=0.1
)
SCRUBBER = GitleaksScrubber(budget_ms=5000)
DAY_MS = 86_400_000
CROP_W, CROP_H = 640, 480


def now_ms() -> int:
    return time.time_ns() // 1_000_000


# --- the real gate, started per test and always stopped -------------------------------------


@dataclass
class Gate:
    conn: Conn
    runner: GateRunner
    task: asyncio.Task[None]

    async def stop(self) -> None:
        self.runner.stop()
        await asyncio.wait_for(self.task, 10)
        await close(self.conn.nc)


_GATES: list[Gate] = []


@pytest.fixture(autouse=True)
async def _teardown_gates():
    yield
    while _GATES:
        g = _GATES.pop()
        if not g.task.done():
            g.task.cancel()
            with contextlib.suppress(BaseException):
                await g.task
        if not g.conn.nc.is_closed:
            await g.conn.nc.close()


async def start_gate(server: Server, topology: Topology) -> Gate:
    conn = await connect(server, GATE)
    ports = await nats_ports(conn.nc, topology, request_timeout_s=0.5)
    clock = SystemClock()
    service = GateService(
        model=heuristic_model(MODEL),
        store=ports.store,
        publisher=ports.publisher,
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
    gate = Gate(conn, runner, asyncio.create_task(runner.run()))
    _GATES.append(gate)
    return gate


async def provision_as_gate(server: Server, topology: Topology) -> None:
    gate = await connect(server, GATE)
    await provision(gate.nc.jetstream(), topology)
    await gate.nc.close()


async def capture(server: Server, topology: Topology, docs: list[dict[str, Any]]) -> bytes:
    """As ``seesaw-capture``: put each event's crop, then publish the raw events."""
    cap = await connect(server, CAPTURE)
    js = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2)
    crop = jpeg_bytes(CROP_W, CROP_H, body=30_000)
    obs = await js.object_store(topology.crops.bucket)
    for d in docs:
        if d["crop_ref"]:
            await obs.put(d["crop_ref"].rsplit("/", 1)[1], crop)
    for d in docs:
        await js.publish(
            f"seesaw.raw.v1.{d['event_type']}",
            json.dumps(d).encode(),
            stream=topology.raw.name,
            headers={"Nats-Msg-Id": d["id"]},
        )
    assert cap.violations() == []
    await cap.nc.close()
    return crop


async def gate_view(server: Server, topology: Topology) -> tuple[int, int, int]:
    """(memos stored, ypka pending, ypka ack-pending), read as the gate."""
    conn = await connect(server, GATE)
    try:
        js = conn.nc.jetstream(timeout=2)
        si = await js.stream_info(topology.memos.name)
        ci = await js.consumer_info(topology.ypka.stream, topology.ypka.durable)
        return si.state.messages, ci.num_pending, ci.num_ack_pending
    finally:
        await conn.nc.close()


async def wait_for_memos(server: Server, topology: Topology, n: int, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while (await gate_view(server, topology))[0] < n:
        assert time.monotonic() < deadline, "the gate did not publish the memos in time"
        await asyncio.sleep(0.1)


async def wait_evicted(server: Server, keys: list[str], timeout: float = 15) -> None:
    """Poll as the gate until every payload key reads as not found (the server's TTL timer)."""
    conn = await connect(server, GATE)
    try:
        kv = await conn.nc.jetstream(timeout=2).key_value("ax_contexts")
        deadline = time.monotonic() + timeout
        for key in keys:
            while True:
                try:
                    await kv.get(key)
                except NotFoundError:
                    break
                assert time.monotonic() < deadline, f"payload {key} was not evicted in time"
                await asyncio.sleep(0.1)
    finally:
        await conn.nc.close()


async def connect_sample(server: Server) -> tuple[Any, list[str]]:
    """The sample's own ``connect`` with the real password; errors kept for the violation check."""
    errors: list[str] = []

    async def on_error(e: Exception) -> None:
        errors.append(str(e))

    nc = await sc.connect(
        server.url,
        server.passwords[CONSUMER.name],
        error_cb=on_error,
        allow_reconnect=False,
        connect_timeout=2,
    )
    return nc, errors


def violations(errors: list[str]) -> list[str]:
    return [e for e in errors if "permissions violation" in e.lower()]


def text_event(n: int, ts: int) -> dict[str, Any]:
    return raw_event(
        n,
        ts_ms=ts,
        bundle_id="com.google.Chrome",
        app="Chrome",
        adapter="browser",
        pid=7000 + n,
        title=f"Release notes {n}",
        url=f"https://docs.example.org/release/{n}",
        text=f"release {n} notes describe how the scheduler now balances work across queues",
        text_source="web_excerpt",
    )


def visual_event(n: int, related: dict[str, Any], ts: int) -> dict[str, Any]:
    doc = raw_event(
        n,
        ts_ms=ts,
        event_type="visual",
        pid=related["app"]["pid"],
        bundle_id=related["app"]["bundle_id"],
        app=related["app"]["name"],
        adapter=related["adapter"]["id"],
        title=related["window"]["title"],
        text=None,
        related_id=related["id"],
    )
    doc["ax"] = {
        "health": "degraded",
        "reasons": ["no_text_role"],
        "elapsed_ms": 7,
        "nodes_visited": 3,
    }
    return doc


async def run_sample_until(
    memos: Any, handler: Any, done: Any, timeout: float = 15, **kw: Any
) -> Counter[str]:
    stop = asyncio.Event()
    task = asyncio.create_task(sc.run(memos, handler, stop=stop, fetch_timeout_s=0.3, **kw))
    deadline = time.monotonic() + timeout
    try:
        while not done():
            assert time.monotonic() < deadline, "the sample consumer did not finish in time"
            assert not task.done(), task
            await asyncio.sleep(0.05)
    finally:
        stop.set()
        outcomes = await asyncio.wait_for(task, 5)
    return outcomes


# --- tests ------------------------------------------------------------------------------------


async def test_round_trip_memo_received_payload_and_expiry_hydrated_crop_read(server: Server):
    """PLAN H1: raw events in, the sample consumer receives each memo, hydrates its payload
    and expiry, and reads the crop of the visual one; every memo acked, no violations."""
    ts = now_ms()
    t = text_event(1, ts)
    v = visual_event(2, t, ts + 200)
    await provision_as_gate(server, H1)
    crop = await capture(server, H1, [t, v])
    gate = await start_gate(server, H1)

    nc, errors = await connect_sample(server)
    memos = await sc.open_memos(nc)
    seen: dict[str, Any] = {}
    crops: dict[str, bytes | None] = {}

    async def handler(h: Any) -> None:
        seen[h.memo["id"]] = h
        if h.payload is not None and h.payload["crop"] is not None:
            crops[h.memo["id"]] = await sc.read_crop(memos.js, h.payload["crop"]["ref"])

    outcomes = await run_sample_until(memos, handler, lambda: len(seen) == 2)
    assert outcomes == Counter(handled=2)

    th, vh = seen[t["id"]], seen[v["id"]]
    for h, raw in ((th, t), (vh, v)):
        Memo.model_validate(h.memo)
        Payload.model_validate(h.payload)
        assert h.status == "ok"
        assert h.num_delivered == 1
        assert h.payload["id"] == h.memo["id"] == raw["id"]
        assert h.memo["payload_ref"] == f"ax_contexts/{raw['id']}"
        # the expiry: advertised on the memo, carried by the payload, capture time + 24 h
        assert h.expires_at_ms == h.memo["expires_at_ms"] == h.payload["expires_at_ms"]
        assert h.expires_at_ms == raw["ts_ms"] + DAY_MS
        assert 0 < h.expires_in_ms <= DAY_MS
    assert th.label == "web_page"
    assert th.payload["window"]["url"] == t["window"]["url"]
    assert vh.label == "visual_only"
    assert vh.memo["related_id"] == vh.payload["lineage"]["related_id"] == t["id"]

    # the crop, read with the sample's own direct-get reader, equals what capture stored and
    # what SeeSaw's reader returns
    assert crops == {v["id"]: crop}
    assert vh.payload["crop"]["bytes"] == len(crop)
    assert await read_object(memos.js, "SEESAW_CROPS", f"{v['id']}.jpg") == crop
    assert await sc.read_crop(memos.js, f"obj://SEESAW_CROPS/{ulid(99)}.jpg") is None

    await sc.close(nc)
    await gate.stop()
    assert violations(errors) == []
    assert await gate_view(server, H1) == (2, 0, 0)  # both memos acked on ypka's durable


async def test_payload_evicted_by_its_ttl_is_not_found_and_the_memo_still_acked(server: Server):
    """A real expiry: the payload TTL is cut to 2 s, the consumer reads after it. The memo
    still advertises capture time + 24 h, so the early eviction is reported as ``missing``;
    an event captured more than a day ago is ``expired``. Neither is retried."""
    short = replace(H1, payloads=replace(H1.payloads, ttl_s=2.0))
    ts = now_ms()
    fresh = text_event(1, ts)
    old = text_event(2, ts - DAY_MS - 60_000)
    await provision_as_gate(server, short)
    await capture(server, short, [fresh, old])
    gate = await start_gate(server, short)
    await wait_for_memos(server, short, 2)
    await gate.stop()
    await wait_evicted(server, [fresh["id"], old["id"]])  # past the 2 s payload TTL

    nc, errors = await connect_sample(server)
    memos = await sc.open_memos(nc)
    seen: dict[str, Any] = {}

    async def handler(h: Any) -> None:
        seen[h.memo["id"]] = h

    outcomes = await run_sample_until(memos, handler, lambda: len(seen) == 2)
    await sc.close(nc)

    assert outcomes == Counter(handled=2)
    assert seen[fresh["id"]].status == "missing"
    assert seen[old["id"]].status == "expired"
    for h in seen.values():
        assert h.payload is None
        assert h.expires_at_ms == h.memo["expires_at_ms"]
    assert violations(errors) == []
    assert await gate_view(server, short) == (2, 0, 0)


async def publish_memo(js: Any, memo: dict[str, Any], payload: dict[str, Any] | None) -> None:
    if payload is not None:
        kv = await js.key_value("ax_contexts")
        await kv.put(memo["id"], json.dumps(payload).encode())
    await js.publish(
        f"seesaw.memo.v1.{memo['event_type']}.chrome",
        json.dumps(memo).encode(),
        stream="SEESAW_MEMOS",
        headers={"Nats-Msg-Id": memo["id"]},
    )


def fixture_pair(n: int, expires_at_ms: int) -> tuple[dict[str, Any], dict[str, Any]]:
    fixtures = SAMPLE_PATH.parents[1] / "fixtures" / "typical"
    memo = json.loads((fixtures / "memo.json").read_text())
    payload = json.loads((fixtures / "payload.json").read_text())
    mid = ulid(n)
    memo |= {"id": mid, "payload_ref": f"ax_contexts/{mid}", "expires_at_ms": expires_at_ms}
    payload |= {"id": mid, "expires_at_ms": expires_at_ms}
    payload["lineage"] = {**payload["lineage"], "raw_id": mid}
    return memo, payload


async def test_deleted_and_absent_payloads_are_normal_outcomes(server: Server):
    """KV delete (a tombstone) and a key that was never there both read as not found."""
    await provision_as_gate(server, TOPOLOGY)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream(timeout=2)
    future, past = now_ms() + 3_600_000, now_ms() - 1
    deleted_memo, deleted_payload = fixture_pair(1, future)
    absent_memo, _ = fixture_pair(2, past)
    await publish_memo(js, deleted_memo, deleted_payload)
    await (await js.key_value("ax_contexts")).delete(deleted_memo["id"])
    await publish_memo(js, absent_memo, None)
    await gate.nc.close()

    nc, errors = await connect_sample(server)
    memos = await sc.open_memos(nc)
    seen: dict[str, Any] = {}

    async def handler(h: Any) -> None:
        seen[h.memo["id"]] = h.status

    outcomes = await run_sample_until(memos, handler, lambda: len(seen) == 2)
    await sc.close(nc)
    assert outcomes == Counter(handled=2)
    assert seen == {deleted_memo["id"]: "missing", absent_memo["id"]: "expired"}
    assert violations(errors) == []
    assert await gate_view(server, TOPOLOGY) == (2, 0, 0)


async def test_redelivery_nak_in_progress_and_term_under_the_consumer_permissions(
    server: Server,
):
    """A failed handler naks (redelivered at once with ``num_delivered`` 2); an unsettled
    memo from a consumer that went away is redelivered after ``ack_wait``; a poison message
    is terminated and never comes back. ``in_progress`` is allowed too."""
    fast = replace(TOPOLOGY, ypka=replace(TOPOLOGY.ypka, ack_wait_s=2.0))
    await provision_as_gate(server, fast)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream(timeout=2)
    future = now_ms() + 3_600_000
    failing, failing_payload = fixture_pair(1, future)
    abandoned, abandoned_payload = fixture_pair(2, future)
    await publish_memo(js, failing, failing_payload)
    await publish_memo(js, abandoned, abandoned_payload)
    await js.publish("seesaw.memo.v1.content.chrome", b"{not json", stream="SEESAW_MEMOS")
    await gate.nc.close()

    # first consumer: fails one, leaves one unsettled (after in_progress), terms the poison
    nc1, errors1 = await connect_sample(server)
    memos1 = await sc.open_memos(nc1)
    msgs = await memos1.sub.fetch(3, timeout=2)
    assert len(msgs) == 3
    by_order = {i: m for i, m in enumerate(msgs)}

    async def broken(h: Any) -> None:
        raise RuntimeError("downstream busy")

    assert await sc.process(by_order[0], memos1.kv, broken, retry_delay_s=0.1) == "retry"
    await by_order[1].in_progress()
    assert await sc.process(by_order[2], memos1.kv, broken) == "poison"
    await nc1.flush(timeout=1)
    await sc.close(nc1)  # the consumer goes away; memo 2 was never settled

    # second consumer: both come back with num_delivered 2, and nothing else does
    nc2, errors2 = await connect_sample(server)
    memos2 = await sc.open_memos(nc2)
    seen: dict[str, int] = {}

    async def ok(h: Any) -> None:
        assert h.status == "ok"
        seen[h.memo["id"]] = h.num_delivered

    t0 = time.monotonic()
    outcomes = await run_sample_until(memos2, ok, lambda: len(seen) == 2)
    assert time.monotonic() - t0 < 10
    await asyncio.sleep(fast.ypka.ack_wait_s + 0.5)  # a terminated message would be back by now
    with pytest.raises(TimeoutError):
        await memos2.sub.fetch(1, timeout=0.5)
    await sc.close(nc2)

    assert outcomes == Counter(handled=2)
    assert seen == {failing["id"]: 2, abandoned["id"]: 2}
    assert violations(errors1) == violations(errors2) == []
    assert await gate_view(server, fast) == (3, 0, 0)


async def test_slow_handler_on_a_batch_is_not_redelivered(server: Server):
    """PR #19 review: ``ack_wait`` (2 s here) starts for a whole batch when the fetch returns.
    Three memos in one batch are handled in 1.2 s each (3.6 s in all), and a fourth works for
    3 s calling ``h.progress()`` half way. A second worker polls the same durable all along
    (a ypka restart overlap, or two workers): a memo whose deadline lapsed while waiting
    would be redelivered to it. Every memo is handled once, by the first worker."""
    fast = replace(TOPOLOGY, ypka=replace(TOPOLOGY.ypka, ack_wait_s=2.0))
    await provision_as_gate(server, fast)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream(timeout=2)
    future = now_ms() + 3_600_000
    pairs = [fixture_pair(n, future) for n in range(1, 5)]
    for memo, payload in pairs:
        await publish_memo(js, memo, payload)
    await gate.nc.close()
    long_id = pairs[-1][0]["id"]

    nc, errors = await connect_sample(server)
    memos = await sc.open_memos(nc)
    seen: list[tuple[str, int]] = []

    async def slow(h: Any) -> None:
        if h.memo["id"] == long_id:
            await asyncio.sleep(1.5)
            await h.progress()
            await asyncio.sleep(1.5)
        else:
            await asyncio.sleep(1.2)
        seen.append((h.memo["id"], h.num_delivered))

    # the second worker starts once the first holds the batch
    first = asyncio.create_task(
        run_sample_until(memos, slow, lambda: len(seen) == 4, timeout=30, batch=4)
    )
    await asyncio.sleep(0.3)
    nc2, errors2 = await connect_sample(server)
    other = await sc.open_memos(nc2)
    stolen: list[tuple[str, int]] = []

    async def record(h: Any) -> None:
        stolen.append((h.memo["id"], h.num_delivered))

    stop2 = asyncio.Event()
    second = asyncio.create_task(sc.run(other, record, stop=stop2, fetch_timeout_s=0.3))
    outcomes = await first
    await asyncio.sleep(fast.ypka.ack_wait_s + 0.5)  # a lapsed memo would be back by now
    stop2.set()
    await asyncio.wait_for(second, 5)
    for c in (nc, nc2):
        await sc.close(c)

    assert stolen == []
    assert outcomes == Counter(handled=4)
    assert sorted(seen) == sorted((m["id"], 1) for m, _ in pairs)
    assert violations(errors) == violations(errors2) == []
    assert await gate_view(server, fast) == (4, 0, 0)
