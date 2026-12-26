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

from seesaw.capture.ports import TIMED_OUT, AxNode, AxReader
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


@dataclass(frozen=True, slots=True)
class TailLimits:
    """FR-007 / AC2.2: the newest ``max_lines`` lines, at most ``max_bytes`` of UTF-8."""

    max_lines: int = 60
    max_bytes: int = 8192
    """FR-009's text limit, so the builder never has to clip a tail (it would keep the head)."""

    def __post_init__(self) -> None:
        for name in ("max_lines", "max_bytes"):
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

    def optional(self, node: AxNode, name: str) -> object | None:
        """``attr`` for an attribute the extraction can do without (issue #28): the reader
        leaves it out on a fast AX error of a node that may publish; a timeout still
        counts."""
        value = node.optional_attr(name)
        if value is TIMED_OUT:
            self.timeout("attr_timeout")
            return None
        return value

    def text(self, node: AxNode, name: str, *, optional: bool = False) -> str | None:
        """A non-blank ``str`` attribute, else None. Anything else (numbers, bools, bytes,
        raw AX objects) is ignored so it can never leave the adapter (FR-005). ``optional``
        reads it with ``optional_attr`` (issue #28)."""
        value = self.optional(node, name) if optional else self.attr(node, name)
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
    return search(root, match, limits, probe)[0]


def search(
    root: AxNode,
    match: Callable[[AxNode, Probe], bool],
    limits: WalkLimits,
    probe: Probe,
    *,
    prune: frozenset[str] = frozenset(),
) -> tuple[AxNode | None, bool]:
    """``walk``, also saying whether a miss is proof: ``(None, True)`` only when every node
    below ``root`` was visited (no cap hit, no timeout). A cap or a timeout gives
    ``(None, False)``; a match gives ``(node, True)``. A node whose role is in ``prune`` is
    matched but not descended into, and its subtree counts as covered (issue #28)."""
    queue: deque[tuple[AxNode, int]] = deque([(root, 0)])
    visited = 0
    complete = True
    while queue:
        node, depth = queue.popleft()
        if depth >= limits.max_depth:
            probe.limit("depth_limit")
            complete = False
            continue
        kids = node.children(limits.max_children + 1)
        if kids is TIMED_OUT:
            probe.timeout("children_timeout")
            return None, False
        taken = list(islice(kids, limits.max_children + 1))  # the reader may ignore limit
        if len(taken) > limits.max_children:
            probe.limit("fanout_limit")
            complete = False
            taken = taken[: limits.max_children]
        for child in taken:
            if visited >= limits.max_nodes:
                probe.limit("node_budget")
                return None, False
            visited += 1
            probe.nodes_visited += 1
            if match(child, probe):
                return child, True
            if probe.timed_out:
                return None, False
            if child.role not in prune:
                queue.append((child, depth + 1))
    return None, complete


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


PEM_KEY_MARKER = re.compile(r"-----(BEGIN|END)[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----")
KEY_LOOKBACK_CHARS = 64 * 1024
"""How far before a tail's start to look for an open private-key block (PR #22). A PEM or
OpenSSH key is a few KiB; a block longer than this could still be missed by the adapter,
and the scrubber's ``seesaw-private-key-tail`` rule is the second line."""


def _outside_key_block(before: str, text: str, probe: Probe) -> str | None:
    """Fail closed when a tail starts inside a private-key block (review round 1, PR #22).

    Cutting a buffer from the front can drop a key's BEGIN line and keep its body, which no
    scrubber rule anchored on BEGIN can match. If the text ``before`` the cut leaves a block
    open, or the kept text's first marker is an END line, everything up to and including
    that END line goes; an open block with no END in the kept text drops the whole text.

    Markers are matched over ``before + text`` so a cut inside a marker (on the space in
    ``BEGIN RSA``, review round 2) is still seen: a marker that straddles the cut counts as
    before it, and the kept text starts after it."""
    cut = len(before)
    joined = before + text  # bounded: before is at most the lookback plus the window
    last = None
    for m in PEM_KEY_MARKER.finditer(joined):
        if m.start() >= cut:
            break
        last = m.group(1)
        if m.end() > cut:  # the marker straddles the cut: keep only what follows it
            probe.note("private_key_cut")
            text = joined[m.end() :].lstrip()
    if not text.strip():
        return None
    open_block = last == "BEGIN"
    while True:
        first = PEM_KEY_MARKER.search(text)
        if first is None:
            if open_block:
                probe.note("private_key_cut")
                return None
            return text
        if first.group(1) == "BEGIN":
            if open_block:  # body of a block with no END, then a new block
                probe.note("private_key_cut")
                text = text[first.start() :]
            return text
        probe.note("private_key_cut")
        newline = text.find("\n", first.end())
        if newline < 0:
            return None
        text = text[newline + 1 :]
        open_block = False
        if not text.strip():
            return None


MAX_SPACE_RUN = 16
"""Keeps four levels of indentation; a longer run is screen padding."""

_PADDING = re.compile(f" {{{MAX_SPACE_RUN + 1},}}")


def squeeze_padding(text: str) -> str:
    """Drop blanks at row ends and shorten longer runs of spaces to ``MAX_SPACE_RUN``. A
    full-screen program (Zellij, tmux) pads every pane to its width, so a mostly empty screen
    used up the byte cap and lost its rows. Only spaces and tabs go."""
    rows = (row.rstrip(" \t") for row in text.split("\n"))
    return _PADDING.sub(" " * MAX_SPACE_RUN, "\n".join(rows))


def clip_tail(value: str, limits: TailLimits, probe: Probe) -> tuple[str | None, bool]:
    """The newest text of a terminal buffer (AC2.2), keeping the END: trailing blank rows are
    trimmed and padding is squeezed, then at most ``max_lines`` lines and ``max_bytes`` UTF-8
    bytes. Whole leading lines go first; if the newest line alone is over the cap it is cut at
    whitespace (a token is never cut in two), and with no whitespace to cut at it is dropped
    (fail closed, ``text_unbounded``). Only a window of ``4 * (max_bytes + 1)`` characters is
    ever split, so a huge scrollback is never split whole. A tail that would start inside a
    private-key block loses the block's remainder, or everything (``private_key_cut``). Returns
    (text, truncated); trimming the blank rows and padding is not truncation."""
    value = value.rstrip()
    if not value:
        return None, False
    # Four times the cap, for the padding: 60 rows of up to 546 columns.
    lo = max(0, len(value) - 4 * (limits.max_bytes + 1))
    window = squeeze_padding(value[lo:].replace("\r\n", "\n"))
    rows = window.split("\n")
    truncated = lo > 0
    # Whether the kept text may start in the middle of a token. The window itself can: squeezed,
    # it may fit both limits, and then no later cut removes its first, broken token.
    partial = lo > 0 and not (value[lo - 1].isspace() or value[lo].isspace())
    if len(rows) > limits.max_lines:
        rows = rows[-limits.max_lines :]
        truncated = True
        partial = False
    text = "\n".join(rows)
    raw = text.encode("utf-8")
    if len(raw) > limits.max_bytes:
        kept = raw[-limits.max_bytes :]
        text = kept.decode("utf-8", "ignore")
        whole_chars = len(text.encode("utf-8")) == len(kept)
        before_space = raw[-limits.max_bytes - 1 : -limits.max_bytes].isspace()
        partial = not ((whole_chars and before_space) or text[:1].isspace())
        if not partial:
            text = text.lstrip()  # the cut fell on whitespace: keep the line, not the blank
        truncated = True
    if partial:
        newline = text.find("\n")
        if newline >= 0:
            text = text[newline + 1 :]
        else:
            space = _WHITESPACE.search(text)
            if space is None:
                probe.note("text_unbounded")
                return None, False
            text = text[space.end() :]
    # ``text`` is a suffix of ``window``; everything before it is what the cut left out.
    before = value[max(0, lo - KEY_LOOKBACK_CHARS) : lo] + window[: len(window) - len(text)]
    guarded = _outside_key_block(before, text, probe)
    if guarded is None:
        return None, False
    if len(guarded) != len(text):
        truncated = True
    if truncated:
        probe.note("text_clipped")
    return guarded, truncated


@dataclass(slots=True)
class Focus:
    """The focused window's title and document, and the focused element, for one extraction."""

    title: str | None = None
    document: str | None = None
    element: AxNode | None = None
    window: AxNode | None = None


def _is_focused(node: AxNode, probe: Probe) -> bool:
    return probe.attr(node, "AXFocused") is True


def resolve_focus(reader: AxReader, pid: int, limits: WalkLimits, probe: Probe) -> Focus:
    """Window title, ``AXDocument`` and the focused element, shared by the adapters (K2, K3).

    The focused element is the reader's, else the node with ``AXFocused`` set found by a
    bounded walk below the window (Electron apps often report none). The title and document
    are optional (issue #28): a fast AX error leaves them out. The first ``TIMED_OUT``
    anywhere ends the AX calls: after an ``AXTitle`` timeout ``AXDocument`` is not read, and
    after ``window_timeout`` ``focused_element`` is not called. Notes ``no_focus`` when
    nothing is focused and nothing timed out."""
    focus = Focus()
    win = reader.focused_window(pid)
    if win is TIMED_OUT:
        probe.timeout("window_timeout")
        return focus
    if win is not None:
        focus.window = win
        probe.nodes_visited += 1
        focus.title = probe.text(win, "AXTitle", optional=True)  # issue #28
        if probe.timed_out:
            return focus
        focus.document = probe.text(win, "AXDocument", optional=True)
        if probe.timed_out:
            return focus
    element = reader.focused_element(pid)
    if element is TIMED_OUT:
        probe.timeout("focus_timeout")
        return focus
    if element is not None:
        probe.nodes_visited += 1
    elif win is not None:
        element = walk(win, _is_focused, limits, probe)
    if element is None and not probe.timed_out:
        probe.note("no_focus")
    focus.element = element
    return focus


def health_of(*, text: bool, meta: bool, probe: Probe, blank_is_degraded: bool = False) -> AxHealth:
    """FR-010; the table is in DESIGN 4 "Generic adapter as built". With nothing found at all
    the generic adapter reports ``empty``; a terminal passes ``blank_is_degraded`` (AC2.3),
    since its missing text means the crop fallback applies."""
    if probe.timed_out:
        return "partial" if text or meta else "timeout"
    if text:
        return "ok"
    if probe.limited:
        return "partial"
    if meta or blank_is_degraded:
        probe.note("no_text")
        return "degraded"
    return "empty"
