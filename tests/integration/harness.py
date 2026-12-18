"""Ephemeral nats-server with the SEESAW account rendered from ``seesaw.nats.accounts``.

Each server gets its own random ports, store directory and per-run passwords (never literals).
Locally the tests skip when ``nats-server`` is not on PATH; in CI (``CI`` set) they fail instead.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterator  # noqa: F401
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import nats
import pytest
from nats.aio.client import Client

from seesaw.nats.accounts import USERS, User, render_accounts
from seesaw.nats.objstore import read_crop

NATS_SERVER = shutil.which("nats-server")
SAMPLE_PATH = Path(__file__).resolve().parents[2] / "contracts" / "consumer" / "sample_consumer.py"


def load_sample() -> Any:
    """The contract pack's sample consumer (a file, not a package module)."""
    if "sample_consumer" in sys.modules:
        return sys.modules["sample_consumer"]
    spec = importlib.util.spec_from_file_location("sample_consumer", SAMPLE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Server:
    port: int
    passwords: dict[str, str]
    proc: subprocess.Popen[bytes]
    log: Path
    http: int = 0

    @property
    def url(self) -> str:
        return f"nats://127.0.0.1:{self.port}"


@dataclass
class Conn:
    """A client plus every asynchronous error the server sent it (permission violations)."""

    nc: Client
    errors: list[str] = field(default_factory=list)

    def violations(self) -> list[str]:
        return [e for e in self.errors if "permissions violation" in e.lower()]


def start_server(
    tmp: Path, users: tuple[User, ...] = USERS, edit: Callable[[str], str] | None = None
) -> Server:
    """``edit`` changes the rendered accounts block before the server reads it (minimality
    tests drop one rendered line)."""
    if NATS_SERVER is None:
        if os.environ.get("CI"):
            pytest.fail("nats-server is not installed in CI")
        pytest.skip("nats-server not on PATH")
    passwords = {u.name: secrets.token_urlsafe(18) for u in users}
    # _free_port releases the port before nats-server binds it, so another process can take it
    # in between (seen in CI). Retry with fresh ports when the server exits on a bind error.
    for _ in range(4):
        server = _start(tmp, users, passwords, edit)
        if server is not None:
            return server
    pytest.fail("nats-server did not start: ports kept being taken")


def _start(
    tmp: Path,
    users: tuple[User, ...],
    passwords: dict[str, str],
    edit: Callable[[str], str] | None = None,
) -> Server | None:
    port, http = _free_port(), _free_port()
    store = tmp / "js"
    conf = tmp / "nats.conf"
    log = tmp / "nats.log"
    log.unlink(missing_ok=True)
    accounts = render_accounts(passwords, users=users)
    if edit is not None:
        accounts = edit(accounts)
    conf.write_text(
        f'host: 127.0.0.1\nport: {port}\nhttp: "127.0.0.1:{http}"\n'
        f"jetstream {{ store_dir: {str(store)!r}, max_file_store: 4GB, max_memory_store: 64MB }}\n"
        f"accounts {{\n{accounts}\n}}\n"
    )
    proc = _launch(conf, log, http)
    if proc is None:
        return None
    return Server(port=port, passwords=passwords, proc=proc, log=log, http=http)


def _launch(conf: Path, log: Path, http: int) -> subprocess.Popen[bytes] | None:
    """Start nats-server on ``conf`` and wait for JetStream; None on a port bind race."""
    proc = subprocess.Popen(  # noqa: S603 - fixed binary, config we wrote
        [NATS_SERVER, "-c", str(conf), "-l", str(log)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10
    health = f"http://127.0.0.1:{http}/healthz?js-enabled-only=true"
    while True:
        try:
            with urllib.request.urlopen(health, timeout=1) as r:
                if r.status == 200:
                    return proc
        except OSError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            if log.exists() and "address already in use" in log.read_text():
                return None
            pytest.fail(f"nats-server did not start:\n{log.read_text() if log.exists() else ''}")
        time.sleep(0.05)


def restart_server(server: Server) -> None:
    """Start a stopped server again with the same config: the same ports, JetStream store
    and passwords, so a client's reconnect reaches it (K9a: an outage mid-stream)."""
    proc = _launch(server.log.parent / "nats.conf", server.log, server.http)
    if proc is None:
        pytest.fail("nats-server did not restart: its port was taken meanwhile")
    server.proc = proc


def stop_server(server: Server) -> None:
    server.proc.terminate()
    try:
        server.proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.proc.kill()


async def connect(server: Server, user: User) -> Conn:
    conn = Conn(nc=Client())

    async def on_error(e: Exception) -> None:
        conn.errors.append(str(e))

    conn.nc = await nats.connect(
        server.url,
        user=user.name,
        password=server.passwords[user.name],
        inbox_prefix=user.inbox_prefix,
        error_cb=on_error,
        allow_reconnect=False,
        connect_timeout=2,
    )
    return conn


# --- flows: what each restricted user really does, used by the allow and minimality tests ---

MEMO_ID = "01KBQ8Z5V2W9N3J6T4R7Y1M0XA"
CROP_NAME = f"{MEMO_ID}.jpg"
CROP_BYTES = 1024 * 1024 + 7
"""Above the crop cap and not a multiple of the 128 KiB chunk size."""


async def seed(server: Server) -> None:
    """Provision, then publish one memo, one payload and one crop as the gate."""
    from seesaw.nats.accounts import GATE
    from seesaw.nats.provision import provision

    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await provision(js)
    await js.publish("seesaw.memo.v1.focus.ghostty", b'{"id":"' + MEMO_ID.encode() + b'"}')
    kv = await js.key_value("ax_contexts")
    await kv.put(MEMO_ID, b'{"payload":1}')
    obs = await js.object_store("SEESAW_CROPS")
    await obs.put(CROP_NAME, b"\xff\xd8" + bytes(CROP_BYTES))
    await gate.nc.close()


class FlowError(AssertionError):
    pass


async def consumer_flow(server: Server, user: User) -> None:
    """ypka: bind to its durable on the memo stream, fetch + ack, KV get, crop read."""
    conn = await connect(server, user)
    try:
        js = conn.nc.jetstream(prefix=user.api_prefix, timeout=1.5)
        sub = await js.pull_subscribe_bind(durable="ypka", stream="SEESAW_MEMOS")
        msgs = await sub.fetch(1, timeout=1.5)
        assert MEMO_ID.encode() in msgs[0].data
        await msgs[0].ack_sync(timeout=1.5)
        kv = await js.key_value("ax_contexts")
        assert (await kv.get(MEMO_ID)).value == b'{"payload":1}'
        got = await asyncio.wait_for(read_crop(js, f"obj://SEESAW_CROPS/{CROP_NAME}"), 5)
        assert got == b"\xff\xd8" + bytes(CROP_BYTES)
        await conn.nc.flush(timeout=1)
        await asyncio.sleep(0.05)  # a core-publish denial arrives as an async -ERR
    except Exception as e:
        raise FlowError(f"{type(e).__name__}: {e}; violations={conn.violations()}") from e
    finally:
        await conn.nc.close()
    if conn.violations():
        raise FlowError(f"violations={conn.violations()}")


async def schaumbett_flow(server: Server, user: User) -> None:
    """Schaumbett: bind to its own durable on the memo stream, fetch, settle in two steps
    (``in_progress`` then ack), KV get (no crops).

    Two steps on purpose: ``schaumbett`` has ``allow_responses`` (it serves ypka), which lets it
    send one reply to each message delivered to it, so a lone ack would pass even without the
    ``$JS.ACK`` entry. The second settle needs the entry, and that is what keeps it minimal."""
    conn = await connect(server, user)
    try:
        js = conn.nc.jetstream(prefix=user.api_prefix, timeout=1.5)
        sub = await js.pull_subscribe_bind(durable="schaumbett", stream="SEESAW_MEMOS")
        msgs = await sub.fetch(1, timeout=1.5)
        assert MEMO_ID.encode() in msgs[0].data
        await msgs[0].in_progress()
        await msgs[0].ack_sync(timeout=1.5)
        kv = await js.key_value("ax_contexts")
        assert (await kv.get(MEMO_ID)).value == b'{"payload":1}'
        await conn.nc.flush(timeout=1)
        await asyncio.sleep(0.05)  # a core-publish denial arrives as an async -ERR
    except Exception as e:
        raise FlowError(f"{type(e).__name__}: {e}; violations={conn.violations()}") from e
    finally:
        await conn.nc.close()
    if conn.violations():
        raise FlowError(f"violations={conn.violations()}")


async def capture_flow(server: Server, user: User) -> None:
    """capture: JetStream publish of a raw event (acked), crop put, own heartbeat."""
    conn = await connect(server, user)
    try:
        js = conn.nc.jetstream(prefix=user.api_prefix, timeout=1.5)
        ack = await js.publish(
            "seesaw.raw.v1.focus", b"{}", stream="SEESAW_RAW", headers={"Nats-Msg-Id": MEMO_ID}
        )
        assert ack.stream == "SEESAW_RAW"
        obs = await js.object_store("SEESAW_CROPS")
        await obs.put("01KBQ8Z5V2W9N3J6T4R7Y1M0XB.jpg", b"\xff\xd8" + bytes(2 * 1024 * 1024))
        await conn.nc.publish("seesaw.ops.v1.health.capture", b"{}")
        await conn.nc.flush(timeout=1)
        await asyncio.sleep(0.05)  # a core-publish denial arrives as an async -ERR
    except Exception as e:
        raise FlowError(f"{type(e).__name__}: {e}; violations={conn.violations()}") from e
    finally:
        await conn.nc.close()
    if conn.violations():
        raise FlowError(f"violations={conn.violations()}")
