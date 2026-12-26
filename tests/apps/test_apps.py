"""``seesaw apps`` (A2, DESIGN 5.2): list, new, set. Test numbers are DESIGN 5.2's. Every
test works on a temporary directory, never the owner's list."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from seesaw import apps, cli
from seesaw.capture.app import DenylistWatcher
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.known_apps import FILE_NAME, MARKER_NAME, KnownApp, parse, read
from seesaw.settings import ConfigError

NOTES = "com.example.notes"


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SEESAW_LOG_FILE", raising=False)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    (tmp_path / "support").mkdir()
    return tmp_path / "support" / "capture.toml"


def run(config: Path, *argv: str) -> int:
    return cli.main(["apps", "--config", str(config), *argv])


def listed(config: Path) -> tuple[KnownApp, ...]:
    known = read(config.with_name(FILE_NAME))
    assert known is not None
    return known.apps


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- set ----------------------------------------------------------------------------------------


def test_set_makes_the_list_the_marker_and_the_lock_owner_only(config: Path) -> None:
    """Test 5, second half."""
    old = os.umask(0)
    try:
        assert run(config, "set", NOTES, "--role", "note taking") == 0
    finally:
        os.umask(old)
    assert listed(config) == (KnownApp(NOTES, "capture", "note taking", "owner"),)
    names = {p.name for p in config.parent.iterdir()}
    assert names == {FILE_NAME, MARKER_NAME, apps.LOCK_NAME}  # no temporary file left
    assert {mode(config.with_name(n)) for n in names} == {0o600}


def test_set_changes_only_what_it_is_given(config: Path) -> None:
    config.with_name(FILE_NAME).write_text(
        f'[apps."{NOTES}"]\npolicy = "capture"\nrole = "a guess"\nsource = "model"\n'
        '[apps."com.example.b"]\npolicy = "ignore"\n'
    )
    config.with_name(FILE_NAME).chmod(0o600)
    assert run(config, "set", NOTES, "--policy", "ignore") == 0
    other = KnownApp("com.example.b", "ignore")
    assert listed(config) == (KnownApp(NOTES, "ignore", "a guess", "model"), other)
    assert run(config, "set", NOTES, "--role", "notes") == 0  # the owner's role wins
    assert listed(config) == (KnownApp(NOTES, "ignore", "notes", "owner"), other)


def test_an_id_in_another_case_updates_the_same_entry(config: Path) -> None:
    """Test 11."""
    assert run(config, "set", NOTES) == 0
    assert run(config, "set", "com.Example.Notes", "--policy", "ignore") == 0
    assert listed(config) == (KnownApp(NOTES, "ignore"),)


@pytest.mark.parametrize(
    "role", ['say "hi"', "back\\slash \\n \\u0041", "notes 📝 é", "a # b = 'c'"]
)
def test_a_role_round_trips(config: Path, role: str) -> None:
    """Test 8."""
    assert run(config, "set", NOTES, "--role", role) == 0
    assert listed(config)[0].role == role


@pytest.mark.parametrize(
    "argv",
    [
        (NOTES, "--role", 'x"\npolicy = "ignore'),
        (NOTES, "--role", ""),
        (NOTES, "--role", "x" * 61),
        ('com.example."x', "--policy", "ignore"),
        ("com.example\nx",),
        ("",),
    ],
)
def test_a_bad_value_exits_2_and_changes_nothing(
    config: Path, argv: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    """Test 8."""
    run(config, "set", NOTES, "--role", "kept")
    before = config.with_name(FILE_NAME).read_bytes()
    assert run(config, "set", *argv) == 2
    assert config.with_name(FILE_NAME).read_bytes() == before
    assert capsys.readouterr().err.startswith("seesaw apps: ")


def test_a_bad_list_is_never_overwritten(config: Path) -> None:
    path = config.with_name(FILE_NAME)
    path.write_text("surprise = 1\n")
    path.chmod(0o600)
    assert run(config, "set", NOTES) == 2
    assert path.read_text() == "surprise = 1\n"


def test_set_does_not_replace_a_list_that_went_missing(config: Path) -> None:
    """It would start a new list without the apps the old one ignored."""
    run(config, "set", NOTES, "--policy", "ignore")
    config.with_name(FILE_NAME).unlink()
    assert run(config, "set", "com.example.b") == 2
    assert not config.with_name(FILE_NAME).exists()


def test_a_list_over_the_limit_is_not_written(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(config, "set", NOTES)
    monkeypatch.setattr("seesaw.privacy.known_apps.MAX_APPS", 1)
    assert run(config, "set", "com.example.b") == 2
    assert len(listed(config)) == 1


def test_a_failed_rename_leaves_the_old_list_and_no_temporary_file(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(config, "set", NOTES)

    def boom(*args: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    assert run(config, "set", NOTES, "--policy", "ignore") == 2
    assert listed(config) == (KnownApp(NOTES, "capture"),)
    assert not [p for p in config.parent.iterdir() if p.suffix == ".tmp"]


def test_two_sets_at_once_keep_both_entries(config: Path) -> None:
    """Test 10: separate processes, so only the file lock can order them."""
    ids = [f"com.example.a{i}" for i in range(8)]
    code = "import sys; from seesaw.cli import main; sys.exit(main(sys.argv[1:]))"
    running = [
        subprocess.Popen(  # noqa: S603 - our own interpreter and code
            [sys.executable, "-c", code, "apps", "--config", str(config), "set", app],
            stdout=subprocess.DEVNULL,
        )
        for app in ids
    ]
    assert [p.wait(60) for p in running] == [0] * len(ids)
    assert sorted(a.bundle_id for a in listed(config)) == ids


def test_a_reader_never_sees_a_partial_list(config: Path) -> None:
    """Test 5: every read during a run of sets is a whole, valid, owner-only list."""
    path = config.with_name(FILE_NAME)
    apps.set_app(path, "com.example.first")
    done = threading.Event()
    bad: list[BaseException] = []
    reads = 0

    def reader() -> None:
        nonlocal reads
        while not done.is_set():
            try:
                known = read(path)
                assert known is not None
                assert known.apps[0].bundle_id == "com.example.first"
                reads += 1
            except BaseException as e:
                bad.append(e)
                return

    t = threading.Thread(target=reader)
    t.start()
    for i in range(60):
        apps.set_app(path, f"com.example.a{i}", role="r" * 60)
    done.set()
    t.join()
    assert bad == []
    assert reads > 0


def test_a_new_ignore_says_when_it_applies_and_a_running_capture_takes_it(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test 16."""
    denylists = [Denylist.default()]
    w = DenylistWatcher(config, denylists[0], submit=lambda fn: fn(), apply=denylists.append)
    w.check()
    assert run(config, "set", NOTES, "--policy", "ignore") == 0
    out = capsys.readouterr().out
    assert "within 2 s" in out
    assert "already published" in out
    assert w.check() is True
    assert NOTES in denylists[-1]


def test_ignore_to_capture_says_a_restart_is_needed(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(config, "set", NOTES)
    run(config, "set", NOTES, "--policy", "capture")
    assert "restart" not in capsys.readouterr().out  # it was never ignored
    run(config, "set", NOTES, "--policy", "ignore")
    capsys.readouterr()
    run(config, "set", NOTES, "--role", "notes")  # the policy did not change: no notice
    assert "restart" not in capsys.readouterr().out
    run(config, "set", NOTES, "--policy", "capture")
    assert "restart" in capsys.readouterr().out


def test_capture_for_a_denylisted_app_says_it_has_no_effect(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.write_text('[denylist]\nextra = ["com.example.Notes"]\n')
    config.chmod(0o600)
    assert run(config, "set", NOTES) == 0
    assert "no effect" in capsys.readouterr().out


# --- list ---------------------------------------------------------------------------------------


def test_list_shows_each_entry_and_marks_an_overridden_one(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(config, "set", NOTES, "--role", "note taking")
    run(config, "set", "com.apple.keychainaccess")
    capsys.readouterr()
    assert run(config, "list") == 0
    notes, keychain = capsys.readouterr().out.splitlines()
    assert NOTES in notes
    assert "note taking" in notes
    assert "denylist" not in notes
    assert "denylist" in keychain


def test_list_without_a_list(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "list") == 0
    assert "no known-apps list" in capsys.readouterr().out
    assert list(config.parent.iterdir()) == []


def test_list_refuses_a_missing_or_bad_list(config: Path) -> None:
    config.with_name(MARKER_NAME).touch()
    assert run(config, "list") == 2


# --- new ----------------------------------------------------------------------------------------


def line(app: object, event: str = "capture_new_app") -> str:
    return json.dumps({"event": event, "bundle_id": app}) + "\n"


def test_new_lists_logged_apps_with_no_entry(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test 17 too: a broken line or an id that is no bundle id is skipped."""
    log = tmp_path / "capture.log"
    log.write_text(
        line("com.example.b")
        + line("com.Example.Notes")
        + line("com.example.B")
        + line("bad\x1b[31m id")
        + line(7)
        + line("com.example.other", event="capture_started")
        + '["capture_new_app"]\n'
        + 'capture_new_app {"trunc'
    )
    (tmp_path / "capture.log.1").write_bytes(line("com.example.old").encode() + b"\xff\xfe\n")
    (tmp_path / "capture.log.bak").write_text(line("com.example.backup"))
    run(config, "set", NOTES)
    capsys.readouterr()
    assert run(config, "new", "--log", str(log)) == 0
    assert capsys.readouterr().out.splitlines() == ["com.example.old", "com.example.b"]


def test_new_leaves_out_an_app_that_is_denylisted_now(config: Path, tmp_path: Path) -> None:
    log = tmp_path / "capture.log"
    log.write_text(line(NOTES))
    denied = Denylist.default().with_extra([NOTES])
    assert apps.new_apps(log, parse(""), denied) == []


def test_new_without_a_log(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "new") == 0
    assert "no new apps" in capsys.readouterr().out


def test_an_unreadable_directory_is_an_error_not_a_traceback(tmp_path: Path) -> None:
    (tmp_path / "file").touch()
    with pytest.raises(ConfigError):
        apps.set_app(tmp_path / "file" / FILE_NAME, NOTES)
