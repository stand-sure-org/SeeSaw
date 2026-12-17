"""What ``seesaw doctor`` needs from the machine, as it needs it (ISP: the doctor defines
these; ``probes`` and ``bus`` implement them; the tests pass fakes).

Every probe is read-only. The NATS port has no publish and no request method at all: the
doctor subscribes and reads stream and consumer info, nothing else (it must never send a raw
event, or anything on capture subjects).
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from seesaw.nats.accounts import User
from seesaw.nats.provision import Finding


@dataclass(frozen=True, slots=True)
class Signature:
    """``codesign`` on the installed bundle."""

    identifier: str | None
    authority: tuple[str, ...]
    """Leaf first, as ``codesign -dv`` lists them."""
    team_id: str | None
    adhoc: bool
    runtime: bool
    """Hardened runtime (``flags=...(runtime)``)."""
    requirement: str | None
    """The designated requirement (``codesign -d -r-``)."""
    entitlements: Mapping[str, object]
    verified: bool
    """``codesign --verify --deep --strict``."""
    verify_detail: str


class CodeSigning(Protocol):
    def inspect(self, app: Path) -> Signature: ...


@dataclass(frozen=True, slots=True)
class AgentState:
    """``launchctl print gui/<uid>/<label>``."""

    loaded: bool
    state: str | None
    pid: int | None
    runs: int | None
    last_exit: str | None
    """As launchd prints it: a number, or ``(never exited)``."""


class Launchd(Protocol):
    def state(self, label: str) -> AgentState: ...


@dataclass(frozen=True, slots=True)
class SigningPrereqs:
    """S1 findings: the Developer ID G2 intermediate in a keychain, and no user-domain
    trust override on the Developer ID leaf (it broke codesign with errSecInternalComponent)."""

    g2_intermediate: bool
    leaf_trust_override: bool


class Keychain(Protocol):
    def prereqs(self) -> SigningPrereqs: ...


@dataclass(frozen=True, slots=True)
class SecureInputState:
    """System-wide, so the terminal's view is the session's: ``on`` None means unknown."""

    on: bool | None
    pid: int | None
    process: str | None


class SecureInputProbe(Protocol):
    def state(self) -> SecureInputState: ...


class Sidecar(Protocol):
    """The second opinion's model (julia-eval DESIGN 9.3.1). Raises with a message fit to show."""

    def locked_model(self) -> str:
        """The installed model's alias, once its file matches the locked sha256."""
        ...

    def served_model(self, url: str) -> str:
        """The alias the running server gives itself. Asks for its model list, nothing more."""
        ...


class Bus(Protocol):
    """A NATS connection, read-only by construction (no publish, no request)."""

    async def heartbeats(self, subjects: Sequence[str], wait_s: float) -> dict[str, Any]:
        """The latest document per subject seen within ``wait_s`` (returns early once every
        subject has one)."""
        ...

    async def topology(self) -> list[Finding]: ...

    async def close(self) -> None: ...


BusConnector = Callable[[User, str], Coroutine[Any, Any, Bus]]
"""Log in as the user with the password; raises if the server refuses or is not there."""

SecretSource = Callable[[str, str | None], str]
"""(secret name, ``[secrets] fnox`` path or None) -> the value from ``fnox get``, run as the
LaunchAgent would (from ``/``); raises ``seesaw.fnox.PasswordUnavailable``. The doctor asks
it only for a secret that is not already in its environment."""
