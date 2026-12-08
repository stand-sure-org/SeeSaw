"""Per-pid ``AXObserver``s (K6): made on the run-loop thread, subscribed from the worker.

DESIGN 3 (Rules) and 4 "Workers and quarantine as built":

- ``AXObserverCreate`` and adding its run-loop source are local (no IPC) and happen on the
  run-loop thread (``RunLoop.perform``).
- ``AXObserverAddNotification``/``RemoveNotification`` are Mach IPC to the target app. They
  run on the worker (``Scheduler.submit``), each right after
  ``AXUIElementSetMessagingTimeout(app, 0.1)`` on the very element they go to.
- **Live finding (K6, macOS 27, a ``SIGSTOP``-ped TextEdit):** both calls honour that
  timeout: 0.1 s gives about 103 ms, 0.5 s about 500 ms, 1.0 s about 1003 ms, then
  ``kAXErrorCannotComplete``. A fresh element with no timeout set waited 1.5 s. A blocked
  call releases the GIL (another thread ticking every 1 ms saw gaps of 1.3 ms at most).
  So no extra thread or deadline is needed around the call. A call that still runs far past
  its timeout (``AttachPolicy.overrun_s``) is given up on at once, in case a future macOS
  stops honouring it.
- The first failure stops that pid's attach (no 6 x 100 ms per hung app). A -25204 is
  retried after each of ``backoff_s`` (launching apps are often unresponsive); after the
  last retry the host gives up with ``observer_timeout`` (``on_failed``), and the service
  quarantines the pid.
- Error map: 0 and -25209 (already registered) mean subscribed, so a retry after a partial
  attach is idempotent; -25207/-25208 (unsupported) skip that notification, never fail the
  app; -25211 (API disabled) goes to the trust path at once, no retries. Any other error
  (-25200, -25202, a bridge exception) is an app that answered, not a hung one (PR #27
  review, as for frames): retried ``error_retries`` times (once: -25202 is common while an
  app launches), then given up with ``observer_error``. The service counts that and leaves
  the pid unobserved but not quarantined, so its ``activate`` frames still flow.
- A terminated app (``detach(pid, gone=True)``) gets no IPC: its observer is destroyed.

The notification callback runs on the run-loop thread and must stay under 5 ms (NFR-P3): it
only hands ``(pid, notification)`` to ``on_signal`` (the service's bounded queue plus an
``Event.set``), never reads AX, never logs, and never raises.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Protocol

from seesaw.capture.axreader import (
    AX_API_DISABLED,
    AX_CANNOT_COMPLETE,
    AX_NOT_IMPLEMENTED,
    AX_NOTIFICATION_ALREADY_REGISTERED,
    AX_NOTIFICATION_UNSUPPORTED,
    AX_SUCCESS,
    ElementRef,
)
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

NOTIFICATIONS = (
    "AXFocusedWindowChanged",
    "AXFocusedUIElementChanged",
    "AXTitleChanged",
    "AXSelectedTextChanged",
    "AXValueChanged",
    "AXWindowCreated",
)
"""Observed per app (DESIGN 3). The debouncer rate-limits ``AXValueChanged``."""

SUBSCRIBED = frozenset({AX_SUCCESS, AX_NOTIFICATION_ALREADY_REGISTERED})
UNSUPPORTED = frozenset({AX_NOTIFICATION_UNSUPPORTED, AX_NOT_IMPLEMENTED})

RETRY = EVENTS.define(
    4013,
    "capture_observer_retry",
    logging.INFO,
    "observer for pid {pid}: {notification} answered {code}; retry {attempt} in {delay_ms} ms",
)
GAVE_UP = EVENTS.define(
    4014,
    "capture_observer_gave_up",
    logging.WARNING,
    "observer for pid {pid} not attached: {reason} (code {code}, {elapsed_ms} ms)",
)
ATTACHED = EVENTS.define(
    4015,
    "capture_observer_attached",
    logging.DEBUG,
    "observer for pid {pid} attached: {subscribed} notifications, {unsupported} unsupported",
)


class NotifyApi(Protocol):
    """The HIServices calls the host makes from the worker (``PyObjCAxApi`` and the
    recording fake implement it, next to the reader's ``AxApi``)."""

    def application(self, pid: int) -> ElementRef: ...
    def set_timeout(self, ref: ElementRef, seconds: float) -> None: ...
    def add_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        """``AXObserverAddNotification`` -> AX error."""
        ...

    def remove_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        """``AXObserverRemoveNotification`` -> AX error."""
        ...


class ObserverFactory(Protocol):
    """Run-loop thread only, no IPC: ``AXObserverCreate`` + ``CFRunLoopAddSource``."""

    def create(self, pid: int, on_notification: Callable[[int, str], None]) -> object:
        """A new observer whose source is on this run loop; raises if it cannot be made."""
        ...

    def destroy(self, observer: object) -> None:
        """Remove its run-loop source and drop it (and its callback)."""
        ...


class RunLoop(Protocol):
    def perform(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the run-loop thread soon. Callable from any thread."""
        ...


class Scheduler(Protocol):
    def submit(self, fn: Callable[[], None], delay_s: float = 0.0) -> None:
        """Run ``fn`` on the worker after ``delay_s``. Callable from any thread."""
        ...


@dataclass(frozen=True, slots=True)
class AttachPolicy:
    timeout_s: float = 0.1
    """Messaging timeout set before each add/remove (DESIGN 3)."""
    backoff_s: tuple[float, ...] = (0.25, 0.5, 1.0)
    """Delay before each retry; after the last, give up (the service quarantines)."""
    overrun_s: float = 0.5
    """A call that runs this much past its timeout is not trusted to honour it: give up."""
    error_retries: int = 1
    """Retries for an error that is not -25204 (the app answered), within ``backoff_s``;
    then give up with ``observer_error`` (no quarantine). It is attached again only on a
    relaunch or a trust restore, never in a loop."""


@dataclass(slots=True)
class _Observer:
    generation: int
    observer: object | None = None
    app: ElementRef | None = None
    subscribed: set[str] = field(default_factory=set)
    unsupported: set[str] = field(default_factory=set)
    attempt: int = 0
    error_attempts: int = 0
    attached: bool = False


class AxObserverHost:
    """Implements ``ports.ObserverHost``. ``attach``/``detach`` and every IPC run on the
    worker; ``connect`` before the first attach."""

    def __init__(
        self,
        api: NotifyApi,
        factory: ObserverFactory,
        runloop: RunLoop,
        scheduler: Scheduler,
        *,
        policy: AttachPolicy = AttachPolicy(),
        clock: Callable[[], float] = time.monotonic,
        notifications: tuple[str, ...] = NOTIFICATIONS,
    ) -> None:
        self._api = api
        self._factory = factory
        self._runloop = runloop
        self._scheduler = scheduler
        self._policy = policy
        self._clock = clock
        self._notifications = notifications
        self._state: dict[int, _Observer] = {}
        self._generation = 0
        self._on_signal: Callable[[int, str], None] = lambda pid, name: None
        self._on_failed: Callable[[int, str], None] = lambda pid, reason: None
        self.stats: Counter[str] = Counter()

    def connect(
        self, on_signal: Callable[[int, str], None], on_failed: Callable[[int, str], None]
    ) -> None:
        """``on_signal(pid, notification)`` runs on the run-loop thread (keep it cheap);
        ``on_failed(pid, reason)`` on the worker."""
        self._on_signal = on_signal
        self._on_failed = on_failed

    def attached(self) -> frozenset[int]:
        """Pids with every supported notification subscribed."""
        return frozenset(pid for pid, st in self._state.items() if st.attached)

    # --- worker: the ObserverHost port --------------------------------------------------

    def attach(self, pid: int) -> None:
        old = self._state.get(pid)
        if old is not None:
            self.detach(pid)
        self._generation += 1
        gen = self._generation
        self._state[pid] = _Observer(gen)
        self._runloop.perform(partial(self._create, pid, gen))

    def detach(self, pid: int, *, gone: bool = False) -> None:
        st = self._state.pop(pid, None)
        if st is None or st.observer is None:
            return  # creation still pending: ``_created`` sees the stale generation
        if not gone and st.app is not None:
            self._unsubscribe(st)
        self._runloop.perform(partial(self._factory.destroy, st.observer))

    # --- run-loop thread ----------------------------------------------------------------

    def _create(self, pid: int, gen: int) -> None:
        try:
            observer: object | None = self._factory.create(pid, self._notify)
        except Exception:
            observer = None
        self._scheduler.submit(partial(self._created, pid, gen, observer))

    def _notify(self, pid: int, name: str) -> None:
        """The AX callback body (run-loop thread, <= 5 ms): hand off, never raise."""
        with contextlib.suppress(Exception):  # nothing may escape into the run loop
            self._on_signal(pid, name)

    # --- worker -------------------------------------------------------------------------

    def _created(self, pid: int, gen: int, observer: object | None) -> None:
        st = self._state.get(pid)
        if st is None or st.generation != gen:  # detached (or re-attached) meanwhile
            if observer is not None:
                self._runloop.perform(partial(self._factory.destroy, observer))
            return
        if observer is None:
            self._state.pop(pid, None)
            self._give_up(pid, "observer_create", None, 0.0)
            return
        st.observer = observer
        try:
            st.app = self._api.application(pid)
        except Exception:
            self._drop(pid, st)
            self._give_up(pid, "observer_create", None, 0.0)
            return
        self._subscribe(pid, gen)

    def _subscribe(self, pid: int, gen: int) -> None:
        st = self._state.get(pid)
        if st is None or st.generation != gen or st.observer is None or st.app is None:
            return
        timeout = self._policy.timeout_s
        for name in self._notifications:
            if name in st.subscribed or name in st.unsupported:
                continue
            started = self._clock()
            try:
                self._api.set_timeout(st.app, timeout)
                err = self._api.add_notification(st.observer, st.app, name)
            except Exception:
                err = None
            elapsed = self._clock() - started
            if elapsed > timeout + self._policy.overrun_s:
                self._drop(pid, st)
                self._give_up(pid, "observer_overrun", err, elapsed)
                return
            if err in SUBSCRIBED:
                st.subscribed.add(name)
                continue
            if err in UNSUPPORTED:
                st.unsupported.add(name)
                continue
            if err == AX_API_DISABLED:
                self._drop(pid, st)
                self._give_up(pid, "api_disabled", err, elapsed)
                return
            unresponsive = err == AX_CANNOT_COMPLETE
            if st.attempt < len(self._policy.backoff_s) and (
                unresponsive or st.error_attempts < self._policy.error_retries
            ):
                delay = self._policy.backoff_s[st.attempt]
                st.attempt += 1
                if not unresponsive:
                    st.error_attempts += 1
                self.stats["retry"] += 1
                RETRY(
                    log,
                    pid=pid,
                    notification=name,
                    code=err,
                    attempt=st.attempt,
                    delay_ms=round(delay * 1000),
                )
                self._scheduler.submit(partial(self._subscribe, pid, gen), delay)
                return
            self._drop(pid, st)
            self._give_up(
                pid, "observer_timeout" if unresponsive else "observer_error", err, elapsed
            )
            return
        st.attached = True
        self.stats["attached"] += 1
        ATTACHED(log, pid=pid, subscribed=len(st.subscribed), unsupported=len(st.unsupported))

    def _unsubscribe(self, st: _Observer) -> None:
        if st.app is None:
            return
        for name in sorted(st.subscribed):
            try:
                self._api.set_timeout(st.app, self._policy.timeout_s)
                err = self._api.remove_notification(st.observer, st.app, name)
            except Exception:
                return
            if err == AX_CANNOT_COMPLETE:
                return  # a hung app: stop here, destroying the observer ends the rest

    def _drop(self, pid: int, st: _Observer) -> None:
        self._state.pop(pid, None)
        if st.observer is not None:
            self._runloop.perform(partial(self._factory.destroy, st.observer))

    def _give_up(self, pid: int, reason: str, code: int | None, elapsed: float) -> None:
        self.stats[reason] += 1
        GAVE_UP(log, pid=pid, reason=reason, code=code, elapsed_ms=round(elapsed * 1000))
        self._on_failed(pid, reason)
