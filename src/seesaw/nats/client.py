"""One NATS connection pattern for every SeeSaw process (gate, capture): fail fast at start,
then reconnect forever, with a bounded publish buffer while disconnected.

Extracted from the gate (K9a). Each process passes its own log events, so the gate keeps its
``gate_nats_error``/``gate_disconnected``/``gate_reconnected`` lines (3024-3026).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass

import nats
from nats.aio.client import Client

from seesaw.log import LogEvent
from seesaw.nats.accounts import User

DEFAULT_PENDING_BYTES = 2 * 1024 * 1024
"""nats-py's own default (``DEFAULT_PENDING_SIZE``): what the gate has always run with."""
MAX_PENDING_BYTES = 64 * 1024 * 1024
"""Upper bound on the client's publish buffer while disconnected (memory only, NFR-S2)."""
RECONNECT_TIME_WAIT_S = 2.0


@dataclass(frozen=True, slots=True)
class ConnectionEvents:
    """The caller's log events. ``error`` takes one field, ``error`` (the exception type name
    only); the other two take none."""

    error: LogEvent
    disconnected: LogEvent
    reconnected: LogEvent


async def connect(
    url: str,
    *,
    user: User,
    password: str,
    name: str,
    connect_timeout: float,
    events: ConnectionEvents,
    logger: logging.Logger,
    initial_attempts: int = 2,
    pending_size: int = DEFAULT_PENDING_BYTES,
    on_reconnected: Callable[[], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> Client:
    """Connect as ``user``. Up to ``initial_attempts`` reconnects at start (launchd restarts
    the process); once connected, reconnect forever: a NATS restart can take over a minute
    (DESIGN 9.5 measured 68 s). ``pending_size`` bounds what nats-py buffers while
    disconnected; nats-py reads 0 or less as *no limit*, so it must be 1..``MAX_PENDING_BYTES``.
    ``on_reconnected`` runs on the client's loop after each reconnect (capture re-runs its
    flush, so events kept across the outage go out); if it raises, the ``error`` event logs
    the type name and the client carries on. ``on_error`` sees each asynchronous error after
    it is logged (capture tells a rejected password from a server that is not up yet); if it
    raises, the client carries on.
    """
    if (
        isinstance(pending_size, bool)
        or not isinstance(pending_size, int)
        or not 0 < pending_size <= MAX_PENDING_BYTES
    ):
        raise ValueError(f"pending_size must be between 1 and {MAX_PENDING_BYTES} bytes")

    async def on_error_cb(exc: Exception) -> None:
        events.error(logger, error=type(exc).__name__)
        if on_error is not None:
            with contextlib.suppress(Exception):
                on_error(exc)

    async def on_disconnected() -> None:
        events.disconnected(logger)

    async def on_reconnected_cb() -> None:
        events.reconnected(logger)
        if on_reconnected is not None:
            try:
                on_reconnected()
            except Exception as exc:
                events.error(logger, error=type(exc).__name__)

    nc = await nats.connect(
        url,
        user=user.name,
        password=password,
        inbox_prefix=user.inbox_prefix,
        name=name,
        connect_timeout=connect_timeout,
        reconnect_time_wait=RECONNECT_TIME_WAIT_S,
        max_reconnect_attempts=initial_attempts,
        pending_size=pending_size,
        error_cb=on_error_cb,
        disconnected_cb=on_disconnected,
        reconnected_cb=on_reconnected_cb,
    )
    nc.options["max_reconnect_attempts"] = -1  # read on every attempt by nats-py
    return nc
