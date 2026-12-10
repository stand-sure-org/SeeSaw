"""K9a slice B: ``JsRawPublisher`` against an ephemeral nats-server, as ``seesaw-capture``.

The ack confirms storage, a republish with the same ``Nats-Msg-Id`` is stored once, and a
server that went away makes the publish ``PublishDeferred`` (never a permanent drop).
"""

from __future__ import annotations

import nats
import pytest
from harness import Server, connect, stop_server

from seesaw.capture.ports import PublishDeferred
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.provision import provision
from seesaw.nats.publish import JsRawPublisher
from seesaw.nats.topology import TOPOLOGY

ID = "01M8XK00000000000000000001"


async def _provisioned(server: Server) -> None:
    gate = await connect(server, GATE)
    await provision(gate.nc.jetstream(), TOPOLOGY)
    await gate.nc.close()


async def test_a_republish_with_the_same_msg_id_is_stored_once(server: Server) -> None:
    await _provisioned(server)
    cap = await connect(server, CAPTURE)
    pub = JsRawPublisher(cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2))
    await pub.publish("seesaw.raw.v1.focus", b'{"n":1}', ID)
    await pub.publish("seesaw.raw.v1.focus", b'{"n":1}', ID)  # a retry after a lost ack
    await pub.publish("seesaw.raw.v1.focus", b'{"n":2}', "01M8XK00000000000000000002")
    assert cap.violations() == []
    await cap.nc.close()

    gate = await connect(server, GATE)
    info = await gate.nc.jetstream().stream_info(TOPOLOGY.raw.name)
    assert info.state.messages == 2
    await gate.nc.close()


async def test_a_closed_connection_defers(server: Server) -> None:
    await _provisioned(server)
    cap = await connect(server, CAPTURE)  # no reconnect: the close is final
    pub = JsRawPublisher(cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=1))
    await cap.nc.close()
    with pytest.raises(PublishDeferred, match=r"^ConnectionClosedError$"):
        await pub.publish("seesaw.raw.v1.focus", b"{}", ID)


async def test_a_server_that_went_away_defers_while_reconnecting(server: Server) -> None:
    await _provisioned(server)
    nc = await nats.connect(
        server.url,
        user=CAPTURE.name,
        password=server.passwords[CAPTURE.name],
        inbox_prefix=CAPTURE.inbox_prefix,
        connect_timeout=1,
        reconnect_time_wait=0.2,
        max_reconnect_attempts=-1,
    )
    try:
        pub = JsRawPublisher(nc.jetstream(prefix=CAPTURE.api_prefix, timeout=0.5))
        await pub.publish("seesaw.raw.v1.focus", b"{}", ID)
        stop_server(server)
        with pytest.raises(PublishDeferred) as info:
            await pub.publish("seesaw.raw.v1.focus", b"{}", "01M8XK00000000000000000002")
        assert str(info.value).isidentifier()
    finally:
        await nc.close()
