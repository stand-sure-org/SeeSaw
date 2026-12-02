"""Structured logging with events declared once, in the spirit of .NET LoggerMessage.

Declare each event at module level with a stable numeric id and a template, then call it:

    RAW_RECEIVED = EVENTS.define(1001, "raw_received", logging.INFO, "raw event {raw_id} received")
    RAW_RECEIVED(logger, raw_id=event.id)

Every record carries ``event_id``, ``event`` and ``fields``; ``JsonFormatter`` renders them
as one JSON object per line.
"""

from __future__ import annotations

import json
import logging
import string
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_RESERVED = frozenset({"ts_ms", "level", "logger", "message", "event_id", "event"})


@dataclass(frozen=True, slots=True)
class LogEvent:
    event_id: int
    name: str
    level: int
    template: str
    field_names: frozenset[str]

    def __call__(self, logger: logging.Logger, /, **fields: Any) -> None:
        unexpected = fields.keys() - self.field_names
        if unexpected:
            raise TypeError(f"{self.name}: unexpected field(s) {sorted(unexpected)}")
        if not logger.isEnabledFor(self.level):
            return
        message = self.template.format_map(fields)  # KeyError names a missing field
        logger.log(
            self.level,
            message,
            extra={"event_id": self.event_id, "event": self.name, "fields": dict(fields)},
            stacklevel=2,
        )


class EventRegistry:
    """Holds the declared events; ids and names must be unique."""

    def __init__(self) -> None:
        self._by_id: dict[int, LogEvent] = {}
        self._by_name: dict[str, LogEvent] = {}

    def define(self, event_id: int, name: str, level: int, template: str) -> LogEvent:
        if event_id in self._by_id:
            raise ValueError(f"event id {event_id} already defined as {self._by_id[event_id].name}")
        if name in self._by_name:
            raise ValueError(f"event name {name} already defined")
        field_names = frozenset(f for _, f, _, _ in string.Formatter().parse(template) if f)
        clash = field_names & _RESERVED
        if clash:
            raise ValueError(f"{name}: template uses reserved field(s) {sorted(clash)}")
        event = LogEvent(event_id, name, level, template, field_names)
        self._by_id[event_id] = event
        self._by_name[name] = event
        return event


EVENTS = EventRegistry()
"""The process-wide registry used by SeeSaw modules."""


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts_ms, level, logger, message, event_id/event, fields."""

    def format(self, record: logging.LogRecord) -> str:
        doc: dict[str, Any] = {
            "ts_ms": int(record.created * 1000),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        event_id = getattr(record, "event_id", None)
        if event_id is not None:
            doc["event_id"] = event_id
            doc["event"] = record.event  # type: ignore[attr-defined]
        fields: Mapping[str, Any] = getattr(record, "fields", {}) or {}
        doc.update(fields)
        if record.exc_info:
            doc["exc"] = self.formatException(record.exc_info)
        return json.dumps(doc, default=str, separators=(",", ":"))
