"""Schaumbett answers ypka on ``schaumbett.v1.>`` (Schaumbett FR-064/065, its DESIGN 10.2).

Proven like the SEESAW imports in ``test_permissions.py``:

- allow: a request from ``seesaw-consumer`` reaches the ``schaumbett`` responder, the reply
  comes back, and ``Nats-Request-Info`` names the requesting *user* (that needs ``share``);
- minimality: dropping any one rendered piece breaks that flow in the expected way;
- denials: nobody else reaches the service, and nobody but ``schaumbett`` may serve it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest
from harness import Conn, Server, connect
from nats.aio.msg import Msg
from nats.errors import NoRespondersError
from nats.errors import TimeoutError as NatsTimeoutError

from seesaw.nats.accounts import (
    CAPTURE,
    CONSUMER,
    GATE,
    SCHAUMBETT,
    SCHAUMBETT_SERVICE,
    User,
)

SUBJECT = "schaumbett.v1.search"
REQUEST_INFO = "Nats-Request-Info"


async def _responder(server: Server) -> tuple[Conn, list[dict[str, str] | None]]:
    """``schaumbett`` answering every request with ``ok``; records each request's info header."""
    conn = await connect(server, SCHAUMBETT)
    seen: list[dict[str, str] | None] = []

    async def answer(msg: Msg) -> None:
        raw = (msg.headers or {}).get(REQUEST_INFO)
        seen.append(json.loads(raw) if raw else None)
        await msg.respond(b"ok")

    await conn.nc.subscribe(SCHAUMBETT_SERVICE.subject, cb=answer)
    await conn.nc.flush(timeout=1)
    return conn, seen


async def _ask(server: Server, requester: User = CONSUMER) -> tuple[bytes, Conn]:
    conn = await connect(server, requester)
    reply = await conn.nc.request(SUBJECT, b"{}", timeout=1)
    return reply.data, conn


async def test_consumer_asks_schaumbett_and_the_header_names_the_user(server: Server):
    responder, seen = await _responder(server)
    data, conn = await _ask(server)
    assert data == b"ok"
    assert len(seen) == 1
    info = seen[0]
    assert info is not None
    assert info["acc"] == CONSUMER.account
    assert info["user"] == CONSUMER.name
    for c in (conn, responder):
        await c.nc.close()


def _drop(account: str, keep: Callable[[str], bool]) -> Callable[[str], str]:
    """An edit that removes, inside ``account``'s block only, every line ``keep`` rejects."""

    def edit(text: str) -> str:
        out, inside = [], False
        for line in text.splitlines():
            if line == f"{account} {{":
                inside = True
            elif inside and line == "}":
                inside = False
            if inside and not keep(line):
                continue
            out.append(line)
        assert out != text.splitlines(), "the edit removed nothing"
        return "\n".join(out)

    return edit


QUOTED = json.dumps(SCHAUMBETT_SERVICE.subject)


def _is_list_item(line: str) -> bool:
    return line.strip() == QUOTED


async def test_without_share_the_header_names_only_the_account(server_factory):
    def without_share(text: str) -> str:
        assert text.count(", share: true }") == 1
        return text.replace(", share: true }", " }")

    server = server_factory(edit=without_share)
    responder, seen = await _responder(server)
    data, conn = await _ask(server)
    assert data == b"ok"
    info = seen[0]
    assert info is not None
    assert info["acc"] == CONSUMER.account
    assert "user" not in info
    for c in (conn, responder):
        await c.nc.close()


async def test_without_the_responder_subscribe_there_are_no_responders(server_factory):
    server = server_factory(edit=_drop(SCHAUMBETT.account, lambda line: not _is_list_item(line)))
    responder, _ = await _responder(server)
    with pytest.raises(NoRespondersError):
        await _ask(server)
    assert responder.violations()
    await responder.nc.close()


async def test_without_allow_responses_the_reply_is_refused(server_factory):
    server = server_factory(
        edit=_drop(SCHAUMBETT.account, lambda line: line.strip() != "allow_responses: true")
    )
    responder, seen = await _responder(server)
    with pytest.raises(NatsTimeoutError):
        await _ask(server)
    assert len(seen) == 1, "the request arrived; only the reply was refused"
    await responder.nc.flush(timeout=1)
    await asyncio.sleep(0.05)
    assert responder.violations()
    await responder.nc.close()


async def test_without_the_import_there_are_no_responders(server_factory):
    server = server_factory(
        edit=_drop(CONSUMER.account, lambda line: f"subject: {QUOTED}" not in line)
    )
    responder, seen = await _responder(server)
    with pytest.raises(NoRespondersError):
        await _ask(server)
    assert seen == []
    await responder.nc.close()


async def test_without_the_publish_entry_the_request_is_a_violation(server_factory):
    server = server_factory(edit=_drop(CONSUMER.account, lambda line: not _is_list_item(line)))
    responder, seen = await _responder(server)
    conn = await connect(server, CONSUMER)
    with pytest.raises(NatsTimeoutError):
        await conn.nc.request(SUBJECT, b"{}", timeout=1)
    assert any(SUBJECT in v for v in conn.violations())
    assert seen == []
    for c in (conn, responder):
        await c.nc.close()


async def test_capture_may_not_ask(server: Server):
    responder, seen = await _responder(server)
    conn = await connect(server, CAPTURE)
    with pytest.raises(NatsTimeoutError):
        await conn.nc.request(SUBJECT, b"{}", timeout=1)
    assert any(SUBJECT in v for v in conn.violations())
    assert seen == []
    for c in (conn, responder):
        await c.nc.close()


async def test_the_gate_account_does_not_import_the_service(server: Server):
    """The gate may publish anything in SEESAW, but SEESAW has no route to Schaumbett."""
    responder, seen = await _responder(server)
    gate = await connect(server, GATE)
    with pytest.raises(NoRespondersError):
        await gate.nc.request(SUBJECT, b"{}", timeout=1)
    assert seen == []
    for c in (gate, responder):
        await c.nc.close()


@pytest.mark.parametrize("user", [CAPTURE, CONSUMER], ids=lambda u: u.name)
async def test_only_schaumbett_may_serve(server: Server, user: User):
    conn = await connect(server, user)
    await conn.nc.subscribe(SCHAUMBETT_SERVICE.subject)
    await conn.nc.flush(timeout=1)
    await asyncio.sleep(0.05)
    assert any(SCHAUMBETT_SERVICE.subject in v for v in conn.violations())
    await conn.nc.close()


async def _ask_forged(server: Server) -> dict[str, str] | None:
    responder, seen = await _responder(server)
    conn = await connect(server, CONSUMER)
    forged = json.dumps({"acc": "FORGED", "user": "forged"})
    reply = await conn.nc.request(SUBJECT, b"{}", headers={REQUEST_INFO: forged}, timeout=1)
    assert reply.data == b"ok"
    for c in (conn, responder):
        await c.nc.close()
    assert len(seen) == 1
    return seen[0]


async def test_a_forged_request_info_header_is_replaced_by_the_server(server: Server):
    """Schaumbett trusts the header for identity: the requester cannot set it itself."""
    info = await _ask_forged(server)
    assert info is not None
    assert info["acc"] == CONSUMER.account
    assert info["user"] == CONSUMER.name


async def test_without_share_a_forged_header_is_still_replaced(server_factory):
    """Documents the server without ``share``: account only, and still not the client's."""
    server = server_factory(edit=lambda text: text.replace(", share: true }", " }"))
    info = await _ask_forged(server)
    assert info is not None
    assert info["acc"] == CONSUMER.account
    assert "user" not in info
