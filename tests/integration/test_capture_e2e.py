"""K9a slice C: ``run_capture`` against an ephemeral nats-server with the real accounts.

Real here: the connection as ``seesaw-capture`` (``connect_nats``), ``JsRawPublisher`` and
the crop store on the capture API prefix, the heartbeat on ``seesaw.ops.v1.health.capture``,
the stop path and, in the process test, the SIGTERM handler. Faked: only the AX layer
(``live_fakes.FakeLive``: a real service, worker and bridge; no run loop), so this runs in CI.

- a raw event reaches ``SEESAW_RAW`` with ``Nats-Msg-Id`` = its id;
- heartbeats arrive, and the stop path ends with a ``stopping`` beat and exit 0;
- the server stops and restarts mid-stream: the event kept during the outage is stored
  after the reconnect, once (the reconnect notify drains it: the heartbeat interval is an
  hour, so no tick does);
- ``seesaw capture`` as a process (fake AX): SIGTERM gives a ``stopping`` beat and exit 0.

The live variant runs the real ``seesaw capture`` (real AX) for a few seconds; it is an owner
step, skipped by default. Run it from a terminal that holds the Accessibility grant:

    SEESAW_LIVE_CAPTURE=1 uv run pytest --ax-live -m ax_live -k live_seesaw_capture
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from harness import Server, connect, restart_server, stop_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "capture"))

from live_fakes import FakeLive, fake_live_builder

from seesaw.capture.app import CaptureDeps, run_capture
from seesaw.capture.config import PASSWORD_ENV, CaptureSettings, NatsSettings
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.provision import provision
from seesaw.nats.topology import HEALTH_CAPTURE, TOPOLOGY

ROOT = Path(__file__).resolve().parents[2]


class Beats:
    """Capture heartbeats, as the gate's account sees them (service import)."""

    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    async def on_msg(self, msg: Any) -> None:
        self.docs.append(json.loads(msg.data))

    def statuses(self) -> list[str]:
        return [d["status"] for d in self.docs]


async def eventually(pred: Callable[[], Any], timeout_s: float = 10.0) -> None:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        got = pred()
        if inspect.isawaitable(got):
            got = await got
        if got:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


class Capture:
    """``run_capture`` on a thread (no signal handlers: the stop path is ``stop_event``)."""

    def __init__(self, server: Server, tmp_path: Path, *, heartbeat_s: float) -> None:
        self.made: list[FakeLive] = []
        self.result: list[int] = []
        settings = CaptureSettings(
            nats=NatsSettings(
                url=server.url, heartbeat_s=heartbeat_s, password=server.passwords[CAPTURE.name]
            )
        )
        deps = CaptureDeps(
            config_path=tmp_path / "capture.toml",
            build_live=fake_live_builder(self.made),
            install_signals=lambda stop: lambda: None,
        )
        self.thread = threading.Thread(
            target=lambda: self.result.append(run_capture(settings, deps)), daemon=True
        )

    async def start(self) -> FakeLive:
        self.thread.start()
        await eventually(lambda: self.made and "run" in self.made[0].events)
        return self.made[0]

    async def stop(self) -> int:
        self.made[0].stop_event.set()
        await asyncio.to_thread(self.thread.join, 30)
        assert not self.thread.is_alive()
        return self.result[0]


async def _provisioned(server: Server) -> Any:
    gate = await connect(server, GATE)
    await provision(gate.nc.jetstream(), TOPOLOGY)
    return gate


async def _raw_count(gate: Any) -> int:
    info = await gate.nc.jetstream().stream_info(TOPOLOGY.raw.name)
    return int(info.state.messages)


async def test_a_raw_event_and_heartbeats_reach_the_server_and_stop_says_stopping(
    server: Server, tmp_path: Path
) -> None:
    gate = await _provisioned(server)
    beats = Beats()
    await gate.nc.subscribe(HEALTH_CAPTURE, cb=beats.on_msg)
    await gate.nc.flush()
    cap = Capture(server, tmp_path, heartbeat_s=0.2)
    try:
        live = await cap.start()
        live.emit()
        await eventually(lambda: _raw_count(gate))
        msg = await gate.nc.jetstream().get_msg(TOPOLOGY.raw.name, seq=1)
        doc = json.loads(msg.data)
        assert msg.subject.startswith("seesaw.raw.v1.")
        assert msg.headers is not None
        assert msg.headers["Nats-Msg-Id"] == doc["id"]
        await eventually(lambda: beats.statuses().count("running") >= 2)
        assert await cap.stop() == 0
        await eventually(lambda: beats.statuses()[-1:] == ["stopping"])
        last = beats.docs[-1]
        assert last["proc"] == "capture"
        assert last["outbox"] == {"text": 0, "visual": 0}
        assert last["counters"]["published"] == 1
    finally:
        if cap.thread.is_alive():
            await cap.stop()
        await gate.nc.close()


async def test_an_event_kept_through_a_server_restart_is_stored_once_after_reconnect(
    server: Server, tmp_path: Path
) -> None:
    gate = await _provisioned(server)
    await gate.nc.close()
    cap = Capture(server, tmp_path, heartbeat_s=3600)  # no tick: only the reconnect drains
    try:
        live = await cap.start()
        live.emit()
        await eventually(lambda: live.service.counters()["published"] == 1)
        stop_server(server)
        live.emit()
        await eventually(lambda: live.service.counters()["publish_deferred"] >= 1, 20)
        assert live.service.pending() == 1
        restart_server(server)
        await eventually(lambda: live.service.pending() == 0, 30)
        assert live.service.counters()["published"] == 2
        gate = await connect(server, GATE)
        assert await _raw_count(gate) == 2  # the retry kept its Nats-Msg-Id: stored once
        await gate.nc.close()
        assert await cap.stop() == 0
    finally:
        if cap.thread.is_alive():
            await cap.stop()


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "capture.toml"
    path.write_text("[nats]\nheartbeat_s = 0.2\n")
    path.chmod(0o600)
    return path


def _env(server: Server) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SEESAW_")}
    env[PASSWORD_ENV] = server.passwords[CAPTURE.name]
    return env


async def test_sigterm_stops_the_process_with_a_stopping_beat_and_exit_0(
    server: Server, tmp_path: Path
) -> None:
    gate = await _provisioned(server)
    beats = Beats()
    await gate.nc.subscribe(HEALTH_CAPTURE, cb=beats.on_msg)
    await gate.nc.flush()
    err = tmp_path / "capture.err"
    script = str(Path(__file__).with_name("capture_proc.py"))
    proc = subprocess.Popen(  # noqa: S603 - our own script, fixed arguments
        [sys.executable, script, server.url, str(_config(tmp_path))],
        env=_env(server),
        stdout=subprocess.PIPE,
        stderr=err.open("wb"),
    )
    try:
        assert proc.stdout is not None
        line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 20)
        assert line.strip() == b"ready"
        await eventually(lambda: _raw_count(gate))
        await eventually(lambda: "running" in beats.statuses())
        proc.send_signal(signal.SIGTERM)
        code = await asyncio.to_thread(proc.wait, 30)
        assert code == 0, err.read_text()
        await eventually(lambda: beats.statuses()[-1:] == ["stopping"])
        assert server.passwords[CAPTURE.name] not in err.read_text()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        await gate.nc.close()


@pytest.mark.ax_live
@pytest.mark.skipif(
    os.environ.get("SEESAW_LIVE_CAPTURE") != "1" or sys.platform != "darwin",
    reason="owner step: set SEESAW_LIVE_CAPTURE=1 on a Mac (runs the real seesaw capture "
    "for a few seconds: real AX, from a terminal that holds the Accessibility grant)",
)
async def test_live_seesaw_capture_beats_and_stops_on_sigterm(
    server: Server, tmp_path: Path
) -> None:
    gate = await _provisioned(server)
    beats = Beats()
    await gate.nc.subscribe(HEALTH_CAPTURE, cb=beats.on_msg)
    await gate.nc.flush()
    err = tmp_path / "capture.err"
    argv = ["capture", "--config", str(_config(tmp_path)), "--url", server.url]
    proc = subprocess.Popen(  # noqa: S603 - our own CLI, fixed arguments
        [sys.executable, "-m", "seesaw.cli", *argv],
        env=_env(server),
        stdout=subprocess.DEVNULL,
        stderr=err.open("wb"),
        cwd=ROOT,
    )
    try:
        await eventually(lambda: "running" in beats.statuses(), 30)
        assert beats.docs[0]["permission_missing"] == []
        await asyncio.sleep(3)
        proc.send_signal(signal.SIGTERM)
        code = await asyncio.to_thread(proc.wait, 30)
        assert code == 0, err.read_text()
        await eventually(lambda: beats.statuses()[-1:] == ["stopping"])
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        await gate.nc.close()
