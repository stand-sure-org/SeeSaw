"""The real ``AxReader`` (K5): bounded, timeout-aware, never raises, guards secure nodes.

``BoundedAxReader`` implements the capture ports (``AxReader``/``AxNode``) over ``AxApi``,
the handful of HIServices calls it needs. The PyObjC implementation of ``AxApi`` lives in
``seesaw.capture.pyobjc_ax`` and is imported lazily, so this module (and every test of it,
against a recording fake) runs anywhere. One reader serves one frame: its deadline starts
when it is made and its node budget is its own. ``AxFrames`` starts a frame: every reader
from that frame also stops at the frame's deadline, so the whole frame (prepare, both
secure-field guards, the extraction) holds the worker for ``deadline_s + guard_reserve_s``
at most, and only the guard after the extraction may use the reserve
(``CaptureService(frames=...)``).

Rules (DESIGN 4 "Real AX reader as built"):

- **Messaging timeout.** Before every call, the element's timeout is set to
  ``min(timeout_s, time left)``. ``0`` would mean "the system default" (6 s), so with less
  than ``min_timeout_s`` left the call is not made.
- **Deadline and node budget.** Past either, every call answers ``TIMED_OUT`` with no IPC.
  Never ``None`` or ``()``: the generic adapter reads "absent" as proof (no parent, no
  children, no web area), so an exhausted reader must look like a hung app, not an empty one.
- **Errors.** Only ``kAXErrorNoValue`` and ``kAXErrorAttributeUnsupported`` mean absent
  (``None``, or a leaf for children). Everything else, ``kAXErrorCannotComplete`` included,
  and any exception from the bridge, is ``TIMED_OUT`` ("no trustworthy answer").
- **Why no answer (K6, owner observe run 2026-12-08).** Each ``TIMED_OUT`` records its
  cause on the reader: ``call_timeout`` (-25204, the app did not answer in time),
  ``deadline``, ``node_budget``, or ``ax_error`` (any other error, or a bridge exception;
  the first code is kept). Calls that take ``slow_call_s`` or more are counted. A frame
  sums its readers into one ``AxTrouble``: only a ``call_timeout``, or a ``deadline`` with
  a slow call, means the app is unresponsive. A fast ``kAXErrorFailure`` on ``AXSubrole``
  (Finder, Mail, Reminders) is not, and must not quarantine a healthy app.
- **Secure nodes.** Role and subrole are read when a node is made, before it is handed out.
  If either read does not answer, the call that would have produced the node answers
  ``TIMED_OUT``, so ``role``/``subrole``/``is_secure`` are always known. On a secure node
  (role or subrole ``AXSecureTextField``) only structural attributes are read; anything
  else, ``AXValue`` and ``AXSelectedText`` included, is ``None`` with no IPC. The value
  never enters this process.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar

from seesaw.capture.ports import TIMED_OUT, AxNode, AxTrouble, TimedOut
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

_T = TypeVar("_T")

CALL_TIMEOUT = "call_timeout"
DEADLINE = "deadline"
NODE_BUDGET = "node_budget"
AX_ERROR_CAUSE = "ax_error"
"""Why a reader answered ``TIMED_OUT`` (K6). ``api_disabled`` is the trust path's."""

# AXError.h
AX_SUCCESS = 0
AX_FAILURE = -25200
AX_ILLEGAL_ARGUMENT = -25201
AX_INVALID_ELEMENT = -25202
AX_CANNOT_COMPLETE = -25204
AX_ATTRIBUTE_UNSUPPORTED = -25205
AX_NOTIFICATION_UNSUPPORTED = -25207
AX_NOT_IMPLEMENTED = -25208
AX_NOTIFICATION_ALREADY_REGISTERED = -25209
AX_NOTIFICATION_NOT_REGISTERED = -25210
AX_API_DISABLED = -25211
AX_NO_VALUE = -25212
AX_PARAMETERIZED_UNSUPPORTED = -25213

ABSENT = frozenset({AX_NO_VALUE, AX_ATTRIBUTE_UNSUPPORTED, AX_PARAMETERIZED_UNSUPPORTED})
"""The only errors that mean "no such value". Everything else is ``TIMED_OUT``."""

SECURE_ROLE = "AXSecureTextField"
WEB_AREA_ROLE = "AXWebArea"
TEXT_INPUT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})
"""Roles that can take text input, so may be a password field (``AXSecureTextField`` is a
subrole): an ``AXSubrole`` error on one of them still fails closed (issue #28)."""
OMITTABLE_ERRORS = frozenset({AX_FAILURE, AX_INVALID_ELEMENT})
"""The fast errors (-25200, -25202) that may leave an optional attribute out (issue #28)."""
STRICT_ATTRIBUTES = frozenset(
    {"AXRole", "AXChildren", "AXParent", "AXFocusedUIElement", "AXFocusedWindow", "AXWindow",
     "AXTopLevelUIElement", "AXMainWindow"}
)  # fmt: skip
"""Never optional (issue #28): an error on any of these is ``TIMED_OUT``, whoever asks."""
LENIENT_LINKS = frozenset({"AXFocusedUIElement", "AXFocusedWindow"})
"""Element-valued attributes whose node may be made with an omittable ``AXSubrole`` error
(as children may). Every other link, ``AXParent`` above all (the parent chain), makes its
node strictly."""
SECURE_READABLE = frozenset(
    {"AXRole", "AXSubrole", "AXRoleDescription", "AXParent", "AXWindow",
     "AXTopLevelUIElement", "AXFocused", "AXEnabled"}
)  # fmt: skip
"""All a secure node answers (deny by default): structure, never content or labels."""

EXHAUSTED = EVENTS.define(
    4008,
    "capture_ax_exhausted",
    logging.DEBUG,
    "AX frame for pid {pid} stopped: {reason} after {nodes} nodes, {elapsed_ms} ms",
)
AX_ERROR = EVENTS.define(
    4009,
    "capture_ax_error",
    logging.DEBUG,
    "AX {call} {attribute} failed (code {code}, {error})",
)


@dataclass(frozen=True, slots=True)
class ElementRef:
    """An opaque ``AXUIElementRef`` handle: ``AxApi`` returns element values wrapped in one
    so they cannot be mistaken for plain values, and takes them back unchanged."""

    raw: object


class AxApi(Protocol):
    """The HIServices calls the reader makes (the PyObjC adapter implements it). Values come
    back converted: ``str``, ``bool``, ``int``, ``float``, ``ElementRef`` or ``None``."""

    def application(self, pid: int) -> ElementRef:
        """``AXUIElementCreateApplication``: local, no IPC."""
        ...

    def set_timeout(self, ref: ElementRef, seconds: float) -> None:
        """``AXUIElementSetMessagingTimeout``: local, no IPC."""
        ...

    def copy(self, ref: ElementRef, name: str) -> tuple[int, object]:
        """``AXUIElementCopyAttributeValue`` -> (error, converted value)."""
        ...

    def copy_range(
        self, ref: ElementRef, name: str, start: int, count: int
    ) -> tuple[int, list[ElementRef]]:
        """``AXUIElementCopyAttributeValues``: at most ``count`` elements cross IPC."""
        ...

    def count(self, ref: ElementRef, name: str) -> tuple[int, int]:
        """``AXUIElementGetAttributeValueCount`` -> (error, count)."""
        ...

    def write(self, ref: ElementRef, name: str, value: object) -> int:
        """``AXUIElementSetAttributeValue`` -> error."""
        ...


@dataclass(frozen=True, slots=True)
class ReaderLimits:
    timeout_s: float = 0.1
    """Per-call messaging timeout (FR-003, DESIGN 3)."""
    deadline_s: float = 0.4
    """Per-frame extraction deadline (DESIGN 3)."""
    max_nodes: int = 1024
    """Per-frame node backstop. The adapters' own walks stop at 200 nodes each (two walks,
    a parent chain and a few singles fit); this catches an adapter that forgets its caps."""
    min_timeout_s: float = 0.01
    """Less time than this left: no call (a 0 timeout would mean the 6 s default)."""
    slow_call_s: float = 0.05
    """A call that takes this long or more is slow (K6). A ``deadline`` with no slow call
    means a big tree read quickly, not an unresponsive app. Healthy calls took under 1 ms
    in the owner's observe run (about 15 ms for an app's first call)."""
    guard_reserve_s: float = 0.15
    """Frame time kept back for the secure-field guard after the extraction (its focus,
    role and subrole reads), so a greedy extraction cannot starve it. The frame's budget is
    ``deadline_s + guard_reserve_s``."""

    def __post_init__(self) -> None:
        if not 0 < self.min_timeout_s <= self.timeout_s <= self.deadline_s:
            raise ValueError("need 0 < min_timeout_s <= timeout_s <= deadline_s")
        if not 0 < self.slow_call_s <= self.timeout_s:
            raise ValueError("need 0 < slow_call_s <= timeout_s")
        if not 0 <= self.guard_reserve_s <= self.deadline_s:
            raise ValueError("guard_reserve_s must be between 0 and deadline_s")
        if self.max_nodes < 1:
            raise ValueError("max_nodes must be >= 1")


_PLAIN = (str, bool, int, float)


class _Node:
    __slots__ = ("_reader", "ref", "role", "secure", "subrole")

    def __init__(
        self, reader: BoundedAxReader, ref: ElementRef, role: str | None, subrole: str | None
    ) -> None:
        self._reader = reader
        self.ref = ref
        self.role = role
        self.subrole = subrole
        self.secure = SECURE_ROLE in (role, subrole)

    @property
    def is_secure(self) -> bool:
        return self.secure

    def attr(self, name: str) -> object | TimedOut | None:
        return self._reader._attr(self, name)

    def optional_attr(self, name: str) -> object | TimedOut | None:
        return self._reader._attr(self, name, optional=True)

    @property
    def may_omit(self) -> bool:
        """Issue #28: a node whose role is known, is not ``AXWebArea`` and cannot take text
        input may lose an optional attribute to a fast error instead of failing closed."""
        return may_omit(self.role)

    def children(self, limit: int) -> Sequence[AxNode] | TimedOut:
        return self._reader._children(self, limit)


def may_omit(role: str | None) -> bool:
    """Issue #28 (owner decision 2026-12-08): the roles whose optional attributes may be
    left out on a fast error. The role must be known, not ``AXWebArea``, and not a role
    that can take text input."""
    return role is not None and role != WEB_AREA_ROLE and role not in TEXT_INPUT_ROLES


class BoundedAxReader:
    """One frame's ``AxReader``. Not thread-safe; make one per frame per worker."""

    def __init__(
        self,
        api: AxApi,
        *,
        limits: ReaderLimits = ReaderLimits(),
        clock: Callable[[], float] = time.monotonic,
        deadline_at: float | None = None,
    ) -> None:
        """``deadline_at`` (on ``clock``) caps the reader's own deadline: the frame's."""
        self._api = api
        self._limits = limits
        self._clock = clock
        self._start = clock()
        self._deadline = self._start + limits.deadline_s
        if deadline_at is not None:
            self._deadline = min(self._deadline, deadline_at)
        self._apps: dict[int, _Node] = {}
        self._pid = 0
        self.nodes = 0
        """Nodes made so far (the app node is free)."""
        self.exhausted: str | None = None
        """``"deadline"``, ``"node_budget"`` or ``"api_disabled"`` once the frame ran out."""
        self.causes: set[str] = set()
        """Why calls answered ``TIMED_OUT`` (K6): ``call_timeout``, ``deadline``,
        ``node_budget``, ``ax_error``, ``api_disabled``."""
        self.slow_calls = 0
        """Calls that took ``slow_call_s`` or more (K6)."""
        self.error_code: int | None = None
        """The first AX error code behind an ``ax_error`` (metadata for the K6 log)."""
        self.timed_out = False
        """True once any call answered ``TIMED_OUT`` (K6 counts such readers per frame)."""
        self.api_disabled = False
        """True once any call answered ``kAXErrorAPIDisabled`` (-25211): the Accessibility
        grant is gone. The adapters still see ``TIMED_OUT`` (fail closed), but the service
        reads this flag and drops the frame as ``permission_missing``, never ``ax_timeout``
        (K6: ``AXIsProcessTrusted()`` stays True in a running process after a revoke)."""

    # --- AxReader ------------------------------------------------------------------------

    def app(self, pid: int) -> AxNode:
        return self._app(pid)

    def _app(self, pid: int) -> _Node:
        node = self._apps.get(pid)
        if node is None:
            self._pid = pid
            try:
                ref = self._api.application(pid)
            except Exception as exc:
                self._error("create", "application", None, exc)
                ref = ElementRef(None)
            node = self._apps[pid] = _Node(self, ref, "AXApplication", None)
        return node

    def focused_window(self, pid: int) -> AxNode | TimedOut | None:
        return self._focus(pid, "AXFocusedWindow")

    def focused_element(self, pid: int) -> AxNode | TimedOut | None:
        return self._focus(pid, "AXFocusedUIElement")

    def set_attr(self, node: AxNode, name: str, value: object) -> bool | TimedOut:
        if not isinstance(node, _Node) or node._reader is not self or node.secure:
            return False
        if not self._arm(node.ref):
            return self._timed_out()
        try:
            err = self._timed(self._api.write, node.ref, name, value)
        except Exception as exc:
            self._error("write", name, None, exc)
            return False
        if err == AX_SUCCESS:
            return True
        if err == AX_CANNOT_COMPLETE:
            return self._timed_out(CALL_TIMEOUT)
        if err == AX_API_DISABLED:
            return self._disabled()
        self._error("write", name, err, None)
        return False

    # --- internals -----------------------------------------------------------------------

    def _focus(self, pid: int, name: str) -> AxNode | TimedOut | None:
        value = self._attr(self._app(pid), name)
        if value is TIMED_OUT or isinstance(value, _Node):
            return value
        return None

    def _attr(self, node: _Node, name: str, *, optional: bool = False) -> object | TimedOut | None:
        """``optional`` (issue #28): a fast error (-25200/-25202) on a node that may publish
        leaves this attribute out (``None``) instead of answering ``TIMED_OUT``. Never for
        ``STRICT_ATTRIBUTES``; an element it yields is still made strictly."""
        if node.secure and name not in SECURE_READABLE:
            return None
        omit = optional and node.may_omit and name not in STRICT_ATTRIBUTES
        got = self._copy(node.ref, name, omit=omit)
        if got is TIMED_OUT or got is None:
            return got
        if isinstance(got, ElementRef):
            return self._make(got, lenient=name in LENIENT_LINKS)
        return got if isinstance(got, _PLAIN) else None

    def _children(self, node: _Node, limit: int) -> Sequence[AxNode] | TimedOut:
        if limit <= 0 or node.secure:
            return ()
        if not self._arm(node.ref):
            return self._timed_out()
        try:
            err, refs = self._timed(self._api.copy_range, node.ref, "AXChildren", 0, limit)
        except Exception as exc:
            self._error("copy_range", "AXChildren", None, exc)
            return self._timed_out(AX_ERROR_CAUSE)
        if err in ABSENT:
            return ()
        if err == AX_API_DISABLED:
            return self._disabled()
        if err == AX_ILLEGAL_ARGUMENT:
            # HIServices' answer to a ranged read on a leaf (K5 live probe, TextEdit). It is
            # only a leaf if the count says so: "absent" is proof to the adapters.
            n = self._count(node.ref, "AXChildren")
            if n is TIMED_OUT:
                return TIMED_OUT  # its cause is recorded
            return () if n == 0 else self._failed(AX_ILLEGAL_ARGUMENT)
        if err != AX_SUCCESS:
            self._error("copy_range", "AXChildren", err, None)
            return self._failed(err)
        refs = [r for r in refs[:limit] if isinstance(r, ElementRef)]
        if len(refs) > self._limits.max_nodes - self.nodes:
            self._exhaust(NODE_BUDGET)
            return self._timed_out()
        out: list[AxNode] = []
        for ref in refs:
            child = self._make(ref, lenient=True)
            if child is TIMED_OUT:
                return self._timed_out()
            out.append(child)
        return tuple(out)

    def _make(self, ref: ElementRef, *, lenient: bool = False) -> _Node | TimedOut:
        """Wrap an element, reading its role and subrole first (the secure-node rule). A
        role that does not answer is ``TIMED_OUT``. With ``lenient`` (a child or a focus,
        never a parent: issue #28), a fast error on the subrole of a node that may publish
        (``may_omit``) leaves the subrole unknown; on a text-input role, an ``AXWebArea`` or
        an unknown role it is still ``TIMED_OUT``, so a password field is never handed out
        unchecked."""
        if self.nodes >= self._limits.max_nodes:
            self._exhaust(NODE_BUDGET)
            return self._timed_out()
        self.nodes += 1
        role = self._copy(ref, "AXRole")
        if role is TIMED_OUT:
            return self._timed_out()
        role = role if isinstance(role, str) else None
        subrole = self._copy(ref, "AXSubrole", omit=lenient and may_omit(role))
        if subrole is TIMED_OUT:
            return self._timed_out()
        return _Node(self, ref, role, subrole if isinstance(subrole, str) else None)

    def _copy(self, ref: ElementRef, name: str, *, omit: bool = False) -> object | TimedOut | None:
        """``omit``: a fast error in ``OMITTABLE_ERRORS`` answers ``None`` (left out, issue
        #28) instead of ``TIMED_OUT``; it is logged, and it is not a frame trouble."""
        if not self._arm(ref):
            return self._timed_out()
        try:
            err, value = self._timed(self._api.copy, ref, name)
        except Exception as exc:
            self._error("copy", name, None, exc)
            return self._timed_out(AX_ERROR_CAUSE)
        if err == AX_SUCCESS:
            return value
        if err in ABSENT:
            return None
        if err == AX_API_DISABLED:
            return self._disabled()
        if err != AX_CANNOT_COMPLETE:
            self._error("copy", name, err, None)
        if omit and err in OMITTABLE_ERRORS:
            return None
        return self._failed(err)

    def _count(self, ref: ElementRef, name: str) -> int | TimedOut:
        if not self._arm(ref):
            return self._timed_out()
        try:
            err, n = self._timed(self._api.count, ref, name)
        except Exception as exc:
            self._error("count", name, None, exc)
            return self._timed_out(AX_ERROR_CAUSE)
        if err in ABSENT:
            return 0
        if err == AX_API_DISABLED:
            return self._disabled()
        if err != AX_SUCCESS:
            self._error("count", name, err, None)
            return self._failed(err)
        if not isinstance(n, int) or isinstance(n, bool):
            self._error("count", name, err, None)
            return self._timed_out(AX_ERROR_CAUSE)
        return n

    def _arm(self, ref: ElementRef) -> bool:
        """Set the element's messaging timeout for the next call; False if no call may be
        made (deadline or node budget spent)."""
        if self.exhausted is not None:
            return False  # the cause was recorded when it ran out
        if ref.raw is None:
            self.causes.add(AX_ERROR_CAUSE)
            return False  # a None ref must never reach PyObjC: CFGetTypeID(NULL) crashes
        left = self._deadline - self._clock()
        if left < self._limits.min_timeout_s:
            self._exhaust(DEADLINE)
            return False
        try:
            self._api.set_timeout(ref, min(self._limits.timeout_s, left))
        except Exception as exc:
            self._error("set_timeout", "-", None, exc)
            self.causes.add(AX_ERROR_CAUSE)
            return False
        return True

    def _timed(self, call: Callable[..., _T], *args: object) -> _T:
        """Make one AX call, counting it as slow if it took ``slow_call_s`` or more."""
        start = self._clock()
        try:
            return call(*args)
        finally:
            if self._clock() - start >= self._limits.slow_call_s:
                self.slow_calls += 1

    def _failed(self, err: int) -> TimedOut:
        """An AX error that is not "absent": -25204 is the app not answering in time;
        anything else is an error the app answered with (K6: not a hung app)."""
        if err == AX_CANNOT_COMPLETE:
            return self._timed_out(CALL_TIMEOUT)
        if self.error_code is None:
            self.error_code = err
        return self._timed_out(AX_ERROR_CAUSE)

    def _disabled(self) -> TimedOut:
        """The grant is gone: no further IPC from this reader; adapters see TIMED_OUT."""
        self.api_disabled = True
        self._exhaust("api_disabled")
        return self._timed_out()

    def _timed_out(self, cause: str | None = None) -> TimedOut:
        self.timed_out = True
        if cause is not None:
            self.causes.add(cause)
        return TIMED_OUT

    def _exhaust(self, reason: str) -> None:
        self.causes.add(reason)
        if self.exhausted is None:
            self.exhausted = reason
            EXHAUSTED(
                log,
                pid=self._pid,
                reason=reason,
                nodes=self.nodes,
                elapsed_ms=round((self._clock() - self._start) * 1000),
            )

    def _error(self, call: str, attribute: str, code: int | None, exc: Exception | None) -> None:
        AX_ERROR(
            log,
            call=call,
            attribute=attribute[:64],
            code=code,
            error=type(exc).__name__ if exc is not None else "",
        )


class AxFrame:
    """One frame (implements ``ports.AxFrame``): a fresh reader per AX use, all stopping at
    the frame's deadline; the closing reader (the guard after) at the deadline plus the
    reserve."""

    def __init__(self, frames: AxFrames) -> None:
        self._frames = frames
        start = frames.clock()
        self.deadline_at = start + frames.limits.deadline_s
        self.closing_at = self.deadline_at + frames.limits.guard_reserve_s
        self._readers: list[BoundedAxReader] = []

    def reader(self, *, closing: bool = False) -> BoundedAxReader:
        f = self._frames
        reader = BoundedAxReader(
            f.api,
            limits=f.limits,
            clock=f.clock,
            deadline_at=self.closing_at if closing else self.deadline_at,
        )
        self._readers.append(reader)
        return reader

    @property
    def timeouts(self) -> int:
        """Readers of this frame that answered ``TIMED_OUT`` at least once (K6)."""
        return sum(1 for r in self._readers if r.timed_out)

    @property
    def api_disabled(self) -> bool:
        """Any reader of this frame got ``kAXErrorAPIDisabled`` (the grant is gone)."""
        return any(r.api_disabled for r in self._readers)

    @property
    def trouble(self) -> AxTrouble | None:
        """Why this frame's readers got no answer, or None if they always did (K6)."""
        return trouble_of(self._readers)


def trouble_of(readers: Iterable[BoundedAxReader]) -> AxTrouble | None:
    """Sum readers into one ``AxTrouble`` (K6). Only unresponsiveness strikes: a
    ``call_timeout`` anywhere, or a ``deadline`` reached with at least one slow call. A
    ``deadline`` with only fast calls, or the ``node_budget``, is a big tree read quickly;
    ``ax_error`` is an app that answered with an error. Both still drop the frame."""
    readers = list(readers)
    if not any(r.timed_out for r in readers):
        return None
    causes: set[str] = set().union(*(r.causes for r in readers))
    slow = sum(r.slow_calls for r in readers)
    if CALL_TIMEOUT in causes:
        reason, unresponsive = CALL_TIMEOUT, True
    elif DEADLINE in causes:
        reason, unresponsive = DEADLINE, slow > 0
    elif NODE_BUDGET in causes:
        reason, unresponsive = NODE_BUDGET, False
    else:
        reason, unresponsive = AX_ERROR_CAUSE, False
    code = next((r.error_code for r in readers if r.error_code is not None), None)
    return AxTrouble(
        reason=reason,
        unresponsive=unresponsive,
        nodes=sum(r.nodes for r in readers),
        slow_calls=slow,
        code=code,
    )


class AxFrames:
    """Starts frames over one shared ``AxApi``: what ``CaptureService(frames=...)`` takes."""

    def __init__(
        self,
        api: AxApi,
        *,
        limits: ReaderLimits = ReaderLimits(),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api = api
        self.limits = limits
        self.clock = clock

    def __call__(self) -> AxFrame:
        return AxFrame(self)

    def reader(self) -> BoundedAxReader:
        """A reader in a frame of its own (tools and tests)."""
        return self().reader()


TRUSTED = "trusted"
REVOKED = "revoked"
UNKNOWN = "unknown"
TRUST_OK = frozenset({AX_SUCCESS, AX_CANNOT_COMPLETE}) | ABSENT
"""Answers that prove the AX API is enabled for this process: the call reached the app
(a hung app's -25204 included). Only -25211 proves it is not."""


def probe_trust(api: AxApi, pid: int, timeout_s: float = 0.1) -> str:
    """One bounded AX read (``AXRole`` of ``pid``'s application element, ``timeout_s``) that
    tells whether the grant is in force: ``"trusted"``, ``"revoked"`` (-25211) or
    ``"unknown"`` (no usable target). K6: ``AXIsProcessTrusted()`` goes stale in a running
    process, so the service probes with a real call. Never raises; a missing or null ref is
    never passed to the API (``CFGetTypeID(NULL)`` crashes the process)."""
    if pid <= 0:
        return UNKNOWN
    try:
        ref = api.application(pid)
        if ref is None or ref.raw is None:
            return UNKNOWN
        api.set_timeout(ref, timeout_s)
        err, _ = api.copy(ref, "AXRole")
    except Exception:
        return UNKNOWN
    if err == AX_API_DISABLED:
        return REVOKED
    return TRUSTED if err in TRUST_OK else UNKNOWN
