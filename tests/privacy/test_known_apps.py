"""The known-apps list (D9, DESIGN 5.2): the parser, the owner-only read and the marker that
tells a list that was never made from one that is gone."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from seesaw.privacy import known_apps
from seesaw.privacy.known_apps import KnownApp, KnownApps, load, mark_seen, parse
from seesaw.settings import ConfigError

NOTES = "com.example.notes"
ROLE = "a private role"


def entry(app: str = NOTES, policy: str = "capture", **keys: str) -> str:
    lines = [f'[apps."{app}"]', f'policy = "{policy}"']
    return "\n".join([*lines, *(f'{k} = "{v}"' for k, v in keys.items())]) + "\n"


def write(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / known_apps.FILE_NAME
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


# --- parse --------------------------------------------------------------------------------------


def test_an_entry_has_a_role_a_policy_and_a_source() -> None:
    known = parse("version = 1\n" + entry(role="note taking", source="model"))
    assert known.apps == (KnownApp(NOTES, "capture", "note taking", "model"),)
    assert known.ignored == ()


def test_role_and_source_are_optional() -> None:
    assert parse(entry()).apps == (KnownApp(NOTES, "capture", "", "owner"),)


def test_ignored_lists_only_the_ignore_entries() -> None:
    known = parse(entry("com.example.a", "ignore") + entry("com.example.b"))
    assert known.ignored == ("com.example.a",)


def test_lookup_ignores_case() -> None:
    known = parse(entry("com.Example.Notes"))
    assert "com.example.notes" in known
    assert "com.example.other" not in known


def test_a_missing_version_means_1_and_an_empty_file_has_no_entries() -> None:
    assert parse("") == parse("version = 1\n") == KnownApps()


@pytest.mark.parametrize("version", ["2", "0", "true", '"1"', "1.0"])
def test_another_version_is_refused_by_name(version: str) -> None:
    with pytest.raises(ConfigError, match="version"):
        parse(f"version = {version}\n")


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("surprise = 1\n", "surprise"),
        (entry(surprise=ROLE), "surprise"),
        (entry(policy="sometimes", role=ROLE), "policy"),
        (entry(role=ROLE, source="guess"), "source"),
        (f'[apps."{NOTES}"]\nrole = "{ROLE}"\n', "policy"),
        (entry(role=ROLE) + entry("com.Example.NOTES", role=ROLE), "repeats"),
        ("apps = 1\n", "apps"),
        (f'[apps]\n"{NOTES}" = "{ROLE}"\n', NOTES),
        ("[apps.com.example.notes]\npolicy = 'ignore'\n", "quote each bundle id"),
    ],
)
def test_a_bad_file_is_refused_naming_the_key_never_the_role(text: str, names: str) -> None:
    with pytest.raises(ConfigError, match=names) as e:
        parse(text)
    assert ROLE not in str(e.value)


@pytest.mark.parametrize("role", ["", "   ", "x" * 61, "two\\nlines", "bell\\u0007"])
def test_a_role_is_one_line_of_1_to_60_characters(role: str) -> None:
    with pytest.raises(ConfigError, match="role"):
        parse(entry(role=role))
    assert parse(entry(role="x" * 60)).apps[0].role == "x" * 60


@pytest.mark.parametrize(
    "app", ["", "has space", " com.example.a", "com.exämple", "a'b", "a" * 256]
)
def test_an_id_that_is_not_a_bundle_id_is_refused(app: str) -> None:
    with pytest.raises(ConfigError, match="bundle id"):
        parse(entry(app))


def test_too_many_entries_are_refused() -> None:
    text = "".join(entry(f"com.example.a{i}") for i in range(known_apps.MAX_APPS + 1))
    with pytest.raises(ConfigError, match="at most"):
        parse(text)


def test_bad_toml_gives_a_position_only() -> None:
    with pytest.raises(ConfigError, match="not valid TOML") as e:
        parse(f'role = "{ROLE}\n')
    assert ROLE not in str(e.value)


# --- load and the marker ------------------------------------------------------------------------


def test_a_list_that_never_existed_means_no_entries_and_leaves_no_marker(tmp_path: Path) -> None:
    assert load(tmp_path / known_apps.FILE_NAME) == KnownApps()
    assert list(tmp_path.iterdir()) == []


def test_a_good_read_leaves_an_owner_only_marker(tmp_path: Path) -> None:
    path = write(tmp_path, entry(policy="ignore"))
    old = os.umask(0)
    try:
        assert load(path).ignored == (NOTES,)
    finally:
        os.umask(old)
    marker = tmp_path / known_apps.MARKER_NAME
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert marker.read_bytes() == b""
    load(path)  # an existing marker is left alone


def test_a_list_that_existed_and_is_gone_is_refused(tmp_path: Path) -> None:
    path = write(tmp_path, entry(policy="ignore"))
    load(path)
    path.unlink()
    with pytest.raises(ConfigError) as e:
        load(path)
    assert str(path) in str(e.value)
    assert known_apps.MARKER_NAME in str(e.value)  # how to reset


def test_a_lock_without_a_list_does_not_block_a_start(tmp_path: Path) -> None:
    (tmp_path / "known-apps.lock").touch()
    assert load(tmp_path / known_apps.FILE_NAME) == KnownApps()


def test_a_dangling_marker_link_still_counts_as_seen(tmp_path: Path) -> None:
    (tmp_path / known_apps.MARKER_NAME).symlink_to(tmp_path / "nowhere")
    with pytest.raises(ConfigError):
        load(tmp_path / known_apps.FILE_NAME)


def test_a_marker_that_cannot_be_made_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="marker"):
        mark_seen(tmp_path / "no-such-dir" / known_apps.FILE_NAME)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o602])
def test_a_file_others_can_open_is_refused(tmp_path: Path, mode: int) -> None:
    with pytest.raises(ConfigError, match="mode 600"):
        load(write(tmp_path, entry(), mode))


def test_a_symlink_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.toml"
    real.write_text(entry())
    real.chmod(0o600)
    (tmp_path / known_apps.FILE_NAME).symlink_to(real)
    with pytest.raises(ConfigError):
        load(tmp_path / known_apps.FILE_NAME)


def test_a_fifo_is_refused_without_hanging(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / known_apps.FILE_NAME, 0o600)
    with pytest.raises(ConfigError, match="regular file"):
        load(tmp_path / known_apps.FILE_NAME)


def test_a_foreign_owner_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path, entry())
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    with pytest.raises(ConfigError, match="owned by"):
        load(path)


def test_a_refused_file_leaves_no_marker(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load(write(tmp_path, "surprise = 1\n"))
    assert not (tmp_path / known_apps.MARKER_NAME).exists()
