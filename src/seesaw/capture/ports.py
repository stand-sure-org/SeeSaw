"""The ports the capture pipeline consumes (outside-in: the consumer defines them, DESIGN 2/4).

PyObjC edge adapters (K5 reader, K6 observers, K7 guards) and NATS (K9 publisher) implement
these; K1 builds and tests ``CaptureService`` against in-memory fakes only. Shapes that
match the gate's ports (``Scrubber``, ``Clock``) are declared again here on purpose: each
consumer owns its own view (ISP), so neither side's change ripples into the other.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from seesaw.contracts.models import AxHealth, TextSource


@dataclass(frozen=True, slots=True)
class AppInfo:
    """A running GUI app, as NSWorkspace reports it (K6)."""

    pid: int
    bundle_id: str
    name: str


class AxNode(Protocol):
    """Read-only, bounded, timeout-aware view of one AX element (DESIGN 4).

    ``attr`` returns None on timeout or unsupported attributes and never raises; a node with
    ``is_secure`` set never returns its ``AXValue`` (enforced by the real reader, K5).
    """

    @property
    def role(self) -> str | None: ...
    @property
    def subrole(self) -> str | None: ...
    @property
    def is_secure(self) -> bool: ...

    def attr(self, name: str) -> object | None: ...
    def children(self, limit: int) -> Sequence[AxNode]: ...


class AxReader(Protocol):
    """What adapters (and the secure-field guard) may ask of the AX tree. K5 adds budgets."""

    def app(self, pid: int) -> AxNode: ...
    def focused_window(self, pid: int) -> AxNode | None: ...
    def focused_element(self, pid: int) -> AxNode | None: ...
    def set_attr(self, node: AxNode, name: str, value: object) -> bool: ...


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
    """Per-pid AX observers (K6). Attach/detach may block on the target app; K6 runs them on
    the worker with a messaging timeout and quarantines on failure."""

    def attach(self, pid: int) -> None: ...
    def detach(self, pid: int) -> None: ...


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
