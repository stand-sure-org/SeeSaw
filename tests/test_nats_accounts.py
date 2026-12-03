"""Unit tests for the rendered SEESAW account block (no server needed)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from seesaw.nats.accounts import ACCOUNT, CAPTURE, CONSUMER, USERS, Permissions, render_accounts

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
    for user in (CAPTURE, CONSUMER):
        assert user.permissions is not None
        assert f"{user.inbox_prefix}.>" in user.permissions.subscribe
        assert "_INBOX.>" not in user.permissions.subscribe
        assert not any(s.startswith("_INBOX.") for s in user.permissions.publish)


def test_empty_set_renders_as_deny_all_not_as_no_restriction():
    locked = dataclasses.replace(CAPTURE, permissions=Permissions(publish=(), subscribe=()))
    out = render_accounts({CAPTURE.name: "x"}, users=(locked,))
    assert out.count('{ deny: [ ">" ] }') == 2
    assert "allow: [ ]" not in out


def test_every_import_has_an_export_for_that_account_only():
    out = render_accounts(PLACEHOLDERS)
    for user in (CAPTURE, CONSUMER):
        assert user.account != ACCOUNT
        assert user.permissions is not None
        for subject in user.permissions.publish:
            assert f"service: {{ account: {ACCOUNT}, subject: {json.dumps(subject)} }}" in out
            assert f"{{ service: {json.dumps(subject)}, accounts: [ {user.account} ]" in out
    # only SEESAW has JetStream
    assert out.count("jetstream:") == 1


def test_consumer_has_no_raw_stream_or_write_access():
    assert CONSUMER.permissions is not None
    pub = CONSUMER.permissions.publish
    assert not any("SEESAW_RAW" in s or s.startswith(("seesaw.", "$KV.", "$O.")) for s in pub)
