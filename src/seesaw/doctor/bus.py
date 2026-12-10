"""The doctor's NATS port over nats-py: subscribe and read stream/consumer info, nothing else.

``NatsBus`` exposes no way to publish. Its connection is made like ``seesaw provision``'s: no
reconnect, a bounded connect timeout, the user's own inbox prefix. The heartbeat
subscriptions are core NATS (no JetStream consumer is created).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Sequence
from typing import Any

import nats
from nats.aio.client import Client

from seesaw.nats.accounts import User
from seesaw.nats.provision import Finding, inspect

CONNECT_TIMEOUT_S = 3.0
INFO_TIMEOUT_S = 3.0


class NatsBus:
    def __init__(self, nc: Client, user: User) -> None:
        self._nc = nc
        self._user = user

    async def heartbeats(self, subjects: Sequence[str], wait_s: float) -> dict[str, Any]:
        latest: dict[str, Any] = {}
        done = asyncio.Event()

        async def on_msg(msg: Any) -> None:
            try:
                doc = json.loads(msg.data)
            except ValueError:
                return
            if isinstance(doc, dict):
                latest[msg.subject] = doc
                if all(s in latest for s in subjects):
                    done.set()

        subs = [await self._nc.subscribe(s, cb=on_msg) for s in subjects]
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done.wait(), wait_s)
        finally:
            for sub in subs:
                with contextlib.suppress(Exception):
                    await sub.unsubscribe()
        return latest

    async def topology(self) -> list[Finding]:
        js = self._nc.jetstream(prefix=self._user.api_prefix, timeout=INFO_TIMEOUT_S)
        return await inspect(js)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._nc.close()


def connector(url: str):  # type: ignore[no-untyped-def]
    """A ``BusConnector`` for ``url`` (loopback, from ``capture.toml`` or ``--url``)."""

    async def connect(user: User, password: str) -> NatsBus:
        async def quiet(exc: Exception) -> None:  # nats-py logs errors itself without this
            return None

        nc = await nats.connect(
            url,
            user=user.name,
            password=password,
            inbox_prefix=user.inbox_prefix,
            name="seesaw-doctor",
            allow_reconnect=False,
            connect_timeout=CONNECT_TIMEOUT_S,
            error_cb=quiet,
        )
        return NatsBus(nc, user)

    return connect
