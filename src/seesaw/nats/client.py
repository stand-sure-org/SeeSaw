"""One NATS connection pattern for every SeeSaw process (gate, capture): fail fast at start,
then reconnect forever, with a bounded publish buffer while disconnected.

Extracted from the gate (K9a). Each process passes its own log events, so the gate keeps its
``gate_nats_error``/``gate_disconnected``/``gate_reconnected`` lines (3024-3026).
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import nats
from nats.aio.client import Client

from seesaw.log import LogEvent
from seesaw.nats.accounts import User

DEFAULT_PENDING_BYTES = 2 * 1024 * 1024
"""nats-py's own default (``DEFAULT_PENDING_SIZE``): what the gate has always run with."""
MAX_PENDING_BYTES = 64 * 1024 * 1024
"""Upper bound on the client's publish buffer while disconnected (memory only, NFR-S2)."""
RECONNECT_TIME_WAIT_S = 2.0
ERROR_REPEAT_S = 60.0
"""How often the same asynchronous error is logged. nats-py reports one per failed attempt,
every 2 s for as long as the server is down (issue #59)."""


@dataclass(frozen=True, slots=True)
class ConnectionEvents:
    """The caller's log events. ``error`` takes ``error`` (the exception type name only) and
    ``repeats`` (how many of the same were not logged since its last line); ``reconnected``
    takes ``outage_s`` and ``attempts`` (failed ones, counted as the errors nats-py reports
    while down: one per attempt); ``disconnected`` takes none."""

    error: LogEvent
    disconnected: LogEvent
    reconnected: LogEvent


@dataclass(slots=True)
class _ConnectionLog:
    """Logs an outage as its first error, one line a minute, and a summary (issue #59).
    Outside an outage there is no summary, so if an error stops repeating, the count of its
    last held-back lines is never logged."""

    events: ConnectionEvents
    logger: logging.Logger
    clock: Callable[[], float]
    _down_since: float | None = None
    _attempts: int = 0
    _last: dict[str, tuple[float, int]] = field(default_factory=dict)
    """Error type name -> when it was last logged, and the repeats held back since."""

    def error(self, exc: Exception) -> None:
        if self._down_since is not None:
            self._attempts += 1
        name, now = type(exc).__name__, self.clock()
        logged_at, repeats = self._last.get(name, (None, 0))
        if logged_at is not None and now - logged_at < ERROR_REPEAT_S:
            self._last[name] = (logged_at, repeats + 1)
            return
        self._last[name] = (now, 0)
        self.events.error(self.logger, error=name, repeats=repeats)

    def disconnected(self) -> None:
        if self._down_since is not None:
            return  # dropped again before a reconnect completed: the same outage
        self._down_since, self._attempts = self.clock(), 0
        self.events.disconnected(self.logger)

    def reconnected(self) -> None:
        now = self.clock()
        since = now if self._down_since is None else self._down_since
        self.events.reconnected(
            self.logger, outage_s=round(now - since, 1), attempts=self._attempts
        )
        self._down_since, self._attempts = None, 0
        self._last.clear()  # the next outage logs its first error at once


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
    clock: Callable[[], float] = time.monotonic,
) -> Client:
    """Connect as ``user``. Up to ``initial_attempts`` reconnects at start (launchd restarts
    the process); once connected, reconnect forever: a NATS restart can take over a minute
    (DESIGN 9.5 measured 68 s). ``pending_size`` bounds what nats-py buffers while
    disconnected; nats-py reads 0 or less as *no limit*, so it must be 1..``MAX_PENDING_BYTES``.
    ``on_reconnected`` runs on the client's loop after each reconnect (capture re-runs its
    flush, so events kept across the outage go out); if it raises, the ``error`` event logs
    the type name and the client carries on. ``on_error`` sees every asynchronous error,
    also a repeat that is not logged (``ERROR_REPEAT_S``): capture tells a rejected password
    from a server that is not up yet. If it raises, the client carries on.
    """
    if (
        isinstance(pending_size, bool)
        or not isinstance(pending_size, int)
        or not 0 < pending_size <= MAX_PENDING_BYTES
    ):
        raise ValueError(f"pending_size must be between 1 and {MAX_PENDING_BYTES} bytes")

    conn_log = _ConnectionLog(events, logger, clock)

    async def on_error_cb(exc: Exception) -> None:
        conn_log.error(exc)
        if on_error is not None:
            with contextlib.suppress(Exception):
                on_error(exc)

    async def on_disconnected() -> None:
        conn_log.disconnected()

    async def on_reconnected_cb() -> None:
        conn_log.reconnected()
        if on_reconnected is not None:
            try:
                on_reconnected()
            except Exception as exc:
                events.error(logger, error=type(exc).__name__, repeats=0)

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
