"""Structured logging with events declared once, in the spirit of .NET LoggerMessage.

Declare each event at module level with a stable numeric id and a template, then call it:

    RAW_RECEIVED = EVENTS.define(1001, "raw_received", logging.INFO, "raw event {raw_id} received")
    RAW_RECEIVED(logger, raw_id=event.id)

Every record carries ``event_id``, ``event`` and ``fields``; ``JsonFormatter`` renders them
as one JSON object per line.

Fields are metadata only (ids, counts, reasons, bundle ids), never captured text (NFR-S4).
Each value must be ``None``, ``bool``, ``int``, ``float`` or a ``str`` of at most
``MAX_FIELD_STR`` characters; anything else raises ``TypeError`` at the call site, whatever
the level, so a wrong call fails in tests rather than leaking text or crashing later.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import math
import string
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_RESERVED = frozenset({"ts_ms", "level", "logger", "message", "event_id", "event"})

MAX_FIELD_STR = 128
"""Longest string a field may carry; enough for ids and bundle ids, too short for text."""

_SCALARS = (bool, int, float, str, type(None))


def _check_value(event: str, key: str, value: Any) -> None:
    if not isinstance(value, _SCALARS):
        raise TypeError(f"{event}: field {key} must be a scalar, got {type(value).__name__}")
    if isinstance(value, str) and len(value) > MAX_FIELD_STR:
        raise TypeError(f"{event}: field {key} longer than {MAX_FIELD_STR} chars")
    if isinstance(value, float) and not math.isfinite(value):
        raise TypeError(f"{event}: field {key} must be a finite float")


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
        missing = self.field_names - fields.keys()
        if missing:
            raise TypeError(f"{self.name}: missing field(s) {sorted(missing)}")
        for key, value in fields.items():
            _check_value(self.name, key, value)
        if not logger.isEnabledFor(self.level):
            return
        message = self.template.format_map(fields)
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
        parsed = [f for _, f, _, _ in string.Formatter().parse(template) if f is not None]
        bad = [f for f in parsed if not f.isidentifier()]
        if bad:
            raise ValueError(f"{name}: template {template!r} needs named fields only, got {bad}")
        field_names = frozenset(parsed)
        clash = field_names & _RESERVED
        if clash:
            raise ValueError(f"{name}: template uses reserved field(s) {sorted(clash)}")
        event = LogEvent(event_id, name, level, template, field_names)
        self._by_id[event_id] = event
        self._by_name[name] = event
        return event


EVENTS = EventRegistry()
"""The process-wide registry used by SeeSaw modules."""


LOG_FILE_ENV = "SEESAW_LOG_FILE"
LOG_MAX_BYTES_ENV = "SEESAW_LOG_MAX_BYTES"
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 4
"""At most 5 x 10 MiB per process: launchd's StandardErrorPath is never rotated, and
newsyslog renaming a file launchd holds open would not stop the writes (K9b)."""
_MAX_BYTES_CAP = 1024 * 1024 * 1024


LOG_LEVEL_ENV = "SEESAW_LOG_LEVEL"
LEVELS: Mapping[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}
"""The levels the owner can pick. No ``critical``: it would hide the errors too."""


def parse_level(value: object, source: str) -> int:
    """A level name from ``LEVELS``, any case, surrounding blanks ignored. A bad value raises
    ``ValueError`` naming ``source`` and the choices, never the value."""
    name = value.strip().casefold() if isinstance(value, str) else None
    if name not in LEVELS:
        raise ValueError(f"{source} must be one of {', '.join(LEVELS)}")
    return LEVELS[name]


def resolve_level(arg: str | None, env: Mapping[str, str], file_value: str | None) -> int:
    """The level for ``seesaw gate`` / ``seesaw capture``: ``--log-level``, then
    ``SEESAW_LOG_LEVEL`` (empty counts as unset), then the config file's ``[log] level``,
    then INFO. Only the winning layer is checked; a bad one raises ``ValueError``."""
    if arg is not None:
        return parse_level(arg, "--log-level")
    if env.get(LOG_LEVEL_ENV, ""):
        return parse_level(env[LOG_LEVEL_ENV], LOG_LEVEL_ENV)
    if file_value is not None:
        return parse_level(file_value, "log.level")
    return logging.INFO


def output_handler(env: Mapping[str, str]) -> logging.Handler:
    """Where ``seesaw gate`` and ``seesaw capture`` write their JSON lines: a size-rotated
    file when ``SEESAW_LOG_FILE`` is an absolute path (the LaunchAgents set it), else
    stderr. ``SEESAW_LOG_MAX_BYTES`` tunes the bound; a bad value means the default."""
    path = env.get(LOG_FILE_ENV, "")
    handler: logging.Handler
    if path.startswith("/"):
        try:
            max_bytes = int(env.get(LOG_MAX_BYTES_ENV, LOG_MAX_BYTES))
        except ValueError:
            max_bytes = LOG_MAX_BYTES
        if not 0 < max_bytes <= _MAX_BYTES_CAP:
            max_bytes = LOG_MAX_BYTES
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=LOG_BACKUPS, encoding="utf-8"
        )
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    return handler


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
        # No default=str: a non-JSON value must fail loudly, not be stringified.
        return json.dumps(doc, separators=(",", ":"), allow_nan=False)
