"""The generic adapter (FR-006): the fallback for every bundle id without its own adapter.

Title and ``AXDocument`` come from the focused window. Text comes from the focused element,
cascading ``AXSelectedText`` -> ``AXValue`` -> ``AXText``; a blank or non-string value falls
through. If the app reports no focused element (Electron apps often don't), a bounded walk
below the window looks for the node with ``AXFocused`` set. If the focused element itself
timed out the app is treated as hung and not walked. Secure fields are never read.
"""

from __future__ import annotations

from seesaw.capture.adapters.base import Probe, WalkLimits, clip_text, health_of, is_secure, walk
from seesaw.capture.ports import TIMED_OUT, AxNode, AxReader, Extraction
from seesaw.contracts.models import TextSource

TEXT_CASCADE: tuple[tuple[str, TextSource], ...] = (
    ("AXSelectedText", "selected_text"),
    ("AXValue", "focused_value"),
    ("AXText", "focused_value"),
)


def _is_focused(node: AxNode, probe: Probe) -> bool:
    return probe.attr(node, "AXFocused") is True


class GenericAdapter:
    adapter_id = "generic"
    version = "1.0.0"

    def __init__(self, limits: WalkLimits | None = None) -> None:
        self.limits = limits or WalkLimits()

    def prepare(self, reader: AxReader, pid: int) -> None:
        """Nothing to wake for the generic case; makes no reader calls."""

    def extract(self, reader: AxReader, pid: int) -> Extraction:
        probe = Probe()
        title = document = None

        win = reader.focused_window(pid)
        if win is TIMED_OUT:
            probe.timeout("window_timeout")
            win = None
        elif win is not None:
            probe.nodes_visited += 1
            title = probe.text(win, "AXTitle")
            document = probe.text(win, "AXDocument")

        focused = reader.focused_element(pid)
        if focused is TIMED_OUT:
            probe.timeout("focus_timeout")
            focused = None
        elif focused is not None:
            probe.nodes_visited += 1
        elif win is not None:
            focused = walk(win, _is_focused, self.limits, probe)
        if focused is None and "focus_timeout" not in probe.reasons:
            probe.note("no_focus")

        text, source, truncated = self._text(focused, probe)
        health = health_of(text=text is not None, meta=bool(title or document), probe=probe)
        return Extraction(
            title=title,
            document=document,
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
            if value is None:
                continue
            clipped, truncated = clip_text(value, self.limits.max_text_chars, probe)
            if clipped is None:
                return None, "none", False
            return clipped, source, truncated
        return None, "none", False
