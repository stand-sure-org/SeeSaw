"""Users and permissions of the SEESAW account (DESIGN 9.2), declared once.

The server config fragment is rendered from this data. The integration tests run against that
rendered fragment, so the permission sets here are the ones the tests prove (PLAN N1).

Each restricted user has its own inbox prefix and may subscribe only below it. With the shared
default ``_INBOX.>``, any user in the account could subscribe there and receive replies meant for
others: raw events fetched by the gate, KV values, crop chunks.

Only seesaw-gate creates consumers. A create request chooses the deliver subject, and a push
consumer delivering onto a stream's subject injects into that stream (see ``seesaw.nats.objstore``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from seesaw.nats.topology import HEALTH_CAPTURE, TOPOLOGY

ACCOUNT = "SEESAW"


@dataclass(frozen=True, slots=True)
class Permissions:
    publish: tuple[str, ...]
    subscribe: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class User:
    name: str
    inbox_prefix: str
    auth_env: str
    permissions: Permissions | None
    """None means account-wide (the gate also provisions)."""


_RAW = TOPOLOGY.raw.name
_MEMOS = TOPOLOGY.memos.name
_KV = TOPOLOGY.payloads.stream
_OBJ = TOPOLOGY.crops.stream
_OBJ_BUCKET = TOPOLOGY.crops.bucket
_YPKA = TOPOLOGY.ypka.durable

CAPTURE = User(
    name="seesaw-capture",
    inbox_prefix="_INBOX_seesaw_capture",
    auth_env="SEESAW_NATS_CAPTURE_PASSWORD",
    permissions=Permissions(
        publish=(
            "seesaw.raw.v1.>",
            HEALTH_CAPTURE,
            f"$O.{_OBJ_BUCKET}.>",
            f"$JS.API.STREAM.INFO.{_OBJ}",
            f"$JS.API.STREAM.MSG.GET.{_OBJ}",
        ),
        subscribe=("_INBOX_seesaw_capture.>",),
    ),
)

GATE = User(
    name="seesaw-gate",
    inbox_prefix="_INBOX_seesaw_gate",
    auth_env="SEESAW_NATS_GATE_PASSWORD",
    permissions=None,
)

CONSUMER = User(
    name="seesaw-consumer",
    inbox_prefix="_INBOX_seesaw_consumer",
    auth_env="SEESAW_NATS_CONSUMER_PASSWORD",
    permissions=Permissions(
        publish=(
            # memos: bind to the durable pull consumer that `seesaw provision` creates
            f"$JS.API.CONSUMER.MSG.NEXT.{_MEMOS}.{_YPKA}",
            f"$JS.ACK.{_MEMOS}.{_YPKA}.>",
            # payloads: KV get only (the bucket is provisioned with direct get)
            f"$JS.API.STREAM.INFO.{_KV}",
            f"$JS.API.DIRECT.GET.{_KV}.>",
            # crops: direct gets only (seesaw.nats.objstore.read_crop), no consumer
            f"$JS.API.DIRECT.GET.{_OBJ}",
            f"$JS.API.DIRECT.GET.{_OBJ}.>",
        ),
        subscribe=("_INBOX_seesaw_consumer.>",),
    ),
)

USERS: tuple[User, ...] = (CAPTURE, GATE, CONSUMER)

JETSTREAM_LIMITS = "{ max_file: 2GB, max_mem: 0, max_streams: 8, max_consumers: 32 }"
"""Covers the topology's 1344 MiB of max_bytes plus overhead, and caps SeeSaw (DESIGN 9.1)."""


def _rule(kind: str, items: tuple[str, ...]) -> list[str]:
    pad = " " * 8
    # An empty allow list means "no restriction" to nats-server, so nothing allowed is a deny-all.
    if not items:
        return [f'{pad}{kind}: {{ deny: [ ">" ] }}']
    if len(items) == 1:
        return [f"{pad}{kind}: {{ allow: [ {json.dumps(items[0])} ] }}"]
    return [
        f"{pad}{kind}: {{ allow: [",
        *(f"{pad}  {json.dumps(s)}" for s in items),
        f"{pad}] }}",
    ]


def render_account(passwords: Mapping[str, str], *, users: tuple[User, ...] = USERS) -> str:
    """The ``SEESAW { ... }`` block for the ``accounts {}`` section of nats-server.conf.

    ``passwords`` maps user name to the value the server stores: a bcrypt hash from
    ``nats server passwd`` on a real server, a throw-away plaintext in tests.
    """
    lines = [f"{ACCOUNT} {{", f"  jetstream: {JETSTREAM_LIMITS}", "  users: ["]
    for user in users:
        head = f"    {{ user: {json.dumps(user.name)}, password: {json.dumps(passwords[user.name])}"
        if user.permissions is None:
            lines.append(head + " }")
            continue
        p = user.permissions
        lines.append(head + ", permissions: {")
        lines += _rule("publish", p.publish)
        lines += _rule("subscribe", p.subscribe)
        lines.append("    } }")
    lines += ["  ]", "}"]
    return "\n".join(lines)
