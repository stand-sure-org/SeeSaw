"""The Julia-shaped question interface behind the gate's ``DecisionModel`` (DESIGN 8).

``DispositionModel`` (``model.py``) owns the state: buckets, dedupe, the disposition map.
For each event it builds a ``GateState`` and asks an ``Answerer`` three typed questions,
mirroring Julia 1's API (state + questions -> answers with probabilities). The heuristic
(``heuristic.py``) answers them with rules; a later Julia-backed answerer (PLAN J1) would
render the state as text and send the same questions to ``/v1/systemone``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from seesaw.contracts.models import RawEvent

DISPOSITIONS = ("publish", "aggregate", "drop")
LABELS = (
    "error_output",
    "code",
    "terminal_output",
    "web_page",
    "prose",
    "form_or_chat",
    "visual_only",
    "other",
)


class Question(TypedDict):
    type: Literal["choice", "score", "noul"]
    instructions: str
    options: tuple[str, ...]
    """Choice ids for ``choice``; empty for ``score`` and ``noul``."""


class Answer(TypedDict):
    choice: str | None
    """The chosen option for ``choice`` questions; None for ``noul``."""
    probabilities: Mapping[str, float]
    """Per option for ``choice``; ``{"yes": p, "no": 1 - p}`` for ``noul``."""
    confidence: float


QUESTIONS: Mapping[str, Question] = {
    "disposition": {
        "type": "choice",
        "instructions": (
            "Should this desktop context event be published now, aggregated with the "
            "events that follow it in the same window, or dropped as noise or a repeat?"
        ),
        "options": DISPOSITIONS,
    },
    "label": {
        "type": "choice",
        "instructions": "What kind of content does this event show?",
        "options": LABELS,
    },
    "actionable": {
        "type": "noul",
        "instructions": "Does this event show something the user may need to act on?",
        "options": (),
    },
}


@dataclass(frozen=True, slots=True)
class GateState:
    """What the answerer sees: the (re-scrubbed) event plus the model's context about it."""

    event: RawEvent
    duplicate: bool
    """Same (bundle, title, url, text) seen within the dedupe window."""
    window_changed: bool
    """Title, document or URL differs from the previous event of the same app process."""
    text_changed: bool
    """Text differs from the previous event of the same app process."""


class Answerer(Protocol):
    @property
    def method(self) -> str:
        """Recorded as ``classification.method`` (e.g. ``heuristic-v1``)."""
        ...

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        """One answer per question key."""
        ...
