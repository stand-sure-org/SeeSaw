"""K6 measurement harness (dev only; macOS). Nothing is published: events go to a counting
publisher that keeps no content.

    uv run python scripts/k6_bench.py callback [--seconds 3]
        Run-loop callback latency on a real CFRunLoop (this process's first thread): a
        one-shot CFRunLoopTimer every 2 ms runs the production AX callback body
        (``CaptureRuntime.ax_notification``). Reports body time (entry to return; NFR-P3
        budget 5 ms) and lateness (scheduled fire to entry, which includes waiting for the
        GIL), first with the worker idle, then with it scrubbing 8 KiB in a loop with the
        real scrubber. No Accessibility grant needed.

    uv run python scripts/k6_bench.py textedit [--edits 40]
        Settled-to-published latency (NFR-P1) through the real pipeline: observes ONLY a
        private TextEdit opened for this run, writes its text N times over AX from another
        thread, and reports p50/p95. Needs Accessibility.

    uv run python scripts/k6_bench.py observe [--seconds 120]
        Owner run: the full live capture over every regular app while you work normally.
        Reports AX callback body times, settled-to-published p50/p95, the counters, and per
        bundle id why frames got no answer (``call_timeout``/``deadline``: slow or hung;
        ``node_budget``: big; ``ax_error``: an AX error code). Prints no captured content.
        Needs Accessibility.

    uv run python scripts/k6_bench.py revoke [--seconds 300]
        Owner run: as ``observe``, and prints each Accessibility trust change as it is seen.
        Switch the grant off and on again in System Settings while it runs (AC7.5).
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import string
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "capture"))  # ax_live: the private TextEdit helper


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p * (len(xs) - 1)))]


def summary(label: str, xs_s: list[float]) -> str:
    ms = [x * 1000 for x in xs_s]
    return (
        f"{label}: n={len(ms)} p50={pct(ms, 0.5):.3f} p95={pct(ms, 0.95):.3f} "
        f"p99={pct(ms, 0.99):.3f} max={max(ms, default=float('nan')):.3f} ms"
    )


class NoAnswerTally(logging.Handler):
    """Counts ``capture_no_answer`` log lines per bundle id, counter and reason, and observer
    give-ups (``capture_observer_gave_up``: ``observer_error``, ``observer_timeout``, ...)
    per bundle id, reason and code. Both lines are metadata only. The give-up line carries
    a pid; ``bundle_of`` names it."""

    def __init__(self, bundle_of: Callable[[int], str] = str) -> None:
        super().__init__(logging.DEBUG)
        self.bundle_of = bundle_of
        self.rows: Counter[tuple[str, str, str, object]] = Counter()
        self.nodes: dict[tuple[str, str, str, object], int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        event = getattr(record, "event", "")
        f = record.fields  # type: ignore[attr-defined]
        if event == "capture_observer_gave_up":
            key = (self.bundle_of(f["pid"]), "attach", f["reason"], f["code"])
            self.rows[key] += 1
            self.nodes.setdefault(key, 0)
            return
        if event != "capture_no_answer":
            return
        key = (f["bundle_id"], f["counter"], f["reason"], f["code"])
        self.rows[key] += 1
        self.nodes[key] = max(self.nodes.get(key, 0), f["nodes_visited"])

    def report(self) -> None:
        if not self.rows:
            print("no-answer drops: none")
            return
        print(
            "no-answer drops and observer give-ups by bundle id (counter, reason, code, max nodes):"
        )
        for (bundle, counter, reason, code), n in sorted(
            self.rows.items(), key=lambda kv: (kv[0][0], -kv[1])
        ):
            nodes = self.nodes[(bundle, counter, reason, code)]
            code_s = "" if code is None else f" code {code}"
            print(f"  {bundle[:60]:60} {n:4}x {counter:10} {reason:12}{code_s} nodes<={nodes}")


class OutcomeTally(logging.Handler):
    """Every frame's outcome per bundle id: ``capture_dropped`` lines by reason, plus
    ``published`` from the counting publisher (issue #28 acceptance: an app that stopped
    dropping must be seen to publish). Bundle ids and reasons only, never content."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.rows: Counter[tuple[str, str]] = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "event", "") != "capture_dropped":
            return
        f = record.fields  # type: ignore[attr-defined]
        self.rows[(f["bundle_id"], f["reason"])] += 1

    def published(self, bundle_id: str) -> None:
        self.rows[(bundle_id, "published")] += 1

    def report(self) -> None:
        if not self.rows:
            print("outcomes by bundle id: none")
            return
        by_bundle: dict[str, list[tuple[str, int]]] = {}
        for (bundle, outcome), n in self.rows.items():
            by_bundle.setdefault(bundle, []).append((outcome, n))
        print("outcomes by bundle id:")
        for bundle in sorted(by_bundle):
            parts = sorted(by_bundle[bundle], key=lambda kv: (kv[0] != "published", -kv[1]))
            print(f"  {bundle[:60]:60} " + " ".join(f"{o}={n}" for o, n in parts))


class CountingPublisher:
    def __init__(self, outcomes: OutcomeTally | None = None) -> None:
        self.count = 0
        self.outcomes = outcomes

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        self.count += 1
        if self.outcomes is not None:
            self.outcomes.published(str(json.loads(data)["app"]["bundle_id"]))


def live_guards() -> tuple[Callable[[], bool], Callable[..., bool]]:
    """The real K7 guards."""
    from seesaw.capture.guards import CarbonSecureInput, focus_is_secure

    return CarbonSecureInput(), focus_is_secure


# --- callback ---------------------------------------------------------------------------


def bench_callback(seconds: float) -> None:
    import CoreFoundation as CF

    from seesaw.capture.runtime import CaptureRuntime, SystemClock, Worker
    from seesaw.capture.service import CaptureService
    from seesaw.privacy.denylist import Denylist
    from seesaw.privacy.scrubber import GitleaksScrubber

    class Null:
        def attach(self, pid: int) -> None: ...
        def detach(self, pid: int, *, gone: bool = False) -> None: ...

    clock = SystemClock()
    service = CaptureService(
        reader=None,  # type: ignore[arg-type]  # never read: no app is launched
        adapters=lambda b: None,  # type: ignore[arg-type,return-value]
        observers=Null(),
        scrubber=GitleaksScrubber(),
        clock=clock,
        secure_input=lambda: False,
        secure_field=lambda r, p: False,
        new_id=lambda ts: "",
        denylist=Denylist.default(),
    )
    worker = Worker(service, clock=clock)
    runtime = CaptureRuntime(service, worker)
    worker.start()
    scrubber = GitleaksScrubber()
    rnd = random.Random(7)  # noqa: S311 - test data
    alphabet = string.ascii_letters + string.digits + " =:/._-\n"
    text = "".join(rnd.choice(alphabet) for _ in range(8192))
    period = 0.002
    body: list[float] = []
    late: list[float] = []
    rl = CF.CFRunLoopGetCurrent()

    def schedule() -> None:
        fire = CF.CFAbsoluteTimeGetCurrent() + period

        def tick(timer: object, info: object) -> None:
            entered = CF.CFAbsoluteTimeGetCurrent()
            t = time.perf_counter()
            runtime.ax_notification(1, "AXValueChanged")
            body.append(time.perf_counter() - t)
            late.append(entered - fire)
            schedule()

        timer = CF.CFRunLoopTimerCreate(None, fire, 0, 0, 0, tick, None)
        CF.CFRunLoopAddTimer(rl, timer, CF.kCFRunLoopCommonModes)

    def phase(label: str) -> None:
        body.clear()
        late.clear()
        CF.CFRunLoopRunInMode(CF.kCFRunLoopDefaultMode, seconds, False)
        print(summary(f"{label} body", body))
        print(summary(f"{label} lateness", late))

    print(f"GIL switch interval {sys.getswitchinterval() * 1000:.1f} ms; timer every 2 ms")
    schedule()
    CF.CFRunLoopRunInMode(CF.kCFRunLoopDefaultMode, 0.2, False)  # warm up
    phase("worker idle")
    stop = threading.Event()
    runs = [0]

    def busy() -> None:
        while not stop.is_set():
            scrubber.scrub(text)
            runs[0] += 1

    worker.submit(busy)
    phase("worker scrubbing 8 KiB")
    stop.set()
    print(f"(scrubbed 8 KiB {runs[0]} times during the busy phase)")
    worker.stop()


# --- textedit ----------------------------------------------------------------------------


def bench_textedit(edits: int) -> None:
    from ax_live import textedit

    from seesaw.capture.adapters.registry import default_registry
    from seesaw.capture.ids import new_ulid
    from seesaw.capture.observer import AxObserverHost
    from seesaw.capture.ports import TIMED_OUT, AppInfo
    from seesaw.capture.pyobjc_ax import PyObjCAxApi, ax_frames, is_trusted
    from seesaw.capture.pyobjc_runloop import CFRunLoopRun, PyObjCObserverFactory
    from seesaw.capture.runtime import AsyncBridge, CaptureRuntime, LoopThread, SystemClock, Worker
    from seesaw.capture.service import CaptureService
    from seesaw.privacy.denylist import Denylist
    from seesaw.privacy.scrubber import GitleaksScrubber

    if not is_trusted():
        sys.exit("k6_bench textedit: this terminal is not trusted for Accessibility")
    secure_input, secure_field = live_guards()
    frames = ax_frames()
    clock = SystemClock()
    runloop = CFRunLoopRun()
    loop = LoopThread()
    publisher = CountingPublisher()

    class Null:
        def attach(self, pid: int) -> None: ...
        def detach(self, pid: int, *, gone: bool = False) -> None: ...

    service = CaptureService(
        reader=frames.reader(),
        adapters=default_registry(),
        observers=Null(),
        scrubber=GitleaksScrubber(),
        clock=clock,
        secure_input=secure_input,
        secure_field=secure_field,
        new_id=new_ulid,
        denylist=Denylist.default(),
        frames=frames,
        trusted=is_trusted,
    )
    bridge = AsyncBridge(service, publisher, loop.loop)
    worker = Worker(service, clock=clock, on_queued=bridge.notify)
    host = AxObserverHost(PyObjCAxApi(), PyObjCObserverFactory(), runloop, worker)
    service.set_observers(host)
    runtime = CaptureRuntime(service, worker)
    body: list[float] = []

    def timed(pid: int, name: str) -> None:
        t = time.perf_counter()
        runtime.ax_notification(pid, name)
        body.append(time.perf_counter() - t)

    host.connect(timed, service.observer_failed)
    loop.start()
    worker.start()

    def spin_until(pred: Callable[[], bool], timeout_s: float) -> bool:
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            runloop.spin(0.02)
            if pred():
                return True
        return False

    def write(pid: int, value: str) -> None:
        reader = ax_frames().reader()
        el = reader.focused_element(pid)
        if el is not None and el is not TIMED_OUT:
            reader.set_attr(el, "AXValue", value)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "k6-bench.txt"
        path.write_text("k6 bench")
        with textedit(path) as pid:
            runtime.app_launched(AppInfo(pid, "com.apple.TextEdit", "TextEdit"))
            if not spin_until(lambda: host.attached() == {pid}, 5):
                sys.exit("k6_bench textedit: observer did not attach")
            for i in range(edits):
                before = publisher.count
                threading.Thread(target=write, args=(pid, f"k6 bench edit {i}")).start()
                spin_until(lambda b=before: publisher.count > b, 5)
                spin_until(lambda: False, 0.3)
    worker.stop()
    loop.stop()
    lat = [x / 1000 for x in service.latency_ms()]
    print(summary("AX callback body", body))
    print(summary("settled -> published (NFR-P1 <= 700 ms p95)", lat))
    print({k: v for k, v in service.counters().items() if v})


# --- observe / revoke ---------------------------------------------------------------------


def bundle_of(pid: int) -> str:
    """The bundle id of a running pid (metadata only), or the pid if it has gone."""
    from AppKit import NSRunningApplication

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    bundle = None if app is None else app.bundleIdentifier()
    return str(bundle) if bundle else f"pid {pid}"


def bench_observe(seconds: float, *, revoke: bool) -> None:
    import signal

    from seesaw.capture.pyobjc_ax import is_trusted
    from seesaw.capture.pyobjc_runloop import build_live

    if not revoke and not is_trusted():
        sys.exit("k6_bench observe: this terminal is not trusted for Accessibility")
    secure_input, secure_field = live_guards()
    outcomes = OutcomeTally()
    publisher = CountingPublisher(outcomes)
    live = build_live(lambda loop: publisher, secure_input=secure_input, secure_field=secure_field)
    tally = NoAnswerTally(bundle_of)
    for name in ("seesaw.capture.service", "seesaw.capture.observer"):
        logger = logging.getLogger(name)
        logger.addHandler(tally)
        logger.addHandler(outcomes)
        if not logger.isEnabledFor(logging.DEBUG):  # per-frame lines are DEBUG (2026-12-10)
            logger.setLevel(logging.DEBUG)
    body: list[float] = []

    def timed(pid: int, name: str) -> None:
        t = time.perf_counter()
        live.runtime.ax_notification(pid, name)
        body.append(time.perf_counter() - t)

    live.host.connect(timed, live.service.observer_failed)
    apps = live.start()
    print(f"observing {len(apps)} regular apps for {seconds:.0f} s (Ctrl-C to stop early)")
    signal.signal(signal.SIGINT, lambda *a: live.stop_event.set())
    end = time.monotonic() + seconds
    trusted = is_trusted()
    while time.monotonic() < end and not live.stop_event.is_set():
        live.runloop.spin(0.25)
        if revoke and is_trusted() != trusted:
            trusted = not trusted
            t = time.strftime("%H:%M:%S")
            print(f"{t} trust {'restored' if trusted else 'revoked'}; observing "
                  f"{len(live.service.observed())} apps")  # fmt: skip
    live.close()
    lat = [x / 1000 for x in live.service.latency_ms()]
    print(summary("AX callback body", body))
    print(summary("settled -> published (NFR-P1 <= 700 ms p95)", lat))
    print(f"published (counted, not sent): {publisher.count}")
    print({k: v for k, v in live.service.counters().items() if v})
    tally.report()
    outcomes.report()


def run(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="k6_bench")
    sub = parser.add_subparsers(dest="mode", required=True)
    c = sub.add_parser("callback")
    c.add_argument("--seconds", type=float, default=3.0)
    t = sub.add_parser("textedit")
    t.add_argument("--edits", type=int, default=40)
    o = sub.add_parser("observe")
    o.add_argument("--seconds", type=float, default=120.0)
    r = sub.add_parser("revoke")
    r.add_argument("--seconds", type=float, default=300.0)
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        sys.exit("k6_bench: macOS only")
    if args.mode == "callback":
        bench_callback(args.seconds)
    elif args.mode == "textedit":
        bench_textedit(args.edits)
    else:
        bench_observe(args.seconds, revoke=args.mode == "revoke")


if __name__ == "__main__":
    run(sys.argv[1:])
