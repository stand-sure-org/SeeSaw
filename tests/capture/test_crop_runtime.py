"""PLAN K8 review-driven test, on real threads: a crop never delays a text event.

A fake ScreenCaptureKit capture takes 1.5 s on the ``crop`` thread while degraded-Ghostty
and Chrome-focus frames are interleaved on the ``ax-worker``. Every Chrome raw event is
published within debounce (200 ms) + 400 ms of its signal, while the crop is still being
taken; the crop then arrives as one follow-up ``visual`` event related to Ghostty's text
event. With the default config (``crops.enabled=false``) the capture port is never called.

Fake time cannot show "not blocked" (one thread would run everything in order), so these
use the real clock, the real ``Worker``, ``CropWorker``, ``LoopThread`` and ``AsyncBridge``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from capture_fakes import FakeAdapter, FakeObservers, Guard, Ids, PassScrubber, extraction
from crop_fakes import FakeCapture, FakeEncoder, FakeFrames, FakeStore

from seesaw.capture.crops import CropConfig, CropService
from seesaw.capture.ports import AppInfo
from seesaw.capture.runtime import AsyncBridge, CropWorker, LoopThread, SystemClock, Worker
from seesaw.capture.service import CaptureConfig, CaptureService
from seesaw.contracts.models import RawEvent
from seesaw.privacy.denylist import Denylist

GHOSTTY = AppInfo(pid=4242, bundle_id="com.mitchellh.ghostty", name="Ghostty")
CHROME = AppInfo(pid=812, bundle_id="com.google.Chrome", name="Google Chrome")
TRAILING_MS = 200
BUDGET_S = (TRAILING_MS + 400) / 1000
CAPTURE_S = 1.5


class StampedPublisher:
    def __init__(self) -> None:
        self.sent: list[tuple[float, RawEvent]] = []
        self.lock = threading.Lock()

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        with self.lock:
            self.sent.append((time.monotonic(), RawEvent.model_validate_json(data)))

    def events(self, bundle_id: str, event_type: str | None = None) -> list[tuple[float, RawEvent]]:
        with self.lock:
            return [
                (t, e)
                for t, e in self.sent
                if e.app.bundle_id == bundle_id
                and (event_type is None or e.event_type == event_type)
            ]


class NoReader:
    def app(self, pid: int):  # type: ignore[no-untyped-def]
        raise LookupError

    def focused_window(self, pid: int) -> None:
        return None

    def focused_element(self, pid: int) -> None:
        return None

    def set_attr(self, node: object, name: str, value: object) -> bool:
        return False


@dataclass
class Live:
    service: CaptureService
    crops: CropService
    capture: FakeCapture
    publisher: StampedPublisher
    worker: Worker
    crop_worker: CropWorker
    loop: LoopThread

    def stop(self) -> None:
        self.crop_worker.stop()
        self.worker.stop()
        self.loop.stop()


def start(enabled: bool) -> Live:
    clock = SystemClock()
    ghostty = FakeAdapter(
        adapter_id="terminal",
        result=extraction(title="vim notes.md", text=None, text_source="none", health="degraded"),
    )
    chrome = FakeAdapter(
        adapter_id="browser",
        result=extraction(
            title="Docs", text="a page with enough text", text_source="web_excerpt", health="ok"
        ),
    )

    def resolve(bundle_id: str) -> FakeAdapter:
        return chrome if bundle_id == CHROME.bundle_id else ghostty

    denylist = Denylist.default()
    capture = FakeCapture(delay_s=CAPTURE_S)
    crops = CropService(
        config=CropConfig(enabled=enabled),
        adapters=resolve,
        frames=FakeFrames(),
        secure_input=Guard(),
        secure_field=Guard(),
        denylist=lambda: denylist,
        screen_recording=lambda: True,
        locate=lambda reader, pid: 77,
        capturer=capture,
        encoder=FakeEncoder(),
        clock=clock,
        new_id=Ids(),
    )
    service = CaptureService(
        reader=NoReader(),
        adapters=resolve,
        observers=FakeObservers(),
        scrubber=PassScrubber(),
        clock=clock,
        secure_input=Guard(),
        secure_field=lambda reader, pid: False,
        new_id=Ids(),
        denylist=denylist,
        config=CaptureConfig(trailing_ms=TRAILING_MS),
        crops=crops.request,
        window_of=crops._locate,  # as build_live wires it (issue #43)
    )
    publisher = StampedPublisher()
    loop = LoopThread()
    bridge = AsyncBridge(service, publisher, loop.loop, crops=crops, store=FakeStore())
    worker = Worker(service, clock=clock, on_queued=bridge.notify)
    crop_worker = CropWorker(crops, on_ready=bridge.notify)
    loop.start()
    worker.start()
    crop_worker.start()
    for app in (GHOSTTY, CHROME):
        worker.submit(lambda app=app: service.on_launch(app))
    return Live(service, crops, capture, publisher, worker, crop_worker, loop)


def wait_for(pred, timeout_s: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return False


def signal(live: Live, app: AppInfo) -> float:
    at = time.monotonic()
    live.service.signal(app.pid, "AXFocusedWindowChanged")
    live.worker.wake()
    return at


def interleave(live: Live) -> list[float]:
    """Ghostty, Chrome, Ghostty, Chrome, 300 ms apart; returns Chrome's signal times."""
    chrome_at = []
    for app in (GHOSTTY, CHROME, GHOSTTY, CHROME):
        at = signal(live, app)
        if app is CHROME:
            chrome_at.append(at)
        time.sleep(0.3)
    return chrome_at


def test_plan_k8_a_slow_crop_never_delays_a_text_event() -> None:
    live = start(enabled=True)
    try:
        chrome_at = interleave(live)
        assert wait_for(lambda: len(live.publisher.events(CHROME.bundle_id)) == 2)
        chrome = live.publisher.events(CHROME.bundle_id)
        # each Chrome event within debounce + 400 ms of its signal ...
        for at, (published_at, _) in zip(chrome_at, chrome, strict=True):
            assert published_at - at <= BUDGET_S, published_at - at
        # ... and while the 1.5 s crop was still being taken
        assert len(live.capture.calls) == 1
        assert not live.capture.finished or chrome[-1][0] < live.capture.finished[0]

        assert wait_for(lambda: live.publisher.events(GHOSTTY.bundle_id, "visual"), 5.0)
        [(visual_at, visual)] = live.publisher.events(GHOSTTY.bundle_id, "visual")
        texts = live.publisher.events(GHOSTTY.bundle_id, "focus")
        assert len(texts) == 2
        assert visual.related_id == texts[0][1].id  # the frame that asked for it
        assert visual.crop_ref == f"obj://SEESAW_CROPS/{visual.id}.jpg"
        assert visual_at >= live.capture.finished[0]
        time.sleep(0.2)
        counters = live.crops.counters()
        assert counters["crop_published"] == 1
        # the second Ghostty frame asked too; its request waited behind the slow capture
        # and was rate limited (1 per 5 s), so there is still exactly one capture
        assert len(live.capture.calls) == 1
        assert counters["crop_rate_limited"] + counters["crop_stale"] == 1
        assert counters["crop_browser_unverified"] == 0  # Chrome was healthy: never asked
    finally:
        live.stop()


def test_plan_k8_default_config_takes_no_crop() -> None:
    live = start(enabled=False)
    try:
        interleave(live)
        assert wait_for(lambda: len(live.publisher.events(CHROME.bundle_id)) == 2)
        assert wait_for(lambda: len(live.publisher.events(GHOSTTY.bundle_id)) == 2)
        time.sleep(0.3)
        assert live.capture.calls == []
        assert live.publisher.events(GHOSTTY.bundle_id, "visual") == []
        assert live.crops.counters()["crop_disabled"] == 2
    finally:
        live.stop()


def test_crop_worker_runs_on_its_own_thread() -> None:
    live = start(enabled=True)
    seen: list[str] = []
    live.capture.during = lambda: seen.append(threading.current_thread().name)
    try:
        signal(live, GHOSTTY)
        assert wait_for(lambda: seen, 3.0)
        assert seen == ["crop"]
    finally:
        live.stop()
