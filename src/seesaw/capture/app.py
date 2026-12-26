"""``seesaw capture``: wire the AX runtime, the publisher and heartbeats, then run (K9a).

The CLI loads and validates ``capture.toml`` first (a ``ConfigError`` exits 2), then calls
``run_capture``, which runs on the process's first thread (the run-loop thread).

Order at start; each step can fail only after the ones before it succeeded:

  (a) local input: the scrubber rules (a ``RulesError`` or a corrupt rule file raises here,
      before any connection), the denylist and the adapter registry;
  (b) connect as ``seesaw-capture`` (``seesaw.nats.client.connect``): a bounded number of
      attempts at start, so a failed first connect raises (the CLI exits 1 with the cause's
      type name only); once connected, nats-py reconnects forever. With ``wait_for_nats``
      (``seesaw capture --wait-for-nats``, what the LaunchAgent runs; K9b), a server that is
      not up yet is retried forever with capped backoff (``capture_nats_waiting``), and
      SIGTERM/SIGINT during the wait exits 0; a rejected password (``NatsAuthRejected``) or
      an unexpected error still raises at once: launchd restarts capture only after a crash,
      so a bad config must not loop;
  (c) the JetStream raw publisher and the crop store, on the capture account's API prefix;
  (d) the live capture (``pyobjc_runloop.build_live``: NSApplication first, then AX, and
      crops only if enabled);
  (e) the heartbeat on ``seesaw.ops.v1.health.capture``, every ``nats.heartbeat_s``;
  (f) the denylist hot reload: the config file's stat (mtime, size, inode, ctime) is polled
      every ``reload_poll_s``; a change runs ``config.reload_settings`` (add-only; a bad file
      keeps the last good one) and hands the result to the AX worker (``set_denylist``);
  (g) SIGTERM/SIGINT handlers, then the run loop spins until one of them sets the stop event.

Events kept across an outage go out on the next flush round: each NATS reconnect and each
heartbeat tick asks for one (``AsyncBridge.notify``), besides each newly queued event.

Order at stop (SIGTERM/SIGINT): stop the producers (NSWorkspace, the AX and crop workers), one
last flush round (at most ``FINAL_FLUSH_S``; what is left is counted in a log line and lost:
memory only), the ``stopping`` heartbeat, then flush and close the connection (never drain:
capture holds no subscription, and the gate's flush-then-close is proven). The asynchronous
part is bounded by ``shutdown_timeout_s``; an overrun exits 1.

Signals: the asyncio loop runs on its own thread, so ``loop.add_signal_handler`` cannot be
used. ``signal.signal`` handlers are installed on the run-loop thread; Python runs them there
when ``CFRunLoopRunInMode`` returns, at most one ``CFRunLoopRun.run`` slice (0.25 s) later,
and they only set the run's stop event.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import signal
import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol

import nats.errors

from seesaw import __version__
from seesaw.capture.adapters.registry import AdapterRegistry
from seesaw.capture.config import (
    CROPS_SWITCHED_OFF,
    NEEDS_RESTART,
    CaptureSettings,
    NatsSettings,
    reload_known_apps,
    reload_settings,
    restart_keys,
)
from seesaw.capture.heartbeat import CaptureHeartbeat, CaptureStats, CropStats
from seesaw.capture.new_apps import NewApps
from seesaw.capture.ports import CropStore, RawPublisher, Scrubber
from seesaw.capture.runtime import LoopThread, SystemClock
from seesaw.log import EVENTS, MAX_FIELD_STR
from seesaw.nats.accounts import CAPTURE
from seesaw.nats.client import DEFAULT_PENDING_BYTES, ConnectionEvents
from seesaw.nats.client import connect as nats_connect
from seesaw.nats.cropstore import ObjectStoreCropStore
from seesaw.nats.health import CoreHealth
from seesaw.nats.publish import JsRawPublisher
from seesaw.nats.topology import HEALTH_CAPTURE, TOPOLOGY
from seesaw.privacy import known_apps
from seesaw.privacy.denylist import Denylist
from seesaw.settings import ConfigError

log = logging.getLogger(__name__)

STARTED = EVENTS.define(
    4034,
    "capture_started",
    logging.INFO,
    "capture {version} publishing to {stream}, scrubber {scrubber}, crops enabled {crops}, "
    "{denylist} denylist entries",
)
STOPPING = EVENTS.define(4035, "capture_stopping", logging.INFO, "stop requested; stopping")
STOPPED = EVENTS.define(4036, "capture_stopped", logging.INFO, "capture stopped (exit {code})")
SHUTDOWN_TIMEOUT = EVENTS.define(
    4037,
    "capture_shutdown_timeout",
    logging.ERROR,
    "graceful shutdown took longer than {timeout_s} s; cancelled",
)
FAILED_MARKER = EVENTS.define(
    4049,
    "capture_known_apps_marker_failed",
    logging.WARNING,
    "known-apps list applied, but {reason}",
)
FAILED = EVENTS.define(4038, "capture_failed", logging.ERROR, "capture failed ({error})")
NATS_ERROR = EVENTS.define(
    4039,
    "capture_nats_error",
    logging.WARNING,
    "NATS error ({error}); {repeats} more since the last such line",
)
DISCONNECTED = EVENTS.define(4040, "capture_disconnected", logging.WARNING, "NATS disconnected")
RECONNECTED = EVENTS.define(
    4041,
    "capture_reconnected",
    logging.INFO,
    "NATS reconnected after {outage_s} s, {attempts} failed attempts",
)
NATS_WAITING = EVENTS.define(
    4043,
    "capture_nats_waiting",
    logging.WARNING,
    "NATS not reachable yet ({error}); attempt {attempt}, next in {retry_s} s",
)
WAIT_STOPPED = EVENTS.define(
    4044, "capture_nats_wait_stopped", logging.INFO, "stop requested while waiting for NATS"
)
FLUSH_INCOMPLETE = EVENTS.define(
    4042,
    "capture_flush_incomplete",
    logging.WARNING,
    "stopping with {text} text and {visual} visual events not sent (memory only: lost)",
)

CONNECTION_EVENTS = ConnectionEvents(
    error=NATS_ERROR, disconnected=DISCONNECTED, reconnected=RECONNECTED
)
INITIAL_CONNECT_ATTEMPTS = 2
"""Fail fast at start (launchd restarts capture); then reconnect forever (owner decision)."""
CONNECT_TIMEOUT_S = 2.0
JS_TIMEOUT_S = 2.0
"""Ack wait per raw publish: a timeout is transient (``PublishDeferred``), so the event is
kept and sent again with the same ``Nats-Msg-Id``."""
FINAL_FLUSH_S = 3.0
NATS_FLUSH_S = 2.0
CLOSE_ON_FAILURE_S = 5.0
RELOAD_POLL_S = 2.0
WAIT_FIRST_S = 1.0
WAIT_MAX_S = 30.0
"""``--wait-for-nats`` backoff: 1, 2, 4, ... seconds, then every 30 s, forever."""
WAIT_SLICE_S = 0.25
"""How often the run-loop thread wakes while waiting, so a signal handler runs promptly."""
SHUTDOWN_TIMEOUT_S = 10.0
"""The asynchronous stop (final flush, stopping beat, connection close); the K9b LaunchAgent's
ExitTimeOut must exceed it plus the worker joins (about 5 s)."""


# --- what run_capture needs from its edges (it defines them: ISP) -------------------------------


class LiveService(CaptureStats, Protocol):
    @property
    def denylist(self) -> Denylist: ...
    def set_denylist(self, denylist: Denylist) -> None: ...


class Live(Protocol):
    """The live capture (``pyobjc_runloop.LiveCapture``), as ``run_capture`` uses it."""

    @property
    def service(self) -> LiveService: ...
    @property
    def crops(self) -> CropStats | None: ...
    @property
    def stop_event(self) -> threading.Event: ...
    def start(self) -> object: ...
    def run(self) -> None: ...
    def stop_producers(self) -> None: ...
    def close(self) -> None: ...
    def notify(self) -> None: ...
    def submit(self, fn: Callable[[], None]) -> None: ...
    async def drain(self) -> None: ...


class Connection(Protocol):
    """The NATS client (``nats.aio.client.Client``), as ``run_capture`` uses it."""

    @property
    def is_connected(self) -> bool: ...

    def jetstream(self, **kwargs: Any) -> Any: ...
    async def publish(self, subject: str, data: bytes) -> None: ...
    async def flush(self, timeout: float = ...) -> None: ...
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class LiveRequest:
    """What the live builder gets: everything built before it, steps (a) to (c)."""

    settings: CaptureSettings
    publisher: RawPublisher
    store: CropStore
    loop_thread: LoopThread
    scrubber: Scrubber
    denylist: Denylist
    registry: AdapterRegistry
    on_published: Callable[[str], None] | None = None
    """Called with the bundle id of each published text event (FR-028)."""


class NatsAuthRejected(Exception):
    """The server refused capture's user or password: a bad config, never retried."""


Connect = Callable[[NatsSettings, Callable[[], None]], Coroutine[Any, Any, Connection]]
LiveBuilder = Callable[[LiveRequest], Live]
SignalInstaller = Callable[[Callable[[], None]], Callable[[], None]]
"""Takes the stop callback, installs the handlers, returns a function that restores them."""


def default_scrubber() -> Scrubber:
    from seesaw.privacy.scrubber import GitleaksScrubber

    return GitleaksScrubber()


_AUTH_REJECTIONS = (
    "authorization violation",
    "user authentication expired",
    "user authentication revoked",
)
"""nats-server's -ERR texts for a refused login. Not "Authentication Timeout": that is a
slow handshake, which ``--wait-for-nats`` must retry like any late server."""


def _is_auth_error(exc: Exception) -> bool:
    """nats-py reports a refused login as a plain ``nats.errors.Error`` through the error
    callback ("nats: 'Authorization Violation'"), then raises ``NoServersError``."""
    text = str(exc).lower()
    return any(r in text for r in _AUTH_REJECTIONS)


class _StartErrors:
    """Watches the error callback during the first connect only."""

    def __init__(self) -> None:
        self.active = True
        self.auth = False

    def __call__(self, exc: Exception) -> None:
        if self.active and _is_auth_error(exc):
            self.auth = True


async def connect_nats(settings: NatsSettings, on_reconnected: Callable[[], None]) -> Connection:
    """Step (b): as ``seesaw-capture``, the password from ``SEESAW_NATS_CAPTURE_PASSWORD``
    or ``fnox get`` (``config.load``), the URL from ``[nats] url`` or ``--url`` (loopback
    only). A refused password raises ``NatsAuthRejected`` instead of ``NoServersError``."""
    seen = _StartErrors()
    try:
        nc = await nats_connect(
            settings.url,
            user=CAPTURE,
            password=settings.password,
            name="seesaw-capture",
            connect_timeout=CONNECT_TIMEOUT_S,
            events=CONNECTION_EVENTS,
            logger=log,
            initial_attempts=INITIAL_CONNECT_ATTEMPTS,
            pending_size=DEFAULT_PENDING_BYTES,
            on_reconnected=on_reconnected,
            on_error=seen,
        )
    except Exception:
        if seen.auth:
            raise NatsAuthRejected() from None
        raise
    finally:
        seen.active = False
    return nc


RETRYABLE = (OSError, TimeoutError, nats.errors.Error)
"""What a server that is not up yet looks like (refused, timed out, no servers). A rejected
password is turned into ``NatsAuthRejected`` first, which is none of these."""


async def connect_until_up(
    connect: Connect,
    settings: NatsSettings,
    on_reconnected: Callable[[], None],
    stop: asyncio.Event,
    *,
    first_s: float,
    max_s: float,
) -> Connection | None:
    """``connect`` until it succeeds (the connection) or ``stop`` is set (None). Retries
    ``RETRYABLE`` errors forever, ``first_s`` doubling up to ``max_s``; anything else
    (``NatsAuthRejected``, a bug) raises at once. A stop during an attempt cancels it."""
    delay = first_s
    attempt = 0
    while True:
        attempt += 1
        trying = asyncio.ensure_future(connect(settings, on_reconnected))
        stopping = asyncio.ensure_future(stop.wait())
        await asyncio.wait({trying, stopping}, return_when=asyncio.FIRST_COMPLETED)
        stopping.cancel()
        if not trying.done():
            trying.cancel()
            with contextlib.suppress(BaseException):
                late = await trying
                await late.close()  # it connected while being cancelled
            return None
        try:
            return trying.result()
        except NatsAuthRejected:
            raise
        except RETRYABLE as exc:
            NATS_WAITING(log, error=type(exc).__name__, attempt=attempt, retry_s=delay)
        try:
            await asyncio.wait_for(stop.wait(), delay)
            return None
        except TimeoutError:
            pass
        delay = min(delay * 2, max_s)


def build_live_capture(req: LiveRequest) -> Live:
    """Step (d) on a Mac: PyObjC is imported here, never at module import."""
    from seesaw.capture.guards import CarbonSecureInput, focus_is_secure
    from seesaw.capture.pyobjc_runloop import build_live

    return build_live(
        lambda loop: req.publisher,
        secure_input=CarbonSecureInput(),
        secure_field=focus_is_secure,
        config=req.settings.capture_config(),
        denylist=req.denylist,
        scrubber=req.scrubber,
        adapters=req.registry,
        store=lambda loop: req.store,
        loop_thread=req.loop_thread,
        on_published=req.on_published,
    )


def install_stop_signals(stop: Callable[[], None]) -> Callable[[], None]:
    """SIGTERM and SIGINT call ``stop``; call on the run-loop (first) thread. Returns the
    restore function."""
    signals = (signal.SIGTERM, signal.SIGINT)
    previous = {sig: signal.getsignal(sig) for sig in signals}

    def handler(signum: int, frame: object) -> None:
        stop()

    for sig in signals:
        signal.signal(sig, handler)

    def restore() -> None:
        for sig, old in previous.items():
            signal.signal(sig, old)

    return restore


@dataclass(frozen=True, slots=True)
class CaptureDeps:
    """What ``run_capture`` takes from outside besides the settings: the config path (for
    the hot reload) and the edges, with real defaults, so tests pass fakes."""

    config_path: Path
    scrubber: Callable[[], Scrubber] = default_scrubber
    connect: Connect = connect_nats
    build_live: LiveBuilder = build_live_capture
    install_signals: SignalInstaller = install_stop_signals
    reload_poll_s: float = RELOAD_POLL_S
    shutdown_timeout_s: float = SHUTDOWN_TIMEOUT_S
    wait_for_nats: bool = False
    wait_first_s: float = WAIT_FIRST_S
    wait_max_s: float = WAIT_MAX_S


# --- the denylist hot reload ------------------------------------------------------------------


def _stat_key(path: Path) -> tuple[object, ...] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("error", type(exc).__name__)
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)


_UNSEEN = object()
"""The watcher's key before its first check: equal to no stat key, not even a missing file's."""


class DenylistWatcher:
    """Step (f). Polls the config file's stat; on a change, ``reload_settings`` from the
    last good denylist (so a reload only adds) and, if it read a valid file, ``submit``s
    ``apply`` (the service's ``set_denylist``) to the AX worker. A missing or bad file keeps
    the last good denylist; ``reload_settings`` logs each outcome. The known-apps list beside
    it is polled the same way (DESIGN 5.2): its ``ignore`` entries are only ever added, and
    ``new_apps`` gets the new list.

    Issue #44: only the denylist applies live, so a reload also logs, by key name only, the
    settings that differ from ``started`` (those in force) and need a restart. One more
    applies live, in the fail-closed direction only: ``crops.enabled`` going from true (at
    start) to false calls ``crops_off`` once (the crop service's ``switch_off``)."""

    def __init__(
        self,
        path: Path,
        last_good: Denylist,
        *,
        submit: Callable[[Callable[[], None]], None],
        apply: Callable[[Denylist], None],
        started: CaptureSettings | None = None,
        crops_off: Callable[[], None] | None = None,
        new_apps: NewApps | None = None,
    ) -> None:
        self._path = path
        self._known_path = path.with_name(known_apps.FILE_NAME)
        self._known_key: object = _UNSEEN
        self._new_apps = new_apps
        self._started = started or CaptureSettings()
        self._crops_off = crops_off
        self._switched_off = False
        self._last = last_good
        self._submit = submit
        self._apply = apply
        # Never "unchanged" on the first check: the CLI loaded the file before connect and the
        # live build, so an entry added since then is already in it (PR #40 review). A reload
        # only adds and is idempotent, so the extra one costs nothing.
        self._key: object = _UNSEEN

    def check(self) -> bool:
        """Reload each file that changed since the last check. True if a denylist was applied.
        The two are independent: a bad ``capture.toml`` never holds back a new ``ignore``."""
        known = self._check_known_apps()
        return self._check_config() or known

    def _check_known_apps(self) -> bool:
        key = _stat_key(self._known_path)
        if key == self._known_key:
            return False
        self._known_key = key
        known = reload_known_apps(self._known_path)
        if known is None:
            return False
        self._last = self._last.with_extra(known.ignored)
        self._submit(partial(self._apply, self._last))
        if self._new_apps is not None:
            self._new_apps.known = known
        try:  # last: a failure must not undo the ignore or hold back the config file's check
            known_apps.mark_seen(self._known_path)
        except ConfigError as exc:
            FAILED_MARKER(log, reason=str(exc)[:MAX_FIELD_STR])
        return True

    def _check_config(self) -> bool:
        key = _stat_key(self._path)
        if key == self._key:
            return False
        first, self._key = self._key is _UNSEEN, key
        if first and key is None:
            return False  # no file at start is the valid default, not a failed reload
        reloaded = reload_settings(self._path, self._last)
        if reloaded is None:
            return False
        denylist, settings = reloaded
        self._last = denylist
        self._submit(partial(self._apply, denylist))
        keys = restart_keys(self._started, settings)
        if self._switched_off and settings.crops.enabled and "crops.enabled" not in keys:
            keys = (*keys, "crops.enabled")  # on again after the switch: off until restart
        if self._started.crops.enabled and not settings.crops.enabled:
            keys = tuple(k for k in keys if k != "crops.enabled")  # applied here, not later
            if self._crops_off is not None and not self._switched_off:
                self._switched_off = True
                self._crops_off()
                CROPS_SWITCHED_OFF(log)
        if keys:
            NEEDS_RESTART(log, keys=", ".join(keys))
        return True

    async def run(self, poll_s: float, stop: asyncio.Event) -> None:
        """Check once at once (an edit made during start-up), then every ``poll_s``. Each
        check runs in a worker thread (issue #44): its stat and read must never stall the
        loop's heartbeats and flushes on a slow path."""
        await asyncio.to_thread(self._safe_check)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), poll_s)
            except TimeoutError:
                await asyncio.to_thread(self._safe_check)

    def _safe_check(self) -> None:
        try:
            self.check()
        except Exception as exc:  # never end the poll; the denylist stays as is
            FAILED(log, error=type(exc).__name__)


# --- run ---------------------------------------------------------------------------------------


class _Notifier:
    """The reconnect callback, given to ``connect`` before the live capture exists."""

    def __init__(self) -> None:
        self.target: Callable[[], None] | None = None

    def __call__(self) -> None:
        if self.target is not None:
            self.target()


def _call(loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, Any], timeout: float | None):  # type: ignore[no-untyped-def]
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)


async def _close(nc: Connection) -> None:
    """Flush (raw acks are already in; this sends the last heartbeat), then close."""
    try:
        await asyncio.wait_for(nc.flush(), NATS_FLUSH_S)
    except Exception as exc:
        NATS_ERROR(log, error=type(exc).__name__, repeats=0)
    await nc.close()


async def _lifecycle(
    *,
    live: Live,
    heartbeat: CaptureHeartbeat,
    heartbeat_s: float,
    watcher: DenylistWatcher,
    reload_poll_s: float,
    nc: Connection,
    stop: asyncio.Event,
) -> None:
    """Steps (e) and (f) on the asyncio thread until ``stop``, then the asynchronous stop."""
    beat_stop = asyncio.Event()
    beat = asyncio.create_task(heartbeat.run(heartbeat_s, beat_stop, on_tick=live.notify))
    reload = asyncio.create_task(watcher.run(reload_poll_s, stop))
    await stop.wait()
    await reload
    try:  # flush what we can; what is left is counted just below
        await asyncio.wait_for(live.drain(), FINAL_FLUSH_S)
    except TimeoutError:
        pass
    except Exception as exc:  # never skip the stopping beat or the close
        FAILED(log, error=type(exc).__name__)
    text = live.service.pending()
    visual = 0 if live.crops is None else live.crops.pending_visuals()
    if text or visual:
        FLUSH_INCOMPLETE(log, text=text, visual=visual)
    beat_stop.set()
    await beat  # the ``stopping`` beat
    await _close(nc)


def _wait_for_nats(
    loop: asyncio.AbstractEventLoop, deps: CaptureDeps, settings: NatsSettings, notifier: _Notifier
) -> Connection | None:
    """Step (b) with ``wait_for_nats``, on the run-loop thread: SIGTERM/SIGINT (handlers
    installed here, restored before step (g) installs its own) end the wait."""
    stop = asyncio.Event()
    restore = deps.install_signals(lambda: loop.call_soon_threadsafe(stop.set))
    try:
        waiting = asyncio.run_coroutine_threadsafe(
            connect_until_up(
                deps.connect,
                settings,
                notifier,
                stop,
                first_s=deps.wait_first_s,
                max_s=deps.wait_max_s,
            ),
            loop,
        )
        while not waiting.done():  # wake often: Python runs signal handlers on this thread
            concurrent.futures.wait([waiting], WAIT_SLICE_S)
        return waiting.result()
    finally:
        restore()


def run_capture(config: CaptureSettings, deps: CaptureDeps) -> int:
    """Run capture until SIGTERM/SIGINT; the process exit code (0 clean, 1 if the stop
    overran or the run failed). Start-up errors raise, before anything runs: a scrubber
    ``RulesError``, a failed first connect, a live-capture build error (the CLI exits 1)."""
    scrubber = deps.scrubber()  # (a) before any connection
    denylist = config.effective_denylist()
    new_apps = NewApps(config.known_apps)
    registry = config.registry()

    loop_thread = LoopThread()
    loop_thread.start()
    loop = loop_thread.loop
    notifier = _Notifier()
    nc: Connection | None = None
    try:
        if deps.wait_for_nats:  # (b)
            nc = _wait_for_nats(loop, deps, config.nats, notifier)
            if nc is None:
                WAIT_STOPPED(log)
                loop_thread.stop()
                STOPPED(log, code=0)
                return 0
        else:
            nc = _call(loop, deps.connect(config.nats, notifier), None)
        js = nc.jetstream(prefix=CAPTURE.api_prefix, timeout=JS_TIMEOUT_S)  # (c)
        live = deps.build_live(  # (d)
            LiveRequest(
                settings=config,
                publisher=JsRawPublisher(js, connected=lambda: nc.is_connected),
                store=ObjectStoreCropStore(js, connected=lambda: nc.is_connected),
                loop_thread=loop_thread,
                scrubber=scrubber,
                denylist=denylist,
                registry=registry,
                on_published=new_apps.published,
            )
        )
    except BaseException:
        if nc is not None:
            try:
                _call(loop, nc.close(), CLOSE_ON_FAILURE_S)
            except Exception as exc:
                NATS_ERROR(log, error=type(exc).__name__, repeats=0)
        loop_thread.stop()
        raise
    notifier.target = live.notify

    heartbeat = CaptureHeartbeat(
        service=live.service,
        crops=live.crops,
        sink=CoreHealth(nc, HEALTH_CAPTURE),  # type: ignore[arg-type]
        clock=SystemClock(),
        version=__version__,
    )
    watcher = DenylistWatcher(
        deps.config_path,
        denylist,
        submit=live.submit,
        apply=live.service.set_denylist,
        started=config,
        crops_off=None if live.crops is None else live.crops.switch_off,
        new_apps=new_apps,
    )
    stop = asyncio.Event()
    served = asyncio.run_coroutine_threadsafe(
        _lifecycle(
            live=live,
            heartbeat=heartbeat,
            heartbeat_s=config.nats.heartbeat_s,
            watcher=watcher,
            reload_poll_s=deps.reload_poll_s,
            nc=nc,
            stop=stop,
        ),
        loop,
    )  # (e), (f)
    code = 0
    restore: Callable[[], None] = lambda: None  # noqa: E731
    try:
        restore = deps.install_signals(live.stop_event.set)  # (g)
        STARTED(
            log,
            version=__version__,
            stream=TOPOLOGY.raw.name,
            scrubber=scrubber.version,
            crops=config.crops.enabled,
            denylist=len(denylist.bundle_ids),
        )
        live.start()
        live.run()
    except Exception as exc:
        FAILED(log, error=type(exc).__name__)
        code = 1
    finally:
        restore()
    STOPPING(log)
    live.stop_producers()
    loop.call_soon_threadsafe(stop.set)
    try:
        served.result(deps.shutdown_timeout_s)
    except TimeoutError:
        SHUTDOWN_TIMEOUT(log, timeout_s=deps.shutdown_timeout_s)
        served.cancel()
        code = 1
    except Exception as exc:
        FAILED(log, error=type(exc).__name__)
        code = 1
    live.close()
    loop_thread.stop()
    STOPPED(log, code=code)
    return code
