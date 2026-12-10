"""``seesaw doctor``'s NATS side against an ephemeral nats-server (K9b): the real
``NatsBus`` reads the topology and both heartbeats as ``seesaw-gate``, logs in as
``seesaw-capture``, and sends nothing on any SeeSaw subject (a sniffer on ``seesaw.>`` sees
only the heartbeats the test itself sent, and the raw stream stays empty).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from harness import Server, connect

from seesaw.doctor import Status, run_doctor
from seesaw.doctor.bus import connector
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.provision import provision
from seesaw.nats.topology import HEALTH_CAPTURE, HEALTH_GATE, TOPOLOGY

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "doctor"))

from test_doctor import Rig


async def _beater(server: Server, stop: asyncio.Event) -> None:
    """A capture and a gate that do nothing but beat, every 0.1 s."""
    cap = await connect(server, CAPTURE)
    gate = await connect(server, GATE)
    try:
        while not stop.is_set():
            doc = {"proc": "capture", "status": "running", "permission_missing": []}
            await cap.nc.publish(HEALTH_CAPTURE, json.dumps(doc).encode())
            await gate.nc.publish(HEALTH_GATE, b'{"proc":"gate","status":"running"}')
            await asyncio.sleep(0.1)
    finally:
        await cap.nc.close()
        await gate.nc.close()


async def test_the_bus_reads_topology_and_heartbeats_and_sends_nothing(server: Server) -> None:
    admin = await connect(server, GATE)
    await provision(admin.nc.jetstream(), TOPOLOGY)
    seen: list[str] = []

    async def sniff(msg: Any) -> None:
        seen.append(msg.subject)

    await admin.nc.subscribe("seesaw.>", cb=sniff)
    await admin.nc.flush()
    stop = asyncio.Event()
    beater = asyncio.create_task(_beater(server, stop))
    try:
        bus = await connector(server.url)(GATE, server.passwords[GATE.name])
        try:
            assert {f.state for f in await bus.topology()} == {"ok"}
            beats = await bus.heartbeats((HEALTH_CAPTURE, HEALTH_GATE), 5.0)
        finally:
            await bus.close()
        assert beats[HEALTH_CAPTURE]["proc"] == "capture"
        assert beats[HEALTH_GATE]["proc"] == "gate"
        capture = await connector(server.url)(CAPTURE, server.passwords[CAPTURE.name])
        await capture.close()
    finally:
        stop.set()
        await beater
    await admin.nc.flush()
    assert set(seen) <= {HEALTH_CAPTURE, HEALTH_GATE}  # only what _beater sent
    info = await admin.nc.jetstream().stream_info(TOPOLOGY.raw.name)
    assert info.state.messages == 0
    await admin.nc.close()


@pytest.mark.parametrize("user", [GATE, CAPTURE])
async def test_a_wrong_password_is_refused(server: Server, user: Any) -> None:
    with pytest.raises(Exception):  # noqa: B017, PT011 - nats-py's type varies by cause
        await connector(server.url)(user, "wrong")


async def test_run_doctor_with_the_real_bus(server: Server, tmp_path: Path) -> None:
    """Everything but NATS faked: the NATS checks go green against a provisioned server."""
    admin = await connect(server, GATE)
    await provision(admin.nc.jetstream(), TOPOLOGY)
    await admin.nc.close()
    rig = Rig(home=tmp_path / "home")
    rig.install()
    rig.env.update(
        {
            GATE.auth_env: server.passwords[GATE.name],
            CAPTURE.auth_env: server.passwords[CAPTURE.name],
        }
    )
    stop = asyncio.Event()
    beater = asyncio.create_task(_beater(server, stop))
    try:
        deps = rig.deps(connect=connector(server.url), wait_s=5.0)
        report = await asyncio.to_thread(run_doctor, deps)
    finally:
        stop.set()
        with contextlib.suppress(Exception):
            await beater
    checks = {c.name: c for c in report.checks}
    for name in (
        "nats.gate",
        "nats.capture",
        "nats.topology",
        "heartbeat.gate",
        "heartbeat.capture",
        "tcc.accessibility",
    ):
        assert checks[name].status is Status.OK, (name, checks[name].detail)
    out = report.render_text()
    assert server.passwords[GATE.name] not in out
    assert server.passwords[CAPTURE.name] not in out
