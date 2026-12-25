"""Gate configuration: environment only (LaunchAgent + ``fnox exec``), validated at start."""

from __future__ import annotations

import secrets
from dataclasses import replace

import pytest

from seesaw.gate.app import serve
from seesaw.gate.config import (
    HANDLE_BLOCKING_CALLS,
    HOLD_MARGIN_MS,
    ConfigError,
    GateConfig,
    check_timing,
)
from seesaw.gate.model import ModelConfig
from seesaw.nats.topology import TOPOLOGY


def _env(**extra: str) -> dict[str, str]:
    return {"SEESAW_NATS_GATE_PASSWORD": secrets.token_urlsafe(12), **extra}


def test_defaults():
    env = _env()
    cfg = GateConfig.from_env(env)
    assert cfg.url == "nats://127.0.0.1:4222"
    assert cfg.password == env["SEESAW_NATS_GATE_PASSWORD"]
    assert cfg.tick_interval_s == 0.25
    assert cfg.heartbeat_interval_s == 30.0
    assert cfg.fetch_batch == 16
    assert cfg.shutdown_timeout_s == 10.0
    assert cfg.request_timeout_s == 5.0


def test_overrides_and_url_precedence():
    env = _env(
        SEESAW_NATS_URL="nats://127.0.0.1:5999",
        SEESAW_GATE_TICK_S="0.1",
        SEESAW_GATE_HEARTBEAT_S="2.5",
        SEESAW_GATE_FETCH_BATCH="8",
        SEESAW_GATE_SHUTDOWN_S="4",
        SEESAW_GATE_REQUEST_TIMEOUT_S="1.5",
    )
    cfg = GateConfig.from_env(env)
    assert (cfg.url, cfg.tick_interval_s, cfg.heartbeat_interval_s) == (
        "nats://127.0.0.1:5999",
        0.1,
        2.5,
    )
    assert (cfg.fetch_batch, cfg.shutdown_timeout_s, cfg.request_timeout_s) == (8, 4.0, 1.5)
    assert GateConfig.from_env(env, url="nats://127.0.0.1:6000").url == "nats://127.0.0.1:6000"


def test_missing_password_names_the_variable():
    with pytest.raises(ConfigError, match="SEESAW_NATS_GATE_PASSWORD"):
        GateConfig.from_env({})
    with pytest.raises(ConfigError, match="SEESAW_NATS_GATE_PASSWORD"):
        GateConfig.from_env({"SEESAW_NATS_GATE_PASSWORD": ""})


def test_password_never_in_repr_or_errors():
    env = _env(SEESAW_GATE_TICK_S="soon")
    with pytest.raises(ConfigError) as err:
        GateConfig.from_env(env)
    assert env["SEESAW_NATS_GATE_PASSWORD"] not in str(err.value)
    cfg = GateConfig.from_env(_env())
    assert cfg.password not in repr(cfg)


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("SEESAW_GATE_TICK_S", "soon"),
        ("SEESAW_GATE_TICK_S", "0"),
        ("SEESAW_GATE_TICK_S", "2"),
        ("SEESAW_GATE_TICK_S", "nan"),
        ("SEESAW_GATE_HEARTBEAT_S", "-1"),
        ("SEESAW_GATE_FETCH_BATCH", "0"),
        ("SEESAW_GATE_FETCH_BATCH", "65"),  # above max_ack_pending: a fetch could never fill
        ("SEESAW_GATE_FETCH_BATCH", "1.5"),
        ("SEESAW_GATE_SHUTDOWN_S", "0"),
        ("SEESAW_GATE_SHUTDOWN_S", "16"),  # must stay under the LaunchAgent ExitTimeOut
        ("SEESAW_GATE_REQUEST_TIMEOUT_S", "0"),
        ("SEESAW_GATE_REQUEST_TIMEOUT_S", "6"),  # over the cap: ack_wait could not hold
    ],
)
def test_invalid_values_name_the_variable(var: str, value: str):
    with pytest.raises(ConfigError, match=var):
        GateConfig.from_env(_env(**{var: value}))


def test_default_timing_fits_inside_ack_wait():
    cfg = GateConfig.from_env(_env())
    check_timing(cfg.tick_interval_s, cfg.request_timeout_s, TOPOLOGY, ModelConfig())


def test_blocking_calls_of_one_handle_count_against_ack_wait():
    """The tick can slip by one handle, which blocks on up to HANDLE_BLOCKING_CALLS requests
    (KV get, KV create, memo publish, ack) of ``request_timeout_s`` each (review round 1)."""
    with pytest.raises(ConfigError, match="ack_wait"):
        check_timing(0.25, 30.0, TOPOLOGY, ModelConfig())
    longest = max(5000, 6000) + 250 + HANDLE_BLOCKING_CALLS * 5000 + HOLD_MARGIN_MS
    assert longest <= TOPOLOGY.gate.ack_wait_s * 1000  # the 5 s cap still fits the defaults


def test_hold_longer_than_ack_wait_is_refused():
    """Bucket window + park wait + one tick must stay inside ack_wait, or held events are
    redelivered while still held (DESIGN 8 ``held_redelivered``)."""
    cfg = GateConfig.from_env(_env())
    slow = replace(TOPOLOGY, gate=replace(TOPOLOGY.gate, ack_wait_s=6.0))
    with pytest.raises(ConfigError, match="ack_wait"):
        check_timing(cfg.tick_interval_s, cfg.request_timeout_s, slow, ModelConfig())


# --- issue #48: one URL rule and order for every command -------------------------------------


def test_the_gate_checks_the_url_from_the_environment_and_names_it() -> None:
    env = {"SEESAW_NATS_GATE_PASSWORD": "pw", "SEESAW_NATS_URL": "nats://10.9.8.7:4222"}
    with pytest.raises(ConfigError, match=r"^SEESAW_NATS_URL"):
        GateConfig.from_env(env)
    assert GateConfig.from_env(env, url="nats://127.0.0.1:6000").url == "nats://127.0.0.1:6000"


def test_a_bad_gate_url_argument_names_the_argument() -> None:
    with pytest.raises(ConfigError, match=r"^--url"):
        GateConfig.from_env({"SEESAW_NATS_GATE_PASSWORD": "pw"}, url="http://example.com")


# --- second opinion (julia-eval DESIGN 9.2) --------------------------------------------------

MODE = "SEESAW_GATE_SECOND_OPINION"
SECOND_URL = "SEESAW_GATE_SECOND_OPINION_URL"
SECOND_TIMEOUT = "SEESAW_GATE_SECOND_OPINION_TIMEOUT_MS"


@pytest.mark.parametrize("extra", [{}, {MODE: ""}, {MODE: "off"}], ids=["unset", "empty", "off"])
def test_second_opinion_is_off_unless_set(extra: dict[str, str]) -> None:
    assert GateConfig.from_env(_env(**extra)).second_opinion is None


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_second_opinion_defaults(mode: str) -> None:
    second = GateConfig.from_env(_env(**{MODE: mode})).second_opinion
    assert second is not None
    assert (second.mode, second.url, second.timeout_ms) == (mode, "http://127.0.0.1:8731", 1500)


def test_second_opinion_overrides() -> None:
    env = _env(**{MODE: "on", SECOND_URL: "http://localhost:9000", SECOND_TIMEOUT: "75"})
    second = GateConfig.from_env(env).second_opinion
    assert second is not None
    assert (second.url, second.timeout_ms) == ("http://localhost:9000", 75)


@pytest.mark.parametrize(
    ("var", "value"),
    [
        (MODE, "bogus"),
        (MODE, "ON"),
        (SECOND_URL, "http://10.0.0.1:8731"),
        (SECOND_URL, "http://127.0.0.1.example.com"),
        (SECOND_URL, "file:///etc/passwd"),
        (SECOND_URL, "http://127.0.0.1:notaport"),
        (SECOND_TIMEOUT, "0"),
        (SECOND_TIMEOUT, "2501"),
        (SECOND_TIMEOUT, "fast"),
    ],
)
def test_bad_second_opinion_values_name_the_variable(var: str, value: str) -> None:
    with pytest.raises(ConfigError, match=rf"^{var}\b"):
        GateConfig.from_env(_env(**{MODE: "shadow", var: value}))


def test_only_on_makes_the_gate_wait_for_the_model() -> None:
    def wait_ms(mode: str) -> int:
        second = GateConfig.from_env(_env(**{MODE: mode, SECOND_TIMEOUT: "75"})).second_opinion
        assert second is not None
        return second.decide_wait_ms

    # In on, the budget: a burst can put several waits before one tick, whatever one wait is.
    assert (wait_ms("shadow"), wait_ms("on")) == (0, 2500)


def test_the_wait_for_the_model_counts_against_ack_wait() -> None:
    """It blocks inside ``handle``, so it can delay the tick that releases a held event."""
    window = 30_000 - 250 - HANDLE_BLOCKING_CALLS * 5000 - HOLD_MARGIN_MS - 200  # longest: 29.8 s
    model = ModelConfig(window_ms=window)
    assert TOPOLOGY.gate.ack_wait_s == 30
    check_timing(0.25, 5.0, TOPOLOGY, model)
    check_timing(0.25, 5.0, TOPOLOGY, model, decide_wait_ms=200)
    with pytest.raises(ConfigError, match="ack_wait"):
        check_timing(0.25, 5.0, TOPOLOGY, model, decide_wait_ms=201)


def test_on_with_every_default_fits_inside_ack_wait() -> None:
    second = GateConfig.from_env(_env(**{MODE: "on"})).second_opinion
    assert second is not None
    check_timing(0.25, 5.0, TOPOLOGY, ModelConfig(), decide_wait_ms=second.decide_wait_ms)


async def test_serve_checks_the_timing_with_the_wait_before_connecting() -> None:
    window = 30_000 - 250 - HANDLE_BLOCKING_CALLS * 5000 - HOLD_MARGIN_MS - 200
    env = _env(**{MODE: "on", SECOND_TIMEOUT: "500", "SEESAW_NATS_URL": "nats://127.0.0.1:1"})
    with pytest.raises(ConfigError, match="ack_wait"):
        await serve(
            GateConfig.from_env(env),
            model_config=ModelConfig(window_ms=window),
            install_signals=False,
        )


def test_off_ignores_the_other_second_opinion_settings() -> None:
    """``off`` must always work, whatever else is set."""
    env = _env(**{MODE: "off", SECOND_URL: "nonsense", SECOND_TIMEOUT: "nonsense"})
    assert GateConfig.from_env(env).second_opinion is None


def test_a_password_in_the_second_opinion_url_is_not_echoed() -> None:
    secret = secrets.token_urlsafe(12)
    with pytest.raises(ConfigError) as err:
        GateConfig.from_env(_env(**{MODE: "on", SECOND_URL: f"http://u:{secret}@10.0.0.1"}))
    assert secret not in str(err.value)
