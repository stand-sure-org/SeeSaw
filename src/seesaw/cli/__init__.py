"""``seesaw`` command line: provision | account-config (DESIGN 9)."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence

DEFAULT_URL = "nats://127.0.0.1:4222"
"""Loopback by address, not ``localhost`` (DESIGN 9.3)."""


async def _provision(url: str) -> int:
    import nats

    from seesaw.nats.accounts import GATE
    from seesaw.nats.provision import ProvisionError, provision

    password = os.environ.get(GATE.auth_env)
    if not password:
        print(f"seesaw provision: set {GATE.auth_env} (e.g. via fnox exec)", file=sys.stderr)
        return 2
    nc = await nats.connect(
        url,
        user=GATE.name,
        password=password,
        inbox_prefix=GATE.inbox_prefix,
        allow_reconnect=False,
        connect_timeout=5,
    )
    try:
        changes = await provision(nc.jetstream())
    except ProvisionError as e:
        print(f"seesaw provision: {e}", file=sys.stderr)
        return 1
    finally:
        await nc.close()
    for c in changes:
        detail = f" ({', '.join(c.fields)})" if c.fields else ""
        print(f"{c.action:9} {c.kind:12} {c.name}{detail}")
    return 0


def _account_config() -> int:
    from seesaw.nats.accounts import USERS, render_accounts

    print(render_accounts({u.name: f"<bcrypt hash of {u.auth_env}>" for u in USERS}))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="seesaw")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("provision", help="create or update the SEESAW streams, KV, Object Store")
    p.add_argument("--url", default=os.environ.get("SEESAW_NATS_URL", DEFAULT_URL))
    sub.add_parser("account-config", help="print the SEESAW account block for nats-server.conf")
    args = parser.parse_args(argv)
    if args.command == "provision":
        return asyncio.run(_provision(args.url))
    return _account_config()
