"""``seesaw.fnox.fnox_get``: a bounded ``fnox get NAME`` (K9b, owner decision 1).

Every fnox here is a fake shell script in a temporary directory: no test runs the real fnox.
"""

from __future__ import annotations

import os
import secrets
import stat
import sys
from pathlib import Path

import pytest

from seesaw.fnox import DEFAULT_FNOX, PasswordUnavailable, fnox_get

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fakes")

SECRET = "s3cret-" + secrets.token_hex(8)


def fake(tmp_path: Path, body: str, name: str = "fnox") -> Path:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_default_is_the_homebrew_path() -> None:
    assert DEFAULT_FNOX == "/opt/homebrew/bin/fnox"


def test_returns_stdout_without_the_trailing_newline(tmp_path: Path) -> None:
    fnox = fake(tmp_path, f'[ "$1" = get ] && [ "$2" = MY_PW ] && printf "%s\\n" "{SECRET}"')
    assert fnox_get("MY_PW", fnox=str(fnox)) == SECRET


def test_runs_from_the_given_directory_without_a_shell(tmp_path: Path) -> None:
    """The LaunchAgent's working directory is ``/``; fnox must not walk up from elsewhere."""
    out = tmp_path / "cwd"
    fnox = fake(tmp_path, f'pwd > "{out}"; printf x')
    assert fnox_get("MY_PW", fnox=str(fnox)) == "x"
    assert out.read_text().strip() == "/"
    where = tmp_path / "w"
    where.mkdir()
    fnox_get("MY_PW", fnox=str(fnox), cwd=str(where))
    assert Path(out.read_text().strip()).resolve() == where.resolve()


def test_a_name_with_shell_characters_is_refused_before_running(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    fnox = fake(tmp_path, f'touch "{ran}"; printf x')
    with pytest.raises(ValueError, match="secret name"):
        fnox_get("PW; rm -rf /", fnox=str(fnox))
    assert not ran.exists()


def test_a_slow_fnox_times_out(tmp_path: Path) -> None:
    fnox = fake(tmp_path, f'printf "{SECRET}"; exec sleep 30')
    with pytest.raises(PasswordUnavailable) as info:
        fnox_get("MY_PW", fnox=str(fnox), timeout_s=0.3)
    assert info.value.cause == "TimeoutExpired"
    assert SECRET not in str(info.value)
    assert SECRET not in repr(info.value)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__


def test_a_missing_fnox(tmp_path: Path) -> None:
    with pytest.raises(PasswordUnavailable) as info:
        fnox_get("MY_PW", fnox=str(tmp_path / "nope"))
    assert info.value.cause == "FileNotFoundError"


def test_a_relative_fnox_path_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PasswordUnavailable) as info:
        fnox_get("MY_PW", fnox="fnox")
    assert info.value.cause == "FnoxPathNotAbsolute"


def test_a_failing_fnox_names_no_output(tmp_path: Path) -> None:
    fnox = fake(tmp_path, f'printf "{SECRET}"; echo "{SECRET}" >&2; exit 1')
    with pytest.raises(PasswordUnavailable) as info:
        fnox_get("MY_PW", fnox=str(fnox))
    assert info.value.cause == "FnoxFailed"
    assert SECRET not in str(info.value)


@pytest.mark.parametrize("body", ["true", "printf '\\n'", "printf 'a\\nb\\n'"])
def test_empty_or_multi_line_output_is_refused(tmp_path: Path, body: str) -> None:
    with pytest.raises(PasswordUnavailable) as info:
        fnox_get("MY_PW", fnox=str(fnox := fake(tmp_path, body)))
    assert info.value.cause == "FnoxOutputInvalid"
    assert fnox.exists()


def test_a_huge_output_is_refused(tmp_path: Path) -> None:
    fnox = fake(tmp_path, "head -c 100000 /dev/zero | tr '\\0' a")
    with pytest.raises(PasswordUnavailable) as info:
        fnox_get("MY_PW", fnox=str(fnox))
    assert info.value.cause == "FnoxOutputInvalid"


def test_stdin_is_closed(tmp_path: Path) -> None:
    """fnox must never wait on a prompt: stdin is /dev/null."""
    fnox = fake(tmp_path, 'read -r line; printf "got:%s" "$line"')
    assert fnox_get("MY_PW", fnox=str(fnox)) == "got:"


def test_the_environment_is_passed_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """fnox needs HOME to find its global config (launchd sets it)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    fnox = fake(tmp_path, 'printf "%s" "$HOME"')
    assert fnox_get("MY_PW", fnox=str(fnox)) == str(tmp_path)
    assert os.environ["HOME"] == str(tmp_path)
