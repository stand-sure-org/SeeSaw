"""The doctor's checklist: one line per check, OK / WARN / FAIL / INFO, or JSON."""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass


class Status(enum.Enum):
    OK = "OK"
    INFO = "INFO"
    """Not checked, and nothing wrong with that (e.g. Screen Recording with crops off)."""
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: Status
    detail: str


@dataclass(frozen=True, slots=True)
class Report:
    checks: tuple[Check, ...]

    @property
    def exit_code(self) -> int:
        """1 if anything FAILed; WARN and INFO alone exit 0."""
        return 1 if any(c.status is Status.FAIL for c in self.checks) else 0

    def counts(self) -> dict[str, int]:
        return {s.value: sum(c.status is s for c in self.checks) for s in Status}

    def render_text(self) -> str:
        width = max((len(c.name) for c in self.checks), default=0)
        lines = [f"{c.status.value:<4} {c.name:<{width}}  {c.detail}" for c in self.checks]
        n = self.counts()
        verdict = "FAIL" if self.exit_code else "ok"
        lines.append(
            f"seesaw doctor: {verdict} ({n['OK']} ok, {n['WARN']} warn, {n['FAIL']} fail, "
            f"{n['INFO']} info)"
        )
        return "\n".join(lines) + "\n"

    def render_json(self) -> str:
        doc = {
            "ok": self.exit_code == 0,
            "checks": [
                {"name": c.name, "status": c.status.value, "detail": c.detail} for c in self.checks
            ],
        }
        return json.dumps(doc, indent=2) + "\n"
