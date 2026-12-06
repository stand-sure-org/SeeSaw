"""Gate configuration: environment only (LaunchAgent + ``fnox exec``), validated at start."""

from __future__ import annotations

import secrets
from dataclasses import replace

import pytest

from seesaw.gate.config import ConfigError, GateConfig, check_timing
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
    ],
)
def test_invalid_values_name_the_variable(var: str, value: str):
    with pytest.raises(ConfigError, match=var):
        GateConfig.from_env(_env(**{var: value}))


def test_default_timing_fits_inside_ack_wait():
    check_timing(GateConfig.from_env(_env()).tick_interval_s, TOPOLOGY, ModelConfig())


def test_hold_longer_than_ack_wait_is_refused():
    """Bucket window + park wait + one tick must stay inside ack_wait, or held events are
    redelivered while still held (DESIGN 8 ``held_redelivered``)."""
    cfg = GateConfig.from_env(_env())
    slow = replace(TOPOLOGY, gate=replace(TOPOLOGY.gate, ack_wait_s=6.0))
    with pytest.raises(ConfigError, match="ack_wait"):
        check_timing(cfg.tick_interval_s, slow, ModelConfig())
