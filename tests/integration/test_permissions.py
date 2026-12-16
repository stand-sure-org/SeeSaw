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
    schaumbett_flow,
    seed,
)
from nats.errors import NoRespondersError
from nats.js import api

from seesaw.nats.accounts import (
    ACCOUNT,
    CAPTURE,
    CONSUMER,
    GATE,
    SCHAUMBETT,
    USERS,
    Permissions,
    User,
    local_subject,
)
from seesaw.nats.topology import TOPOLOGY

FLOWS = {
    CAPTURE.name: capture_flow,
    CONSUMER.name: consumer_flow,
    SCHAUMBETT.name: schaumbett_flow,
}


async def test_capture_flow_allowed(server: Server):
    await seed(server)
    await capture_flow(server, CAPTURE)


async def test_consumer_flow_allowed(server: Server):
    await seed(server)
    await consumer_flow(server, CONSUMER)


async def test_schaumbett_flow_allowed(server: Server):
    await seed(server)
    await schaumbett_flow(server, SCHAUMBETT)


async def test_each_memo_consumer_gets_every_memo_independently(server: Server):
    """ypka and Schaumbett each have their own durable: one's ack does not consume the other's."""
    await seed(server)
    await consumer_flow(server, CONSUMER)
    await schaumbett_flow(server, SCHAUMBETT)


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


@pytest.mark.parametrize(
    ("user_name", "kind", "entry"),
    [*_entries(CAPTURE), *_entries(CONSUMER), *_entries(SCHAUMBETT)],
)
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


def _create(stream: str, name: str | None = None, deliver: str | None = None) -> bytes:
    config: dict[str, str] = {"ack_policy": "explicit"}
    if name:
        config["name"] = name
    if deliver:
        config["deliver_subject"] = deliver
    return json.dumps({"stream_name": stream, "config": config}).encode()


CONSUMER_CFG = _create("SEESAW_RAW", "probe")
PULL_PROBE = json.dumps({"batch": 1, "max_bytes": 1, "no_wait": True}).encode()
"""A fetch the server answers at once with a status (409), without delivering the memo."""

# (user, subject, payload): each must be refused for that user and answered for seesaw-gate
DENIED_REQUESTS = [
    # the consumer has no access to SEESAW_RAW (PLAN N1 review-driven tests)
    (CONSUMER, "$JS.API.CONSUMER.CREATE.SEESAW_RAW.probe", CONSUMER_CFG),
    (CONSUMER, "$JS.API.STREAM.MSG.GET.SEESAW_RAW", SEQ1),
    (CONSUMER, "$JS.API.DIRECT.GET.SEESAW_RAW", SEQ1),
    (CONSUMER, "$JS.API.CONSUMER.DELETE.SEESAW_RAW.seesaw-gate", b""),
    # ... cannot create or delete any consumer (a create chooses a deliver subject)
    (CONSUMER, "$JS.API.CONSUMER.CREATE.SEESAW_MEMOS.probe", _create("SEESAW_MEMOS", "probe")),
    (CONSUMER, "$JS.API.CONSUMER.CREATE.SEESAW_MEMOS", _create("SEESAW_MEMOS")),
    (CONSUMER, "$JS.API.CONSUMER.DURABLE.CREATE.SEESAW_MEMOS.probe", _create("SEESAW_MEMOS")),
    (CONSUMER, "$JS.API.CONSUMER.CREATE.OBJ_SEESAW_CROPS", _create("OBJ_SEESAW_CROPS")),
    (CONSUMER, "$JS.API.CONSUMER.CREATE.KV_ax_contexts", _create("KV_ax_contexts")),
    (CONSUMER, "$JS.API.CONSUMER.DELETE.SEESAW_MEMOS.ypka", b""),
    # ... cannot forge memos, write payloads, or delete crops
    (CONSUMER, "seesaw.memo.v1.focus.forged", b"{}"),
    (CONSUMER, f"$KV.ax_contexts.{MEMO_ID}", b"{}"),
    (CONSUMER, "$JS.API.STREAM.PURGE.OBJ_SEESAW_CROPS", b""),
    (CONSUMER, "$JS.API.STREAM.MSG.GET.KV_ax_contexts", SEQ1),
    # ... and cannot pull from Schaumbett's durable
    (CONSUMER, "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett", PULL_PROBE),
    # Schaumbett (its D6): its own durable and KV gets only. Not ypka's durable, not crops,
    (SCHAUMBETT, "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka", PULL_PROBE),
    (SCHAUMBETT, "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS", SEQ1),
    (SCHAUMBETT, "$JS.API.STREAM.INFO.OBJ_SEESAW_CROPS", b""),
    # ... not SEESAW_RAW,
    (SCHAUMBETT, "$JS.API.CONSUMER.CREATE.SEESAW_RAW.probe", CONSUMER_CFG),
    (SCHAUMBETT, "$JS.API.STREAM.MSG.GET.SEESAW_RAW", SEQ1),
    (SCHAUMBETT, "$JS.API.DIRECT.GET.SEESAW_RAW", SEQ1),
    # ... no consumer create or delete in any form,
    (SCHAUMBETT, "$JS.API.CONSUMER.CREATE.SEESAW_MEMOS.probe", _create("SEESAW_MEMOS", "probe")),
    (SCHAUMBETT, "$JS.API.CONSUMER.CREATE.SEESAW_MEMOS", _create("SEESAW_MEMOS")),
    (SCHAUMBETT, "$JS.API.CONSUMER.DURABLE.CREATE.SEESAW_MEMOS.probe", _create("SEESAW_MEMOS")),
    (SCHAUMBETT, "$JS.API.CONSUMER.DELETE.SEESAW_MEMOS.schaumbett", b""),
    (SCHAUMBETT, "$JS.API.CONSUMER.DELETE.SEESAW_MEMOS.ypka", b""),
    # ... and no writes or stream reads beyond direct gets
    (SCHAUMBETT, "seesaw.memo.v1.focus.forged", b"{}"),
    (SCHAUMBETT, f"$KV.ax_contexts.{MEMO_ID}", b"{}"),
    (SCHAUMBETT, "$JS.API.STREAM.MSG.GET.KV_ax_contexts", SEQ1),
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
    if ".CONSUMER.DELETE." in subject:
        # control on a throw-away consumer, so the real one stays for the denied attempt
        stream, durable = subject.split(".")[-2:]
        await gate.nc.jetstream().add_consumer(
            stream, api.ConsumerConfig(name="control", ack_policy=api.AckPolicy.EXPLICIT)
        )
        control = subject.replace(durable, "control")
    else:
        control = subject
    assert await _request_reaches_server(gate, control, payload), "control: gate gets a reply"
    await gate.nc.close()

    conn = await connect(server, user)
    # both the SEESAW form and the importing account's local API prefix are refused
    for attempt in dict.fromkeys((subject, local_subject(subject))):
        assert not await _request_reaches_server(conn, attempt, payload)
        assert await _violated(conn, attempt), conn.errors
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
    for user in (CAPTURE, CONSUMER, SCHAUMBETT)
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


async def test_consumer_cannot_inject_through_a_push_consumer(server: Server):
    """With interest on the target subjects, a push consumer would copy into the stream.

    The gate (allowed to create consumers) shows the effect; seesaw-consumer is refused.
    """
    await seed(server)
    gate = await connect(server, GATE)
    for subject in ("seesaw.raw.v1.inject", "seesaw.memo.v1.inject.x"):
        await gate.nc.subscribe(subject)  # someone listening, e.g. `nats sub 'seesaw.>'`
    gjs = gate.nc.jetstream()

    async def counts() -> tuple[int, int]:
        raw = (await gjs.stream_info("SEESAW_RAW")).state.messages
        return raw, (await gjs.stream_info("SEESAW_MEMOS")).state.messages

    before = await counts()
    spy = await connect(server, CONSUMER)
    attempts = [
        ("OBJ_SEESAW_CROPS", None, "seesaw.raw.v1.inject"),
        ("OBJ_SEESAW_CROPS", None, "seesaw.memo.v1.inject.x"),
        ("SEESAW_MEMOS", "inject", "seesaw.raw.v1.inject"),
    ]
    for stream, name, deliver in attempts:
        subject = f"$JS.API.CONSUMER.CREATE.{stream}" + (f".{name}" if name else "")
        for attempt in (subject, local_subject(subject)):
            assert not await _request_reaches_server(spy, attempt, _create(stream, name, deliver))
            assert await _violated(spy, attempt)
    await spy.nc.close()
    await asyncio.sleep(0.5)
    assert await counts() == before

    # control: the same push consumer created by the gate does inject into SEESAW_RAW
    await gjs.add_consumer(
        "OBJ_SEESAW_CROPS",
        api.ConsumerConfig(deliver_subject="seesaw.raw.v1.inject", ack_policy="none"),
    )
    await asyncio.sleep(0.5)
    assert (await counts())[0] > before[0]
    await gate.nc.close()


# --- reply-subject injection: why capture and the consumer live in their own accounts --------

_REQUEST_BODY = {
    "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka": json.dumps(
        {"batch": 5, "expires": 300_000_000}
    ).encode(),
    "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett": json.dumps(
        {"batch": 5, "expires": 300_000_000}
    ).encode(),
    "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS": SEQ1,
    "$JS.API.STREAM.MSG.GET.OBJ_SEESAW_CROPS": SEQ1,
}


def _concrete(subject: str) -> str:
    """A matching literal subject for an allow entry ending in ``>``."""
    if not subject.endswith(".>"):
        return subject
    stem = subject[:-2]
    return f"{stem}.$KV.ax_contexts.{MEMO_ID}" if "KV_ax_contexts" in stem else f"{stem}.x"


STREAM_SUBJECTS = ("seesaw.raw.v1.inject", "seesaw.memo.v1.inject.x")


async def _reply_inject(server: Server, user: User, sender: User) -> tuple[int, int]:
    """As ``sender``, send each of ``user``'s allowed API requests with hostile replies.

    Returns how many messages that added to SEESAW_RAW and SEESAW_MEMOS. The publish subject
    is always allowed; only the reply is chosen to land in a stream: the stream subjects, and
    every subject the user's own account imports.
    """
    assert user.permissions is not None
    gate = await connect(server, GATE)
    for subject in STREAM_SUBJECTS:
        await gate.nc.subscribe(subject)  # interest, as for the push-consumer case
    gjs = gate.nc.jetstream()

    async def counts() -> tuple[int, int]:
        raw = (await gjs.stream_info("SEESAW_RAW")).state.messages
        return raw, (await gjs.stream_info("SEESAW_MEMOS")).state.messages

    before = await counts()
    # each import under both names: as SEESAW exports it, and as the importing account sees it
    imported = (f(s) for s in user.permissions.publish for f in (str, local_subject))
    replies = list(dict.fromkeys([*STREAM_SUBJECTS, *map(_concrete, imported)]))
    conn = await connect(server, sender)
    for subject in user.permissions.publish:
        if not subject.startswith("$JS.API."):
            continue
        send = subject if sender.account == ACCOUNT else local_subject(subject)
        for reply in replies:
            body = _REQUEST_BODY.get(subject, b"")
            await conn.nc.publish(_concrete(send), body, reply=reply)
    await conn.nc.flush(timeout=1)
    await asyncio.sleep(1)
    after = await counts()
    for c in (conn, gate):
        await c.nc.close()
    return after[0] - before[0], after[1] - before[1]


@pytest.mark.parametrize("user", [CAPTURE, CONSUMER, SCHAUMBETT], ids=lambda u: u.name)
async def test_reply_subject_cannot_inject(server: Server, user: User):
    await seed(server)
    assert await _reply_inject(server, user, user) == (0, 0)


async def test_reply_subject_injects_within_one_account_control(server: Server):
    """The same requests sent from inside SEESAW do land: the test can see the hole."""
    await seed(server)
    raw, memos = await _reply_inject(server, CONSUMER, GATE)
    assert raw > 0
    assert memos > 0


@pytest.mark.parametrize("user", [CAPTURE, CONSUMER, SCHAUMBETT], ids=lambda u: u.name)
async def test_importing_accounts_have_no_jetstream(server: Server, user: User):
    conn = await connect(server, user)
    for prefix in ("$JS.API", user.api_prefix):
        with pytest.raises(Exception):  # noqa: B017, PT011 - refused or not exported
            await conn.nc.jetstream(prefix=prefix, timeout=1).account_info()
    await conn.nc.close()


async def test_long_fetch_through_the_import_gets_late_messages(server: Server):
    """The pull export streams responses: a memo published mid-wait still arrives."""
    await seed(server)
    conn = await connect(server, CONSUMER)
    js = conn.nc.jetstream(prefix=CONSUMER.api_prefix, timeout=2)
    sub = await js.pull_subscribe_bind(durable="ypka", stream="SEESAW_MEMOS")
    first = await sub.fetch(1, timeout=2)
    await first[0].ack_sync(timeout=2)

    gate = await connect(server, GATE)

    async def publish_later() -> None:
        await asyncio.sleep(2)
        await gate.nc.jetstream().publish("seesaw.memo.v1.focus.late", b'{"late":1}')

    task = asyncio.create_task(publish_later())
    late = await sub.fetch(1, timeout=6)
    await task
    assert late[0].data == b'{"late":1}'
    await late[0].ack_sync(timeout=2)
    assert conn.violations() == []
    for c in (conn, gate):
        await c.nc.close()


async def test_memo_consumers_cannot_settle_each_others_deliveries(server: Server):
    """An ack is a plain publish (no reply), so this checks the violation only."""
    pairs = [
        (CONSUMER, "$JS.ACK.SEESAW_MEMOS.schaumbett.1.1.1.1.1.0"),
        (SCHAUMBETT, "$JS.ACK.SEESAW_MEMOS.ypka.1.1.1.1.1.0"),
        (SCHAUMBETT, "seesaw.ops.v1.health.capture"),
    ]
    for user, subject in pairs:
        conn = await connect(server, user)
        await conn.nc.publish(subject, b"+ACK")
        assert await _violated(conn, subject), (user.name, subject)
        await conn.nc.close()


async def test_long_fetch_for_schaumbett_gets_late_messages(server: Server):
    """A long fetch on Schaumbett's durable still receives a memo published mid-wait."""
    await seed(server)
    conn = await connect(server, SCHAUMBETT)
    js = conn.nc.jetstream(prefix=SCHAUMBETT.api_prefix, timeout=2)
    sub = await js.pull_subscribe_bind(durable="schaumbett", stream="SEESAW_MEMOS")
    first = await sub.fetch(1, timeout=2)
    await first[0].ack_sync(timeout=2)

    gate = await connect(server, GATE)

    async def publish_later() -> None:
        await asyncio.sleep(2)
        await gate.nc.jetstream().publish("seesaw.memo.v1.focus.late", b'{"late":1}')

    task = asyncio.create_task(publish_later())
    late = await sub.fetch(1, timeout=6)
    await task
    assert late[0].data == b'{"late":1}'
    await late[0].ack_sync(timeout=2)
    assert conn.violations() == []
    for c in (conn, gate):
        await c.nc.close()


@pytest.mark.parametrize("user", [CONSUMER, SCHAUMBETT], ids=lambda u: u.name)
async def test_batch_fetch_through_the_import_gets_every_memo(server: Server, user: User):
    """One pull request, several responses: needs ``response_type: stream`` on the export."""
    await seed(server)
    gate = await connect(server, GATE)
    for i in range(2):
        await gate.nc.jetstream().publish(f"seesaw.memo.v1.focus.batch{i}", b"{}")
    await gate.nc.close()
    conn = await connect(server, user)
    js = conn.nc.jetstream(prefix=user.api_prefix, timeout=2)
    durable = TOPOLOGY.ypka.durable if user is CONSUMER else TOPOLOGY.schaumbett.durable
    sub = await js.pull_subscribe_bind(durable=durable, stream="SEESAW_MEMOS")
    msgs = await sub.fetch(3, timeout=2)
    assert len(msgs) == 3
    for m in msgs:
        await m.ack_sync(timeout=2)
    await conn.nc.close()
