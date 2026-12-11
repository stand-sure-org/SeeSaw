"""``seesaw capture`` (K9a): config first, exit 2 on ``ConfigError`` before anything starts;
then ``run_capture``, whose start-up errors exit 1 naming only the cause's type. No AX and no
live NATS here: ``run_capture`` is replaced by a fake, except where the real one must fail
before the live capture (a corrupt rule file, a closed loopback port)."""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

import nats.errors
import pytest

from seesaw import cli, fnox
from seesaw.capture import app as capture_app
from seesaw.capture.app import CaptureDeps
from seesaw.capture.config import PASSWORD_ENV, CaptureSettings
from seesaw.privacy.rules import RulesError

SENTINEL = "s3ntinel" + secrets.token_hex(8)
PASSWORD = "pw-" + secrets.token_hex(4)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if key.startswith("SEESAW_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv(PASSWORD_ENV, PASSWORD)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never the owner's real capture.toml
    monkeypatch.setattr(fnox, "DEFAULT_FNOX", str(tmp_path / "no-fnox"))  # never the real fnox


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[CaptureSettings, CaptureDeps]]:
    seen: list[tuple[CaptureSettings, CaptureDeps]] = []

    def fake(config: CaptureSettings, deps: CaptureDeps) -> int:
        seen.append((config, deps))
        return 0

    monkeypatch.setattr(capture_app, "run_capture", fake)
    return seen


def config_file(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / "capture.toml"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def run(*argv: str) -> int:
    return cli.main(["capture", *argv])


def test_valid_config_reaches_run_capture(
    tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    path = config_file(tmp_path, '[denylist]\nextra = ["com.example.Diary"]\n')
    assert run("--config", str(path), "--url", "nats://127.0.0.1:5999") == 0
    ((config, deps),) = calls
    assert config.denylist_extra == ("com.example.Diary",)
    assert config.nats.password == PASSWORD
    assert config.nats.url == "nats://127.0.0.1:5999"
    assert deps.config_path == path
    assert PASSWORD not in capsys.readouterr().err


def test_default_config_path_is_application_support(tmp_path: Path, calls: list[Any]) -> None:
    assert run() == 0
    ((config, deps),) = calls
    assert deps.config_path == tmp_path / "home/Library/Application Support/SeeSaw/capture.toml"
    assert config == CaptureSettings(nats=config.nats)  # missing file: defaults


@pytest.mark.parametrize(
    "text",
    [
        f'[limits]\nsurprise = "{SENTINEL}"\n',
        f'[nats]\nurl = "nats://u:{SENTINEL}@127.0.0.1"\n',
        f"[crops]\nenabled = {SENTINEL}\n",
        f'[adapters.overrides]\n"com.google.Chrome" = "{SENTINEL}"\n',
    ],
)
def test_bad_config_exits_2_before_anything_starts(
    tmp_path: Path, calls: list[Any], capsys: pytest.CaptureFixture[str], text: str
) -> None:
    assert run("--config", str(config_file(tmp_path, text))) == 2
    assert calls == []
    err = capsys.readouterr().err
    assert err.startswith("seesaw capture: ")
    assert SENTINEL not in err


def test_group_readable_config_exits_2(tmp_path: Path, calls: list[Any]) -> None:
    assert run("--config", str(config_file(tmp_path, "", mode=0o644))) == 2
    assert calls == []


def fake_fnox(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-fnox"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o700)
    return path


def test_without_a_password_in_the_environment_fnox_get_supplies_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    calls: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Owner decision 1: the LaunchAgent runs the bundle itself (no ``fnox exec``)."""
    monkeypatch.delenv(PASSWORD_ENV)
    fnox_path = fake_fnox(tmp_path, f'[ "$2" = {PASSWORD_ENV} ] && printf "%s\\n" {SENTINEL}')
    path = config_file(tmp_path, f'[secrets]\nfnox = "{fnox_path}"\n')
    assert run("--config", str(path)) == 0
    ((config, _),) = calls
    assert config.nats.password == SENTINEL
    assert SENTINEL not in capsys.readouterr().err


def test_the_default_fnox_path_is_used_without_a_secrets_section(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: list[Any]
) -> None:
    monkeypatch.delenv(PASSWORD_ENV)
    monkeypatch.setattr(fnox, "DEFAULT_FNOX", str(fake_fnox(tmp_path, f"printf {SENTINEL}")))
    assert run() == 0
    assert calls[0][0].nats.password == SENTINEL


@pytest.mark.parametrize(
    ("body", "cause"),
    [
        (None, "FileNotFoundError"),
        (f"printf {SENTINEL}; echo {SENTINEL} >&2; exit 1", "FnoxFailed"),
        (f"printf {SENTINEL}; exec sleep 30", "TimeoutExpired"),
    ],
)
def test_password_unavailable_exits_3_naming_the_cause_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    calls: list[Any],
    capsys: pytest.CaptureFixture[str],
    body: str | None,
    cause: str,
) -> None:
    monkeypatch.delenv(PASSWORD_ENV)
    monkeypatch.setattr(fnox, "FETCH_TIMEOUT_S", 0.3)
    if body is not None:
        monkeypatch.setattr(fnox, "DEFAULT_FNOX", str(fake_fnox(tmp_path, body)))
    assert run() == 3
    assert calls == []
    err = capsys.readouterr().err
    assert err == f"seesaw capture: password unavailable ({cause})\n"
    assert SENTINEL not in err


def test_bad_url_argument_exits_2(calls: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    assert run("--url", f"http://{SENTINEL}") == 2
    assert calls == []
    assert SENTINEL not in capsys.readouterr().err


def test_run_capture_exit_code_is_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_app, "run_capture", lambda config, deps: 1)
    assert run() == 1


@pytest.mark.parametrize(
    "exc",
    [
        RulesError(f"rule {SENTINEL}: regex did not compile"),
        ConnectionRefusedError(f"connect to {SENTINEL} refused"),
        nats.errors.NoServersError(),
        RuntimeError(SENTINEL),
    ],
)
def test_a_start_up_error_exits_1_with_its_type_name_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], exc: Exception
) -> None:
    def boom(config: object, deps: object) -> int:
        raise exc

    monkeypatch.setattr(capture_app, "run_capture", boom)
    assert run() == 1
    err = capsys.readouterr().err
    assert err == f"seesaw capture: cannot start ({type(exc).__name__})\n"
    assert SENTINEL not in err


def test_a_corrupt_rule_file_exits_1_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real ``run_capture``: the scrubber rules load before any connection (step a)."""
    import seesaw.privacy.rules as rules

    connects: list[object] = []

    async def connect(*args: object, **kwargs: object) -> object:
        connects.append(args)
        raise AssertionError("must not connect")

    monkeypatch.setattr(rules, "vendored_toml", lambda: "[[rules]\nnot toml")
    monkeypatch.setattr(capture_app, "nats_connect", connect)
    assert run() == 1
    assert capsys.readouterr().err == "seesaw capture: cannot start (RulesError)\n"
    assert connects == []


def test_an_unreachable_server_exits_1_with_the_type_name_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real ``run_capture`` and connect, against a closed loopback port."""
    assert run("--url", "nats://127.0.0.1:1") == 1
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if not ln.startswith("{")]  # JSON log lines
    assert lines == ["seesaw capture: cannot start (NoServersError)"]
    assert PASSWORD not in err


def test_the_cli_logs_structured_json_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake(config: CaptureSettings, deps: CaptureDeps) -> int:
        capture_app.STOPPED(capture_app.log, code=0)
        return 0

    monkeypatch.setattr(capture_app, "run_capture", fake)
    assert run() == 0
    (line,) = [ln for ln in capsys.readouterr().err.splitlines() if "capture_stopped" in ln]
    assert json.loads(line)["event"] == "capture_stopped"


def test_wait_for_nats_reaches_run_capture(calls: list[Any]) -> None:
    assert run() == 0
    assert calls[-1][1].wait_for_nats is False
    assert run("--wait-for-nats") == 0
    assert calls[-1][1].wait_for_nats is True


def test_the_app_bundle_entry_runs_capture_waiting_for_nats() -> None:
    """``packaging/capture``'s shim: fixed arguments, the bundle's only entry point."""
    import importlib.util

    root = Path(__file__).resolve().parents[2]
    init = root / "packaging" / "capture" / "src" / "capture" / "__init__.py"
    spec = importlib.util.spec_from_file_location("capture_shim", init)
    assert spec is not None
    assert spec.loader is not None
    shim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shim)
    assert shim.ARGV == ("capture", "--wait-for-nats")
    main = (init.parent / "__main__.py").read_text()
    assert "main(list(ARGV))" in main


def test_seesaw_log_file_sends_the_json_lines_to_a_rotated_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The LaunchAgents set SEESAW_LOG_FILE: launchd never rotates StandardErrorPath."""

    def fake(config: CaptureSettings, deps: CaptureDeps) -> int:
        capture_app.STOPPED(capture_app.log, code=0)
        return 0

    log_file = tmp_path / "capture.log"
    monkeypatch.setenv("SEESAW_LOG_FILE", str(log_file))
    monkeypatch.setattr(capture_app, "run_capture", fake)
    assert run() == 0
    assert "capture_stopped" not in capsys.readouterr().err
    (line,) = [ln for ln in log_file.read_text().splitlines() if "capture_stopped" in ln]
    assert json.loads(line)["event"] == "capture_stopped"


def test_init_config_creates_once_and_never_overwrites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "home/Library/Application Support/SeeSaw/capture.toml"
    assert cli.main(["init-config"]) == 0
    assert path.stat().st_mode & 0o777 == 0o600
    assert capsys.readouterr().out == f"created {path}\n"
    path.write_text("[crops]\nenabled = true\n")
    assert cli.main(["init-config"]) == 0
    assert capsys.readouterr().out == f"exists  {path}\n"
    assert "enabled = true" in path.read_text()


# --- the log level: --log-level, then SEESAW_LOG_LEVEL, then [log] level, then INFO -------


@pytest.fixture
def levels(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []

    def fake(config: CaptureSettings, deps: CaptureDeps) -> int:
        seen.append(logging.getLogger("seesaw").level)
        return 0

    monkeypatch.setattr(capture_app, "run_capture", fake)
    return seen


def test_capture_logs_at_info_by_default(levels: list[int]) -> None:
    assert run() == 0
    assert levels == [logging.INFO]


def test_the_config_file_sets_the_level(tmp_path: Path, levels: list[int]) -> None:
    path = config_file(tmp_path, '[log]\nlevel = "debug"\n')
    assert run("--config", str(path)) == 0
    assert levels == [logging.DEBUG]


def test_the_environment_wins_over_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, levels: list[int]
) -> None:
    monkeypatch.setenv("SEESAW_LOG_LEVEL", "warning")
    path = config_file(tmp_path, '[log]\nlevel = "debug"\n')
    assert run("--config", str(path)) == 0
    assert levels == [logging.WARNING]


def test_the_argument_wins_over_the_environment(
    monkeypatch: pytest.MonkeyPatch, levels: list[int]
) -> None:
    monkeypatch.setenv("SEESAW_LOG_LEVEL", "warning")
    assert run("--log-level", "debug") == 0
    assert levels == [logging.DEBUG]


@pytest.mark.parametrize("where", ["arg", "env"])
def test_a_bad_level_exits_2_before_anything_starts(
    where: str,
    monkeypatch: pytest.MonkeyPatch,
    calls: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    if where == "env":
        monkeypatch.setenv("SEESAW_LOG_LEVEL", "loud")
        assert run() == 2
    else:
        assert run("--log-level", "loud") == 2
    assert calls == []
    assert "debug, info, warning, error" in capsys.readouterr().err
