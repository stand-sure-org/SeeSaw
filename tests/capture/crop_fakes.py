"""In-memory stand-ins for the crop worker's ports (K8).

``FakeCapture`` records every call, so a test can prove that no pixels entered the process
(zero capture calls), not merely that nothing was published. It can block on an event, as a
slow ScreenCaptureKit capture does, for the PLAN's threaded timing test.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from capture_fakes import FakeAdapter, FakeClock, FakeReader, Guard, Ids, extraction, ulid

from seesaw.capture.crops import CropConfig, CropLimits, CropService
from seesaw.capture.ports import AxReader, CropRequest, EncodedJpeg
from seesaw.privacy.denylist import Denylist

GHOSTTY = "com.mitchellh.ghostty"
TEXT_ID = ulid(900)


def text_event(
    raw_id: str = TEXT_ID, *, bundle_id: str = GHOSTTY, health: str = "degraded"
) -> bytes:
    """A queued text event, as ``build_raw_event`` makes it (already scrubbed)."""
    doc: dict[str, Any] = {
        "schema": "seesaw.raw/1",
        "id": raw_id,
        "ts_ms": 1796290000000,
        "event_type": "focus",
        "app": {"bundle_id": bundle_id, "name": "Ghostty", "pid": 4242},
        "window": {"title": "vim notes.md", "document": None, "url": None, "private": False},
        "adapter": {"id": "terminal", "version": "1.0.0"},
        "text": None,
        "ax": {"health": health, "reasons": ["no_text"], "elapsed_ms": 30, "nodes_visited": 5},
        "crop_ref": None,
        "related_id": None,
        "privacy": {
            "secure_input": False,
            "redactions": [{"rule": "jwt", "count": 1}],
            "scrubber": "fake-1",
        },
        "capture": {"version": "0.1.0", "debounced_from": 2},
    }
    return json.dumps(doc, separators=(",", ":")).encode()


def request(**overrides: Any) -> CropRequest:
    base: dict[str, Any] = {
        "pid": 4242,
        "bundle_id": GHOSTTY,
        "adapter_id": "terminal",
        "health": "degraded",
        "private": False,
        "title": "vim notes.md",
        "raw_id": TEXT_ID,
        "raw": text_event(),
        "requested_ms": 0.0,
        "window_id": 77,  # the id crop_rig's locator answers by default
    }
    base.update(overrides)
    return CropRequest(**base)


class FakeFrames:
    """``AxFrames``: every reader is a fresh ``FakeReader``; records closing flags."""

    def __init__(self) -> None:
        self.readers: list[tuple[bool, FakeReader]] = []

    def __call__(self) -> FakeFrames:
        return self

    def reader(self, *, closing: bool = False) -> AxReader:
        r = FakeReader()
        self.readers.append((closing, r))
        return r

    timeouts = 0
    api_disabled = False
    trouble = None


@dataclass
class FakeCapture:
    image: object = field(default_factory=lambda: "IMAGE")
    raises: BaseException | None = None
    block: threading.Event | None = None
    during: Callable[[], None] | None = None
    delay_s: float = 0.0
    """A real sleep: a ScreenCaptureKit capture can take 1.5 s (threaded tests only)."""
    calls: list[tuple[int, int, int]] = field(default_factory=list)
    finished: list[float] = field(default_factory=list)
    """``time.monotonic()`` when each capture returned."""

    def capture(self, pid: int, window_id: int, long_edge: int) -> object | None:
        self.calls.append((pid, window_id, long_edge))
        if self.block is not None:
            self.block.wait(5.0)
        if self.delay_s:
            time.sleep(self.delay_s)
        self.finished.append(time.monotonic())
        if self.during is not None:
            self.during()
        if self.raises is not None:
            raise self.raises
        return self.image


@dataclass
class FakeEncoder:
    """Bytes shrink with quality and edge: ``size(quality, long_edge)``."""

    width: int = 1600
    height: int = 1000
    size: Callable[[float, int], int] = lambda q, edge: 200_000
    calls: list[tuple[float, int]] = field(default_factory=list)
    raises: BaseException | None = None

    def encode(self, image: object, *, quality: float, long_edge: int) -> EncodedJpeg:
        self.calls.append((quality, long_edge))
        if self.raises is not None:
            raise self.raises
        scale = min(1.0, long_edge / max(self.width, self.height))
        w, h = round(self.width * scale), round(self.height * scale)
        return EncodedJpeg(b"\xff\xd8" + b"\0" * (self.size(quality, long_edge) - 2), w, h)


class FakeStore:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.objects: dict[str, bytes] = {}
        self.order: list[tuple[str, str]] = []

    async def put(self, name: str, data: bytes) -> None:
        if self.fail:
            raise ConnectionError("object store unavailable")
        self.objects[name] = data
        self.order.append(("put", name))


class OrderedPublisher:
    def __init__(self, store: FakeStore, fail: bool = False) -> None:
        self.store = store
        self.fail = fail
        self.sent: list[tuple[str, bytes, str]] = []

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        if self.fail:
            raise ConnectionError("no route")
        self.sent.append((subject, data, msg_id))
        self.store.order.append(("publish", msg_id))


@dataclass
class CropRig:
    crops: CropService
    clock: FakeClock
    adapter: FakeAdapter
    capture: FakeCapture
    encoder: FakeEncoder
    secure_input: Guard
    secure_field: Guard
    frames: FakeFrames
    screen: Guard
    denylist: list[Denylist]
    located: list[int | None]
    locate_calls: list[int]
    locate_readers: list[AxReader]


def crop_rig(
    *,
    enabled: bool = True,
    health: str = "degraded",
    adapter: FakeAdapter | None = None,
    capture: FakeCapture | None = None,
    encoder: FakeEncoder | None = None,
    limits: CropLimits | None = None,
    min_interval_s: float = 5.0,
) -> CropRig:
    """Every AC4.1 condition holds by default; each test breaks exactly one."""
    clock = FakeClock()
    adapter = adapter or FakeAdapter(
        adapter_id="terminal",
        result=extraction(
            title="vim notes.md", text=None, text_source="none", health=health, reasons=()
        ),
    )
    capture = capture or FakeCapture()
    encoder = encoder or FakeEncoder()
    secure_input = Guard()
    secure_field = Guard()
    screen = Guard(on=True)  # granted
    frames = FakeFrames()
    deny = [Denylist.default()]
    located: list[int | None] = [77]
    locate_calls: list[int] = []
    locate_readers: list[AxReader] = []

    def locate(reader: AxReader, pid: int) -> int | None:
        locate_calls.append(pid)
        locate_readers.append(reader)
        return located[0]

    crops = CropService(
        config=CropConfig(enabled=enabled, min_interval_s=min_interval_s),
        adapters=lambda bundle_id: adapter,
        frames=frames,
        secure_input=secure_input,
        secure_field=secure_field,
        denylist=lambda: deny[0],
        screen_recording=screen,
        locate=locate,
        capturer=capture,
        encoder=encoder,
        clock=clock,
        new_id=Ids(),
        limits=limits or CropLimits(),
    )
    return CropRig(
        crops,
        clock,
        adapter,
        capture,
        encoder,
        secure_input,
        secure_field,
        frames,
        screen,
        deny,
        located,
        locate_calls,
        locate_readers,
    )


def denied(bundle_id: str) -> Denylist:
    return Denylist.default().with_extra([bundle_id])
