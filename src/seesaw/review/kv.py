"""Payloads from the KV, read as seesaw-consumer: direct gets only, nothing written."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from seesaw.nats.accounts import User
from seesaw.nats.topology import TOPOLOGY

CONNECT_TIMEOUT_S = 5.0
REQUEST_TIMEOUT_S = 5.0


class KvPayloads:
    def __init__(self, kv) -> None:  # type: ignore[no-untyped-def]
        self._kv = kv

    async def get(self, raw_id: str) -> bytes | None:
        from nats.js.errors import KeyNotFoundError

        try:  # KeyDeletedError is a KeyNotFoundError
            entry = await self._kv.get(raw_id)
        except KeyNotFoundError:
            return None
        return entry.value


@asynccontextmanager
async def open_payloads(url: str, user: User, password: str) -> AsyncIterator[KvPayloads]:
    """Connect as ``user`` without reconnecting, bind the payload bucket, close on exit."""
    import nats

    async def quiet(exc: Exception) -> None:  # nats-py logs errors itself without this
        return None

    nc = await nats.connect(
        url,
        user=user.name,
        password=password,
        inbox_prefix=user.inbox_prefix,
        error_cb=quiet,
        allow_reconnect=False,
        connect_timeout=CONNECT_TIMEOUT_S,
    )
    try:
        js = nc.jetstream(prefix=user.api_prefix, timeout=REQUEST_TIMEOUT_S)
        yield KvPayloads(await js.key_value(TOPOLOGY.payloads.bucket))
    finally:
        await nc.close()
