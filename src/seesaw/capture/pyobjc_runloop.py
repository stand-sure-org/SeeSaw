"""The run-loop thread over PyObjC (K6): NSApplication accessory, NSWorkspace, AXObservers.

macOS only; PyObjC is imported when these are constructed, never at module import, so Linux
CI imports this module and skips the live tests. Everything here runs on the run-loop thread
(the process's first thread) except ``CFRunLoopRun.perform``, which any thread may call.

- ``CFRunLoopRun``: the ``RunLoop`` port: ``CFRunLoopPerformBlock`` + ``CFRunLoopWakeUp``
  on the run loop it was made on; ``run`` spins it until a stop event (signal handlers get a
  chance every ``slice_s``).
- ``PyObjCObserverFactory``: the ``ObserverFactory`` port: ``AXObserverCreate`` and
  ``CFRunLoopAddSource`` in the common modes, no IPC. The callback body only hands
  ``(pid, notification)`` on (``AxObserverHost._notify``). Handles keep the observer, its
  source and the PyObjC callback alive until ``destroy``.
- ``WorkspaceWatcher``: NSWorkspace did-launch / did-terminate / did-activate, for regular
  apps (``NSApplicationActivationPolicyRegular``), to ``CaptureRuntime``.
- ``build_live``: wires the real pieces: ``CaptureService(frames=pyobjc_ax.ax_frames(),
  trusted=pyobjc_ax.is_trusted)``, the observer host, the worker, the asyncio thread and the
  bridge to an INJECTED ``RawPublisher`` (K9 builds the NATS one).
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.axreader import probe_trust
from seesaw.capture.ids import new_ulid
from seesaw.capture.observer import AttachPolicy, AxObserverHost
from seesaw.capture.ports import AppInfo, RawPublisher, SecureField, SecureInput
from seesaw.capture.pyobjc_ax import ObserverHandle, PyObjCAxApi, ax_frames, is_trusted
from seesaw.capture.runtime import AsyncBridge, CaptureRuntime, LoopThread, SystemClock, Worker
from seesaw.capture.service import CaptureConfig, CaptureService
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.scrubber import GitleaksScrubber

REGULAR = 0  # NSApplicationActivationPolicyRegular
ACCESSORY = 1  # NSApplicationActivationPolicyAccessory


def app_info(running: Any) -> AppInfo | None:
    """An ``NSRunningApplication`` as ``AppInfo``; None for non-regular apps."""
    if running is None or int(running.activationPolicy()) != REGULAR:
        return None
    return AppInfo(
        pid=int(running.processIdentifier()),
        bundle_id=str(running.bundleIdentifier() or ""),
        name=str(running.localizedName() or ""),
    )


def running_apps() -> list[AppInfo]:
    import AppKit

    apps = AppKit.NSWorkspace.sharedWorkspace().runningApplications()
    return [a for a in (app_info(r) for r in apps) if a is not None]


def frontmost_app() -> AppInfo | None:
    """The frontmost regular app. NSWorkspace updates this from notifications delivered on
    the run loop, so a process that never spins its run loop can read a stale value: spin
    it first (``CFRunLoopRun.spin``)."""
    import AppKit

    return app_info(AppKit.NSWorkspace.sharedWorkspace().frontmostApplication())


class CFRunLoopRun:
    """The ``RunLoop`` port over the CFRunLoop of the thread that made it."""

    def __init__(self) -> None:
        import CoreFoundation as CF

        self._cf: Any = CF
        self._rl = CF.CFRunLoopGetCurrent()
        self.thread = threading.current_thread()

    def perform(self, fn: Callable[[], None]) -> None:
        def block() -> None:  # PyObjC makes blocks from functions only (not partials)
            with contextlib.suppress(Exception):  # never raise into the run loop
                fn()

        self._cf.CFRunLoopPerformBlock(self._rl, self._cf.kCFRunLoopCommonModes, block)
        self._cf.CFRunLoopWakeUp(self._rl)

    def spin(self, seconds: float) -> None:
        """Run the run loop for ``seconds`` (sources, timers, notifications are serviced)."""
        self._cf.CFRunLoopRunInMode(self._cf.kCFRunLoopDefaultMode, seconds, False)

    def run(self, stop: threading.Event, slice_s: float = 0.25) -> None:
        while not stop.is_set():
            self.spin(slice_s)


class PyObjCObserverFactory:
    """The ``ObserverFactory`` port. Run-loop thread only."""

    def __init__(self) -> None:
        import ApplicationServices as AS
        import CoreFoundation as CF
        import objc

        self._ax: Any = AS
        self._cf: Any = CF
        self._objc: Any = objc
        self._live: dict[int, ObserverHandle] = {}

    def create(self, pid: int, on_notification: Callable[[int, str], None]) -> object:
        AS, CF = self._ax, self._cf

        def body(observer: object, element: object, notification: object, refcon: object) -> None:
            with contextlib.suppress(Exception):  # never raise into the run loop
                on_notification(pid, str(notification))

        callback = self._objc.callbackFor(AS.AXObserverCreate)(body)
        err, observer = AS.AXObserverCreate(pid, callback, None)
        if err != 0 or observer is None:
            raise OSError(f"AXObserverCreate answered {err}")
        source = AS.AXObserverGetRunLoopSource(observer)
        CF.CFRunLoopAddSource(CF.CFRunLoopGetCurrent(), source, CF.kCFRunLoopCommonModes)
        handle = ObserverHandle(observer, source, callback, pid)
        self._live[id(handle)] = handle
        return handle

    def destroy(self, observer: object) -> None:
        if not isinstance(observer, ObserverHandle):
            return
        CF = self._cf
        CF.CFRunLoopRemoveSource(
            CF.CFRunLoopGetCurrent(), observer.source, CF.kCFRunLoopCommonModes
        )
        self._live.pop(id(observer), None)

    def live(self) -> int:
        return len(self._live)


class WorkspaceWatcher:
    """NSWorkspace launch/terminate/activate -> ``CaptureRuntime`` (run-loop thread)."""

    def __init__(self, runtime: CaptureRuntime) -> None:
        import AppKit

        self._appkit: Any = AppKit
        self._runtime = runtime
        self._center = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()
        self._tokens: list[Any] = []

    def start(self) -> list[AppInfo]:
        """Subscribe, then report the regular apps already running (launch each)."""
        AK = self._appkit
        for name, handler in (
            (AK.NSWorkspaceDidLaunchApplicationNotification, self._launched),
            (AK.NSWorkspaceDidTerminateApplicationNotification, self._terminated),
            (AK.NSWorkspaceDidActivateApplicationNotification, self._activated),
        ):
            token = self._center.addObserverForName_object_queue_usingBlock_(
                name, None, None, handler
            )
            self._tokens.append(token)
        apps = running_apps()
        for app in apps:
            self._runtime.app_launched(app)
        return apps

    def stop(self) -> None:
        for token in self._tokens:
            self._center.removeObserver_(token)
        self._tokens.clear()

    def _app(self, note: Any) -> Any:
        info = note.userInfo() or {}
        return info.get(self._appkit.NSWorkspaceApplicationKey)

    def _launched(self, note: Any) -> None:
        with contextlib.suppress(Exception):
            app = app_info(self._app(note))
            if app is not None:
                self._runtime.app_launched(app)

    def _terminated(self, note: Any) -> None:
        with contextlib.suppress(Exception):
            running = self._app(note)
            if running is not None:
                self._runtime.app_terminated(int(running.processIdentifier()))

    def _activated(self, note: Any) -> None:
        with contextlib.suppress(Exception):
            running = self._app(note)
            if running is not None:
                self._runtime.app_activated(int(running.processIdentifier()))


def accessory_app() -> None:
    """``NSApplication`` with the accessory activation policy: no Dock icon, no menu bar."""
    import AppKit

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(ACCESSORY)
    app.finishLaunching()


@dataclass
class LiveCapture:
    service: CaptureService
    host: AxObserverHost
    worker: Worker
    runtime: CaptureRuntime
    runloop: CFRunLoopRun
    factory: PyObjCObserverFactory
    loop_thread: LoopThread
    watcher: WorkspaceWatcher
    stop_event: threading.Event = field(default_factory=threading.Event)

    def start(self) -> list[AppInfo]:
        self.loop_thread.start()
        self.worker.start()
        return self.watcher.start()

    def run(self) -> None:
        """Spin the run loop until ``stop_event`` is set (call on the run-loop thread)."""
        self.runloop.run(self.stop_event)

    def close(self) -> None:
        self.watcher.stop()
        self.worker.stop()
        self.loop_thread.stop()


def build_live(
    publisher: Callable[[LoopThread], RawPublisher],
    *,
    secure_input: SecureInput,
    secure_field: SecureField,
    config: CaptureConfig | None = None,
    policy: AttachPolicy | None = None,
    denylist: Denylist | None = None,
    trust_poll_s: float = 1.0,
) -> LiveCapture:
    """Wire the live capture on the calling (run-loop) thread. ``publisher`` is given the
    asyncio thread and returns the ``RawPublisher`` to flush to: K9 passes the NATS one;
    the K6 bench passes a measuring one. Nothing here builds a NATS client."""
    accessory_app()
    api = PyObjCAxApi()
    frames = ax_frames()
    clock = SystemClock()
    runloop = CFRunLoopRun()
    factory = PyObjCObserverFactory()
    loop_thread = LoopThread()
    service = CaptureService(
        reader=frames.reader(),
        adapters=default_registry(),
        observers=_Pending(),
        scrubber=GitleaksScrubber(),
        clock=clock,
        secure_input=secure_input,
        secure_field=secure_field,
        new_id=new_ulid,
        denylist=denylist or Denylist.default(),
        config=config or CaptureConfig(),
        frames=frames,
        trusted=is_trusted,
        trust_probe=partial(probe_trust, api),
    )
    bridge = AsyncBridge(service, publisher(loop_thread), loop_thread.loop)
    worker = Worker(service, clock=clock, on_queued=bridge.notify, trust_poll_s=trust_poll_s)
    host = AxObserverHost(api, factory, runloop, worker, policy=policy or AttachPolicy())
    service.set_observers(host)
    runtime = CaptureRuntime(service, worker)
    host.connect(runtime.ax_notification, service.observer_failed)
    watcher = WorkspaceWatcher(runtime)
    return LiveCapture(service, host, worker, runtime, runloop, factory, loop_thread, watcher)


class _Pending:
    """Placeholder until ``set_observers``: the host needs the worker, which needs the
    service."""

    def attach(self, pid: int) -> None:
        raise RuntimeError("observers not set")

    def detach(self, pid: int, *, gone: bool = False) -> None:
        raise RuntimeError("observers not set")
