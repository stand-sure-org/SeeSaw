"""K5: the real ``AxReader`` (``BoundedAxReader``) over a recording fake of the AX C API.

These run everywhere (no PyObjC). The same reader over PyObjC runs in the contract suite
(``test_ax_reader_contract.py``), live against TextEdit when opted in.
"""

from __future__ import annotations

import logging

import pytest
from ax_fakes import FakeAxReader
from fake_ax_api import FakeAxApi, FakeEl, textedit_like
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from seesaw.capture.adapters.generic import GenericAdapter
from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.axreader import (
    AX_API_DISABLED,
    AX_ATTRIBUTE_UNSUPPORTED,
    AX_CANNOT_COMPLETE,
    AX_FAILURE,
    AX_INVALID_ELEMENT,
    AX_NO_VALUE,
    BoundedAxReader,
    ElementRef,
    ReaderLimits,
    may_omit,
)
from seesaw.capture.ports import TIMED_OUT, AxReader

PID = 4242
VALUE_ATTRS = ("AXValue", "AXSelectedText", "AXText", "AXStringForRange", "AXNumberOfCharacters")


def is_node(x: object) -> bool:
    return x is not None and x is not TIMED_OUT and hasattr(x, "attr") and hasattr(x, "role")


def make(api: FakeAxApi, **limits: float) -> BoundedAxReader:
    return BoundedAxReader(api, limits=ReaderLimits(**limits), clock=api.clock)  # type: ignore[arg-type]


def test_is_an_ax_reader() -> None:
    api, _, _ = textedit_like()
    reader: AxReader = make(api)
    assert reader is not None


# --- reads -----------------------------------------------------------------------------------


def test_focused_window_and_element_read_through() -> None:
    api, _window, _field = textedit_like(title="notes.txt", text="hello")
    reader = make(api)
    win = reader.focused_window(PID)
    assert is_node(win)
    assert (win.role, win.subrole, win.is_secure) == ("AXWindow", "AXStandardWindow", False)
    assert win.attr("AXTitle") == "notes.txt"
    el = reader.focused_element(PID)
    assert is_node(el)
    assert el.role == "AXTextArea"
    assert el.attr("AXValue") == "hello"
    assert el.attr("AXFocused") is True


def test_app_node_is_local_and_known() -> None:
    api, _, _ = textedit_like()
    app = make(api).app(PID)
    assert (app.role, app.subrole, app.is_secure) == ("AXApplication", None, False)
    assert api.calls == []


def test_element_valued_attribute_is_a_node() -> None:
    api, window, field = textedit_like()
    el = make(api).focused_element(PID)
    assert is_node(el)
    parent = el.attr("AXParent")
    assert is_node(parent)
    assert parent.role == "AXScrollArea"
    assert window is not field


def test_missing_and_unsupported_attributes_are_none() -> None:
    api, window, _ = textedit_like()
    window.attrs["AXDescription"] = None  # present but no value -> kAXErrorNoValue
    win = make(api).focused_window(PID)
    assert is_node(win)
    assert win.attr("AXSeeSawNoSuchAttribute") is None
    assert win.attr("AXDescription") is None


def test_values_that_are_not_scalars_or_elements_are_dropped() -> None:
    api, window, _ = textedit_like()
    window.attrs.update({"AXSize": object(), "AXList": ["a"], "AXBytes": b"x", "AXN": 3})
    win = make(api).focused_window(PID)
    assert is_node(win)
    assert win.attr("AXSize") is None
    assert win.attr("AXList") is None
    assert win.attr("AXBytes") is None
    assert win.attr("AXN") == 3


def test_focused_window_absent_is_none() -> None:
    api, _, _ = textedit_like()
    api.apps[PID].attrs["AXFocusedWindow"] = None
    assert make(api).focused_window(PID) is None


# --- error mapping: None only for "absent"; anything untrustworthy is TIMED_OUT ----------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (AX_NO_VALUE, None),
        (AX_ATTRIBUTE_UNSUPPORTED, None),
        (AX_CANNOT_COMPLETE, TIMED_OUT),
        (AX_FAILURE, TIMED_OUT),
        (AX_INVALID_ELEMENT, TIMED_OUT),
        (AX_API_DISABLED, TIMED_OUT),
        (-25201, TIMED_OUT),
    ],
)
def test_attribute_error_mapping(code: int, expected: object) -> None:
    api, window, _ = textedit_like()
    window.errors["AXTitle"] = code
    window.errors["AXParent"] = code
    window.errors["AXChildren"] = code
    win = make(api).focused_window(PID)
    assert is_node(win)
    assert win.attr("AXTitle") is expected
    # AXParent None is the generic adapter's proof that a chain ended: only "absent" may say so
    assert win.attr("AXParent") is expected
    assert win.children(5) == (() if expected is None else TIMED_OUT)


@pytest.mark.parametrize("code", [AX_CANNOT_COMPLETE, AX_FAILURE, AX_INVALID_ELEMENT])
def test_focus_errors_are_timed_out(code: int) -> None:
    api, _, _ = textedit_like()
    api.apps[PID].errors.update({"AXFocusedWindow": code, "AXFocusedUIElement": code})
    reader = make(api)
    assert reader.focused_window(PID) is TIMED_OUT
    assert make(api).focused_element(PID) is TIMED_OUT


def test_never_raises_when_the_bridge_raises() -> None:
    api, window, _ = textedit_like()
    window.raises = frozenset({"AXTitle", "AXChildren"})
    api.apps[PID].raises = frozenset({"AXFocusedUIElement"})
    reader = make(api)
    win = reader.focused_window(PID)
    assert is_node(win)
    assert win.attr("AXTitle") is TIMED_OUT
    assert win.children(3) is TIMED_OUT
    assert reader.focused_element(PID) is TIMED_OUT


# --- secure nodes (Guards K5-K8: role/subrole checked before any value read) -----------------


def test_role_and_subrole_are_read_before_a_node_is_handed_out() -> None:
    api, _, field = textedit_like()
    el = make(api).focused_element(PID)
    assert is_node(el)
    assert api.reads_of(field) == ["AXRole", "AXSubrole"]
    el.attr("AXValue")
    assert api.reads_of(field) == ["AXRole", "AXSubrole", "AXValue"]


@pytest.mark.parametrize(
    ("role", "subrole"),
    [("AXTextField", "AXSecureTextField"), ("AXSecureTextField", None)],
)
def test_secure_value_is_never_requested(role: str, subrole: str | None) -> None:
    api, _, field = textedit_like(secure=True)
    field.role, field.subrole = role, subrole
    reader = make(api)
    el = reader.focused_element(PID)
    assert is_node(el)
    assert el.is_secure
    for name in (*VALUE_ATTRS, "AXTitle", "AXDescription", "AXPlaceholderValue", "AXURL"):
        assert el.attr(name) is None
    # the recording fake would have answered: the reader never asked
    assert api.reads_of(field) == ["AXRole", "AXSubrole"]
    assert el.children(10) == ()
    assert reader.set_attr(el, "AXValue", "x") is False
    assert api.reads_of(field) == ["AXRole", "AXSubrole"]


def test_secure_node_still_answers_structural_attributes() -> None:
    api, _, field = textedit_like(secure=True)
    el = make(api).focused_element(PID)
    assert is_node(el)
    assert el.attr("AXFocused") is True
    parent = el.attr("AXParent")
    assert is_node(parent)
    assert "AXValue" not in api.reads_of(field)


def test_secure_child_found_by_a_walk_is_protected_too() -> None:
    api, window, field = textedit_like(secure=True)
    win = make(api).focused_window(PID)
    assert is_node(win)
    kids = win.children(10)
    assert kids is not TIMED_OUT
    (scroll,) = (k for k in kids if k.role == "AXScrollArea")
    grand = scroll.children(10)
    assert grand is not TIMED_OUT
    (secure,) = grand
    assert secure.is_secure
    assert secure.attr("AXValue") is None
    assert "AXValue" not in api.reads_of(field)
    assert window is not None


@pytest.mark.parametrize("which", ["AXRole", "AXSubrole"])
def test_role_timeout_means_no_node(which: str) -> None:
    """A role or subrole the app did not give is not known to be safe: the call that would
    have produced the node answers TIMED_OUT, and no value is ever read."""
    api, window, field = textedit_like()
    field.hung_attrs = frozenset({which})
    window.attrs["AXLink"] = field
    assert make(api).focused_element(PID) is TIMED_OUT  # from focused_element
    win = make(api).focused_window(PID)
    assert is_node(win)
    assert win.attr("AXLink") is TIMED_OUT  # from an element-valued attribute
    kids = make(api).focused_window(PID).children(10)  # type: ignore[union-attr]
    assert kids is not TIMED_OUT
    (scroll,) = (k for k in kids if k.role == "AXScrollArea")
    assert scroll.children(10) is TIMED_OUT  # from children
    assert "AXValue" not in api.reads_of(field)


# --- messaging timeout, deadline, node budget -------------------------------------------------


def test_every_call_is_preceded_by_a_bounded_timeout_on_its_element() -> None:
    api, _, _ = textedit_like()
    GenericAdapter().extract(make(api), PID)
    assert api.calls
    last: FakeEl | None = None
    for kind, el in api.sequence:
        if kind == "timeout":
            last = el
            continue
        assert last is el, f"{kind} on {el} without a messaging timeout set just before"
        last = None
    assert all(0.01 <= s <= 0.1 for _, s in api.timeouts)


def test_timeout_is_set_before_each_call_not_just_once() -> None:
    api, _, _ = textedit_like()
    reader = make(api)
    win = reader.focused_window(PID)
    assert is_node(win)
    n = len(api.timeouts)
    win.attr("AXTitle")
    assert len(api.timeouts) == n + 1


def test_timeout_shrinks_to_the_remaining_deadline() -> None:
    api, window, _ = textedit_like()
    reader = make(api, deadline_s=0.4)
    win = reader.focused_window(PID)
    assert is_node(win)
    api.clock.t += 0.35  # 50 ms left (less the calls so far)
    win.attr("AXTitle")
    el, s = api.timeouts[-1]
    assert el is window
    assert 0.01 <= s < 0.05


def test_no_call_when_less_than_the_minimum_timeout_is_left() -> None:
    """0 would mean "the system default" (6 s) to AXUIElementSetMessagingTimeout."""
    api, window, _ = textedit_like()
    reader = make(api, deadline_s=0.4)
    win = reader.focused_window(PID)
    assert is_node(win)
    api.clock.t += 0.395
    n = len(api.calls)
    assert win.attr("AXTitle") is TIMED_OUT
    assert len(api.calls) == n
    assert reader.exhausted == "deadline"
    assert all(s >= 0.01 for _, s in api.timeouts)
    assert window is not None


def test_after_the_deadline_nothing_crosses_ipc() -> None:
    api, window, _ = textedit_like()
    reader = make(api)
    win = reader.focused_window(PID)
    el = reader.focused_element(PID)
    assert is_node(win)
    assert is_node(el)
    api.clock.t += 1.0
    n = len(api.calls)
    assert win.attr("AXTitle") is TIMED_OUT
    assert el.attr("AXValue") is TIMED_OUT
    assert win.children(3) is TIMED_OUT
    assert reader.focused_window(PID) is TIMED_OUT
    assert reader.focused_element(PID) is TIMED_OUT
    assert reader.set_attr(reader.app(PID), "AXManualAccessibility", True) is TIMED_OUT
    assert len(api.calls) == n
    assert window is not None


def test_hung_app_extraction_stays_within_deadline_plus_one_call() -> None:
    api, _, _ = textedit_like()
    api.apps[PID].hung = True
    for el in _all(api.apps[PID]):
        el.hung = True
    reader = make(api)
    start = api.clock.t
    ex = GenericAdapter().extract(reader, PID)
    assert ex is not None
    assert ex.health == "timeout"
    assert api.clock.t - start <= 0.4 + 0.1 + 1e-9


def test_slow_app_hits_the_deadline_and_fails_closed() -> None:
    """Every call answers, but slowly: the 400 ms deadline cuts the unknown-browser scan,
    which then cannot prove "no web page", so the frame is dropped, not published."""
    api, _, _ = textedit_like(filler=60)
    api.cost_s = 0.02
    reader = make(api)
    start = api.clock.t
    ex = GenericAdapter().extract(reader, PID)
    assert ex is not None
    assert ex.unsupported_browser
    assert (ex.title, ex.text, ex.document) == (None, None, None)
    assert reader.exhausted == "deadline"
    assert api.clock.t - start <= 0.4 + 0.1


def test_node_budget_fails_closed_through_the_generic_adapter() -> None:
    api, _, _ = textedit_like(filler=40)
    reader = make(api, max_nodes=20)
    ex = GenericAdapter().extract(reader, PID)
    assert ex is not None
    assert ex.unsupported_browser
    assert (ex.title, ex.text) == (None, None)
    assert reader.exhausted == "node_budget"


def test_node_budget_counts_every_node_and_then_stops_ipc() -> None:
    api, window, _ = textedit_like(filler=10)
    reader = make(api, max_nodes=5)
    win = reader.focused_window(PID)  # 1
    assert is_node(win)
    assert win.children(3) is not TIMED_OUT  # 4
    assert reader.nodes == 4
    assert win.children(64) is TIMED_OUT  # 11 children would overrun
    n = len(api.calls)
    assert win.children(1) is TIMED_OUT  # exhausted: no more IPC
    assert reader.focused_window(PID) is TIMED_OUT
    assert len(api.calls) == n
    assert window is not None


def test_children_are_fetched_by_range_and_capped() -> None:
    api, window, _ = textedit_like(filler=50)
    reader = make(api)
    win = reader.focused_window(PID)
    assert is_node(win)
    kids = win.children(4)
    assert kids is not TIMED_OUT
    assert len(kids) == 4
    assert ("copy_range", window, "AXChildren") in api.calls
    assert ("copy", window, "AXChildren") not in api.calls
    assert win.children(0) == ()


def test_children_capped_even_if_the_api_ignores_count() -> None:
    api, window, _ = textedit_like(filler=50)
    real = api.copy_range
    api.copy_range = lambda ref, name, start, count: real(ref, name, start, 1000)  # type: ignore[method-assign]
    win = make(api).focused_window(PID)
    assert is_node(win)
    kids = win.children(4)
    assert kids is not TIMED_OUT
    assert len(kids) == 4
    assert window is not None


def test_a_real_leaf_answers_illegal_argument_and_a_zero_count() -> None:
    """HIServices answers kAXErrorIllegalArgument to a ranged AXChildren read on a leaf (K5
    live probe on TextEdit). Only a zero count proves it is a leaf."""
    api, _, field = textedit_like()
    el = make(api).focused_element(PID)
    assert is_node(el)
    assert el.children(5) == ()
    assert [n for k, e, n in api.calls if e is field and k == "count"] == ["AXChildren"]


@pytest.mark.parametrize("code", [AX_CANNOT_COMPLETE, AX_FAILURE, -25201])
def test_illegal_argument_without_a_zero_count_fails_closed(code: int) -> None:
    api, _, field = textedit_like()
    field.count_errors["AXChildren"] = code
    el = make(api).focused_element(PID)
    assert is_node(el)
    assert el.children(5) is TIMED_OUT


def test_illegal_argument_with_children_is_timed_out() -> None:
    api, window, _ = textedit_like()
    window.errors["AXChildren"] = -25201  # the range call refuses, yet the count says 4
    win = make(api).focused_window(PID)
    assert is_node(win)
    assert win.children(5) is TIMED_OUT


def test_children_without_value_are_a_leaf() -> None:
    api, window, _ = textedit_like()
    window.errors["AXChildren"] = AX_NO_VALUE
    win = make(api).focused_window(PID)
    assert is_node(win)
    assert win.children(5) == ()


def test_exhaustion_is_logged_once_without_text(caplog: pytest.LogCaptureFixture) -> None:
    api, _, _ = textedit_like(filler=40)
    reader = make(api, max_nodes=3)
    with caplog.at_level(logging.DEBUG):
        GenericAdapter().extract(reader, PID)
        GenericAdapter().extract(reader, PID)
    recs = [r for r in caplog.records if getattr(r, "event", None) == "capture_ax_exhausted"]
    assert len(recs) == 1
    assert recs[0].fields["reason"] == "node_budget"  # type: ignore[attr-defined]
    assert "hello" not in caplog.text


# --- writes ----------------------------------------------------------------------------------


def test_set_attr_outcomes() -> None:
    api, _, _ = textedit_like()
    reader = make(api)
    app = reader.app(PID)
    assert reader.set_attr(app, "AXManualAccessibility", True) is True
    assert api.writes == [(api.apps[PID], "AXManualAccessibility", True)]
    api.write_result = AX_FAILURE
    assert reader.set_attr(app, "AXManualAccessibility", True) is False
    api.apps[PID].hung_attrs = frozenset({"AXManualAccessibility"})
    assert reader.set_attr(app, "AXManualAccessibility", True) is TIMED_OUT


def test_set_attr_on_a_foreign_node_is_refused_without_ipc() -> None:
    api, _, _ = textedit_like()
    reader = make(api)
    foreign = FakeAxReader().app_node
    assert reader.set_attr(foreign, "AXManualAccessibility", True) is False
    assert api.calls == []


def test_raising_write_is_refused_not_raised() -> None:
    api, _, _ = textedit_like()
    api.apps[PID].raises = frozenset({"AXManualAccessibility"})
    reader = make(api)
    assert reader.set_attr(reader.app(PID), "AXManualAccessibility", True) is False


# --- adapters end to end over the real reader -------------------------------------------------


def test_generic_adapter_reads_textedit_shaped_app() -> None:
    api, _, _ = textedit_like(title="notes.txt", text="hello seesaw")
    ex = default_registry()("com.apple.TextEdit").extract(make(api), PID)
    assert ex is not None
    assert (ex.title, ex.text, ex.text_source, ex.health) == (
        "notes.txt",
        "hello seesaw",
        "focused_value",
        "ok",
    )


def test_focus_walk_finds_the_focused_flag_through_the_reader() -> None:
    api, _, _ = textedit_like(text="found by walk")
    del api.apps[PID].attrs["AXFocusedUIElement"]
    ex = GenericAdapter().extract(make(api), PID)
    assert ex is not None
    assert ex.text == "found by walk"


def test_secure_focus_through_generic_adapter_reads_no_value() -> None:
    api, _, field = textedit_like(secure=True)
    ex = GenericAdapter().extract(make(api), PID)
    assert ex is not None
    assert ex.text is None
    assert "secure_field" in ex.reasons
    assert not set(api.reads_of(field)) & set(VALUE_ATTRS)


def test_web_area_found_by_the_scan_drops_the_frame() -> None:
    api, window, _ = textedit_like()
    web = FakeEl(role="AXWebArea", attrs={"AXURL": "https://example.test/"})
    window.kids = [*window.kids, web]  # type: ignore[misc]
    ex = GenericAdapter().extract(make(api), PID)
    assert ex is not None
    assert ex.unsupported_browser


# --- property: hostile low-level trees --------------------------------------------------------

ERRORS = st.sampled_from(
    [AX_NO_VALUE, AX_ATTRIBUTE_UNSUPPORTED, AX_CANNOT_COMPLETE, AX_FAILURE, AX_INVALID_ELEMENT]
)
ROLES = st.sampled_from(
    ["AXGroup", "AXTextArea", "AXStaticText", "AXWebArea", "AXSecureTextField", "AXButton", None]
)


def _real_errors(errors: dict[str, int]) -> dict[str, int]:
    """A role or subrole that answers "absent" is taken at its word (K5), so the fake would
    hide the role it holds: for those two reads only real errors are drawn."""
    absent = (AX_NO_VALUE, AX_ATTRIBUTE_UNSUPPORTED)
    return {
        k: (AX_FAILURE if k in ("AXRole", "AXSubrole") and v in absent else v)
        for k, v in errors.items()
    }


@st.composite
def hostile_api(draw: st.DrawFn) -> tuple[FakeAxApi, list[FakeEl]]:
    n = draw(st.integers(1, 40))
    nodes: list[FakeEl] = []
    for i in range(n):
        role = draw(ROLES)
        secure_sub = draw(st.booleans()) and draw(st.booleans())
        nodes.append(
            FakeEl(
                role=role,
                subrole="AXSecureTextField" if secure_sub else None,
                attrs={"AXValue": f"secret-{i}", "AXSelectedText": f"sel-{i}", "AXTitle": "t"},
                errors=_real_errors(
                    draw(
                        st.dictionaries(
                            st.sampled_from(
                                [
                                    "AXTitle",
                                    "AXParent",
                                    "AXChildren",
                                    "AXValue",
                                    "AXFocused",
                                    "AXRole",
                                    "AXSubrole",
                                ]
                            ),
                            ERRORS,
                            max_size=2,
                        )
                    )
                ),
                hung=draw(st.integers(0, 9)) == 0,
                hung_attrs=frozenset(
                    draw(st.sets(st.sampled_from(["AXRole", "AXSubrole", "AXValue"]), max_size=1))
                ),
                raises=frozenset(
                    draw(st.sets(st.sampled_from(["AXTitle", "AXChildren"]), max_size=1))
                ),
                name=f"n{i}",
            )
        )
    for node in nodes:
        k = draw(st.lists(st.integers(0, n - 1), max_size=6))
        node.kids = [nodes[j] for j in k]  # cycles allowed
        node.attrs["AXParent"] = nodes[draw(st.integers(0, n - 1))]
        node.attrs["AXFocused"] = draw(st.booleans())
    app = FakeEl(role="AXApplication", name="app")
    app.attrs = {"AXFocusedWindow": nodes[0]}
    if draw(st.booleans()):
        app.attrs["AXFocusedUIElement"] = nodes[draw(st.integers(0, n - 1))]
    api = FakeAxApi(apps={PID: app}, cost_s=draw(st.sampled_from([0.0005, 0.005, 0.03])))
    return api, nodes


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(world=hostile_api(), max_nodes=st.sampled_from([5, 50, 1024]))
def test_hostile_trees_are_bounded_and_secure(
    world: tuple[FakeAxApi, list[FakeEl]], max_nodes: int
) -> None:
    api, nodes = world
    reader = make(api, max_nodes=max_nodes)
    start = api.clock.t
    for bundle in ("com.example.unknown", "com.apple.Terminal", "com.google.Chrome"):
        adapter = default_registry()(bundle)
        adapter.prepare(reader, PID)
        adapter.extract(reader, PID)  # must not raise
    # bounded: deadline plus at most one call's timeout, and the node budget
    assert api.clock.t - start <= 0.4 + 0.1 + 1e-9
    assert reader.nodes <= max_nodes
    # secure: no value-bearing read ever reached a secure element, except the residual risk
    # the owner accepted in issue #28 (a secure subrole hidden by a fast subrole error on a
    # role that cannot take text input; a text-input role keeps failing closed)
    for node in nodes:
        if "AXSecureTextField" in (node.role, node.subrole) and not _accepted_risk(node):
            assert not set(api.reads_of(node)) & set(VALUE_ATTRS), node
    # role and subrole come first on every element that is read at all
    for node in nodes:
        reads = api.reads_of(node)
        values = [r for r in reads if r in VALUE_ATTRS]
        if values:
            assert reads[:2] == ["AXRole", "AXSubrole"]


def _accepted_risk(node: FakeEl) -> bool:
    """Issue #28: an ``AXSecureTextField`` subrole on a role that may publish, hidden by a
    -25200/-25202 on the subrole read. Accepted by the owner (provisional); see DESIGN 4
    "Issue #28 as built"."""
    return (
        node.role != "AXSecureTextField"
        and node.errors.get("AXSubrole") in (AX_FAILURE, AX_INVALID_ELEMENT)
        and may_omit(node.role)
    )


def _all(root: FakeEl) -> list[FakeEl]:
    out, todo = [], [root, *(v for v in root.attrs.values() if isinstance(v, FakeEl))]
    while todo:
        el = todo.pop()
        if el in out:
            continue
        out.append(el)
        kids = el.kids() if callable(el.kids) else el.kids
        todo.extend(kids)
    return out


def test_element_ref_is_opaque() -> None:
    ref = ElementRef(object())
    assert ref == ElementRef(ref.raw)


@pytest.mark.parametrize(
    "kw",
    [
        {"min_timeout_s": 0.0},
        {"timeout_s": 0.005},
        {"timeout_s": 0.5},
        {"max_nodes": 0},
    ],
)
def test_limits_reject_unsafe_values(kw: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"must be|need"):
        ReaderLimits(**kw)  # type: ignore[arg-type]


def test_frame_readers_share_the_frame_deadline_and_only_closing_gets_the_reserve() -> None:
    from seesaw.capture.axreader import AxFrames

    api, _, _ = textedit_like()
    limits = ReaderLimits()
    frame = AxFrames(api, limits=limits, clock=api.clock)()
    api.clock.t += 0.3  # prepare and the guard before spent 300 ms
    extract = frame.reader()
    closing = frame.reader(closing=True)
    api.clock.t += 0.095  # 5 ms of the frame deadline left: below the 10 ms floor
    assert extract.focused_window(PID) is TIMED_OUT
    assert extract.exhausted == "deadline"
    assert is_node(closing.focused_window(PID))  # the reserve is still there
    api.clock.t += limits.guard_reserve_s
    assert frame.reader(closing=True).focused_window(PID) is TIMED_OUT


def test_a_frame_reader_keeps_its_own_deadline_too() -> None:
    from seesaw.capture.axreader import BoundedAxReader as Reader

    api, _, _ = textedit_like()
    reader = Reader(api, limits=ReaderLimits(), clock=api.clock, deadline_at=api.clock.t + 10)
    api.clock.t += 0.395
    assert reader.focused_window(PID) is TIMED_OUT


def test_reserve_must_fit_the_deadline() -> None:
    with pytest.raises(ValueError, match="guard_reserve_s"):
        ReaderLimits(guard_reserve_s=-0.1)
    with pytest.raises(ValueError, match="guard_reserve_s"):
        ReaderLimits(guard_reserve_s=1.0)


# --- K6: -25211 (the grant is gone) is not a timeout ------------------------------------------


def test_api_disabled_sets_its_own_flag_and_stops_the_reader() -> None:
    from seesaw.capture.axreader import AxFrames

    api, _, _ = textedit_like(4242)
    api.apps[4242].errors = {"*": -25211}
    frame = AxFrames(api, clock=api.clock)()
    reader = frame.reader()
    assert reader.focused_window(4242) is TIMED_OUT  # adapters still fail closed
    assert reader.api_disabled
    assert frame.api_disabled
    calls = len(api.calls)
    reader.focused_element(4242)
    assert len(api.calls) == calls  # no more IPC from a reader that saw -25211


def test_probe_trust_maps_the_answers_and_never_passes_a_null_ref() -> None:
    from seesaw.capture.axreader import ElementRef, probe_trust

    api, _, _ = textedit_like(4242)
    assert probe_trust(api, 4242) == "trusted"
    api.apps[4242].hung = True
    assert probe_trust(api, 4242) == "trusted"  # the call reached the app
    api.apps[4242].hung = False
    api.apps[4242].errors = {"*": -25211}
    assert probe_trust(api, 4242) == "revoked"
    assert probe_trust(api, 0) == "unknown"
    assert all(s == 0.1 for _, s in api.timeouts)

    class NullApi:
        def application(self, pid: int) -> ElementRef:
            return ElementRef(None)

        def copy(self, ref: ElementRef, name: str) -> tuple[int, object]:
            raise AssertionError("a null ref reached the API")

    assert probe_trust(NullApi(), 7) == "unknown"  # type: ignore[arg-type]


# --- K6 owner observe run: why a reader got no answer ------------------------------------------


def _frame(api: FakeAxApi, **limits: float):  # type: ignore[no-untyped-def]
    from seesaw.capture.axreader import AxFrames

    return AxFrames(api, limits=ReaderLimits(**limits), clock=api.clock)()  # type: ignore[arg-type]


def test_a_fast_failure_on_a_subrole_is_ax_error_not_a_timeout() -> None:
    """The Finder shape: ``AXSubrole`` of one node answers ``kAXErrorFailure`` at once."""
    api, _, field_ = textedit_like()
    field_.errors = {"AXSubrole": AX_FAILURE}
    frame = _frame(api)
    reader = frame.reader()
    assert reader.focused_element(PID) is TIMED_OUT  # still fails closed
    assert reader.causes == {"ax_error"}
    assert reader.error_code == AX_FAILURE
    trouble = frame.trouble
    assert trouble is not None
    assert (trouble.reason, trouble.unresponsive, trouble.code) == ("ax_error", False, AX_FAILURE)


@pytest.mark.parametrize("code", [AX_FAILURE, AX_INVALID_ELEMENT])
def test_an_error_on_children_is_ax_error(code: int) -> None:
    api, window, _ = textedit_like()
    window.errors = {"AXChildren": code}
    frame = _frame(api)
    win = frame.reader().focused_window(PID)
    assert is_node(win)
    assert win.children(10) is TIMED_OUT  # type: ignore[union-attr]
    assert frame.trouble.reason == "ax_error"  # type: ignore[union-attr]
    assert frame.trouble.code == code  # type: ignore[union-attr]


def test_illegal_argument_with_children_keeps_the_code() -> None:
    """The range read refuses but the count says there are children: an error, kept."""

    class CountsFour(FakeAxApi):
        def count(self, ref: ElementRef, name: str) -> tuple[int, int]:
            return 0, 4

    base, window, _ = textedit_like()
    api = CountsFour(apps=base.apps)
    window.errors = {"AXChildren": -25201}
    frame = _frame(api)
    win = frame.reader().focused_window(PID)
    assert win.children(10) is TIMED_OUT  # type: ignore[union-attr]
    assert frame.trouble.reason == "ax_error"  # type: ignore[union-attr]
    assert frame.trouble.code == -25201  # type: ignore[union-attr]


def test_a_hung_call_is_call_timeout_and_unresponsive() -> None:
    api, window, _ = textedit_like()
    window.hung_attrs = frozenset({"AXTitle"})
    frame = _frame(api)
    win = frame.reader().focused_window(PID)
    assert win.attr("AXTitle") is TIMED_OUT  # type: ignore[union-attr]
    trouble = frame.trouble
    assert trouble is not None
    assert (trouble.reason, trouble.unresponsive, trouble.code) == ("call_timeout", True, None)
    assert trouble.slow_calls == 1  # the 0.1 s it waited


def test_a_hung_write_is_call_timeout() -> None:
    api, window, _ = textedit_like()
    window.hung_attrs = frozenset({"AXManualAccessibility"})
    frame = _frame(api)
    reader = frame.reader()
    win = reader.focused_window(PID)
    assert reader.set_attr(win, "AXManualAccessibility", True) is TIMED_OUT  # type: ignore[arg-type]
    assert frame.trouble.reason == "call_timeout"  # type: ignore[union-attr]


def test_node_budget_is_not_unresponsive() -> None:
    api, _, _ = textedit_like(filler=10)
    frame = _frame(api, max_nodes=3)
    win = frame.reader().focused_window(PID)
    assert win.children(20) is TIMED_OUT  # type: ignore[union-attr]
    trouble = frame.trouble
    assert trouble is not None
    assert (trouble.reason, trouble.unresponsive, trouble.slow_calls) == ("node_budget", False, 0)
    assert trouble.nodes == 1  # only the window was made


def test_deadline_with_only_fast_calls_is_not_unresponsive() -> None:
    api, _, _ = textedit_like()
    frame = _frame(api)
    reader = frame.reader()
    api.clock.t += 0.395  # spent elsewhere in the frame, no slow call
    assert reader.focused_window(PID) is TIMED_OUT
    trouble = frame.trouble
    assert trouble is not None
    assert (trouble.reason, trouble.unresponsive) == ("deadline", False)


@pytest.mark.parametrize(("cost", "slow"), [(0.05, 1), (0.0499, 0)])
def test_a_call_is_slow_from_slow_call_s(cost: float, slow: int) -> None:
    api, _, _ = textedit_like()
    api.cost_s = cost
    api.clock.t = 0.0  # exact float arithmetic at the boundary
    reader = make(api)
    reader.app(PID).attr("AXTitle")
    assert reader.slow_calls == slow


def test_deadline_with_a_slow_call_is_unresponsive() -> None:
    api, _, _ = textedit_like()
    frame = _frame(api)
    reader = frame.reader()
    api.cost_s = 0.06
    assert reader.app(PID).attr("AXTitle") == "TextEdit"  # slow, but answered
    api.cost_s = 0.0005
    api.clock.t += 0.335
    assert reader.focused_window(PID) is TIMED_OUT
    trouble = frame.trouble
    assert trouble is not None
    assert (trouble.reason, trouble.unresponsive, trouble.slow_calls) == ("deadline", True, 1)


def test_bridge_exceptions_and_null_refs_are_ax_error() -> None:
    api, window, _ = textedit_like()
    window.raises = frozenset({"AXTitle"})
    reader = make(api)
    win = reader.focused_window(PID)
    assert win.attr("AXTitle") is TIMED_OUT  # type: ignore[union-attr]
    assert reader.causes == {"ax_error"}
    assert reader.error_code is None
    null = BoundedAxReader(api, clock=api.clock)
    assert null._copy(ElementRef(None), "AXRole") is TIMED_OUT  # type: ignore[attr-defined]
    assert null.causes == {"ax_error"}


def test_no_trouble_when_every_call_answered() -> None:
    api, _, _ = textedit_like()
    frame = _frame(api)
    assert is_node(frame.reader().focused_window(PID))
    assert frame.trouble is None


class _R:
    def __init__(
        self, *causes: str, slow: int = 0, nodes: int = 0, code: int | None = None
    ) -> None:
        self.timed_out = bool(causes)
        self.causes = set(causes)
        self.slow_calls = slow
        self.nodes = nodes
        self.error_code = code


@pytest.mark.parametrize(
    ("readers", "reason", "unresponsive"),
    [
        ([_R("ax_error"), _R("call_timeout")], "call_timeout", True),
        ([_R("node_budget", "call_timeout")], "call_timeout", True),
        ([_R("deadline", slow=1), _R("ax_error")], "deadline", True),
        ([_R("deadline"), _R(slow=3)], "deadline", True),
        ([_R("deadline", "node_budget")], "deadline", False),
        ([_R("node_budget", "ax_error")], "node_budget", False),
        ([_R("ax_error")], "ax_error", False),
        ([_R("api_disabled")], "ax_error", False),
    ],
)
def test_trouble_of_precedence(readers: list[_R], reason: str, unresponsive: bool) -> None:
    from seesaw.capture.axreader import trouble_of

    trouble = trouble_of(readers)  # type: ignore[arg-type]
    assert trouble is not None
    assert (trouble.reason, trouble.unresponsive) == (reason, unresponsive)


def test_trouble_of_sums_nodes_and_slow_calls_and_keeps_the_first_code() -> None:
    from seesaw.capture.axreader import trouble_of

    readers = [_R(nodes=2, slow=1), _R("ax_error", nodes=3, slow=2, code=-25200), _R(code=-25202)]
    trouble = trouble_of(readers)  # type: ignore[arg-type]
    assert trouble is not None
    assert (trouble.nodes, trouble.slow_calls, trouble.code) == (5, 3, -25200)
    assert trouble_of([_R(nodes=4)]) is None  # type: ignore[list-item]


def test_slow_call_s_must_fit_the_timeout() -> None:
    with pytest.raises(ValueError, match="slow_call_s"):
        ReaderLimits(slow_call_s=0.0)
    with pytest.raises(ValueError, match="slow_call_s"):
        ReaderLimits(slow_call_s=0.2)
    assert ReaderLimits(slow_call_s=0.1).slow_call_s == 0.1


def test_a_reader_keeps_its_first_error_code() -> None:
    api, window, _ = textedit_like()
    window.errors = {"AXTitle": AX_FAILURE, "AXDocument": AX_INVALID_ELEMENT}
    reader = make(api)
    win = reader.focused_window(PID)
    assert win.attr("AXTitle") is TIMED_OUT  # type: ignore[union-attr]
    assert win.attr("AXDocument") is TIMED_OUT  # type: ignore[union-attr]
    assert reader.error_code == AX_FAILURE
