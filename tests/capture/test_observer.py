"""K6: ``AxObserverHost`` over the recording fake API, a manual run loop and scheduler.

Fake time (``api.clock``) as in K5: an add/remove to a hung app costs its messaging timeout
and answers -25204, which is what the K6 live probe measured on a ``SIGSTOP``-ped TextEdit.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import pytest
from capture_fakes import FakeAdapter, rig
from fake_ax_api import FakeAxApi, FakeEl, textedit_like

from seesaw.capture.axreader import AX_API_DISABLED, AX_CANNOT_COMPLETE, ElementRef
from seesaw.capture.observer import NOTIFICATIONS, AttachPolicy, AxObserverHost
from seesaw.capture.ports import AppInfo
from seesaw.capture.service import CaptureConfig

PID = 4242


class ManualRunLoop:
    def __init__(self) -> None:
        self.items: list[Callable[[], None]] = []

    def perform(self, fn: Callable[[], None]) -> None:
        self.items.append(fn)

    def run(self) -> int:
        n = 0
        while self.items:
            self.items.pop(0)()
            n += 1
        return n


@dataclass
class ManualScheduler:
    api: FakeAxApi
    items: list[tuple[float, Callable[[], None]]] = field(default_factory=list)
    delays: list[float] = field(default_factory=list)

    def submit(self, fn: Callable[[], None], delay_s: float = 0.0) -> None:
        self.delays.append(delay_s)
        self.items.append((self.api.clock.t + delay_s, fn))

    def run_due(self) -> int:
        n = 0
        while True:
            due = sorted((t, i) for i, (t, _) in enumerate(self.items) if t <= self.api.clock.t)
            if not due:
                return n
            _, i = due[0]
            _, fn = self.items.pop(i)
            fn()
            n += 1

    def advance(self, s: float) -> None:
        self.api.clock.t += s


@dataclass(eq=False)
class FakeObserver:
    pid: int
    callback: Callable[[int, str], None]


class FakeFactory:
    def __init__(self, fail: bool = False) -> None:
        self.created: list[FakeObserver] = []
        self.destroyed: list[FakeObserver] = []
        self.fail = fail

    def create(self, pid: int, on_notification: Callable[[int, str], None]) -> object:
        if self.fail:
            raise OSError("AXObserverCreate failed")
        obs = FakeObserver(pid, on_notification)
        self.created.append(obs)
        return obs

    def destroy(self, observer: object) -> None:
        assert isinstance(observer, FakeObserver)
        self.destroyed.append(observer)


@dataclass
class Host:
    host: AxObserverHost
    api: FakeAxApi
    app: FakeEl
    runloop: ManualRunLoop
    sched: ManualScheduler
    factory: FakeFactory
    signals: list[tuple[int, str]]
    failed: list[tuple[int, str]]

    def pump(self) -> None:
        """Run run-loop items and due worker items until both are idle."""
        while self.runloop.run() + self.sched.run_due():
            pass

    def adds(self) -> list[str]:
        return [name for kind, _, name in self.api.calls if kind == "add_notification"]


def make(api: FakeAxApi | None = None, *, factory: FakeFactory | None = None) -> Host:
    if api is None:
        api, _, _ = textedit_like(PID)
    runloop = ManualRunLoop()
    sched = ManualScheduler(api)
    factory = factory or FakeFactory()
    host = AxObserverHost(api, factory, runloop, sched, clock=api.clock)
    signals: list[tuple[int, str]] = []
    failed: list[tuple[int, str]] = []
    host.connect(lambda pid, n: signals.append((pid, n)), lambda pid, r: failed.append((pid, r)))
    return Host(host, api, api.apps[PID], runloop, sched, factory, signals, failed)


def test_the_observer_is_made_on_the_run_loop_and_subscribed_on_the_worker() -> None:
    h = make()
    h.host.attach(PID)
    assert h.factory.created == []  # nothing until the run loop runs
    assert h.api.calls == []
    h.runloop.run()
    assert len(h.factory.created) == 1
    assert h.api.calls == []  # creating is local: no IPC on the run-loop thread
    h.sched.run_due()
    assert h.adds() == list(NOTIFICATIONS)
    assert h.host.attached() == {PID}


def test_every_add_is_preceded_by_the_timeout_on_the_app_element() -> None:
    h = make()
    h.host.attach(PID)
    h.pump()
    seq = [(kind, el) for kind, el in h.api.sequence]
    for i, (kind, el) in enumerate(seq):
        if kind == "add_notification":
            assert seq[i - 1] == ("timeout", el)
            assert el is h.app
    assert {s for _, s in h.api.timeouts} == {0.1}


def test_the_callback_hands_off_and_never_raises() -> None:
    h = make()
    h.host.attach(PID)
    h.pump()
    [obs] = h.factory.created
    obs.callback(PID, "AXFocusedUIElementChanged")
    assert h.signals == [(PID, "AXFocusedUIElementChanged")]

    def boom(pid: int, name: str) -> None:
        raise RuntimeError("queue gone")

    h.host.connect(boom, lambda pid, r: None)
    obs.callback(PID, "AXTitleChanged")  # does not raise into the run loop


def test_a_hung_app_stops_at_the_first_timeout_backs_off_and_gives_up() -> None:
    h = make()
    h.app.hung = True
    h.host.attach(PID)
    h.runloop.run()
    start = h.api.clock.t
    h.sched.run_due()
    assert h.adds() == [NOTIFICATIONS[0]]  # one timed-out add, not six
    assert h.api.clock.t - start == pytest.approx(0.1)
    for delay in AttachPolicy().backoff_s:
        assert h.failed == []
        h.sched.advance(delay)
        h.pump()
    assert h.failed == [(PID, "observer_timeout")]
    assert len(h.adds()) == 1 + len(AttachPolicy().backoff_s)
    assert h.factory.destroyed == h.factory.created  # the observer is not left behind
    assert h.host.attached() == frozenset()
    assert [d for d in h.sched.delays if d] == list(AttachPolicy().backoff_s)


def test_a_launching_app_that_answers_on_retry_is_attached() -> None:
    h = make()
    h.app.hung_attrs = frozenset({NOTIFICATIONS[2]})
    h.host.attach(PID)
    h.pump()
    assert h.failed == []
    h.app.hung_attrs = frozenset()
    h.sched.advance(0.25)
    h.pump()
    assert h.host.attached() == {PID}
    # the first two were not added twice (idempotent retry)
    assert h.adds().count(NOTIFICATIONS[0]) == 1
    assert h.adds().count(NOTIFICATIONS[2]) == 2


def test_already_registered_counts_as_subscribed() -> None:
    h = make()
    h.host.attach(PID)
    h.runloop.run()
    [obs] = h.factory.created
    h.api.registered[(id(obs), id(h.app))] = set(NOTIFICATIONS)
    h.sched.run_due()
    assert h.host.attached() == {PID}


def test_an_unsupported_notification_is_skipped_not_failed() -> None:
    h = make()
    h.app.unsupported_notifications = frozenset({"AXTitleChanged"})
    h.host.attach(PID)
    h.pump()
    assert h.host.attached() == {PID}
    assert h.failed == []


def test_api_disabled_goes_to_the_trust_path_at_once() -> None:
    h = make()
    h.app.errors = {NOTIFICATIONS[0]: AX_API_DISABLED}
    h.host.attach(PID)
    h.pump()
    assert h.failed == [(PID, "api_disabled")]
    assert len(h.adds()) == 1  # no retries


@pytest.mark.parametrize("code", [-25200, -25202])
def test_a_fast_error_on_every_add_gives_up_as_observer_error_after_one_retry(code: int) -> None:
    """PR #27 review: an app that answers an AX error is not hung. One retry (-25202 is
    common while an app launches), then ``observer_error``; never the full backoff."""
    h = make()
    h.app.errors = {name: code for name in NOTIFICATIONS}
    h.host.attach(PID)
    h.pump()
    assert h.failed == []
    h.sched.advance(AttachPolicy().backoff_s[0] + 0.001)  # float-safe: due, not the next
    h.pump()
    assert h.failed == [(PID, "observer_error")]
    assert len(h.adds()) == 2
    assert [d for d in h.sched.delays if d] == [AttachPolicy().backoff_s[0]]
    assert h.host.stats["observer_error"] == 1
    assert h.host.stats["observer_timeout"] == 0
    assert h.factory.destroyed == h.factory.created
    for delay in AttachPolicy().backoff_s:
        h.sched.advance(delay)
        h.pump()
    assert len(h.adds()) == 2  # no more retries, ever


def test_a_bridge_exception_on_add_is_observer_error() -> None:
    h = make()
    h.app.raises = frozenset(NOTIFICATIONS)
    h.host.attach(PID)
    for delay in (0.0, *AttachPolicy().backoff_s):
        h.sched.advance(delay)
        h.pump()
    assert h.failed == [(PID, "observer_error")]


def test_an_element_that_went_away_while_launching_attaches_on_the_retry() -> None:
    h = make()
    h.app.errors = {NOTIFICATIONS[0]: -25202}
    h.host.attach(PID)
    h.pump()
    h.app.errors = {}
    h.sched.advance(AttachPolicy().backoff_s[0])
    h.pump()
    assert h.host.attached() == {PID}
    assert h.failed == []


def test_error_retries_zero_gives_up_at_once() -> None:
    api, _, _ = textedit_like(PID)
    runloop, sched, factory = ManualRunLoop(), ManualScheduler(api), FakeFactory()
    policy = AttachPolicy(error_retries=0)
    host = AxObserverHost(api, factory, runloop, sched, clock=api.clock, policy=policy)
    failed: list[tuple[int, str]] = []
    host.connect(lambda pid, n: None, lambda pid, r: failed.append((pid, r)))
    api.apps[PID].errors = {NOTIFICATIONS[0]: -25200}
    host.attach(PID)
    while runloop.run() + sched.run_due():
        pass
    assert failed == [(PID, "observer_error")]


def test_timeouts_then_an_error_still_count_the_error_retry() -> None:
    """A -25204 uses the backoff; a later fast error gets its one retry, then gives up."""
    h = make()
    h.app.hung_attrs = frozenset({NOTIFICATIONS[0]})
    h.host.attach(PID)
    h.pump()
    h.app.hung_attrs = frozenset()
    h.app.errors = {NOTIFICATIONS[0]: -25200}
    for delay in AttachPolicy().backoff_s[:2]:
        h.sched.advance(delay + 0.001)
        h.pump()
    assert h.failed == [(PID, "observer_error")]
    assert len(h.adds()) == 3


class IgnoresTimeout(FakeAxApi):
    """An add that blocks 2 s whatever its timeout (what K6 found NOT to happen on macOS 27;
    the host must survive it if a later macOS does)."""

    def add_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        self.calls.append(("add_notification", ref.raw, name))  # type: ignore[arg-type]
        self.clock.t += 2.0
        return AX_CANNOT_COMPLETE


def test_a_call_that_ignores_its_timeout_is_given_up_on_at_once() -> None:
    api, _, _ = textedit_like(PID)
    slow = IgnoresTimeout(apps=api.apps, clock=api.clock)
    h = make(slow)
    h.host.attach(PID)
    h.pump()
    assert h.failed == [(PID, "observer_overrun")]
    assert len(h.adds()) == 1  # no retry: each would block the worker another 2 s


def test_a_create_failure_is_reported() -> None:
    h = make(factory=FakeFactory(fail=True))
    h.host.attach(PID)
    h.pump()
    assert h.failed == [(PID, "observer_create")]


def test_detach_before_the_observer_exists_destroys_it_unsubscribed() -> None:
    h = make()
    h.host.attach(PID)
    h.host.detach(PID)
    h.pump()
    assert h.adds() == []
    assert h.factory.destroyed == h.factory.created


def test_detach_removes_each_notification_with_a_timeout_first() -> None:
    h = make()
    h.host.attach(PID)
    h.pump()
    h.host.detach(PID)
    removes = [n for kind, _, n in h.api.calls if kind == "remove_notification"]
    assert sorted(removes) == sorted(NOTIFICATIONS)
    seq = h.api.sequence
    for i, (kind, _) in enumerate(seq):
        if kind == "remove_notification":
            assert seq[i - 1][0] == "timeout"
    assert h.factory.destroyed == []  # on the run loop
    h.runloop.run()
    assert h.factory.destroyed == h.factory.created


def test_detach_of_a_hung_app_stops_at_the_first_timeout() -> None:
    h = make()
    h.host.attach(PID)
    h.pump()
    h.app.hung = True
    h.host.detach(PID)
    removes = [n for kind, _, n in h.api.calls if kind == "remove_notification"]
    assert len(removes) == 1


def test_detach_of_a_terminated_app_makes_no_ipc() -> None:
    h = make()
    h.host.attach(PID)
    h.pump()
    calls = len(h.api.calls)
    h.host.detach(PID, gone=True)
    h.runloop.run()
    assert len(h.api.calls) == calls
    assert h.factory.destroyed == h.factory.created


def test_reattach_replaces_the_old_observer() -> None:
    h = make()
    h.host.attach(PID)
    h.pump()
    h.host.attach(PID)
    h.pump()
    assert len(h.factory.created) == 2
    assert h.factory.destroyed == [h.factory.created[0]]
    assert h.host.attached() == {PID}


# --- with the service: attach failure -> quarantine -> attach again --------------------------


def test_service_quarantines_a_pid_whose_attach_gives_up_and_retries_after() -> None:
    api, _, _ = textedit_like(PID)
    runloop = ManualRunLoop()
    sched = ManualScheduler(api)
    factory = FakeFactory()
    host = AxObserverHost(api, factory, runloop, sched, clock=api.clock)
    r = rig(adapter=FakeAdapter(), config=CaptureConfig())
    r.service.set_observers(host)
    host.connect(r.service.signal, r.service.observer_failed)
    api.apps[PID].hung = True
    r.service.on_launch(AppInfo(pid=PID, bundle_id="com.apple.TextEdit", name="TextEdit"))

    def pump() -> None:
        while runloop.run() + sched.run_due():
            pass

    pump()
    for delay in AttachPolicy().backoff_s:
        sched.advance(delay)
        pump()
    assert r.service.quarantined() == {PID}
    assert r.service.counters()["observer_timeout"] == 1
    api.apps[PID].hung = False
    r.clock.advance(30_000)
    r.service.step()  # lifts the quarantine and attaches again
    pump()
    assert host.attached() == {PID}
    assert r.service.observed() == {PID}
