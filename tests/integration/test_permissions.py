"""Permission sets of the SEESAW account, proven against an ephemeral server (PLAN N1).

- Each restricted user's real flow succeeds with its set (allow).
- Removing any single entry breaks that flow (minimality: no entry is there "just in case").
- Named operations are refused with a permissions violation, and each refusal is paired with the
  same operation succeeding for ``seesaw-gate``, so a wrong name cannot pass as "denied".
"""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest
from harness import (
    MEMO_ID,
    Conn,
    FlowError,
    Server,
    capture_flow,
    connect,
    consumer_flow,
    seed,
)
from nats.errors import NoRespondersError
from nats.js import api

from seesaw.nats.accounts import CAPTURE, CONSUMER, GATE, USERS, Permissions, User

FLOWS = {CAPTURE.name: capture_flow, CONSUMER.name: consumer_flow}


async def test_capture_flow_allowed(server: Server):
    await seed(server)
    await capture_flow(server, CAPTURE)


async def test_consumer_flow_allowed(server: Server):
    await seed(server)
    await consumer_flow(server, CONSUMER)


def _entries(user: User) -> list[tuple[str, str, str]]:
    p = user.permissions
    assert p is not None
    return [(user.name, "publish", e) for e in p.publish] + [
        (user.name, "subscribe", e) for e in p.subscribe
    ]


def _without(user: User, kind: str, entry: str) -> User:
    p = user.permissions
    assert p is not None
    return dataclasses.replace(
        user,
        permissions=Permissions(
            publish=tuple(e for e in p.publish if (kind, e) != ("publish", entry)),
            subscribe=tuple(e for e in p.subscribe if (kind, e) != ("subscribe", entry)),
        ),
    )


@pytest.mark.parametrize(("user_name", "kind", "entry"), [*_entries(CAPTURE), *_entries(CONSUMER)])
async def test_every_entry_is_needed(server_factory, user_name: str, kind: str, entry: str):
    user = next(u for u in USERS if u.name == user_name)
    reduced = _without(user, kind, entry)
    server = server_factory(users=tuple(reduced if u is user else u for u in USERS))
    await seed(server)
    with pytest.raises(FlowError, match="permissions violation"):
        await FLOWS[user_name](server, reduced)


# --- denials ------------------------------------------------------------------------------


async def _request_reaches_server(conn: Conn, subject: str, payload: bytes) -> bool:
    """True when the server routed the request (a reply, or "no responders" from the server)."""
    try:
        await conn.nc.request(subject, payload, timeout=1)
    except NoRespondersError:
        return True
    except TimeoutError:
        return False
    return True


async def _violated(conn: Conn, subject: str) -> bool:
    await conn.nc.flush(timeout=1)
    await asyncio.sleep(0.05)
    return any(f'"{subject.lower()}"' in v.lower() for v in conn.violations())


SEQ1 = json.dumps({"seq": 1}).encode()
CONSUMER_CFG = json.dumps(
    {"stream_name": "SEESAW_RAW", "config": {"name": "probe", "ack_policy": "explicit"}}
).encode()

# (user, subject, payload): each must be refused for that user and answered for seesaw-gate
DENIED_REQUESTS = [
    # the consumer has no access to SEESAW_RAW (PLAN N1 review-driven tests)
    (CONSUMER, "$JS.API.CONSUMER.CREATE.SEESAW_RAW.probe", CONSUMER_CFG),
    (CONSUMER, "$JS.API.STREAM.MSG.GET.SEESAW_RAW", SEQ1),
    (CONSUMER, "$JS.API.DIRECT.GET.SEESAW_RAW", SEQ1),
    (CONSUMER, "$JS.API.CONSUMER.DELETE.SEESAW_RAW.seesaw-gate", b""),
    # ... cannot forge memos, write payloads, or delete crops
    (CONSUMER, "seesaw.memo.v1.focus.forged", b"{}"),
    (CONSUMER, f"$KV.ax_contexts.{MEMO_ID}", b"{}"),
    (CONSUMER, "$JS.API.STREAM.PURGE.OBJ_SEESAW_CROPS", b""),
    (CONSUMER, "$JS.API.STREAM.MSG.GET.KV_ax_contexts", SEQ1),
    # capture cannot read payloads, publish memos, impersonate the gate, or touch SEESAW_RAW
    (CAPTURE, f"$JS.API.DIRECT.GET.KV_ax_contexts.$KV.ax_contexts.{MEMO_ID}", b""),
    (CAPTURE, "$JS.API.STREAM.MSG.GET.KV_ax_contexts", SEQ1),
    (CAPTURE, "seesaw.memo.v1.focus.forged", b"{}"),
    (CAPTURE, "$JS.API.CONSUMER.CREATE.SEESAW_RAW.probe", CONSUMER_CFG),
    (CAPTURE, "$JS.API.STREAM.MSG.GET.SEESAW_RAW", SEQ1),
    (CAPTURE, "$JS.API.STREAM.PURGE.OBJ_SEESAW_CROPS", b""),
]


@pytest.mark.parametrize(
    ("user", "subject", "payload"),
    DENIED_REQUESTS,
    ids=[f"{u.name}:{s}" for u, s, _ in DENIED_REQUESTS],
)
async def test_request_denied(server: Server, user: User, subject: str, payload: bytes):
    await seed(server)
    gate = await connect(server, GATE)
    if subject.endswith("DELETE.SEESAW_RAW.seesaw-gate"):
        # control on a throw-away consumer, so the real one stays for the denied attempt
        await gate.nc.jetstream().add_consumer(
            "SEESAW_RAW", api.ConsumerConfig(name="control", ack_policy=api.AckPolicy.EXPLICIT)
        )
        control = subject.replace("seesaw-gate", "control")
    else:
        control = subject
    assert await _request_reaches_server(gate, control, payload), "control: gate gets a reply"
    await gate.nc.close()

    conn = await connect(server, user)
    assert not await _request_reaches_server(conn, subject, payload)
    assert await _violated(conn, subject), conn.errors
    await conn.nc.close()


async def test_heartbeat_subjects_are_per_process(server: Server):
    capture = await connect(server, CAPTURE)
    await capture.nc.publish("seesaw.ops.v1.health.capture", b"{}")
    await capture.nc.publish("seesaw.ops.v1.health.gate", b"{}")
    assert not await _violated(capture, "seesaw.ops.v1.health.capture")
    assert await _violated(capture, "seesaw.ops.v1.health.gate")
    consumer = await connect(server, CONSUMER)
    await consumer.nc.publish("seesaw.ops.v1.health.capture", b"{}")
    assert await _violated(consumer, "seesaw.ops.v1.health.capture")
    for c in (capture, consumer):
        await c.nc.close()


DENIED_SUBSCRIPTIONS = [
    (user, subject)
    for user in (CAPTURE, CONSUMER)
    for subject in (
        "seesaw.raw.>",
        "seesaw.memo.>",
        "$KV.ax_contexts.>",
        "$O.SEESAW_CROPS.>",
        # the shared default inbox and every other user's inbox: replies to others are private
        "_INBOX.>",
        *(f"{u.inbox_prefix}.>" for u in USERS if u is not user),
    )
]


@pytest.mark.parametrize(
    ("user", "subject"),
    DENIED_SUBSCRIPTIONS,
    ids=[f"{u.name}:{s}" for u, s in DENIED_SUBSCRIPTIONS],
)
async def test_subscription_denied(server: Server, user: User, subject: str):
    gate = await connect(server, GATE)
    await gate.nc.subscribe(subject)
    assert not await _violated(gate, subject), "control: gate may subscribe"
    await gate.nc.close()
    conn = await connect(server, user)
    await conn.nc.subscribe(subject)
    assert await _violated(conn, subject)
    await conn.nc.close()


async def test_consumer_cannot_overhear_gate_fetching_raw(server: Server):
    await seed(server)
    spy = await connect(server, CONSUMER)
    overheard: list[bytes] = []

    async def record(msg) -> None:
        overheard.append(msg.data)

    await spy.nc.subscribe(f"{GATE.inbox_prefix}.>", cb=record)
    await spy.nc.subscribe("_INBOX.>", cb=record)

    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await js.publish("seesaw.raw.v1.focus", b'{"secret":"raw"}')
    sub = await js.pull_subscribe("seesaw.raw.v1.>", durable="seesaw-gate", stream="SEESAW_RAW")
    msgs = await sub.fetch(1, timeout=2)
    assert msgs[0].data == b'{"secret":"raw"}'
    await asyncio.sleep(0.2)
    assert overheard == []
    assert len(spy.violations()) == 2
    for c in (gate, spy):
        await c.nc.close()


async def test_consumer_push_deliveries_cannot_inject_into_streams(server: Server):
    """Creating consumers implies choosing a deliver subject; it must not reach raw or memos."""
    await seed(server)
    conn = await connect(server, CONSUMER)
    js = conn.nc.jetstream(timeout=2)
    with pytest.raises(Exception, match="cycle"):
        await js.add_consumer(
            "SEESAW_MEMOS",
            api.ConsumerConfig(
                name="loop", deliver_subject="seesaw.memo.v1.loop.x", ack_policy="none"
            ),
        )
    # unnamed on crops (the ordered-consumer form it is allowed), named on memos
    for stream, name, deliver in (
        ("OBJ_SEESAW_CROPS", None, "seesaw.memo.v1.inject.x"),
        ("OBJ_SEESAW_CROPS", None, "seesaw.raw.v1.inject"),
        ("SEESAW_MEMOS", "inject", "seesaw.raw.v1.inject"),
    ):
        await js.add_consumer(
            stream, api.ConsumerConfig(name=name, deliver_subject=deliver, ack_policy="none")
        )
    await asyncio.sleep(1.5)
    await conn.nc.close()
    gate = await connect(server, GATE)
    gjs = gate.nc.jetstream()
    assert (await gjs.stream_info("SEESAW_MEMOS")).state.messages == 1
    assert (await gjs.stream_info("SEESAW_RAW")).state.messages == 0
    await gate.nc.close()
