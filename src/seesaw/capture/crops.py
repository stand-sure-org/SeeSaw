"""K8 window crops: the crop worker (DESIGN 3 Thread E, DESIGN 6; SPEC AC4.1-AC4.3).

``CaptureService`` asks for a crop (``request``, on the worker) only after it has queued a
text event whose frame was ``degraded`` or ``empty``. A frame dropped for any reason never
asks, and the text event is already in the outbox, so a crop never delays it. ``request``
is a bounded drop-oldest push; ``run_once`` (on the crop thread) takes one request and
re-checks every AC4.1 condition at capture time, cheapest first:

  (g) ``crops.enabled`` -> (a) health -> (h) private request / browser adapter -> stale
  -> (b) denylist (the live, hot-reloaded one) -> (e) Screen Recording -> (f) rate limit
  -> (c) secure input -> (d) secure field -> re-extraction: (h) private, (a) health,
  same window -> window match -> [take the rate slot] -> capture -> (b) (c) (d) (e) again
  -> encode (<= 1600 px, <= 1 MiB) -> visual event -> outbox

Each negative condition has its own counter (``crop_<reason>``). A guard that raises is
up (fail closed) and also counts ``crop_guard_error``. The image never leaves this module
except as JPEG bytes into the Object Store, and nothing here logs a title, text or pixels.

``flush`` (asyncio thread) puts the JPEG first and publishes the ``visual`` raw event only
once the put is acked, so the gate never sees a ``crop_ref`` that does not exist yet. A
visual event leaves the outbox only once published (K9a slice B): a ``PublishDeferred`` from
the put or the publish keeps it, in memory, for the next flush, and while any text event is
still pending (``text_pending``) no visual event goes out, so one never overtakes the text
event it names in ``related_id``.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from dataclasses import dataclass
from typing import Any

from seesaw.capture.build import RAW_SUBJECT, Built
from seesaw.capture.ports import (
    AdapterResolver,
    AxFrame,
    AxFrames,
    AxReader,
    Clock,
    CropRequest,
    CropStore,
    EncodedJpeg,
    IdFactory,
    JpegEncoder,
    PublishDeferred,
    RawPublisher,
    ScreenRecording,
    ScreenRecordingDenied,
    SecureField,
    SecureInput,
    TextPending,
    WindowCapture,
    WindowLocator,
    deferred_cause,
)
from seesaw.capture.queues import BoundedQueue
from seesaw.contracts.models import AxHealth, RawEvent
from seesaw.log import EVENTS
from seesaw.privacy.denylist import Denylist

log = logging.getLogger(__name__)

SUPPRESSED = EVENTS.define(
    4021,
    "capture_crop_suppressed",
    logging.DEBUG,
    "no crop for pid {pid} ({bundle_id}): {reason}",
)
CROP_QUEUED = EVENTS.define(
    4022,
    "capture_crop_queued",
    logging.DEBUG,
    "crop {raw_id} for {related_id} queued ({width}x{height}, {bytes} bytes, quality {quality})",
)
CROP_FAILED = EVENTS.define(
    4023,
    "capture_crop_failed",
    logging.WARNING,
    "crop for pid {pid} ({bundle_id}) failed in {stage} ({error})",
)
PERMISSION_MISSING = EVENTS.define(
    4024,
    "capture_crop_permission_missing",
    logging.WARNING,
    "{permission} is not granted: crops are disabled until restart; text capture continues",
)
CROP_PUBLISH_FAILED = EVENTS.define(
    4025,
    "capture_crop_publish_failed",
    logging.WARNING,
    "visual event {raw_id} not published: {stage} failed ({error})",
)
CROP_PUBLISH_DEFERRED = EVENTS.define(
    4031,
    "capture_crop_publish_deferred",
    logging.DEBUG,
    "visual event {raw_id} not sent yet: {stage} deferred ({cause}); {pending} kept in memory",
)

CROP_HEALTH: frozenset[AxHealth] = frozenset({"degraded", "empty"})
"""AC4.1 (a): only a frame with no usable text gets a crop."""

UNVERIFIED_ADAPTERS = frozenset({"browser", "safari", "generic-web"})
"""K4 owner decision 10 (provisional): browser frames get no crop until E1 has verified the
private-window markers live. Pixels cannot be scrubbed. Issue #44 (owner, 2026-12-11):
``generic-web`` has no private-window check at all, and an owner override can route a
browser-like app to it, so it gets no crop either."""

CROP_BUCKET = "SEESAW_CROPS"


@dataclass(frozen=True, slots=True)
class CropConfig:
    """The owner's crop settings (K9 loads them). ``enabled`` ships **false** and stays so
    until E1 verifies suppression live (DESIGN 4 "Guards K5-K8 must keep")."""

    enabled: bool = False
    min_interval_s: float = 5.0
    """AC4.1 (f): at most one crop per app (bundle id) per this many seconds."""


@dataclass(frozen=True, slots=True)
class CropLimits:
    """Fixed limits (AC4.2), not owner config."""

    long_edge: int = 1600
    max_bytes: int = 1024 * 1024
    qualities: tuple[float, ...] = (0.7, 0.55, 0.4)
    edges: tuple[int, ...] = (1600, 1200, 800)
    """Re-encode at each quality, then at each smaller long edge, until it fits."""
    queue: int = 4
    outbox: int = 8
    max_age_ms: float = 3000
    """A request older than this is stale: the screen has moved on from its text event."""


@dataclass(frozen=True, slots=True)
class HealthSignal:
    """For K9's heartbeat (AC4.3): published once. ``permission`` says which grant, since
    ``permission_missing`` alone already means Accessibility in the capture counters."""

    name: str
    permission: str


@dataclass(frozen=True, slots=True)
class _Visual:
    name: str
    jpeg: bytes
    built: Built
    bundle_id: str
    """Whose crop: ``flush`` re-checks the live denylist (issue #42)."""


class _NoCrop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def build_visual_event(text_raw: bytes, *, event_id: str, ts_ms: int, crop_ref: str = "") -> Built:
    """The follow-up ``visual`` raw event (DESIGN 3 Thread E): the text event's app, window,
    adapter, AX and privacy blocks, already scrubbed, with its own id and time, no text,
    ``crop_ref`` naming the object by this event's id, and ``related_id`` = the text event."""
    doc: dict[str, Any] = json.loads(text_raw)
    related = doc["id"]
    doc["id"] = event_id
    doc["ts_ms"] = ts_ms
    doc["event_type"] = "visual"
    doc["text"] = None
    doc["crop_ref"] = crop_ref or f"obj://{CROP_BUCKET}/{event_id}.jpg"
    doc["related_id"] = related
    data = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    RawEvent.model_validate_json(data)
    return Built(event_id, RAW_SUBJECT.format(event_type="visual"), data)


class CropService:
    def __init__(
        self,
        *,
        config: CropConfig,
        adapters: AdapterResolver,
        frames: AxFrames,
        secure_input: SecureInput,
        secure_field: SecureField,
        denylist: Any,
        screen_recording: ScreenRecording,
        locate: WindowLocator,
        capturer: WindowCapture,
        encoder: JpegEncoder,
        clock: Clock,
        new_id: IdFactory,
        limits: CropLimits = CropLimits(),
    ) -> None:
        """``denylist`` is a getter (``() -> Denylist``), read at capture time so a hot
        reload in the service applies to requests already queued."""
        self._config = config
        self._adapters = adapters
        self._frames = frames
        self._secure_input = secure_input
        self._secure_field = secure_field
        self._denylist = denylist
        self._screen_recording = screen_recording
        self._locate = locate
        self._capturer = capturer
        self._encoder = encoder
        self._clock = clock
        self._new_id = new_id
        self._limits = limits
        self._requests: BoundedQueue[CropRequest] = BoundedQueue(limits.queue)
        self._visuals: BoundedQueue[_Visual] = BoundedQueue(limits.outbox)
        self._stored: _Visual | None = None
        """The head whose put was acked but whose publish was not (asyncio thread only)."""
        self._last: dict[str, float] = {}
        """bundle id -> monotonic ms of its last capture attempt (crop thread only)."""
        self._counters: Counter[str] = Counter()
        self._lock = threading.Lock()
        self._permission_missing = False
        self._switched_off = threading.Event()
        """Issue #44: ``crops.enabled = false`` on a reload. One way: on again needs a restart."""
        self._signals: list[HealthSignal] = []
        self._quality = 0.0
        """The quality of the last encode that fitted (for the log line)."""
        self.pending = threading.Event()
        """Set when a request is queued: the crop thread's wake-up."""

    # --- worker thread ------------------------------------------------------------------

    def request(self, req: CropRequest) -> None:
        """Bounded, non-blocking. Disabled or a known-missing grant: counted, not queued."""
        if not self.enabled:
            self._suppress(req, "disabled")
            return
        if self._permission_missing:
            self._suppress(req, "permission_missing")
            return
        self._requests.push(req)
        self.pending.set()

    # --- crop thread --------------------------------------------------------------------

    def run_once(self) -> int:
        """Take one request and try it. Returns 1 if a visual event was queued."""
        self.pending.clear()  # before the pop: a push after it sets it again
        req = self._requests.pop()
        if req is None:
            return 0
        if len(self._requests):
            self.pending.set()
        try:
            self._attempt(req)
        except _NoCrop as no:
            self._suppress(req, no.reason)
            return 0
        except Exception as exc:  # a bug must never take the crop thread down
            self._failed(req, "crop", exc)
            self._suppress(req, "error")
            return 0
        return 1

    def queued(self) -> int:
        return len(self._requests)

    def pending_visuals(self) -> int:
        return len(self._visuals)

    # --- asyncio thread -----------------------------------------------------------------

    async def flush(
        self, store: CropStore, publisher: RawPublisher, *, text_pending: TextPending
    ) -> int:
        """Put each crop, then publish its visual event, in order (K9a slice B).

        ``text_pending`` is asked before each visual event; while it is True the round ends
        and the crops wait, since each visual event names a text event that must be out
        first. ``PublishDeferred`` from the put or the publish keeps the crop at the head
        and ends the round (``crop_publish_deferred``); a put that was acked is not repeated.
        Any other failure is permanent: that crop is counted and dropped (a failed put
        publishes nothing), and the round goes on."""
        sent = 0
        while (v := self._visuals.peek()) is not None:
            if not self.enabled:  # issue #44: switched off while this crop was held
                self._done(v)
                self._count("crop_disabled")
                continue
            if text_pending():
                return sent
            if self._check("denylist", lambda: v.bundle_id in self._current_denylist()):
                # Issue #42: denylisted while held, so neither put nor published. A put
                # that was acked before the reload stays in the Object Store until its TTL,
                # referenced by no event (the store port has no delete). A read that
                # raises is up: counted as crop_guard_error, and the crop is dropped.
                self._done(v)
                self._count("crop_denylist")
                continue
            stage = "put"
            try:
                if self._stored is not v:
                    await store.put(v.name, v.jpeg)
                    self._stored = v
                stage = "publish"
                await publisher.publish(v.built.subject, v.built.data, v.built.id)
            except PublishDeferred as exc:
                self._count("crop_publish_deferred")
                CROP_PUBLISH_DEFERRED(
                    log,
                    raw_id=v.built.id,
                    stage=stage,
                    cause=deferred_cause(exc),
                    pending=len(self._visuals),
                )
                return sent
            except Exception as exc:
                self._done(v)
                self._count("crop_store_error" if stage == "put" else "crop_publish_error")
                CROP_PUBLISH_FAILED(log, raw_id=v.built.id, stage=stage, error=type(exc).__name__)
                continue
            self._done(v)
            self._count("crop_published")
            sent += 1
        return sent

    def _done(self, v: _Visual) -> None:
        """``v`` has left for good: pop it if it is still the head (an overflow may have
        evicted it during the await; then the next crop stays)."""
        self._visuals.pop_if(v)
        if self._stored is v:
            self._stored = None

    # --- any thread ---------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """``crops.enabled`` (default false) and not switched off, for the heartbeat."""
        return self._config.enabled and not self._switched_off.is_set()

    def locate_while_enabled(self, reader: AxReader, pid: int) -> int | None:
        """The service's ``window_of`` (issue #43), as ``build_live`` wires it: no window
        lookup on the AX worker once crops are switched off (PR #52 review)."""
        return self._locate(reader, pid) if self.enabled else None

    def switch_off(self) -> None:
        """Issue #44: a reload set ``crops.enabled = false``. From now on no request is
        taken or tried, and held crops are dropped at the next flush, never put. Any thread;
        one way (turning crops on again needs a restart)."""
        self._switched_off.set()

    @property
    def permission_missing(self) -> bool:
        return self._permission_missing

    @property
    def last_quality(self) -> float:
        """The JPEG quality of the last crop that fitted (0.0 before the first)."""
        return self._quality

    def take_health_signals(self) -> list[HealthSignal]:
        """Signals not yet taken (K9's heartbeat publishes them; AC4.3 once)."""
        with self._lock:
            out, self._signals = self._signals, []
        return out

    def counters(self) -> Counter[str]:
        with self._lock:
            out = Counter(self._counters)
        out["crop_queue_overflow"] = self._requests.overflow
        out["crop_outbox_overflow"] = self._visuals.overflow
        return out

    # --- internals ----------------------------------------------------------------------

    def _attempt(self, req: CropRequest) -> None:
        if not self.enabled:  # (g), and the issue #44 kill switch
            raise _NoCrop("disabled")
        if req.health not in CROP_HEALTH:  # (a), as the frame saw it
            raise _NoCrop("not_degraded")
        if req.private:  # (h)
            raise _NoCrop("private_window")
        if req.adapter_id in UNVERIFIED_ADAPTERS:  # (h), until E1
            raise _NoCrop("browser_unverified")
        if self._clock.monotonic_ms() - req.requested_ms > self._limits.max_age_ms:
            raise _NoCrop("stale")
        if req.window_id is None:  # issue #43: no identity, no crop
            raise _NoCrop("no_window")
        if self._check("denylist", lambda: req.bundle_id in self._current_denylist()):  # (b)
            raise _NoCrop("denylist")
        self._check_permission()  # (e)
        last = self._last.get(req.bundle_id)
        interval_ms = self._config.min_interval_s * 1000
        if last is not None and self._clock.monotonic_ms() - last < interval_ms:  # (f)
            raise _NoCrop("rate_limited")
        if self._check("secure_input", self._secure_input):  # (c)
            raise _NoCrop("secure_input")
        frame = self._frames()
        if self._check("secure_field", lambda: self._secure_field(frame.reader(), req.pid)):  # (d)
            raise _NoCrop("secure_field")
        try:
            ex = self._adapters(req.bundle_id).extract(frame.reader(), req.pid)
        except Exception as exc:
            self._failed(req, "extract", exc)
            raise _NoCrop("extract_error") from None
        if ex is None:
            raise _NoCrop("extract_error")
        if ex.private or ex.unsupported_browser:  # (h), now
            raise _NoCrop("private_window")
        if ex.health not in CROP_HEALTH:  # (a), now
            raise _NoCrop("not_degraded")
        if ex.title != req.title:  # the focus moved to another window
            raise _NoCrop("window_changed")
        window_id = self._window_of(req, frame.reader())

        self._last[req.bundle_id] = self._clock.monotonic_ms()  # (f): the attempt spends it
        image = self._capture(req, window_id)
        # The capture can take 1.5 s: (b), (c), (d), (e) again before the pixels go anywhere.
        if self._check("denylist", lambda: req.bundle_id in self._current_denylist()):
            raise _NoCrop("denylist")
        if self._check("secure_input", self._secure_input):
            raise _NoCrop("secure_input")
        after = self._frames()
        self._still_the_window(req, after)  # issue #43
        closing = after.reader(closing=True)
        if self._check("secure_field", lambda: self._secure_field(closing, req.pid)):
            raise _NoCrop("secure_field")
        self._check_permission()
        jpeg = self._encode(req, image)
        ts_ms = self._clock.now_ms()
        event_id = self._new_id(ts_ms)
        built = build_visual_event(req.raw, event_id=event_id, ts_ms=ts_ms)
        self._visuals.push(_Visual(f"{event_id}.jpg", jpeg.data, built, req.bundle_id))
        self._count("crop_queued")
        CROP_QUEUED(
            log,
            raw_id=event_id,
            related_id=req.raw_id,
            width=jpeg.width,
            height=jpeg.height,
            bytes=len(jpeg.data),
            quality=self._quality,
        )

    def _capture(self, req: CropRequest, window_id: int) -> object:
        try:
            image = self._capturer.capture(req.pid, window_id, self._limits.long_edge)
        except ScreenRecordingDenied:
            self._lose_permission()
            raise _NoCrop("permission_missing") from None
        except TimeoutError:
            raise _NoCrop("capture_timeout") from None
        except Exception as exc:
            self._failed(req, "capture", exc)
            raise _NoCrop("capture_error") from None
        if image is None:
            raise _NoCrop("no_window")
        return image

    def _encode(self, req: CropRequest, image: object) -> EncodedJpeg:
        limits = self._limits
        for edge in limits.edges:
            for quality in limits.qualities:
                try:
                    out = self._encoder.encode(image, quality=quality, long_edge=edge)
                except Exception as exc:
                    self._failed(req, "encode", exc)
                    raise _NoCrop("encode_error") from None
                if max(out.width, out.height) > min(edge, limits.long_edge):
                    raise _NoCrop("too_large")  # an encoder that ignored the edge: fail closed
                if len(out.data) <= limits.max_bytes:
                    self._quality = quality
                    return out
        raise _NoCrop("too_large")

    def _current_denylist(self) -> Denylist:
        return self._denylist()

    def _window_of(self, req: CropRequest, reader: AxReader) -> int:
        """The focused window's id, which must be the one the request saw (issue #43)."""
        try:
            window_id = self._locate(reader, req.pid)
        except Exception as exc:
            self._failed(req, "locate", exc)
            window_id = None
        if window_id is None:
            raise _NoCrop("no_window")
        if window_id != req.window_id:
            raise _NoCrop("window_changed")
        return window_id

    def _still_the_window(self, req: CropRequest, after: AxFrame) -> None:
        """After the capture (up to 1.5 s): the same window, and not private now (issue #43).
        Any doubt discards the image before it is encoded. DESIGN 5's order: the secure field
        before the extraction; and each AX use gets a fresh reader (a reader's node budget is
        its own, so a spent extraction cannot make the lookup after it say "no window")."""
        if self._check("secure_field", lambda: self._secure_field(after.reader(), req.pid)):
            raise _NoCrop("secure_field")
        try:
            ex = self._adapters(req.bundle_id).extract(after.reader(), req.pid)
        except Exception as exc:
            self._failed(req, "extract", exc)
            raise _NoCrop("extract_error") from None
        if ex is None:
            raise _NoCrop("extract_error")
        if ex.private or ex.unsupported_browser:
            raise _NoCrop("private_window")
        self._window_of(req, after.reader())

    def _check(self, name: str, guard: Any) -> bool:
        """True if the guard is up. A guard that raises is up, and counts ``guard_error``."""
        try:
            return bool(guard())
        except Exception:
            self._count("crop_guard_error")
            return True

    def _check_permission(self) -> None:
        if self._permission_missing:
            raise _NoCrop("permission_missing")
        try:
            granted = bool(self._screen_recording())
        except Exception:
            # Fail closed for this request only: a raising preflight is not a missing grant
            # (issue #33), so crops stay on and no false permission_missing goes out. The
            # suppression itself counts crop_guard_error.
            raise _NoCrop("guard_error") from None
        if not granted:
            self._lose_permission()
            raise _NoCrop("permission_missing")

    def _lose_permission(self) -> None:
        """AC4.3: crops off for the life of the process (a Screen Recording grant needs a
        restart anyway), one health signal, one log line. Text capture is not touched."""
        with self._lock:
            if self._permission_missing:
                return
            self._permission_missing = True
            self._signals.append(HealthSignal("permission_missing", "screen_recording"))
        PERMISSION_MISSING(log, permission="screen_recording")

    def _suppress(self, req: CropRequest, reason: str) -> None:
        self._count(f"crop_{reason}")
        SUPPRESSED(log, pid=req.pid, bundle_id=req.bundle_id[:128], reason=reason)

    def _failed(self, req: CropRequest, stage: str, exc: Exception) -> None:
        CROP_FAILED(
            log, pid=req.pid, bundle_id=req.bundle_id[:128], stage=stage, error=type(exc).__name__
        )

    def _count(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._counters[key] += n
