"""K6 live tests (``ax_live``): real AXObservers on a private TextEdit, run from this thread.

Only the test's own TextEdit (``ax_live.textedit``, opened with ``open -n``) is observed or
stopped; the owner's apps are never attached to. This thread is the run-loop thread: it
spins its CFRunLoop while the real ``ax-worker`` subscribes and captures. Run from a normal
terminal that holds Accessibility::

    uv run pytest --ax-live -m ax_live -s

The trust revoke/restore test also needs ``SEESAW_LIVE_REVOKE=1`` and the owner at System
Settings to switch the grant off and on again while it waits.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from ax_live import RecordingApi, password_window, stopped, textedit
from capture_fakes import FakeAdapter, Guard, Ids, PassScrubber

pytestmark = pytest.mark.ax_live

if sys.platform != "darwin":  # collected on Linux, skipped there by conftest
    pytest.skip("macOS only", allow_module_level=True)

from seesaw.capture.adapters.registry import default_registry  # noqa: E402
from seesaw.capture.axreader import AxFrames, probe_trust  # noqa: E402
from seesaw.capture.guards import CarbonSecureInput, focus_is_secure  # noqa: E402
from seesaw.capture.observer import AttachPolicy, AxObserverHost  # noqa: E402
from seesaw.capture.peek import PeekDeps, peek  # noqa: E402
from seesaw.capture.ports import TIMED_OUT, AppInfo  # noqa: E402
from seesaw.capture.pyobjc_ax import PyObjCAxApi, ax_frames, is_trusted  # noqa: E402
from seesaw.capture.pyobjc_runloop import CFRunLoopRun, PyObjCObserverFactory  # noqa: E402
from seesaw.capture.runtime import (  # noqa: E402
    AsyncBridge,
    CaptureRuntime,
    LoopThread,
    SystemClock,
    Worker,
)
from seesaw.capture.service import CaptureService  # noqa: E402
from seesaw.privacy.denylist import Denylist  # noqa: E402
from seesaw.privacy.scrubber import GitleaksScrubber  # noqa: E402


class Publisher:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        self.sent.append(data)


class Live:
    def __init__(self, *, policy: AttachPolicy | None = None, real_pipeline: bool = False):
        self.runloop = CFRunLoopRun()
        self.factory = PyObjCObserverFactory()
        self.loop = LoopThread()
        self.publisher = Publisher()
        self.body: list[float] = []
        clock = SystemClock()
        frames = ax_frames()
        adapter = FakeAdapter()
        self.service = CaptureService(
            reader=frames.reader(),
            adapters=default_registry() if real_pipeline else (lambda b: adapter),
            observers=_Unset(),
            scrubber=GitleaksScrubber() if real_pipeline else PassScrubber(),
            clock=clock,
            secure_input=CarbonSecureInput() if real_pipeline else Guard(),
            secure_field=focus_is_secure if real_pipeline else Guard(),
            new_id=Ids(),
            denylist=Denylist.default(),
            frames=frames if real_pipeline else None,
            trusted=is_trusted,
            trust_probe=partial(probe_trust, PyObjCAxApi()),
        )
        bridge = AsyncBridge(self.service, self.publisher, self.loop.loop)
        self.worker = Worker(self.service, clock=clock, on_queued=bridge.notify)
        self.host = AxObserverHost(
            PyObjCAxApi(), self.factory, self.runloop, self.worker, policy=policy or AttachPolicy()
        )
        self.service.set_observers(self.host)
        self.runtime = CaptureRuntime(self.service, self.worker)
        self.host.connect(self._timed, self.service.observer_failed)
        self.loop.start()
        self.worker.start()

    def _timed(self, pid: int, name: str) -> None:
        t = time.perf_counter()
        self.runtime.ax_notification(pid, name)
        self.body.append(time.perf_counter() - t)

    def spin_until(self, pred: Callable[[], bool], timeout_s: float) -> bool:
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            self.runloop.spin(0.02)
            try:
                if pred():
                    return True
            except RuntimeError:
                pass
        return False

    def close(self) -> None:
        self.worker.stop()
        self.loop.stop()


class _Unset:
    def attach(self, pid: int) -> None: ...
    def detach(self, pid: int, *, gone: bool = False) -> None: ...


def _write_value(pid: int, text: str) -> None:
    """Set the TextEdit text area's AXValue from another thread (IPC off the run loop)."""
    reader = ax_frames().reader()
    el = reader.focused_element(pid)
    assert el is not None
    assert el is not TIMED_OUT
    assert reader.set_attr(el, "AXValue", text) is True


@pytest.mark.parametrize("real_pipeline", [False, True], ids=["fake-adapter", "real-pipeline"])
def test_live_observer_attaches_on_the_worker_and_a_change_is_published(
    real_pipeline: bool,
) -> None:
    live = Live(real_pipeline=real_pipeline)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "k6-live.txt"
        path.write_text("k6 live")
        with textedit(path) as pid:
            try:
                live.runtime.app_launched(AppInfo(pid, "com.apple.TextEdit", "TextEdit"))
                assert live.spin_until(lambda: live.host.attached() == {pid}, 5)
                latencies = []
                for i in range(5):
                    before = len(live.publisher.sent)
                    writer = threading.Thread(target=_write_value, args=(pid, f"k6 edit {i}"))
                    writer.start()
                    assert live.spin_until(lambda b=before: len(live.publisher.sent) > b, 5)
                    writer.join()
                    latencies = live.service.latency_ms()
                    live.spin_until(lambda: False, 0.4)  # let the burst close
                body_ms = sorted(b * 1000 for b in live.body)
                print(
                    f"\nK6 live ({'real' if real_pipeline else 'fake'} pipeline): "
                    f"{len(body_ms)} AX callbacks, body max {body_ms[-1]:.3f} ms; "
                    f"settled->published ms: {[round(x) for x in latencies]}"
                )
                assert body_ms[-1] <= 5.0
            finally:
                live.close()


def test_live_attach_to_a_stopped_app_times_out_backs_off_and_quarantines() -> None:
    live = Live(policy=AttachPolicy(backoff_s=(0.1, 0.2)))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "k6-stopped.txt"
        path.write_text("k6 stopped")
        with textedit(path) as pid, stopped(pid):
            try:
                started = time.monotonic()
                live.runtime.app_launched(AppInfo(pid, "com.apple.TextEdit", "TextEdit"))
                assert live.spin_until(lambda: pid in live.service.quarantined(), 5)
                elapsed = time.monotonic() - started
                print(f"\nK6 live: stopped app quarantined after {elapsed * 1000:.0f} ms")
                assert live.host.stats["retry"] == 2
                assert live.host.stats["observer_timeout"] == 1
                assert elapsed < 1.5  # 3 x ~0.1 s timeouts + 0.3 s backoff, not 3 x 1.5 s
                assert live.factory.live() == 0  # the observer is not left behind
            finally:
                live.close()


def test_live_peek_of_a_private_textedit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "k6-peek.txt"
        path.write_text("k6 peek text")
        with textedit(path) as pid:
            app = AppInfo(pid, "com.apple.TextEdit", "TextEdit")
            deps = PeekDeps(
                frames=ax_frames(),
                frontmost=lambda: app,
                trusted=is_trusted,
                secure_input=CarbonSecureInput(),
                wait=lambda s: None,
            )
            out, err = io.StringIO(), io.StringIO()
            code = peek(deps, delay_s=0, out=out, err=err)
            assert code == 0, out.getvalue() + err.getvalue()
            body = json.loads(out.getvalue().split("\n", 1)[1])
            assert body["window"]["title"] == path.name
            assert body["ax"]["health"] in ("ok", "partial")


PROBE = "dev.seesaw.k7-probe"
"""A bundle id for the K7 password window (a bare Python process has none, and an empty
one is denylisted)."""
VALUE_READS = frozenset({"AXValue", "AXSelectedText", "AXText", "AXStringForRange"})


def _peek_probe(
    pid: int, secure_input: Callable[[], bool]
) -> tuple[int, dict[str, object], list[str]]:
    api = RecordingApi()
    app = AppInfo(pid, PROBE, "SeeSaw K7 probe")
    deps = PeekDeps(
        frames=AxFrames(api),
        frontmost=lambda: app,
        trusted=is_trusted,
        secure_input=secure_input,
        wait=lambda s: None,
    )
    out, err = io.StringIO(), io.StringIO()
    code = peek(deps, delay_s=0, out=out, err=err)
    doc = (
        json.loads(out.getvalue()) if code == 4 else {"out": out.getvalue(), "err": err.getvalue()}
    )
    return code, doc, list(api.names)


def test_live_password_field_is_suppressed_and_its_value_never_requested() -> None:
    """K7's witness: a real password field (``scripts/secure_field_window.py``) is seen as
    secure by the real predicate, its frame is dropped, and no value attribute of any
    element is requested over IPC."""
    with password_window() as pid:
        assert focus_is_secure(ax_frames().reader(), pid) is True

        # secure input held off: the secure-field guard alone must drop the frame
        code, doc, names = _peek_probe(pid, lambda: False)
        assert code == 4, doc
        assert doc["dropped"] == ["secure_field"], doc
        assert not VALUE_READS & set(names), names

        # the real guards: dropped by one of them (secure input is on while the field is key
        # in the active app; macOS may refuse to activate a window started from a terminal)
        code, doc, names = _peek_probe(pid, CarbonSecureInput())
        assert code == 4, doc
        dropped = doc["dropped"]
        assert isinstance(dropped, list)
        assert dropped, doc
        assert set(dropped) <= {"secure_input", "secure_field"}, doc
        assert not VALUE_READS & set(names), names


@pytest.mark.skipif(
    os.environ.get("SEESAW_LIVE_REVOKE") != "1",
    reason="owner step: set SEESAW_LIVE_REVOKE=1, then switch the Accessibility grant off "
    "and on again in System Settings while the test waits",
)
def test_live_trust_revoke_and_restore() -> None:
    """AXIsProcessTrusted() stays True through both toggles in a running process (owner
    probes, 2026-12-08); the revoke and the restore are seen through real AX reads."""
    live = Live()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "k6-revoke.txt"
        path.write_text("k6 revoke")
        with textedit(path) as pid:
            try:
                live.runtime.app_launched(AppInfo(pid, "com.apple.TextEdit", "TextEdit"))
                assert live.spin_until(lambda: live.host.attached() == {pid}, 5)
                print("\n>>> switch Accessibility OFF for this terminal now (120 s)", flush=True)
                t0 = time.monotonic()
                assert live.spin_until(lambda: pid not in live.service.observed(), 120)
                print(f">>> revoke seen after {time.monotonic() - t0:.1f} s; switch it ON again")
                t1 = time.monotonic()
                assert live.spin_until(lambda: live.host.attached() == {pid}, 120)
                print(f">>> restore seen, re-attached after {time.monotonic() - t1:.1f} s")
                counters = live.service.counters()
                assert counters["trust_revoked"] == 1
                assert counters["trust_restored"] == 1
                assert live.service.quarantined() == frozenset()
            finally:
                live.close()


class _Recorder:
    """A ``CaptureRuntime`` stand-in that only records; nothing is attached or read."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, int, str]] = []

    def app_launched(self, app: AppInfo) -> None:
        self.seen.append(("launch", app.pid, app.bundle_id))

    def app_terminated(self, pid: int) -> None:
        self.seen.append(("terminate", pid, ""))

    def app_activated(self, pid: int, app: AppInfo | None = None) -> None:
        self.seen.append(("activate", pid, ""))


def test_live_workspace_watcher_sees_a_private_textedit_launch_and_terminate() -> None:
    from seesaw.capture.pyobjc_runloop import WorkspaceWatcher

    runloop = CFRunLoopRun()
    rec = _Recorder()
    watcher = WorkspaceWatcher(rec)  # type: ignore[arg-type]
    watcher.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "k6-watch.txt"
            path.write_text("k6 watch")
            with textedit(path) as pid:
                end = time.monotonic() + 5
                while ("launch", pid, "com.apple.TextEdit") not in rec.seen:
                    assert time.monotonic() < end, "launch not seen"
                    runloop.spin(0.05)
            end = time.monotonic() + 5
            while ("terminate", pid, "") not in rec.seen:
                assert time.monotonic() < end, "terminate not seen"
                runloop.spin(0.05)
    finally:
        watcher.stop()
