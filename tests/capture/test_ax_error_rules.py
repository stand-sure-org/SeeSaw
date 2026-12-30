"""Issue #28 (owner decision 2026-12-08): which fast AX errors still fail closed.

The owner's ``k6_bench.py observe`` run found Finder, Activity Monitor and Reminders
publishing nothing: one node's ``AXSubrole`` (or a Chrome PWA window's ``AXTitle``) answered
``kAXErrorFailure`` (-25200) in under 1 ms, and the generic adapter's web-area proof failed
closed on it. The decision:

**May publish.** A node whose ``AXRole`` read succeeded, whose role is not ``AXWebArea`` and
cannot take text input: a -25200/-25202 on an optional attribute (``AXSubrole``,
``AXTitle``, ``AXDescription``, ...) leaves just that attribute out.

**Still fails closed** (the frame is dropped):
- an error on the ``AXRole`` read itself;
- an error anywhere on the parent chain;
- any ``AXChildren`` error, on any role;
- an ``AXSubrole`` error on a text-input role (``AXTextField``, ``AXTextArea``,
  ``AXComboBox``, ``AXSearchField``); the value is never read. It is counted by cause
  (``ax_error`` for a fast error), not as ``secure_field`` (the K6 amendment governs).

Not in the decision, kept strict on purpose: the focus attributes of the app, and the
browser adapter's private-window reads (an unreadable window title still counts as
private there). Everything runs the real reader over the recording fake API.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fake_ax_api import FakeAxApi, FakeEl, textedit_like
from test_quarantine import PID, frame, k6_rig, published

from seesaw.capture.axreader import (
    AX_ATTRIBUTE_UNSUPPORTED,
    AX_CANNOT_COMPLETE,
    AX_FAILURE,
    AX_ILLEGAL_ARGUMENT,
    AX_INVALID_ELEMENT,
    AxFrames,
    BoundedAxReader,
)
from seesaw.capture.ports import TIMED_OUT, AppInfo

FAST = [AX_FAILURE, AX_INVALID_ELEMENT]
MAY_PUBLISH = ["AXStaticText", "AXCell", "AXRow", "AXButton", "AXOutline", "AXImage", "AXGroup"]
TEXT_INPUT = ["AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"]
VALUE_READS = frozenset({"AXValue", "AXSelectedText", "AXText"})


def reader(api: FakeAxApi) -> BoundedAxReader:
    return AxFrames(api, clock=api.clock).reader()


def odd_kid(api: FakeAxApi, window: FakeEl, role: str | None, errors: dict[str, int]) -> FakeEl:
    """Turn the window's last child into ``role`` with ``errors``."""
    kids = window.kids
    assert isinstance(kids, list)
    el = kids[-1]
    el.role = role
    el.attrs["AXTitle"] = "odd"
    el.attrs["AXValue"] = "synthetic-value"
    el.attrs["AXSelectedText"] = "synthetic-selection"
    el.errors = errors
    return el


def body(sent: list[tuple[str, bytes, str]]) -> dict[str, Any]:
    ((_, data, _),) = sent
    doc = json.loads(data)
    assert isinstance(doc, dict)
    return doc


def value_reads(api: FakeAxApi, el: FakeEl) -> set[str]:
    return set(api.reads_of(el)) & VALUE_READS


# --- the reader --------------------------------------------------------------------------------


@pytest.mark.parametrize("role", MAY_PUBLISH)
@pytest.mark.parametrize("code", FAST)
def test_a_subrole_error_on_a_node_that_cannot_take_text_leaves_the_subrole_out(
    role: str, code: int
) -> None:
    api, window, _ = textedit_like(PID)
    odd_kid(api, window, role, {"AXSubrole": code})
    r = reader(api)
    win = r.focused_window(PID)
    kids = win.children(20)  # type: ignore[union-attr]
    assert kids is not TIMED_OUT
    odd = kids[-1]  # the odd kid is the window's last child
    assert odd.role == role
    assert odd.subrole is None
    assert not odd.is_secure
    assert not r.timed_out
    assert r.causes == set()
    assert r.error_code is None


@pytest.mark.parametrize("role", MAY_PUBLISH)
@pytest.mark.parametrize("code", FAST)
@pytest.mark.parametrize("name", ["AXTitle", "AXDescription", "AXHelp", "AXValue"])
def test_an_optional_attribute_error_leaves_it_out_and_attr_stays_strict(
    role: str, code: int, name: str
) -> None:
    api, window, _ = textedit_like(PID)
    odd_kid(api, window, role, {name: code})
    win = reader(api).focused_window(PID)
    kids = win.children(20)  # type: ignore[union-attr]
    assert kids is not TIMED_OUT
    odd = kids[-1]  # the odd kid is the window's last child
    assert odd.role == role
    assert odd.optional_attr(name) is None
    assert odd.attr(name) is TIMED_OUT  # only the caller that can do without opts in


@pytest.mark.parametrize("role", [*TEXT_INPUT, "AXWebArea", None])
@pytest.mark.parametrize("code", FAST)
def test_a_subrole_error_on_a_text_input_web_area_or_unknown_role_fails_closed(
    role: str | None, code: int
) -> None:
    api, window, _ = textedit_like(PID)
    el = odd_kid(api, window, role, {"AXSubrole": code})
    r = reader(api)
    assert r.focused_window(PID).children(20) is TIMED_OUT  # type: ignore[union-attr]
    assert r.causes == {"ax_error"}
    assert r.error_code == code
    assert value_reads(api, el) == set()
    assert api.reads_of(el) == ["AXRole", "AXSubrole"]


@pytest.mark.parametrize("role", [*TEXT_INPUT, "AXWebArea"])
def test_an_optional_attribute_of_a_text_input_or_web_area_is_still_strict(role: str) -> None:
    api, window, _ = textedit_like(PID)
    odd_kid(api, window, role, {"AXTitle": AX_FAILURE, "AXDescription": AX_FAILURE})
    kids = reader(api).focused_window(PID).children(20)  # type: ignore[union-attr]
    assert kids is not TIMED_OUT
    odd = kids[-1]  # the odd kid is the window's last child
    assert odd.role == role
    assert odd.optional_attr("AXDescription") is TIMED_OUT


@pytest.mark.parametrize(
    "code", [AX_CANNOT_COMPLETE, AX_ILLEGAL_ARGUMENT, AX_ATTRIBUTE_UNSUPPORTED]
)
def test_only_the_two_fast_errors_are_left_out(code: int) -> None:
    """-25204 (no answer in time) and any other error stay ``TIMED_OUT``; -25205 (absent)
    was always ``None``."""
    api, window, _ = textedit_like(PID)
    odd_kid(api, window, "AXStaticText", {"AXSubrole": code, "AXDescription": code})
    r = reader(api)
    kids = r.focused_window(PID).children(20)  # type: ignore[union-attr]
    if code == AX_ATTRIBUTE_UNSUPPORTED:
        assert kids is not TIMED_OUT
        odd = kids[-1]  # the odd kid is the window's last child
        assert odd.role == "AXStaticText"
        assert odd.optional_attr("AXDescription") is None
        return
    assert kids is TIMED_OUT


@pytest.mark.parametrize("code", FAST)
def test_a_role_error_fails_closed_on_every_path(code: int) -> None:
    api, window, field = textedit_like(PID)
    odd_kid(api, window, "AXStaticText", {"AXRole": code})
    assert reader(api).focused_window(PID).children(20) is TIMED_OUT  # type: ignore[union-attr]
    field.errors = {"AXRole": code}
    assert reader(api).focused_element(PID) is TIMED_OUT


@pytest.mark.parametrize("code", FAST)
@pytest.mark.parametrize("role", ["AXGroup", "AXStaticText", "AXScrollArea"])
def test_any_children_error_fails_closed(code: int, role: str) -> None:
    api, window, _ = textedit_like(PID)
    el = odd_kid(api, window, role, {})
    el.kids = [FakeEl(role="AXStaticText", attrs={"AXValue": "x"})]
    el.errors = {"AXChildren": code}
    kids = reader(api).focused_window(PID).children(20)  # type: ignore[union-attr]
    assert kids is not TIMED_OUT
    odd = kids[-1]  # the odd kid is the window's last child
    assert odd.role == role
    assert odd.children(10) is TIMED_OUT


@pytest.mark.parametrize("code", FAST)
def test_a_parent_is_made_strictly(code: int) -> None:
    """The parent chain: a node reached through ``AXParent`` whose subrole errors is
    ``TIMED_OUT``, even where the same node reached as a child would not be."""
    api, _, field = textedit_like(PID)
    scroll = field.attrs["AXParent"]
    assert isinstance(scroll, FakeEl)
    scroll.errors = {"AXSubrole": code}
    el = reader(api).focused_element(PID)
    assert el is not None
    assert el is not TIMED_OUT
    assert el.attr("AXParent") is TIMED_OUT
    assert el.optional_attr("AXParent") is TIMED_OUT
    kids = reader(api).focused_window(PID).children(20)  # type: ignore[union-attr]
    assert kids is not TIMED_OUT  # as a child, the scroll area may publish


@pytest.mark.parametrize("code", FAST)
@pytest.mark.parametrize("name", ["AXFocusedUIElement", "AXFocusedWindow"])
def test_the_focus_attributes_stay_strict(code: int, name: str) -> None:
    api, _, _ = textedit_like(PID)
    api.apps[PID].errors = {name: code}
    r = reader(api)
    app = r.app(PID)
    assert app.optional_attr(name) is TIMED_OUT
    assert (r.focused_element if name == "AXFocusedUIElement" else r.focused_window)(
        PID
    ) is TIMED_OUT


# --- the pipeline -------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["AXStaticText", "AXCell", "AXRow"])
@pytest.mark.parametrize("code", FAST)
async def test_the_finder_shape_now_publishes(role: str, code: int) -> None:
    """One node in the window's subtree answers -25200/-25202 for ``AXSubrole``: the scan
    still proves there is no web area, and the frame is published."""
    api, window, _ = textedit_like(PID, title="notes.txt", text="hello")
    odd_kid(api, window, role, {"AXSubrole": code})
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    counters = r.service.counters()
    assert (counters["ax_error"], counters["ax_timeout"], counters["unsupported_browser"]) == (
        0,
        0,
        0,
    )
    doc = body(await published(r))
    assert doc["window"]["title"] == "notes.txt"
    assert doc["text"]["value"] == "hello"


@pytest.mark.parametrize("code", FAST)
async def test_a_window_title_error_publishes_without_the_title(code: int) -> None:
    api, window, _ = textedit_like(PID, title="notes.txt", text="hello")
    window.errors = {"AXTitle": code}
    r = k6_rig(api)
    frame(r)
    doc = body(await published(r))
    assert doc["window"].get("title") is None
    assert doc["text"]["value"] == "hello"


@pytest.mark.parametrize("code", FAST)
async def test_a_group_with_a_children_error_is_dropped(code: int) -> None:
    api, window, _ = textedit_like(PID)
    group = odd_kid(api, window, "AXGroup", {"AXChildren": code})
    group.kids = [FakeEl(role="AXStaticText")]
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    assert r.service.counters()["ax_error"] == 1
    assert r.service.quarantined() == frozenset()
    assert await published(r) == []


@pytest.mark.parametrize("role", TEXT_INPUT)
@pytest.mark.parametrize("code", FAST)
async def test_a_text_input_with_a_subrole_error_is_dropped_and_never_read(
    role: str, code: int
) -> None:
    """In the scan and as the focus. Counted by cause (``ax_error``), never as
    ``secure_field``: no secure field was seen."""
    api, window, _ = textedit_like(PID)
    el = odd_kid(api, window, role, {"AXSubrole": code})
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    api.apps[PID].attrs["AXFocusedUIElement"] = el
    frame(r)
    counters = r.service.counters()
    assert (counters["ax_error"], counters["secure_field"], counters["quarantine"]) == (2, 0, 0)
    assert await published(r) == []
    assert value_reads(api, el) == set()


@pytest.mark.parametrize("code", FAST)
async def test_a_role_error_is_dropped(code: int) -> None:
    api, window, _ = textedit_like(PID)
    odd_kid(api, window, "AXStaticText", {"AXRole": code})
    r = k6_rig(api)
    frame(r)
    assert r.service.counters()["ax_error"] == 1
    assert await published(r) == []


def web_page_app(
    *, code: int | None = None, where: str = ""
) -> tuple[FakeAxApi, dict[str, FakeEl]]:
    """window > scroll (AXScrollArea) > web (AXWebArea) > group (AXGroup) > text, focused
    on ``text``; ``where`` names the node that answers ``code`` (``where`` = ``node.attr``)."""
    text = FakeEl(role="AXStaticText", attrs={"AXValue": "page text", "AXFocused": True})
    group = FakeEl(role="AXGroup", kids=[text], name="group")
    web = FakeEl(role="AXWebArea", kids=[group], attrs={"AXURL": "https://example.test/"})
    scroll = FakeEl(role="AXScrollArea", kids=[web], name="scroll")
    window = FakeEl(
        role="AXWindow", subrole="AXStandardWindow", attrs={"AXTitle": "page"}, kids=[scroll]
    )
    app = FakeEl(
        role="AXApplication", attrs={"AXFocusedWindow": window, "AXFocusedUIElement": text}
    )
    text.attrs["AXParent"] = group
    group.attrs["AXParent"] = web
    web.attrs["AXParent"] = scroll
    scroll.attrs["AXParent"] = window
    window.attrs["AXParent"] = app
    nodes = {"text": text, "group": group, "web": web, "scroll": scroll, "window": window}
    if code is not None:
        name, attr = where.split(".")
        nodes[name].errors = {attr: code}
    return FakeAxApi(apps={PID: app}), nodes


@pytest.mark.parametrize(
    "where",
    ["group.AXParent", "group.AXSubrole", "web.AXSubrole", "text.AXParent", "scroll.AXChildren"],
)
@pytest.mark.parametrize("code", FAST)
async def test_an_error_on_the_path_to_a_web_area_is_dropped(where: str, code: int) -> None:
    api, nodes = web_page_app(code=code, where=where)
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    counters = r.service.counters()
    assert counters["ax_error"] + counters["unsupported_browser"] == 1
    assert await published(r) == []
    assert value_reads(api, nodes["text"]) == set()


@pytest.mark.parametrize("where", ["parent.AXSubrole", "parent.AXParent", "focus.AXParent"])
@pytest.mark.parametrize("code", FAST)
async def test_an_error_on_the_parent_chain_drops_a_frame_the_scan_would_pass(
    where: str, code: int
) -> None:
    """No web area anywhere. The focus's parent (an ``AXGroup``) answers an error for its
    subrole, or a link of the chain answers an error for ``AXParent``. Reached as a child the
    group may publish, and the window scan proves there is no web area; on the parent chain
    it fails closed anyway."""
    api, _, field = textedit_like(PID)
    parent = field.attrs["AXParent"]
    assert isinstance(parent, FakeEl)
    parent.role = "AXGroup"
    target, attr = where.split(".")
    (parent if target == "parent" else field).errors = {attr: code}
    r = k6_rig(api, quarantine_after=1)
    frame(r)
    assert r.service.counters()["ax_error"] == 1
    assert await published(r) == []


def mail_like(*, row_errors: int = AX_FAILURE) -> tuple[FakeAxApi, dict[str, FakeEl]]:
    """Mail's main window: a split group holding the mailbox outline (rows, some answering
    an error for ``AXSubrole``, as Mail's did) and the message pane, an ``AXWebArea`` under
    ``AXScrollArea``/``AXGroup``. The focus is a message row."""
    rows = [FakeEl(role="AXRow", attrs={"AXTitle": f"row {i}"}, name=f"row{i}") for i in range(4)]
    for row in rows[::2]:
        row.errors = {"AXSubrole": row_errors}
    outline = FakeEl(role="AXOutline", kids=rows, name="outline")
    list_scroll = FakeEl(role="AXScrollArea", kids=[outline], name="list")
    body_text = FakeEl(role="AXStaticText", attrs={"AXValue": "message body"}, name="body")
    web = FakeEl(role="AXWebArea", kids=[body_text], name="web")
    pane_group = FakeEl(role="AXGroup", kids=[web], name="pane")
    pane = FakeEl(role="AXScrollArea", kids=[pane_group], name="pane-scroll")
    split = FakeEl(role="AXSplitGroup", kids=[list_scroll, pane], name="split")
    window = FakeEl(
        role="AXWindow", subrole="AXStandardWindow", attrs={"AXTitle": "Inbox"}, kids=[split]
    )
    app = FakeEl(role="AXApplication", attrs={"AXFocusedWindow": window})
    app.attrs["AXFocusedUIElement"] = rows[1]
    for parent in (window, split, list_scroll, outline, pane, pane_group, web):
        kids = parent.kids
        assert isinstance(kids, list)
        for kid in kids:
            kid.attrs["AXParent"] = parent
    window.attrs["AXParent"] = app
    return FakeAxApi(apps={PID: app}), {"body": body_text, "web": web, "row": rows[1]}


async def test_a_mail_shaped_window_is_dropped_as_unsupported_browser() -> None:
    api, nodes = mail_like()
    r = k6_rig(api, quarantine_after=1)
    r.service.on_launch(AppInfo(PID, "com.apple.mail", "Mail"))
    frame(r)
    counters = r.service.counters()
    assert counters["unsupported_browser"] == 1
    assert counters["ax_error"] == 0
    assert await published(r) == []
    assert value_reads(api, nodes["body"]) == set()
    assert api.reads_of(nodes["web"]) == ["AXRole", "AXSubrole"]


async def test_a_pwa_shaped_window_with_a_title_error_is_unsupported_browser() -> None:
    """The Chrome PWA (``com.google.Chrome.app.*``, unrouted, so generic): its window
    ``AXTitle`` answered -25200. The title is left out, the scan finds the web area."""
    api, _ = web_page_app(code=AX_FAILURE, where="window.AXTitle")
    r = k6_rig(api)
    r.service.on_launch(AppInfo(PID, "com.google.Chrome.app.example", "Example"))
    frame(r)
    counters = r.service.counters()
    assert counters["unsupported_browser"] == 1
    assert counters["ax_error"] == 0
    assert await published(r) == []


CHROME_APP = "com.google.Chrome.app.iclpmlnembjacejeakihmcahmdoobmnl"


@pytest.mark.parametrize("code", FAST)
async def test_an_installed_chrome_app_publishes_without_its_window_title(code: int) -> None:
    """Owner, 2026-12-30. Its window answers -25200 for ``AXTitle``; the page's own title
    stands in for it."""
    api, nodes = web_page_app(code=code, where="window.AXTitle")
    nodes["web"].attrs["AXTitle"] = "The page"
    r = k6_rig(api)
    r.service.on_launch(AppInfo(PID, CHROME_APP, "Example"))
    frame(r)
    assert r.service.counters()["ax_error"] == 0
    assert json.dumps("The page") in json.dumps(body(await published(r)))
    assert value_reads(api, nodes["text"])


async def test_an_installed_chrome_app_whose_page_refuses_its_title_drops() -> None:
    """A web area's errors stay strict (issue #28), here as everywhere."""
    api, nodes = web_page_app(code=AX_FAILURE, where="window.AXTitle")
    nodes["web"].errors = {"AXTitle": AX_FAILURE}
    r = k6_rig(api)
    r.service.on_launch(AppInfo(PID, CHROME_APP, "Example"))
    frame(r)
    assert r.service.counters()["ax_error"] == 1
    assert await published(r) == []


async def test_an_installed_chrome_app_still_needs_its_marker_attribute() -> None:
    api, _ = web_page_app(code=AX_FAILURE, where="window.AXIdentifier")
    r = k6_rig(api)
    r.service.on_launch(AppInfo(PID, CHROME_APP, "Example"))
    frame(r)
    assert r.service.counters()["private_window"] == 1
    assert await published(r) == []


@pytest.mark.parametrize("attribute", ["AXTitle", "AXIdentifier"])
async def test_the_browser_adapter_still_counts_an_unreadable_window_as_private(
    attribute: str,
) -> None:
    """Not loosened (outside the decision): in Chrome an error on the window's title or
    marker attribute must not let a possibly private window publish its URL or text."""
    api, nodes = web_page_app(code=AX_FAILURE, where=f"window.{attribute}")
    r = k6_rig(api)
    r.service.on_launch(AppInfo(PID, "com.google.Chrome", "Google Chrome"))
    frame(r)
    expected = "ax_error" if attribute == "AXTitle" else "private_window"
    assert r.service.counters()[expected] == 1
    assert await published(r) == []
    assert value_reads(api, nodes["text"]) == set()
    assert "AXURL" not in api.reads_of(nodes["web"])


@pytest.mark.parametrize("code", FAST)
async def test_a_focus_attribute_error_is_dropped_not_read_as_no_focus(code: int) -> None:
    api, _, field = textedit_like(PID)
    api.apps[PID].errors = {"AXFocusedUIElement": code}
    r = k6_rig(api)
    frame(r)
    assert r.service.counters()["ax_error"] == 1
    assert r.service.counters()["secure_field"] == 0
    assert await published(r) == []
    assert value_reads(api, field) == set()
