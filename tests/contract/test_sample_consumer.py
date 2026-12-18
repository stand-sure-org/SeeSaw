"""PLAN H1: the sample consumer in the contract pack, without a server.

``contracts/consumer/sample_consumer.py`` is copied into ypka, so it depends on nats-py only and
restates what it needs from SeeSaw (names, prefixes, the v1 consumer policy). These tests keep
that restatement in step with the source of truth, and pin how each delivery is settled.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from nats.js.errors import KeyDeletedError, KeyNotFoundError

from seesaw.contracts import policy
from seesaw.nats.accounts import (
    API_PREFIX,
    CONSUMER,
    SCHAUMBETT,
    SCHAUMBETT_SERVICE,
    local_subject,
)
from seesaw.nats.topology import MEMO_SUBJECTS, TOPOLOGY

REPO = Path(__file__).resolve().parents[2]
SAMPLE_PATH = REPO / "contracts" / "consumer" / "sample_consumer.py"
README = REPO / "contracts" / "README.md"
FIXTURES = REPO / "contracts" / "fixtures"


def load_sample() -> Any:
    spec = importlib.util.spec_from_file_location("sample_consumer", SAMPLE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sc = load_sample()


def memo_fixture(scenario: str = "typical") -> dict[str, Any]:
    return json.loads((FIXTURES / scenario / "memo.json").read_text())


def payload_fixture(scenario: str = "typical") -> dict[str, Any]:
    return json.loads((FIXTURES / scenario / "payload.json").read_text())


# --- the sample restates SeeSaw's names: keep them in step --------------------------------


def test_imports_nothing_but_the_standard_library_and_nats():
    tree = ast.parse(SAMPLE_PATH.read_text())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    third_party = roots - set(sys.stdlib_module_names) - {"__future__"}
    assert third_party == {"nats"}


def test_names_match_the_provisioned_topology_and_the_consumer_user():
    assert CONSUMER.name == sc.USER
    assert CONSUMER.inbox_prefix == sc.INBOX_PREFIX
    assert sc.API_PREFIX == API_PREFIX == CONSUMER.api_prefix
    assert CONSUMER.auth_env == sc.PASSWORD_ENV
    assert sc.STREAM == TOPOLOGY.ypka.stream == TOPOLOGY.memos.name
    assert TOPOLOGY.ypka.durable == sc.DURABLE
    assert TOPOLOGY.payloads.bucket == sc.KV_BUCKET
    assert TOPOLOGY.crops.bucket == sc.CROP_BUCKET
    assert TOPOLOGY.ypka.max_deliver == sc.MAX_DELIVER
    assert TOPOLOGY.ypka.ack_wait_s == sc.ACK_WAIT_S
    assert sc.MEMO_SUBJECTS == MEMO_SUBJECTS


def test_readme_lists_exactly_the_consumer_permissions():
    """The README table is the hand-off copy of DESIGN 9.2; it must not drift from the code."""
    text = README.read_text()
    section = text.split("## Subjects and permissions", 1)[1].split("\n## ", 1)[0]
    table = {m.group(1) for m in re.finditer(r"^\| `([^`]+)` \|", section, flags=re.MULTILINE)} - {
        "Subject"
    }
    subscribe = re.search(r"^Subscribe: only `([^`]+)`", section, flags=re.MULTILINE)
    assert CONSUMER.permissions is not None
    assert table == {local_subject(s) for s in CONSUMER.permissions.publish}
    assert subscribe is not None
    assert (subscribe.group(1),) == CONSUMER.permissions.subscribe


def test_readme_lists_exactly_the_schaumbett_permissions_and_durable():
    """Schaumbett's section is its hand-off copy of DESIGN 9.2 and 9.1; it must not drift."""
    text = README.read_text()
    section = text.split("## Schaumbett", 1)[1].split("\n## ", 1)[0]
    table = {m.group(1) for m in re.finditer(r"^\| `([^`]+)` \|", section, flags=re.MULTILINE)} - {
        "Subject"
    }
    subscribe = re.search(r"^Subscribe: only `([^`]+)`", section, flags=re.MULTILINE)
    assert SCHAUMBETT.permissions is not None
    assert table == {local_subject(s) for s in SCHAUMBETT.permissions.publish}
    assert subscribe is not None
    assert (subscribe.group(1),) == SCHAUMBETT.permissions.subscribe
    for fact in (
        f"user `{SCHAUMBETT.name}`",
        f"`{SCHAUMBETT.auth_env}`",
        f'inbox_prefix="{SCHAUMBETT.inbox_prefix}"',
        f"`{SCHAUMBETT.account}`",
        f"durable `{TOPOLOGY.schaumbett.durable}`",
        f"`ack_wait` {TOPOLOGY.schaumbett.ack_wait_s:.0f} s",
        f"`max_deliver` {TOPOLOGY.schaumbett.max_deliver}",
        f"`max_ack_pending` {TOPOLOGY.schaumbett.max_ack_pending}",
    ):
        assert fact in section, fact


@pytest.mark.parametrize(
    "path",
    [*sorted(FIXTURES.glob("*/memo.json")), *sorted((FIXTURES / "forward-compat").glob("*.json"))],
    ids=lambda p: f"{p.parent.name}/{p.name}",
)
def test_policy_agrees_with_the_reference_policy(path: Path):
    memo = json.loads(path.read_text())
    assert sc.should_handle(memo) == policy.should_handle(memo)
    if policy.should_handle(memo):
        assert sc.label(memo) == policy.label(memo)
        assert sc.alt_label(memo) == policy.alt_label(memo)


def test_policy_on_other_majors_and_unknown_values():
    memo = memo_fixture()
    assert not sc.should_handle({**memo, "schema": "seesaw.memo/2"})
    assert not sc.should_handle({**memo, "event_type": "hover"})
    assert sc.label({**memo, "classification": "future_label"}) == "other"
    for alt in ("calendar", "other", "prose"):
        unknown = {**memo, "classification": "meeting_notes", "alt_classification": alt}
        assert sc.alt_label(unknown) == policy.alt_label(unknown)
    assert set(sc.KNOWN_EVENT_TYPES) == set(policy.KNOWN_EVENT_TYPES)
    assert set(sc.KNOWN_LABELS) == set(policy.KNOWN["classification"])


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("ax_contexts/01M8XKMD40R45VVG034GY7T26B", ("ax_contexts", "01M8XKMD40R45VVG034GY7T26B")),
        ("other_bucket/K", ("other_bucket", "K")),
    ],
)
def test_payload_ref_splits_into_bucket_and_key(ref: str, expected: tuple[str, str]):
    assert sc.split_payload_ref(ref) == expected


@pytest.mark.parametrize("ref", ["", "ax_contexts", "ax_contexts/", "/K", "a/b/c"])
def test_malformed_payload_ref_is_rejected(ref: str):
    with pytest.raises(ValueError, match="payload_ref"):
        sc.split_payload_ref(ref)


# --- hydrate: the payload and its expiry ---------------------------------------------------


@dataclass
class Entry:
    value: bytes


@dataclass
class FakeKv:
    values: dict[str, bytes] = field(default_factory=dict)
    deleted: set[str] = field(default_factory=set)
    gets: list[str] = field(default_factory=list)

    async def get(self, key: str) -> Entry:
        self.gets.append(key)
        if key in self.deleted:
            raise KeyDeletedError()
        if key not in self.values:
            raise KeyNotFoundError()
        return Entry(self.values[key])


async def test_hydrate_returns_the_payload_and_its_expiry():
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})
    h = await sc.hydrate(kv, memo, now_ms=memo["ts_ms"])
    assert kv.gets == [memo["id"]]
    assert h.status == "ok"
    assert h.payload == payload
    assert h.expires_at_ms == payload["expires_at_ms"] == memo["expires_at_ms"]
    assert h.expires_in_ms == memo["expires_at_ms"] - memo["ts_ms"]
    assert h.label == "web_page"
    assert h.alt_label is None


async def test_a_payload_found_after_its_advertised_expiry_is_still_returned():
    """The KV TTL runs from the gate's put, a little after ``ts_ms``, so the entry can outlive
    ``expires_at_ms`` slightly. Data that is there is used; ``expires_in_ms`` goes negative."""
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})
    h = await sc.hydrate(kv, memo, now_ms=memo["expires_at_ms"] + 10)
    assert h.status == "ok"
    assert h.payload == payload
    assert h.expires_in_ms == -10


@pytest.mark.parametrize("deleted", [False, True], ids=["absent", "deleted"])
async def test_not_found_after_the_expiry_is_expired(deleted: bool):
    memo = memo_fixture()
    kv = FakeKv(deleted={memo["id"]} if deleted else set())
    h = await sc.hydrate(kv, memo, now_ms=memo["expires_at_ms"])
    assert h.status == "expired"
    assert h.payload is None
    assert h.expires_at_ms == memo["expires_at_ms"]


@pytest.mark.parametrize("deleted", [False, True], ids=["absent", "deleted"])
async def test_not_found_before_the_expiry_is_missing_not_an_error(deleted: bool):
    """Evicted early (bucket ``max_bytes``) or purged: still a normal outcome."""
    memo = memo_fixture()
    kv = FakeKv(deleted={memo["id"]} if deleted else set())
    h = await sc.hydrate(kv, memo, now_ms=memo["ts_ms"])
    assert h.status == "missing"
    assert h.payload is None


async def test_payload_from_another_bucket_is_refused():
    memo = {**memo_fixture(), "payload_ref": "elsewhere/01M8XKMD40R45VVG034GY7T26B"}
    with pytest.raises(ValueError, match="bucket"):
        await sc.hydrate(FakeKv(), memo, now_ms=0)


# --- process: how each delivery is settled -------------------------------------------------


@dataclass
class Meta:
    num_delivered: int


@dataclass
class FakeMsg:
    data: bytes
    num_delivered: int = 1
    settled: list[str] = field(default_factory=list)

    @property
    def metadata(self) -> Meta:
        return Meta(self.num_delivered)

    async def ack_sync(self, timeout: float = 1.0) -> None:
        self.settled.append("ack")

    async def nak(self, delay: float | None = None) -> None:
        self.settled.append(f"nak:{delay:g}" if delay is not None else "nak")

    async def term(self) -> None:
        self.settled.append("term")

    async def in_progress(self) -> None:
        self.settled.append("in_progress")


def msg_for(memo: dict[str, Any], **kw: Any) -> FakeMsg:
    return FakeMsg(json.dumps(memo).encode(), **kw)


async def test_handled_memo_is_acked_after_the_handler():
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})
    seen: list[Any] = []

    async def handler(h: Any) -> None:
        seen.append(h)

    msg = msg_for(memo, num_delivered=2)
    assert await sc.process(msg, kv, handler) == "handled"
    assert msg.settled == ["ack"]
    assert [h.memo["id"] for h in seen] == [memo["id"]]
    assert seen[0].num_delivered == 2


async def test_expired_payload_is_handed_over_and_acked_never_retried():
    memo = memo_fixture()
    seen: list[str] = []

    async def handler(h: Any) -> None:
        seen.append(h.status)

    msg = msg_for(memo)
    assert await sc.process(msg, FakeKv(), handler, now_ms=memo["expires_at_ms"] + 1) == "handled"
    assert seen == ["expired"]
    assert msg.settled == ["ack"]


@pytest.mark.parametrize(
    "memo",
    [
        {**memo_fixture(), "schema": "seesaw.memo/2"},
        json.loads((FIXTURES / "forward-compat" / "memo-unknown-event-type.json").read_text()),
    ],
    ids=["other-major", "unknown-event-type"],
)
async def test_memo_we_do_not_handle_is_acked_and_skipped(memo: dict[str, Any]):
    kv = FakeKv()

    async def handler(h: Any) -> None:
        raise AssertionError("not for us")

    msg = msg_for(memo)
    assert await sc.process(msg, kv, handler) == "skipped"
    assert msg.settled == ["ack"]
    assert kv.gets == []


async def test_future_label_is_handled_as_other():
    memo = json.loads(
        (FIXTURES / "forward-compat" / "memo-extra-field-future-label.json").read_text()
    )
    labels: list[str] = []

    async def handler(h: Any) -> None:
        labels.append(h.label)

    assert await sc.process(msg_for(memo), FakeKv(), handler, now_ms=0) == "handled"
    assert labels == ["other"]


@pytest.mark.parametrize(
    "data", [b"not json", b"[1, 2]", b'"a string"', b"\xff\xfe"], ids=["text", "list", "str", "bin"]
)
async def test_poison_message_is_terminated_not_retried(data: bytes):
    async def handler(h: Any) -> None:
        raise AssertionError("never called")

    msg = FakeMsg(data)
    assert await sc.process(msg, FakeKv(), handler) == "poison"
    assert msg.settled == ["term"]


async def test_handled_memo_with_a_malformed_payload_ref_is_poison():
    memo = {**memo_fixture(), "payload_ref": "no-slash"}

    async def handler(h: Any) -> None:
        raise AssertionError("never called")

    msg = msg_for(memo)
    assert await sc.process(msg, FakeKv(), handler) == "poison"
    assert msg.settled == ["term"]


@pytest.mark.parametrize("value", [True, False, "1796376400000", 1.5, None])
async def test_memo_with_a_non_integer_expiry_is_poison(value: Any):
    """``bool`` is an ``int`` in Python; ``true`` must not read as 1 ms after the epoch."""
    memo = {**memo_fixture(), "expires_at_ms": value}

    async def handler(h: Any) -> None:
        raise AssertionError("never called")

    msg = msg_for(memo)
    assert await sc.process(msg, FakeKv(), handler) == "poison"
    assert msg.settled == ["term"]


async def test_handler_can_extend_the_ack_deadline_with_progress():
    """Long work (LLM prep) calls ``h.progress()``, which is the delivery's ``in_progress``."""
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})
    msg = msg_for(memo)

    async def handler(h: Any) -> None:
        await h.progress()
        await h.progress()

    assert await sc.process(msg, kv, handler) == "handled"
    assert msg.settled == ["in_progress", "in_progress", "ack"]


async def test_hydrate_without_a_delivery_has_a_harmless_progress():
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})
    h = await sc.hydrate(kv, memo, now_ms=0)
    await h.progress()


@dataclass
class FakeSub:
    batches: list[list[FakeMsg]]
    stop: Any
    sizes: list[int] = field(default_factory=list)

    async def fetch(self, batch: int, timeout: float) -> list[FakeMsg]:
        self.sizes.append(batch)
        if not self.batches:
            self.stop.set()
            raise TimeoutError
        return self.batches.pop(0)


async def test_run_keeps_the_waiting_memos_of_a_batch_alive():
    """``ack_wait`` starts for a whole batch when the fetch returns. Before each memo is
    handled, every memo still waiting in the batch gets ``in_progress``, so a slow handler
    never lets the ones behind it time out and be redelivered."""
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})
    msgs = [msg_for(memo) for _ in range(3)]
    trace: list[tuple[int, list[str]]] = []

    async def handler(h: Any) -> None:
        trace.append((len(trace), [list(m.settled) for m in msgs]))

    stop = asyncio.Event()
    sub = FakeSub([msgs], stop)
    memos = sc.Memos(nc=None, js=None, sub=sub, kv=kv)
    outcomes = await sc.run(memos, handler, stop=stop, batch=3)

    assert outcomes == {"handled": 3}
    # when handler k starts, memos k.. have each been refreshed once per earlier step + this one
    assert [t[1] for t in trace] == [
        [["in_progress"], ["in_progress"], ["in_progress"]],
        [["in_progress", "ack"], ["in_progress", "in_progress"], ["in_progress", "in_progress"]],
        [
            ["in_progress", "ack"],
            ["in_progress", "in_progress", "ack"],
            ["in_progress", "in_progress", "in_progress"],
        ],
    ]


async def test_run_fetches_small_batches_by_default():
    stop = asyncio.Event()
    sub = FakeSub([], stop)
    await sc.run(sc.Memos(nc=None, js=None, sub=sub, kv=FakeKv()), None, stop=stop)
    assert sub.sizes == [sc.DEFAULT_BATCH]
    assert sc.DEFAULT_BATCH <= 4


async def test_handler_failure_naks_with_a_delay_for_redelivery():
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})

    async def handler(h: Any) -> None:
        raise RuntimeError("downstream busy")

    msg = msg_for(memo)
    assert await sc.process(msg, kv, handler) == "retry"
    assert msg.settled == [f"nak:{sc.RETRY_DELAY_S:g}"]


async def test_kv_transport_failure_naks_for_redelivery():
    memo = memo_fixture()

    class BrokenKv:
        async def get(self, key: str) -> Entry:
            raise TimeoutError

    async def handler(h: Any) -> None:
        raise AssertionError("never called")

    msg = msg_for(memo)
    assert await sc.process(msg, BrokenKv(), handler) == "retry"
    assert msg.settled == [f"nak:{sc.RETRY_DELAY_S:g}"]


async def test_last_delivery_that_fails_is_terminated_and_reported():
    """After ``max_deliver`` the server stops redelivering anyway; ``term`` says so explicitly
    and the outcome tells the caller the memo is lost."""
    memo, payload = memo_fixture(), payload_fixture()
    kv = FakeKv({memo["id"]: json.dumps(payload).encode()})

    async def handler(h: Any) -> None:
        raise RuntimeError("still broken")

    msg = msg_for(memo, num_delivered=sc.MAX_DELIVER)
    assert await sc.process(msg, kv, handler) == "gave_up"
    assert msg.settled == ["term"]


def test_readme_describes_the_schaumbett_service_as_declared():
    """The service section is Schaumbett's and ypka's hand-off copy of ``SCHAUMBETT_SERVICE``."""
    text = README.read_text()
    section = text.split("## Schaumbett's service", 1)[1].split("\n## ", 1)[0]
    svc = SCHAUMBETT_SERVICE
    for fact in (
        f"`{svc.subject}`",
        f"`{svc.responder.name}` may subscribe",
        "`allow_responses: true`",
        f"account `{svc.responder.account}` exports the service to "
        + ", ".join(f"`{r.account}`" for r in svc.requesters),
        "`share: true`",
        *(f"`{r.name}` may publish `{svc.subject}`" for r in svc.requesters),
        *(f"The user it names is\n`{r.name}`" for r in svc.requesters),
    ):
        assert fact in section, fact


def test_readme_promises_memo_majors_share_the_stream():
    """Schaumbett FR-005a: a new major must reach the existing durables to be noticed."""
    text = README.read_text()
    section = text.split("## Versioning", 1)[1].split("\n## ", 1)[0]
    assert f"`seesaw.memo.v2.>` is added to `{TOPOLOGY.memos.name}`" in section
    assert MEMO_SUBJECTS == "seesaw.memo.v1.>"
    for spec in (TOPOLOGY.ypka, TOPOLOGY.schaumbett):
        assert spec.stream == TOPOLOGY.memos.name
