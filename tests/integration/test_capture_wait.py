"""K9b, owner decision 3: ``seesaw capture --wait-for-nats`` against an ephemeral nats-server.

The capture LaunchAgent restarts capture only after a crash (KeepAlive ``Crashed``), so at
login, when NATS may not be up yet, capture must wait for it rather than exit. Real here: the
connection as ``seesaw-capture``, the heartbeat, the SIGTERM handlers in a process of its own
(``capture_proc.py``); faked: only the AX layer.

- the server starts late: capture waits (``capture_nats_waiting``), then runs;
- SIGTERM while waiting: exit 0, at once;
- a wrong password is not a late server: ``NatsAuthRejected``, never retried.
"""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from harness import Server, connect, restart_server, stop_server
from test_capture_e2e import Beats, _config, _env, _provisioned, _raw_count, eventually

from seesaw.capture.app import NatsAuthRejected, connect_nats
from seesaw.capture.config import NatsSettings
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.topology import HEALTH_CAPTURE

SCRIPT = str(Path(__file__).with_name("capture_proc.py"))


def _events(err: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in err.read_text().splitlines() if ln.startswith("{")]


def _waits(err: Path) -> list[dict[str, Any]]:
    return [e for e in _events(err) if e.get("event") == "capture_nats_waiting"]


def _spawn(server: Server, tmp_path: Path, err: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603 - our own script, fixed arguments
        [sys.executable, SCRIPT, server.url, str(_config(tmp_path)), "wait"],
        env=_env(server),
        stdout=subprocess.PIPE,
        stderr=err.open("wb"),
    )


async def test_capture_waits_for_a_server_that_starts_late(server: Server, tmp_path: Path) -> None:
    gate = await _provisioned(server)
    await gate.nc.close()
    stop_server(server)  # NATS is not up yet at "login"
    err = tmp_path / "capture.err"
    proc = _spawn(server, tmp_path, err)
    try:
        await eventually(lambda: len(_waits(err)) >= 3, 30)  # each attempt takes ~4 s
        assert proc.poll() is None  # still waiting, not exited
        assert {w["error"] for w in _waits(err)} <= {"NoServersError", "ConnectionRefusedError"}
        assert max(w["retry_s"] for w in _waits(err)) <= 0.2
        restart_server(server)
        assert proc.stdout is not None
        line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 30)
        assert line.strip() == b"ready"
        gate = await connect(server, GATE)
        beats = Beats()
        await gate.nc.subscribe(HEALTH_CAPTURE, cb=beats.on_msg)
        await gate.nc.flush()
        await eventually(lambda: _raw_count(gate))
        await eventually(lambda: "running" in beats.statuses())
        proc.send_signal(signal.SIGTERM)
        code = await asyncio.to_thread(proc.wait, 30)
        assert code == 0, err.read_text()
        await eventually(lambda: beats.statuses()[-1:] == ["stopping"])
        await gate.nc.close()
        assert server.passwords[CAPTURE.name] not in err.read_text()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


async def test_sigterm_while_waiting_exits_0_promptly(server: Server, tmp_path: Path) -> None:
    stop_server(server)
    err = tmp_path / "capture.err"
    proc = _spawn(server, tmp_path, err)
    try:
        await eventually(lambda: len(_waits(err)) >= 2, 20)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code = await asyncio.to_thread(proc.wait, 30)
        assert code == 0, err.read_text()
        assert time.monotonic() - t0 < 5
        names = [e.get("event") for e in _events(err)]
        assert "capture_nats_wait_stopped" in names
        assert names[-1] == "capture_stopped"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("password", ["wrong", ""])
async def test_a_rejected_login_raises_auth_rejected_not_no_servers(
    server: Server, password: str
) -> None:
    with pytest.raises(NatsAuthRejected):
        await connect_nats(NatsSettings(url=server.url, password=password), lambda: None)
