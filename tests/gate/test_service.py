"""GateService against in-memory ports: flow order, idempotency, failure and hold/release paths."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from gate_fakes import (
    Boom,
    FakeClock,
    FakeCrops,
    FakePublisher,
    FakeScrubber,
    FakeStore,
    Journal,
    ScriptedModel,
    assert_ordered,
    classification,
    delivery,
    fixture,
)

from seesaw.contracts.models import Classification, Crop
from seesaw.gate.ports import Drop, Hold, Publish, Release
from seesaw.gate.service import MAX_DELIVER, NAK_DELAY_S, GateService


class Rig:
    def __init__(self, *answers: Any, **scrubber: Any) -> None:
        self.journal = Journal()
        self.clock = FakeClock(now=1796290000333)
        self.model = ScriptedModel(list(answers) or [Publish(classification())], clock=self.clock)
        self.store = FakeStore(self.journal)
        self.publisher = FakePublisher(self.journal)
        self.scrubber = FakeScrubber(**scrubber)
        self.crops = FakeCrops()
        self.gate = GateService(
            model=self.model,
            store=self.store,
            publisher=self.publisher,
            scrubber=self.scrubber,
            crops=self.crops,
            clock=self.clock,
        )

    def ops(self, key: str) -> list[str]:
        return self.journal.ops(key)

    def payload(self, key: str) -> dict[str, Any]:
        return json.loads(self.store.data[key])


def raw(scenario: str = "typical", **changes: Any) -> dict[str, Any]:
    doc = fixture(scenario, "raw")
    for path, value in changes.items():
        target = doc
        *parents, leaf = path.split("__")
        for p in parents:
            target = target[p]
        target[leaf] = value
    return doc


# --- the happy path is the fixture pack ---------------------------------------------


async def test_publish_produces_the_fixture_payload_and_memo():
    want = fixture("typical", "payload")
    rig = Rig(Publish(Classification.model_validate(want["classification"])))
    await rig.gate.handle(delivery(rig.journal, raw(), seq=want["lineage"]["raw_seq"]))

    key = want["id"]
    assert rig.ops(key) == ["kv", "memo", "ack"]
    assert rig.payload(key) == want
    assert rig.publisher.memos() == [fixture("typical", "memo")]
    subject, _, msg_id = rig.publisher.sent[0]
    assert (subject, msg_id) == ("seesaw.memo.v1.content.chrome", key)
    assert rig.gate.counters["published"] == 1


async def test_drop_acks_without_storing_or_publishing():
    rig = Rig(Drop("low_info"))
    await rig.gate.handle(delivery(rig.journal, raw()))
    assert rig.journal.entries == [("ack", raw()["id"])]
    assert rig.gate.counters["drop_low_info"] == 1


# --- input the gate must refuse -------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [b"not json", b"{}", json.dumps(raw(privacy__secure_input=True)).encode()],
    ids=["not-json", "empty-object", "secure-input"],
)
async def test_poison_message_is_terminated_not_retried(data):
    rig = Rig()
    await rig.gate.handle(delivery(rig.journal, data, seq=7))
    assert rig.journal.entries == [("term", "seq:7")]
    assert rig.model.calls == []
    assert rig.gate.counters["poison"] == 1


async def test_private_window_is_never_published():
    rig = Rig()
    doc = raw(window__private=True)
    await rig.gate.handle(delivery(rig.journal, doc))
    assert rig.journal.entries == [("ack", doc["id"])]
    assert rig.model.calls == []
    assert rig.gate.counters["drop_private_window"] == 1


async def test_scrub_failure_drops_and_never_publishes():
    rig = Rig(explode=True)
    await rig.gate.handle(delivery(rig.journal, raw()))
    assert rig.journal.entries == [("ack", raw()["id"])]
    assert rig.model.calls == []
    assert rig.gate.counters["scrub_failure"] == 1


async def test_rescrub_redacts_every_text_field_and_merges_redactions():
    secret = "ghp_" + "a" * 36
    doc = raw("redacted")
    doc["text"]["value"] += f" {secret}"
    doc["window"]["title"] = f"token {secret}"
    doc["window"]["url"] = f"https://example.com/{secret}"
    rig = Rig(secret=secret)
    await rig.gate.handle(delivery(rig.journal, doc))

    stored = rig.store.data[doc["id"]].decode()
    assert secret not in stored
    assert secret not in rig.publisher.sent[0][1].decode()
    redactions = {r["rule"]: r["count"] for r in json.loads(stored)["privacy"]["redactions"]}
    assert redactions == {"github-pat": 1, "test-rule": 3}
    assert rig.model.calls == [doc["id"]]


async def test_the_model_sees_the_rescrubbed_event():
    planted = "hunter2-planted-value"
    seen: list[str] = []

    def spy(event):
        seen.append(event.text.value)
        return Publish(classification())

    rig = Rig(spy, secret=planted)
    doc = raw()
    doc["text"]["value"] = f"password {planted}"
    await rig.gate.handle(delivery(rig.journal, doc))
    assert seen == ["password [REDACTED:test-rule]"]


def _text_seen(planted: str, value: str):
    """The text the model is handed after the gate's re-scrub."""
    seen = []

    def spy(event):
        seen.append(event.text)
        return Publish(classification())

    doc = raw()
    doc["text"]["value"] = value
    doc["text"]["chars"] = len(value)
    return seen, spy, doc


async def test_rescrub_keeps_text_chars_in_step_with_the_value():
    """External review 2026-12-07: ``text.chars`` kept capture's count after the gate's
    redaction changed the value's length, so the event the model sees disagreed with itself."""
    planted = "hunter2-planted-value"
    seen, spy, doc = _text_seen(planted, f"password {planted} and more")
    rig = Rig(spy, secret=planted)
    await rig.gate.handle(delivery(rig.journal, doc))
    [text] = seen
    assert planted not in text.value
    assert text.chars == len(text.value)


async def test_rescrub_trim_keeps_text_chars_in_step_with_the_value():
    from seesaw.gate.service import TEXT_LIMIT

    token = "tok-" + "x" * 6  # 10 chars; the marker is 20
    seen, spy, doc = _text_seen(token, "a" * (TEXT_LIMIT - 12) + " " + token)
    rig = Rig(spy, secret=token)
    await rig.gate.handle(delivery(rig.journal, doc))
    [text] = seen
    assert text.truncated is True
    assert len(text.value) == TEXT_LIMIT
    assert text.chars == TEXT_LIMIT


@pytest.mark.parametrize(("field", "limit"), [("title", 1024), ("document", 1024), ("url", 2048)])
async def test_redaction_marker_overflowing_a_window_field_is_clamped_not_dropped(field, limit):
    token = "tok-" + "x" * 6  # 10 chars; the marker "[REDACTED:test-rule]" is 20
    doc = raw()
    doc["window"][field] = "a" * (limit - 12) + " " + token
    rig = Rig(secret=token)
    await rig.gate.handle(delivery(rig.journal, doc))
    assert rig.gate.counters["scrub_failure"] == 0
    stored = rig.payload(doc["id"])["window"][field]
    assert len(stored) == limit
    assert token not in stored
    assert rig.ops(doc["id"]) == ["kv", "memo", "ack"]


# --- idempotency and failure paths ---------------------------------------------------


async def test_crash_between_kv_put_and_memo_publish_republishes_from_the_stored_payload():
    """Redelivery must not consult the model again: a stateful model would dedupe the event
    against itself and drop it, leaving a payload with no memo."""
    rig = Rig(Publish(classification("web_page", 0.9)), Drop("duplicate"))
    rig.publisher.failures = 1
    doc = raw()

    await rig.gate.handle(delivery(rig.journal, doc, delivered=1))
    assert rig.ops(doc["id"]) == ["kv", f"nak:{NAK_DELAY_S:g}"]

    await rig.gate.handle(delivery(rig.journal, doc, delivered=2))
    assert rig.ops(doc["id"]) == ["kv", f"nak:{NAK_DELAY_S:g}", "memo", "ack"]
    assert rig.model.calls == [doc["id"]]  # decided once, across both deliveries
    memo = rig.publisher.memos()[0]
    assert memo["classification"] == "web_page"
    assert memo["related_id"] == rig.payload(doc["id"])["lineage"]["related_id"]
    assert rig.gate.counters["republished"] == 1


async def test_duplicate_delivery_after_success_republishes_with_the_same_msg_id():
    rig = Rig()
    doc = raw()
    await rig.gate.handle(delivery(rig.journal, doc))
    await rig.gate.handle(delivery(rig.journal, doc, delivered=2))
    assert rig.ops(doc["id"]) == ["kv", "memo", "ack", "memo", "ack"]
    first, second = rig.publisher.sent
    assert first[2] == second[2] == doc["id"]  # JetStream dedupes on Nats-Msg-Id
    assert json.loads(first[1])["payload_bytes"] == json.loads(second[1])["payload_bytes"]
    assert rig.model.calls == [doc["id"]]


async def test_payload_stored_by_a_racing_writer_wins():
    """get() saw nothing, but create() finds the key: the memo follows the stored payload."""
    doc = raw()
    other = Rig(Publish(classification("prose", 0.6)))
    await other.gate.handle(delivery(other.journal, doc))
    theirs = other.store.data[doc["id"]]

    rig = Rig(Publish(classification("web_page", 0.9)))
    real_create = rig.store.create

    async def racing_create(key, value):
        rig.store.data[key] = theirs  # the other writer got there first
        return await real_create(key, value)

    rig.store.create = racing_create  # type: ignore[method-assign]
    await rig.gate.handle(delivery(rig.journal, doc))
    memo = rig.publisher.memos()[0]
    assert (memo["classification"], memo["confidence"]) == ("prose", 0.6)
    assert memo["payload_bytes"] == len(theirs)
    assert rig.ops(doc["id"]) == ["memo", "ack"]


async def test_kv_failure_naks_and_publishes_nothing():
    rig = Rig()
    rig.store.fail_create = True
    await rig.gate.handle(delivery(rig.journal, raw()))
    assert rig.journal.entries == [(f"nak:{NAK_DELAY_S:g}", raw()["id"])]
    assert rig.gate.counters["retry"] == 1


async def test_last_delivery_that_fails_is_terminated_and_counted():
    rig = Rig()
    rig.store.fail_create = True
    await rig.gate.handle(delivery(rig.journal, raw(), delivered=MAX_DELIVER))
    assert rig.journal.entries == [("term", raw()["id"])]
    assert rig.gate.counters["drop_max_deliver"] == 1


async def test_model_error_is_retried_like_any_other_failure():
    def broken(event):
        raise ValueError("bug")

    rig = Rig(broken)
    await rig.gate.handle(delivery(rig.journal, raw()))
    assert rig.journal.entries == [(f"nak:{NAK_DELAY_S:g}", raw()["id"])]


# --- hold and release (aggregation and parked visual events) -------------------------


def _aggregate_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    first = raw("aggregate", id="01M8XKMZ0000000000000000A1", ts_ms=1796290018000)
    return first, raw("aggregate")


async def test_release_publishes_one_memo_for_the_winner_then_acks_every_held_event():
    first, last = _aggregate_pair()
    rig = Rig(Hold())
    await rig.gate.handle(delivery(rig.journal, first, seq=1206))
    await rig.gate.handle(delivery(rig.journal, last, seq=1207))
    assert rig.journal.entries == []  # held: not acked, not published
    assert rig.gate.held == 2

    want = fixture("aggregate", "payload")
    rig.model.releases.append(
        Release(
            winner_id=last["id"],
            held_ids=(first["id"], last["id"]),
            aggregate_count=2,
            classification=Classification.model_validate(want["classification"]),
        )
    )
    await rig.gate.tick()

    assert [m["id"] for m in rig.publisher.memos()] == [last["id"]]
    assert rig.publisher.memos()[0]["aggregate_count"] == 2
    assert rig.payload(last["id"])["lineage"]["raw_seq"] == 1207
    memo_at = rig.journal.entries.index(("memo", last["id"]))
    assert {(op, k) for op, k in rig.journal.entries[memo_at + 1 :]} == {
        ("ack", first["id"]),
        ("ack", last["id"]),
    }
    assert first["id"] not in rig.store.data
    assert rig.gate.held == 0


async def test_release_whose_store_fails_acks_nothing_and_retries_every_held_event():
    first, last = _aggregate_pair()
    rig = Rig(Hold())
    rig.store.fail_create = True
    for i, doc in enumerate((first, last)):
        await rig.gate.handle(delivery(rig.journal, doc, seq=1206 + i))
    rig.model.releases.append(
        Release(last["id"], (first["id"], last["id"]), 2, classification("code"))
    )
    await rig.gate.tick()

    acks = [k for op, k in rig.journal.entries if op == "ack"]
    naks = [k for op, k in rig.journal.entries if op.startswith("nak")]
    assert acks == []
    assert sorted(naks) == sorted([first["id"], last["id"]])
    assert rig.gate.held == 0


async def test_release_whose_memo_publish_fails_retries_only_the_stored_winner():
    """Once the winner's payload (with aggregate_count) is stored, the non-winners are settled:
    retrying them would decide them again and publish a second memo for the same burst."""
    first, last = _aggregate_pair()
    rig = Rig(Hold())
    rig.publisher.failures = 1
    for i, doc in enumerate((first, last)):
        await rig.gate.handle(delivery(rig.journal, doc, seq=1206 + i))
    rig.model.releases.append(
        Release(last["id"], (first["id"], last["id"]), 2, classification("code"))
    )
    await rig.gate.tick()
    assert rig.ops(first["id"]) == ["ack"]
    assert rig.ops(last["id"]) == ["kv", f"nak:{NAK_DELAY_S:g}"]
    assert rig.gate.held == 0

    await rig.gate.handle(delivery(rig.journal, last, seq=1207, delivered=2))
    assert {msg_id for _, _, msg_id in rig.publisher.sent} == {last["id"]}
    assert rig.publisher.memos()[0]["aggregate_count"] == 2
    assert rig.model.calls == [first["id"], last["id"]]  # nobody was decided twice
    assert rig.ops(last["id"])[-2:] == ["memo", "ack"]


async def test_a_failing_model_tick_is_contained_and_holds_survive():
    first, _ = _aggregate_pair()
    rig = Rig(Hold())
    await rig.gate.handle(delivery(rig.journal, first))

    def broken(now_ms):
        raise Boom("bucket bookkeeping bug")

    real_tick = rig.model.tick
    rig.model.tick = broken  # type: ignore[method-assign]
    await rig.gate.tick()  # must not raise
    assert rig.gate.counters["tick_error"] == 1
    assert rig.gate.held == 1

    rig.model.tick = real_tick  # type: ignore[method-assign]
    rig.model.releases.append(Release(first["id"], (first["id"],), 1, classification("code")))
    await rig.gate.tick()
    assert rig.ops(first["id"]) == ["kv", "memo", "ack"]


async def test_redelivery_of_a_held_event_is_not_decided_again():
    first, _ = _aggregate_pair()
    rig = Rig(Hold())
    await rig.gate.handle(delivery(rig.journal, first, delivered=1))
    await rig.gate.handle(delivery(rig.journal, first, delivered=2))
    assert rig.model.calls == [first["id"]]
    assert rig.journal.entries == []
    assert rig.gate.held == 1
    assert rig.gate.counters["held_redelivered"] == 1

    rig.model.releases.append(Release(first["id"], (first["id"],), 1, classification("code")))
    await rig.gate.tick()
    assert rig.ops(first["id"]) == ["kv", "memo", "ack"]  # acked once, via the newest handle


async def test_parked_visual_event_carries_the_resolved_related_id():
    doc = raw("visual-related")
    want = fixture("visual-related", "payload")
    rig = Rig(Hold())
    rig.crops.crops[doc["crop_ref"]] = Crop.model_validate(want["crop"])
    await rig.gate.handle(delivery(rig.journal, doc, seq=want["lineage"]["raw_seq"]))
    rig.model.releases.append(
        Release(
            doc["id"],
            (doc["id"],),
            1,
            Classification.model_validate(want["classification"]),
            related_id=want["lineage"]["related_id"],
        )
    )
    rig.clock.mono += 2  # decision_ms in the fixture
    await rig.gate.tick()

    assert rig.payload(doc["id"]) | {"gate": want["gate"]} == want
    memo = rig.publisher.memos()[0]
    assert memo["related_id"] == want["lineage"]["related_id"]
    assert memo["has_crop"] is True


async def test_release_for_an_event_that_is_not_held_is_ignored():
    rig = Rig()
    rig.model.releases.append(Release("01M8XKMZ0000000000000000ZZ", (), 1, classification()))
    await rig.gate.tick()
    assert rig.journal.entries == []
    assert rig.gate.counters["release_missing"] == 1


async def test_visual_event_whose_crop_is_gone_is_dropped():
    doc = raw("visual-related")
    rig = Rig(Publish(classification("visual_only", 0.95), related_id=None))
    await rig.gate.handle(delivery(rig.journal, doc))
    assert rig.journal.entries == [("ack", doc["id"])]
    assert rig.gate.counters["drop_crop_missing"] == 1


async def test_crop_lookup_failure_is_retried():
    doc = raw("visual-related")
    rig = Rig()

    async def down(ref):
        raise Boom("object store down")

    rig.crops.describe = down  # type: ignore[method-assign]
    await rig.gate.handle(delivery(rig.journal, doc))
    assert rig.journal.entries == [(f"nak:{NAK_DELAY_S:g}", doc["id"])]


# --- settling can fail too (lost connection) -----------------------------------------


@pytest.mark.parametrize(
    ("data", "fail"),
    [
        (b"not json", "term"),
        (json.dumps(raw(window__private=True)).encode(), "ack"),
        (json.dumps(raw()).encode(), "ack"),
    ],
    ids=["poison-term", "drop-ack", "publish-ack"],
)
async def test_a_failed_settle_never_escapes_handle(data, fail):
    rig = Rig()
    d = delivery(rig.journal, data)
    d.fail = frozenset({fail})
    await rig.gate.handle(d)  # must not raise; the server redelivers an unsettled message
    assert rig.gate.counters["settle_error"] == 1
    assert not [op for op, _ in rig.journal.entries if op.startswith(("nak", "term"))]


async def test_a_failed_ack_in_one_release_does_not_strand_the_next():
    first, last = _aggregate_pair()
    rig = Rig(Hold())
    await rig.gate.handle(delivery(rig.journal, first, seq=1206, fail=frozenset({"ack"})))
    await rig.gate.handle(delivery(rig.journal, last, seq=1207))
    rig.model.releases += [
        Release(first["id"], (first["id"],), 1, classification("code")),
        Release(last["id"], (last["id"],), 1, classification("code")),
    ]
    await rig.gate.tick()
    assert rig.ops(last["id"]) == ["kv", "memo", "ack"]
    assert rig.ops(first["id"]) == ["kv", "memo"]  # its ack failed; redelivery republishes
    assert rig.gate.held == 0
    assert rig.gate.counters["settle_error"] == 1


async def test_a_failed_nak_after_a_failed_release_is_contained():
    first, last = _aggregate_pair()
    rig = Rig(Hold())
    rig.store.fail_create = True
    await rig.gate.handle(delivery(rig.journal, first, seq=1206, fail=frozenset({"nak"})))
    await rig.gate.handle(delivery(rig.journal, last, seq=1207))
    rig.model.releases.append(
        Release(last["id"], (first["id"], last["id"]), 2, classification("code"))
    )
    await rig.gate.tick()
    assert rig.ops(last["id"]) == [f"nak:{NAK_DELAY_S:g}"]
    assert rig.gate.held == 0
    assert rig.gate.counters["settle_error"] == 1


# --- invariants over a mixed run -------------------------------------------------------


async def test_ordering_invariant_over_a_mixed_run(caplog):
    caplog.set_level(logging.DEBUG)
    planted = "planted-value-in-text"
    scenarios = ["typical", "truncated", "redacted", "aggregate", "degraded-text"]
    rig = Rig(Publish(classification()), Drop("low_info"), secret=planted)
    rig.publisher.failures = 2
    for seq, name in enumerate(scenarios, start=1):
        doc = raw(name)
        if doc["text"]:
            doc["text"]["value"] += f" {planted}"
        for attempt in (1, 2, 3):
            await rig.gate.handle(delivery(rig.journal, doc, seq=seq, delivered=attempt))
    assert_ordered(rig.journal)
    assert rig.publisher.sent
    for record in caplog.records:
        text = record.getMessage() + json.dumps(getattr(record, "fields", {}))
        assert planted not in text
        assert "FAIL src/auth" not in text  # captured text never reaches the logs
