"""``seesaw capture`` (K9a skeleton): config first, exit 2 on ``ConfigError`` before anything
starts; then ``run_capture``. No AX and no NATS here: ``run_capture`` is replaced by a fake,
except where the test proves the skeleton itself refuses to run."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

import pytest

from seesaw import cli
from seesaw.capture import app as capture_app
from seesaw.capture.app import CaptureDeps
from seesaw.capture.config import PASSWORD_ENV, CaptureSettings

SENTINEL = "s3ntinel" + secrets.token_hex(8)
PASSWORD = "pw-" + secrets.token_hex(4)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if key.startswith("SEESAW_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv(PASSWORD_ENV, PASSWORD)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never the owner's real capture.toml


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


def test_missing_password_exits_2(
    monkeypatch: pytest.MonkeyPatch, calls: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(PASSWORD_ENV)
    assert run() == 2
    assert calls == []
    assert PASSWORD_ENV in capsys.readouterr().err


def test_bad_url_argument_exits_2(calls: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    assert run("--url", f"http://{SENTINEL}") == 2
    assert calls == []
    assert SENTINEL not in capsys.readouterr().err


def test_run_capture_exit_code_is_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_app, "run_capture", lambda config, deps: 1)
    assert run() == 1


def test_the_skeleton_refuses_to_run_after_validating_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Slice A: ``run_capture`` raises ``NotImplementedError``; the CLI exits 1, no traceback."""
    assert run() == 1
    assert "not built yet" in capsys.readouterr().err


def test_another_not_implemented_error_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #38 review: only the skeleton's own marker is caught; a real error surfaces."""

    def boom(config: object, deps: object) -> int:
        raise NotImplementedError("a real bug")

    monkeypatch.setattr(capture_app, "run_capture", boom)
    with pytest.raises(NotImplementedError, match="a real bug"):
        run()


def test_run_capture_itself_raises_not_implemented(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError):
        capture_app.run_capture(CaptureSettings(), CaptureDeps(config_path=tmp_path / "x.toml"))
