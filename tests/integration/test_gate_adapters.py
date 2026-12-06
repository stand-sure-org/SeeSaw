"""The gate's nats-py adapters against an ephemeral nats-server (provisioned SEESAW topology)."""

from __future__ import annotations

import asyncio
import logging

import pytest
from gate_fakes import jpeg_bytes, raw_event, ulid
from harness import Server, connect

from seesaw.contracts.models import Crop
from seesaw.gate.nats_ports import GateNotProvisionedError, nats_ports
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.provision import provision
from seesaw.nats.topology import TOPOLOGY


async def _gate(server: Server, *, provisioned: bool = True):
    conn = await connect(server, GATE)
    if provisioned:
        await provision(conn.nc.jetstream())
    return conn


async def test_unprovisioned_server_is_reported(server: Server):
    conn = await _gate(server, provisioned=False)
    with pytest.raises(GateNotProvisionedError):
        await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    await conn.nc.close()


async def test_kv_store_get_and_create_if_absent(server: Server):
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    key = ulid(1)
    assert await ports.store.get(key) is None
    assert await ports.store.create(key, b'{"a":1}') is True
    assert await ports.store.create(key, b'{"a":2}') is False
    assert await ports.store.get(key) == b'{"a":1}'
    kv = await conn.nc.jetstream().key_value(TOPOLOGY.payloads.bucket)
    await kv.delete(key)
    assert await ports.store.get(key) is None
    assert await ports.store.create(key, b'{"a":3}') is True
    await conn.nc.close()


async def test_memo_publish_is_deduplicated_by_msg_id(server: Server):
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    for _ in range(3):  # a republish after a lost ack is not an error
        await ports.publisher.publish("seesaw.memo.v1.content.ghostty", b"{}", ulid(1))
    await ports.publisher.publish("seesaw.memo.v1.content.ghostty", b"{}", ulid(2))
    info = await conn.nc.jetstream().stream_info(TOPOLOGY.memos.name)
    assert info.state.messages == 2
    await conn.nc.close()


async def test_pull_source_delivers_naks_and_acks(server: Server):
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    assert await ports.source.fetch(4, 0.1) == []

    cap = await connect(server, CAPTURE)
    cjs = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2)
    for n in (1, 2):
        await cjs.publish("seesaw.raw.v1.content", f"raw-{n}".encode(), stream="SEESAW_RAW")
    await cap.nc.close()

    first = await ports.source.fetch(4, 1.0)
    assert [d.data for d in first] == [b"raw-1", b"raw-2"]
    assert [d.stream_seq for d in first] == [1, 2]
    assert [d.num_delivered for d in first] == [1, 1]
    await first[0].ack()
    await first[1].nak(0)
    again = await ports.source.fetch(4, 1.0)
    assert [(d.data, d.num_delivered) for d in again] == [(b"raw-2", 2)]
    await again[0].term()
    assert await ports.source.fetch(4, 0.2) == []
    info = await conn.nc.jetstream().consumer_info(TOPOLOGY.gate.stream, TOPOLOGY.gate.durable)
    assert info.num_ack_pending == 0
    await conn.nc.close()


async def test_short_fetch_leaves_no_pull_request_waiting(server: Server):
    """nats-py 2.17 sends ``expires = timeout - 100 us``, so even a 50 ms fetch expires on the
    server and leaves no pull request waiting. Pins that behaviour of the locked client; the
    runner's 150 ms floor guards a client that deducts more (review round 1)."""
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    js = conn.nc.jetstream()
    assert await ports.source.fetch(16, 0.05) == []
    cap = await connect(server, CAPTURE)
    cjs = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2)
    await cjs.publish("seesaw.raw.v1.content", b"raw-1", stream="SEESAW_RAW")
    await cap.nc.close()
    got = await ports.source.fetch(16, 0.25)
    assert [d.data for d in got] == [b"raw-1"]
    await got[0].ack()
    await asyncio.sleep(0.3)  # let every pull request reach its expiry
    info = await js.consumer_info(TOPOLOGY.gate.stream, TOPOLOGY.gate.durable)
    assert info.num_waiting == 0
    await conn.nc.close()


async def test_crop_inspector_reads_the_jpeg_header(server: Server):
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    obs = await conn.nc.jetstream().object_store(TOPOLOGY.crops.bucket)
    data = jpeg_bytes(1280, 720, body=300_000)  # several 128 KiB chunks
    name = f"{ulid(1)}.jpg"
    await obs.put(name, data)
    ref = f"obj://SEESAW_CROPS/{name}"
    assert await ports.crops.describe(ref) == Crop(
        ref=ref, mime="image/jpeg", width=1280, height=720, bytes=len(data)
    )
    assert await ports.crops.describe(f"obj://SEESAW_CROPS/{ulid(2)}.jpg") is None
    await conn.nc.close()


async def test_unusable_crop_is_treated_as_missing(server: Server, caplog):
    """Not a JPEG (or over the size limit): retrying cannot help, so it is a missing crop."""
    caplog.set_level(logging.WARNING, logger="seesaw")
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2, crop_max_bytes=64 * 1024)
    obs = await conn.nc.jetstream().object_store(TOPOLOGY.crops.bucket)
    await obs.put(f"{ulid(1)}.jpg", b"\x89PNG\r\n\x1a\n" + bytes(100))
    await obs.put(f"{ulid(2)}.jpg", jpeg_bytes(10, 10, body=100 * 1024))
    for n in (1, 2):
        assert await ports.crops.describe(f"obj://SEESAW_CROPS/{ulid(n)}.jpg") is None
    events = [r.event for r in caplog.records if hasattr(r, "event")]
    assert events.count("gate_crop_unusable") == 2
    await conn.nc.close()


async def test_health_goes_to_the_gate_subject(server: Server):
    conn = await _gate(server)
    ports = await nats_ports(conn.nc, TOPOLOGY, request_timeout_s=2)
    sub = await conn.nc.subscribe("seesaw.ops.v1.health.gate")
    await ports.health.publish(b'{"proc":"gate"}')
    msg = await sub.next_msg(timeout=2)
    assert msg.data == b'{"proc":"gate"}'
    await conn.nc.close()


def test_raw_event_helper_is_importable():
    """The integration tests share the gate fakes (path set in conftest)."""
    assert raw_event(1)["id"] == ulid(1)
