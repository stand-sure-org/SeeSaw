"""Capture's JetStream raw publisher (K9a slice B, FR-012): ``capture.ports.RawPublisher``.

Each raw event is an acked JetStream publish into ``SEESAW_RAW`` with ``Nats-Msg-Id`` set to
the event id: the ack confirms the stream stored it, and a republish of the same id inside the
stream's duplicate window (2 min) is acked as a duplicate rather than stored twice.

The transient/permanent split is the capture flush's contract. A transient failure means the
event was not (known to be) stored and is worth sending again: not connected, connection
closed or reconnecting or draining, the client's reconnect buffer full, the ack timed out, or
no responders (the stream is briefly unavailable, or JetStream answers 503). It raises
``PublishDeferred`` whose message is the cause's type name only, never the payload, so the
flush keeps the event in memory for the next round. Anything else (a rejected subject, a
permissions violation, a wrong expected stream, a payload over the limit) is re-raised as is:
the flush counts it and drops that event.

nats-py buffers a request made while reconnecting and may still send it after the publish
timed out here; the retry then carries the same ``Nats-Msg-Id``, so within the duplicate window
the stream keeps one copy, and past it the gate's id-dedupe covers the rest (AC7.4).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import nats.errors
import nats.js.errors

from seesaw.capture.ports import PublishDeferred
from seesaw.nats.topology import TOPOLOGY

TRANSIENT: tuple[type[BaseException], ...] = (
    TimeoutError,  # builtins, = asyncio.TimeoutError (3.11+); nats.errors.TimeoutError is one
    nats.errors.TimeoutError,
    nats.errors.NoRespondersError,
    nats.js.errors.NoStreamResponseError,
    nats.errors.ConnectionClosedError,
    nats.errors.ConnectionReconnectingError,
    nats.errors.ConnectionDrainingError,
    nats.errors.StaleConnectionError,
    nats.errors.OutboundBufferLimitError,
    nats.errors.NoServersError,
    nats.js.errors.ServiceUnavailableError,
)
"""Failures after which the event may be sent again with the same id. Never the broad
``nats.errors.Error``: ``APIError`` (a rejected publish) subclasses it."""


def is_transient(exc: BaseException) -> bool:
    return isinstance(exc, TRANSIENT)


DISCONNECTED = "Disconnected"
"""The ``PublishDeferred`` cause when the connection is down before the call (red team
2026-12-10): nats-py's publish would not refuse while reconnecting but queue the request in the
client's pending buffer (2 MiB) and time out, so every retry during an outage would stack another
copy. The reconnect notify drives the next flush instead."""


def deferred(exc: BaseException) -> PublishDeferred:
    """The ``PublishDeferred`` for a transient ``exc``: its type name only."""
    return PublishDeferred(type(exc).__name__)


class JsRawPublisher:
    """``RawPublisher`` on a JetStream context for ``seesaw-capture`` (its API prefix)."""

    def __init__(
        self,
        js: Any,
        stream: str = TOPOLOGY.raw.name,
        *,
        connected: Callable[[], bool] | None = None,
    ) -> None:
        self._js = js
        self._stream = stream
        self._connected = connected

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        if self._connected is not None and not self._connected():
            raise PublishDeferred(DISCONNECTED)
        try:
            await self._js.publish(
                subject, data, stream=self._stream, headers={"Nats-Msg-Id": msg_id}
            )
        except Exception as exc:
            if is_transient(exc):
                raise deferred(exc) from None
            raise
