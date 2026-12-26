"""The terminal adapter (FR-007, SPEC US2): Ghostty, iTerm2, Terminal and Zellij.

Title, ``AXDocument`` and the focused element are found as in the generic adapter (the
shared ``resolve_focus``). Text is the selection when there is one (AC2.1; the buffer is
then not read), otherwise the newest lines of the buffer, ``AXValue`` then ``AXText``: at
most 60 lines and 8 KiB of UTF-8, never the full scrollback (AC2.2). A terminal with no
usable text, Ghostty drawing with Metal for instance, is ``degraded`` so the crop fallback
applies (AC2.3), even with no title. The first timeout anywhere stops all further AX calls
for the extraction; secure fields are never read; walks are bounded.
"""

from __future__ import annotations

from seesaw.capture.adapters.base import (
    Probe,
    TailLimits,
    WalkLimits,
    clip_tail,
    clip_text,
    health_of,
    is_secure,
    resolve_focus,
)
from seesaw.capture.ports import AxNode, AxReader, Extraction
from seesaw.contracts.models import TextSource

TERMINAL_BUNDLE_IDS: tuple[str, ...] = (
    "com.mitchellh.ghostty",
    "com.googlecode.iterm2",
    "com.apple.Terminal",
    "dev.zellij.Zellij",  # its own macOS app (0.46), not Zellij inside another terminal
)

BUFFER_ATTRIBUTES = ("AXValue", "AXText")


class TerminalAdapter:
    adapter_id = "terminal"
    version = "1.0.0"

    def __init__(self, limits: WalkLimits | None = None, tail: TailLimits | None = None) -> None:
        self.limits = limits or WalkLimits()
        self.tail = tail or TailLimits()

    def prepare(self, reader: AxReader, pid: int) -> None:
        """Nothing to wake; makes no reader calls."""

    def extract(self, reader: AxReader, pid: int) -> Extraction:
        probe = Probe()
        focus = resolve_focus(reader, pid, self.limits, probe)
        text: str | None = None
        source: TextSource = "none"
        truncated = False
        if not probe.timed_out:
            text, source, truncated = self._text(focus.element, probe)
        health = health_of(
            text=text is not None,
            meta=bool(focus.title or focus.document),
            probe=probe,
            blank_is_degraded=True,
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
        selected = probe.text(node, "AXSelectedText")
        if probe.timed_out:
            return None, "none", False  # no fall-through to the buffer of a hung app
        if selected is not None:
            clipped, truncated = clip_text(selected, self.limits.max_text_chars, probe)
            if clipped is None:
                return None, "none", False
            return clipped, "selected_text", truncated
        for name in BUFFER_ATTRIBUTES:
            value = probe.text(node, name)
            if probe.timed_out:
                break
            if value is None:
                continue
            # Tail the whole value: clip_text would keep the head, the oldest scrollback.
            tailed, truncated = clip_tail(value, self.tail, probe)
            if tailed is None:
                return None, "none", False
            return tailed, "terminal_tail", truncated
        return None, "none", False
