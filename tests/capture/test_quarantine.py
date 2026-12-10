"""K6: ``ax_timeout`` (FR-003), the per-pid quarantine, and trust revoke/restore (AC7.5).

The service runs over the real ``AxFrames``/``BoundedAxReader`` and the recording fake API,
with the real K7 secure-field predicate (a focus that does not answer counts as secure).
Each shape of AX trouble lands in exactly one counter (DESIGN 4 "Workers and quarantine as
built"):

- a hung app (``SIGSTOP``-shaped: every call answers -25204 after its timeout),
- a slow app (90 ms a call, the frame budget runs out),
- a starved guard after the extraction,
- one hung attribute in an app that otherwise answers,
- a revoked grant (the reader cannot tell it from a hung app; the trust check can),
- a real secure field,
- (owner observe run 2026-12-08) a healthy app that answers an AX error fast, or whose big
  tree runs out the node budget or the deadline with fast calls: dropped, never a strike.
"""

from __future__ import annotations

from typing import Any

from capture_fakes import FakePublisher, Rig, rig
from fake_ax_api import FakeAxApi, FakeEl, textedit_like

from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.axreader import AxFrames, ReaderLimits
from seesaw.capture.guards import focus_is_secure
from seesaw.capture.ports import AppInfo, AxReader
from seesaw.capture.service import CaptureConfig

PID = 4242
TEXTEDIT = AppInfo(pid=PID, bundle_id="com.apple.TextEdit", name="TextEdit")


class SecureFocus:
    """The real K7 predicate (``guards.focus_is_secure``: a focus that did not answer counts
    as secure, fail closed), counting its calls."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, reader: AxReader, pid: int) -> bool:
        self.calls += 1
        return focus_is_secure(reader, pid)


class Trust:
    def __init__(self) -> None:
        self.on = True

    def __call__(self) -> bool:
        return self.on


def k6_rig(
    api: FakeAxApi,
    *,
    trust: Trust | None = None,
    limits: ReaderLimits | None = None,
    resolver: Any = None,
    **config: Any,
) -> Rig:
    r = rig(
        frames=AxFrames(api, limits=limits or ReaderLimits(), clock=api.clock),
        secure_field=SecureFocus(),
        resolver=resolver or default_registry(),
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


# --- a revoke that AXIsProcessTrusted() does not report (owner probe, 2026-12-08) ------------
# After the grant was switched off, AXIsProcessTrusted() stayed True in the running process,
# while every real AX call answered kAXErrorAPIDisabled (-25211). Trust is therefore read
# from the API's own errors; the hint is only believed when it says False.

API_DISABLED = -25211


class Probe:
    """``axreader.probe_trust`` over the fake API, recording each target pid."""

    def __init__(self, api: FakeAxApi) -> None:
        self.api = api
        self.pids: list[int] = []

    def __call__(self, pid: int) -> str:
        from seesaw.capture.axreader import probe_trust

        self.pids.append(pid)
        return probe_trust(self.api, pid)


def disable(api: FakeAxApi, on: bool = True) -> None:
    for el in api.apps.values():
        el.errors = {"*": API_DISABLED} if on else {}


def stale_rig(api: FakeAxApi, **config: Any) -> tuple[Rig, Probe]:
    probe = Probe(api)
    r = rig(
        frames=AxFrames(api, limits=ReaderLimits(), clock=api.clock),
        secure_field=SecureFocus(),
        resolver=default_registry(),
        config=CaptureConfig(**config),
        trusted=lambda: True,  # stale: never reports the revoke
        trust_probe=probe,
    )
    r.service.on_launch(TEXTEDIT)
    return r, probe


async def test_api_disabled_with_a_stale_hint_is_permission_missing_never_ax_timeout() -> None:
    api, _, _ = textedit_like(PID)
    r, _ = stale_rig(api, quarantine_after=1)
    disable(api)
    for _ in range(4):
        frame(r)
    counters = r.service.counters()
    assert counters["ax_timeout"] == 0
    assert counters["permission_missing"] >= 1
    assert counters["trust_revoked"] == 1
    assert r.service.quarantined() == frozenset()
    assert r.observers.gone == [PID]  # detached without IPC
    assert await published(r) == []


async def test_a_probe_read_restores_trust_when_the_api_answers_again() -> None:
    api, _, _ = textedit_like(PID)
    r, probe = stale_rig(api)
    disable(api)
    frame(r)
    assert r.service.counters()["trust_revoked"] == 1
    r.clock.advance(1_000)
    r.service.step()  # still disabled: the probe says so, nothing attaches
    assert probe.pids
    assert r.observers.attached == [PID]
    disable(api, on=False)
    r.clock.advance(1_000)
    r.service.step()
    assert r.service.counters()["trust_restored"] == 1
    assert r.observers.attached == [PID, PID]
    frame(r)
    assert len(await published(r)) == 1


def test_the_probe_is_rate_limited_and_bounded() -> None:
    api, _, _ = textedit_like(PID)
    r, probe = stale_rig(api)
    disable(api)
    frame(r)
    n = len(probe.pids)
    for _ in range(10):
        r.clock.advance(10)
        r.service.step()
    assert len(probe.pids) - n <= 1  # at most one probe per trust_probe_s (1 s)
    assert all(s <= 0.1 for _, s in api.timeouts)


def test_a_probe_seeing_api_disabled_revokes_an_idle_service() -> None:
    """No frames at all (an idle desktop): the periodic probe still notices the revoke."""
    api, _, _ = textedit_like(PID)
    r, _ = stale_rig(api)
    disable(api)
    r.clock.advance(5_000)
    r.service.step()
    assert r.service.counters()["trust_revoked"] == 1
    assert r.service.observed() == frozenset()


def test_the_probe_never_targets_a_denylisted_app_or_runs_without_a_target() -> None:
    api, _, _ = textedit_like(PID)
    probe = Probe(api)
    r = rig(trusted=lambda: True, trust_probe=probe)
    keychain = AppInfo(pid=666, bundle_id="com.apple.keychainaccess", name="Keychain")
    r.service.on_launch(keychain)
    r.clock.advance(10_000)
    r.service.step()
    assert probe.pids == []


def test_observer_add_answering_api_disabled_revokes_without_quarantine() -> None:
    api, _, _ = textedit_like(PID)
    r, _ = stale_rig(api, quarantine_after=1)
    r.service.observer_failed(PID, "api_disabled")
    assert r.service.counters()["trust_revoked"] == 1
    assert r.service.quarantined() == frozenset()


def test_a_false_hint_is_still_believed() -> None:
    api, _, _ = textedit_like(PID)
    trust = Trust()
    r = k6_rig(api, trust=trust)
    trust.on = False
    r.service.step()
    assert r.service.counters()["trust_revoked"] == 1


class _ReadsWindowThenSucceeds:
    """An adapter that reads the window (which answers -25211) and still returns text."""

    adapter_id = "partial"
    version = "1.0.0"

    def prepare(self, reader: AxReader, pid: int) -> None:
        return None

    def extract(self, reader: AxReader, pid: int) -> Any:
        from capture_fakes import extraction

        reader.focused_window(pid)
        return extraction(health="ok")


async def test_a_frame_that_saw_api_disabled_is_never_published() -> None:
    """Fail closed even when the extraction came back fine: one -25211 anywhere drops it."""
    api, _, _ = textedit_like(PID)
    api.apps[PID].errors = {"AXFocusedWindow": API_DISABLED}
    r, _ = stale_rig(api)
    r.service._adapters = lambda _bundle: _ReadsWindowThenSucceeds()  # type: ignore[attr-defined]
    frame(r)
    assert await published(r) == []
    assert r.service.counters()["permission_missing"] == 1
    assert r.service.counters()["trust_revoked"] == 1


# --- owner observe run 2026-12-08: only an unresponsive app earns a strike ------------------
#
# Finder, Mail, Reminders and System Settings were quarantined while healthy. Live sweep: in
# each, one fast AX error (``kAXErrorFailure`` on one node's ``AXSubrole``, or
# ``kAXErrorInvalidUIElement`` on ``AXChildren``) failed the generic adapter's web-area scan,
# which made the extraction health ``timeout``, which struck. Every call took under 20 ms.


def _finder_like(
    code: int = -25200, attr: str = "AXSubrole", role: str = "AXTextField"
) -> FakeAxApi:
    """One node in the window's subtree answers ``code`` for ``attr``. Since issue #28 a
    subrole error on a node that cannot take text input only leaves the subrole out (see
    ``test_ax_error_rules.py``); on a text input (the default here) it still fails closed."""
    api, window, _ = textedit_like(PID)
    kids = window.kids
    assert isinstance(kids, list)
    kids[-1].role = role
    kids[-1].errors = {attr: code}
    return api


async def test_a_fast_ax_error_drops_as_ax_error_and_never_quarantines() -> None:
    api = _finder_like()
    r = k6_rig(api, quarantine_after=1)
    for _ in range(3):
        frame(r)
    counters = r.service.counters()
    assert counters["ax_error"] == 3
    assert counters["ax_timeout"] == 0
    assert counters["unsupported_browser"] == 0
    assert counters["quarantine"] == 0
    assert r.service.quarantined() == frozenset()
    assert await published(r) == []  # still fails closed: no proof it is not a web page


async def test_an_element_that_went_away_is_ax_error() -> None:
    """System Settings: ``kAXErrorInvalidUIElement`` on a child list mid-scan."""
    api = _finder_like(-25202, "AXChildren")
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    frame(r)
    assert r.service.counters()["ax_error"] == 2
    assert r.service.quarantined() == frozenset()


async def test_the_web_area_scan_hitting_the_reader_node_budget_is_ax_budget() -> None:
    api, _, _ = textedit_like(PID, filler=20)
    r = k6_rig(api, limits=ReaderLimits(max_nodes=8), quarantine_after=1)
    for _ in range(3):
        frame(r)
    counters = r.service.counters()
    assert counters["ax_budget"] == 3
    assert counters["ax_timeout"] == 0
    assert r.service.quarantined() == frozenset()
    assert await published(r) == []


async def test_the_web_area_scan_hitting_the_adapter_cap_is_unsupported_browser() -> None:
    """The adapter's own walk cap is not a reader timeout: still ``unsupported_browser``
    (DESIGN v1.30), no strike."""
    from seesaw.capture.adapters.base import WalkLimits
    from seesaw.capture.adapters.generic import GenericAdapter

    api, _, _ = textedit_like(PID, filler=20)
    adapter = GenericAdapter(WalkLimits(max_nodes=4))
    r = k6_rig(api, resolver=lambda bundle_id: adapter, quarantine_after=1)
    for _ in range(3):
        frame(r)
    counters = r.service.counters()
    assert counters["unsupported_browser"] == 3
    assert counters["ax_budget"] == 0
    assert counters["ax_timeout"] == 0
    assert r.service.quarantined() == frozenset()
    assert await published(r) == []


async def test_a_big_tree_read_quickly_runs_out_the_deadline_as_ax_budget() -> None:
    """4 ms a call, 150 nodes: the 400 ms deadline runs out, but no call was slow."""
    api, _, _ = textedit_like(PID, filler=150)
    api.cost_s = 0.004
    r = k6_rig(api, quarantine_after=1)
    for _ in range(3):
        frame(r)
    counters = r.service.counters()
    assert counters["ax_budget"] == 3
    assert counters["ax_timeout"] == 0
    assert r.service.quarantined() == frozenset()


async def test_an_ax_error_frame_resets_the_strikes() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)  # two strikes quarantine
    hang(api)
    frame(r)
    api.apps[PID].hung = False
    kids = api.apps[PID].attrs["AXFocusedWindow"].kids  # type: ignore[union-attr]
    kids[-1].role = "AXTextField"  # issue #28: still fails closed on a text input
    kids[-1].errors = {"AXSubrole": -25200}
    frame(r)
    hang(api)
    frame(r)
    counters = r.service.counters()
    assert (counters["ax_timeout"], counters["ax_error"]) == (2, 1)
    assert r.service.quarantined() == frozenset()


def _no_answer_records(caplog: Any) -> list[Any]:
    return [rec for rec in caplog.records if getattr(rec, "event", "") == "capture_no_answer"]


async def test_each_no_answer_drop_logs_its_cause_as_metadata_only(caplog: Any) -> None:
    import logging

    caplog.set_level(logging.DEBUG, logger="seesaw.capture.service")
    api, window, _ = textedit_like(PID, title="secret-title.txt", text="secret body")
    kids = window.kids
    assert isinstance(kids, list)
    kids[-1].role = "AXTextField"  # issue #28: still fails closed on a text input
    kids[-1].errors = {"AXSubrole": -25200}
    r = k6_rig(api)
    frame(r)
    (rec,) = _no_answer_records(caplog)
    assert rec.fields == {
        "pid": PID,
        "bundle_id": "com.apple.TextEdit",
        "counter": "ax_error",
        "reason": "ax_error",
        "nodes_visited": rec.fields["nodes_visited"],
        "slow_calls": 0,
        "code": -25200,
    }
    assert rec.fields["nodes_visited"] > 0
    text = caplog.text
    assert "secret" not in text


async def test_a_hung_app_logs_call_timeout(caplog: Any) -> None:
    import logging

    caplog.set_level(logging.DEBUG, logger="seesaw.capture.service")
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    hang(api)
    frame(r)
    (rec,) = _no_answer_records(caplog)
    assert (rec.fields["counter"], rec.fields["reason"]) == ("ax_timeout", "call_timeout")
    assert rec.fields["slow_calls"] >= 1


async def test_the_budget_drop_logs_node_budget(caplog: Any) -> None:
    import logging

    caplog.set_level(logging.DEBUG, logger="seesaw.capture.service")
    api, _, _ = textedit_like(PID, filler=20)
    r = k6_rig(api, limits=ReaderLimits(max_nodes=8))
    frame(r)
    (rec,) = _no_answer_records(caplog)
    assert (rec.fields["counter"], rec.fields["reason"]) == ("ax_budget", "node_budget")
    assert 0 < rec.fields["nodes_visited"] <= 8  # a child list that would not fit is refused


async def test_an_api_disabled_frame_logs_no_no_answer_line(caplog: Any) -> None:
    """-25211 is the trust path's (``permission_missing``), not a cause of no answer."""
    import logging

    caplog.set_level(logging.DEBUG, logger="seesaw.capture.service")
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    api.apps[PID].errors = {"*": -25211}
    frame(r)
    assert r.service.counters()["permission_missing"] == 1
    assert _no_answer_records(caplog) == []


# --- PR #27 review: an observer attach that fails with an AX error is not a hung app -------


async def test_observer_error_is_counted_not_quarantined_and_frames_still_flow() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    r.service.observer_failed(PID, "observer_error")
    assert r.service.quarantined() == frozenset()
    counters = r.service.counters()
    assert counters["quarantine"] == 0
    assert counters["observer_error"] == 1
    assert counters["observer_timeout"] == 0
    assert PID not in r.service.observed()
    assert frame(r, "activate") == 1
    assert len(await published(r)) == 1


def test_observer_error_is_not_attached_again_until_trust_is_restored() -> None:
    api, _, _ = textedit_like(PID)
    trust = Trust()
    r = k6_rig(api, trust=trust)
    r.service.observer_failed(PID, "observer_error")
    for _ in range(3):
        r.clock.advance(30_000)
        r.service.step()
    assert r.observers.attached == [PID]  # no retry loop
    trust.on = False
    r.service.step()
    trust.on = True
    r.service.step()
    assert r.observers.attached == [PID, PID]


def test_observer_create_failure_is_counted_not_quarantined() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    r.service.observer_failed(PID, "observer_create")
    assert r.service.quarantined() == frozenset()
    assert r.service.counters()["observer_create"] == 1


def test_observer_overrun_quarantines() -> None:
    api, _, _ = textedit_like(PID)
    r = k6_rig(api)
    r.service.observer_failed(PID, "observer_overrun")
    assert r.service.quarantined() == {PID}
    assert r.service.counters()["observer_overrun"] == 1
