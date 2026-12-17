"""Payload and memo construction: the C1 fixture pack is the golden output of the gate."""

from __future__ import annotations

import json

import pytest
from gate_fakes import FIXTURES, fixture

from seesaw.contracts.models import (
    Classification,
    Crop,
    Memo,
    Payload,
    RawEvent,
    Redaction,
    SecondOpinion,
)
from seesaw.gate.build import (
    MAX_PAYLOAD_BYTES,
    PREVIEW_CHARS,
    app_slug,
    build_payload,
    memo_from_payload,
    preview,
)

SCENARIOS = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir() and p.name != "forward-compat")


def _build_like_fixture(scenario: str, **second: object) -> bytes:
    raw = RawEvent.model_validate(fixture(scenario, "raw"))
    want = fixture(scenario, "payload")
    said = want.get("second_opinion")
    if said is not None:
        said = {**said, **second}
    return build_payload(
        raw,
        raw_seq=want["lineage"]["raw_seq"],
        classification=Classification.model_validate(want["classification"]),
        aggregate_count=want["gate"]["aggregate_count"],
        related_id=want["lineage"]["related_id"],
        crop=Crop.model_validate(want["crop"]) if want["crop"] else None,
        decision_ms=want["gate"]["decision_ms"],
        scrubber=want["privacy"]["scrubber"],
        redactions=[Redaction.model_validate(r) for r in raw.model_dump()["privacy"]["redactions"]],
        second_opinion=SecondOpinion.model_validate(said) if said else None,
    )


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_payload_matches_fixture(scenario):
    assert json.loads(_build_like_fixture(scenario)) == fixture(scenario, "payload")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_memo_matches_fixture(scenario):
    payload = _build_like_fixture(scenario)
    memo = memo_from_payload(payload, now_ms=fixture(scenario, "raw")["ts_ms"] + 333)
    want = fixture(scenario, "memo")
    assert json.loads(memo.data) == want
    assert memo.msg_id == want["id"]
    assert memo.subject == f"seesaw.memo.v1.{want['event_type']}.{app_slug(want['bundle_id'])}"
    assert want["payload_bytes"] == len(payload)


@pytest.mark.parametrize(
    ("bundle", "slug"),
    [
        ("com.google.Chrome", "chrome"),
        ("com.mitchellh.ghostty", "ghostty"),
        ("com.example.My_App+", "myapp"),
        ("com.example.___", "unknown"),
        ("single", "single"),
    ],
)
def test_app_slug(bundle, slug):
    assert app_slug(bundle) == slug


def test_preview_collapses_whitespace_and_cuts_at_a_word():
    assert preview(None) is None
    assert preview("  \n\t ") is None
    assert preview("a\n  b\tc") == "a b c"
    words = ("word " * 60).strip()
    p = preview(words)
    assert p is not None
    assert len(p) <= PREVIEW_CHARS
    assert p.endswith("word")
    assert preview("x" * 500) == "x" * PREVIEW_CHARS


def test_memo_is_built_only_from_the_payload():
    """Same payload bytes -> same memo (apart from ts_ms), whoever built the payload."""
    payload = _build_like_fixture("visual-related")
    a = json.loads(memo_from_payload(payload, now_ms=1).data)
    b = json.loads(memo_from_payload(payload, now_ms=2).data)
    assert a.pop("ts_ms") != b.pop("ts_ms")
    assert a == b
    assert a["related_id"] == json.loads(payload)["lineage"]["related_id"]


def test_an_agreeing_second_opinion_is_in_the_payload_only():
    """A memo reader sees exactly the memo there would be without a second model."""
    payload = _build_like_fixture("second-opinion", label="prose")
    assert json.loads(payload)["second_opinion"]["label"] == "prose"
    memo = json.loads(memo_from_payload(payload, now_ms=1).data)
    assert "alt_classification" not in memo


def test_a_consumer_that_ignores_the_second_label_sees_todays_memo():
    both = json.loads(memo_from_payload(_build_like_fixture("second-opinion"), now_ms=1).data)
    plain_payload = json.loads(_build_like_fixture("second-opinion"))
    del plain_payload["second_opinion"]
    plain = json.loads(memo_from_payload(json.dumps(plain_payload).encode(), now_ms=1).data)
    assert both.pop("alt_classification") == "form_or_chat"
    del both["payload_bytes"], plain["payload_bytes"]
    assert both == plain


def test_oversized_text_is_truncated_to_fit_the_payload_limit():
    raw = fixture("typical", "raw")
    raw["text"]["value"] = "\U0001f600" * 16384  # 64 KiB of 4-byte characters
    raw["text"]["chars"] = 16384
    payload = build_payload(
        RawEvent.model_validate(raw),
        raw_seq=1,
        classification=Classification(label="other", confidence=0.5, method="m", scores={}),
        aggregate_count=1,
        related_id=None,
        crop=None,
        decision_ms=0,
        scrubber="s",
        redactions=[],
    )
    assert len(payload) <= MAX_PAYLOAD_BYTES
    doc = Payload.model_validate_json(payload)
    assert doc.content is not None
    assert doc.content.truncated
    assert len(doc.content.text) > 10000  # trimmed, not emptied
    Memo.model_validate_json(memo_from_payload(payload, now_ms=0).data)
