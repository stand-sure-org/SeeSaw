"""K6: ``ax_timeout`` (FR-003), the per-pid quarantine, and trust revoke/restore (AC7.5).

The service runs over the real ``AxFrames``/``BoundedAxReader`` and the recording fake API,
with a K7-shaped secure-field predicate (a focus that does not answer counts as secure).
Each shape of AX trouble lands in exactly one counter (DESIGN 4 "Workers and quarantine as
built"):

- a hung app (``SIGSTOP``-shaped: every call answers -25204 after its timeout),
- a slow app (90 ms a call, the frame budget runs out),
- a starved guard after the extraction,
- one hung attribute in an app that otherwise answers,
- a revoked grant (the reader cannot tell it from a hung app; the trust check can),
- a real secure field.
"""

from __future__ import annotations

from typing import Any

from capture_fakes import FakePublisher, Rig, rig
from fake_ax_api import FakeAxApi, FakeEl, textedit_like

from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.axreader import AxFrames, ReaderLimits
from seesaw.capture.ports import TIMED_OUT, AppInfo, AxReader
from seesaw.capture.service import CaptureConfig

PID = 4242
TEXTEDIT = AppInfo(pid=PID, bundle_id="com.apple.TextEdit", name="TextEdit")


class SecureFocus:
    """K7-shaped: a focus that did not answer counts as secure (fail closed)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, reader: AxReader, pid: int) -> bool:
        self.calls += 1
        el = reader.focused_element(pid)
        return el is TIMED_OUT or (el is not None and el.is_secure)


class Trust:
    def __init__(self) -> None:
        self.on = True

    def __call__(self) -> bool:
        return self.on


def k6_rig(api: FakeAxApi, *, trust: Trust | None = None, **config: Any) -> Rig:
    r = rig(
        frames=AxFrames(api, limits=ReaderLimits(), clock=api.clock),
        secure_field=SecureFocus(),
        resolver=default_registry(),
        config=CaptureConfig(**config),
        trusted=trust,
    )
    r.service.on_launch(TEXTEDIT)
    return r


def frame(r: Rig, notification: str = "AXFocusedUIElementChanged") -> int:
    r.service.signal(PID, notification)
    r.clock.advance(1000)
    return r.service.step()


async def published(r: Rig) -> list[tuple[str, bytes, str]]:
    pub = FakePublisher()
    await r.service.flush(pub)
    return pub.sent


def hang(api: FakeAxApi) -> None:
    api.apps[PID].hung = True


# --- one counter per kind of AX trouble -----------------------------------------------------


async def test_a_hung_app_is_dropped_as_ax_timeout_at_the_guard_before() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    start = api.clock.t
    assert frame(r) == 0
    assert api.clock.t - start < 0.2  # one timed-out focus read, not a whole budget
    counters = r.service.counters()
    assert counters["ax_timeout"] == 1
    assert counters["secure_field"] == 0
    assert await published(r) == []


async def test_a_real_secure_field_is_secure_field_not_ax_timeout_and_no_strike() -> None:
    api, _, _ = textedit_like(PID, secure=True)
    r = k6_rig(api)
    for _ in range(3):
        frame(r)
    counters = r.service.counters()
    assert counters["secure_field"] == 3
    assert counters["ax_timeout"] == 0
    assert r.service.quarantined() == frozenset()


async def test_an_extraction_that_got_no_answer_is_dropped_as_ax_timeout() -> None:
    """FR-003: before K6 a ``timeout`` extraction was published with ``ax.health`` timeout.
    The guards answer (the focus and its role are fine) but the window does not."""
    api, window, _ = textedit_like(PID)
    window.hung = True
    api.apps[PID].hung_attrs = frozenset({"AXFocusedWindow"})
    r = k6_rig(api)
    frame(r)
    counters = r.service.counters()
    assert counters["ax_timeout"] == 1
    assert await published(r) == []


async def test_one_hung_attribute_that_blocks_the_web_area_proof_is_ax_timeout() -> None:
    """``AXDocument`` never answers; everything else does. The generic adapter fails closed
    (no proof the window is not a web page) with health ``timeout``. Before K6 that counted
    as ``unsupported_browser``; it is ``ax_timeout`` now (FR-003), and a strike: the frame
    could never be published, so quarantine loses nothing and saves the worker."""
    api, window, _ = textedit_like(PID)
    window.hung_attrs = frozenset({"AXDocument"})
    r = k6_rig(api)
    for _ in range(3):
        frame(r)
    counters = r.service.counters()
    assert counters["ax_timeout"] == 2
    assert counters["unsupported_browser"] == 0
    assert counters["quarantined"] == 1
    assert r.service.quarantined() == {PID}


async def test_a_partial_extraction_is_published_and_resets_the_count() -> None:
    """Text came back but a later read timed out (health ``partial``): the guards answered,
    so it is published and the app is not on its way to quarantine."""
    api, _, text = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)  # strike 1
    api.apps[PID].hung = False
    text.hung_attrs = frozenset({"AXSelectedText"})
    r.service._adapters = lambda _bundle: _Partial()  # type: ignore[attr-defined]
    frame(r)
    events = await published(r)
    assert len(events) == 1
    hang(api)
    frame(r)  # strike 1 again, not 2
    assert r.service.quarantined() == frozenset()


class _Partial:
    adapter_id = "partial"
    version = "1.0.0"

    def prepare(self, reader: AxReader, pid: int) -> None:
        return None

    def extract(self, reader: AxReader, pid: int) -> Any:
        from capture_fakes import extraction

        reader.focused_element(pid)
        return extraction(health="partial", reasons=("timeout",))


# --- quarantine -----------------------------------------------------------------------------


async def test_two_timeouts_in_a_row_quarantine_the_pid_for_30_s() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)
    assert r.service.quarantined() == frozenset()
    frame(r)
    assert r.service.quarantined() == {PID}
    assert r.service.counters()["quarantine"] == 1

    calls = len(api.calls)
    for _ in range(5):  # signals during the quarantine: counted, no AX call at all
        r.service.signal(PID, "AXFocusedUIElementChanged")
    r.clock.advance(10_000)
    r.service.step()
    assert len(api.calls) == calls
    assert r.service.counters()["quarantined"] == 5
    assert r.service.next_due_ms() is not None  # the worker wakes to lift it


async def test_a_clean_frame_between_timeouts_resets_the_count() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)
    api.apps[PID].hung = False
    frame(r)
    assert len(await published(r)) == 1
    hang(api)
    frame(r)
    assert r.service.quarantined() == frozenset()


async def test_the_quarantine_ends_after_30_s_and_the_app_is_attached_again() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)
    frame(r)
    assert r.service.quarantined() == {PID}
    api.apps[PID].hung = False
    r.clock.advance(29_000)
    r.service.step()
    assert r.service.quarantined() == {PID}
    r.clock.advance(1_000)
    r.service.step()
    assert r.service.quarantined() == frozenset()
    frame(r)
    assert len(await published(r)) == 1


async def test_a_slow_app_is_quarantined_after_two_frames() -> None:
    api, _, _ = textedit_like(PID, filler=40)
    api.cost_s = 0.09
    r = k6_rig(api)
    frame(r)
    frame(r)
    assert r.service.quarantined() == {PID}
    assert r.service.counters()["ax_timeout"] == 2


async def test_observer_failure_quarantines_and_reattaches_after() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    assert r.observers.attached == [PID]
    r.service.observer_failed(PID, "observer_timeout")
    assert r.service.quarantined() == {PID}
    assert PID not in r.service.observed()
    assert r.service.counters()["observer_timeout"] == 1
    r.clock.advance(30_000)
    r.service.step()
    assert r.observers.attached == [PID, PID]
    assert PID in r.service.observed()


def test_quarantine_settings_are_config() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api, quarantine_after=1, quarantine_s=5.0)
    hang(api)
    frame(r)
    assert r.service.quarantined() == {PID}
    r.clock.advance(5_000)
    r.service.step()
    assert r.service.quarantined() == frozenset()


def test_terminate_forgets_the_quarantine() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)
    frame(r)
    r.service.on_terminate(PID)
    assert r.service.quarantined() == frozenset()
    assert r.observers.gone == [PID]  # terminated: no remove IPC to a dead app


# --- trust revoke and restore (AC7.5) -------------------------------------------------------


async def test_revoke_stops_capture_without_quarantine_and_restore_resumes() -> None:
    api, _, _ = textedit_like(PID)
    trust = Trust()
    r = k6_rig(api, trust=trust)
    assert r.observers.attached == [PID]

    trust.on = False  # the grant is switched off in System Settings
    hang(api)  # and every AX call now fails, as -25211 does (mapped to TIMED_OUT)
    calls = len(api.calls)
    for _ in range(3):
        frame(r)
    assert len(api.calls) == calls  # no AX call while untrusted
    assert r.observers.gone == [PID]  # detached without IPC
    assert PID not in r.service.observed()
    counters = r.service.counters()
    assert counters["permission_missing"] == 3
    assert counters["trust_revoked"] == 1
    assert counters["ax_timeout"] == 0
    assert r.service.quarantined() == frozenset()

    trust.on = True  # granted again: no restart
    api.apps[PID].hung = False
    r.service.step()
    assert r.observers.attached == [PID, PID]
    assert r.service.counters()["trust_restored"] == 1
    frame(r)
    assert len(await published(r)) == 1


async def test_revoke_during_a_frame_does_not_quarantine() -> None:
    """The grant goes away between the poll and the frame: the timeouts that follow are the
    grant's, not the app's (even when one strike would quarantine)."""
    api, _, _ = textedit_like(PID)
    trust = Trust()
    r = k6_rig(api, trust=trust, quarantine_after=1)
    secure = r.secure_field

    def revoke_then_check(reader: AxReader, pid: int) -> bool:
        trust.on = False
        hang(api)
        return secure(reader, pid)

    r.service._secure_field = revoke_then_check  # type: ignore[attr-defined]
    frame(r)
    frame(r)
    assert r.service.quarantined() == frozenset()


def test_revoke_between_the_step_poll_and_the_frame_makes_no_ax_call() -> None:
    api, _, _ = textedit_like(PID)
    answers = iter([True, False])  # the step poll, then the frame's own check

    def trusted() -> bool:
        return next(answers, False)

    r = k6_rig(api, trust=trusted)  # type: ignore[arg-type]
    calls = len(api.calls)
    frame(r)
    assert len(api.calls) == calls
    assert r.service.counters()["permission_missing"] == 1


def test_a_secure_field_seen_between_timeouts_resets_the_count() -> None:
    """A guard that answered (a real secure field) proves the app is responsive."""
    api, _, field_ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)  # strike 1
    api.apps[PID].hung = False
    field_.subrole = "AXSecureTextField"
    frame(r)
    assert r.service.counters()["secure_field"] == 1
    field_.subrole = None
    hang(api)
    frame(r)  # strike 1 again
    assert r.service.quarantined() == frozenset()


def test_observer_failure_while_untrusted_is_not_quarantined() -> None:
    api, _, _ = textedit_like(PID)
    trust = Trust()
    r = k6_rig(api, trust=trust)
    trust.on = False
    r.service.observer_failed(PID, "observer_timeout")
    assert r.service.quarantined() == frozenset()


def test_launch_while_untrusted_attaches_on_restore() -> None:
    api, _, _ = textedit_like(PID)
    trust = Trust()
    r = k6_rig(api, trust=trust)
    trust.on = False
    r.service.step()
    other = AppInfo(pid=7, bundle_id="com.example.app", name="App")
    api.apps[7] = FakeEl(role="AXApplication")
    r.service.on_launch(other)
    assert 7 not in r.observers.attached
    trust.on = True
    r.service.step()
    assert 7 in r.observers.attached


def test_a_raising_trust_check_counts_as_revoked() -> None:
    api, _, _ = textedit_like(PID)

    def broken() -> bool:
        raise OSError("tcc")

    r = k6_rig(api, trust=broken)  # type: ignore[arg-type]
    calls = len(api.calls)
    frame(r)
    assert len(api.calls) == calls
    assert r.service.counters()["permission_missing"] == 1


# --- latency samples (NFR-P1) ---------------------------------------------------------------


async def test_latency_is_measured_from_the_last_signal_to_the_publish() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    r.service.signal(PID, "AXFocusedUIElementChanged")
    r.clock.advance(50)
    r.service.signal(PID, "AXFocusedUIElementChanged")  # focus settles here
    r.clock.advance(250)
    r.service.step()
    r.clock.advance(30)
    await published(r)
    assert r.service.latency_ms() == [280]
