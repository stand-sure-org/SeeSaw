"""K6 harness: the per-bundle summary of why frames got no answer (owner observe run)."""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
from types import ModuleType

import pytest
from fake_ax_api import textedit_like
from test_quarantine import PID, frame, hang, k6_rig

ROOT = Path(__file__).resolve().parents[2]


def _bench() -> ModuleType:
    spec = importlib.util.spec_from_file_location("k6_bench", ROOT / "scripts" / "k6_bench.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_tally_groups_no_answer_drops_by_bundle_and_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    tally = _bench().NoAnswerTally()
    service_log = logging.getLogger("seesaw.capture.service")
    service_log.addHandler(tally)
    level = service_log.level
    service_log.setLevel(logging.DEBUG)  # per-frame lines are DEBUG (2026-12-10)
    try:
        api, window, _ = textedit_like(PID, title="secret-title.txt")
        kids = window.kids
        assert isinstance(kids, list)
        kids[-1].role = "AXTextField"  # issue #28: a text input's subrole error still drops
        kids[-1].errors = {"AXSubrole": -25200}
        r = k6_rig(api)
        frame(r)
        frame(r)
        kids[-1].errors = {}
        hang(api)
        frame(r)
    finally:
        service_log.removeHandler(tally)
        service_log.setLevel(level)
    assert dict(tally.rows) == {
        ("com.apple.TextEdit", "ax_error", "ax_error", -25200): 2,
        ("com.apple.TextEdit", "ax_timeout", "call_timeout", None): 1,
    }
    tally.report()
    out = capsys.readouterr().out
    assert "com.apple.TextEdit" in out
    assert "code -25200" in out
    assert "secret" not in out


def test_an_empty_tally_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    _bench().NoAnswerTally().report()
    assert "none" in capsys.readouterr().out


def test_the_tally_counts_observer_give_ups_per_bundle() -> None:
    tally = _bench().NoAnswerTally({4242: "com.example.app"}.get)
    observer_log = logging.getLogger("seesaw.capture.observer")
    observer_log.addHandler(tally)
    level = observer_log.level
    observer_log.setLevel(logging.INFO)
    try:
        from seesaw.capture.observer import GAVE_UP

        GAVE_UP(observer_log, pid=4242, reason="observer_error", code=-25200, elapsed_ms=1)
        GAVE_UP(observer_log, pid=4242, reason="observer_error", code=-25200, elapsed_ms=1)
    finally:
        observer_log.removeHandler(tally)
        observer_log.setLevel(level)
    assert dict(tally.rows) == {("com.example.app", "attach", "observer_error", -25200): 2}


async def test_the_outcome_table_shows_published_and_dropped_frames_per_bundle(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Issue #28 acceptance needs to see that an app *published*, not only that it stopped
    dropping: the observe run reports every frame's outcome per bundle id."""
    bench = _bench()
    outcomes = bench.OutcomeTally()
    service_log = logging.getLogger("seesaw.capture.service")
    service_log.addHandler(outcomes)
    level = service_log.level
    service_log.setLevel(logging.DEBUG)  # per-frame lines are DEBUG (2026-12-10)
    try:
        api, window, _ = textedit_like(PID, title="secret-title.txt")
        kids = window.kids
        assert isinstance(kids, list)
        r = k6_rig(api)
        frame(r)
        kids[-1].role = "AXTextField"
        kids[-1].errors = {"AXSubrole": -25200}
        frame(r)
        publisher = bench.CountingPublisher(outcomes)
        await r.service.flush(publisher)
    finally:
        service_log.removeHandler(outcomes)
        service_log.setLevel(level)
    assert publisher.count == 1
    assert dict(outcomes.rows) == {
        ("com.apple.TextEdit", "published"): 1,
        ("com.apple.TextEdit", "ax_error"): 1,
    }
    outcomes.report()
    out = capsys.readouterr().out
    assert "com.apple.TextEdit" in out
    assert "published=1" in out
    assert "ax_error=1" in out
    assert "secret" not in out


def test_an_empty_outcome_table_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    _bench().OutcomeTally().report()
    assert "none" in capsys.readouterr().out
