"""Unit tests for the rendered SEESAW account block (no server needed)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from seesaw.nats.accounts import (
    ACCOUNT,
    CAPTURE,
    CONSUMER,
    GATE,
    SCHAUMBETT,
    SCHAUMBETT_SERVICE,
    SERVICES,
    STREAMED_RESPONSES,
    USERS,
    Permissions,
    render_accounts,
)

DESIGN = Path(__file__).parents[1] / ".specify/features/capture-gate/DESIGN.md"
PLACEHOLDERS = {u.name: f"<bcrypt hash of {u.auth_env}>" for u in USERS}


def test_design_9_2_carries_the_generated_block():
    """DESIGN 9.2 shows the block indented by two spaces inside ``accounts {}``."""
    block = render_accounts(PLACEHOLDERS)
    indented = "\n".join(("  " + line) if line else line for line in block.splitlines())
    assert indented in DESIGN.read_text(), "run `seesaw account-config` and update DESIGN 9.2"


def test_each_restricted_user_subscribes_only_below_its_own_inbox():
    prefixes = {u.inbox_prefix for u in USERS}
    assert len(prefixes) == len(USERS)
    for user in (CAPTURE, CONSUMER, SCHAUMBETT):
        assert user.permissions is not None
        assert f"{user.inbox_prefix}.>" in user.permissions.subscribe
        assert "_INBOX.>" not in user.permissions.subscribe
        assert not any(s.startswith("_INBOX.") for s in user.permissions.publish)


def test_empty_set_renders_as_deny_all_not_as_no_restriction():
    locked = dataclasses.replace(CAPTURE, permissions=Permissions(publish=(), subscribe=()))
    out = render_accounts({CAPTURE.name: "x"}, users=(locked,))
    assert out.count('{ deny: [ ">" ] }') == 2
    assert "allow: [ ]" not in out


def test_every_import_has_an_export_for_exactly_the_importing_accounts():
    out = render_accounts(PLACEHOLDERS)
    importers = (CAPTURE, CONSUMER, SCHAUMBETT)
    assert len({u.account for u in importers}) == len(importers)
    for user in importers:
        assert user.account != ACCOUNT
        assert user.permissions is not None
        for subject in user.permissions.publish:
            assert f"service: {{ account: {ACCOUNT}, subject: {json.dumps(subject)} }}" in out
            accounts = [
                u.account
                for u in importers
                if u.permissions is not None and subject in u.permissions.publish
            ]
            assert f"{{ service: {json.dumps(subject)}, accounts: [ {', '.join(accounts)} ]" in out
    # only SEESAW has JetStream
    assert out.count("jetstream:") == 1


def test_consumer_has_no_raw_stream_or_write_access():
    assert CONSUMER.permissions is not None
    pub = CONSUMER.permissions.publish
    assert not any("SEESAW_RAW" in s or s.startswith(("seesaw.", "$KV.", "$O.")) for s in pub)


def test_schaumbett_reads_its_own_durable_and_payloads_only():
    """Schaumbett D6: bind/fetch/ack on durable `schaumbett`, KV get on ax_contexts. No crops,
    no raw stream, no writes, nothing on ypka's durable."""
    assert SCHAUMBETT.name == "schaumbett"
    assert SCHAUMBETT.auth_env == "SEESAW_NATS_SCHAUMBETT_PASSWORD"
    assert SCHAUMBETT.account not in (ACCOUNT, CONSUMER.account, CAPTURE.account)
    assert SCHAUMBETT.permissions is not None
    assert SCHAUMBETT.permissions.publish == (
        "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett",
        "$JS.ACK.SEESAW_MEMOS.schaumbett.>",
        "$JS.API.STREAM.INFO.KV_ax_contexts",
        "$JS.API.DIRECT.GET.KV_ax_contexts.>",
    )
    assert SCHAUMBETT.permissions.subscribe == (f"{SCHAUMBETT.inbox_prefix}.>",)


def test_every_pull_export_streams_its_responses():
    pulls = {
        s
        for u in USERS
        if u.permissions is not None
        for s in u.permissions.publish
        if ".CONSUMER.MSG.NEXT." in s
    }
    assert pulls == STREAMED_RESPONSES


def test_schaumbett_serves_ypka_and_nobody_else():
    """Schaumbett FR-064: only seesaw-consumer may ask; only schaumbett answers."""
    assert SERVICES == (SCHAUMBETT_SERVICE,)
    assert SCHAUMBETT_SERVICE.subject == "schaumbett.v1.>"
    assert SCHAUMBETT_SERVICE.responder is SCHAUMBETT
    assert SCHAUMBETT_SERVICE.requesters == (CONSUMER,)
    out = render_accounts(PLACEHOLDERS)
    # exported from Schaumbett's account, never from SEESAW, to the consumer only
    seesaw = out[: out.index(f"{CAPTURE.account} {{")]
    assert "schaumbett.v1" not in seesaw
    assert out.count('{ service: "schaumbett.v1.>", accounts: [ SEESAW_CONSUMER ] }') == 1
    assert (
        out.count(
            '{ service: { account: SEESAW_SCHAUMBETT, subject: "schaumbett.v1.>" }, share: true }'
        )
        == 1
    )
    assert out.count("allow_responses: true") == 1
    assert out.count("share: true") == 1


def test_a_service_renders_nothing_when_its_users_are_absent():
    out = render_accounts({CAPTURE.name: "x"}, users=(CAPTURE,))
    assert "schaumbett" not in out
    assert "allow_responses" not in out


def test_a_service_may_not_involve_the_seesaw_account():
    bad = dataclasses.replace(SCHAUMBETT_SERVICE, requesters=(GATE,))
    with pytest.raises(ValueError, match="seesaw-gate"):
        render_accounts(PLACEHOLDERS, services=(bad,))
