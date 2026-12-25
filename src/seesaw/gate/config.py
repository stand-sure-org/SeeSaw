"""Gate service configuration, from the environment only.

The LaunchAgent sets the non-secret values in its plist and starts the gate under
``fnox exec``, which puts ``SEESAW_NATS_GATE_PASSWORD`` in the environment (DESIGN 9.2), so no
config file holds a secret. Everything is checked at start; a bad value exits 2 before any
connection is made.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, TypeVar, cast

from seesaw.gate.julia import check_url
from seesaw.gate.model import ModelConfig
from seesaw.gate.second import WAIT_BUDGET_S
from seesaw.nats.accounts import GATE
from seesaw.nats.topology import TOPOLOGY, Topology
from seesaw.settings import (  # ConfigError: re-exported for the CLI
    ConfigError,
    check_range,
    resolve_nats_url,
)

DEFAULT_URL = "nats://127.0.0.1:4222"
"""Loopback by address, not ``localhost`` (DESIGN 9.3)."""

MAX_SHUTDOWN_S = 15.0
"""Upper bound for the graceful shutdown; the LaunchAgent's ExitTimeOut is longer."""

HOLD_MARGIN_MS = 1000
"""Slack between the longest hold and ``ack_wait``."""

HANDLE_BLOCKING_CALLS = 4
"""Requests one ``handle`` can block on, each up to ``request_timeout_s``: KV get, KV
create, memo publish, ack. The runner ticks between messages, so a stalled NATS delays a tick
by at most one handle. (A ``visual`` event also reads its crop: a few direct gets of a ~200 KB
JPEG; covered by ``HOLD_MARGIN_MS`` only while NATS answers.)"""

MAX_REQUEST_TIMEOUT_S = 5.0
"""Cap so that, with the defaults, window/park + tick + 4 x 5 s + margin (27.25 s) still fits
inside the 30 s ``ack_wait``."""

URL_ENV = "SEESAW_NATS_URL"
TICK_ENV = "SEESAW_GATE_TICK_S"
HEARTBEAT_ENV = "SEESAW_GATE_HEARTBEAT_S"
FETCH_BATCH_ENV = "SEESAW_GATE_FETCH_BATCH"
SHUTDOWN_ENV = "SEESAW_GATE_SHUTDOWN_S"
REQUEST_TIMEOUT_ENV = "SEESAW_GATE_REQUEST_TIMEOUT_S"
SECOND_OPINION_ENV = "SEESAW_GATE_SECOND_OPINION"
SECOND_OPINION_URL_ENV = "SEESAW_GATE_SECOND_OPINION_URL"
SECOND_OPINION_TIMEOUT_ENV = "SEESAW_GATE_SECOND_OPINION_TIMEOUT_MS"

DEFAULT_SECOND_OPINION_URL = "http://127.0.0.1:8731"
DEFAULT_SECOND_OPINION_TIMEOUT_MS = 1500
"""NFR-P8, revised 2026-12-24: ``seesaw.gate.second.DEADLINE_S``."""
MAX_SECOND_OPINION_TIMEOUT_MS = round(WAIT_BUDGET_S * 1000)
"""The wait budget: one wait cannot exceed it, and ``check_timing`` counts it."""


@dataclass(frozen=True, slots=True)
class SecondOpinionConfig:
    """julia-eval DESIGN 9.2. ``off`` (or unset) is no config at all."""

    mode: Literal["shadow", "on"]
    url: str = DEFAULT_SECOND_OPINION_URL
    """Loopback only: the model is sent captured text."""
    timeout_ms: int = DEFAULT_SECOND_OPINION_TIMEOUT_MS
    """``on``: the longest the gate waits for an answer. ``shadow`` never waits."""

    @property
    def decide_wait_ms(self) -> int:
        """How much longer the model can delay a tick (``check_timing``): in ``on`` the wait
        budget, since a burst can put several waits before one tick."""
        return MAX_SECOND_OPINION_TIMEOUT_MS if self.mode == "on" else 0

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SecondOpinionConfig | None:
        mode = env.get(SECOND_OPINION_ENV) or "off"
        if mode == "off":  # nothing else is read, so ``off`` always works
            return None
        if mode not in ("shadow", "on"):
            raise ConfigError(f"{SECOND_OPINION_ENV} must be off, shadow or on")
        url = env.get(SECOND_OPINION_URL_ENV) or DEFAULT_SECOND_OPINION_URL
        try:
            check_url(url)
        except ValueError as e:
            raise ConfigError(f"{SECOND_OPINION_URL_ENV} {e}") from None
        return cls(
            mode=cast(Literal["shadow", "on"], mode),
            url=url,
            timeout_ms=_read(
                env,
                SECOND_OPINION_TIMEOUT_ENV,
                int,
                DEFAULT_SECOND_OPINION_TIMEOUT_MS,
                lo=1,
                hi=MAX_SECOND_OPINION_TIMEOUT_MS,
            ),
        )


@dataclass(frozen=True, slots=True)
class GateConfig:
    password: str = field(repr=False)
    url: str = DEFAULT_URL
    tick_interval_s: float = 0.25
    """How often the model's ``tick`` runs; bounds the delay after a bucket closes."""
    heartbeat_interval_s: float = 30.0
    """AC7.2: every 30 s on ``seesaw.ops.v1.health.gate``."""
    fetch_batch: int = 16
    shutdown_timeout_s: float = 10.0
    request_timeout_s: float = 5.0
    """JetStream API calls, KV, memo publish and acks."""
    second_opinion: SecondOpinionConfig | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str], *, url: str | None = None) -> GateConfig:
        password = env.get(GATE.auth_env, "")
        if not password:
            raise ConfigError(f"set {GATE.auth_env} (e.g. via fnox exec)")
        return cls(
            password=password,
            url=resolve_nats_url(url, env, None),  # issue #48: --url, then the env
            tick_interval_s=_read(env, TICK_ENV, float, 0.25, lo=0.01, hi=1.0),
            heartbeat_interval_s=_read(env, HEARTBEAT_ENV, float, 30.0, lo=0.1, hi=3600.0),
            fetch_batch=_read(
                env, FETCH_BATCH_ENV, int, 16, lo=1, hi=TOPOLOGY.gate.max_ack_pending
            ),
            shutdown_timeout_s=_read(env, SHUTDOWN_ENV, float, 10.0, lo=0.5, hi=MAX_SHUTDOWN_S),
            request_timeout_s=_read(
                env, REQUEST_TIMEOUT_ENV, float, 5.0, lo=0.1, hi=MAX_REQUEST_TIMEOUT_S
            ),
            second_opinion=SecondOpinionConfig.from_env(env),
        )


N = TypeVar("N", int, float)


def _read[N: (int, float)](
    env: Mapping[str, str], name: str, kind: Callable[[str], N], default: N, *, lo: N, hi: N
) -> N:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a{'n integer' if kind is int else ' number'}") from None
    return check_range(name, value, lo=lo, hi=hi)


def check_timing(
    tick_interval_s: float,
    request_timeout_s: float,
    topology: Topology,
    model: ModelConfig,
    *,
    decide_wait_ms: float = 0,
) -> None:
    """Every hold must end well inside ``ack_wait``.

    A text event is held until its bucket closes (``window_ms``), a ``visual`` event at most
    ``park_ms``; either is released on the first tick after that, which can slip by one tick
    interval plus one ``handle`` (``HANDLE_BLOCKING_CALLS`` requests of up to
    ``request_timeout_s`` each when NATS stalls, plus ``decide_wait_ms`` for a second opinion in
    ``on``). If a hold outlives
    ``ack_wait`` the server redelivers the held event (``held_redelivered``) and, worse, a
    second gate instance could decide it again.
    """
    longest = (
        max(model.window_ms, model.park_ms)
        + tick_interval_s * 1000
        + HANDLE_BLOCKING_CALLS * request_timeout_s * 1000
        + decide_wait_ms
        + HOLD_MARGIN_MS
    )
    ack_wait_ms = topology.gate.ack_wait_s * 1000
    if longest > ack_wait_ms:
        raise ConfigError(
            f"longest hold {longest:.0f} ms (window/park + tick + one handle + margin) exceeds the "
            f"consumer ack_wait {ack_wait_ms:.0f} ms"
        )
