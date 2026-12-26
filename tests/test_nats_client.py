"""The shared NATS connection helper (K9a): fail fast at start, then reconnect forever, with a
bounded publish buffer while disconnected. No server: ``nats.connect`` is replaced."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from seesaw.capture import app as capture_app
from seesaw.gate import app as gate_app
from seesaw.log import EventRegistry
from seesaw.nats import client as nats_client
from seesaw.nats.accounts import CAPTURE
from seesaw.nats.client import DEFAULT_PENDING_BYTES, MAX_PENDING_BYTES, ConnectionEvents, connect
from seesaw.nats.health import CoreHealth
from seesaw.nats.topology import HEALTH_CAPTURE

_REG = EventRegistry()
EVENTS = ConnectionEvents(
    error=_REG.define(9001, "t_nats_error", logging.WARNING, "{error}, {repeats} not logged"),
    disconnected=_REG.define(9002, "t_disconnected", logging.WARNING, "NATS disconnected"),
    reconnected=_REG.define(
        9003, "t_reconnected", logging.INFO, "back after {outage_s} s, {attempts} failed attempts"
    ),
)
LOG = logging.getLogger("seesaw.test.nats_client")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _FakeClient:
    def __init__(self, kwargs: dict[str, Any]) -> None:
        self.kwargs = kwargs
        self.options = {"max_reconnect_attempts": kwargs["max_reconnect_attempts"]}
        self.published: list[tuple[str, bytes]] = []

    async def publish(self, subject: str, data: bytes) -> None:
        self.published.append((subject, data))


@pytest.fixture
def fake_connect(monkeypatch: pytest.MonkeyPatch) -> list[_FakeClient]:
    made: list[_FakeClient] = []

    async def _connect(url: str, **kwargs: Any) -> _FakeClient:
        made.append(_FakeClient({"url": url, **kwargs}))
        return made[-1]

    monkeypatch.setattr(nats_client.nats, "connect", _connect)
    return made


def _connect(**kw: Any) -> Any:
    args: dict[str, Any] = {
        "user": CAPTURE,
        "password": "pw",
        "name": "seesaw-capture",
        "connect_timeout": 3.0,
        "events": EVENTS,
        "logger": LOG,
    }
    args.update(kw)
    return asyncio.run(connect("nats://127.0.0.1:1", **args))


def test_connects_as_the_user_then_reconnects_forever(fake_connect: list[_FakeClient]) -> None:
    nc = _connect(initial_attempts=3)
    kw = fake_connect[0].kwargs
    assert kw["user"] == CAPTURE.name
    assert kw["inbox_prefix"] == CAPTURE.inbox_prefix
    assert kw["name"] == "seesaw-capture"
    assert kw["connect_timeout"] == 3.0
    assert kw["max_reconnect_attempts"] == 3  # fail fast at start
    assert nc.options["max_reconnect_attempts"] == -1  # then forever


def test_pending_size_defaults_to_nats_py_default_and_is_passed(
    fake_connect: list[_FakeClient],
) -> None:
    _connect()
    assert fake_connect[0].kwargs["pending_size"] == DEFAULT_PENDING_BYTES == 2 * 1024 * 1024
    _connect(pending_size=4096)
    assert fake_connect[1].kwargs["pending_size"] == 4096


@pytest.mark.parametrize("size", [0, -1, MAX_PENDING_BYTES + 1, True])
def test_pending_size_must_be_bounded(fake_connect: list[_FakeClient], size: int) -> None:
    """nats-py treats ``pending_size <= 0`` as no limit at all: never allowed."""
    with pytest.raises(ValueError, match="pending_size"):
        _connect(pending_size=size)
    assert fake_connect == []


def test_callbacks_log_the_given_events(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    _connect(clock=_Clock())
    kw = fake_connect[0].kwargs
    with caplog.at_level(logging.INFO, logger=LOG.name):
        asyncio.run(kw["error_cb"](TimeoutError("secret-ish detail")))
        asyncio.run(kw["disconnected_cb"]())
        asyncio.run(kw["reconnected_cb"]())
    events = [(r.event, r.fields) for r in caplog.records]  # type: ignore[attr-defined]
    assert events == [
        ("t_nats_error", {"error": "TimeoutError", "repeats": 0}),
        ("t_disconnected", {}),
        ("t_reconnected", {"outage_s": 0.0, "attempts": 0}),
    ]
    assert "secret-ish" not in caplog.text


def test_core_health_publishes_to_its_subject(fake_connect: list[_FakeClient]) -> None:
    nc = _connect()
    asyncio.run(CoreHealth(nc, HEALTH_CAPTURE).publish(b"{}"))
    assert nc.published == [(HEALTH_CAPTURE, b"{}")]


def test_on_reconnected_is_called_once_after_the_log_line(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    """K9a slice C: capture re-runs its flush on reconnect (events kept across an outage)."""
    calls: list[int] = []

    def hook() -> None:
        calls.append(len(caplog.records))

    _connect(on_reconnected=hook)
    kw = fake_connect[0].kwargs
    with caplog.at_level(logging.INFO, logger=LOG.name):
        asyncio.run(kw["disconnected_cb"]())
        assert calls == []
        asyncio.run(kw["reconnected_cb"]())
    assert calls == [2]  # once, after the reconnected line


def test_a_raising_on_reconnected_hook_is_logged_not_raised(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    def hook() -> None:
        raise RuntimeError("detail that must not be logged")

    _connect(on_reconnected=hook)
    with caplog.at_level(logging.INFO, logger=LOG.name):
        asyncio.run(fake_connect[0].kwargs["reconnected_cb"]())
    events = [(r.event, r.fields) for r in caplog.records]  # type: ignore[attr-defined]
    assert events == [
        ("t_reconnected", {"outage_s": 0.0, "attempts": 0}),
        ("t_nats_error", {"error": "RuntimeError", "repeats": 0}),
    ]
    assert "detail that must not" not in caplog.text


# --- outages (issue #59) ---------------------------------------------------------------------


def _outage(
    kw: dict[str, Any], clock: _Clock, attempts: int, every_s: float = 2.0, error: Any = OSError
) -> None:
    """What nats-py does while the server is down: one disconnect, one error per attempt."""

    async def run() -> None:
        await kw["disconnected_cb"]()
        for _ in range(attempts):
            clock.now += every_s
            await kw["error_cb"](error())

    asyncio.run(run())


def _logged(caplog: pytest.LogCaptureFixture) -> list[tuple[str, dict[str, Any]]]:
    return [(r.event, r.fields) for r in caplog.records]  # type: ignore[attr-defined]


def test_an_outage_logs_each_error_once_a_minute_and_a_summary(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    clock = _Clock()
    seen: list[Exception] = []
    _connect(clock=clock, on_error=seen.append)
    kw = fake_connect[0].kwargs
    with caplog.at_level(logging.INFO, logger=LOG.name):
        _outage(kw, clock, attempts=33)  # 66 s: attempts at 2, 4, ... 66 s
        asyncio.run(kw["reconnected_cb"]())
    assert _logged(caplog) == [
        ("t_disconnected", {}),
        ("t_nats_error", {"error": "OSError", "repeats": 0}),  # at 2 s
        ("t_nats_error", {"error": "OSError", "repeats": 29}),  # at 62 s
        ("t_reconnected", {"outage_s": 66.0, "attempts": 33}),
    ]
    assert len(seen) == 33  # the caller still sees every error


def test_a_different_error_is_logged_at_once(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    clock = _Clock()
    _connect(clock=clock)
    kw = fake_connect[0].kwargs
    with caplog.at_level(logging.INFO, logger=LOG.name):
        for exc in (OSError(), TimeoutError(), OSError(), TimeoutError()):
            asyncio.run(kw["error_cb"](exc))
    assert _logged(caplog) == [
        ("t_nats_error", {"error": "OSError", "repeats": 0}),
        ("t_nats_error", {"error": "TimeoutError", "repeats": 0}),
    ]


def test_the_next_outage_starts_afresh(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    """Its first error is logged, however soon it comes, and it counts from zero."""
    clock = _Clock()
    _connect(clock=clock)
    kw = fake_connect[0].kwargs
    _outage(kw, clock, attempts=3)
    asyncio.run(kw["reconnected_cb"]())
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=LOG.name):
        _outage(kw, clock, attempts=2)
        asyncio.run(kw["reconnected_cb"]())
    assert _logged(caplog) == [
        ("t_disconnected", {}),
        ("t_nats_error", {"error": "OSError", "repeats": 0}),
        ("t_reconnected", {"outage_s": 4.0, "attempts": 2}),
    ]


def test_repeated_disconnects_are_one_outage(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    """A server that accepts and drops the connection disconnects again before a reconnect."""
    clock = _Clock()
    _connect(clock=clock)
    kw = fake_connect[0].kwargs
    with caplog.at_level(logging.INFO, logger=LOG.name):
        _outage(kw, clock, attempts=1)
        _outage(kw, clock, attempts=1)
        asyncio.run(kw["reconnected_cb"]())
    assert [e for e, _ in _logged(caplog)] == ["t_disconnected", "t_nats_error", "t_reconnected"]
    assert _logged(caplog)[-1][1] == {"outage_s": 4.0, "attempts": 2}


def test_a_failing_hook_is_logged_every_time(
    fake_connect: list[_FakeClient], caplog: pytest.LogCaptureFixture
) -> None:
    """It is our bug, not the outage: an ``OSError`` from it is never taken for a repeat."""

    def hook() -> None:
        raise OSError

    clock = _Clock()
    _connect(clock=clock, on_reconnected=hook)
    kw = fake_connect[0].kwargs
    with caplog.at_level(logging.INFO, logger=LOG.name):
        for _ in range(2):
            _outage(kw, clock, attempts=1)
            asyncio.run(kw["reconnected_cb"]())
    assert [e for e, _ in _logged(caplog)].count("t_nats_error") == 4


class _DeadNc:
    """A connection whose flush fails, as at a stop during an outage."""

    closed = False

    async def flush(self) -> None:
        raise OSError

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("close", "name"),
    [(capture_app._close, "capture_nats_error"), (gate_app.close, "gate_nats_error")],
)
def test_a_stop_during_an_outage_logs_the_flush_error_and_closes(
    close: Any, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    nc = _DeadNc()
    asyncio.run(close(nc))
    assert _logged(caplog) == [(name, {"error": "OSError", "repeats": 0})]
    assert nc.closed
