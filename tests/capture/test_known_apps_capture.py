"""The known-apps list in capture (DESIGN 5.2, A1): an ``ignore`` entry is a denylist entry,
at start and by reload, and an app with no entry is reported once. Test numbers in the
docstrings are those of DESIGN 5.2."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from capture_fakes import TERMINAL, FakePublisher, Rig, rig

from seesaw import cli
from seesaw.capture import app as capture_app
from seesaw.capture.app import DenylistWatcher
from seesaw.capture.config import PASSWORD_ENV, CaptureSettings, load
from seesaw.capture.new_apps import NewApps
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.known_apps import FILE_NAME, MARKER_NAME, KnownApps, parse
from seesaw.settings import ConfigError

DIARY = "com.example.Diary"
ENV = {PASSWORD_ENV: "pw"}


def settle(r: Rig) -> int:
    r.clock.advance(1000)
    return r.service.step()


async def published(r: Rig) -> list[Any]:
    pub = FakePublisher()
    await r.service.flush(pub)
    return pub.sent


def listed(*apps: tuple[str, str]) -> str:
    return "".join(f'[apps."{app}"]\npolicy = "{policy}"\n' for app, policy in apps)


def write(path: Path, text: str, *, stamp: int = 1_000_000_000) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    os.utime(path, ns=(stamp, stamp))


def settings(text: str) -> CaptureSettings:
    return CaptureSettings(known_apps=parse(text))


# --- at start -----------------------------------------------------------------------------------


@pytest.mark.parametrize("spelling", [TERMINAL.bundle_id, TERMINAL.bundle_id.upper()])
async def test_an_ignored_app_is_never_observed_or_read(spelling: str) -> None:
    """Tests 1 and 7."""
    r = rig(denylist=settings(listed((spelling, "ignore"))).effective_denylist())
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")
    assert settle(r) == 0
    assert r.observers.attached == []
    assert r.reader.calls == []
    assert r.adapter.prepared == r.adapter.extracted == []
    assert await published(r) == []


def test_a_capture_entry_never_lifts_the_denylist() -> None:
    """Test 2: neither a built-in entry nor one from ``capture.toml``."""
    built_in = "com.apple.keychainaccess"
    s = CaptureSettings(
        denylist_extra=(DIARY,),
        known_apps=parse(listed((built_in, "capture"), (DIARY, "capture"))),
    )
    assert built_in in s.effective_denylist()
    assert DIARY in s.effective_denylist()


def test_load_reads_the_list_beside_the_config_file(tmp_path: Path) -> None:
    write(tmp_path / FILE_NAME, listed((DIARY, "ignore")))
    s = load(tmp_path / "capture.toml", ENV)
    assert DIARY in s.effective_denylist()
    assert (tmp_path / MARKER_NAME).exists()


def test_without_a_list_the_denylist_is_as_before(tmp_path: Path) -> None:
    s = load(tmp_path / "capture.toml", ENV)
    assert s.known_apps == KnownApps()
    assert s.effective_denylist() == s.denylist() == Denylist.default()
    assert list(tmp_path.iterdir()) == []


def test_a_bad_list_is_refused_before_fnox_runs(tmp_path: Path) -> None:
    write(tmp_path / FILE_NAME, "surprise = 1\n")

    def fetch(fnox: str | None) -> str:
        raise AssertionError("fnox ran")

    with pytest.raises(ConfigError, match=FILE_NAME):
        load(tmp_path / "capture.toml", {}, fetch=fetch)


@pytest.mark.parametrize("case", ["unknown key", "version", "readable by others", "gone"])
def test_a_bad_or_missing_list_exits_2_before_anything_starts(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tests 4, 9, 13 and 15, through the CLI."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(PASSWORD_ENV, "pw")
    monkeypatch.setattr(
        capture_app, "run_capture", lambda *a: pytest.fail("capture started on a bad list")
    )
    path = tmp_path / FILE_NAME
    if case == "gone":
        (tmp_path / MARKER_NAME).touch()
    else:
        write(path, {"unknown key": "surprise = 1\n", "version": "version = 2\n"}.get(case, ""))
        if case == "readable by others":
            path.chmod(0o644)
    assert cli.main(["capture", "--config", str(tmp_path / "capture.toml")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("seesaw capture: ")
    assert FILE_NAME in err


# --- while running ------------------------------------------------------------------------------


class Live:
    """The slice of a live capture the watcher uses, run inline."""

    def __init__(self) -> None:
        self.denylist = Denylist.default()

    def submit(self, fn: Callable[[], None]) -> None:
        fn()

    def set_denylist(self, denylist: Denylist) -> None:
        self.denylist = denylist


def watcher(tmp_path: Path, live: Any, new_apps: NewApps | None = None) -> DenylistWatcher:
    return DenylistWatcher(
        tmp_path / "capture.toml",
        live.denylist,
        submit=live.submit,
        apply=live.set_denylist,
        new_apps=new_apps,
    )


def reload_failures(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for r in caplog.records if "reload failed" in (m := r.getMessage())]


def test_a_new_ignore_applies_on_the_next_poll(tmp_path: Path) -> None:
    """Test 16's second half: nothing after the next poll."""
    live = Live()
    w = watcher(tmp_path, live)
    assert w.check() is False
    write(tmp_path / FILE_NAME, listed((DIARY, "ignore")))
    assert w.check() is True
    assert DIARY in live.denylist
    assert (tmp_path / MARKER_NAME).exists()
    assert w.check() is False  # unchanged


def test_a_reload_of_either_file_keeps_what_the_other_added(tmp_path: Path) -> None:
    live = Live()
    w = watcher(tmp_path, live)
    write(tmp_path / FILE_NAME, listed((DIARY, "ignore")))
    w.check()
    write(tmp_path / "capture.toml", '[denylist]\nextra = ["com.example.Other"]\n')
    w.check()
    assert DIARY in live.denylist
    assert "com.example.Other" in live.denylist
    write(tmp_path / FILE_NAME, listed(("com.example.Third", "ignore")), stamp=2_000_000_000)
    w.check()
    for app in (DIARY, "com.example.Other", "com.example.Third"):
        assert app in live.denylist


def test_ignore_to_capture_waits_for_a_restart(tmp_path: Path) -> None:
    live = Live()
    w = watcher(tmp_path, live)
    write(tmp_path / FILE_NAME, listed((DIARY, "ignore")))
    w.check()
    write(tmp_path / FILE_NAME, listed((DIARY, "capture")), stamp=2_000_000_000)
    w.check()
    assert DIARY in live.denylist


@pytest.mark.parametrize("how", ["bad", "gone"])
def test_a_bad_or_deleted_list_keeps_the_last_good_one(
    how: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test 4, while running: reported once, not on every poll."""
    live = Live()
    w = watcher(tmp_path, live)
    path = tmp_path / FILE_NAME
    write(path, listed((DIARY, "ignore")))
    w.check()
    if how == "bad":
        write(path, "surprise = 1\n", stamp=2_000_000_000)
    else:
        path.unlink()
    with caplog.at_level(logging.INFO, logger="seesaw"):
        assert w.check() is False
        assert w.check() is False
    assert DIARY in live.denylist
    (failure,) = reload_failures(caplog)
    assert FILE_NAME in failure


def test_a_bad_config_file_does_not_hold_back_a_new_ignore(tmp_path: Path) -> None:
    live = Live()
    w = watcher(tmp_path, live)
    write(tmp_path / "capture.toml", "surprise = 1\n")
    write(tmp_path / FILE_NAME, listed((DIARY, "ignore")))
    assert w.check() is True
    assert DIARY in live.denylist


def test_no_list_is_no_reload_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    w = watcher(tmp_path, Live())
    with caplog.at_level(logging.INFO, logger="seesaw"):
        w.check()
        w.check()
    assert reload_failures(caplog) == []


def test_a_list_deleted_during_start_up_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / MARKER_NAME).touch()  # capture read the list, then it went away
    w = watcher(tmp_path, Live())
    with caplog.at_level(logging.INFO, logger="seesaw"):
        w.check()
    assert len(reload_failures(caplog)) == 1


async def test_an_observed_app_with_work_in_every_stage_stops_at_the_reload(
    tmp_path: Path,
) -> None:
    """Tests 3 and 12: a held event, a debounced burst and a queued signal."""
    r = rig()
    w = DenylistWatcher(
        tmp_path / "capture.toml",
        r.service.denylist,
        submit=lambda fn: fn(),
        apply=r.service.set_denylist,
    )
    w.check()
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")
    assert settle(r) == 1  # held in the outbox
    r.service.signal(TERMINAL.pid, "AXFocusedUIElementChanged")
    r.service.step()  # in the debouncer
    r.service.signal(TERMINAL.pid, "AXTitleChanged")  # in the signal queue
    reads, extracted = len(r.reader.calls), len(r.adapter.extracted)
    write(tmp_path / FILE_NAME, listed((TERMINAL.bundle_id, "ignore")))
    assert w.check() is True
    assert r.observers.detached == [TERMINAL.pid]
    assert settle(r) == 0
    assert len(r.reader.calls) == reads
    assert len(r.adapter.extracted) == extracted
    assert await published(r) == []


# --- new apps (FR-028) --------------------------------------------------------------------------


def reported(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "no entry" in r.getMessage()]


async def one_event(r: Any) -> None:
    r.service.signal(TERMINAL.pid, "activate")
    settle(r)
    await published(r)


async def test_an_app_with_no_entry_is_captured_and_reported_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test 6."""
    r = rig(on_published=NewApps(KnownApps()).published)
    r.service.on_launch(TERMINAL)
    with caplog.at_level(logging.INFO, logger="seesaw"):
        await one_event(r)
        await one_event(r)
    assert r.service.counters()["published"] >= 1
    (line,) = reported(caplog)
    assert TERMINAL.bundle_id in line


async def test_an_ignored_app_is_not_reported_as_new(caplog: pytest.LogCaptureFixture) -> None:
    s = settings(listed((TERMINAL.bundle_id, "ignore")))
    r = rig(denylist=s.effective_denylist(), on_published=NewApps(s.known_apps).published)
    r.service.on_launch(TERMINAL)
    with caplog.at_level(logging.INFO, logger="seesaw"):
        await one_event(r)
    assert reported(caplog) == []


async def test_a_frame_the_scrubber_dropped_is_not_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken:
        version = "broken"

        def scrub(self, text: str) -> Any:
            raise RuntimeError("scrub")

    r = rig(scrubber=Broken(), on_published=NewApps(KnownApps()).published)
    r.service.on_launch(TERMINAL)
    with caplog.at_level(logging.INFO, logger="seesaw"):
        await one_event(r)
    assert r.service.counters()["published"] == 0
    assert reported(caplog) == []


def test_an_app_with_an_entry_is_not_new_and_a_reload_updates_that(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    new = NewApps(parse(listed(("com.Example.Notes", "capture"))))
    with caplog.at_level(logging.INFO, logger="seesaw"):
        new.published("com.example.notes")
        write(tmp_path / FILE_NAME, listed((DIARY, "capture")))
        watcher(tmp_path, Live(), new).check()
        new.published(DIARY)
    assert reported(caplog) == []


def test_a_long_bundle_id_does_not_break_the_report(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="seesaw"):
        NewApps(KnownApps()).published("a" * 255)
    assert len(reported(caplog)) == 1


async def test_a_failing_report_does_not_hold_up_the_events_behind_it() -> None:
    def boom(bundle_id: str) -> None:
        raise RuntimeError

    r = rig(on_published=boom)
    r.service.on_launch(TERMINAL)
    for notification in ("activate", "AXTitleChanged"):
        r.service.signal(TERMINAL.pid, notification)
        settle(r)
    queued = r.service.pending()
    assert queued >= 1
    assert len(await published(r)) == queued
    assert r.service.counters()["on_published_error"] == queued


def test_a_marker_that_cannot_be_written_holds_nothing_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(path: Path) -> None:
        raise ConfigError("cannot write the marker")

    monkeypatch.setattr("seesaw.privacy.known_apps.mark_seen", refuse)
    live = Live()
    w = watcher(tmp_path, live)
    write(tmp_path / FILE_NAME, listed((DIARY, "ignore")))
    write(tmp_path / "capture.toml", '[denylist]\nextra = ["com.example.Other"]\n')
    with caplog.at_level(logging.INFO, logger="seesaw"):
        assert w.check() is True
    assert DIARY in live.denylist
    assert "com.example.Other" in live.denylist
    assert any("cannot write the marker" in m for m in caplog.messages)


# --- boundaries ---------------------------------------------------------------------------------


def test_the_gate_never_imports_the_known_apps_list() -> None:
    """Test 14."""
    code = (
        "import importlib, pkgutil, sys, seesaw.gate as g\n"
        "for m in pkgutil.walk_packages(g.__path__, 'seesaw.gate.'):\n"
        "    if not m.name.endswith('__main__'): importlib.import_module(m.name)\n"
        "assert 'seesaw.gate.app' in sys.modules\n"
        "sys.exit('seesaw.privacy.known_apps' in sys.modules)\n"
    )
    done = subprocess.run(  # noqa: S603 - our own interpreter and code
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr


def test_no_contract_schema_has_a_role() -> None:
    """Test 14."""
    schemas = [
        p
        for p in Path(__file__).resolve().parents[2].rglob("*.schema.json")
        if ".venv" not in p.parts
    ]
    assert schemas

    def keys(node: Any) -> set[str]:
        if isinstance(node, dict):
            return set(node) | {k for v in node.values() for k in keys(v)}
        return {k for v in node for k in keys(v)} if isinstance(node, list) else set()

    for path in schemas:
        assert "role" not in keys(json.loads(path.read_text())), path.name
