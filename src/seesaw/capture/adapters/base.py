"""Shared adapter building blocks (K2): bounded reads, a bounded walk, the health table.

Every AX read goes through a ``Probe``, which records what went wrong (timeouts, limits) as
short reasons and counts the nodes touched. Nothing here recurses: the walk is a
breadth-first loop with a node cap, a depth cap and a per-node fan-out cap, so a deep,
huge or cyclic tree costs at most ``max_nodes`` nodes (DESIGN 4: never recurse AXChildren
unbounded). The extraction-wide deadline belongs to K5's reader; these caps are the
adapter's own, so a wrong reader still cannot make an adapter walk forever.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import islice

from seesaw.capture.ports import TIMED_OUT, AxNode
from seesaw.contracts.models import AxHealth

MAX_REASONS = 16
"""``Ax.reasons`` allows at most 16 entries (raw schema); more would fail as invalid_event."""

SECURE_ROLE = "AXSecureTextField"


@dataclass(frozen=True, slots=True)
class WalkLimits:
    max_nodes: int = 200
    """Nodes the walk may visit below the window (the window and focused element are extra)."""
    max_depth: int = 32
    max_children: int = 64
    """Children read per node; one more is asked for to tell whether there were more."""
    max_text_chars: int = 64 * 1024
    """Adapter cap on a text value, 8x FR-009's 8 KiB; the builder clips after scrubbing."""

    def __post_init__(self) -> None:
        for name in ("max_nodes", "max_depth", "max_children", "max_text_chars"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")


@dataclass(slots=True)
class Probe:
    """Collects reasons and the node count for one extraction."""

    nodes_visited: int = 0
    timed_out: bool = False
    limited: bool = False
    _reasons: dict[str, None] = field(default_factory=dict)

    def note(self, reason: str) -> None:
        if len(self._reasons) < MAX_REASONS:
            self._reasons.setdefault(reason, None)

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(self._reasons)

    def timeout(self, reason: str) -> None:
        self.timed_out = True
        self.note(reason)

    def limit(self, reason: str) -> None:
        self.limited = True
        self.note(reason)

    def attr(self, node: AxNode, name: str) -> object | None:
        """Every attribute read goes through here, so a timeout always reaches ax_health."""
        value = node.attr(name)
        if value is TIMED_OUT:
            self.timeout("attr_timeout")
            return None
        return value

    def text(self, node: AxNode, name: str) -> str | None:
        """A non-blank ``str`` attribute, else None. Anything else (numbers, bools, bytes,
        raw AX objects) is ignored so it can never leave the adapter (FR-005)."""
        value = self.attr(node, name)
        if isinstance(value, str) and value.strip():
            return value
        return None


def is_secure(node: AxNode) -> bool:
    """FR-021, checked by the adapter as well as K5's reader (defence in depth)."""
    return bool(node.is_secure) or SECURE_ROLE in (node.role, node.subrole)


def walk(
    root: AxNode, match: Callable[[AxNode, Probe], bool], limits: WalkLimits, probe: Probe
) -> AxNode | None:
    """Breadth-first search below ``root`` (``root`` itself is not visited) for the first node
    that ``match`` accepts, within ``limits``. Hitting a cap notes ``node_budget``,
    ``depth_limit`` or ``fanout_limit``. The first timeout (a child list, or any read
    ``match`` makes through ``probe``) stops the walk: the app is not answering, and each
    further read could cost another messaging timeout."""
    queue: deque[tuple[AxNode, int]] = deque([(root, 0)])
    visited = 0
    while queue:
        node, depth = queue.popleft()
        if depth >= limits.max_depth:
            probe.limit("depth_limit")
            continue
        kids = node.children(limits.max_children + 1)
        if kids is TIMED_OUT:
            probe.timeout("children_timeout")
            return None
        taken = list(islice(kids, limits.max_children + 1))  # the reader may ignore limit
        if len(taken) > limits.max_children:
            probe.limit("fanout_limit")
            taken = taken[: limits.max_children]
        for child in taken:
            if visited >= limits.max_nodes:
                probe.limit("node_budget")
                return None
            visited += 1
            probe.nodes_visited += 1
            if match(child, probe):
                return child
            if probe.timed_out:
                return None
            queue.append((child, depth + 1))
    return None


_WHITESPACE = re.compile(r"\s")


def clip_text(value: str, limit: int, probe: Probe) -> tuple[str | None, bool]:
    """Keep the head of an oversized value, cut at the last whitespace within ``limit`` chars,
    so a token is never cut in two (a secret's prefix could survive the scrubber otherwise).
    A value with no whitespace to cut at is dropped (fail closed). Returns (text, truncated)."""
    if len(value) <= limit:
        return value, False
    head = value[: limit + 1]
    cut = max((m.start() for m in _WHITESPACE.finditer(head)), default=-1)
    kept = head[:cut].rstrip() if cut > 0 else ""
    if not kept:
        probe.note("text_unbounded")
        return None, False
    probe.note("text_clipped")
    return kept, True


def health_of(*, text: bool, meta: bool, probe: Probe) -> AxHealth:
    """FR-010 for the generic adapter; the table is in DESIGN 4 "Generic adapter as built"."""
    if probe.timed_out:
        return "partial" if text or meta else "timeout"
    if text:
        return "ok"
    if probe.limited:
        return "partial"
    if meta:
        probe.note("no_text")
        return "degraded"
    return "empty"
