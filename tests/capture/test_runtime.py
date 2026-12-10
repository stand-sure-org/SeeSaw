"""K6 threads for real: a stand-in run-loop thread, the ``ax-worker`` and the asyncio thread.

The run-loop stand-in is a Python thread that runs ``perform``ed items and fires the AX
callback body (``CaptureRuntime.ax_notification``) on a 2 ms timer, timing two things per
tick, as the live harness does on a real CFRunLoop timer (``scripts/k6_bench.py``):

- **body**: entry to return of the callback (NFR-P3 budget: 5 ms);
- **lateness**: scheduled fire time to callback entry, which includes waiting for the GIL.

CI asserts the body budget on p99 (a shared CI runner can be descheduled at any moment);
the numbers are printed (``pytest -s``) and recorded in DESIGN 4 for this machine.
"""

from __future__ import annotations

import asyncio
import random
import statistics
import string
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest
from capture_fakes import FakeAdapter, Guard, Ids, PassScrubber
from fake_ax_api import FakeAxApi, textedit_like

from seesaw.capture.axreader import AX_CANNOT_COMPLETE, ElementRef
from seesaw.capture.observer import AttachPolicy, AxObserverHost
from seesaw.capture.ports import AppInfo
from seesaw.capture.runtime import AsyncBridge, CaptureRuntime, LoopThread, SystemClock, Worker
from seesaw.capture.service import CaptureService
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.scrubber import GitleaksScrubber

PID = 4242
OTHER = 5151
APP = AppInfo(pid=PID, bundle_id="com.apple.TextEdit", name="TextEdit")
OTHER_APP = AppInfo(pid=OTHER, bundle_id="com.mitchellh.ghostty", name="Ghostty")
BUDGET_S = 0.005


def wait_for(pred: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        try:
            if pred():
                return True
        except RuntimeError:  # a set changed size while another thread wrote it
            pass
        time.sleep(0.005)
    return False


class ThreadRunLoop:
    """The run-loop thread stand-in: ``perform`` items plus a periodic callback timer."""

    def __init__(self, period_s: float = 0.002) -> None:
        self.period_s = period_s
        self.items: list[Callable[[], None]] = []
        self.lock = threading.Lock()
        self.tick: Callable[[], None] | None = None
        self.body: list[float] = []
        self.late: list[float] = []
        self.stopping = False
        self.thread = threading.Thread(target=self._run, name="runloop", daemon=True)

    def perform(self, fn: Callable[[], None]) -> None:
        with self.lock:
            self.items.append(fn)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopping = True
        self.thread.join(2)

    def _run(self) -> None:
        fire = time.perf_counter()
        while not self.stopping:
            fire += self.period_s
            delay = fire - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            with self.lock:
                items, self.items = self.items, []
            for fn in items:
                fn()
            if self.tick is not None:
                entered = time.perf_counter()
                self.tick()
                self.body.append(time.perf_counter() - entered)
                self.late.append(entered - fire)
            else:
                fire = time.perf_counter()

    def reset(self) -> None:
        self.body.clear()
        self.late.clear()


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p * (len(xs) - 1)))]


def report(label: str, rl: ThreadRunLoop) -> str:
    ms = 1000
    return (
        f"{label}: n={len(rl.body)} body p50={pct(rl.body, 0.5) * ms:.3f} "
        f"p95={pct(rl.body, 0.95) * ms:.3f} p99={pct(rl.body, 0.99) * ms:.3f} "
        f"max={max(rl.body) * ms:.3f} ms; lateness p50={pct(rl.late, 0.5) * ms:.3f} "
        f"p95={pct(rl.late, 0.95) * ms:.3f} max={max(rl.late) * ms:.3f} ms"
    )


@dataclass(eq=False)
class Obs:
    pid: int
    callback: Callable[[int, str], None]


@dataclass
class Factory:
    threads: list[str] = field(default_factory=list)
    created: list[Obs] = field(default_factory=list)

    def create(self, pid: int, on_notification: Callable[[int, str], None]) -> object:
        self.threads.append(threading.current_thread().name)
        obs = Obs(pid, on_notification)
        self.created.append(obs)
        return obs

    def destroy(self, observer: object) -> None:
        self.threads.append(threading.current_thread().name)


class RealTimeApi(FakeAxApi):
    """The recording fake, in real time and thread-safe enough for one worker. ``mode``:
    ``ok``; ``hung`` honours the timeout (sleeps it, answers -25204: what K6 measured);
    ``ignores`` sleeps 2 s whatever the timeout (the PLAN's review test)."""

    def __init__(self, base: FakeAxApi, mode: str = "ok") -> None:
        super().__init__(apps=base.apps)
        self.mode = mode
        self.add_threads: list[str] = []
        self.timeout_s = 6.0

    def set_timeout(self, ref: ElementRef, seconds: float) -> None:
        self.timeout_s = seconds
        super().set_timeout(ref, seconds)

    def add_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        self.add_threads.append(threading.current_thread().name)
        if self.mode == "ignores":
            time.sleep(2.0)
            return AX_CANNOT_COMPLETE
        if self.mode == "hung":
            time.sleep(self.timeout_s)
            return AX_CANNOT_COMPLETE
        return super().add_notification(observer, ref, name)


class Publisher:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.threads: list[str] = []

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        self.threads.append(threading.current_thread().name)
        self.sent.append((subject, msg_id))


@dataclass
class Stack:
    service: CaptureService
    host: AxObserverHost
    worker: Worker
    runloop: ThreadRunLoop
    loop: LoopThread
    runtime: CaptureRuntime
    api: RealTimeApi
    factory: Factory
    publisher: Publisher

    def stop(self) -> None:
        self.runloop.stop()
        self.worker.stop()
        self.loop.stop()


def stack(
    mode: str = "ok",
    *,
    policy: AttachPolicy | None = None,
    trusted: Callable[[], bool] | None = None,
    trust_poll_s: float = 30.0,
) -> Stack:
    base, _, _ = textedit_like(PID)
    other, _, _ = textedit_like(OTHER)
    base.apps.update(other.apps)
    api = RealTimeApi(base, mode)
    clock = SystemClock()
    runloop = ThreadRunLoop()
    factory = Factory()
    loop = LoopThread()
    publisher = Publisher()
    adapter = FakeAdapter()
    service = CaptureService(
        reader=_NullReader(),
        adapters=lambda bundle_id: adapter,
        observers=_Late(),
        scrubber=PassScrubber(),
        clock=clock,
        secure_input=Guard(),
        secure_field=Guard(),
        new_id=Ids(),
        denylist=Denylist.default(),
        trusted=trusted,
    )
    bridge = AsyncBridge(service, publisher, loop.loop)
    worker = Worker(service, clock=clock, on_queued=bridge.notify, trust_poll_s=trust_poll_s)
    host = AxObserverHost(api, factory, runloop, worker, policy=policy or AttachPolicy())
    service.set_observers(host)
    runtime = CaptureRuntime(service, worker)
    host.connect(runtime.ax_notification, service.observer_failed)
    loop.start()
    worker.start()
    runloop.start()
    return Stack(service, host, worker, runloop, loop, runtime, api, factory, publisher)


class _NullReader:
    def app(self, pid: int) -> object:
        raise LookupError

    def focused_window(self, pid: int) -> None:
        return None

    def focused_element(self, pid: int) -> None:
        return None

    def set_attr(self, node: object, name: str, value: object) -> bool:
        return False


class _Late:
    def attach(self, pid: int) -> None: ...
    def detach(self, pid: int, *, gone: bool = False) -> None: ...


# --- the PLAN's K6 review test ---------------------------------------------------------------


def test_a_2s_add_notification_runs_on_the_worker_and_the_callback_stays_under_5ms() -> None:
    """A fake ``AxApi.add_notification`` sleeping 2 s (ignoring its timeout) keeps the
    run-loop callback <= 5 ms, the attach happens on the worker, and the pid ends up
    quarantined (a call that overruns its timeout is not retried)."""
    s = stack("ignores")
    try:
        s.runloop.tick = lambda: s.runtime.ax_notification(OTHER, "AXValueChanged")
        s.runtime.app_launched(APP)
        assert wait_for(lambda: s.api.add_threads != [], 2)
        s.runloop.reset()
        assert wait_for(lambda: PID in s.service.quarantined(), 5)
        print("\n" + report("K6 callback while add_notification blocks 2 s", s.runloop))
        assert s.api.add_threads == ["ax-worker"]
        assert set(s.factory.threads) == {"runloop"}
        assert s.host.stats["observer_overrun"] == 1
        assert len(s.runloop.body) > 300  # ticks kept coming during the 2 s block
        assert pct(s.runloop.body, 0.99) <= BUDGET_S
    finally:
        s.stop()


def test_a_timeout_honouring_add_backs_off_then_quarantines() -> None:
    """What macOS 27 actually does (K6 live probe): -25204 after the 0.1 s timeout."""
    s = stack("hung", policy=AttachPolicy(backoff_s=(0.05, 0.1)))
    try:
        started = time.monotonic()
        s.runtime.app_launched(APP)
        assert wait_for(lambda: PID in s.service.quarantined(), 5)
        elapsed = time.monotonic() - started
        assert s.api.add_threads == ["ax-worker"] * 3
        assert s.host.stats["retry"] == 2
        assert 0.3 + 0.15 <= elapsed < 2.0  # three 0.1 s timeouts plus the two backoffs
        assert s.service.counters()["observer_timeout"] == 1
    finally:
        s.stop()


def test_callback_latency_idle_and_with_a_busy_worker() -> None:
    """NFR-P3, trap 2: the 5 ms budget equals the default GIL switch interval, so measure it
    while the worker scrubs 8 KiB in a loop with the real scrubber, not only idle."""
    s = stack()
    scrubber = GitleaksScrubber()
    rnd = random.Random(7)  # noqa: S311 - test data, not crypto
    alphabet = string.ascii_letters + string.digits + " =:/._-\n"
    text = "".join(rnd.choice(alphabet) for _ in range(8192))
    try:
        s.runloop.tick = lambda: s.runtime.ax_notification(OTHER, "AXValueChanged")
        time.sleep(0.2)
        s.runloop.reset()
        time.sleep(0.5)
        idle = report("K6 callback, worker idle", s.runloop)
        idle_p99 = pct(s.runloop.body, 0.99)

        done = threading.Event()

        def busy() -> None:
            end = time.monotonic() + 0.7
            n = 0
            while time.monotonic() < end:
                scrubber.scrub(text)
                n += 1
            busy_runs.append(n)
            done.set()

        busy_runs: list[int] = []
        s.runloop.reset()
        s.worker.submit(busy)
        assert done.wait(5)
        label = f"K6 callback, worker scrubbing 8 KiB ({busy_runs[0]} runs)"
        busy_report = report(label, s.runloop)
        print("\n" + idle + "\n" + busy_report)
        assert idle_p99 <= BUDGET_S
        assert pct(s.runloop.body, 0.99) <= BUDGET_S
        assert statistics.median(s.runloop.late) <= BUDGET_S
    finally:
        s.stop()


# --- end to end over the threads ------------------------------------------------------------


def test_a_notification_is_published_from_the_asyncio_thread() -> None:
    s = stack()
    try:
        s.runtime.app_launched(APP)
        assert wait_for(lambda: s.host.attached() == {PID}, 2)
        [obs] = s.factory.created
        s.runloop.perform(lambda: obs.callback(PID, "AXFocusedUIElementChanged"))
        # the callback's wake, not the 30 s idle poll, gets the worker going
        assert wait_for(lambda: len(s.publisher.sent) == 1, 1.5)
        assert s.publisher.threads == ["asyncio"]
        [latency] = s.service.latency_ms()
        assert 200 <= latency < 1000  # the 200 ms trailing debounce, then capture + publish
    finally:
        s.stop()


def test_terminate_detaches_without_ipc() -> None:
    s = stack()
    try:
        s.runtime.app_launched(APP)
        assert wait_for(lambda: s.host.attached() == {PID}, 2)
        calls = len(s.api.calls)
        s.runtime.app_terminated(PID)
        assert wait_for(lambda: s.host.attached() == frozenset(), 2)
        assert len(s.api.calls) == calls
    finally:
        s.stop()


class Trust:
    def __init__(self) -> None:
        self.on = True

    def __call__(self) -> bool:
        return self.on


def test_runtime_trust_revoke_and_restore_without_restart() -> None:
    """AC7.5 over the real threads: revoke -> observers gone, nothing captured; restore ->
    attached again and capturing, same process."""
    trust = Trust()
    s = stack(trusted=trust, trust_poll_s=0.02)
    try:
        s.runtime.app_launched(APP)
        assert wait_for(lambda: s.host.attached() == {PID}, 2)

        trust.on = False
        assert wait_for(lambda: s.service.observed() == frozenset(), 2)
        assert wait_for(lambda: s.host.attached() == frozenset(), 2)
        s.runtime.ax_notification(PID, "AXFocusedUIElementChanged")
        assert wait_for(lambda: s.service.counters()["permission_missing"] >= 1, 2)
        time.sleep(0.3)
        assert s.publisher.sent == []

        trust.on = True
        assert wait_for(lambda: s.host.attached() == {PID}, 2)
        s.runtime.ax_notification(PID, "AXFocusedUIElementChanged")
        assert wait_for(lambda: len(s.publisher.sent) == 1, 3)
        counters = s.service.counters()
        assert counters["trust_revoked"] == 1
        assert counters["trust_restored"] == 1
        assert s.service.quarantined() == frozenset()
    finally:
        s.stop()


def test_worker_survives_a_raising_item() -> None:
    s = stack()
    try:

        def boom() -> None:
            raise RuntimeError("bug")

        s.worker.submit(boom)
        s.runtime.app_launched(APP)
        assert wait_for(lambda: s.host.attached() == {PID}, 2)
    finally:
        s.stop()


async def test_bridge_coalesces_notifies_into_one_flush_at_a_time() -> None:
    flushes: list[int] = []

    class Service:
        async def flush(self, publisher: object) -> int:
            flushes.append(1)
            await asyncio.sleep(0.01)
            return 0

    loop = asyncio.get_running_loop()
    bridge = AsyncBridge(Service(), Publisher(), loop)  # type: ignore[arg-type]
    for _ in range(5):
        bridge.notify()
    await asyncio.sleep(0.1)
    assert 1 <= len(flushes) <= 2


@pytest.mark.parametrize("delay", [0.0, 0.05])
def test_worker_runs_delayed_items_in_order(delay: float) -> None:
    s = stack()
    try:
        seen: list[str] = []
        s.worker.submit(lambda: seen.append("b"), delay + 0.05)
        s.worker.submit(lambda: seen.append("a"), delay)
        assert wait_for(lambda: seen == ["a", "b"], 2)
    finally:
        s.stop()


async def test_bridge_flushes_text_first_and_tells_crops_what_is_pending() -> None:
    """K9a slice B: each round flushes the text outbox, then the crops, which ask the service
    (``pending``) before each visual event, so a crop never overtakes its text event."""
    order: list[str] = []
    seen: list[bool] = []

    class Service:
        depth = 1

        async def flush(self, publisher: object) -> int:
            order.append("text")
            return 0

        def pending(self) -> int:
            return self.depth

    class Crops:
        async def flush(
            self, store: object, publisher: object, *, text_pending: Callable[[], bool]
        ) -> int:
            order.append("crops")
            seen.append(text_pending())
            service.depth = 0
            seen.append(text_pending())
            return 0

    service = Service()
    loop = asyncio.get_running_loop()
    bridge = AsyncBridge(
        service,  # type: ignore[arg-type]
        Publisher(),
        loop,
        crops=Crops(),  # type: ignore[arg-type]
        store=object(),  # type: ignore[arg-type]
    )
    bridge.notify()
    await asyncio.sleep(0.05)
    assert order == ["text", "crops"]
    assert seen == [True, False]  # read live, per visual event, not once per round


async def test_bridge_drain_runs_one_round_and_waits_for_it() -> None:
    """K9a slice C, the stop path: ``drain`` runs a round now (nothing notified) and returns
    once it is done."""
    rounds: list[str] = []

    class Service:
        async def flush(self, publisher: object) -> int:
            await asyncio.sleep(0.02)
            rounds.append("text")
            return 0

        def pending(self) -> int:
            return 0

    bridge = AsyncBridge(Service(), Publisher(), asyncio.get_running_loop())  # type: ignore[arg-type]
    await bridge.drain()
    assert rounds == ["text"]


async def test_bridge_drain_during_a_round_never_runs_two_at_once() -> None:
    active = 0
    peak = 0
    rounds = 0

    class Service:
        async def flush(self, publisher: object) -> int:
            nonlocal active, peak, rounds
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            rounds += 1
            return 0

        def pending(self) -> int:
            return 0

    bridge = AsyncBridge(Service(), Publisher(), asyncio.get_running_loop())  # type: ignore[arg-type]
    bridge.notify()
    await asyncio.sleep(0.005)  # the notified round is running
    await bridge.drain()
    assert peak == 1
    assert rounds == 2  # the running round, then one more for the drain
