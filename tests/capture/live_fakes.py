"""A live capture without macOS (K9a slice C): what ``run_capture`` drives, over fakes.

``FakeLive`` is a real ``CaptureService`` (fake AX reader and adapter, the given scrubber and
denylist), a real ``Worker`` thread on the real clock and a real ``AsyncBridge`` on the
caller's asyncio thread, so threading, the outbox and the flush behave as in production.
Only the run-loop thread is faked: ``run`` waits for ``stop_event`` (after running
``on_run`` on that thread, the test's script). ``emit`` makes one app's focus frame.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from capture_fakes import FakeAdapter, FakeObservers, FakeReader, Guard, extraction

from seesaw.capture.app import LiveRequest
from seesaw.capture.ids import new_ulid
from seesaw.capture.ports import AppInfo
from seesaw.capture.runtime import AsyncBridge, SystemClock, Worker
from seesaw.capture.service import CaptureConfig, CaptureService

APP = AppInfo(pid=4242, bundle_id="com.mitchellh.ghostty", name="Ghostty")


@dataclass
class FakeLive:
    request: LiveRequest
    service: CaptureService
    worker: Worker
    bridge: AsyncBridge
    on_run: Callable[[FakeLive], None] | None = None
    crops: Any = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    notified: int = 0
    events: list[str] = field(default_factory=list)
    run_timeout_s: float = 30.0

    def start(self) -> list[AppInfo]:
        self.events.append("start")
        self.worker.start()
        self.worker.submit(lambda: self.service.on_launch(APP))
        return [APP]

    def run(self) -> None:
        self.events.append("run")
        if self.on_run is not None:
            self.on_run(self)
        if not self.stop_event.wait(self.run_timeout_s):
            raise AssertionError("FakeLive.run: nothing stopped the run within the timeout")

    def stop_producers(self) -> None:
        self.events.append("stop_producers")
        self.worker.stop()

    def close(self) -> None:
        self.events.append("close")
        self.worker.stop()

    def notify(self) -> None:
        self.notified += 1
        self.bridge.notify()

    def submit(self, fn: Callable[[], None]) -> None:
        self.worker.submit(fn)

    async def drain(self) -> None:
        await self.bridge.drain()

    def emit(self, app: AppInfo = APP) -> None:
        """One focus frame for ``app`` (debounced, then captured on the worker)."""
        self.service.signal(app.pid, "AXFocusedUIElementChanged")
        self.worker.wake()


class DistinctAdapter(FakeAdapter):
    """Each frame gets its own title and text (``build <n>``), so the gate neither dedupes
    nor aggregates two frames: each raw event becomes its own memo."""

    def extract(self, reader: Any, pid: int) -> Any:
        self.result = extraction(
            title=f"build {len(self.extracted) + 1}",
            text=f"compiling module {len(self.extracted) + 1} finished, 0 warnings",
            health="ok",
        )
        return super().extract(reader, pid)


def fake_live_builder(
    made: list[FakeLive],
    *,
    on_run: Callable[[FakeLive], None] | None = None,
    trailing_ms: float = 10,
    distinct: bool = False,
) -> Callable[[LiveRequest], FakeLive]:
    def build(req: LiveRequest) -> FakeLive:
        adapter: FakeAdapter = (
            DistinctAdapter(adapter_id="terminal")
            if distinct
            else FakeAdapter(
                adapter_id="terminal",
                result=extraction(title="notes.md", text="a build finished", health="ok"),
            )
        )
        service = CaptureService(
            reader=FakeReader(),
            adapters=lambda bundle_id: adapter,
            observers=FakeObservers(),
            scrubber=req.scrubber,
            clock=SystemClock(),
            secure_input=Guard(),
            secure_field=lambda reader, pid: False,
            new_id=new_ulid,
            denylist=req.denylist,
            config=CaptureConfig(trailing_ms=trailing_ms, max_wait_ms=max(trailing_ms, 50)),
            on_published=req.on_published,
        )
        bridge = AsyncBridge(service, req.publisher, req.loop_thread.loop)
        live: FakeLive

        def on_queued() -> None:
            live.notify()

        worker = Worker(service, clock=SystemClock(), on_queued=on_queued, trust_poll_s=0.05)
        live = FakeLive(req, service, worker, bridge, on_run=on_run)
        made.append(live)
        return live

    return build
