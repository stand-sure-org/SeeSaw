"""K8 manual check (dev only; macOS): crop one TextEdit window and report its size.

    uv run python scripts/k8_crop.py [--keep]

It opens a private TextEdit on an empty temporary document (title, no text: the generic
adapter says ``degraded``, so a crop is due), brings it to the front (a window opened in
the background is never shown, and ScreenCaptureKit refuses it), then runs the real
pipeline twice:

1. With the default config (``crops.enabled`` false): no crop may be taken; the capture
   port must not be called at all.
2. With ``enabled=True`` passed explicitly (the default is never changed): the real
   guards, AX reader, window matching (``_AXUIElementGetWindow``), ScreenCaptureKit capture
   of that one window, ImageIO JPEG and the size policy. The JPEG goes to a temporary file,
   not to NATS: nothing here imports ``nats`` or opens a connection.

It prints the window id, the JPEG's bytes, width x height and quality, the capture time and
the crop counters, never a title or any captured text. PASS needs exactly one crop of at
most 1 MiB with a long edge of at most 1600 px, and none with the default config.

Exit status: 0 PASS; 1 FAIL; 2 not on macOS, not trusted for Accessibility, or Screen
Recording not granted to the terminal app this runs in (steps printed; nothing is asked:
the preflight never prompts).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TEXTEDIT = "com.apple.TextEdit"

NO_SCREEN_RECORDING = (
    "Screen Recording is not granted to this terminal. Turn it on for the terminal app you "
    "run this from (Ghostty): System Settings > Privacy & Security > Screen & System Audio "
    "Recording > Ghostty on. Quit and reopen Ghostty, then run this again."
)
NOT_TRUSTED = (
    "Accessibility is not granted to this terminal (System Settings > Privacy & Security > "
    "Accessibility; on macOS 27 'Device Control and Data Access')."
)
MiB = 1024 * 1024


class TempFileStore:
    """``CropStore`` writing to a directory: the crop never reaches NATS."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.paths: list[Path] = []

    async def put(self, name: str, data: bytes) -> None:
        path = self.directory / Path(name).name
        path.write_bytes(data)
        self.paths.append(path)


class NoPublish:
    """``RawPublisher`` that keeps the visual event's metadata only."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        import json

        doc = json.loads(data)
        self.events.append(
            {k: doc[k] for k in ("id", "event_type", "related_id", "crop_ref")}
            | {"subject": subject}
        )


class CountingCapture:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls = 0
        self.window_id = 0
        self.elapsed_ms = 0.0

    def capture(self, pid: int, window_id: int, long_edge: int) -> object | None:
        self.calls += 1
        self.window_id = window_id
        start = time.monotonic()
        try:
            return self.inner.capture(pid, window_id, long_edge)
        finally:
            self.elapsed_ms = (time.monotonic() - start) * 1000


@dataclass
class Result:
    enabled: bool
    health: str | None
    capture_calls: int
    window_id: int
    elapsed_ms: float
    counters: dict[str, int]
    jpegs: list[Path] = field(default_factory=list)
    visuals: list[dict[str, Any]] = field(default_factory=list)
    quality: float = 0.0


SETTLED_PT = 200.0  # a window ``open -g`` never showed is ~110x113 pt; a shown one is larger


def bring_to_front(pid: int, timeout_s: float = 5.0) -> bool:
    """Activate TextEdit and wait until its focused window has been shown.

    ``open -g`` leaves a placeholder window (~110x113 pt, never composited) that
    ScreenCaptureKit refuses with -3811. In production a crop only follows a real
    activation, so the check activates TextEdit once, before both halves. False if its
    focused window is not shown in time. (Not ``NSWorkspace.frontmostApplication`` or
    ``isActive``: without a running main loop those are cached and go stale.)"""
    import AppKit
    import Quartz

    from seesaw.capture.pyobjc_ax import ax_frames
    from seesaw.capture.pyobjc_crops import AxWindowLocator

    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is None:
        return False
    app.activateWithOptions_(0)
    locate, reader = AxWindowLocator(), ax_frames().reader
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        wid = locate(reader(), pid)
        if wid is not None:
            only = Quartz.kCGWindowListOptionIncludingWindow
            infos = Quartz.CGWindowListCopyWindowInfo(only, wid)
            bounds = infos[0]["kCGWindowBounds"] if infos else {}
            if min(bounds.get("Width", 0), bounds.get("Height", 0)) >= SETTLED_PT:
                return True
        time.sleep(0.1)
    return False


def crop_once(pid: int, out_dir: Path, *, enabled: bool) -> Result:
    """One frame of ``pid`` (TextEdit) through the real capture service, then one crop
    attempt through the real crop worker; nothing published."""
    import asyncio
    import json

    from seesaw.capture.adapters.registry import default_registry
    from seesaw.capture.crops import CropConfig, CropService
    from seesaw.capture.guards import CarbonSecureInput, focus_is_secure
    from seesaw.capture.ids import new_ulid
    from seesaw.capture.peek import PeekDeps, capture_service
    from seesaw.capture.ports import AppInfo
    from seesaw.capture.pyobjc_ax import ax_frames, is_trusted
    from seesaw.capture.pyobjc_crops import (
        AxWindowLocator,
        ImageIOJpeg,
        SCKWindowCapture,
        screen_recording_granted,
    )
    from seesaw.capture.runtime import SystemClock

    frames = ax_frames()
    secure_input = CarbonSecureInput()
    deps = PeekDeps(
        frames=frames,
        frontmost=lambda: None,
        trusted=is_trusted,
        secure_input=secure_input,
        wait=time.sleep,
    )
    capture = CountingCapture(SCKWindowCapture())
    denylist: list[Any] = []
    crops = CropService(
        config=CropConfig(enabled=enabled),
        adapters=default_registry(),
        frames=frames,
        secure_input=secure_input,
        secure_field=focus_is_secure,
        denylist=lambda: denylist[0],
        screen_recording=screen_recording_granted,
        locate=AxWindowLocator(),
        capturer=capture,
        encoder=ImageIOJpeg(),
        clock=SystemClock(),
        new_id=new_ulid,
    )
    service = capture_service(deps, crops=crops.request)  # peek's pipeline + the crop sink
    denylist.append(service.denylist)
    service.on_launch(AppInfo(pid=pid, bundle_id=TEXTEDIT, name="TextEdit"))
    service.signal(pid, "activate")
    time.sleep(0.005)
    service.step()
    events = service.take_outbox()
    health = json.loads(events[0].data)["ax"]["health"] if events else None
    while crops.queued():
        crops.run_once()
    store = TempFileStore(out_dir)
    publisher = NoPublish()
    asyncio.run(crops.flush(store, publisher))
    counters = {k: v for k, v in crops.counters().items() if v}
    return Result(
        enabled=enabled,
        health=health,
        capture_calls=capture.calls,
        window_id=capture.window_id,
        elapsed_ms=capture.elapsed_ms,
        counters=counters,
        jpegs=store.paths,
        visuals=publisher.events,
        quality=crops.last_quality,
    )


def verdict(default: Result, live: Result) -> list[str]:
    """Problems, or [] for PASS."""
    from seesaw.gate.jpeg import jpeg_dimensions

    problems = []
    if default.capture_calls or default.jpegs:
        problems.append("the default config took a crop")
    if live.health not in ("degraded", "empty"):
        problems.append(f"the text frame was not degraded ({live.health}); no crop was due")
    if len(live.jpegs) != 1 or len(live.visuals) != 1:
        problems.append(f"expected one crop, got {len(live.jpegs)}")
    for path in live.jpegs:
        data = path.read_bytes()
        dims = jpeg_dimensions(data)
        if len(data) > MiB:
            problems.append(f"{len(data)} bytes is over 1 MiB")
        if dims is None or max(dims) > 1600:
            problems.append(f"dimensions {dims} are not a JPEG within 1600 px")
    return problems


def report(r: Result) -> None:
    from seesaw.gate.jpeg import jpeg_dimensions

    print(f"crops.enabled={r.enabled}: text frame health {r.health}")
    print(f"  capture calls {r.capture_calls}; counters {r.counters}")
    for path in r.jpegs:
        data = path.read_bytes()
        w, h = jpeg_dimensions(data) or (0, 0)
        print(
            f"  window {r.window_id}: {len(data)} bytes, {w}x{h}, quality {r.quality}, "
            f"captured in {r.elapsed_ms:.0f} ms -> {path}"
        )
    for v in r.visuals:
        print(f"  visual event {v['id']} related to {v['related_id']} ({v['crop_ref']})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--keep", action="store_true", help="keep the JPEG (its path is printed)")
    args = ap.parse_args(argv)
    if sys.platform != "darwin":
        print("macOS only", file=sys.stderr)
        return 2
    from seesaw.capture.pyobjc_ax import is_trusted
    from seesaw.capture.pyobjc_crops import screen_recording_granted

    if not is_trusted():
        print(NOT_TRUSTED, file=sys.stderr)
        return 2
    if not screen_recording_granted():
        print(NO_SCREEN_RECORDING, file=sys.stderr)
        return 2
    sys.path.insert(0, str(ROOT / "tests" / "capture"))
    import ax_live

    out_dir = Path(tempfile.mkdtemp(prefix="seesaw-k8-"))
    with tempfile.TemporaryDirectory() as d:
        doc = Path(d) / "SeeSaw K8 crop probe.txt"
        doc.write_text("")  # no text: the frame is degraded, so a crop is due
        with ax_live.textedit(doc) as pid:
            print("bringing TextEdit to the front (it takes focus from this terminal)")
            if not bring_to_front(pid):
                print("TextEdit's window was not shown in time; run this again", file=sys.stderr)
                return 2
            default = crop_once(pid, out_dir, enabled=False)
            live = crop_once(pid, out_dir, enabled=True)
    report(default)
    report(live)
    problems = verdict(default, live)
    if not args.keep:
        for path in live.jpegs:
            path.unlink(missing_ok=True)
        out_dir.rmdir()
    print("PASS" if not problems else "FAIL: " + "; ".join(problems))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
