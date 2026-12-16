"""``seesaw provision`` end to end: password from the environment only, report per item."""

from __future__ import annotations

import pytest
from harness import Server

from seesaw.cli import main
from seesaw.nats.accounts import GATE


def test_provision_twice(server: Server, monkeypatch, capsys):
    monkeypatch.setenv(GATE.auth_env, server.passwords[GATE.name])
    assert main(["provision", "--url", server.url]) == 0
    first = capsys.readouterr().out.splitlines()
    assert len(first) == 7
    assert all(line.startswith("created") for line in first)
    assert any("schaumbett" in line for line in first)
    assert main(["provision", "--url", server.url]) == 0
    assert all(line.startswith("unchanged") for line in capsys.readouterr().out.splitlines())


def test_provision_without_password_exits_2(monkeypatch, capsys):
    monkeypatch.delenv(GATE.auth_env, raising=False)
    assert main(["provision"]) == 2
    assert GATE.auth_env in capsys.readouterr().err


def test_account_config_has_no_secret(capsys):
    assert main(["account-config"]) == 0
    out = capsys.readouterr().out
    assert "<bcrypt hash of SEESAW_NATS_CONSUMER_PASSWORD>" in out
    assert "<bcrypt hash of SEESAW_NATS_SCHAUMBETT_PASSWORD>" in out
    assert out.count("user:") == 4


@pytest.mark.parametrize("argv", [[], ["nope"]])
def test_bad_usage(argv):
    with pytest.raises(SystemExit):
        main(argv)
