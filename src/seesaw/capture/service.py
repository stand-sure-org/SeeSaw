"""The capture core (K1): signals -> debounce -> guards -> adapter -> scrub -> bounded outbox.

Threading (K6 wires it): ``signal`` is the only call made from the run-loop thread; it pushes
to a bounded drop-oldest queue and returns. ``on_launch``/``on_terminate``/``set_denylist``/
``step`` run on the AX worker thread, one at a time. ``flush`` runs on the asyncio thread and
only touches the outbox, which is a thread-safe bounded queue.

Privacy order per frame (DESIGN 5; every drop counts its reason, metadata only):
  before extraction: denylist -> secure input -> (prepare once) -> secure field
  after extraction:  secure field -> private window -> scrub + build -> secure input (last)
A denylisted app gets no observer and no reader calls at all; under secure input the reader
is not touched either (no ``prepare``, no secure-field check).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from typing import NoReturn

from seesaw.capture.build import Built, InvalidEvent, Limits, ScrubFailed, build_raw_event
from seesaw.capture.debounce import Burst, Debouncer
from seesaw.capture.ports import (
    AdapterResolver,
    AppInfo,
    AxFrame,
    AxFrames,
    AxReader,
    Clock,
    IdFactory,
    ObserverHost,
    RawPublisher,
    Scrubber,
    SecureField,
    SecureInput,
)
from seesaw.capture.queues import BoundedQueue
from seesaw.contracts.models import EventType
from seesaw.log import EVENTS
from seesaw.privacy.denylist import Denylist

log = logging.getLogger(__name__)

DROPPED = EVENTS.define(
    4001,
    "capture_dropped",
    logging.INFO,
    "frame for pid {pid} ({bundle_id}) dropped: {reason}",
)
QUEUED = EVENTS.define(
    4002,
    "capture_queued",
    logging.DEBUG,
    "raw event {raw_id} queued ({event_type}, debounced from {debounced_from})",
)
EXTRACT_FAILED = EVENTS.define(
    4003,
    "capture_extract_failed",
    logging.WARNING,
    "adapter for {bundle_id} (pid {pid}) failed in {stage} ({error})",
)
PUBLISH_FAILED = EVENTS.define(
    4004,
    "capture_publish_failed",
    logging.WARNING,
    "raw event {raw_id} publish failed ({error}); dropped",
)
OBSERVER_FAILED = EVENTS.define(
    4005,
    "capture_observer_failed",
    logging.WARNING,
    "observer {op} for pid {pid} ({bundle_id}) failed ({error})",
)

FOCUS_SIGNALS = frozenset(
    {
        "activate",
        "AXApplicationActivated",
        "AXFocusedWindowChanged",
        "AXFocusedUIElementChanged",
        "AXMainWindowChanged",
        "AXTitleChanged",
        "AXWindowCreated",
    }
)
SELECTION_SIGNALS = frozenset({"AXSelectedTextChanged"})


def event_type_of(kinds: frozenset[str]) -> EventType:
    """A burst with any focus change is ``focus``; else any selection change is ``selection``;
    everything else (``AXValueChanged``, unknown notifications) is ``content``."""
    if kinds & FOCUS_SIGNALS:
        return "focus"
    if kinds & SELECTION_SIGNALS:
        return "selection"
    return "content"


@dataclass(frozen=True, slots=True)
class CaptureConfig:
    trailing_ms: float = 200
    max_wait_ms: float = 1000
    signal_queue: int = 1024
    outbox: int = 256
    limits: Limits = Limits()  # noqa: RUF009 - frozen dataclass, safe as a default


@dataclass(frozen=True, slots=True)
class _Signal:
    pid: int
    kind: str
    at_ms: float


class _Drop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CaptureService:
    def __init__(
        self,
        *,
        reader: AxReader,
        adapters: AdapterResolver,
        observers: ObserverHost,
        scrubber: Scrubber,
        clock: Clock,
        secure_input: SecureInput,
        secure_field: SecureField,
        new_id: IdFactory,
        denylist: Denylist,
        config: CaptureConfig = CaptureConfig(),
        frames: AxFrames | None = None,
    ) -> None:
        """``frames`` (K5) starts one AX frame per capture. Each AX use in it (prepare, the
        secure-field guard before and after the extraction, the extraction) gets a fresh
        reader, so a spent extraction cannot fail the guard after it, but all share the
        frame's deadline, and only the guard after may use the reserve kept for it. Without
        ``frames``, ``reader`` serves every use."""
        self._reader = reader
        self._frames = frames
        self._adapters = adapters
        self._observers = observers
        self._scrubber = scrubber
        self._clock = clock
        self._secure_input = secure_input
        self._secure_field = secure_field
        self._new_id = new_id
        self._denylist = denylist
        self._config = config
        self._signals: BoundedQueue[_Signal] = BoundedQueue(config.signal_queue)
        self._outbox: BoundedQueue[Built] = BoundedQueue(config.outbox)
        self._debouncer = Debouncer(config.trailing_ms, config.max_wait_ms)
        self._apps: dict[int, AppInfo] = {}
        self._observed: set[int] = set()
        self._prepared: set[int] = set()
        self._counters: Counter[str] = Counter()

    # --- run-loop thread ----------------------------------------------------------------------

    def signal(self, pid: int, notification: str) -> None:
        """Record an AX/NSWorkspace notification. Cheap and non-blocking (NFR-P3)."""
        self._signals.push(_Signal(pid, notification, self._clock.monotonic_ms()))

    # --- worker thread ------------------------------------------------------------------------

    def on_launch(self, app: AppInfo) -> None:
        if app.pid in self._apps:  # missed terminate (recycled pid, lost notification)
            self.on_terminate(app.pid)
        self._apps[app.pid] = app
        self._prepared.discard(app.pid)
        if app.bundle_id not in self._denylist:
            self._attach(app)

    def on_terminate(self, pid: int) -> None:
        app = self._apps.pop(pid, None)
        self._debouncer.forget(pid)
        self._prepared.discard(pid)
        if app is not None and pid in self._observed:
            self._detach(app)

    def set_denylist(self, denylist: Denylist) -> None:
        """Hot reload (FR-022): detach newly denylisted apps, attach newly allowed ones."""
        self._denylist = denylist
        for app in list(self._apps.values()):
            denied = app.bundle_id in denylist
            if denied:
                self._debouncer.forget(app.pid)
                if app.pid in self._observed:
                    self._detach(app)
            elif app.pid not in self._observed:
                self._attach(app)

    def step(self) -> int:
        """Drain signals into the debouncer and capture every due burst. Returns events queued."""
        for s in self._signals.drain():
            app = self._apps.get(s.pid)
            if app is None:
                self._counters["unknown_app"] += 1
            elif app.bundle_id in self._denylist:
                self._counters["denylist"] += 1  # per signal, not logged: no work for these
            else:
                self._debouncer.signal(s.pid, s.kind, s.at_ms)
        queued = 0
        for burst in self._debouncer.due(self._clock.monotonic_ms()):
            self._counters["debounced"] += burst.count - 1
            app = self._apps.get(burst.key)
            if app is None:
                self._counters["unknown_app"] += 1
                continue
            try:
                built = self._capture(app, burst)
            except _Drop as drop:
                self._drop(app, drop.reason)
                continue
            except Exception as exc:  # a bug must not lose the other popped bursts
                EXTRACT_FAILED(
                    log,
                    bundle_id=app.bundle_id[:128],
                    pid=app.pid,
                    stage="capture",
                    error=type(exc).__name__,
                )
                self._drop(app, "capture_error")
                continue
            self._outbox.push(built)
            self._counters["queued"] += 1
            QUEUED(
                log,
                raw_id=built.id,
                event_type=built.subject.rsplit(".", 1)[-1],
                debounced_from=burst.count,
            )
            queued += 1
        return queued

    def next_due_ms(self) -> float | None:
        """Monotonic time of the next debounce deadline, for the worker's wait (K6)."""
        return self._debouncer.next_due_ms()

    # --- asyncio thread -----------------------------------------------------------------------

    async def flush(self, publisher: RawPublisher) -> int:
        """Publish everything in the outbox. A failed publish is counted and dropped (K9 adds
        reconnect handling); the outbox stays bounded either way."""
        sent = 0
        while (built := self._outbox.pop()) is not None:
            try:
                await publisher.publish(built.subject, built.data, built.id)
            except Exception as exc:
                self._counters["publish_error"] += 1
                PUBLISH_FAILED(log, raw_id=built.id, error=type(exc).__name__)
                continue
            self._counters["published"] += 1
            sent += 1
        return sent

    def counters(self) -> Counter[str]:
        """A snapshot of event and drop counts by reason (DESIGN 11), for heartbeats."""
        out = Counter(self._counters)
        out["queue_overflow"] = self._signals.overflow
        out["outbox_overflow"] = self._outbox.overflow
        return out

    # --- internals ----------------------------------------------------------------------------

    def _capture(self, app: AppInfo, burst: Burst) -> Built:
        pid = app.pid
        if app.bundle_id in self._denylist:
            raise _Drop("denylist")
        self._guard(app, "secure_input")
        frame = None if self._frames is None else self._frames()  # after the cheap checks
        try:
            adapter = self._adapters(app.bundle_id)
            if pid not in self._prepared:
                adapter.prepare(self._ax(frame), pid)
                self._prepared.add(pid)
        except Exception as exc:
            self._extract_failed(app, "prepare", exc)
        self._guard(app, "secure_field", frame)

        started = self._clock.monotonic_ms()
        try:
            extraction = adapter.extract(self._ax(frame), pid)
        except Exception as exc:
            self._extract_failed(app, "extract", exc)
        elapsed_ms = max(0, round(self._clock.monotonic_ms() - started))

        if extraction is None:
            raise _Drop("no_extraction")
        self._guard(app, "secure_field", frame, closing=True)
        if extraction.private:
            raise _Drop("private_window")
        if extraction.unsupported_browser:
            raise _Drop("unsupported_browser")
        ts_ms = self._clock.now_ms()
        try:
            built = build_raw_event(
                event_id=self._new_id(ts_ms),
                ts_ms=ts_ms,
                event_type=event_type_of(burst.kinds),
                app=app,
                adapter=adapter,
                extraction=extraction,
                scrubber=self._scrubber,
                debounced_from=burst.count,
                elapsed_ms=elapsed_ms,
                limits=self._config.limits,
            )
        except ScrubFailed:
            raise _Drop("scrub_error") from None
        except InvalidEvent:
            raise _Drop("invalid_event") from None
        self._guard(app, "secure_input")  # may have turned on during the extraction (DESIGN 5)
        return built

    def _guard(
        self, app: AppInfo, reason: str, frame: AxFrame | None = None, *, closing: bool = False
    ) -> None:
        """Drop the frame if the guard is up. A guard that raises counts as up (fail closed):
        the frame is dropped under the guard's own reason and ``guard_error`` is counted."""
        try:
            up = (
                self._secure_input()
                if reason == "secure_input"
                else self._secure_field(self._ax(frame, closing=closing), app.pid)
            )
        except Exception as exc:
            self._counters["guard_error"] += 1
            EXTRACT_FAILED(
                log,
                bundle_id=app.bundle_id[:128],
                pid=app.pid,
                stage=reason,
                error=type(exc).__name__,
            )
            up = True
        if up:
            raise _Drop(reason)

    def _ax(self, frame: AxFrame | None, *, closing: bool = False) -> AxReader:
        return self._reader if frame is None else frame.reader(closing=closing)

    def _extract_failed(self, app: AppInfo, stage: str, exc: Exception) -> NoReturn:
        EXTRACT_FAILED(
            log, bundle_id=app.bundle_id[:128], pid=app.pid, stage=stage, error=type(exc).__name__
        )
        raise _Drop("extract_error") from None

    def _drop(self, app: AppInfo, reason: str) -> None:
        self._counters[reason] += 1
        DROPPED(log, pid=app.pid, bundle_id=app.bundle_id[:128], reason=reason)

    def _attach(self, app: AppInfo) -> None:
        try:
            self._observers.attach(app.pid)
        except Exception as exc:
            self._counters["observer_error"] += 1
            OBSERVER_FAILED(
                log,
                op="attach",
                pid=app.pid,
                bundle_id=app.bundle_id[:128],
                error=type(exc).__name__,
            )
            return
        self._observed.add(app.pid)

    def _detach(self, app: AppInfo) -> None:
        self._observed.discard(app.pid)
        try:
            self._observers.detach(app.pid)
        except Exception as exc:
            self._counters["observer_error"] += 1
            OBSERVER_FAILED(
                log,
                op="detach",
                pid=app.pid,
                bundle_id=app.bundle_id[:128],
                error=type(exc).__name__,
            )
