"""In-memory stand-ins for the capture pipeline's ports (K1).

``FakeReader`` records every call so tests can prove "zero reader calls" (denylist, secure
input). ``FakeAdapter`` returns a queued ``Extraction`` and can run a hook during ``extract``
to flip a guard mid-extraction, as secure input can turn on during the 400 ms deadline.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from seesaw.capture.ports import AdapterResolver, AppInfo, AxNode, AxReader, Extraction
from seesaw.capture.service import CaptureConfig, CaptureService
from seesaw.privacy.denylist import Denylist

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class FakeClock:
    def __init__(self, start_ms: int = 1796290000000) -> None:
        self.wall_ms = start_ms
        self.mono_ms = 0.0

    def now_ms(self) -> int:
        return self.wall_ms

    def monotonic_ms(self) -> float:
        return self.mono_ms

    def advance(self, ms: float) -> None:
        self.mono_ms += ms
        self.wall_ms += int(ms)


class FakeReader:
    """Records calls; returns nothing useful (adapters under test are fakes too)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def app(self, pid: int) -> AxNode:
        self.calls.append(("app", pid))
        raise LookupError("fake reader has no tree")

    def focused_window(self, pid: int) -> AxNode | None:
        self.calls.append(("focused_window", pid))
        return None

    def focused_element(self, pid: int) -> AxNode | None:
        self.calls.append(("focused_element", pid))
        return None

    def set_attr(self, node: AxNode, name: str, value: object) -> bool:
        self.calls.append(("set_attr", 0))
        return False


def extraction(**overrides: Any) -> Extraction:
    base: dict[str, Any] = {
        "title": "npm test",
        "document": None,
        "url": None,
        "text": "FAIL src/auth.test.ts",
        "text_source": "terminal_tail",
        "truncated": False,
        "health": "ok",
        "reasons": (),
        "nodes_visited": 3,
        "private": False,
    }
    base.update(overrides)
    return Extraction(**base)


@dataclass
class FakeAdapter:
    adapter_id: str = "fake"
    version: str = "1.0.0"
    result: Extraction | None = field(default_factory=extraction)
    during_extract: Callable[[], None] | None = None
    raises: BaseException | None = None
    prepared: list[int] = field(default_factory=list)
    extracted: list[int] = field(default_factory=list)
    readers: list[tuple[str, AxReader]] = field(default_factory=list)

    def prepare(self, reader: AxReader, pid: int) -> None:
        self.prepared.append(pid)
        self.readers.append(("prepare", reader))
        reader.focused_window(pid)  # real adapters touch the tree here (Chromium wake)

    def extract(self, reader: AxReader, pid: int) -> Extraction | None:
        self.extracted.append(pid)
        self.readers.append(("extract", reader))
        reader.focused_element(pid)
        if self.during_extract is not None:
            self.during_extract()
        if self.raises is not None:
            raise self.raises
        return self.result


class FakeObservers:
    def __init__(self) -> None:
        self.attached: list[int] = []
        self.detached: list[int] = []
        self.gone: list[int] = []
        """Pids detached with ``gone=True`` (no IPC to the app: terminated, trust revoked)."""

    def attach(self, pid: int) -> None:
        self.attached.append(pid)

    def detach(self, pid: int, *, gone: bool = False) -> None:
        self.detached.append(pid)
        if gone:
            self.gone.append(pid)


class FakePublisher:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[str, bytes, str]] = []
        self.fail = fail

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        if self.fail:
            raise ConnectionError("no route")
        self.sent.append((subject, data, msg_id))


class PassScrubber:
    """Returns its input unchanged: proves the builder's own UTF-8 guard."""

    version = "fake-1"

    def scrub(self, value: str) -> tuple[str, Mapping[str, int]]:
        return value, {}


class RaisingScrubber:
    version = "fake-1"

    def __init__(self, on: str | None = None) -> None:
        self.on = on
        """Raise only when the value contains this marker (None: always)."""

    def scrub(self, value: str) -> tuple[str, Mapping[str, int]]:
        if self.on is None or self.on in value:
            raise RuntimeError("scrubber blew up")
        return value, {}


class Guard:
    """A mutable predicate: ``Guard()()`` is False until ``.on = True``."""

    def __init__(self, on: bool = False) -> None:
        self.on = on
        self.checks = 0
        self.args: list[tuple[object, ...]] = []

    def __call__(self, *args: object) -> bool:
        self.checks += 1
        self.args.append(args)
        return self.on


def ulid(n: int) -> str:
    tail = ""
    for _ in range(20):
        n, r = divmod(n, 32)
        tail = _CROCKFORD[r] + tail
    return "01M8XK" + tail


class Ids:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self, ts_ms: int) -> str:
        self.n += 1
        return ulid(self.n)


TERMINAL = AppInfo(pid=4242, bundle_id="com.mitchellh.ghostty", name="Ghostty")
KEYCHAIN = AppInfo(pid=666, bundle_id="com.apple.keychainaccess", name="Keychain Access")


@dataclass
class Rig:
    service: CaptureService
    clock: FakeClock
    reader: Any
    adapter: FakeAdapter
    observers: FakeObservers
    secure_input: Guard
    secure_field: Guard


def rig(
    *,
    adapter: FakeAdapter | None = None,
    scrubber: Any = None,
    config: CaptureConfig | None = None,
    denylist: Denylist | None = None,
    reader: AxReader | None = None,
    resolver: AdapterResolver | None = None,
    frames: Callable[[], Any] | None = None,
    secure_field: Callable[[AxReader, int], bool] | None = None,
    trusted: Callable[[], bool] | None = None,
    trust_probe: Callable[[int], str] | None = None,
    crops: Callable[[Any], None] | None = None,
    window_of: Callable[[AxReader, int], int | None] | None = None,
    on_published: Callable[[str], None] | None = None,
) -> Rig:
    """``reader`` and ``resolver`` swap in K2's fake AX trees and the real registry."""
    clock = FakeClock()
    reader = reader or FakeReader()
    adapter = adapter or FakeAdapter()
    observers = FakeObservers()
    secure_input = Guard()
    secure_field = secure_field or Guard()
    service = CaptureService(
        reader=reader,
        adapters=resolver or (lambda bundle_id: adapter),
        observers=observers,
        scrubber=scrubber or PassScrubber(),
        clock=clock,
        secure_input=secure_input,
        secure_field=secure_field,
        new_id=Ids(),
        denylist=denylist or Denylist.default(),
        config=config or CaptureConfig(),
        frames=frames,
        trusted=trusted,
        trust_probe=trust_probe,
        crops=crops,
        window_of=window_of,
        on_published=on_published,
    )
    return Rig(service, clock, reader, adapter, observers, secure_input, secure_field)
