"""C1 contract tests (DESIGN section 7, PLAN C1).

The strict producer schemas (``seesaw.contracts.producer_schema``) are the source of
truth. The open consumer schemas published in ``contracts/`` are derived from them, the
Pydantic models must agree with them, and the golden fixtures in ``contracts/fixtures``
are the contract-test pack for ypka.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from pydantic import BaseModel, ValidationError

from seesaw import contracts
from seesaw.contracts import policy

REPO = Path(__file__).resolve().parents[2]
PUBLISHED = REPO / "contracts"
FIXTURES = PUBLISHED / "fixtures"
NAMES = ("raw-event", "payload", "memo")
MODELS: dict[str, type[BaseModel]] = {
    "raw-event": contracts.RawEvent,
    "payload": contracts.Payload,
    "memo": contracts.Memo,
}
FILE_FOR = {"raw-event": "raw.json", "payload": "payload.json", "memo": "memo.json"}
SCENARIOS = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir() and p.name != "forward-compat")
FORWARD_COMPAT = sorted((FIXTURES / "forward-compat").glob("*.json"))


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _validator(schema: dict[str, Any]) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )


def _producer_ok(name: str, doc: dict[str, Any]) -> bool:
    return _validator(contracts.producer_schema(name)).is_valid(doc)


def _consumer_ok(name: str, doc: dict[str, Any]) -> bool:
    return _validator(_load(PUBLISHED / f"{name}.v1.schema.json")).is_valid(doc)


def _model_ok(name: str, doc: dict[str, Any]) -> bool:
    try:
        MODELS[name].model_validate(doc)
    except ValidationError:
        return False
    return True


def _triple(scenario: str) -> dict[str, dict[str, Any]]:
    return {name: _load(FIXTURES / scenario / FILE_FOR[name]) for name in NAMES}


# --- schemas themselves -------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_producer_schema_is_valid_draft_2020_12(name):
    jsonschema.Draft202012Validator.check_schema(contracts.producer_schema(name))


@pytest.mark.parametrize("name", NAMES)
def test_published_consumer_schema_is_valid_draft_2020_12(name):
    jsonschema.Draft202012Validator.check_schema(_load(PUBLISHED / f"{name}.v1.schema.json"))


@pytest.mark.parametrize("name", NAMES)
def test_published_consumer_schema_is_derived_from_producer(name):
    # Drift guard: regenerate with `uv run python -m seesaw.contracts contracts`.
    expected = contracts.derive_consumer_schema(contracts.producer_schema(name))
    assert _load(PUBLISHED / f"{name}.v1.schema.json") == expected


def test_derive_opens_objects_and_string_enums_only():
    producer = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "enum": ["a", "b"]},
            "scores": {"type": "object", "additionalProperties": {"type": "number"}},
            "schema": {"const": "x/1"},
        },
        "allOf": [{"x-producer-only": True, "required": ["kind"]}],
    }
    derived = contracts.derive_consumer_schema(producer)
    assert derived["additionalProperties"] is True
    assert derived["properties"]["kind"] == {
        "anyOf": [{"type": "string", "enum": ["a", "b"]}, {"type": "string"}]
    }
    assert derived["properties"]["scores"]["additionalProperties"] == {"type": "number"}
    assert derived["properties"]["schema"] == {"const": "x/1"}
    assert "allOf" not in derived
    assert producer["additionalProperties"] is False  # input untouched


# --- golden fixtures ----------------------------------------------------------------


def test_fixture_pack_has_the_plan_scenarios():
    assert set(SCENARIOS) >= {
        "typical",
        "truncated",
        "redacted",
        "crop",
        "aggregate",
        "visual-related",
        "visual-unrelated",
        "second-opinion",
    }
    assert {p.name for p in FORWARD_COMPAT} >= {
        "memo-extra-field-future-label.json",
        "memo-unknown-event-type.json",
        "memo-future-alt-label.json",
    }


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("name", NAMES)
def test_fixture_valid_for_producer_consumer_and_model(scenario, name):
    doc = _load(FIXTURES / scenario / FILE_FOR[name])
    assert _producer_ok(name, doc)
    assert _consumer_ok(name, doc)
    assert _model_ok(name, doc)


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("name", NAMES)
def test_fixture_round_trips_through_model(scenario, name):
    doc = _load(FIXTURES / scenario / FILE_FOR[name])
    model = MODELS[name].model_validate(doc)
    assert model.model_dump(mode="json", by_alias=True, exclude_unset=True) == doc


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_fixture_triple_is_coherent(scenario):
    t = _triple(scenario)
    raw, payload, memo = t["raw-event"], t["payload"], t["memo"]
    assert payload["id"] == memo["id"] == raw["id"]
    assert payload["lineage"]["raw_id"] == raw["id"]
    assert raw["event_type"] == payload["event_type"] == memo["event_type"]
    assert memo["payload_ref"] == f"ax_contexts/{payload['id']}"
    assert memo["expires_at_ms"] == payload["expires_at_ms"]
    assert memo["classification"] == payload["classification"]["label"]
    assert memo["confidence"] == payload["classification"]["confidence"]
    assert memo["aggregate_count"] == payload["gate"]["aggregate_count"]
    assert memo["has_crop"] is (payload["crop"] is not None)
    assert memo["bundle_id"] == payload["source"]["bundle_id"] == raw["app"]["bundle_id"]
    # DESIGN 7.4: memo related_id and payload lineage.related_id always agree.
    assert memo.get("related_id") == payload["lineage"]["related_id"]
    if payload["crop"] is not None:
        assert payload["crop"]["ref"] == raw["crop_ref"]


def test_visual_pairs_cover_related_id_set_and_null():
    related = _triple("visual-related")
    unrelated = _triple("visual-unrelated")
    for t in (related, unrelated):
        assert t["memo"]["event_type"] == "visual"
        assert t["memo"]["classification"] == "visual_only"
        assert t["memo"]["has_crop"] is True
    assert related["memo"]["related_id"] is not None
    assert unrelated["memo"]["related_id"] is None


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_related_id_names_a_published_memo_in_the_pack(scenario):
    # DESIGN 7.4: a non-null related_id always names a published memo, never a raw event.
    target = _triple(scenario)["memo"].get("related_id")
    if target is None:
        return
    published = {_triple(s)["memo"]["id"] for s in SCENARIOS}
    assert target in published
    assert target != _triple(scenario)["memo"]["id"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_visual_links_to_degraded_text_event_in_same_window(scenario):
    # DESIGN 8 pairs a crop with the text event of the same window; AC4.1 (a) allows a
    # crop only when that window's AX health is degraded or empty.
    crop = _triple(scenario)
    target = crop["memo"].get("related_id")
    if target is None:
        return
    (linked,) = [_triple(s) for s in SCENARIOS if _triple(s)["memo"]["id"] == target]
    assert linked["raw-event"]["event_type"] != "visual"
    assert linked["raw-event"]["app"]["bundle_id"] == crop["raw-event"]["app"]["bundle_id"]
    assert linked["raw-event"]["window"]["title"] == crop["raw-event"]["window"]["title"]
    assert linked["raw-event"]["ax"]["health"] in {"degraded", "empty"}
    assert crop["raw-event"]["related_id"] == linked["raw-event"]["id"]


# --- producer strictness: schema and model reject the same things -------------------


def _set(doc: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    out = copy.deepcopy(doc)
    *parents, leaf = path.split(".")
    node = out
    for key in parents:
        node = node[key]
    if value is _DELETE:
        del node[leaf]
    else:
        node[leaf] = value
    return out


_DELETE = object()

INVALID = [
    ("memo", "typical", "payload_ref", _DELETE),
    ("memo", "typical", "surprise", 1),
    ("memo", "typical", "id", "01JEXAMPLE0000000000000000"),  # DESIGN example: L is not Crockford
    ("memo", "typical", "id", "81M8XKMD40R45VVG034GY7T26B"),  # first char > 7 overflows 48 bits
    ("memo", "typical", "preview", "x" * 161),
    ("memo", "typical", "confidence", 1.1),
    ("memo", "typical", "confidence", -0.01),
    ("memo", "typical", "classification", "future_label"),
    ("memo", "typical", "event_type", "keystroke"),
    ("memo", "typical", "related_id", "01M8XKMD40R45VVG034GY7T26B"),  # non-visual with link
    ("memo", "typical", "payload_ref", "ax_contexts/not-a-ulid"),
    ("memo", "typical", "aggregate_count", 0),
    ("memo", "typical", "schema", "seesaw.memo/2"),
    ("memo", "typical", "gate.extra", True),
    ("payload", "typical", "lineage.related_id", "01M8XKMD40R45VVG034GY7T26B"),
    ("payload", "typical", "classification.confidence", 2),
    ("payload", "typical", "content.text_source", "ocr"),
    ("payload", "crop", "crop.ref", "obj://OTHER/01M8XKMJ08Z1HH6D85V2GGMJPE.jpg"),
    ("payload", "crop", "crop.width", 0),
    ("payload", "typical", "lineage", _DELETE),
    # The second opinion is absent, never null (julia-eval DESIGN 9.2).
    ("memo", "second-opinion", "alt_classification", None),
    ("memo", "second-opinion", "alt_classification", "brand_new"),
    ("payload", "second-opinion", "second_opinion", None),
    ("payload", "second-opinion", "second_opinion.label", "brand_new"),
    ("payload", "second-opinion", "second_opinion.label", None),
    ("payload", "second-opinion", "second_opinion.confidence", 1.1),
    ("payload", "second-opinion", "second_opinion.scores", {"prose": 1.1}),
    ("payload", "second-opinion", "second_opinion.method", "m" * 129),
    ("payload", "second-opinion", "second_opinion.method", ""),
    ("payload", "second-opinion", "second_opinion.decision_ms", -1),
    ("payload", "second-opinion", "second_opinion.decision_ms", _DELETE),
    ("payload", "second-opinion", "second_opinion.extra", 1),
    ("raw-event", "typical", "ax.health", "fine"),
    ("raw-event", "typical", "privacy.redactions", [{"rule": "github-pat", "count": 0}]),
    ("raw-event", "typical", "app.pid", 0),
    ("raw-event", "typical", "crop_ref", "file:///tmp/x.jpg"),
    ("raw-event", "typical", "related_id", "01M8XKMD40R45VVG034GY7T26B"),
    ("raw-event", "typical", "window.private", "no"),
    ("raw-event", "typical", "text.extra", 1),
    # DESIGN 5 strict secure-input policy: such frames are dropped, never published.
    ("raw-event", "typical", "privacy.secure_input", True),
    # Python's `$` also matches before a final newline; maxLength closes that gap.
    ("memo", "typical", "id", "01M8XKMD40R45VVG034GY7T26B\n"),
    ("memo", "typical", "payload_ref", "ax_contexts/01M8XKMD40R45VVG034GY7T26B\n"),
    ("payload", "crop", "crop.ref", "obj://SEESAW_CROPS/01M8XKMJZG20VPSTFN12AFJ7FY.jpg\n"),
    ("payload", "typical", "source.adapter", "browser@1.0.0\n"),
    ("raw-event", "typical", "adapter.id", "browser\n"),
    ("raw-event", "typical", "adapter.version", "1.0.0\n"),
    ("raw-event", "typical", "capture.version", "0.1.0\n"),
    # Length bounds on the variable-length patterned strings.
    ("raw-event", "typical", "adapter.id", "a" * 65),
    ("raw-event", "typical", "adapter.version", "1" * 65),
    ("raw-event", "typical", "capture.version", "1" * 65),
    ("payload", "typical", "source.adapter", "a" * 64 + "@" + "1" * 64),
]


@pytest.mark.parametrize(
    ("name", "path", "value"),
    [
        ("memo", "id", "01M8XKMD40R45VVG034GY7T26B\n"),
        ("memo", "payload_ref", "ax_contexts/01M8XKMD40R45VVG034GY7T26B\n"),
    ],
)
def test_consumer_schema_rejects_trailing_newline_ids(name, path, value):
    doc = _set(_triple("typical")[name], path, value)
    assert not _consumer_ok(name, doc)


@pytest.mark.parametrize(("name", "scenario", "path", "value"), INVALID)
def test_invalid_rejected_by_both_producer_schema_and_model(name, scenario, path, value):
    doc = _set(_load(FIXTURES / scenario / FILE_FOR[name]), path, value)
    assert not _producer_ok(name, doc)
    assert not _model_ok(name, doc)


def test_related_id_is_optional_within_v1():
    memo = _set(_triple("typical")["memo"], "related_id", _DELETE)
    assert _producer_ok("memo", memo)
    assert _consumer_ok("memo", memo)
    assert _model_ok("memo", memo)


@pytest.mark.parametrize(
    ("name", "field"), [("memo", "alt_classification"), ("payload", "second_opinion")]
)
def test_the_second_opinion_is_optional_within_v1(name, field):
    doc = _set(_triple("second-opinion")[name], field, _DELETE)
    assert _producer_ok(name, doc)
    assert _consumer_ok(name, doc)
    assert _model_ok(name, doc)


def test_the_second_label_is_on_the_memo_only_when_it_differs():
    memo = _triple("second-opinion")["memo"]
    assert not _model_ok("memo", _set(memo, "alt_classification", memo["classification"]))


def test_the_payload_schema_takes_a_future_second_label_from_consumers_view_only():
    doc = _set(_triple("second-opinion")["payload"], "second_opinion.label", "brand_new")
    assert _consumer_ok("payload", doc)
    assert not _producer_ok("payload", doc)


@pytest.mark.parametrize("name", NAMES)
def test_model_fields_match_schema_properties(name):
    def walk(model: type[BaseModel], schema: dict[str, Any], where: str) -> None:
        fields = {f.alias or n: f for n, f in model.model_fields.items()}
        assert set(fields) == set(schema["properties"]), where
        assert set(schema.get("required", [])) == {
            k for k, f in fields.items() if f.is_required()
        }, where
        for key, field in fields.items():
            sub = _object_branch(schema["properties"][key])
            nested = _model_type(field.annotation)
            if sub is not None and nested is not None:
                walk(nested, sub, f"{where}.{key}")

    schema = contracts.producer_schema(name)
    walk(MODELS[name], schema, name)


def _object_branch(schema: dict[str, Any]) -> dict[str, Any] | None:
    if "properties" in schema:
        return schema
    for branch in schema.get("anyOf", []) + schema.get("oneOf", []):
        if "properties" in branch:
            return branch
    if "$ref" in schema:
        return None
    if schema.get("type") == "array" and "properties" in schema.get("items", {}):
        return schema["items"]
    return None


def _model_type(annotation: Any) -> type[BaseModel] | None:
    import typing

    candidates = [annotation, *typing.get_args(annotation)]
    for c in candidates:
        for inner in [c, *typing.get_args(c)]:
            if isinstance(inner, type) and issubclass(inner, BaseModel):
                return inner
    return None


# --- consumer tolerance (DESIGN 7.4) ------------------------------------------------


@pytest.mark.parametrize("path", FORWARD_COMPAT, ids=lambda p: p.stem)
def test_forward_compat_memo_valid_for_consumer_only(path):
    doc = _load(path)
    assert _consumer_ok("memo", doc)
    assert not _producer_ok("memo", doc)
    assert not _model_ok("memo", doc)


def test_consumer_policy_maps_unknown_label_to_other():
    memo = _load(FIXTURES / "forward-compat" / "memo-extra-field-future-label.json")
    assert memo["classification"] == "future_label"
    assert policy.should_handle(memo)
    assert policy.label(memo) == "other"


def test_consumer_policy_skips_unknown_event_type():
    memo = _load(FIXTURES / "forward-compat" / "memo-unknown-event-type.json")
    assert not policy.should_handle(memo)


def test_consumer_policy_keeps_known_values():
    memo = _triple("truncated")["memo"]
    assert policy.should_handle(memo)
    assert policy.label(memo) == memo["classification"]


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        ("text_source", "ocr", "other"),
        ("text_source", "terminal_tail", "terminal_tail"),
        ("health", "sleepy", "other"),
        ("health", "degraded", "degraded"),
        ("classification", "error_output", "error_output"),
    ],
)
def test_consumer_policy_normalises_extensible_enums(kind, value, expected):
    assert policy.normalise(kind, value) == expected


@pytest.mark.parametrize("kind", sorted(policy.KNOWN))
@pytest.mark.parametrize("value", ["", "ocr", "future_value", "other"])
def test_consumer_policy_result_is_known_or_other_sentinel(kind, value):
    assert policy.normalise(kind, value) in policy.KNOWN[kind] | {policy.OTHER}


def test_consumer_policy_rejects_other_majors():
    memo = dict(_triple("typical")["memo"], schema="seesaw.memo/2")
    assert not policy.should_handle(memo)


def test_consumer_policy_alt_label():
    assert policy.alt_label(_triple("typical")["memo"]) is None
    assert policy.alt_label(_triple("second-opinion")["memo"]) == "form_or_chat"
    future = _load(FIXTURES / "forward-compat" / "memo-future-alt-label.json")
    assert policy.should_handle(future)
    assert policy.alt_label(future) == "other"
    assert policy.label(future) == "prose"  # the first label is untouched


def test_consumer_policy_two_unknown_labels_are_not_a_disagreement():
    memo = _triple("second-opinion")["memo"]
    unknown = {**memo, "classification": "meeting_notes", "alt_classification": "calendar"}
    assert policy.label(unknown) == "other"
    assert policy.alt_label(unknown) is None
    assert policy.alt_label({**unknown, "alt_classification": "prose"}) == "prose"
