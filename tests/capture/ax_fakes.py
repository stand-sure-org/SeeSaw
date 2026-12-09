"""Fake AX trees for adapter tests (K2), including hostile ones (DESIGN 12.3).

``FakeNode`` records every attribute read and ``children`` call, and deliberately does NOT
protect secure nodes: the adapter must refuse to read them on its own (FR-021, defence in
depth beyond K5's reader). Hostile shapes are built lazily, so a "million-child" node or a
chain deeper than the recursion limit never exists in memory.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import overload

from planted import PLANTERS, seeded

from seesaw.capture.ports import TIMED_OUT, AxNode, TimedOut

TIMEOUTS_SERVED: list[str] = []
"""Every ``TIMED_OUT`` any fake handed out (tests clear it), to prove none is swallowed."""


@dataclass(eq=False)
class FakeNode:
    role: str | None = None
    subrole: str | None = None
    secure: bool = False
    attrs: dict[str, object] = field(default_factory=dict)
    kids: Sequence[AxNode] | Callable[[], Sequence[AxNode]] | TimedOut = ()
    timeouts: frozenset[str] = frozenset()
    """Attribute names that answer ``TIMED_OUT``."""
    reads: list[str] = field(default_factory=list)
    child_limits: list[int] = field(default_factory=list)

    @property
    def is_secure(self) -> bool:
        return self.secure

    def attr(self, name: str) -> object | TimedOut | None:
        self.reads.append(name)
        if name in self.timeouts:
            TIMEOUTS_SERVED.append(name)
            return TIMED_OUT
        return self.attrs.get(name)

    def optional_attr(self, name: str) -> object | TimedOut | None:
        """The port fake has no AX errors to leave out (issue #28): as ``attr``."""
        return self.attr(name)

    def children(self, limit: int) -> Sequence[AxNode] | TimedOut:
        self.child_limits.append(limit)
        kids = self.kids
        if kids is TIMED_OUT:
            TIMEOUTS_SERVED.append("children")
            return TIMED_OUT
        if callable(kids):
            return kids()
        return kids  # hostile on purpose: ignores ``limit``


class Many(Sequence[AxNode]):
    """A child list that claims ``n`` entries and makes each on access (``n`` can be 10**9)."""

    def __init__(self, n: int, make: Callable[[int], AxNode]) -> None:
        self.n = n
        self.make = make
        self.made = 0

    def __len__(self) -> int:
        return self.n

    @overload
    def __getitem__(self, i: int) -> AxNode: ...
    @overload
    def __getitem__(self, i: slice) -> Sequence[AxNode]: ...
    def __getitem__(self, i: int | slice) -> AxNode | Sequence[AxNode]:
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(self.n))]
        if not 0 <= i < self.n:
            raise IndexError(i)
        self.made += 1
        return self.make(i)

    def __iter__(self) -> Iterator[AxNode]:
        for i in range(self.n):
            yield self[i]


def chain(depth: int, leaf: FakeNode) -> FakeNode:
    """A single-child chain ``depth`` levels deep ending in ``leaf``, built on demand."""

    def level(n: int) -> FakeNode:
        if n >= depth:
            return leaf
        return FakeNode(role="AXGroup", kids=lambda: [level(n + 1)])

    return level(0)


def cyclic() -> FakeNode:
    """A node that is its own child (real AX trees can repeat an element)."""
    node = FakeNode(role="AXGroup")
    node.kids = lambda: [node, node]
    return node


@dataclass
class FakeAxReader:
    window: AxNode | TimedOut | None = None
    element: AxNode | TimedOut | None = None
    app_node: FakeNode = field(default_factory=lambda: FakeNode(role="AXApplication"))
    calls: list[str] = field(default_factory=list)
    set_result: bool | TimedOut = True
    """What ``set_attr`` answers (K4: the Chromium wake can be refused or time out)."""
    writes: list[tuple[AxNode, str, object]] = field(default_factory=list)

    def app(self, pid: int) -> AxNode:
        self.calls.append("app")
        return self.app_node

    def focused_window(self, pid: int) -> AxNode | TimedOut | None:
        self.calls.append("focused_window")
        if self.window is TIMED_OUT:
            TIMEOUTS_SERVED.append("focused_window")
        return self.window

    def focused_element(self, pid: int) -> AxNode | TimedOut | None:
        self.calls.append("focused_element")
        if self.element is TIMED_OUT:
            TIMEOUTS_SERVED.append("focused_element")
        return self.element

    def set_attr(self, node: AxNode, name: str, value: object) -> bool | TimedOut:
        self.calls.append("set_attr")
        self.writes.append((node, name, value))
        if self.set_result is TIMED_OUT:
            TIMEOUTS_SERVED.append("set_attr")
        return self.set_result


def window(title: str | None = "Notes", document: str | None = None, **kw: object) -> FakeNode:
    attrs: dict[str, object] = {}
    if title is not None:
        attrs["AXTitle"] = title
    if document is not None:
        attrs["AXDocument"] = document
    return FakeNode(role="AXWindow", attrs=attrs, **kw)  # type: ignore[arg-type]


def text_area(value: object = None, selected: object = None, **kw: object) -> FakeNode:
    attrs: dict[str, object] = {}
    if value is not None:
        attrs["AXValue"] = value
    if selected is not None:
        attrs["AXSelectedText"] = selected
    return FakeNode(role="AXTextArea", attrs=attrs, **kw)  # type: ignore[arg-type]


# --- golden fixtures: fake trees described as JSON data (K3) ---------------------------------


def spec_value(spec: object) -> object:
    """A fixture attribute value. Plain JSON values pass through; big buffers are generated:
    a list concatenates its parts, ``{"repeat": [s, n]}`` is ``s * n``,
    ``{"lines": {"count", "format", "start"=0, "trailing_newline"=true}}`` formats ``{i}``, and
    ``{"planted": name, "seed": n}`` is a secret-shaped value built at runtime (K4), so a
    fixture never holds a token literal (the repo is public and scanned)."""
    if isinstance(spec, dict) and "planted" in spec:
        return PLANTERS[spec["planted"]](seeded(spec["seed"]))
    if isinstance(spec, list):
        return "".join(str(spec_value(part)) for part in spec)
    if isinstance(spec, dict) and "repeat" in spec:
        text, n = spec["repeat"]
        return text * n
    if isinstance(spec, dict) and "lines" in spec:
        g = spec["lines"]
        start = g.get("start", 0)
        body = "\n".join(g["format"].format(i=i) for i in range(start, start + g["count"]))
        return body + ("\n" if g.get("trailing_newline", True) else "")
    return spec


def spec_node(spec: object) -> FakeNode | TimedOut | None:
    """``null`` -> None, ``"TIMED_OUT"`` -> the sentinel, an object -> a ``FakeNode``."""
    if spec is None:
        return None
    if spec == "TIMED_OUT":
        return TIMED_OUT
    assert isinstance(spec, dict), spec
    kids = spec.get("kids", [])
    return FakeNode(
        role=spec.get("role"),
        subrole=spec.get("subrole"),
        secure=spec.get("secure", False),
        attrs={name: spec_value(value) for name, value in spec.get("attrs", {}).items()},
        kids=TIMED_OUT if kids == "TIMED_OUT" else [spec_node(k) for k in kids],  # type: ignore[misc]
        timeouts=frozenset(spec.get("timeouts", ())),
    )


# --- hostile trees for the property tests (K2, shared with K3) -------------------------------


HOSTILE_ROLES: tuple[str | None, ...] = ("AXGroup", "AXTextArea", None)


def hostile_tree(
    rng: random.Random,
    depth: int = 0,
    junk: Sequence[object] = (),
    roles: Sequence[str | None] = HOSTILE_ROLES,
    extra_names: Sequence[str] = (),
) -> object:
    """A seeded random tree: timeouts, None, junk values, secure nodes, 10**6-wide fan-outs.
    Returns a ``FakeNode``, ``TIMED_OUT`` or None (the reader may answer any of them).
    ``roles`` and ``extra_names`` widen it for an adapter (K4: web areas, ``AXURL``); the
    defaults draw exactly the K2/K3 trees."""
    roll = rng.random()
    if roll < 0.08:
        return TIMED_OUT
    if roll < 0.12:
        return None
    values: list[object] = ["text", "", "  ", 7, True, b"x", None, TIMED_OUT, "y" * 70_000]
    values += junk
    names = ("AXTitle", "AXDocument", "AXSelectedText", "AXValue", "AXText", "AXFocused")
    names += tuple(extra_names)
    attrs = {name: rng.choice([*values, True, False]) for name in names if rng.random() < 0.6}
    timeouts = frozenset(name for name in names if rng.random() < 0.1)
    fanout = rng.choice([0, 1, 3, 10**6])
    branch_seed = rng.getrandbits(32)

    def make(i: int) -> AxNode:
        child = hostile_tree(seeded(branch_seed + i), depth + 1, junk, roles, extra_names)
        return child if isinstance(child, FakeNode) else FakeNode(role="AXGroup")

    def kids() -> Many:
        return Many(fanout if depth < 40 else 0, make)

    return FakeNode(
        role=rng.choice(list(roles)),
        subrole=rng.choice([None, None, "AXSecureTextField"]),
        secure=rng.random() < 0.05,
        attrs=attrs,
        kids=TIMED_OUT if rng.random() < 0.05 else kids,
        timeouts=timeouts,
    )
