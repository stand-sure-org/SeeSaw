"""K9a slice C: ``run_capture`` over fakes (no NATS server, no macOS).

The edges come in through ``CaptureDeps``: a fake connection (JetStream publishes and core
heartbeats recorded in one ordered log), ``FakeLive`` (a real service, worker and bridge; a
faked run loop) and a fake signal installer. Covered here:

- start order: scrubber rules and the denylist before any connection; a rules error or a
  failed connect raises before anything else is built;
- raw events go out through JetStream with ``Nats-Msg-Id`` under the capture API prefix;
- an event kept across an outage goes out on reconnect, and on a heartbeat tick;
- the stop path: producers stop, a final bounded drain, a ``stopping`` beat, the connection
  flushed and closed, signals restored, exit 0; an overrun exits 1;
- the denylist hot reload (poll) only adds, and keeps the last good one on a bad file;
- the real signal installer.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import nats.errors
import pytest
from live_fakes import APP, FakeLive, fake_live_builder

from seesaw.capture import app as capture_app
from seesaw.capture.app import CaptureDeps, DenylistWatcher, install_stop_signals, run_capture
from seesaw.capture.config import CaptureSettings, NatsSettings
from seesaw.capture.crops import CropConfig
from seesaw.capture.ports import PublishDeferred
from seesaw.nats.accounts import API_PREFIX
from seesaw.nats.topology import HEALTH_CAPTURE, TOPOLOGY
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.rules import RulesError

PASSWORD = "pw-" + secrets.token_hex(4)


class PassScrubber:
    version = "fake-1"

    def scrub(self, value: str) -> tuple[str, dict[str, int]]:
        return value, {}


class FakeJs:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self.log = log
        self.fail: BaseException | None = None
        self.calls = 0
        self.raw: list[tuple[str, bytes, str, dict[str, str]]] = []

    async def publish(
        self, subject: str, data: bytes, *, stream: str, headers: dict[str, str]
    ) -> None:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        self.raw.append((subject, data, stream, headers))
        self.log.append(("raw", headers["Nats-Msg-Id"]))


class FakeNc:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self.log = log
        self.js = FakeJs(log)
        self.js_kwargs: dict[str, Any] = {}
        self.beats: list[dict[str, Any]] = []
        self.closed = False
        self.hang_close = False
        self.is_connected = True

    def jetstream(self, **kwargs: Any) -> FakeJs:
        self.js_kwargs = kwargs
        self.log.append(("jetstream", kwargs.get("prefix")))
        return self.js

    async def publish(self, subject: str, data: bytes) -> None:
        assert subject == HEALTH_CAPTURE
        doc = json.loads(data)
        self.beats.append(doc)
        self.log.append(("beat", doc["status"]))

    async def flush(self, timeout: float = 10) -> None:
        self.log.append(("flush", None))

    async def close(self) -> None:
        if self.hang_close:
            await asyncio.sleep(3600)
        self.closed = True
        self.log.append(("close", None))


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        *,
        on_run: Callable[[FakeLive], None] | None = None,
        heartbeat_s: float = 3600.0,
        connect_error: BaseException | None = None,
        scrubber_error: BaseException | None = None,
        shutdown_timeout_s: float = 10.0,
        connect_errors: tuple[BaseException, ...] = (),
        on_connect: Callable[[int], None] | None = None,
        **deps: Any,
    ) -> None:
        self.log: list[tuple[str, Any]] = []
        self.connects = 0
        pending = list(connect_errors)
        self.nc = FakeNc(self.log)
        self.made: list[FakeLive] = []
        self.on_reconnected: Callable[[], None] | None = None
        self.connect_settings: NatsSettings | None = None
        self.stop: Callable[[], None] | None = None
        self.restored = 0
        self.settings = CaptureSettings(
            nats=NatsSettings(heartbeat_s=heartbeat_s, password=PASSWORD),
        )
        self.config_path = tmp_path / "capture.toml"
        builder = fake_live_builder(self.made, on_run=on_run)

        def scrubber() -> PassScrubber:
            self.log.append(("scrubber", None))
            if scrubber_error is not None:
                raise scrubber_error
            return PassScrubber()

        async def connect(settings: NatsSettings, on_reconnected: Callable[[], None]) -> FakeNc:
            self.log.append(("connect", None))
            self.connects += 1
            self.connect_settings = settings
            self.on_reconnected = on_reconnected
            if on_connect is not None:
                on_connect(self.connects)
            if pending:
                raise pending.pop(0)
            if connect_error is not None:
                raise connect_error
            return self.nc

        def build(req: Any) -> FakeLive:
            self.log.append(("build_live", None))
            return builder(req)

        def install(stop: Callable[[], None]) -> Callable[[], None]:
            self.log.append(("signals", None))
            self.stop = stop

            def restore() -> None:
                self.restored += 1

            return restore

        defaults: dict[str, Any] = {
            "scrubber": scrubber,
            "connect": connect,
            "build_live": build,
            "install_signals": install,
            "reload_poll_s": 0.02,
            "shutdown_timeout_s": shutdown_timeout_s,
        }
        self.deps = CaptureDeps(config_path=self.config_path, **(defaults | deps))

    def run(self) -> int:
        return run_capture(self.settings, self.deps)

    @property
    def live(self) -> FakeLive:
        return self.made[0]

    def names(self) -> list[str]:
        return [name for name, _ in self.log]


def wait_for(pred: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return False


def asyncio_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "asyncio" and t.is_alive()]


# --- start order -------------------------------------------------------------------------------


def test_a_rules_error_raises_before_any_connection(tmp_path: Path) -> None:
    before = len(asyncio_threads())
    r = Rig(tmp_path, scrubber_error=RulesError("rule x: regex did not compile"))
    with pytest.raises(RulesError):
        r.run()
    assert r.names() == ["scrubber"]
    assert len(asyncio_threads()) == before


def test_a_failed_first_connect_raises_and_builds_nothing(tmp_path: Path) -> None:
    before = len(asyncio_threads())
    r = Rig(tmp_path, connect_error=nats.errors.NoServersError())
    with pytest.raises(nats.errors.NoServersError):
        r.run()
    assert r.names() == ["scrubber", "connect"]
    assert r.made == []
    assert wait_for(lambda: len(asyncio_threads()) == before)


def test_start_order_and_the_capture_credentials(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    names = r.names()
    order = ["scrubber", "connect", "jetstream", "build_live", "signals"]
    assert [n for n in names if n in order] == order
    assert names.index("beat") > names.index("build_live")  # the first beat after (e)
    assert r.live.events[:2] == ["start", "run"]
    assert r.nc.js_kwargs["prefix"] == API_PREFIX
    assert r.connect_settings is not None
    assert r.connect_settings.password == PASSWORD
    assert r.live.request.denylist == r.settings.denylist()
    assert isinstance(r.live.request.scrubber, PassScrubber)


def test_the_live_capture_gets_the_settings_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's adapter overrides and private-window markers (fail open if dropped)."""
    made: list[object] = []
    real = CaptureSettings.registry

    def spy(self: CaptureSettings) -> object:
        made.append(real(self))
        return made[-1]

    monkeypatch.setattr(CaptureSettings, "registry", spy)

    def script(live: FakeLive) -> None:
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    assert len(made) == 1
    assert r.live.request.registry is made[0]


def test_the_default_live_builder_forwards_every_privacy_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``build_live_capture`` (the Mac path every other test replaces) hands ``build_live``
    the request's registry, denylist, scrubber, config, loop thread, publisher and store, and
    the real secure-input and secure-field guards."""
    import seesaw.capture.guards as guards
    import seesaw.capture.pyobjc_runloop as runloop
    from seesaw.capture.app import LiveRequest, build_live_capture
    from seesaw.capture.crops import CropConfig
    from seesaw.capture.runtime import LoopThread

    class StubSecureInput:
        def __call__(self) -> bool:
            return True

    seen: dict[str, Any] = {}

    def recorder(publisher: Any, **kwargs: Any) -> str:
        seen["publisher"] = publisher
        seen.update(kwargs)
        return "live"

    monkeypatch.setattr(guards, "CarbonSecureInput", StubSecureInput)
    monkeypatch.setattr(runloop, "build_live", recorder)
    settings = CaptureSettings(crops=CropConfig(enabled=True))
    loop_thread = LoopThread()
    req = LiveRequest(
        settings=settings,
        publisher=object(),  # type: ignore[arg-type]
        store=object(),  # type: ignore[arg-type]
        loop_thread=loop_thread,
        scrubber=PassScrubber(),
        denylist=Denylist.default().with_extra(["com.example.Diary"]),
        registry=settings.registry(),
    )
    assert build_live_capture(req) == "live"
    assert seen["adapters"] is req.registry
    assert seen["denylist"] is req.denylist
    assert seen["scrubber"] is req.scrubber
    assert seen["config"] == settings.capture_config()
    assert seen["config"].crops.enabled is True
    assert seen["loop_thread"] is loop_thread
    assert seen["publisher"](loop_thread) is req.publisher
    assert seen["store"](loop_thread) is req.store
    assert isinstance(seen["secure_input"], StubSecureInput)
    assert seen["secure_field"] is guards.focus_is_secure
    loop_thread.loop.close()


# --- publishing, retry after an outage --------------------------------------------------------


def test_a_raw_event_goes_out_through_jetstream_with_its_msg_id(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        live.emit()
        assert wait_for(lambda: len(r.nc.js.raw) == 1)
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    ((subject, data, stream, headers),) = r.nc.js.raw
    doc = json.loads(data)
    assert subject.startswith("seesaw.raw.v1.")
    assert stream == TOPOLOGY.raw.name
    assert headers == {"Nats-Msg-Id": doc["id"]}
    assert doc["app"]["bundle_id"] == APP.bundle_id


def _held_event(r: Rig, live: FakeLive) -> None:
    """Emit one event while JetStream times out: it is kept, not dropped."""
    r.nc.js.fail = nats.errors.TimeoutError()
    live.emit()
    assert wait_for(lambda: live.service.counters()["publish_deferred"] >= 1)
    assert live.service.pending() == 1
    r.nc.js.fail = None


def test_a_reconnect_sends_what_was_kept_during_the_outage(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        _held_event(r, live)
        time.sleep(0.2)
        assert r.nc.js.raw == []  # nothing retries by itself (no tick: heartbeat_s is 1 h)
        assert r.on_reconnected is not None
        r.on_reconnected()
        assert wait_for(lambda: len(r.nc.js.raw) == 1)
        assert live.service.pending() == 0
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0


def test_while_disconnected_nothing_reaches_jetstream_and_the_event_is_kept(
    tmp_path: Path,
) -> None:
    """Red team 2026-12-10: nats-py queues a publish made while reconnecting instead of
    refusing it, so each retry would stack a copy in the client's buffer. While the connection
    is down the publisher defers without calling JetStream; the reconnect sends the event once."""

    def script(live: FakeLive) -> None:
        r.nc.is_connected = False
        live.emit()
        assert wait_for(lambda: live.service.counters()["publish_deferred"] >= 1)
        assert r.nc.js.calls == 0
        assert live.service.pending() == 1
        r.nc.is_connected = True
        assert r.on_reconnected is not None
        r.on_reconnected()
        assert wait_for(lambda: len(r.nc.js.raw) == 1)
        assert r.nc.js.calls == 1
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0


def test_the_crop_store_defers_without_touching_nats_while_disconnected(tmp_path: Path) -> None:
    """PR #45 review: the crop store's ``connected`` wiring, as ``run_capture`` builds it."""

    def script(live: FakeLive) -> None:
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    r.nc.is_connected = False
    with pytest.raises(PublishDeferred) as info:  # FakeJs has no object_store: no bind
        asyncio.run(r.live.request.store.put("x.jpg", b"\xff\xd8"))
    assert str(info.value) == "Disconnected"


def test_a_heartbeat_tick_sends_what_was_kept_on_an_idle_desktop(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        _held_event(r, live)
        assert wait_for(lambda: len(r.nc.js.raw) == 1, timeout_s=3)  # no reconnect call
        assert live.service.pending() == 0
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script, heartbeat_s=0.1)
    assert r.run() == 0


# --- stop ----------------------------------------------------------------------------------------


def test_the_signal_handler_stops_cleanly_with_a_stopping_beat(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        assert r.stop is not None
        r.stop()  # what SIGTERM/SIGINT call

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    names = r.names()
    assert r.nc.beats[0]["status"] == "running"
    assert r.nc.beats[-1]["status"] == "stopping"
    assert names.index("flush") > len(names) - 1 - names[::-1].index("beat")
    assert names[-1] == "close"
    assert r.nc.closed
    assert r.restored == 1
    assert r.live.events[-1] == "close"
    assert "stop_producers" in r.live.events


def test_the_stop_path_drains_kept_events_before_the_stopping_beat(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        r.nc.js.fail = nats.errors.TimeoutError()
        live.emit()
        assert wait_for(lambda: live.service.counters()["publish_deferred"] >= 1)
        r.nc.js.fail = None  # back, but nothing has notified the flush yet
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    names = r.names()
    assert names.index("raw") < names.index("close")
    stopping = [i for i, (n, s) in enumerate(r.log) if n == "beat" and s == "stopping"]
    assert stopping
    assert names.index("raw") < stopping[0]
    assert r.nc.beats[-1]["outbox"]["text"] == 0


def test_a_shutdown_that_overruns_exits_1(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    def script(live: FakeLive) -> None:
        r.nc.hang_close = True
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script, shutdown_timeout_s=0.5)
    started = time.monotonic()
    assert r.run() == 1
    assert time.monotonic() - started < 5
    assert "capture_shutdown_timeout" in [getattr(x, "event", "") for x in caplog.records]
    assert r.restored == 1


def test_a_failing_final_drain_still_sends_stopping_and_closes(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        async def broken() -> None:
            raise RuntimeError("flush bug")

        live.drain = broken  # type: ignore[method-assign]
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    assert r.run() == 0
    assert r.nc.beats[-1]["status"] == "stopping"
    assert r.nc.closed


def test_a_failing_signal_installer_still_stops_cleanly_and_exits_1(tmp_path: Path) -> None:
    r = Rig(tmp_path)

    def broken(stop: Callable[[], None]) -> Callable[[], None]:
        raise ValueError("signal only works in main thread")

    deps = CaptureDeps(
        config_path=r.config_path,
        scrubber=r.deps.scrubber,
        connect=r.deps.connect,
        build_live=r.deps.build_live,
        install_signals=broken,
    )
    assert run_capture(r.settings, deps) == 1
    assert r.nc.beats[-1]["status"] == "stopping"
    assert r.nc.closed
    assert "run" not in r.live.events


def test_a_failure_after_connecting_closes_the_connection(tmp_path: Path) -> None:
    r = Rig(tmp_path)

    def broken(req: Any) -> FakeLive:
        raise RuntimeError("AppKit said no")

    deps = CaptureDeps(
        config_path=r.config_path,
        scrubber=r.deps.scrubber,
        connect=r.deps.connect,
        build_live=broken,
        install_signals=r.deps.install_signals,
    )
    with pytest.raises(RuntimeError):
        run_capture(r.settings, deps)
    assert r.nc.closed
    assert r.stop is None  # never got as far as the signal handlers


def test_a_close_that_fails_too_is_logged_and_keeps_the_first_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    r = Rig(tmp_path)

    async def broken_close() -> None:
        raise OSError

    def broken(req: Any) -> FakeLive:
        r.nc.close = broken_close  # type: ignore[method-assign]
        raise RuntimeError("AppKit said no")

    deps = CaptureDeps(
        config_path=r.config_path,
        scrubber=r.deps.scrubber,
        connect=r.deps.connect,
        build_live=broken,
        install_signals=r.deps.install_signals,
    )
    with pytest.raises(RuntimeError, match="AppKit"):
        run_capture(r.settings, deps)
    errors = [x.fields for x in caplog.records if x.event == "capture_nats_error"]  # type: ignore[attr-defined]
    assert errors == [{"error": "OSError", "repeats": 0}]


# --- signals -----------------------------------------------------------------------------------


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_the_real_installer_calls_stop_and_restores(sig: signal.Signals) -> None:
    before = signal.getsignal(sig)
    calls: list[int] = []
    restore = install_stop_signals(lambda: calls.append(1))
    try:
        signal.raise_signal(sig)
        assert calls == [1]
    finally:
        restore()
    assert signal.getsignal(sig) == before


# --- the denylist hot reload ----------------------------------------------------------------------


class Submitting:
    """The slice of a live capture the watcher uses, run inline."""

    def __init__(self, denylist: Denylist) -> None:
        self.denylist = denylist
        self.submitted = 0

    def submit(self, fn: Callable[[], None]) -> None:
        self.submitted += 1
        fn()

    def set_denylist(self, denylist: Denylist) -> None:
        self.denylist = denylist


def write(path: Path, extra: list[str], *, stamp: int) -> None:
    import os

    path.write_text(f"[denylist]\nextra = {json.dumps(extra)}\n")
    path.chmod(0o600)
    os.utime(path, ns=(stamp, stamp))


def watcher(path: Path, live: Submitting) -> DenylistWatcher:
    return DenylistWatcher(path, live.denylist, submit=live.submit, apply=live.set_denylist)


def test_a_changed_file_adds_its_entries(tmp_path: Path) -> None:
    path = tmp_path / "capture.toml"
    write(path, [], stamp=1_000_000_000)
    live = Submitting(Denylist.default())
    w = watcher(path, live)
    assert w.check() is True  # the first check always reloads (an edit during start-up)
    assert w.check() is False  # unchanged since then
    write(path, ["com.example.Diary"], stamp=2_000_000_000)
    assert w.check() is True
    assert "com.example.Diary" in live.denylist
    assert live.submitted == 2


def test_an_edit_made_during_start_up_is_applied_by_the_first_check(tmp_path: Path) -> None:
    """PR #40 review: the CLI loads the file long before the watcher exists (connect, the
    live build). An entry added in between is already in the file at the watcher's start,
    so the first check must reload, not treat the file as unchanged."""
    path = tmp_path / "capture.toml"
    write(path, ["com.example.secret"], stamp=1_000_000_000)
    live = Submitting(Denylist.default())  # the denylist loaded before the edit
    w = watcher(path, live)
    assert w.check() is True
    assert "com.example.secret" in live.denylist


def test_the_watcher_checks_at_start_not_one_poll_later(tmp_path: Path) -> None:
    path = tmp_path / "capture.toml"
    write(path, ["com.example.secret"], stamp=1_000_000_000)
    live = Submitting(Denylist.default())
    w = watcher(path, live)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(w.run(3600.0, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    asyncio.run(go())
    assert "com.example.secret" in live.denylist


def test_no_config_file_at_start_logs_no_reload_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Red team 2026-12-10: no ``capture.toml`` is a valid default. The first check (which
    always runs, for an edit made during start-up) must not report a failed reload then."""
    live = Submitting(Denylist.default())
    w = watcher(tmp_path / "capture.toml", live)
    with caplog.at_level("DEBUG", logger="seesaw"):
        assert w.check() is False
    assert not [r for r in caplog.records if "denylist reload failed" in r.getMessage()]
    assert live.submitted == 0


def test_a_reload_only_ever_adds(tmp_path: Path) -> None:
    path = tmp_path / "capture.toml"
    write(path, [], stamp=1_000_000_000)
    live = Submitting(Denylist.default())
    w = watcher(path, live)
    write(path, ["com.example.Diary"], stamp=2_000_000_000)
    assert w.check() is True
    write(path, ["com.example.Other"], stamp=3_000_000_000)  # Diary removed from the file
    assert w.check() is True
    assert "com.example.Diary" in live.denylist
    assert "com.example.Other" in live.denylist


def test_a_bad_file_keeps_the_last_good_denylist(tmp_path: Path) -> None:
    path = tmp_path / "capture.toml"
    write(path, ["com.example.Diary"], stamp=1_000_000_000)
    live = Submitting(Denylist.default().with_extra(["com.example.Diary"]))
    w = watcher(path, live)
    path.write_text("[denylist\n")
    import os

    os.utime(path, ns=(2_000_000_000, 2_000_000_000))
    assert w.check() is False
    assert live.submitted == 0
    assert "com.example.Diary" in live.denylist


def test_a_missing_file_changes_nothing_and_its_return_reloads(tmp_path: Path) -> None:
    path = tmp_path / "capture.toml"
    live = Submitting(Denylist.default())
    w = watcher(path, live)
    assert w.check() is False
    write(path, ["com.example.Diary"], stamp=2_000_000_000)
    assert w.check() is True
    path.unlink()
    assert w.check() is False
    assert "com.example.Diary" in live.denylist


def test_run_capture_applies_a_reload_on_the_worker(tmp_path: Path) -> None:
    def script(live: FakeLive) -> None:
        write(r.config_path, ["com.example.Diary"], stamp=5_000_000_000)
        assert wait_for(lambda: "com.example.Diary" in live.service.denylist)
        live.stop_event.set()

    r = Rig(tmp_path, on_run=script)
    write(r.config_path, [], stamp=1_000_000_000)
    assert r.run() == 0


def test_importing_the_app_loads_no_pyobjc_and_no_crop_module() -> None:
    """``app`` is imported by the CLI on every ``seesaw capture``; PyObjC loads only in the
    default live builder, and ``pyobjc_crops`` only with crops enabled."""
    import subprocess
    import sys

    code = (
        "import sys, seesaw.capture.app;"
        "bad = [m for m in ('objc', 'AppKit', 'ApplicationServices', 'CoreFoundation',"
        " 'Quartz', 'ScreenCaptureKit', 'seesaw.capture.pyobjc_crops',"
        " 'seesaw.capture.pyobjc_runloop') if m in sys.modules];"
        "sys.exit(1 if bad else 0)"
    )
    done = subprocess.run([sys.executable, "-c", code], check=False)  # noqa: S603
    assert done.returncode == 0
    assert asyncio.iscoroutinefunction(capture_app.connect_nats)


# --- K9b: --wait-for-nats (owner decision 3) ----------------------------------------------------

WAIT = {"wait_for_nats": True, "wait_first_s": 0.001, "wait_max_s": 0.004}


def run_bounded(r: Rig, timeout_s: float = 10.0) -> int:
    """``r.run()`` on a thread: a wait that never ends fails here instead of hanging."""
    result: list[int] = []
    t = threading.Thread(target=lambda: result.append(r.run()), daemon=True)
    t.start()
    t.join(timeout_s)
    assert not t.is_alive(), "run_capture did not return: the wait never stopped"
    return result[0]


def _stop_on_run(live: FakeLive) -> None:
    live.stop_event.set()


def test_waiting_retries_until_the_server_is_up_with_capped_backoff(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """At login NATS may not be up yet: launchd does not restart capture after a clean
    failure (KeepAlive is Crashed-only), so the first connect must keep trying."""
    errors = (
        ConnectionRefusedError("refused"),
        nats.errors.NoServersError(),
        TimeoutError(),
    ) * 20
    caplog.set_level("INFO", logger="seesaw")
    r = Rig(tmp_path, on_run=_stop_on_run, connect_errors=errors, **WAIT)
    assert run_bounded(r) == 0
    assert r.connects == 61
    waits = [rec for rec in caplog.records if getattr(rec, "event", "") == "capture_nats_waiting"]
    assert len(waits) == 60
    delays = [rec.fields["retry_s"] for rec in waits]  # type: ignore[attr-defined]
    assert delays[:4] == [0.001, 0.002, 0.004, 0.004]
    assert max(delays) == 0.004
    assert [rec.fields["attempt"] for rec in waits[:2]] == [1, 2]  # type: ignore[attr-defined]
    assert {rec.fields["error"] for rec in waits} == {  # type: ignore[attr-defined]
        "ConnectionRefusedError",
        "NoServersError",
        "TimeoutError",
    }
    assert r.made  # then it ran as usual
    assert r.nc.closed


def test_a_stop_while_waiting_exits_0_and_builds_nothing(tmp_path: Path) -> None:
    before = len(asyncio_threads())
    rig: list[Rig] = []

    def on_connect(n: int) -> None:
        if n == 3:
            assert rig[0].stop is not None
            rig[0].stop()  # SIGTERM while waiting

    r = Rig(
        tmp_path,
        connect_error=nats.errors.NoServersError(),
        on_connect=on_connect,
        **WAIT,
    )
    rig.append(r)
    assert run_bounded(r) == 0
    assert r.made == []
    assert r.restored == 1
    assert r.names()[:2] == ["scrubber", "signals"]
    assert wait_for(lambda: len(asyncio_threads()) == before)


def test_a_stop_during_a_slow_attempt_does_not_wait_for_it(tmp_path: Path) -> None:
    rig: list[Rig] = []
    started = threading.Event()

    async def hang(settings: NatsSettings, on_reconnected: Callable[[], None]) -> FakeNc:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    r = Rig(tmp_path, connect=hang, **WAIT)
    rig.append(r)
    t0 = time.monotonic()
    threading.Thread(
        target=lambda: started.wait(5) and rig[0].stop and rig[0].stop(), daemon=True
    ).start()
    assert run_bounded(r) == 0
    assert time.monotonic() - t0 < 5
    assert r.made == []


def test_waiting_never_retries_a_rejected_password(tmp_path: Path) -> None:
    """A wrong password is a bad config, not a late server: exit 1, no retry loop."""
    r = Rig(
        tmp_path,
        connect_errors=(nats.errors.NoServersError(), capture_app.NatsAuthRejected()),
        **WAIT,
    )
    with pytest.raises(capture_app.NatsAuthRejected):
        r.run()
    assert r.connects == 2
    assert r.made == []
    assert r.restored == 1


def test_waiting_does_not_retry_an_unexpected_error(tmp_path: Path) -> None:
    r = Rig(tmp_path, connect_errors=(ValueError("bug"),), **WAIT)
    with pytest.raises(ValueError, match="bug"):
        r.run()
    assert r.connects == 1


def test_without_waiting_the_first_failure_still_raises(tmp_path: Path) -> None:
    r = Rig(tmp_path, connect_errors=(ConnectionRefusedError("refused"),))
    with pytest.raises(ConnectionRefusedError):
        r.run()
    assert r.connects == 1
    assert "signals" not in r.names()


def test_the_backoff_defaults_are_bounded() -> None:
    deps = CaptureDeps(config_path=Path("x"))
    assert deps.wait_for_nats is False
    assert 0 < deps.wait_first_s <= deps.wait_max_s <= 30.0


# --- what counts as a rejected password (only real rejections; a slow handshake retries) --


@pytest.mark.parametrize(
    "text",
    [
        "nats: 'Authorization Violation'",
        "nats: 'User Authentication Expired'",
        "nats: 'User Authentication Revoked'",
    ],
)
def test_a_real_rejection_is_an_auth_error(text: str) -> None:
    assert capture_app._is_auth_error(nats.errors.Error(text)) is True


@pytest.mark.parametrize(
    "text",
    ["nats: 'Authentication Timeout'", "nats: no servers available for connection", ""],
)
def test_an_authentication_timeout_is_not_an_auth_error(text: str) -> None:
    assert capture_app._is_auth_error(nats.errors.Error(text)) is False


def _connect_reporting(monkeypatch: pytest.MonkeyPatch, errors: list[str]) -> list[str]:
    """``nats_connect`` faked: each attempt reports the next error text through
    ``on_error`` and fails with NoServersError; once they run out it returns a connection."""
    attempts: list[str] = []

    async def fake(*_: object, on_error: Callable[[Exception], None], **__: object) -> str:
        if errors:
            text = errors.pop(0)
            attempts.append(text)
            on_error(nats.errors.Error(text))
            raise nats.errors.NoServersError()
        attempts.append("ok")
        return "connection"

    monkeypatch.setattr(capture_app, "nats_connect", fake)
    return attempts


def _nats_settings() -> NatsSettings:
    return NatsSettings(url="nats://127.0.0.1:4222", password="x")  # noqa: S106 - a fake


def test_a_rejected_password_raises_auth_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _connect_reporting(monkeypatch, ["nats: 'Authorization Violation'"])
    with pytest.raises(capture_app.NatsAuthRejected):
        asyncio.run(capture_app.connect_nats(_nats_settings(), lambda: None))


def test_waiting_retries_an_authentication_timeout_until_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _connect_reporting(monkeypatch, ["nats: 'Authentication Timeout'"])

    async def go() -> object:
        return await capture_app.connect_until_up(
            capture_app.connect_nats,
            _nats_settings(),
            lambda: None,
            asyncio.Event(),
            first_s=0.001,
            max_s=0.001,
        )

    assert asyncio.run(go()) == "connection"
    assert attempts == ["nats: 'Authentication Timeout'", "ok"]


# --- issue #44: what a reload applies, and what it says it did ------------------------------------


def write_toml(path: Path, body: str, *, stamp: int) -> None:
    import os

    path.write_text(body)
    path.chmod(0o600)
    os.utime(path, ns=(stamp, stamp))


CROPS_ON = CaptureSettings(crops=CropConfig(enabled=True))


def scoped_watcher(
    path: Path, live: Submitting, started: CaptureSettings, offs: list[str]
) -> DenylistWatcher:
    return DenylistWatcher(
        path,
        live.denylist,
        submit=live.submit,
        apply=live.set_denylist,
        started=started,
        crops_off=lambda: offs.append("off"),
    )


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def test_crops_enabled_false_on_a_reload_switches_crops_off_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "capture.toml"
    write_toml(path, "[crops]\nenabled = true\n", stamp=1_000_000_000)
    offs: list[str] = []
    w = scoped_watcher(path, Submitting(Denylist.default()), CROPS_ON, offs)
    assert w.check() is True
    assert offs == []
    with caplog.at_level("INFO", logger="seesaw"):
        write_toml(path, "[crops]\nenabled = false\n", stamp=2_000_000_000)
        w.check()
        write_toml(
            path, '[crops]\nenabled = false\n[denylist]\nextra = ["a.b"]\n', stamp=3_000_000_000
        )
        w.check()
    assert offs == ["off"]  # one way, and once
    switched = [m for m in messages(caplog) if "crops switched off" in m]
    assert len(switched) == 1
    assert not [m for m in messages(caplog) if "on restart only" in m]  # applied, not pending


def test_crops_enabled_true_on_a_reload_needs_a_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "capture.toml"
    offs: list[str] = []
    w = scoped_watcher(path, Submitting(Denylist.default()), CaptureSettings(), offs)
    with caplog.at_level("INFO", logger="seesaw"):
        write_toml(path, "[crops]\nenabled = true\n", stamp=2_000_000_000)
        assert w.check() is True
    assert offs == []
    [m] = [m for m in messages(caplog) if "on restart only" in m]
    assert "crops.enabled" in m


def test_a_reload_names_the_keys_that_need_a_restart_but_not_their_values(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "capture.toml"
    w = scoped_watcher(path, Submitting(Denylist.default()), CaptureSettings(), [])
    body = (
        '[nats]\nurl = "nats://127.0.0.1:4299"\n'
        '[adapters.overrides]\n"com.example.Secret" = "generic"\n'
    )
    with caplog.at_level("INFO", logger="seesaw"):
        write_toml(path, body, stamp=2_000_000_000)
        assert w.check() is True
    [m] = [m for m in messages(caplog) if "on restart only" in m]
    assert "nats.url" in m
    assert "adapters.overrides" in m
    assert "4299" not in m
    assert "com.example.Secret" not in m


def test_a_denylist_only_edit_says_nothing_about_a_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "capture.toml"
    w = scoped_watcher(path, Submitting(Denylist.default()), CaptureSettings(), [])
    with caplog.at_level("INFO", logger="seesaw"):
        write(path, ["com.example.Diary"], stamp=2_000_000_000)
        assert w.check() is True
    assert not [m for m in messages(caplog) if "restart" in m]


def test_the_watcher_reads_the_file_off_the_loop_thread(tmp_path: Path) -> None:
    """Issue #44 item 3: a slow path must not stall heartbeats and flushes."""
    path = tmp_path / "capture.toml"
    write(path, [], stamp=1_000_000_000)
    w = watcher(path, Submitting(Denylist.default()))
    seen: list[int] = []
    real = w.check

    def check() -> bool:
        seen.append(threading.get_ident())
        return real()

    w.check = check  # type: ignore[method-assign]

    async def go() -> int:
        stop = asyncio.Event()
        task = asyncio.create_task(w.run(3600.0, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task
        return threading.get_ident()

    loop_ident = asyncio.run(go())
    assert seen
    assert loop_ident not in seen


def test_run_capture_wires_the_crops_kill_switch_and_the_start_settings(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PR #52 review: ``started`` and ``crops_off`` as ``run_capture`` wires them. Without
    ``started=config`` the first reload of this file would log a false restart warning
    for ``crops.enabled``; without ``crops_off`` the switch never fires."""
    from crop_fakes import crop_rig

    crops = crop_rig().crops
    made: list[FakeLive] = []

    def script(live: FakeLive) -> None:
        assert wait_for(lambda: crops.enabled)  # the first check has run: nothing switched
        write_toml(r.config_path, "[crops]\nenabled = false\n", stamp=5_000_000_000)
        assert wait_for(lambda: not crops.enabled)
        live.stop_event.set()

    inner = fake_live_builder(made, on_run=script)

    def build(req: Any) -> FakeLive:
        live = inner(req)
        live.crops = crops
        return live

    r = Rig(tmp_path, build_live=build)
    r.settings = replace(r.settings, crops=CropConfig(enabled=True))
    write_toml(r.config_path, "[crops]\nenabled = true\n", stamp=1_000_000_000)
    with caplog.at_level("INFO", logger="seesaw"):
        assert r.run() == 0
    assert crops.enabled is False
    assert len([m for m in messages(caplog) if "crops switched off" in m]) == 1
    restart = [m for m in messages(caplog) if "on restart only" in m]
    assert not [m for m in restart if "crops.enabled" in m]  # started=config, not defaults


def test_crops_turned_on_again_after_the_switch_need_a_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PR #52 review: after the switch, ``enabled = true`` again matches the start settings,
    but crops stay off until a restart, and the log must say so."""
    path = tmp_path / "capture.toml"
    offs: list[str] = []
    w = scoped_watcher(path, Submitting(Denylist.default()), CROPS_ON, offs)
    write_toml(path, "[crops]\nenabled = false\n", stamp=2_000_000_000)
    w.check()
    with caplog.at_level("INFO", logger="seesaw"):
        write_toml(path, "[crops]\nenabled = true\n", stamp=3_000_000_000)
        assert w.check() is True
    [m] = [m for m in messages(caplog) if "on restart only" in m]
    assert "crops.enabled" in m
    assert offs == ["off"]


# --- the known-apps list (DESIGN 5.2) -------------------------------------------------------------


def test_the_known_apps_list_reaches_the_live_capture(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """At start: ``ignore`` is in the denylist capture runs with. While running: a new
    ``ignore`` arrives by the poll, and the app in front, which has no entry, is reported."""
    from seesaw.privacy import known_apps

    path = tmp_path / known_apps.FILE_NAME
    listed = '[apps."com.example.{}"]\npolicy = "ignore"\n'

    def on_run(live: FakeLive) -> None:
        live.emit()
        assert wait_for(lambda: bool(r.nc.js.raw))
        path.write_text(listed.format("later"))
        path.chmod(0o600)
        assert wait_for(lambda: "com.example.later" in live.service.denylist)
        assert r.stop is not None
        r.stop()

    r = Rig(tmp_path, on_run=on_run)
    r.settings = replace(r.settings, known_apps=known_apps.parse(listed.format("Diary")))
    with caplog.at_level("INFO", logger="seesaw"):
        assert r.run() == 0
    assert "com.example.diary" in r.live.request.denylist
    assert "com.example.diary" in r.live.service.denylist  # the reload only added
    assert len([m for m in caplog.messages if "no entry in the known-apps list" in m]) == 1
