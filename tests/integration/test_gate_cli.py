"""``seesaw gate`` as a process: config from the environment, signals, graceful shutdown.

Every run points at the ephemeral server explicitly (``--url`` and ``SEESAW_NATS_URL``): the
default URL is the owner's live server, which tests never touch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from gate_fakes import raw_event, ulid
from harness import Server, connect
from test_julia import FakeJulia, answering

from seesaw.cli import main
from seesaw.gate.second_log import read
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.provision import provision
from seesaw.nats.topology import HEALTH_GATE, TOPOLOGY

DEAD_URL = "nats://127.0.0.1:1"
TEXTS = [f"terminal session {n} printed a long build summary" for n in (1, 2, 3)]


def _env(server: Server, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SEESAW_")}
    env.update(
        {
            "SEESAW_NATS_URL": server.url,
            GATE.auth_env: server.passwords[GATE.name],
            "SEESAW_GATE_HEARTBEAT_S": "0.5",
            **extra,
        }
    )
    return env


def _spawn(server: Server, log: Path, **extra: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603 - our own CLI, fixed arguments
        [sys.executable, "-m", "seesaw.cli", "gate", "--url", server.url],
        # HOME: the gate writes and prunes its second-opinion log there, never the owner's.
        env=_env(server, HOME=str(log.parent), **extra),
        stdout=subprocess.DEVNULL,
        stderr=log.open("ab"),
    )


def opinion_dir(home: Path) -> Path:
    return home / "Library" / "Application Support" / "SeeSaw" / "second-opinion"


async def _seed(server: Server) -> None:
    gate = await connect(server, GATE)
    await provision(gate.nc.jetstream())
    await gate.nc.close()
    cap = await connect(server, CAPTURE)
    js = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2)
    for n, text in zip((1, 2, 3), TEXTS, strict=True):
        doc = raw_event(n, pid=500 + n, title=f"session {n}", text=text)
        await js.publish("seesaw.raw.v1.content", json.dumps(doc).encode(), stream="SEESAW_RAW")
    await cap.nc.close()


async def _wait(predicate, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not await predicate():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        await asyncio.sleep(0.1)


async def _stop(proc: subprocess.Popen[bytes]) -> int:
    proc.send_signal(signal.SIGTERM)
    return await asyncio.to_thread(proc.wait, 15)


async def test_sigterm_hands_back_held_events_and_a_restart_publishes_them(
    server: Server, tmp_path: Path
):
    await _seed(server)
    obs = await connect(server, GATE)
    beats: list[dict[str, Any]] = []

    async def on_beat(msg) -> None:
        beats.append(json.loads(msg.data))

    await obs.nc.subscribe(HEALTH_GATE, cb=on_beat)
    js = obs.nc.jetstream(timeout=2)
    log = tmp_path / "gate.log"

    old = opinion_dir(tmp_path) / "2026-01-01.jsonl"
    old.parent.mkdir(parents=True)
    old.touch()
    proc = _spawn(server, log)
    try:

        async def holding_all() -> bool:
            return any(b["status"] == "running" and b["held"] == 3 for b in beats)

        await _wait(holding_all, 15, "a heartbeat with 3 held events")
        assert not old.exists()  # pruned at start, though the second opinion is off
        assert await _stop(proc) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    await asyncio.sleep(0.2)
    last = beats[-1]
    assert last["status"] == "stopping"
    assert last["counters"]["abandoned"] == 3
    assert (await js.stream_info(TOPOLOGY.memos.name)).state.messages == 0

    # Handed back with a nak, so the restarted gate gets them at once. Left unacked they would
    # wait out ack_wait (30 s from their first delivery), past this test's deadline.
    assert TOPOLOGY.gate.ack_wait_s >= 30
    proc = _spawn(server, log)
    try:

        async def three_memos() -> bool:
            return (await js.stream_info(TOPOLOGY.memos.name)).state.messages == 3

        await _wait(three_memos, 20, "three memos after the restart")
        assert await _stop(proc) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    info = await js.consumer_info(TOPOLOGY.gate.stream, TOPOLOGY.gate.durable)
    assert (info.num_pending, info.num_ack_pending) == (0, 0)
    kv = await js.key_value(TOPOLOGY.payloads.bucket)
    for n in (1, 2, 3):
        assert (await kv.get(ulid(n))).value
    await obs.nc.close()

    lines = log.read_text().splitlines()
    records = [json.loads(line) for line in lines]  # structured: one JSON object per line
    events = {r.get("event") for r in records}
    assert {"gate_started", "gate_stopping", "gate_stopped"} <= events
    # Per-event lines are DEBUG (owner decision 2026-12-10): the memos above are counted,
    # but the default log carries no line per memo.
    assert "gate_published" not in events
    text = log.read_text()
    assert not any(t in text for t in TEXTS), "captured text in the gate log"
    assert server.passwords[GATE.name] not in text


@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_a_second_opinion_is_asked_and_the_memo_stays_the_rules(
    server: Server, tmp_path: Path, mode: str
):
    """julia-eval DESIGN 9: the real process asks the sidecar and counts it in the heartbeat;
    the memo's label is the rules' own. Only ``on`` adds the second one, beside it."""
    await _seed(server)  # three terminal events, which the rules are sure of
    unsure = "some plain words about the plan for next week"
    cap = await connect(server, CAPTURE)
    doc = raw_event(
        4, bundle_id="com.example.notes", app="Notes", adapter="base", title="Plan",
        document=None, url=None, text=unsure,
    )  # fmt: skip
    await cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2).publish(
        "seesaw.raw.v1.content", json.dumps(doc).encode(), stream="SEESAW_RAW"
    )
    await cap.nc.close()

    obs = await connect(server, GATE)
    beats: list[dict[str, Any]] = []

    async def on_beat(msg) -> None:
        beats.append(json.loads(msg.data))

    await obs.nc.subscribe(HEALTH_GATE, cb=on_beat)
    js = obs.nc.jetstream(timeout=2)
    log = tmp_path / "gate.log"
    opinions = opinion_dir(tmp_path)
    opinions.mkdir(parents=True)
    old = opinions / "2026-01-01.jsonl"
    old.touch()
    sidecar = FakeJulia(answering({"label": "web_page"}))
    proc = _spawn(
        server,
        log,
        SEESAW_GATE_SECOND_OPINION=mode,
        SEESAW_GATE_SECOND_OPINION_URL=sidecar.url,
        SEESAW_GATE_SECOND_OPINION_TIMEOUT_MS="500",
    )
    try:

        async def four_memos() -> bool:
            return (await js.stream_info(TOPOLOGY.memos.name)).state.messages == 4

        async def logged() -> bool:  # written by the worker, which the stop does not wait for
            return len(read(opinions)) == 1

        await _wait(four_memos, 20, "four memos")
        await _wait(logged, 5, "a line in the log")
        assert await _stop(proc) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        sidecar.close()
    await asyncio.sleep(0.2)
    second = {k: v for k, v in beats[-1]["counters"].items() if k.startswith("second_opinion")}
    assert second == {"second_opinion_asked": 1, "second_opinion_differed": 1}
    assert [sorted(body["questions"]) for _, body in sidecar.requests] == [["label", "label~rev"]]
    kv = await js.key_value(TOPOLOGY.payloads.bucket)
    stored = json.loads((await kv.get(ulid(4))).value)
    assert stored["classification"]["label"] == "prose"
    assert stored["classification"]["method"] == "heuristic-v1"
    memos = [json.loads((await js.get_msg(TOPOLOGY.memos.name, seq=s)).data) for s in (1, 2, 3, 4)]
    alt = {m["id"]: m["alt_classification"] for m in memos if "alt_classification" in m}
    assert next(m for m in memos if m["id"] == ulid(4))["classification"] == "prose"
    if mode == "on":
        assert stored["second_opinion"]["label"] == "web_page"
        assert alt == {ulid(4): "web_page"}
    else:
        assert "second_opinion" not in stored
        assert alt == {}
    await obs.nc.close()
    text = log.read_text()
    assert "gate_second_opinion" in text
    assert unsure not in text
    [line] = read(opinions)
    assert (line["raw_id"], line["mode"]) == (ulid(4), mode)
    assert (line["rules_label"], line["model_label"]) == ("prose", "web_page")
    assert not old.exists()


def test_unprovisioned_server_exits_1(server: Server, monkeypatch, capsys):
    for k, v in _env(server).items():
        monkeypatch.setenv(k, v)
    assert main(["gate", "--url", server.url]) == 1
    assert "seesaw provision" in capsys.readouterr().err


def test_without_password_exits_2_before_connecting(monkeypatch, capsys):
    monkeypatch.delenv(GATE.auth_env, raising=False)
    assert main(["gate", "--url", DEAD_URL]) == 2
    assert GATE.auth_env in capsys.readouterr().err


def test_invalid_setting_exits_2(monkeypatch, capsys):
    monkeypatch.setenv(GATE.auth_env, "x" * 12)
    monkeypatch.setenv("SEESAW_GATE_TICK_S", "soon")
    assert main(["gate", "--url", DEAD_URL]) == 2
    assert "SEESAW_GATE_TICK_S" in capsys.readouterr().err


def test_a_bad_second_opinion_exits_2_before_connecting(monkeypatch, capsys):
    monkeypatch.setenv(GATE.auth_env, "x" * 12)
    monkeypatch.setenv("SEESAW_GATE_SECOND_OPINION", "shadwo")
    assert main(["gate", "--url", DEAD_URL]) == 2
    assert "SEESAW_GATE_SECOND_OPINION must be off, shadow or on" in capsys.readouterr().err


def test_a_bad_log_level_exits_2_before_connecting(monkeypatch, capsys):
    monkeypatch.setenv(GATE.auth_env, "x" * 12)
    monkeypatch.setenv("SEESAW_LOG_LEVEL", "loud")
    assert main(["gate", "--url", DEAD_URL]) == 2
    assert "SEESAW_LOG_LEVEL" in capsys.readouterr().err
    monkeypatch.delenv("SEESAW_LOG_LEVEL")
    assert main(["gate", "--url", DEAD_URL, "--log-level", "loud"]) == 2
    assert "--log-level" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "env", "level"),
    [
        ([], None, logging.INFO),
        ([], "debug", logging.DEBUG),
        (["--log-level", "error"], "debug", logging.ERROR),
    ],
)
def test_the_gate_log_level_is_the_argument_then_the_environment(
    monkeypatch, argv: list[str], env: str | None, level: int
):
    import seesaw.gate.app as gate_app

    seen: list[int] = []

    async def fake_serve(config: Any) -> int:
        seen.append(logging.getLogger("seesaw").level)
        return 0

    monkeypatch.setattr(gate_app, "serve", fake_serve)
    monkeypatch.setenv(GATE.auth_env, "x" * 12)
    if env is None:
        monkeypatch.delenv("SEESAW_LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("SEESAW_LOG_LEVEL", env)
    assert main(["gate", "--url", DEAD_URL, *argv]) == 0
    assert seen == [level]
