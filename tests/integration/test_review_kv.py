"""``seesaw second-opinion review`` reads payloads as seesaw-consumer, which may only get them."""

from __future__ import annotations

from harness import Server, connect

from seesaw.nats.accounts import CONSUMER, GATE
from seesaw.nats.provision import provision
from seesaw.review.kv import open_payloads

RAW_ID = "01M8XKMD40R45VVG034GY7T26B"
DATA = b'{"schema":"seesaw.payload/1"}'


async def test_the_consumer_reads_a_payload_and_a_missing_key_is_none(server: Server) -> None:
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await provision(js)
    await (await js.key_value("ax_contexts")).put(RAW_ID, DATA)
    deleted = "01M8XKMD40R45VVG034GY7T26C"
    kv = await js.key_value("ax_contexts")
    await kv.put(deleted, DATA)
    await kv.delete(deleted)
    await gate.nc.close()

    async with open_payloads(server.url, CONSUMER, server.passwords[CONSUMER.name]) as payloads:
        assert await payloads.get(RAW_ID) == DATA
        assert await payloads.get("01M8XKMD40R45VVG034GY7T26Z") is None
        assert await payloads.get(deleted) is None
