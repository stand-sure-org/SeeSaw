"""``seesaw peek`` (dev only, owner-approved 2026-12-08): one capture, printed, never sent.

After a short delay (default 3 s, to switch to the app you want), the frontmost app is
captured ONCE through the full pipeline: denylist, adapter resolve, secure-input and
secure-field guards, the real AX reader (one frame budget), scrubber and URL sanitiser. The
raw event that would have been published is printed to stdout as JSON; a dropped frame
prints its drop reason instead.

**It cannot publish, by construction.** Nothing here builds a ``RawPublisher``, a NATS client
or the asyncio thread, and ``CaptureService.flush`` is never called: the event leaves the
service as a value (``take_outbox``). No observer is attached (``_NoObservers``) and no run
loop is entered beyond spinning it during the delay. No file is written. The test
``tests/capture/test_peek.py`` runs the command in a fresh interpreter under an audit hook
and checks that no socket is opened, no file is opened for writing, and ``nats`` is never
imported.

The guards are the real ones (K7, ``seesaw.capture.guards``): ``focus_is_secure`` (a
focus, role or subrole that does not answer, or an ``AXSecureTextField``, is secure) and
``CarbonSecureInput`` (``IsSecureEventInputEnabled()`` via ctypes; a failure counts as on).

Exit codes: 0 an event was captured; 4 the frame was dropped (reason printed); 3 this process
is not trusted for Accessibility (``AXIsProcessTrusted()`` says so, or an AX call answered
-25211, which a stale True from it can hide); 1 no frontmost regular app.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO

from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.guards import CarbonSecureInput, focus_is_secure
from seesaw.capture.ids import new_ulid
from seesaw.capture.ports import AppInfo, AxFrames, CropSink, SecureInput
from seesaw.capture.runtime import SystemClock
from seesaw.capture.service import CaptureConfig, CaptureService
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.scrubber import GitleaksScrubber

UNTRUSTED = (
    "seesaw peek: this process is not trusted for Accessibility. Grant it to the terminal "
    "app you run seesaw from (System Settings > Privacy & Security > Accessibility; on "
    "macOS 27 'Device Control and Data Access'), then run it again."
)
_NOT_REASONS = frozenset({"queue_overflow", "outbox_overflow", "queued", "debounced"})


@dataclass(frozen=True, slots=True)
class PeekDeps:
    frames: AxFrames
    frontmost: Callable[[], AppInfo | None]
    trusted: Callable[[], bool]
    secure_input: SecureInput
    wait: Callable[[float], None]
    """Wait out the delay; the live one spins the run loop so NSWorkspace stays current."""


class _NoObservers:
    """Peek observes nothing: no AXObserver, no notification IPC."""

    def attach(self, pid: int) -> None:
        return None

    def detach(self, pid: int, *, gone: bool = False) -> None:
        return None


def capture_service(deps: PeekDeps, *, crops: CropSink | None = None) -> CaptureService:
    """The real pipeline with no publisher and no observers: events leave it only through
    ``take_outbox``. Peek and ``scripts/k7_guards.py`` use it; ``scripts/k8_crop.py`` adds a
    crop sink (peek itself never does)."""
    return CaptureService(
        reader=deps.frames().reader(),
        adapters=default_registry(),
        observers=_NoObservers(),
        scrubber=GitleaksScrubber(),
        clock=SystemClock(),
        secure_input=deps.secure_input,
        secure_field=focus_is_secure,
        new_id=new_ulid,
        denylist=Denylist.default(),
        config=CaptureConfig(trailing_ms=1, max_wait_ms=1),
        frames=deps.frames,
        trusted=deps.trusted,
        crops=crops,
    )


def drop_reasons(service: CaptureService) -> list[str]:
    """The drop reasons counted so far (bookkeeping counters left out)."""
    return sorted(k for k, v in service.counters().items() if v and k not in _NOT_REASONS)


def peek(deps: PeekDeps, *, delay_s: float, out: TextIO, err: TextIO) -> int:
    if not deps.trusted():
        print(UNTRUSTED, file=err)
        return 3
    deps.wait(max(0.0, delay_s))
    app = deps.frontmost()
    if app is None:
        print("seesaw peek: no frontmost regular app", file=err)
        return 1
    service = capture_service(deps)
    service.on_launch(app)
    service.signal(app.pid, "activate")
    time.sleep(0.005)  # past the 1 ms debounce
    service.step()
    events = service.take_outbox()
    if not events and service.counters()["permission_missing"]:
        print(UNTRUSTED, file=err)  # an AX call answered -25211: the hint was stale
        return 3
    if not events:
        reasons = drop_reasons(service)
        doc = {"app": app.bundle_id, "pid": app.pid, "dropped": reasons or ["nothing_due"]}
        print(json.dumps(doc), file=out)
        return 4
    for built in events:
        print(f"# subject {built.subject} (not published: seesaw peek never publishes)", file=out)
        print(json.dumps(json.loads(built.data), indent=2, ensure_ascii=False), file=out)
    return 0


def _live_deps() -> PeekDeps | None:
    if sys.platform != "darwin":
        return None
    from seesaw.capture.pyobjc_ax import ax_frames, is_trusted
    from seesaw.capture.pyobjc_runloop import CFRunLoopRun, frontmost_app

    runloop = CFRunLoopRun()
    frontmost_app()  # touch NSWorkspace now, so spinning keeps it current over the delay

    def wait(seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            runloop.spin(min(left, 0.1))

    return PeekDeps(
        frames=ax_frames(),
        frontmost=frontmost_app,
        trusted=is_trusted,
        secure_input=CarbonSecureInput(),
        wait=wait,
    )


def run(delay_s: float) -> int:
    """The CLI entry: live deps (macOS, PyObjC), stdout and stderr."""
    deps = _live_deps()
    if deps is None:
        print("seesaw peek: macOS only", file=sys.stderr)
        return 2
    return peek(deps, delay_s=delay_s, out=sys.stdout, err=sys.stderr)
