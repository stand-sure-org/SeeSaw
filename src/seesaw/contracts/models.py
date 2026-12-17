"""Strict producer models for the v1 contracts (DESIGN 7).

The JSON Schemas are the source of truth; these models mirror the strict producer flavour
(closed objects and enums) and are tested against the schemas and the golden fixtures.
Consumers should validate against the open schemas in ``contracts/`` instead.

Serialise with ``model_dump(mode="json", by_alias=True)``: the ``schema`` key is held in
``schema_`` so it does not shadow ``BaseModel.schema``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

ULID_PATTERN = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$"

Ulid = Annotated[str, StringConstraints(pattern=ULID_PATTERN)]
TsMs = Annotated[int, Field(ge=0)]
Probability = Annotated[float, Field(ge=0, le=1)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Short = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Scrubber = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Title = Annotated[str, StringConstraints(max_length=1024)]
Url = Annotated[str, StringConstraints(max_length=2048)]
Text = Annotated[str, StringConstraints(max_length=16384)]
Version = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z.+-]+$", max_length=64)]
CropRef = Annotated[
    str, StringConstraints(pattern=r"^obj://SEESAW_CROPS/[0-7][0-9A-HJKMNP-TV-Z]{25}\.jpg$")
]

EventType = Literal["focus", "selection", "content", "visual"]
TextSource = Literal["selected_text", "focused_value", "terminal_tail", "web_excerpt", "none"]
AxHealth = Literal["ok", "partial", "degraded", "empty", "timeout"]
Label = Literal[
    "error_output",
    "code",
    "terminal_output",
    "web_page",
    "prose",
    "form_or_chat",
    "visual_only",
    "other",
]


def _not_null(value: object) -> object:
    if value is None:
        raise ValueError("absent, never null")
    return value


ABSENT_NOT_NULL = BeforeValidator(_not_null)
"""For an optional field that is left out rather than sent as null (None only as the default)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, populate_by_name=True)


def _related_only_on_visual(event_type: str, related_id: str | None) -> None:
    if related_id is not None and event_type != "visual":
        raise ValueError("related_id is non-null only on visual events (DESIGN 8)")


class Redaction(_Strict):
    rule: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    count: Annotated[int, Field(ge=1)]


# --- seesaw.raw/1 -------------------------------------------------------------------


class RawApp(_Strict):
    bundle_id: Name
    name: Name
    pid: Annotated[int, Field(ge=1)]


class RawWindow(_Strict):
    title: Title | None
    document: Title | None
    url: Url | None
    private: bool


class Adapter(_Strict):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]+$", max_length=64)]
    version: Version


class RawText(_Strict):
    value: Text
    source: TextSource
    truncated: bool
    chars: Annotated[int, Field(ge=0)]


class Ax(_Strict):
    health: AxHealth
    reasons: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=64)]],
        Field(max_length=16),
    ]
    elapsed_ms: Annotated[int, Field(ge=0)]
    nodes_visited: Annotated[int, Field(ge=0)]


class RawPrivacy(_Strict):
    # DESIGN 5 strict secure-input policy: such frames are dropped, never published.
    secure_input: Literal[False]
    redactions: list[Redaction]
    scrubber: Scrubber


class Capture(_Strict):
    version: Version
    debounced_from: Annotated[int, Field(ge=1)]


class RawEvent(_Strict):
    schema_: Literal["seesaw.raw/1"] = Field(alias="schema")
    id: Ulid
    ts_ms: TsMs
    event_type: EventType
    app: RawApp
    window: RawWindow
    adapter: Adapter
    text: RawText | None
    ax: Ax
    crop_ref: CropRef | None
    related_id: Ulid | None = None
    privacy: RawPrivacy
    capture: Capture

    @model_validator(mode="after")
    def _related(self) -> RawEvent:
        _related_only_on_visual(self.event_type, self.related_id)
        return self


# --- seesaw.payload/1 ---------------------------------------------------------------


class Source(_Strict):
    app: Name
    bundle_id: Name
    adapter: Annotated[
        str, StringConstraints(pattern=r"^[a-z0-9_-]+@[0-9A-Za-z.+-]+$", max_length=128)
    ]


class PayloadWindow(_Strict):
    title: Title | None
    document: Title | None
    url: Url | None


class Content(_Strict):
    text: Text
    text_source: TextSource
    truncated: bool
    word_count: Annotated[int, Field(ge=0)]


class Crop(_Strict):
    ref: CropRef
    mime: Literal["image/jpeg"]
    width: Annotated[int, Field(ge=1)]
    height: Annotated[int, Field(ge=1)]
    bytes: Annotated[int, Field(ge=1)]


class Classification(_Strict):
    label: Label
    confidence: Probability
    method: Short
    scores: dict[str, Probability]


class SecondOpinion(_Strict):
    """What a model answered where the rules were unsure (julia-eval DESIGN 9.2)."""

    label: Label
    confidence: Probability
    method: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    """The model that answered: ``<Hugging Face repo>@<commit>``."""
    scores: dict[str, Probability]
    decision_ms: Annotated[int, Field(ge=0)]


class PayloadGate(_Strict):
    decision: Literal["publish"]
    aggregate_count: Annotated[int, Field(ge=1)]
    decision_ms: Annotated[int, Field(ge=0)]


class PayloadPrivacy(_Strict):
    redactions: list[Redaction]
    scrubber: Scrubber


class Lineage(_Strict):
    raw_stream: Short
    raw_seq: Annotated[int, Field(ge=1)]
    raw_id: Ulid
    related_id: Ulid | None


class Payload(_Strict):
    schema_: Literal["seesaw.payload/1"] = Field(alias="schema")
    id: Ulid
    ts_ms: TsMs
    event_type: EventType
    source: Source
    window: PayloadWindow
    content: Content | None
    crop: Crop | None
    classification: Classification
    second_opinion: Annotated[SecondOpinion | None, ABSENT_NOT_NULL] = None
    gate: PayloadGate
    privacy: PayloadPrivacy
    lineage: Lineage
    expires_at_ms: TsMs

    @model_validator(mode="after")
    def _related(self) -> Payload:
        _related_only_on_visual(self.event_type, self.lineage.related_id)
        return self


# --- seesaw.memo/1 ------------------------------------------------------------------


class MemoGate(_Strict):
    method: Short
    decision: Literal["publish"]


class Memo(_Strict):
    schema_: Literal["seesaw.memo/1"] = Field(alias="schema")
    id: Ulid
    ts_ms: TsMs
    event_type: EventType
    app: Name
    bundle_id: Name
    classification: Label
    alt_classification: Annotated[Label | None, ABSENT_NOT_NULL] = None
    confidence: Probability
    preview: Annotated[str, StringConstraints(max_length=160)] | None
    aggregate_count: Annotated[int, Field(ge=1)]
    has_crop: bool
    related_id: Ulid | None = None
    payload_ref: Annotated[
        str, StringConstraints(pattern=r"^ax_contexts/[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    ]
    payload_bytes: Annotated[int, Field(ge=1, le=65536)]
    expires_at_ms: TsMs
    gate: MemoGate

    @model_validator(mode="after")
    def _related(self) -> Memo:
        _related_only_on_visual(self.event_type, self.related_id)
        return self

    @model_validator(mode="after")
    def _alt_differs(self) -> Memo:
        if self.alt_classification == self.classification:
            raise ValueError("alt_classification is present only when it differs")
        return self
