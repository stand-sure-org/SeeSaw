"""E1 row 1.1 finding: only the frontmost app is captured.

Capture observes every running app, and apps send AX notifications while in the background
(Activity Monitor's table every second; Chrome and other web views moving focus inside a page).
Those were read, scrubbed and published although the owner never looked at them. The service
now tracks the frontmost pid from NSWorkspace activations (``activate``) and a start-up seed
(``front``), and drops other apps' signals and bursts as ``background``.
"""

from __future__ import annotations

from capture_fakes import TERMINAL, rig

from seesaw.capture.ports import AppInfo
from seesaw.capture.service import CaptureConfig

MONITOR = AppInfo(pid=776, bundle_id="com.apple.ActivityMonitor", name="Activity Monitor")


def _settle(r, ms: float = 1000) -> int:
    r.clock.advance(ms)
    return r.service.step()


def _two_apps():
    r = rig()
    r.service.on_launch(TERMINAL)
    r.service.on_launch(MONITOR)
    return r


def test_a_background_app_is_not_captured() -> None:
    r = _two_apps()
    r.service.signal(TERMINAL.pid, "activate")
    _settle(r)
    r.service.signal(MONITOR.pid, "AXValueChanged")
    r.service.signal(MONITOR.pid, "AXFocusedUIElementChanged")
    assert _settle(r) == 0
    assert r.service.counters()["background"] == 2


def test_the_start_up_seed_names_the_front_app_without_an_event() -> None:
    r = _two_apps()
    r.service.signal(TERMINAL.pid, "front")
    assert _settle(r) == 0  # the seed itself is no event
    r.service.signal(MONITOR.pid, "AXValueChanged")
    assert _settle(r) == 0
    r.service.signal(TERMINAL.pid, "AXValueChanged")
    assert _settle(r) == 1


def test_the_front_app_is_still_captured_and_switching_follows_it() -> None:
    r = _two_apps()
    r.service.signal(TERMINAL.pid, "activate")
    assert _settle(r) == 1
    r.service.signal(MONITOR.pid, "activate")
    assert _settle(r) == 1
    r.service.signal(TERMINAL.pid, "AXValueChanged")  # now in the background
    assert _settle(r) == 0
    assert r.service.counters()["background"] == 1


def test_a_burst_for_an_app_that_lost_the_front_before_it_was_due_is_dropped() -> None:
    """Cmd-Tab churn (AC1.2): only the final app's state is captured."""
    r = _two_apps()
    r.service.signal(TERMINAL.pid, "activate")
    r.service.signal(MONITOR.pid, "activate")  # same drain, before the terminal burst is due
    assert _settle(r) == 1
    assert r.service.counters()["background"] == 1


def test_until_the_front_app_is_known_signals_pass() -> None:
    """No seed yet (the start-up seed can fail): behaviour as before, never a stall."""
    r = _two_apps()
    r.service.signal(MONITOR.pid, "AXValueChanged")
    assert _settle(r) == 1


def test_the_runtime_seeds_the_front_app_as_a_front_signal() -> None:
    from seesaw.capture.runtime import CaptureRuntime
    from seesaw.capture.service import SEED_FRONT

    class Service:
        def __init__(self) -> None:
            self.signals: list[tuple[int, str]] = []

        def signal(self, pid: int, kind: str) -> None:
            self.signals.append((pid, kind))

    class Worker:
        def wake(self) -> None:
            pass

    service = Service()
    CaptureRuntime(service, Worker()).app_in_front(TERMINAL.pid)  # type: ignore[arg-type]
    assert service.signals == [(TERMINAL.pid, SEED_FRONT)]


def test_a_signal_storm_cannot_evict_the_switch_to_the_front_app() -> None:
    """PR #54 review: the front pid must not travel through the drop-oldest signal queue."""
    r = rig(config=CaptureConfig(signal_queue=4))
    r.service.on_launch(TERMINAL)
    r.service.on_launch(MONITOR)
    r.service.signal(TERMINAL.pid, "activate")
    _settle(r)
    r.service.signal(MONITOR.pid, "activate")
    for _ in range(10):  # evicts the activate from the 4-slot queue
        r.service.signal(TERMINAL.pid, "AXValueChanged")
    _settle(r)
    r.service.signal(MONITOR.pid, "AXValueChanged")
    assert _settle(r) == 1


def test_a_signal_storm_cannot_evict_the_start_up_seed() -> None:
    r = rig(config=CaptureConfig(signal_queue=4))
    r.service.on_launch(TERMINAL)
    r.service.on_launch(MONITOR)
    r.service.signal(TERMINAL.pid, "front")
    for _ in range(10):
        r.service.signal(MONITOR.pid, "AXValueChanged")
    assert _settle(r) == 0  # all background, the seed survived


def test_a_switch_that_lands_while_the_step_starts_keeps_its_focus_event() -> None:
    """PR #54 re-review: the front pid is read after the drain, so every activate in the
    drained batch already has its pid visible (signal() writes it before it pushes)."""
    r = _two_apps()
    r.service.signal(TERMINAL.pid, "activate")
    _settle(r)
    drain = r.service._signals.drain

    def racing_drain():
        r.service.signal(MONITOR.pid, "activate")  # the owner switches mid-step
        return drain()

    r.service._signals.drain = racing_drain  # type: ignore[method-assign]
    _settle(r)  # takes the activate; it is still inside its 200 ms debounce
    r.service._signals.drain = drain  # type: ignore[method-assign]
    assert _settle(r) == 1  # Activity Monitor's focus event
    assert r.service.counters()["background"] == 0
