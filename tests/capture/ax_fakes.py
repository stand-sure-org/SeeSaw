"""Fake AX trees for adapter tests (K2), including hostile ones (DESIGN 12.3).

``FakeNode`` records every attribute read and ``children`` call, and deliberately does NOT
protect secure nodes: the adapter must refuse to read them on its own (FR-021, defence in
depth beyond K5's reader). Hostile shapes are built lazily, so a "million-child" node or a
chain deeper than the recursion limit never exists in memory.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import overload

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

    def set_attr(self, node: AxNode, name: str, value: object) -> bool:
        self.calls.append("set_attr")
        return False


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
