"""K5 contract suite: ONE set of tests for every ``AxReader`` the capture pipeline runs with.

Worlds:

- ``port_fake``: ``ax_fakes.FakeAxReader``, the fake every adapter test uses.
- ``reader_fake_api``: the real ``BoundedAxReader`` over the recording ``FakeAxApi`` (CI).
- ``reader_pyobjc_live``: the real ``BoundedAxReader`` over PyObjC against a private
  TextEdit instance (``ax_live``: opt-in, needs the Accessibility grant). Its secure world
  (K7) is a real password field, ``scripts/secure_field_window.py``.

Each world shows a TextEdit-shaped app: a window titled ``TITLE`` whose focused text area
holds ``TEXT``. Two contracts do not apply to the port fake, which is hostile on purpose
(it ignores ``limit`` and does not protect secure nodes, so the adapters' own checks are
tested); they are skipped there with that reason, not weakened.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from ax_fakes import FakeAxReader, FakeNode, text_area, window
from fake_ax_api import textedit_like

from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.axreader import AxFrames
from seesaw.capture.ports import TIMED_OUT, AxReader

TEXT = "SeeSaw K5 contract probe: hello from TextEdit"
PID = 4242
CALL_S = 0.1
DEADLINE_S = 0.4


@dataclass
class World:
    name: str
    readers: Callable[[], AxReader]
    pid: int
    title: str
    hang: Callable[[], AbstractContextManager[None]]
    now: Callable[[], float]
    slack_s: float = 1e-6
    """Timing slack on top of the bounds (float rounding for fake clocks)."""
    limits_children: bool = True
    secure: Callable[[], tuple[AxReader, int, Callable[[], list[str]]]] | None = None
    """A world whose focused element is a secure field: (reader, pid, value reads made)."""


def _port_fake(title: str) -> World:
    win = window(title, document=f"file:///tmp/{title}")
    el = text_area(value=TEXT)
    el.attrs["AXFocused"] = True
    win.kids = [el]
    reader = FakeAxReader(window=win, element=el)

    @contextmanager
    def hang() -> Iterator[None]:
        saved = reader.window, reader.element
        reader.window = reader.element = TIMED_OUT
        try:
            yield
        finally:
            reader.window, reader.element = saved

    return World(
        name="port_fake",
        readers=lambda: reader,
        pid=PID,
        title=title,
        hang=hang,
        now=time.monotonic,
        limits_children=False,
    )


def _fake_api(title: str) -> World:
    api, _, _ = textedit_like(PID, title=title, text=TEXT)
    readers = AxFrames(api, clock=api.clock).reader

    @contextmanager
    def hang() -> Iterator[None]:
        app = api.apps[PID]
        app.hung = True
        try:
            yield
        finally:
            app.hung = False

    def secure() -> tuple[AxReader, int, Callable[[], list[str]]]:
        sapi, _, field = textedit_like(PID, secure=True)
        return (
            AxFrames(sapi, clock=sapi.clock).reader(),
            PID,
            lambda: sapi.reads_of(field),
        )

    return World(
        name="reader_fake_api",
        readers=readers,
        pid=PID,
        title=title,
        hang=hang,
        now=api.clock,
        secure=secure,
    )


@pytest.fixture(scope="module")
def live_textedit(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[int, str]]:
    from ax_live import textedit

    path: Path = tmp_path_factory.mktemp("k5") / "seesaw-k5-contract.txt"
    path.write_text(TEXT + "\n", encoding="utf-8")
    with textedit(path) as pid:
        yield pid, path.name


def _live(pid: int, title: str, request: pytest.FixtureRequest) -> World:
    from ax_live import stopped

    from seesaw.capture.pyobjc_ax import ax_frames

    def secure() -> tuple[AxReader, int, Callable[[], list[str]]]:
        """K7: a real password field (``scripts/secure_field_window.py``), read through a
        recording API, so the test proves its value was never requested over IPC."""
        spid = request.getfixturevalue("live_password")
        from ax_live import RecordingApi

        api = RecordingApi()
        return AxFrames(api).reader(), spid, lambda: list(api.names)

    return World(
        name="reader_pyobjc_live",
        readers=ax_frames().reader,
        pid=pid,
        title=title,
        hang=lambda: stopped(pid),
        now=time.monotonic,
        slack_s=0.15,
        secure=secure,
    )


@pytest.fixture(scope="module")
def live_password() -> Iterator[int]:
    from ax_live import password_window

    with password_window() as pid:
        yield pid


@pytest.fixture(
    params=[
        "port_fake",
        "reader_fake_api",
        pytest.param("reader_pyobjc_live", marks=pytest.mark.ax_live),
    ]
)
def world(request: pytest.FixtureRequest) -> World:
    title = "seesaw-k5-contract.txt"
    if request.param == "port_fake":
        return _port_fake(title)
    if request.param == "reader_fake_api":
        return _fake_api(title)
    pid, name = request.getfixturevalue("live_textedit")
    return _live(pid, name, request)


def node(x: object) -> FakeNode:
    """Narrow a reader result to a node (FakeNode stands in for the AxNode type here)."""
    assert x is not None
    assert x is not TIMED_OUT
    assert hasattr(x, "attr")
    return x  # type: ignore[return-value]


# --- the contract ----------------------------------------------------------------------------


def test_app_node_is_the_application(world: World) -> None:
    assert world.readers().app(world.pid).role == "AXApplication"


def test_focused_window_title_is_a_plain_str(world: World) -> None:
    title = node(world.readers().focused_window(world.pid)).attr("AXTitle")
    assert type(title) is str
    assert title == world.title


def test_document_is_a_plain_str(world: World) -> None:
    doc = node(world.readers().focused_window(world.pid)).attr("AXDocument")
    assert type(doc) is str
    assert doc.startswith("file://")
    assert doc.endswith(world.title)


def test_focused_element_value_is_a_plain_str(world: World) -> None:
    el = node(world.readers().focused_element(world.pid))
    assert el.role == "AXTextArea"
    assert not el.is_secure
    value = el.attr("AXValue")
    assert type(value) is str
    assert TEXT in value


def test_missing_attribute_is_none_not_an_error(world: World) -> None:
    win = node(world.readers().focused_window(world.pid))
    assert win.attr("AXSeeSawNoSuchAttribute") is None


def test_focused_flag_is_a_python_bool(world: World) -> None:
    el = node(world.readers().focused_element(world.pid))
    assert el.attr("AXFocused") is True


def test_children_are_nodes_within_the_limit(world: World) -> None:
    if not world.limits_children:
        pytest.skip("the port fake ignores limit on purpose (hostile to adapters)")
    win = node(world.readers().focused_window(world.pid))
    kids = win.children(1)
    assert kids is not TIMED_OUT
    assert len(kids) <= 1
    for kid in kids:
        assert kid.role is None or type(kid.role) is str


def test_generic_adapter_reads_the_app(world: World) -> None:
    ex = default_registry()("com.apple.TextEdit").extract(world.readers(), world.pid)
    assert ex is not None
    assert not ex.unsupported_browser, ex.reasons
    assert ex.health == "ok", ex.reasons
    assert ex.title == world.title
    assert ex.text is not None
    assert TEXT in ex.text


def test_hung_app_answers_timed_out_within_bounds(world: World) -> None:
    with world.hang():
        reader = world.readers()
        t0 = world.now()
        assert reader.focused_window(world.pid) is TIMED_OUT
        assert world.now() - t0 <= CALL_S + world.slack_s

        t0 = world.now()
        ex = default_registry()("com.apple.TextEdit").extract(world.readers(), world.pid)
        elapsed = world.now() - t0
    assert ex is not None
    assert ex.health == "timeout"
    assert (ex.title, ex.text) == (None, None)
    assert elapsed <= DEADLINE_S + CALL_S + world.slack_s
    # and the app answers again once it resumes
    title = node(world.readers().focused_window(world.pid)).attr("AXTitle")
    assert title == world.title


def test_secure_value_is_never_requested(world: World) -> None:
    if world.secure is None:
        pytest.skip("the port fake does not protect secure nodes on purpose")
    reader, pid, reads = world.secure()
    el = node(reader.focused_element(pid))
    assert el.is_secure
    for name in ("AXValue", "AXSelectedText", "AXText"):
        assert el.attr(name) is None
    assert reads() == ["AXRole", "AXSubrole"]
