"""SeeSaw v1 contracts: raw event (capture -> gate), payload (KV) and memo (consumers).

DESIGN 7. The strict producer schemas shipped here are the source of truth; the open
consumer schemas and golden fixtures published in the repo's ``contracts/`` directory are
the pack for ypka.
"""

from __future__ import annotations

import json
from functools import cache

# False positive: needs Python 3.7+, and SeeSaw requires 3.13.
# nosemgrep: python.lang.compatibility.python37.python37-compatibility-importlib2
from importlib.resources import files
from typing import Any, Literal

from seesaw.contracts.derive import derive_consumer_schema
from seesaw.contracts.models import Memo, Payload, RawEvent

ContractName = Literal["raw-event", "payload", "memo"]

__all__ = [
    "ContractName",
    "Memo",
    "Payload",
    "RawEvent",
    "derive_consumer_schema",
    "producer_schema",
]


@cache
def _producer_text(name: str) -> str:
    return (files("seesaw.contracts") / "schemas" / f"{name}.v1.producer.json").read_text(
        encoding="utf-8"
    )


def producer_schema(name: ContractName) -> dict[str, Any]:
    """A fresh copy of the strict producer schema for ``name``."""
    return json.loads(_producer_text(name))
