"""K9a slice B: capture's JetStream raw publisher and the transient/permanent split.

No server here (``tests/integration/test_raw_publisher.py`` runs the real one): the JetStream
context is a fake that raises what nats-py raises.
"""

from __future__ import annotations

import asyncio
from typing import Any

import nats.errors
import nats.js.errors
import pytest

from seesaw.capture.ports import PublishDeferred, RawPublisher
from seesaw.nats.cropstore import ObjectStoreCropStore
from seesaw.nats.publish import JsRawPublisher, is_transient
from seesaw.nats.topology import TOPOLOGY

SECRET = "ghp_" + "A" * 36


TRANSIENT: list[BaseException] = [
    nats.errors.TimeoutError(),
    nats.errors.FlushTimeoutError(),
    TimeoutError(),
    nats.errors.NoRespondersError(),
    nats.js.errors.NoStreamResponseError(),  # js.publish re-raises no responders as this
    nats.errors.ConnectionClosedError(),
    nats.errors.ConnectionReconnectingError(),
    nats.errors.ConnectionDrainingError(),
    nats.errors.StaleConnectionError(),
    nats.errors.UnexpectedEOF(),
    nats.errors.OutboundBufferLimitError(),
    nats.errors.NoServersError(),
    nats.js.errors.ServiceUnavailableError(code=503, description="temporarily unavailable"),
]

PERMANENT: list[BaseException] = [
    nats.js.errors.BadRequestError(code=400, err_code=10060, description="wrong stream"),
    nats.js.errors.ServerError(code=500, description="internal"),
    nats.js.errors.APIError(code=409, description="conflict"),
    nats.js.errors.NotFoundError(),
    nats.errors.BadSubjectError(),
    nats.errors.MaxPayloadError(),
    nats.errors.AuthorizationError(),
    nats.errors.Error("some other client error"),
    ValueError("bad payload"),
]


class FakeJs:
    def __init__(self, raises: BaseException | None = None) -> None:
        self.raises = raises
        self.calls: list[tuple[str, bytes, dict[str, Any]]] = []

    async def publish(self, subject: str, payload: bytes = b"", **kwargs: Any) -> object:
        self.calls.append((subject, payload, kwargs))
        if self.raises is not None:
            raise self.raises
        return object()


async def test_publish_is_acked_with_the_msg_id_header_on_the_raw_stream() -> None:
    js = FakeJs()
    pub: RawPublisher = JsRawPublisher(js)  # type: ignore[arg-type]
    await pub.publish("seesaw.raw.v1.focus", b"{}", "01M8XK00000000000000000001")
    assert js.calls == [
        (
            "seesaw.raw.v1.focus",
            b"{}",
            {
                "stream": TOPOLOGY.raw.name,
                "headers": {"Nats-Msg-Id": "01M8XK00000000000000000001"},
            },
        )
    ]


@pytest.mark.parametrize("exc", TRANSIENT, ids=lambda e: type(e).__name__)
async def test_a_transient_failure_is_deferred_by_type_name_only(exc: BaseException) -> None:
    pub = JsRawPublisher(FakeJs(raises=exc))  # type: ignore[arg-type]
    with pytest.raises(PublishDeferred) as info:
        await pub.publish("seesaw.raw.v1.focus", SECRET.encode(), "id")
    assert str(info.value) == type(exc).__name__
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


@pytest.mark.parametrize("exc", PERMANENT, ids=lambda e: type(e).__name__)
async def test_a_permanent_failure_is_raised_as_is(exc: BaseException) -> None:
    pub = JsRawPublisher(FakeJs(raises=exc))  # type: ignore[arg-type]
    with pytest.raises(type(exc)) as info:
        await pub.publish("seesaw.raw.v1.focus", b"{}", "id")
    assert info.value is exc
    assert not isinstance(info.value, PublishDeferred)


@pytest.mark.parametrize("exc", TRANSIENT, ids=lambda e: type(e).__name__)
def test_is_transient_agrees(exc: BaseException) -> None:
    assert is_transient(exc)


@pytest.mark.parametrize("exc", PERMANENT, ids=lambda e: type(e).__name__)
def test_is_transient_rejects_permanent(exc: BaseException) -> None:
    assert not is_transient(exc)


def test_cancellation_is_not_transient() -> None:
    assert not is_transient(asyncio.CancelledError())


# --- the crop store defers the same way (K9a slice B, owner decision 6) -------------------------


class FakeObjJs:
    def __init__(self, *, bind: BaseException | None = None, put: BaseException | None = None):
        self.bind = bind
        self.put_exc = put
        self.binds = 0
        self.puts: list[str] = []

    async def object_store(self, bucket: str) -> FakeObjJs:
        self.binds += 1
        if self.bind is not None:
            raise self.bind
        return self

    async def put(self, name: str, data: bytes) -> None:
        self.puts.append(name)
        if self.put_exc is not None:
            raise self.put_exc


@pytest.mark.parametrize("where", ["bind", "put"])
async def test_a_transient_crop_store_failure_is_deferred(where: str) -> None:
    js = FakeObjJs(**{where: nats.errors.TimeoutError()})  # type: ignore[arg-type]
    store = ObjectStoreCropStore(js)
    with pytest.raises(PublishDeferred) as info:
        await store.put("x.jpg", b"\xff\xd8")
    assert str(info.value) == "TimeoutError"


async def test_a_permanent_crop_store_failure_is_raised_as_is() -> None:
    exc = nats.js.errors.BucketNotFoundError()
    store = ObjectStoreCropStore(FakeObjJs(bind=exc))
    with pytest.raises(nats.js.errors.BucketNotFoundError) as info:
        await store.put("x.jpg", b"\xff\xd8")
    assert info.value is exc


async def test_a_crop_store_bind_is_retried_after_a_deferral() -> None:
    js = FakeObjJs(bind=nats.errors.NoServersError())
    store = ObjectStoreCropStore(js)
    with pytest.raises(PublishDeferred):
        await store.put("x.jpg", b"\xff\xd8")
    js.bind = None
    await store.put("x.jpg", b"\xff\xd8")
    assert js.binds == 2
    assert js.puts == ["x.jpg"]


# --- red team 2026-12-10: no publish while disconnected ------------------------------------------
# nats-py's publish does not refuse while reconnecting: it appends to the client's pending buffer
# and returns, and the request then times out. Every retry during an outage (each notify, each
# heartbeat tick) would stack another copy (a crop is up to 1 MiB; the buffer is 2 MiB) and cost
# the full timeout. Both edges defer at once when the connection is down; the reconnect notify
# drives the next flush.


async def test_the_raw_publisher_defers_without_touching_nats_while_disconnected() -> None:
    js = FakeJs()
    pub = JsRawPublisher(js, connected=lambda: False)
    with pytest.raises(PublishDeferred) as info:
        await pub.publish("seesaw.raw.v1.text", b"{}", "01J")
    assert str(info.value) == "Disconnected"
    assert js.calls == []


async def test_the_raw_publisher_publishes_while_connected() -> None:
    js = FakeJs()
    await JsRawPublisher(js, connected=lambda: True).publish("seesaw.raw.v1.text", b"{}", "01J")
    assert len(js.calls) == 1


async def test_the_crop_store_defers_without_touching_nats_while_disconnected() -> None:
    js = FakeObjJs()
    store = ObjectStoreCropStore(js, connected=lambda: False)
    with pytest.raises(PublishDeferred) as info:
        await store.put("x.jpg", b"\xff\xd8")
    assert str(info.value) == "Disconnected"
    assert js.binds == 0
    assert js.puts == []
