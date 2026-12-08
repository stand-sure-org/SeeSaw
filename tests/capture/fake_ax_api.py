"""A recording fake of the low-level AX C API (K5), under the real ``BoundedAxReader``.

``ax_fakes.FakeAxReader`` fakes the *port* (what adapters see). This fakes one level lower,
the handful of HIServices calls the real reader makes, so the reader's own guards run in
CI: messaging timeouts, the deadline, the node budget, error mapping, and the secure-node
rule. Every IPC call is recorded in order (``calls``), so a test can prove that a secure
element's value was never requested, not just never returned.

Time is fake: a call costs ``cost_s``. A call slower than its element's messaging timeout,
or one to a hung element (or attribute), costs that timeout and answers
``kAXErrorCannotComplete``, as HIServices does and as a ``SIGSTOP``-ed TextEdit does
(DESIGN 4 "Real AX reader as built"). An element with no timeout set costs the system
default of 6 s, so a missing ``set_timeout`` shows up as a blown deadline.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from seesaw.capture.axreader import (
    AX_ATTRIBUTE_UNSUPPORTED,
    AX_CANNOT_COMPLETE,
    AX_ILLEGAL_ARGUMENT,
    AX_NO_VALUE,
    AX_NOTIFICATION_ALREADY_REGISTERED,
    AX_NOTIFICATION_NOT_REGISTERED,
    AX_NOTIFICATION_UNSUPPORTED,
    AX_SUCCESS,
    ElementRef,
)

SYSTEM_DEFAULT_TIMEOUT_S = 6.0


@dataclass
class ApiClock:
    t: float = 1000.0

    def __call__(self) -> float:
        return self.t


@dataclass(eq=False)
class FakeEl:
    role: str | None = None
    subrole: str | None = None
    attrs: dict[str, object] = field(default_factory=dict)
    """Attribute values; a ``FakeEl`` value is returned as an element."""
    kids: Sequence[FakeEl] | Callable[[], Sequence[FakeEl]] = ()
    errors: dict[str, int] = field(default_factory=dict)
    """Attribute name (or ``"AXChildren"``) -> AX error code to answer."""
    hung: bool = False
    hung_attrs: frozenset[str] = frozenset()
    count_errors: dict[str, int] = field(default_factory=dict)
    """Attribute name -> error for the count call only."""
    raises: frozenset[str] = frozenset()
    """Attribute names whose call raises (a PyObjC bridge failure)."""
    unsupported_notifications: frozenset[str] = frozenset()
    """Notifications this element answers -25207 for (K6)."""
    name: str = ""

    def __repr__(self) -> str:
        return f"FakeEl({self.name or self.role})"


Call = tuple[str, FakeEl, str]


@dataclass
class FakeAxApi:
    apps: dict[int, FakeEl] = field(default_factory=dict)
    clock: ApiClock = field(default_factory=ApiClock)
    cost_s: float = 0.0005
    calls: list[Call] = field(default_factory=list)
    timeouts: list[tuple[FakeEl, float]] = field(default_factory=list)
    sequence: list[tuple[str, FakeEl]] = field(default_factory=list)
    """Timeout sets and IPC calls interleaved, in order (``"timeout"`` or the call kind)."""
    _timeout: dict[int, float] = field(default_factory=dict)
    writes: list[tuple[FakeEl, str, object]] = field(default_factory=list)
    write_result: int = AX_SUCCESS
    registered: dict[tuple[int, int], set[str]] = field(default_factory=dict)
    """(id(observer), id(element)) -> subscribed notifications (K6)."""

    # --- the AxApi port --------------------------------------------------------------------

    def application(self, pid: int) -> ElementRef:
        el = self.apps.get(pid)
        if el is None:
            el = self.apps[pid] = FakeEl(role="AXApplication", errors={"*": -25202})
        return ElementRef(el)

    def set_timeout(self, ref: ElementRef, seconds: float) -> None:
        el = _el(ref)
        self.timeouts.append((el, seconds))
        self.sequence.append(("timeout", el))
        self._timeout[id(el)] = seconds

    def copy(self, ref: ElementRef, name: str) -> tuple[int, object]:
        el = _el(ref)
        err = self._ipc("copy", el, name)
        if err != AX_SUCCESS:
            return err, None
        if name == "AXRole":
            value: object = el.role
        elif name == "AXSubrole":
            value = el.subrole
        else:
            value = el.attrs.get(name)
        if value is None:
            return (AX_NO_VALUE if name in el.attrs else AX_ATTRIBUTE_UNSUPPORTED), None
        return AX_SUCCESS, ElementRef(value) if isinstance(value, FakeEl) else value

    def copy_range(
        self, ref: ElementRef, name: str, start: int, count: int
    ) -> tuple[int, list[ElementRef]]:
        el = _el(ref)
        err = self._ipc("copy_range", el, name)
        if err != AX_SUCCESS:
            return err, []
        kids = el.kids() if callable(el.kids) else el.kids
        if start >= len(kids):
            return AX_ILLEGAL_ARGUMENT, []  # what HIServices answers for a leaf (K5 live probe)
        return AX_SUCCESS, [ElementRef(k) for k in kids[start : start + count]]

    def count(self, ref: ElementRef, name: str) -> tuple[int, int]:
        el = _el(ref)
        err = self._ipc("count", el, name)
        if name in el.count_errors:
            return el.count_errors[name], 0
        if err != AX_SUCCESS:
            return err, 0
        kids = el.kids() if callable(el.kids) else el.kids
        return AX_SUCCESS, len(kids)

    def write(self, ref: ElementRef, name: str, value: object) -> int:
        el = _el(ref)
        err = self._ipc("write", el, name)
        if err != AX_SUCCESS:
            return err
        self.writes.append((el, name, value))
        return self.write_result

    def add_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        """``AXObserverAddNotification``: honours the element's messaging timeout, as the K6
        live probe found (a stopped app answers -25204 after the timeout)."""
        el = _el(ref)
        err = self._ipc("add_notification", el, name)
        if err != AX_SUCCESS:
            return err
        if name in el.unsupported_notifications:
            return AX_NOTIFICATION_UNSUPPORTED
        names = self.registered.setdefault((id(observer), id(el)), set())
        if name in names:
            return AX_NOTIFICATION_ALREADY_REGISTERED
        names.add(name)
        return AX_SUCCESS

    def remove_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        el = _el(ref)
        err = self._ipc("remove_notification", el, name)
        if err != AX_SUCCESS:
            return err
        names = self.registered.get((id(observer), id(el)), set())
        if name not in names:
            return AX_NOTIFICATION_NOT_REGISTERED
        names.discard(name)
        return AX_SUCCESS

    # --- helpers ---------------------------------------------------------------------------

    def _ipc(self, kind: str, el: FakeEl, name: str) -> int:
        self.calls.append((kind, el, name))
        self.sequence.append((kind, el))
        if name in el.raises:
            raise RuntimeError("bridge failure")
        timeout = self._timeout.get(id(el), SYSTEM_DEFAULT_TIMEOUT_S)
        if el.hung or name in el.hung_attrs or self.cost_s > timeout:
            # a hung app, or one slower than the messaging timeout: the call gives up then
            self.clock.t += timeout
            return AX_CANNOT_COMPLETE
        self.clock.t += self.cost_s
        if name in el.errors:
            return el.errors[name]
        if "*" in el.errors:
            return el.errors["*"]
        return AX_SUCCESS

    def reads_of(self, el: FakeEl) -> list[str]:
        return [name for _, e, name in self.calls if e is el]


def _el(ref: ElementRef) -> FakeEl:
    assert isinstance(ref, ElementRef), ref
    assert isinstance(ref.raw, FakeEl), ref.raw
    return ref.raw


def textedit_like(
    pid: int = 4242,
    title: str = "notes.txt",
    text: str = "hello seesaw",
    *,
    secure: bool = False,
    filler: int = 3,
) -> tuple[FakeAxApi, FakeEl, FakeEl]:
    """A small TextEdit-shaped app: window > scroll area > text area (focused).

    With ``secure`` the focused element is an ``AXSecureTextField`` whose ``AXValue`` the
    fake would happily return: only the reader stands between it and the caller."""
    if secure:
        field_ = FakeEl(
            role="AXTextField",
            subrole="AXSecureTextField",
            attrs={"AXValue": "hunter2-secret", "AXSelectedText": "hunter2", "AXFocused": True},
            name="secure",
        )
    else:
        field_ = FakeEl(
            role="AXTextArea",
            attrs={"AXValue": text, "AXFocused": True, "AXSelectedText": ""},
            name="text",
        )
    scroll = FakeEl(role="AXScrollArea", kids=[field_], name="scroll")
    others = [FakeEl(role="AXButton", attrs={"AXTitle": f"b{i}"}) for i in range(filler)]
    window = FakeEl(
        role="AXWindow",
        subrole="AXStandardWindow",
        attrs={"AXTitle": title, "AXDocument": f"file:///tmp/{title}"},
        kids=[scroll, *others],
        name="window",
    )
    app = FakeEl(role="AXApplication", name="app")
    app.attrs = {"AXFocusedWindow": window, "AXFocusedUIElement": field_, "AXTitle": "TextEdit"}
    app.kids = [window]
    for node in (scroll, *others):
        node.attrs.setdefault("AXParent", window)
    field_.attrs["AXParent"] = scroll
    window.attrs["AXParent"] = app
    api = FakeAxApi(apps={pid: app})
    return api, window, field_
