"""The ports the capture pipeline consumes (outside-in: the consumer defines them, DESIGN 2/4).

PyObjC edge adapters (K5 reader, K6 observers, K7 guards) and NATS (K9 publisher) implement
these; K1 builds and tests ``CaptureService`` against in-memory fakes only. Shapes that
match the gate's ports (``Scrubber``, ``Clock``) are declared again here on purpose: each
consumer owns its own view (ISP), so neither side's change ripples into the other.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from seesaw.contracts.models import AxHealth, TextSource


@dataclass(frozen=True, slots=True)
class AppInfo:
    """A running GUI app, as NSWorkspace reports it (K6)."""

    pid: int
    bundle_id: str
    name: str


class _TimedOut(enum.Enum):
    TIMED_OUT = "timed_out"


TIMED_OUT = _TimedOut.TIMED_OUT
"""Returned instead of a value when an AX call hit its messaging timeout (K2).

``None`` means "absent or unsupported"; only this sentinel tells an adapter the app did not
answer, which it needs to report ``ax_health`` ``timeout``/``partial`` (FR-010). A sentinel,
not a shared counter on the reader, so two workers sharing one reader cannot mix up
each other's timeouts. K5's real reader must return it for ``kAXErrorCannotComplete`` and
messaging-timeout errors on every IPC call below.
"""

TimedOut = Literal[_TimedOut.TIMED_OUT]


class AxNode(Protocol):
    """Read-only, bounded, timeout-aware view of one AX element (DESIGN 4).

    ``attr`` returns None for unsupported or absent attributes and ``TIMED_OUT`` when the
    app did not answer; it never raises. ``children`` returns at most ``limit`` nodes (callers
    still slice) or ``TIMED_OUT``. A node with ``is_secure`` set never returns its ``AXValue``
    (enforced by the real reader, K5; adapters check it too).
    """

    @property
    def role(self) -> str | None: ...
    @property
    def subrole(self) -> str | None: ...
    @property
    def is_secure(self) -> bool: ...

    def attr(self, name: str) -> object | TimedOut | None: ...
    def optional_attr(self, name: str) -> object | TimedOut | None:
        """``attr`` for an attribute the caller can do without (issue #28: a title, a
        document, a description, a text value). On a node whose role is known, is not
        ``AXWebArea`` and cannot take text input, a fast AX error (-25200/-25202) answers
        ``None``: the attribute is left out and the frame stands. Everywhere else, and for
        a timeout, it answers as ``attr`` does. The browser adapter's private-window reads
        never use it: there an unreadable title must still count as private."""
        ...

    def children(self, limit: int) -> Sequence[AxNode] | TimedOut: ...


class AxReader(Protocol):
    """What adapters (and the secure-field guard) may ask of the AX tree.

    ``focused_window``/``focused_element`` return ``TIMED_OUT`` when the app did not answer
    (a hung app shows up here first). The extraction-wide node budget and deadline are K5's.
    """

    def app(self, pid: int) -> AxNode: ...
    def focused_window(self, pid: int) -> AxNode | TimedOut | None: ...
    def focused_element(self, pid: int) -> AxNode | TimedOut | None: ...
    def set_attr(self, node: AxNode, name: str, value: object) -> bool | TimedOut:
        """One attribute write (K4: the Chromium ``AXManualAccessibility`` wake). True if the
        app accepted it, False if it refused, ``TIMED_OUT`` if it did not answer."""
        ...


class AxFrame(Protocol):
    """One frame's AX time budget (K5, PR #25 review round 1). Each AX use in the frame
    (prepare, the secure-field guard before, extract, the guard after) gets its own reader,
    so a spent extraction cannot fail the guard after it, but all of them share one frame
    deadline, so a slow app holds the worker for one budget at most. Only the guard after
    (``closing``) may use the reserve kept back for it."""

    def reader(self, *, closing: bool = False) -> AxReader: ...

    @property
    def timeouts(self) -> int:
        """How many of this frame's readers so far got no trustworthy answer (``TIMED_OUT``:
        the messaging timeout, the deadline, the node budget, any AX error but "absent").
        K6 compares it before and after a guard: a guard that is up only because its reads
        timed out drops the frame as ``ax_timeout``, not ``secure_field`` (still dropped)."""
        ...

    @property
    def api_disabled(self) -> bool:
        """Any AX call in this frame answered ``kAXErrorAPIDisabled``: the grant is gone.
        The frame drops as ``permission_missing`` and the service revokes (K6), whatever
        ``AXIsProcessTrusted()`` says."""
        ...

    @property
    def trouble(self) -> AxTrouble | None:
        """Why this frame's reads got no answer, or None if they always did (K6)."""
        ...


@dataclass(frozen=True, slots=True)
class AxTrouble:
    """Why a frame got ``TIMED_OUT`` (K6, owner observe run 2026-12-08). Metadata only."""

    reason: str
    """``call_timeout`` (-25204), ``deadline``, ``node_budget`` or ``ax_error``."""
    unresponsive: bool
    """True only for a ``call_timeout``, or a ``deadline`` reached with a slow call: the
    only troubles that earn a quarantine strike."""
    nodes: int
    """Nodes the frame's readers made."""
    slow_calls: int
    """Calls that took ``ReaderLimits.slow_call_s`` or more."""
    code: int | None
    """The first AX error code behind an ``ax_error``."""


AxFrames = Callable[[], AxFrame]
"""Starts a frame: what ``CaptureService(frames=...)`` takes (K5's ``axreader.AxFrames``)."""


@dataclass(frozen=True, slots=True)
class Extraction:
    """An adapter's normalised result (FR-005). Raw AX objects never leave the adapter."""

    title: str | None
    document: str | None
    url: str | None
    text: str | None
    text_source: TextSource
    truncated: bool
    health: AxHealth
    reasons: tuple[str, ...] = ()
    nodes_visited: int = 0
    private: bool = False
    """Best-effort private/incognito window (FR-024); such frames are never published."""
    unsupported_browser: bool = False
    """A web page in an app with no browser adapter, so no private-window check (PR #24
    review): never published, counted as ``unsupported_browser``."""


class AppAdapter(Protocol):
    @property
    def adapter_id(self) -> str: ...
    @property
    def version(self) -> str: ...

    def prepare(self, reader: AxReader, pid: int) -> None:
        """Idempotent per-pid setup (Chromium wake). Called once per pid before extract."""
        ...

    def extract(self, reader: AxReader, pid: int) -> Extraction | None: ...


AdapterResolver = Callable[[str], AppAdapter]
"""Bundle id -> adapter (K2's registry; unknown bundles get the generic adapter)."""


class ObserverHost(Protocol):
    """Per-pid AX observers (K6). Called on the worker. ``attach`` only starts the work and
    returns: the observer is created on the run-loop thread and its notifications are added
    by later worker items, with a messaging timeout, retry and backoff. A pid whose attach
    keeps timing out is reported back through ``CaptureService.observer_failed``.
    ``detach(pid, gone=True)`` (the app terminated) makes no IPC to the app."""

    def attach(self, pid: int) -> None: ...
    def detach(self, pid: int, *, gone: bool = False) -> None: ...


class RawPublisher(Protocol):
    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        """JetStream publish (acked) with ``Nats-Msg-Id: msg_id`` (FR-012)."""
        ...


class Scrubber(Protocol):
    """The privacy scrubber (DESIGN 5.1). Any exception means: drop the frame (fail closed)."""

    @property
    def version(self) -> str: ...

    def scrub(self, value: str) -> tuple[str, Mapping[str, int]]: ...


class Clock(Protocol):
    def now_ms(self) -> int: ...
    def monotonic_ms(self) -> float: ...


SecureInput = Callable[[], bool]
"""``IsSecureEventInputEnabled()`` in K7. True -> drop the frame (policy ``strict``)."""

SecureField = Callable[[AxReader, int], bool]
"""True if the pid's focused element is an ``AXSecureTextField`` (K7)."""

IdFactory = Callable[[int], str]
"""Wall-clock ms -> a new ULID for the event."""

Trusted = Callable[[], bool]
"""``AXIsProcessTrusted()`` (K6), a hint only: its False is believed (startup, an ungranted
terminal), but in a running process it stays True after a revoke and after a restore
(owner probes 2026-12-08). Never the prompting variant."""

TrustProbe = Callable[[int], str]
"""One bounded real AX read against ``pid`` (``axreader.probe_trust``): ``"trusted"``,
``"revoked"`` (-25211) or ``"unknown"``. How the service sees a revoke while idle, and a
restore."""
