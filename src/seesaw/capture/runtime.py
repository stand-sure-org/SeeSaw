"""K6 threads: the AX worker, the asyncio bridge, and the run-loop thread's entry points.

DESIGN 3 thread model (section 4 "Workers and quarantine as built"):

- **Run-loop thread** (the process's first thread: NSApplication accessory + CFRunLoop, in
  ``pyobjc_runloop``): NSWorkspace launch/terminate/activate and the AXObserver callbacks
  call ``CaptureRuntime.app_*``/``ax_notification``. Those only push to a bounded queue,
  or submit a worker item, and set an ``Event``: no AX call, no lock the worker holds for
  long, no logging (NFR-P3, <= 5 ms).
- **``ax-worker``**: runs submitted items (launch/terminate, observer subscribe and retry)
  and ``CaptureService.step()``; sleeps until the next debounce deadline, quarantine end,
  scheduled item or trust poll, or until woken.
- **asyncio thread**: ``AsyncBridge`` is told from the worker with
  ``loop.call_soon_threadsafe`` and flushes the outbox to the injected ``RawPublisher``.
  K9 builds the NATS publisher; K6 never does.
- **``crop``** (K8, DESIGN 3 Thread E): ``CropWorker`` runs ``CropService.run_once`` for
  each queued crop request, so a capture of up to 1.5 s never holds the AX worker; the
  bridge then puts each crop and publishes its ``visual`` event.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
import threading
import time
from collections.abc import Callable
from functools import partial

from seesaw.capture.crops import CropService
from seesaw.capture.ports import AppInfo, Clock, CropStore, RawPublisher
from seesaw.capture.service import SEED_FRONT, CaptureService
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

WORKER_ERROR = EVENTS.define(
    4016,
    "capture_worker_error",
    logging.ERROR,
    "ax-worker {stage} failed ({error}); continuing",
)
CROP_WORKER_ERROR = EVENTS.define(
    4026,
    "capture_crop_worker_error",
    logging.ERROR,
    "crop worker {stage} failed ({error}); continuing",
)


class SystemClock:
    """Wall-clock and monotonic milliseconds (the capture ``Clock`` port)."""

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000

    def monotonic_ms(self) -> float:
        return time.monotonic() * 1000


class Worker:
    """Thread B. Everything that touches the service's worker-side state runs here, one
    item at a time: ``submit``ted callables and ``service.step()``."""

    def __init__(
        self,
        service: CaptureService,
        *,
        clock: Clock,
        on_queued: Callable[[], None] = lambda: None,
        trust_poll_s: float = 1.0,
        name: str = "ax-worker",
    ) -> None:
        self._service = service
        self._clock = clock
        self._on_queued = on_queued
        self._trust_poll_s = trust_poll_s
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._items: list[tuple[float, int, Callable[[], None]]] = []
        self._seq = itertools.count()
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.ident: int | None = None

    # --- any thread ---------------------------------------------------------------------

    def submit(self, fn: Callable[[], None], delay_s: float = 0.0) -> None:
        due = self._now_s() + max(0.0, delay_s)
        with self._lock:  # held only for the push: the run-loop thread may call this
            heapq.heappush(self._items, (due, next(self._seq), fn))
        self._wake.set()

    def wake(self) -> None:
        """Run-loop safe: one ``Event.set``."""
        self._wake.set()

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stopping = True
        self._wake.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout_s)

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    # --- the worker thread --------------------------------------------------------------

    def _run(self) -> None:
        self.ident = threading.get_ident()
        while not self._stopping:
            self._wake.wait(self._wait_s())
            self._wake.clear()
            if self._stopping:
                return
            self.run_once()

    def run_once(self) -> int:
        """Run due items, then one service step (tests drive this directly)."""
        for fn in self._due_items():
            try:
                fn()
            except Exception as exc:
                WORKER_ERROR(log, stage="item", error=type(exc).__name__)
        try:
            queued = self._service.step()
        except Exception as exc:  # step() already contains frame errors; belt and braces
            WORKER_ERROR(log, stage="step", error=type(exc).__name__)
            return 0
        if queued:
            try:
                self._on_queued()
            except Exception as exc:
                WORKER_ERROR(log, stage="notify", error=type(exc).__name__)
        return queued

    def _due_items(self) -> list[Callable[[], None]]:
        now = self._now_s()
        out: list[Callable[[], None]] = []
        with self._lock:
            while self._items and self._items[0][0] <= now:
                out.append(heapq.heappop(self._items)[2])
        return out

    def _wait_s(self) -> float:
        now = self._now_s()
        wait = self._trust_poll_s
        with self._lock:
            if self._items:
                wait = min(wait, self._items[0][0] - now)
        due_ms = self._service.next_due_ms()
        if due_ms is not None:
            wait = min(wait, due_ms / 1000 - now)
        return max(0.0, wait)

    def _now_s(self) -> float:
        return self._clock.monotonic_ms() / 1000


class CropWorker:
    """Thread E (K8). Waits for a crop request and runs ``CropService.run_once`` until the
    queue is empty; each queued visual event calls ``on_ready`` (the bridge's ``notify``).
    It never touches the capture service's state."""

    def __init__(
        self,
        crops: CropService,
        *,
        on_ready: Callable[[], None] = lambda: None,
        idle_s: float = 1.0,
        name: str = "crop",
    ) -> None:
        self._crops = crops
        self._on_ready = on_ready
        self._idle_s = idle_s
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stopping = True
        self._crops.pending.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout_s)

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    def _run(self) -> None:
        while not self._stopping:
            self._crops.pending.wait(self._idle_s)
            while not self._stopping and self._crops.queued():
                self.run_once()

    def run_once(self) -> int:
        try:
            made = self._crops.run_once()
        except Exception as exc:  # run_once contains its own errors; belt and braces
            CROP_WORKER_ERROR(log, stage="run", error=type(exc).__name__)
            return 0
        if made:
            try:
                self._on_ready()
            except Exception as exc:
                CROP_WORKER_ERROR(log, stage="notify", error=type(exc).__name__)
        return made


class AsyncBridge:
    """Worker -> asyncio thread. ``notify`` is called on the worker after a step queued
    events (and on the crop thread after a crop was queued); at most one flush task runs,
    and a notify during it makes it go round again. With ``crops`` and ``store`` (K8) each
    round also puts the queued crops and publishes their ``visual`` events, after the text
    outbox and only while it is empty (K9a slice B).

    Events kept across an outage go out with the next notify: ``run_capture`` also notifies
    on each NATS reconnect and each heartbeat tick (K9a slice C), and ``drain`` at stop."""

    def __init__(
        self,
        service: CaptureService,
        publisher: RawPublisher,
        loop: asyncio.AbstractEventLoop,
        *,
        crops: CropService | None = None,
        store: CropStore | None = None,
    ) -> None:
        self._service = service
        self._publisher = publisher
        self._loop = loop
        self._crops = crops
        self._store = store
        self._task: asyncio.Task[None] | None = None
        self._again = False

    def notify(self) -> None:
        self._loop.call_soon_threadsafe(self._kick)

    async def drain(self) -> None:
        """Run a round now and wait until no round is running (the stop path; call on the
        loop). Never two rounds at once: during a round this asks for one more. A caller's
        timeout cancels only the wait, not the round."""
        self._kick()
        while self._task is not None and not self._task.done():
            await asyncio.shield(self._task)

    def _kick(self) -> None:
        if self._task is None or self._task.done():
            self._task = self._loop.create_task(self._drain())
        else:
            self._again = True

    def _text_pending(self) -> bool:
        """Read live before each visual event: a text event queued (or kept across an
        outage) holds the crops back until it is out (K9a slice B)."""
        return self._service.pending() > 0

    async def _drain(self) -> None:
        while True:
            self._again = False
            await self._service.flush(self._publisher)
            if self._crops is not None and self._store is not None:
                await self._crops.flush(
                    self._store, self._publisher, text_pending=self._text_pending
                )
            if not self._again:
                return


class LoopThread:
    """Thread C: an asyncio loop running in its own thread (K9 puts nats-py on it)."""

    def __init__(self, name: str = "asyncio") -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout_s)
        if not self._thread.is_alive():
            self.loop.close()


class CaptureRuntime:
    """The run-loop thread's entry points. Each one is a hand-off that returns at once."""

    def __init__(self, service: CaptureService, worker: Worker) -> None:
        self._service = service
        self._worker = worker

    def app_launched(self, app: AppInfo) -> None:
        self._worker.submit(partial(self._service.on_launch, app))

    def app_terminated(self, pid: int) -> None:
        self._worker.submit(partial(self._service.on_terminate, pid))

    def app_activated(self, pid: int, app: AppInfo | None = None) -> None:
        """``app``: a regular app, so the service can add one it does not know."""
        self.ax_notification(pid, "activate")
        if app is not None:
            self._worker.submit(partial(self._service.on_front, app))

    def app_in_front(self, pid: int) -> None:
        """Start-up seed: the app already in front (no event; E1 row 1.1)."""
        self.ax_notification(pid, SEED_FRONT)

    def ax_notification(self, pid: int, notification: str) -> None:
        """The AXObserver callback body: a bounded push and a wake."""
        self._service.signal(pid, notification)
        self._worker.wake()
