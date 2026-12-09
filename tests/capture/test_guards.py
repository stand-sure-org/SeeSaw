"""K7: the real secure-input and secure-field guards (``seesaw.capture.guards``).

Secure input runs over an injected loader, so CI never needs Carbon; one test calls the
real function on a Mac. The secure-field predicate runs through the real service over the
real ``AxFrames``/``BoundedAxReader`` and the recording fake API, so each shape lands in
exactly one counter, and the recording proves no value was requested.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any

import pytest
from fake_ax_api import FakeAxApi, FakeEl, textedit_like
from test_quarantine import PID, frame, k6_rig, published

from seesaw.capture.axreader import AxFrames, ReaderLimits
from seesaw.capture.guards import (
    CarbonSecureInput,
    SecureInputUnavailable,
    focus_is_secure,
    secure_input_holder,
)
from seesaw.capture.ports import TIMED_OUT

VALUE_READS = frozenset({"AXValue", "AXSelectedText", "AXText"})


class FakeFn:
    """A ctypes function stand-in: settable ``restype``/``argtypes``, scripted answers."""

    def __init__(self, answers: list[object]) -> None:
        self.answers = answers
        self.calls = 0
        self.restype: object = None
        self.argtypes: object = None

    def __call__(self) -> object:
        self.calls += 1
        answer = self.answers[min(self.calls, len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeLib:
    def __init__(self, fn: FakeFn) -> None:
        self.IsSecureEventInputEnabled = fn


class Loader:
    def __init__(self, fn: FakeFn | None = None, error: Exception | None = None) -> None:
        self.fn = fn
        self.error = error
        self.paths: list[str] = []

    def __call__(self, path: str) -> FakeLib:
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        assert self.fn is not None
        return FakeLib(self.fn)


def no_holder() -> int | None:
    return None


# --- secure input ---------------------------------------------------------------------------


def test_the_library_is_loaded_once_at_construction_and_every_call_asks_again() -> None:
    import ctypes

    fn = FakeFn([False, True, False])
    loader = Loader(fn)
    guard = CarbonSecureInput(load=loader, path="/fake/Carbon", holder=no_holder)
    assert loader.paths == ["/fake/Carbon"]
    assert fn.calls == 0
    assert fn.restype is ctypes.c_bool
    assert fn.argtypes == []
    assert [guard(), guard(), guard()] == [False, True, False]  # never cached
    assert fn.calls == 3
    assert loader.paths == ["/fake/Carbon"]
    assert guard.available


def test_a_failed_load_does_not_raise_at_construction_but_every_call_raises(
    caplog: Any,
) -> None:
    caplog.set_level(logging.ERROR, logger="seesaw.capture.guards")
    guard = CarbonSecureInput(load=Loader(error=OSError("no Carbon")), holder=no_holder)
    assert not guard.available
    for _ in range(2):
        with pytest.raises(SecureInputUnavailable):
            guard()
    (rec,) = [
        r for r in caplog.records if getattr(r, "event", "") == "capture_secure_input_unavailable"
    ]
    assert rec.fields == {"error": "OSError"}


def test_a_failing_call_raises() -> None:
    guard = CarbonSecureInput(load=Loader(FakeFn([OSError("boom")])), holder=no_holder)
    with pytest.raises(OSError, match="boom"):
        guard()


@pytest.mark.parametrize("answer", [1, None, "yes"])
def test_an_answer_that_is_not_a_bool_raises(answer: object) -> None:
    guard = CarbonSecureInput(load=Loader(FakeFn([answer])), holder=no_holder)
    with pytest.raises(SecureInputUnavailable):
        guard()


@pytest.mark.parametrize(
    "guard",
    [
        pytest.param(lambda: CarbonSecureInput(load=Loader(error=OSError())), id="load-failed"),
        pytest.param(
            lambda: CarbonSecureInput(load=Loader(FakeFn([RuntimeError()]))), id="call-failed"
        ),
    ],
)
async def test_a_raising_secure_input_guard_fails_closed(guard: Any) -> None:
    """The service counts a raise as up: dropped as ``secure_input`` (+``guard_error``),
    and the reader is never touched (the guard runs before the frame starts)."""
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    r.service._secure_input = guard()  # type: ignore[attr-defined]
    frame(r)
    counters = r.service.counters()
    assert counters["secure_input"] == 1
    assert counters["guard_error"] == 1
    assert await published(r) == []
    assert api.calls == []


async def test_secure_input_on_drops_the_frame_with_no_ax_call() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    r.service._secure_input = CarbonSecureInput(  # type: ignore[attr-defined]
        load=Loader(FakeFn([True])), holder=no_holder
    )
    frame(r)
    assert r.service.counters()["secure_input"] == 1
    assert r.service.counters()["guard_error"] == 0
    assert api.calls == []


def test_the_holder_pid_is_read_only_on_an_off_to_on_change_and_only_logged(
    caplog: Any,
) -> None:
    caplog.set_level(logging.INFO, logger="seesaw.capture.guards")
    holders: list[int] = []

    def holder() -> int | None:
        holders.append(1)
        return 321

    answers: list[object] = [True, True, False, False, True]
    guard = CarbonSecureInput(load=Loader(FakeFn(answers)), holder=holder)
    assert [guard() for _ in answers] == answers
    assert len(holders) == 2  # two off-to-on changes, not five calls
    events = [(r.event, r.fields) for r in caplog.records if hasattr(r, "event")]
    assert events == [
        ("capture_secure_input_on", {"holder": 321}),
        ("capture_secure_input_off", {}),
        ("capture_secure_input_on", {"holder": 321}),
    ]


@pytest.mark.parametrize("bad", [RuntimeError("no Quartz"), "123", True, 3.5, -1])
def test_a_bad_holder_never_changes_the_answer(bad: object, caplog: Any) -> None:
    caplog.set_level(logging.INFO, logger="seesaw.capture.guards")

    def holder() -> Any:
        if isinstance(bad, Exception):
            raise bad
        return bad

    on = CarbonSecureInput(load=Loader(FakeFn([True])), holder=holder)
    off = CarbonSecureInput(load=Loader(FakeFn([False])), holder=holder)
    assert on() is True
    assert off() is False
    (rec,) = [r for r in caplog.records if getattr(r, "event", "") == "capture_secure_input_on"]
    assert rec.fields["holder"] in (None, -1)


@pytest.mark.skipif(sys.platform != "darwin", reason="Carbon is macOS-only")
def test_the_real_function_loads_and_answers_a_bool_on_a_mac() -> None:
    guard = CarbonSecureInput()
    assert guard.available
    assert isinstance(guard(), bool)
    holder = secure_input_holder()
    assert holder is None or (isinstance(holder, int) and holder > 0)


def test_secure_input_holder_never_raises_without_quartz() -> None:
    code = (
        "import sys; sys.modules['Quartz'] = None;"
        "from seesaw.capture.guards import secure_input_holder;"
        "sys.exit(0 if secure_input_holder() is None else 1)"
    )
    done = subprocess.run([sys.executable, "-c", code], check=False)  # noqa: S603
    assert done.returncode == 0


def test_importing_the_guards_loads_no_library() -> None:
    """Load at construction, never at import: with ``ctypes.CDLL`` replaced by something
    that raises, importing the guards (and peek, which uses them) still succeeds, and no
    PyObjC module is imported."""
    code = (
        "import ctypes, sys\n"
        "def boom(*a, **k):\n"
        "    raise SystemExit(7)\n"
        "ctypes.CDLL = boom\n"
        "import seesaw.capture.guards, seesaw.capture.peek\n"
        "bad = [m for m in ('objc', 'Quartz', 'ApplicationServices', 'Foundation', 'AppKit')"
        " if m in sys.modules]\n"
        "sys.exit(1 if bad else 0)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], check=False)  # noqa: S603
    assert done.returncode == 0


# --- secure field ---------------------------------------------------------------------------


def _counts(r: Any) -> tuple[int, int, int, int, int]:
    c = r.service.counters()
    return c["secure_field"], c["ax_timeout"], c["ax_budget"], c["ax_error"], c["quarantine"]


def _focus(api: FakeAxApi) -> FakeEl:
    focus = api.apps[PID].attrs["AXFocusedUIElement"]
    assert isinstance(focus, FakeEl)
    return focus


def _value_reads(api: FakeAxApi) -> list[str]:
    return [name for _, _, name in api.calls if name in VALUE_READS]


def test_the_predicate_reads_only_the_focus() -> None:
    api, _, field = textedit_like(PID, secure=True)
    reader = AxFrames(api, clock=api.clock).reader()
    assert focus_is_secure(reader, PID) is True
    assert [name for _, _, name in api.calls] == ["AXFocusedUIElement", "AXRole", "AXSubrole"]
    assert api.reads_of(field) == ["AXRole", "AXSubrole"]


def test_the_predicate_on_a_plain_text_area_and_on_no_focus() -> None:
    api, _, _ = textedit_like(PID)
    assert focus_is_secure(AxFrames(api, clock=api.clock).reader(), PID) is False
    del api.apps[PID].attrs["AXFocusedUIElement"]
    assert focus_is_secure(AxFrames(api, clock=api.clock).reader(), PID) is False
    assert _value_reads(api) == []


def test_a_secure_role_counts_as_well_as_a_secure_subrole() -> None:
    api, _, field = textedit_like(PID)
    field.role = "AXSecureTextField"
    assert focus_is_secure(AxFrames(api, clock=api.clock).reader(), PID) is True
    assert _value_reads(api) == []


def test_the_predicate_counts_a_timed_out_focus_as_secure() -> None:
    class Hung:
        def focused_element(self, pid: int) -> object:
            return TIMED_OUT

    assert focus_is_secure(Hung(), PID) is True  # type: ignore[arg-type]


async def test_a_real_password_field_drops_as_secure_field_with_no_strike() -> None:
    api, _, field = textedit_like(PID, secure=True)
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    frame(r)
    assert _counts(r) == (2, 0, 0, 0, 0)
    assert await published(r) == []
    assert _value_reads(api) == []
    assert set(api.reads_of(field)) == {"AXRole", "AXSubrole"}


async def test_a_hung_focus_is_dropped_as_ax_timeout_not_secure_field() -> None:
    api, _, _ = textedit_like(PID)
    api.apps[PID].hung_attrs = frozenset({"AXFocusedUIElement"})
    r = k6_rig(api)
    frame(r)
    assert _counts(r) == (0, 1, 0, 0, 0)
    assert await published(r) == []
    assert _value_reads(api) == []


@pytest.mark.parametrize("attribute", ["AXRole", "AXSubrole"])
async def test_a_hung_role_or_subrole_on_the_focus_is_ax_timeout(attribute: str) -> None:
    api, _, _ = textedit_like(PID, secure=True)
    _focus(api).hung_attrs = frozenset({attribute})
    r = k6_rig(api)
    frame(r)
    assert _counts(r) == (0, 1, 0, 0, 0)
    assert _value_reads(api) == []


@pytest.mark.parametrize("attribute", ["AXRole", "AXSubrole"])
@pytest.mark.parametrize("code", [-25200, -25202])
async def test_a_fast_error_on_a_text_field_role_or_subrole_is_ax_error(
    attribute: str, code: int
) -> None:
    """The focus is an ``AXTextField`` (it may be a password field): an error on its role
    or subrole counts as secure, the frame is dropped, and it is counted by its cause,
    ``ax_error``, not ``secure_field`` (K6 amendment). Its value is never read."""
    api, _, _ = textedit_like(PID, secure=True)
    _focus(api).errors = {attribute: code}
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    frame(r)
    assert _counts(r) == (0, 0, 0, 2, 0)
    assert await published(r) == []
    assert _value_reads(api) == []


async def test_a_guard_out_of_frame_time_with_fast_calls_is_ax_budget() -> None:
    """The guard before is the frame's first AX use: with a frame budget that one call
    spends, its role read finds the deadline gone. No call was slow: ``ax_budget``."""
    api, _, _ = textedit_like(PID, secure=True)
    limits = ReaderLimits(
        timeout_s=0.01, deadline_s=0.01, min_timeout_s=0.01, slow_call_s=0.005, guard_reserve_s=0
    )
    r = k6_rig(api, limits=limits, quarantine_after=1)
    frame(r)
    assert _counts(r) == (0, 0, 1, 0, 0)
    assert _value_reads(api) == []


async def test_the_guard_after_gets_a_fresh_closing_reader_and_runs_last() -> None:
    """The extraction publishes a plain text area; then the focus turns into a password
    field before the guard after runs: dropped as ``secure_field``."""
    api, _, field = textedit_like(PID)
    secure = FakeEl(role="AXTextField", subrole="AXSecureTextField", name="late")
    focus_reads = 0

    def focus() -> object:
        return field if focus_reads <= 2 else secure  # the guard before, the extraction

    original = api.copy

    def copy(ref: Any, name: str) -> tuple[int, object]:
        nonlocal focus_reads
        if name == "AXFocusedUIElement":
            focus_reads += 1
            api.apps[PID].attrs["AXFocusedUIElement"] = focus()
        return original(ref, name)

    api.copy = copy  # type: ignore[method-assign]
    r = k6_rig(api)
    frame(r)
    assert _counts(r)[0] == 1
    assert await published(r) == []
    assert api.reads_of(secure) == ["AXRole", "AXSubrole"]


# --- the manual script ----------------------------------------------------------------------


def test_the_manual_script_loads_without_pyobjc_and_prints_only_reasons() -> None:
    """``scripts/k7_guards.py`` imports PyObjC only when it runs; its output is guard
    states, drop reasons and counters, never a value."""
    import importlib.util
    from collections import Counter
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "k7_guards.py"
    spec = importlib.util.spec_from_file_location("k7_guards", path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    delta = Counter({"secure_field": 1, "debounced": 3, "queued": 0})
    assert mod._reasons(delta) == "dropped: secure_field"
    assert mod._reasons(Counter()) == "dropped: nothing due"
