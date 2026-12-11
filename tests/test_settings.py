"""Issue #48: arguments win, then the environment, then the config file, for every setting.

``resolve_nats_url`` is the one URL resolver every command uses, in the shape of
``seesaw.log.resolve_level``: only the winning layer is checked, an error names that layer,
and no value is ever echoed.
"""

from __future__ import annotations

import pytest

from seesaw.settings import (
    DEFAULT_NATS_URL,
    NATS_URL_ENV,
    ConfigError,
    resolve_nats_url,
)

ARG = "nats://127.0.0.1:1111"
ENV = "nats://127.0.0.1:2222"
FILE = "nats://127.0.0.1:3333"


def test_the_argument_wins_over_the_environment_and_the_file() -> None:
    assert resolve_nats_url(ARG, {NATS_URL_ENV: ENV}, FILE) == ARG


def test_the_environment_wins_over_the_file() -> None:
    assert resolve_nats_url(None, {NATS_URL_ENV: ENV}, FILE) == ENV


def test_the_file_wins_over_the_default() -> None:
    assert resolve_nats_url(None, {}, FILE) == FILE


def test_with_no_layer_set_the_default_applies() -> None:
    assert resolve_nats_url(None, {}, None) == DEFAULT_NATS_URL


def test_an_empty_environment_value_counts_as_unset() -> None:
    assert resolve_nats_url(None, {NATS_URL_ENV: ""}, FILE) == FILE


def test_only_the_winning_layer_is_checked() -> None:
    assert resolve_nats_url(ARG, {NATS_URL_ENV: "http://example.com"}, None) == ARG


@pytest.mark.parametrize(
    ("arg", "env", "layer"),
    [
        ("nats://10.1.2.3:4222", {}, "--url"),
        (None, {NATS_URL_ENV: "nats://10.1.2.3:4222"}, NATS_URL_ENV),
    ],
)
def test_a_bad_value_names_its_layer_and_is_never_echoed(
    arg: str | None, env: dict[str, str], layer: str
) -> None:
    with pytest.raises(ConfigError) as info:
        resolve_nats_url(arg, env, FILE)
    assert str(info.value).startswith(layer)
    assert "10.1.2.3" not in str(info.value)
