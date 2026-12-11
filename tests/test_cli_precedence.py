"""Issue #48: ``seesaw provision`` resolves its URL as every command does: ``--url``, then
``SEESAW_NATS_URL``, then the default; a bad value is refused, named, before any contact."""

from __future__ import annotations

import pytest

from seesaw import cli


@pytest.fixture
def provisioned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []

    async def fake(url: str) -> int:
        urls.append(url)
        return 0

    monkeypatch.setattr(cli, "_provision", fake)
    monkeypatch.delenv("SEESAW_NATS_URL", raising=False)
    return urls


def test_provision_uses_the_default_with_no_layer_set(provisioned: list[str]) -> None:
    assert cli.main(["provision"]) == 0
    assert provisioned == ["nats://127.0.0.1:4222"]


def test_provision_takes_the_environment_then_the_argument(
    provisioned: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEESAW_NATS_URL", "nats://127.0.0.1:4555")
    assert cli.main(["provision"]) == 0
    assert cli.main(["provision", "--url", "nats://127.0.0.1:4666"]) == 0
    assert provisioned == ["nats://127.0.0.1:4555", "nats://127.0.0.1:4666"]


@pytest.mark.parametrize(
    ("argv", "env", "layer"),
    [
        (["provision", "--url", "nats://10.9.8.7:4222"], None, "--url"),
        (["provision"], "nats://10.9.8.7:4222", "SEESAW_NATS_URL"),
    ],
)
def test_provision_refuses_a_bad_url_naming_its_layer(
    provisioned: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    env: str | None,
    layer: str,
) -> None:
    if env is not None:
        monkeypatch.setenv("SEESAW_NATS_URL", env)
    assert cli.main(argv) == cli.EXIT_CONFIG
    assert provisioned == []
    err = capsys.readouterr().err
    assert err.startswith(f"seesaw provision: {layer} ")
    assert "10.9.8.7" not in err
