"""Derive the open consumer schemas (published in ``contracts/``) from the strict producer ones.

DESIGN 7.4: consumers get open schemas so additive changes within a major never break them.
The derivation only relaxes:

- ``additionalProperties: false`` becomes ``true`` (schemas for map values are kept);
- every string ``enum`` becomes ``anyOf: [<the enum>, {"type": "string"}]``, so known values
  stay documented while unknown ones validate (consumers map them to ``other`` or skip);
- ``allOf`` entries marked ``x-producer-only`` are dropped;
- ``$id`` becomes the ``x-consumer-id`` URL.

Regenerate the published files with ``uv run python -m seesaw.contracts contracts``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

NAMES = ("raw-event", "payload", "memo")


def derive_consumer_schema(producer: dict[str, Any]) -> dict[str, Any]:
    schema = _open(copy.deepcopy(producer))
    consumer_id = schema.pop("x-consumer-id", None)
    if consumer_id is not None:
        schema["$id"] = consumer_id
    return schema


def _open(node: Any) -> Any:
    if isinstance(node, list):
        return [_open(item) for item in node]
    if not isinstance(node, dict):
        return node
    if node.get("type") == "string" and "enum" in node:
        known = {k: v for k, v in node.items() if k != "description"}
        opened: dict[str, Any] = {"anyOf": [known, {"type": "string"}]}
        if "description" in node:
            opened = {"description": node["description"], **opened}
        return opened
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "additionalProperties" and value is False:
            out[key] = True
        elif key == "allOf":
            kept = [
                _open(s) for s in value if not (isinstance(s, dict) and s.get("x-producer-only"))
            ]
            if kept:
                out[key] = kept
        else:
            out[key] = _open(value)
    return out


def write_published(out_dir: Path) -> list[Path]:
    from seesaw.contracts import producer_schema

    written = []
    for name in NAMES:
        path = out_dir / f"{name}.v1.schema.json"
        text = json.dumps(derive_consumer_schema(producer_schema(name)), indent=2) + "\n"
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written
