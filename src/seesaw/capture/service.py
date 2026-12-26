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
import threading
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn

from seesaw.capture.build import Built, InvalidEvent, Limits, ScrubFailed, build_raw_event
from seesaw.capture.crops import CROP_HEALTH, UNVERIFIED_ADAPTERS, CropConfig
from seesaw.capture.debounce import Burst, Debouncer
from seesaw.capture.ports import (
    AdapterResolver,
    AppInfo,
    AxFrame,
    AxFrames,
    AxReader,
    AxTrouble,
    Clock,
    CropRequest,
    CropSink,
    Extraction,
    IdFactory,
    ObserverHost,
    PublishDeferred,
    RawPublisher,
    Scrubber,
    SecureField,
    SecureInput,
    Trusted,
    TrustProbe,
    WindowLocator,
    deferred_cause,
)
from seesaw.capture.queues import BoundedQueue
from seesaw.contracts.models import EventType
from seesaw.log import EVENTS
from seesaw.privacy.denylist import Denylist

log = logging.getLogger(__name__)

DROPPED = EVENTS.define(
    4001,
    "capture_dropped",
    logging.DEBUG,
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
QUARANTINED = EVENTS.define(
    4010,
    "capture_quarantined",
    logging.WARNING,
    "pid {pid} ({bundle_id}) quarantined for {seconds} s: {reason}",
)
QUARANTINE_LIFTED = EVENTS.define(
    4011,
    "capture_quarantine_lifted",
    logging.INFO,
    "pid {pid} ({bundle_id}) out of quarantine",
)
TRUST_CHANGED = EVENTS.define(
    4012,
    "capture_trust_changed",
    logging.WARNING,
    "Accessibility trust {state}: observing {observing} apps",
)
APP_FOUND_LATE = EVENTS.define(
    4050,
    "capture_app_found_late",
    logging.INFO,
    "pid {pid} ({bundle_id}) came to the front but was not in the list of running apps; added",
)

PUBLISH_DEFERRED = EVENTS.define(
    4030,
    "capture_publish_deferred",
    logging.DEBUG,
    "raw event {raw_id} not sent yet ({error}: {cause}); {pending} kept in memory for a retry",
)
"""K9a slice B (AC7.3): a transient publish failure. The event stays at the head of the
outbox; ``cause`` is the transient exception's type name, never the event."""

NO_ANSWER = EVENTS.define(
    4017,
    "capture_no_answer",
    logging.DEBUG,
    "frame for pid {pid} ({bundle_id}) got no answer: {counter} ({reason}, "
    "{nodes_visited} nodes, {slow_calls} slow calls, code {code})",
)
"""K6: why a frame dropped as ``ax_timeout``, ``ax_budget`` or ``ax_error``. Metadata only:
never an attribute value, title or text."""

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
SEED_FRONT = "front"
"""Start-up seed: the app in front when capture starts. Sets the front app, no event."""
FRONT_SIGNALS = frozenset({"activate", SEED_FRONT})
"""E1 row 1.1: apps notify while in the background (a table refreshing every second, a web
view moving focus inside a page). Only the app named by the latest NSWorkspace activation
(or the seed) is captured; other apps' signals and bursts count as ``background``. Until the
front app is known (no seed yet), signals pass as before."""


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
    quarantine_s: float = 30.0
    """How long a pid is left alone (no frames, no reader calls) once quarantined (K6)."""
    quarantine_after: int = 2
    """Consecutive ``ax_timeout`` frames that quarantine a pid (K6). A frame that gets a
    trustworthy answer in between resets the count."""
    trust_probe_s: float = 1.0
    """While revoked: how often one bounded real AX read checks for a restore (K6)."""
    trust_check_s: float = 5.0
    """While trusted: how often that read checks for a revoke on an idle desktop (K6)."""
    latency_samples: int = 1024
    """Focus-settled to published latencies kept for ``latency_ms()`` (NFR-P1)."""
    crops: CropConfig = CropConfig()  # noqa: RUF009 - frozen dataclass, safe as a default
    """K8: ``crops.enabled`` (default **false**) and the per-app rate limit. The service does
    not read it; K9 hands it to the ``CropService`` it passes as ``crops``."""


@dataclass(frozen=True, slots=True)
class _Signal:
    pid: int
    kind: str
    at_ms: float


@dataclass(frozen=True, slots=True)
class _Captured:
    built: Built
    extraction: Extraction
    adapter_id: str
    window_id: int | None = None
    """The focused window's id for a crop request (issue #43), resolved in the frame."""


@dataclass(frozen=True, slots=True)
class _Queued:
    built: Built
    settled_ms: float
    """Monotonic time of the burst's last signal: focus settled (NFR-P1)."""
    app: AppInfo
    """Whose event: ``flush`` re-checks the live denylist (issue #42)."""


class _Drop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


AX_TIMEOUT = "ax_timeout"
"""The app did not answer (-25204, or the deadline ran out with slow calls): a strike."""
UNRESPONSIVE_ATTACH = frozenset({"observer_timeout", "observer_overrun"})
"""Observer give-up reasons that quarantine (K6, PR #27 review)."""
AX_BUDGET = "ax_budget"
"""A big tree read quickly ran out the node budget or the deadline: dropped, no strike."""
AX_ERROR = "ax_error"
"""The app answered with an AX error (``kAXErrorFailure`` on ``AXSubrole``, an element
that went away): dropped, no strike."""
_UNKNOWN = AxTrouble(reason="ax_error", unresponsive=False, nodes=0, slow_calls=0, code=None)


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
        trusted: Trusted | None = None,
        trust_probe: TrustProbe | None = None,
        crops: CropSink | None = None,
        window_of: WindowLocator | None = None,
        on_published: Callable[[str], None] | None = None,
    ) -> None:
        """``frames`` (K5) starts one AX frame per capture. Each AX use in it (prepare, the
        secure-field guard before and after the extraction, the extraction) gets a fresh
        reader, so a spent extraction cannot fail the guard after it, but all share the
        frame's deadline, and only the guard after may use the reserve kept for it. Without
        ``frames``, ``reader`` serves every use.

        ``trusted`` (K6) reads the Accessibility grant. While it is False no frame is
        captured (``permission_missing``), observers are detached, and nothing is
        quarantined; ``poll_trust`` (each ``step``) re-attaches when it comes back.

        ``crops`` (K8) is asked for a crop after a ``degraded``/``empty`` frame's text event
        is queued, and never for a dropped frame; without it there is no crop path.

        ``window_of`` (issue #43) resolves the focused window's ``CGWindowID`` in the same
        frame, after the guard after the extraction (so it never spends that guard's
        reserve), only for a frame that will ask for a crop. Without it a request has no
        ``window_id``, so no crop.

        ``on_published`` (FR-028) gets the bundle id of each published text event, on the
        flushing thread."""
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
        self._trusted_fn = trusted
        self._probe = trust_probe
        self._crops = crops
        self._window_of = window_of
        self._on_published = on_published
        self._next_probe_ms = 0.0
        self._probe_turn = 0
        self._revoked_by = ""
        self._signals: BoundedQueue[_Signal] = BoundedQueue(config.signal_queue)
        self._outbox: BoundedQueue[_Queued] = BoundedQueue(config.outbox)
        self._debouncer = Debouncer(config.trailing_ms, config.max_wait_ms)
        self._apps: dict[int, AppInfo] = {}
        self._observed: set[int] = set()
        self._prepared: set[int] = set()
        self._counters: Counter[str] = Counter()
        self._strikes: dict[int, int] = {}
        self._front_pending: int | None = None  # written by signal() (run-loop thread)
        self._front: int | None = None  # the frontmost pid for this step (worker thread)
        self._quarantine: dict[int, float] = {}
        """pid -> monotonic ms its quarantine ends."""
        self._trusted = True
        self._latency: deque[float] = deque(maxlen=config.latency_samples)
        self._latency_lock = threading.Lock()

    # --- run-loop thread ----------------------------------------------------------------------

    def signal(self, pid: int, notification: str) -> None:
        """Record an AX/NSWorkspace notification. Cheap and non-blocking (NFR-P3)."""
        if notification in FRONT_SIGNALS:
            # Outside the drop-oldest queue (PR #54 review): a storm from a busy app must not
            # evict the switch and mute the app in front. One attribute write, GIL-atomic.
            self._front_pending = pid
            if notification == SEED_FRONT:
                return  # the seed is no event
        self._signals.push(_Signal(pid, notification, self._clock.monotonic_ms()))

    # --- worker thread ------------------------------------------------------------------------

    def on_launch(self, app: AppInfo) -> None:
        if app.pid in self._apps:  # missed terminate (recycled pid, lost notification)
            self.on_terminate(app.pid)
        self._apps[app.pid] = app
        self._prepared.discard(app.pid)
        if app.bundle_id not in self._denylist and self._trusted:
            self._attach(app)

    def on_front(self, app: AppInfo) -> None:
        """A regular app came to the front. One that is not known (its launch was missed, or a
        stray terminate removed it) is added now: before this, every switch to it was dropped
        as ``unknown_app`` until capture restarted (Zellij's app, 2026-12-26).

        Its ``activate`` may already have been drained and dropped, so it is pushed again: past
        ``signal()``, because the front may have moved on since."""
        known = self._apps.get(app.pid)
        if known is not None and known.bundle_id == app.bundle_id:
            return
        self.on_launch(app)
        self._signals.push(_Signal(app.pid, "activate", self._clock.monotonic_ms()))
        if app.bundle_id not in self._denylist:
            APP_FOUND_LATE(log, pid=app.pid, bundle_id=app.bundle_id[:128])

    def on_terminate(self, pid: int) -> None:
        app = self._apps.pop(pid, None)
        self._debouncer.forget(pid)
        self._prepared.discard(pid)
        self._strikes.pop(pid, None)
        self._quarantine.pop(pid, None)
        if app is not None and pid in self._observed:
            self._detach(app, gone=True)

    def set_denylist(self, denylist: Denylist) -> None:
        """Hot reload (FR-022): detach newly denylisted apps, attach newly allowed ones."""
        self._denylist = denylist
        for app in list(self._apps.values()):
            denied = app.bundle_id in denylist
            if denied:
                self._debouncer.forget(app.pid)
                if app.pid in self._observed:
                    self._detach(app)
            elif self._attachable(app):
                self._attach(app)

    def set_observers(self, observers: ObserverHost) -> None:
        """Late wiring (K6): the observer host needs the worker, which needs the service.
        Call before the first ``on_launch``."""
        self._observers = observers

    def observer_failed(self, pid: int, reason: str) -> None:
        """The observer host gave up attaching ``pid``. Only an unresponsive app
        (``observer_timeout``, ``observer_overrun``) is quarantined; it is attached again
        when the quarantine ends (K6). Any other reason (``observer_error``: the app answered
        an AX error; ``observer_create``) is counted and the pid is left unobserved but not
        quarantined: its ``activate`` frames still flow, and the reader's ``ax_error`` path
        handles them. It is attached again on a relaunch or a trust restore (PR #27 review)."""
        self._observed.discard(pid)
        if reason == "api_disabled":  # the grant is gone (-25211): not the app's fault
            self._set_trusted(False, "api")
            return
        app = self._apps.get(pid)
        if app is None:
            return
        self._counters[reason] += 1
        if reason not in UNRESPONSIVE_ATTACH:
            return
        if self.poll_trust():  # a revoked grant answers like a hung app: not the app's fault
            self._quarantine_pid(app, reason)

    def poll_trust(self) -> bool:
        """Read the Accessibility grant (AC7.5) and act on a change: on revoke, detach every
        observer (no IPC) and forget pending bursts; on restore, clear quarantines and attach
        again, without a restart. Returns the current state.

        ``AXIsProcessTrusted()`` is believed only when it says False: in a running process
        it stays True through a revoke and a restore (owner probes, 2026-12-08), while real
        AX calls answer -25211 at once and recover within a second. So the real signal is a
        bounded probe read, rate-limited to ``trust_check_s``/``trust_probe_s``."""
        if self._trusted_fn is None:
            hint = True
        else:
            try:
                hint = bool(self._trusted_fn())
            except Exception:
                hint = False  # cannot tell: fail closed, capture nothing
        if not hint:
            self._set_trusted(False, "hint")
            return False
        now = self._clock.monotonic_ms()
        if self._probe is None:
            if not self._trusted and (self._revoked_by == "hint" or now >= self._next_probe_ms):
                self._set_trusted(True)  # no probe: retry; a -25211 revokes again
            return self._trusted
        if now < self._next_probe_ms:
            return self._trusted
        interval = self._config.trust_check_s if self._trusted else self._config.trust_probe_s
        self._next_probe_ms = now + interval * 1000
        target = self._probe_target()
        if target is None:
            if not self._trusted and self._revoked_by == "hint":
                self._set_trusted(True)  # nothing to probe: the hint is all there is
            return self._trusted
        try:
            result = self._probe(target)
        except Exception:
            result = "unknown"
        if result == "revoked":
            self._set_trusted(False, "api")
        elif result == "trusted" and not self._trusted:
            self._set_trusted(True)
        return self._trusted

    def _probe_target(self) -> int | None:
        """A tracked app that is not denylisted (or nameless) or quarantined, in turn."""
        pids = sorted(
            a.pid
            for a in self._apps.values()
            if a.pid > 0
            and a.bundle_id
            and a.bundle_id not in self._denylist
            and a.pid not in self._quarantine
        )
        if not pids:
            return None
        self._probe_turn += 1
        return pids[self._probe_turn % len(pids)]

    def _set_trusted(self, trusted: bool, by: str = "") -> None:
        if trusted == self._trusted:
            return
        self._trusted = trusted
        now = self._clock.monotonic_ms()
        if not trusted:
            self._revoked_by = by
            self._next_probe_ms = now + self._config.trust_probe_s * 1000
            self._counters["trust_revoked"] += 1
            for app in list(self._apps.values()):
                self._debouncer.forget(app.pid)
                self._prepared.discard(app.pid)
                if app.pid in self._observed:
                    self._detach(app, gone=True)
            TRUST_CHANGED(log, state=f"revoked ({by})", observing=0)
            return
        self._revoked_by = ""
        self._next_probe_ms = now + self._config.trust_check_s * 1000
        self._counters["trust_restored"] += 1
        self._strikes.clear()
        self._quarantine.clear()
        for app in list(self._apps.values()):
            if self._attachable(app):
                self._attach(app)
        TRUST_CHANGED(log, state="restored", observing=len(self._observed))

    def step(self) -> int:
        """Drain signals into the debouncer and capture every due burst. Returns events queued."""
        trusted = self.poll_trust()
        now = self._clock.monotonic_ms()
        self._lift_quarantines(now)
        signals = self._signals.drain()
        # After the drain (PR #54 re-review): signal() writes the pending front before it
        # pushes, so every activate in this batch already has its pid visible here.
        self._front = self._front_pending
        for s in signals:
            if self._front is not None and s.pid != self._front:
                self._counters["background"] += 1  # E1 1.1: only the front app is captured
                continue
            app = self._apps.get(s.pid)
            if app is None:
                self._counters["unknown_app"] += 1
            elif app.bundle_id in self._denylist:
                self._counters["denylist"] += 1  # per signal, not logged: no work for these
            elif not trusted:
                self._counters["permission_missing"] += 1
            elif s.pid in self._quarantine:
                self._counters["quarantined"] += 1
            else:
                self._debouncer.signal(s.pid, s.kind, s.at_ms)
        queued = 0
        for burst in self._debouncer.due(self._clock.monotonic_ms()):
            self._counters["debounced"] += burst.count - 1
            if self._front is not None and burst.key != self._front:
                self._counters["background"] += 1  # lost the front before it was due
                continue
            app = self._apps.get(burst.key)
            if app is None:
                self._counters["unknown_app"] += 1
                continue
            try:
                captured = self._capture(app, burst)
            except _Drop as drop:
                self._drop(app, drop.reason)
                self._strike(app, drop.reason)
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
            self._strikes.pop(app.pid, None)
            built = captured.built
            self._outbox.push(_Queued(built, burst.last_ms, app))
            self._counters["queued"] += 1
            self._counters["redactions"] += built.redactions  # AC7.2, counted when queued
            QUEUED(
                log,
                raw_id=built.id,
                event_type=built.subject.rsplit(".", 1)[-1],
                debounced_from=burst.count,
            )
            queued += 1
            self._ask_for_crop(app, captured)  # after the text event is queued (K8)
        return queued

    def _ask_for_crop(self, app: AppInfo, captured: _Captured) -> None:
        """AC4.1 (a): only a frame with no usable text asks; the crop worker re-checks every
        condition. A sink that raises is counted and never touches the text event."""
        ex = captured.extraction
        if self._crops is None or ex.health not in CROP_HEALTH:
            return
        try:
            self._crops(
                CropRequest(
                    pid=app.pid,
                    bundle_id=app.bundle_id,
                    adapter_id=captured.adapter_id,
                    health=ex.health,
                    private=ex.private,
                    title=ex.title,
                    raw_id=captured.built.id,
                    raw=captured.built.data,
                    requested_ms=self._clock.monotonic_ms(),
                    window_id=captured.window_id,
                )
            )
        except Exception as exc:
            self._counters["crop_request_error"] += 1
            EXTRACT_FAILED(
                log,
                bundle_id=app.bundle_id[:128],
                pid=app.pid,
                stage="crop_request",
                error=type(exc).__name__,
            )

    @property
    def trusted(self) -> bool:
        """The Accessibility state as last polled (K6), for the heartbeat (AC7.5): False
        means ``permission_missing`` (no frame is captured)."""
        return self._trusted

    @property
    def denylist(self) -> Denylist:
        """The current denylist (a reference read: ``set_denylist`` swaps the object), for
        the crop worker's capture-time re-check."""
        return self._denylist

    def next_due_ms(self) -> float | None:
        """Monotonic time of the next debounce deadline or quarantine end, for the worker's
        wait (K6)."""
        due = [self._debouncer.next_due_ms(), *self._quarantine.values()]
        return min((d for d in due if d is not None), default=None)

    def quarantined(self) -> frozenset[int]:
        return frozenset(self._quarantine.copy())  # copy(): atomic under the GIL

    def observed(self) -> frozenset[int]:
        return frozenset(self._observed.copy())

    def take_outbox(self) -> list[Built]:
        """Pop everything queued, without publishing (``seesaw peek``, tests): the events
        leave the service as values; nothing is sent anywhere."""
        return [q.built for q in self._outbox.drain()]

    # --- asyncio thread -----------------------------------------------------------------------

    async def flush(self, publisher: RawPublisher) -> int:
        """Publish the outbox in order; each event leaves it only once acked (K9a slice B).

        ``PublishDeferred`` (not connected, ack timeout, no responders) leaves the event at
        the head and ends this round: the next flush sends it again with the same ``msg_id``
        (JetStream dedupes on it). The outbox is the outage buffer: memory only (NFR-S2),
        bounded, drop-oldest (``outbox_overflow``). Any other exception is permanent: that
        event is counted (``publish_error``) and dropped, and the round goes on."""
        sent = 0
        while (queued := self._outbox.peek()) is not None:
            built = queued.built
            if queued.app.bundle_id in self._denylist:
                # Issue #42: denylisted while held (an outage can hold events for long),
                # so it never goes out. Read live: set_denylist swaps the object.
                self._outbox.pop_if(queued)
                self._drop(queued.app, "denylist")
                continue
            try:
                await publisher.publish(built.subject, built.data, built.id)
            except PublishDeferred as exc:
                self._counters["publish_deferred"] += 1
                PUBLISH_DEFERRED(
                    log,
                    raw_id=built.id,
                    error=type(exc).__name__,
                    cause=deferred_cause(exc),
                    pending=len(self._outbox),
                )
                return sent
            except Exception as exc:
                self._outbox.pop_if(queued)
                self._counters["publish_error"] += 1
                PUBLISH_FAILED(log, raw_id=built.id, error=type(exc).__name__)
                continue
            self._outbox.pop_if(queued)  # evicted mid-await (overflow): nothing to pop
            self._counters["published"] += 1
            if self._on_published is not None:
                try:
                    self._on_published(queued.app.bundle_id)
                except Exception:  # reporting must never hold up the events behind it
                    self._counters["on_published_error"] += 1
            with self._latency_lock:
                self._latency.append(self._clock.monotonic_ms() - queued.settled_ms)
            sent += 1
        return sent

    def pending(self) -> int:
        """Text events still in the outbox: queued, or kept across an outage (K9a). The crop
        flush waits for zero, so a ``visual`` event never goes out before its text event."""
        return len(self._outbox)

    def latency_ms(self) -> list[float]:
        """Recent focus-settled (the burst's last signal) to publish-acked latencies, in ms
        (NFR-P1; heartbeats report their p50/p95 in K9)."""
        with self._latency_lock:
            return list(self._latency)

    def counters(self) -> Counter[str]:
        """A snapshot of event and drop counts by reason (DESIGN 11), for heartbeats."""
        out = Counter(self._counters.copy())  # copy(): safe while the worker adds keys
        out["queue_overflow"] = self._signals.overflow
        out["outbox_overflow"] = self._outbox.overflow
        return out

    # --- internals ----------------------------------------------------------------------------

    def _capture(self, app: AppInfo, burst: Burst) -> _Captured:
        if app.bundle_id in self._denylist:
            raise _Drop("denylist")
        self._guard(app, "secure_input")
        if not self.poll_trust():  # revoked mid-step: no AX call at all
            raise _Drop("permission_missing")
        frame = None if self._frames is None else self._frames()  # after the cheap checks
        try:
            captured = self._capture_frame(app, burst, frame)
        except _Drop:
            if frame is not None and frame.api_disabled:
                self._revoked_by_frame()
                raise _Drop("permission_missing") from None
            raise
        if frame is not None and frame.api_disabled:  # fail closed even if it "worked"
            self._revoked_by_frame()
            raise _Drop("permission_missing")
        return captured

    def _revoked_by_frame(self) -> None:
        """A frame's AX call answered -25211: the grant is gone (K6), whatever the hint."""
        self._set_trusted(False, "api")

    def _capture_frame(self, app: AppInfo, burst: Burst, frame: AxFrame | None) -> _Captured:
        pid = app.pid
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
        if extraction.health == "timeout" and not extraction.private:
            raise _Drop(self._no_answer(app, frame))  # FR-003: nothing trustworthy, drop
        self._guard(app, "secure_field", frame, closing=True)
        if extraction.private:
            raise _Drop("private_window")
        if extraction.unsupported_browser:
            raise _Drop("unsupported_browser")
        # After the guard (PR #51 review): the lookup reads no content, and part of it
        # (CGWindowListCopyWindowInfo) is not on the frame's budget, so a slow one must not
        # starve the closing guard and cost the text event. Spent deadline -> None, no crop.
        window_id = self._crop_window(app, adapter.adapter_id, extraction, frame)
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
        return _Captured(built, extraction, adapter.adapter_id, window_id)

    def _crop_window(
        self, app: AppInfo, adapter_id: str, extraction: Extraction, frame: AxFrame | None
    ) -> int | None:
        """The window id a crop request will carry (issue #43); None if no crop will be
        asked for, or it cannot be resolved. A locator that raises never drops the frame."""
        if self._crops is None or self._window_of is None:
            return None
        if extraction.health not in CROP_HEALTH:  # private/unsupported were dropped already
            return None
        if adapter_id in UNVERIFIED_ADAPTERS:  # never cropped: no AX call (PR #52 review)
            return None
        try:
            return self._window_of(self._ax(frame), app.pid)
        except Exception as exc:
            self._counters["crop_request_error"] += 1
            EXTRACT_FAILED(
                log,
                bundle_id=app.bundle_id[:128],
                pid=app.pid,
                stage="crop_locate",
                error=type(exc).__name__,
            )
            return None

    def _guard(
        self, app: AppInfo, reason: str, frame: AxFrame | None = None, *, closing: bool = False
    ) -> None:
        """Drop the frame if the guard is up. A guard that raises counts as up (fail closed):
        the frame is dropped under the guard's own reason and ``guard_error`` is counted.
        A secure-field guard that is up only because its own reads got no answer drops the
        frame as ``ax_timeout`` (K6): still dropped, but counted as the hung or slow app it
        is, and it counts towards quarantine. ``secure_field`` means a secure field seen."""
        before = 0 if frame is None else frame.timeouts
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
            if frame is not None and reason == "secure_field" and frame.timeouts > before:
                raise _Drop(self._no_answer(app, frame))
            raise _Drop(reason)

    def _no_answer(self, app: AppInfo, frame: AxFrame | None) -> str:
        """The counter for a frame that got no trustworthy answer (K6, owner observe run
        2026-12-08). Only an unresponsive app is ``ax_timeout`` (a strike): a call that
        timed out, or the deadline reached with a slow call. A big tree read quickly is
        ``ax_budget``; an app that answered with an AX error is ``ax_error``. All three drop
        the frame. Without frames (one plain reader) the cause is unknown: ``ax_timeout``.
        A -25211 frame is left to ``_capture``, which makes it ``permission_missing``."""
        if frame is None or frame.api_disabled:
            return AX_TIMEOUT
        trouble = frame.trouble or _UNKNOWN
        if trouble.unresponsive:
            counter = AX_TIMEOUT
        elif trouble.reason == AX_ERROR:
            counter = AX_ERROR
        else:
            counter = AX_BUDGET
        NO_ANSWER(
            log,
            pid=app.pid,
            bundle_id=app.bundle_id[:128],
            counter=counter,
            reason=trouble.reason,
            nodes_visited=trouble.nodes,
            slow_calls=trouble.slow_calls,
            code=trouble.code,
        )
        return counter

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

    def _strike(self, app: AppInfo, reason: str) -> None:
        """Count consecutive ``ax_timeout`` frames; ``quarantine_after`` of them quarantine
        the pid. Any other outcome means the app answered, and resets the count:
        ``ax_budget`` and ``ax_error`` included (K6: big or erroring, not hung)."""
        if reason != AX_TIMEOUT:
            if reason != "permission_missing":
                self._strikes.pop(app.pid, None)
            return
        if not self.poll_trust():
            return  # a revoked grant looks like a hung app; the trust path handles it
        strikes = self._strikes.get(app.pid, 0) + 1
        self._strikes[app.pid] = strikes
        if strikes >= self._config.quarantine_after:
            self._quarantine_pid(app, AX_TIMEOUT)

    def _quarantine_pid(self, app: AppInfo, reason: str) -> None:
        self._strikes.pop(app.pid, None)
        self._debouncer.forget(app.pid)
        self._quarantine[app.pid] = self._clock.monotonic_ms() + self._config.quarantine_s * 1000
        self._counters["quarantine"] += 1
        QUARANTINED(
            log,
            pid=app.pid,
            bundle_id=app.bundle_id[:128],
            seconds=self._config.quarantine_s,
            reason=reason,
        )

    def _lift_quarantines(self, now_ms: float) -> None:
        for pid, until in list(self._quarantine.items()):
            if until > now_ms:
                continue
            del self._quarantine[pid]
            app = self._apps.get(pid)
            if app is None:
                continue
            QUARANTINE_LIFTED(log, pid=pid, bundle_id=app.bundle_id[:128])
            if self._attachable(app):
                self._attach(app)

    def _attachable(self, app: AppInfo) -> bool:
        return (
            self._trusted
            and app.pid not in self._observed
            and app.pid not in self._quarantine
            and app.bundle_id not in self._denylist
        )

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

    def _detach(self, app: AppInfo, *, gone: bool = False) -> None:
        self._observed.discard(app.pid)
        try:
            self._observers.detach(app.pid, gone=gone)
        except Exception as exc:
            self._counters["observer_error"] += 1
            OBSERVER_FAILED(
                log,
                op="detach",
                pid=app.pid,
                bundle_id=app.bundle_id[:128],
                error=type(exc).__name__,
            )
