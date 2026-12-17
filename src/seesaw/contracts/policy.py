"""Reference consumer policy for v1 memos (DESIGN 7.4), shared with ypka via the contract pack.

- A memo of another major (``schema`` other than ``seesaw.memo/1``) is not handled.
- An unknown ``event_type`` is logged and skipped by the consumer, never an error.
- Unknown values of the extensible enums (``classification``, ``text_source``, ``health``)
  are treated as ``other``. For ``classification`` that is a real label; for ``text_source``
  and ``health`` it is a consumer-side sentinel that SeeSaw never emits.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, get_args

from seesaw.contracts.models import AxHealth, EventType, Label, TextSource

MEMO_SCHEMA = "seesaw.memo/1"
OTHER: Literal["other"] = "other"
KNOWN_EVENT_TYPES = frozenset(get_args(EventType))
KNOWN: dict[str, frozenset[str]] = {
    "classification": frozenset(get_args(Label)),
    "text_source": frozenset(get_args(TextSource)),
    "health": frozenset(get_args(AxHealth)),
}


def should_handle(memo: Mapping[str, Any]) -> bool:
    """True for a v1 memo with a known event_type; skip (and log) anything else."""
    return memo.get("schema") == MEMO_SCHEMA and memo.get("event_type") in KNOWN_EVENT_TYPES


def normalise(kind: Literal["classification", "text_source", "health"], value: str) -> str:
    """Known values pass through; unknown ones become ``OTHER``."""
    return value if value in KNOWN[kind] else OTHER


def label(memo: Mapping[str, Any]) -> str:
    return normalise("classification", memo["classification"])


def alt_label(memo: Mapping[str, Any]) -> str | None:
    """The second model's label where it differs from ``label``; None when there is none.

    Neither label is marked as right: SeeSaw passes both on (julia-eval DESIGN 9.2)."""
    value = memo.get("alt_classification")
    if value is None:
        return None
    alt = normalise("classification", value)
    return None if alt == label(memo) else alt  # two unknown labels both read as ``other``
