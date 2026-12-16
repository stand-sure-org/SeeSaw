"""seesaw provision against an ephemeral server: create, idempotence, drift repair, quota."""

from __future__ import annotations

import pytest
from harness import Server, connect
from nats.js import api
from nats.js.errors import APIError

from seesaw.nats.accounts import GATE
from seesaw.nats.provision import ProvisionError, provision
from seesaw.nats.topology import TOPOLOGY, MiB


def test_topology_invariants():
    t = TOPOLOGY
    # a raw event redelivered within raw retention cannot produce a second memo (DESIGN 9.1)
    assert t.memos.duplicate_window_s >= t.raw.max_age_s
    assert t.total_max_bytes == 1344 * MiB
    assert t.gate.stream == t.raw.name
    # each memo consumer has its own durable on the memo stream (Schaumbett D6)
    assert t.ypka.stream == t.schaumbett.stream == t.memos.name
    assert t.ypka.durable != t.schaumbett.durable


async def test_creates_everything_then_is_idempotent(server: Server):
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    first = await provision(js)
    assert [(c.kind, c.name, c.action) for c in first] == [
        ("stream", "SEESAW_RAW", "created"),
        ("stream", "SEESAW_MEMOS", "created"),
        ("kv", "KV_ax_contexts", "created"),
        ("object_store", "OBJ_SEESAW_CROPS", "created"),
        ("consumer", "seesaw-gate", "created"),
        ("consumer", "ypka", "created"),
        ("consumer", "schaumbett", "created"),
    ]
    second = await provision(js)
    assert {c.action for c in second} == {"unchanged"}

    raw = (await js.stream_info("SEESAW_RAW")).config
    assert raw.subjects == ["seesaw.raw.v1.>"]
    assert raw.max_age == 3600
    assert raw.max_bytes == 256 * MiB
    assert raw.duplicate_window == 120
    memo = (await js.stream_info("SEESAW_MEMOS")).config
    assert memo.duplicate_window == 3600
    assert memo.max_age == 86400
    kv = (await js.stream_info("KV_ax_contexts")).config
    assert kv.allow_direct
    assert kv.max_msgs_per_subject == 1
    assert kv.max_age == 86400
    obj = (await js.stream_info("OBJ_SEESAW_CROPS")).config
    assert obj.max_bytes == 512 * MiB
    assert obj.max_age == 86400
    c = (await js.consumer_info("SEESAW_RAW", "seesaw-gate")).config
    assert (c.ack_policy, c.ack_wait, c.max_deliver, c.max_ack_pending) == (
        api.AckPolicy.EXPLICIT,
        30,
        5,
        64,
    )
    # schaumbett naks with backoff on transient errors and terms poison itself, so a short
    # outage must not exhaust its deliveries: unlimited max_deliver, 60 s ack_wait
    s = (await js.consumer_info("SEESAW_MEMOS", "schaumbett")).config
    assert (s.ack_policy, s.ack_wait, s.max_deliver, s.max_ack_pending) == (
        api.AckPolicy.EXPLICIT,
        60,
        -1,
        64,
    )
    assert s.deliver_policy == api.DeliverPolicy.ALL
    await gate.nc.close()


async def test_repairs_drift_and_keeps_messages(server: Server):
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await provision(js)
    await js.publish("seesaw.raw.v1.focus", b"{}")
    kv = await js.key_value("ax_contexts")
    await kv.put("01JEXAMPLE0000000000000000", b"{}")

    raw = (await js.stream_info("SEESAW_RAW")).config
    await js.update_stream(raw.evolve(max_age=60.0, duplicate_window=30.0))
    kvc = (await js.stream_info("KV_ax_contexts")).config
    await js.update_stream(kvc.evolve(max_bytes=8 * MiB))
    obj = (await js.stream_info("OBJ_SEESAW_CROPS")).config
    await js.update_stream(obj.evolve(allow_direct=False))
    await js.add_consumer(
        "SEESAW_RAW",
        api.ConsumerConfig(
            name="seesaw-gate",
            durable_name="seesaw-gate",
            ack_policy=api.AckPolicy.EXPLICIT,
            ack_wait=5.0,
            max_deliver=5,
            max_ack_pending=64,
        ),
    )

    changes = {c.name: c for c in await provision(js)}
    assert changes["SEESAW_RAW"].action == "updated"
    assert set(changes["SEESAW_RAW"].fields) == {"max_age", "duplicate_window"}
    assert changes["KV_ax_contexts"].fields == ("max_bytes",)
    assert changes["OBJ_SEESAW_CROPS"].fields == ("allow_direct",)  # crop reads need it
    assert (await js.stream_info("OBJ_SEESAW_CROPS")).config.allow_direct
    assert changes["seesaw-gate"].fields == ("ack_wait",)
    assert changes["SEESAW_MEMOS"].action == "unchanged"
    assert {c.action for c in await provision(js)} == {"unchanged"}

    assert (await js.stream_info("SEESAW_RAW")).state.messages == 1
    assert (await kv.get("01JEXAMPLE0000000000000000")).value == b"{}"
    await gate.nc.close()


async def test_inspect_reads_without_changing_anything(server: Server):
    """K9b: ``seesaw doctor`` checks the topology read-only (``inspect``)."""
    from seesaw.nats.provision import inspect

    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    missing = await inspect(js)
    assert [(f.kind, f.name, f.state) for f in missing] == [
        ("stream", "SEESAW_RAW", "missing"),
        ("stream", "SEESAW_MEMOS", "missing"),
        ("kv", "KV_ax_contexts", "missing"),
        ("object_store", "OBJ_SEESAW_CROPS", "missing"),
        ("consumer", "seesaw-gate", "missing"),
        ("consumer", "ypka", "missing"),
        ("consumer", "schaumbett", "missing"),
    ]
    assert (await js.account_info()).streams == 0  # nothing created
    await provision(js)
    assert {f.state for f in await inspect(js)} == {"ok"}
    raw = (await js.stream_info("SEESAW_RAW")).config
    await js.update_stream(raw.evolve(max_age=60.0, duplicate_window=30.0))
    found = {f.name: f for f in await inspect(js)}
    assert found["SEESAW_RAW"].state == "drift"
    assert set(found["SEESAW_RAW"].fields) == {"max_age", "duplicate_window"}
    assert (await js.stream_info("SEESAW_RAW")).config.max_age == 60.0  # left as it is
    await gate.nc.close()


async def test_immutable_drift_is_an_error_not_a_recreate(server: Server):
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await js.add_stream(
        api.StreamConfig(
            name="SEESAW_MEMOS",
            subjects=["seesaw.memo.v1.>"],
            retention=api.RetentionPolicy.INTEREST,
        )
    )
    await js.publish("seesaw.memo.v1.focus.x", b"{}")
    with pytest.raises(ProvisionError, match="retention"):
        await provision(js)
    assert (await js.stream_info("SEESAW_MEMOS")).config.retention == api.RetentionPolicy.INTEREST
    await gate.nc.close()


async def test_account_quota_caps_seesaw(server: Server):
    """The topology fits the 2 GB account quota; anything that would exceed it is refused."""
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await provision(js)
    with pytest.raises(APIError) as exc:
        await js.add_stream(
            api.StreamConfig(name="EXTRA", subjects=["seesaw.extra.>"], max_bytes=1024 * MiB)
        )
    assert exc.value.err_code == 10047
    with pytest.raises(APIError):
        await js.add_stream(
            api.StreamConfig(
                name="MEM",
                subjects=["seesaw.mem.>"],
                storage=api.StorageType.MEMORY,
                max_bytes=1 * MiB,
            )
        )
    await gate.nc.close()
