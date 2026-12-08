"""The generic adapter (FR-006): the fallback for every bundle id without its own adapter.

Title and ``AXDocument`` come from the focused window. Text comes from the focused element,
cascading ``AXSelectedText`` -> ``AXValue`` -> ``AXText``; a blank or non-string value falls
through. If the app reports no focused element (Electron apps often don't), a bounded walk
below the window looks for the node with ``AXFocused`` set. The first timeout anywhere stops
all further AX calls for the extraction. Secure fields are never read.

**Unknown browsers (PR #24 review, defence in depth).** Before any text read, the focused
element and its ``AXParent`` chain (at most ``max_depth`` hops, up to the window) are checked
for an ``AXWebArea``. A chain that does not provably end without one (too deep, a cycle, a
timeout) counts as one (fail closed). One found means a web page in an app with no browser
adapter, so no private-window check: the extraction carries nothing (no title or document
either) and is flagged ``unsupported_browser``, which the service drops and counts.
Electron apps show web areas too; the owner opts one in with an override to ``generic-web``,
the same adapter with the check off.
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
from seesaw.capture.ports import TIMED_OUT, AxNode, AxReader, Extraction
from seesaw.contracts.models import TextSource

TEXT_CASCADE: tuple[tuple[str, TextSource], ...] = (
    ("AXSelectedText", "selected_text"),
    ("AXValue", "focused_value"),
    ("AXText", "focused_value"),
)


WEB_AREA = "AXWebArea"
STOP_ROLES = frozenset({"AXWindow", "AXApplication"})


class GenericAdapter:
    version = "1.0.0"

    def __init__(
        self,
        limits: WalkLimits | None = None,
        *,
        adapter_id: str = "generic",
        allow_web_area: bool = False,
    ) -> None:
        self.limits = limits or WalkLimits()
        self.adapter_id = adapter_id
        self.allow_web_area = allow_web_area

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
        if (
            not probe.timed_out
            and not self.allow_web_area
            and self._in_web_area(focus.element, probe)
        ):
            probe.note("unsupported_browser")
            return Extraction(
                title=None,
                document=None,
                url=None,
                text=None,
                text_source="none",
                truncated=False,
                health="timeout" if probe.timed_out else "empty",
                reasons=probe.reasons,
                nodes_visited=probe.nodes_visited,
                unsupported_browser=True,
            )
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

    def _in_web_area(self, node: AxNode | None, probe: Probe) -> bool:
        """Whether the node may be inside an ``AXWebArea``. Fail closed (PR #24 review round
        2): "no" only when the ``AXParent`` chain provably ends, at the window or application
        or at a node with no parent, without passing a web area. A chain longer than
        ``max_depth`` hops (deep pages, or a cycle), a timeout, or a parent that is not a node
        count as "yes". A secure field is never touched, not even for its parent (the
        secure-field guard drops that frame)."""
        for _ in range(self.limits.max_depth):
            if node is None or node.role in STOP_ROLES or is_secure(node):
                return False
            if node.role == WEB_AREA:
                return True
            parent = probe.attr(node, "AXParent")
            if probe.timed_out or parent is TIMED_OUT:
                return True
            if parent is None:
                return False
            if not hasattr(parent, "attr"):
                return True
            probe.nodes_visited += 1
            node = parent  # type: ignore[assignment]
        probe.limit("depth_limit")
        return True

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
