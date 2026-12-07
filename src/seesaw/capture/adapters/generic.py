"""The generic adapter (FR-006): the fallback for every bundle id without its own adapter.

Title and ``AXDocument`` come from the focused window. Text comes from the focused element,
cascading ``AXSelectedText`` -> ``AXValue`` -> ``AXText``; a blank or non-string value falls
through. If the app reports no focused element (Electron apps often don't), a bounded walk
below the window looks for the node with ``AXFocused`` set. The first timeout anywhere stops
all further AX calls for the extraction. Secure fields are never read.
"""

from __future__ import annotations

from seesaw.capture.adapters.base import (
    Probe,
    WalkLimits,
    clip_text,
    health_of,
    is_secure,
    resolve_focus,
)
from seesaw.capture.ports import AxNode, AxReader, Extraction
from seesaw.contracts.models import TextSource

TEXT_CASCADE: tuple[tuple[str, TextSource], ...] = (
    ("AXSelectedText", "selected_text"),
    ("AXValue", "focused_value"),
    ("AXText", "focused_value"),
)


class GenericAdapter:
    adapter_id = "generic"
    version = "1.0.0"

    def __init__(self, limits: WalkLimits | None = None) -> None:
        self.limits = limits or WalkLimits()

    def prepare(self, reader: AxReader, pid: int) -> None:
        """Nothing to wake for the generic case; makes no reader calls."""

    def extract(self, reader: AxReader, pid: int) -> Extraction:
        """The first ``TIMED_OUT`` anywhere ends the extraction's AX calls: the app is not
        answering and each further read could cost another messaging timeout (fail fast)."""
        probe = Probe()
        focus = resolve_focus(reader, pid, self.limits, probe)
        text: str | None = None
        source: TextSource = "none"
        truncated = False
        if not probe.timed_out:
            text, source, truncated = self._text(focus.element, probe)
        health = health_of(
            text=text is not None, meta=bool(focus.title or focus.document), probe=probe
        )
        return Extraction(
            title=focus.title,
            document=focus.document,
            url=None,
            text=text,
            text_source=source,
            truncated=truncated,
            health=health,
            reasons=probe.reasons,
            nodes_visited=probe.nodes_visited,
        )

    def _text(self, node: AxNode | None, probe: Probe) -> tuple[str | None, TextSource, bool]:
        if node is None:
            return None, "none", False
        if is_secure(node):
            probe.note("secure_field")
            return None, "none", False
        for name, source in TEXT_CASCADE:
            value = probe.text(node, name)
            if probe.timed_out:
                break  # no fall-through to the next attribute of a hung app
            if value is None:
                continue
            clipped, truncated = clip_text(value, self.limits.max_text_chars, probe)
            if clipped is None:
                return None, "none", False
            return clipped, source, truncated
        return None, "none", False
