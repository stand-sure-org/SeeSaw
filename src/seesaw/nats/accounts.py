"""Accounts, users and permissions for SeeSaw on NATS (DESIGN 9.2), declared once.

The server config fragment is rendered from this data. The integration tests run against that
rendered fragment, so the sets here are the ones the tests prove (PLAN N1).

All JetStream data lives in account ``SEESAW``, whose only user is ``seesaw-gate``. Capture,
the consumer (ypka) and Schaumbett each live in their own account with no JetStream, reaching
``SEESAW`` only through service imports of exactly the subjects in their ``publish`` set (which
is also their user-level publish allow list). Why separate accounts: publish permissions never
check the reply-to, and inside one account any allowed request with a reply set to a stream
subject makes the server write its response into that stream (measured in N1). Responses to an
imported service always return to the importer's account, where no stream exists.

Only seesaw-gate creates consumers: a create request chooses the deliver subject, and a push
consumer delivering onto a stream's subject injects into that stream (see ``seesaw.nats.objstore``).

Besides the ``SEESAW`` imports, one restricted user may answer requests from another: a
``Service`` (Schaumbett answers ypka on ``schaumbett.v1.>``, Schaumbett FR-064). That export
lives in the responder's account, never in ``SEESAW``, and is imported with ``share: true`` so
the ``Nats-Request-Info`` header names the requesting user, not only its account.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from seesaw.nats.topology import HEALTH_CAPTURE, TOPOLOGY

ACCOUNT = "SEESAW"
"""Holds every stream, KV and Object Store; its only user is the gate."""

API_PREFIX = "JS.SEESAW.API"
"""JetStream API prefix inside the importing accounts: ``nc.jetstream(prefix=API_PREFIX)``.
An account without JetStream answers ``$JS.API.*`` itself ("JetStream not enabled"), so the
imports map ``$JS.API.<x>`` to ``JS.SEESAW.API.<x>``."""


def local_subject(subject: str) -> str:
    """The subject an importing client publishes for an exported ``SEESAW`` subject."""
    if subject.startswith("$JS.API."):
        return API_PREFIX + subject.removeprefix("$JS.API")
    return subject


@dataclass(frozen=True, slots=True)
class Permissions:
    publish: tuple[str, ...]
    subscribe: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class User:
    name: str
    account: str
    inbox_prefix: str
    auth_env: str
    permissions: Permissions | None
    """None means account-wide (the gate also provisions). For a user outside ``ACCOUNT``,
    ``publish`` lists the ``SEESAW`` subjects it imports; the user may publish their
    ``local_subject`` forms."""

    @property
    def api_prefix(self) -> str:
        return "$JS.API" if self.account == ACCOUNT else API_PREFIX


_RAW = TOPOLOGY.raw.name
_MEMOS = TOPOLOGY.memos.name
_KV = TOPOLOGY.payloads.stream
_OBJ = TOPOLOGY.crops.stream
_OBJ_BUCKET = TOPOLOGY.crops.bucket
_YPKA = TOPOLOGY.ypka.durable
_SCHAUMBETT = TOPOLOGY.schaumbett.durable

CAPTURE = User(
    name="seesaw-capture",
    account="SEESAW_CAPTURE",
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
    account=ACCOUNT,
    inbox_prefix="_INBOX_seesaw_gate",
    auth_env="SEESAW_NATS_GATE_PASSWORD",
    permissions=None,
)

CONSUMER = User(
    name="seesaw-consumer",
    account="SEESAW_CONSUMER",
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

SCHAUMBETT = User(
    name="schaumbett",
    account="SEESAW_SCHAUMBETT",
    inbox_prefix="_INBOX_schaumbett",
    auth_env="SEESAW_NATS_SCHAUMBETT_PASSWORD",
    permissions=Permissions(
        publish=(
            # memos: bind to its own provisioned durable (Schaumbett D6), never ypka's
            f"$JS.API.CONSUMER.MSG.NEXT.{_MEMOS}.{_SCHAUMBETT}",
            f"$JS.ACK.{_MEMOS}.{_SCHAUMBETT}.>",
            # payloads: KV get only, to hydrate payload_ref; no crops (text-only, D7)
            f"$JS.API.STREAM.INFO.{_KV}",
            f"$JS.API.DIRECT.GET.{_KV}.>",
        ),
        subscribe=("_INBOX_schaumbett.>",),
    ),
)

USERS: tuple[User, ...] = (CAPTURE, GATE, CONSUMER, SCHAUMBETT)


@dataclass(frozen=True, slots=True)
class Service:
    """Request-reply between two restricted users, outside ``SEESAW`` (no JetStream involved).

    Renders: the responder may subscribe to ``subject`` and has ``allow_responses``; its account
    exports the service to exactly the requesters' accounts; each requester's account imports it
    with ``share: true``, and the requester may publish ``subject`` (unmapped)."""

    subject: str
    responder: User
    requesters: tuple[User, ...]


SCHAUMBETT_SERVICE = Service(
    subject="schaumbett.v1.>",
    responder=SCHAUMBETT,
    requesters=(CONSUMER,),
)
"""Schaumbett FR-064/065 (its DESIGN 10.2): ypka asks Schaumbett search/get/around/recent."""

SERVICES: tuple[Service, ...] = (SCHAUMBETT_SERVICE,)

STREAMED_RESPONSES = frozenset(
    {
        f"$JS.API.CONSUMER.MSG.NEXT.{_MEMOS}.{_YPKA}",
        f"$JS.API.CONSUMER.MSG.NEXT.{_MEMOS}.{_SCHAUMBETT}",
    }
)
"""Exports whose request gets several response messages (a pull fetch)."""

JETSTREAM_LIMITS = "{ max_file: 2GB, max_mem: 0, max_streams: 8, max_consumers: 32 }"
"""Covers the topology's 1344 MiB of max_bytes plus overhead, and caps SeeSaw (DESIGN 9.1)."""


def _rule(kind: str, items: tuple[str, ...], pad: str) -> list[str]:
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


def _user(
    user: User, password: str, *, serves: tuple[str, ...] = (), requests: tuple[str, ...] = ()
) -> list[str]:
    head = f"    {{ user: {json.dumps(user.name)}, password: {json.dumps(password)}"
    if user.permissions is None:
        return [head + " }"]
    p = user.permissions
    pad = " " * 8
    publish = p.publish if user.account == ACCOUNT else tuple(map(local_subject, p.publish))
    return [
        head + ", permissions: {",
        *_rule("publish", publish + requests, pad),
        *_rule("subscribe", p.subscribe + serves, pad),
        *([f"{pad}allow_responses: true"] if serves else []),
        "    } }",
    ]


def _services(users: tuple[User, ...], services: tuple[Service, ...]) -> list[Service]:
    """The services among ``users``, matched by name (tests render modified copies)."""
    names = {u.name for u in users}
    kept = []
    for svc in services:
        requesters = tuple(r for r in svc.requesters if r.name in names)
        if svc.responder.name not in names or not requesters:
            continue
        for u in (svc.responder, *requesters):
            if u.account == ACCOUNT:
                raise ValueError(
                    f"{svc.subject}: {u.name} is in {ACCOUNT}; a service is between "
                    "restricted users"
                )
        kept.append(Service(svc.subject, svc.responder, requesters))
    return kept


def render_accounts(
    passwords: Mapping[str, str],
    *,
    users: tuple[User, ...] = USERS,
    services: tuple[Service, ...] = SERVICES,
) -> str:
    """The SeeSaw account blocks for the ``accounts {}`` section of nats-server.conf.

    ``passwords`` maps user name to the value the server stores: a bcrypt hash from
    ``nats server passwd`` on a real server, a throw-away plaintext in tests.
    """
    importers = [(u, u.permissions) for u in users if u.account != ACCOUNT]
    served = _services(users, services)
    exported: dict[str, list[str]] = {}
    for u, perms in importers:
        if perms is None:
            raise ValueError(f"{u.name}: a user outside {ACCOUNT} needs a permission set")
        for subject in perms.publish:
            exported.setdefault(subject, []).append(u.account)

    lines = [f"{ACCOUNT} {{", f"  jetstream: {JETSTREAM_LIMITS}", "  users: ["]
    for u in users:
        if u.account == ACCOUNT:
            lines += _user(u, passwords[u.name])
    lines.append("  ]")
    if exported:
        lines.append("  exports: [")
        for subject, accounts in exported.items():
            stream = ", response_type: stream" if subject in STREAMED_RESPONSES else ""
            lines.append(
                f"    {{ service: {json.dumps(subject)}, accounts: [ {', '.join(accounts)} ]"
                f"{stream} }}"
            )
        lines.append("  ]")
    lines.append("}")
    for u, perms in importers:
        assert perms is not None  # noqa: S101 - checked above; narrows the type
        serves = tuple(svc.subject for svc in served if svc.responder.name == u.name)
        asks = [svc for svc in served if any(r.name == u.name for r in svc.requesters)]
        lines += [f"{u.account} {{", "  users: ["]
        lines += _user(
            u, passwords[u.name], serves=serves, requests=tuple(svc.subject for svc in asks)
        )
        lines.append("  ]")
        mine = [svc for svc in served if svc.responder.name == u.name]
        if mine:
            lines.append("  exports: [")
            for svc in mine:
                accounts = ", ".join(r.account for r in svc.requesters)
                lines.append(
                    f"    {{ service: {json.dumps(svc.subject)}, accounts: [ {accounts} ] }}"
                )
            lines.append("  ]")
        if perms.publish or asks:
            lines.append("  imports: [")
            for s in perms.publish:
                to = local_subject(s)
                mapped = f", to: {json.dumps(to)}" if to != s else ""
                lines.append(
                    f"    {{ service: {{ account: {ACCOUNT}, subject: {json.dumps(s)} }}{mapped} }}"
                )
            for svc in asks:
                lines.append(
                    f"    {{ service: {{ account: {svc.responder.account}, "
                    f"subject: {json.dumps(svc.subject)} }}, share: true }}"
                )
            lines.append("  ]")
        lines.append("}")
    return "\n".join(lines)
