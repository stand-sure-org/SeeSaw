"""The second opinion's log: one JSON line per answer asked for (julia-eval DESIGN 9.4).

``<dir>/YYYY-MM-DD.jsonl`` (UTC date of writing; dir 700, files 600), kept ``KEEP_DAYS`` days.
A line holds ids, labels and numbers, **never captured text**: no title, URL, document or text.

An event decided again (a failed store, or held events handed back when the gate stops) is asked
again, often by another process, so the log may hold several lines for it. ``read`` returns one.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from seesaw.gate.second import Asked
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

PRUNE_FAILED = EVENTS.define(
    3028,
    "gate_second_opinion_prune_failed",
    logging.WARNING,
    "old second-opinion logs could not be deleted ({error})",
)

KEEP_DAYS = 30
"""DECISION Q12."""
_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl", re.ASCII)


class OpinionLog:
    """Appends lines and deletes old files. ``write`` is for one thread at a time."""

    def __init__(
        self, directory: Path, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._dir = directory
        self._now = now
        self._pruned: date | None = None

    def write(self, asked: Asked) -> None:
        """Append one line; raises ``OSError`` if it cannot. The first one of each day prunes,
        since a gate can run for longer than ``KEEP_DAYS``."""
        now = self._now()
        data = (json.dumps(_line(asked, now), ensure_ascii=False) + "\n").encode()
        self._dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._dir.mkdir(mode=0o700, exist_ok=True)
        if stat.S_IMODE(self._dir.stat().st_mode) != 0o700:
            self._dir.chmod(0o700)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(self._dir / f"{now.date().isoformat()}.jsonl", flags, 0o600)
        try:
            os.fchmod(fd, 0o600)  # whatever the umask
            if os.write(fd, data) != len(data):
                raise OSError("short write")
        finally:
            os.close(fd)
        if self._pruned != now.date():
            self.prune()

    def prune(self) -> int:
        """Delete daily files older than ``KEEP_DAYS``, by the date in the name; how many. Other
        files are left alone. Never raises: a failure is logged, and does not keep the rest."""
        today = self._now().date()
        self._pruned = today
        deleted = 0
        failed: OSError | None = None
        try:
            files = _files(self._dir)
        except OSError as exc:
            files, failed = [], exc
        for path, day in files:
            if day < today - timedelta(days=KEEP_DAYS):
                try:
                    path.unlink(missing_ok=True)
                    deleted += 1
                except OSError as exc:
                    failed = exc
        if failed is not None:
            PRUNE_FAILED(log, error=type(failed).__name__)
        return deleted


def read(directory: Path) -> list[dict[str, Any]]:
    """One line per raw id, oldest event first: its last line with a model label, else its last.
    Lines that do not parse are skipped (the writer can be cut off at exit)."""
    best: dict[str, dict[str, Any]] = {}
    for path, _ in _files(directory):
        for raw in path.read_bytes().splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict) or not isinstance(line.get("raw_id"), str):
                continue
            kept = best.get(line["raw_id"])
            if kept is None or line.get("model_label") or not kept.get("model_label"):
                best[line["raw_id"]] = line
    return [best[raw_id] for raw_id in sorted(best)]  # ULIDs sort by time


def _files(directory: Path) -> list[tuple[Path, date]]:
    """The daily files, oldest first; none if the directory does not exist."""
    found = []
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    for name in sorted(names):
        if match := _FILE.fullmatch(name):
            try:
                found.append((directory / name, date.fromisoformat(match[1])))
            except ValueError:  # 2026-13-45
                continue
    return found


def _line(asked: Asked, now: datetime) -> dict[str, Any]:
    """Every key, always; null where there was no answer (or no error)."""
    opinion = asked.opinion
    answer = opinion.answer if opinion else None
    probabilities = (answer["probabilities"] if answer else None) or {}
    return {
        "raw_id": asked.raw_id,
        "ts_ms": int(now.timestamp() * 1000),
        "bundle_id": asked.bundle_id,
        "mode": asked.mode,
        "rules_label": asked.rules["choice"],
        "rules_confidence": round(asked.rules["confidence"], 4),
        "model_label": answer["choice"] if answer else None,
        "model_confidence": round(answer["confidence"], 4) if answer else None,
        "probabilities": {k: round(v, 4) for k, v in probabilities.items()} if answer else None,
        "model": opinion.method if opinion else None,
        "ms": round(asked.elapsed_ms, 1),
        "agree": answer["choice"] == asked.rules["choice"] if answer else None,
        "late": asked.late,
        "error": asked.error,
    }
