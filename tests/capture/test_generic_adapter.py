"""K2: the generic adapter over fake AX trees, hostile ones included (FR-004..FR-006, FR-010,
FR-021, DESIGN 4 and 12.3).

Health table under test (DESIGN 4 "Generic adapter as built"):

| timed out | text | title/document | walk limited | health   |
|-----------|------|----------------|--------------|----------|
| yes       | any  | any            | any          | partial if anything came back, else timeout |
| no        | yes  | any            | any          | ok       |
| no        | no   | any            | yes          | partial  |
| no        | no   | yes            | no           | degraded |
| no        | no   | no             | no           | empty    |
"""

from __future__ import annotations

import sys

import pytest
from ax_fakes import (
    TIMEOUTS_SERVED,
    FakeAxReader,
    FakeNode,
    Many,
    chain,
    cyclic,
    hostile_tree,
    text_area,
    window,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from planted import github_pat, seeded

from seesaw.capture.adapters.base import WalkLimits
from seesaw.capture.adapters.generic import GenericAdapter
from seesaw.capture.ports import TIMED_OUT, Extraction
from seesaw.contracts.models import Ax

PID = 77
LIMITS = WalkLimits()
RAW = GenericAdapter(allow_web_area=True)
"""The generic text cascade without the unknown-browser guard (an explicitly routed app), so
the walk and timeout mechanics are tested on their own. The guarded default is pinned in the
PR #24 review sections at the end."""


def extract(reader: FakeAxReader, adapter: GenericAdapter | None = None) -> Extraction:
    result = (adapter or GenericAdapter()).extract(reader, PID)
    assert result is not None
    Ax(health=result.health, reasons=list(result.reasons), elapsed_ms=0,
       nodes_visited=result.nodes_visited)  # fmt: skip
    return result


# --- the happy cascade (FR-006) -------------------------------------------------------------


def test_selected_text_wins_over_value_and_window_gives_title_and_document() -> None:
    reader = FakeAxReader(
        window=window("Report.txt", document="file:///Users/me/Report.txt"),
        element=text_area(value="the whole document", selected="just this"),
    )
    ex = extract(reader)
    assert (ex.title, ex.document, ex.url) == ("Report.txt", "file:///Users/me/Report.txt", None)
    assert (ex.text, ex.text_source) == ("just this", "selected_text")
    assert (ex.health, ex.reasons) == ("ok", ())
    assert ex.nodes_visited == 2
    assert not ex.truncated
    assert not ex.private


@pytest.mark.parametrize("selected", ["", "   \n\t"])
def test_empty_selection_falls_through_to_value(selected: str) -> None:
    ex = extract(FakeAxReader(window=window(), element=text_area(value="body", selected=selected)))
    assert (ex.text, ex.text_source, ex.health) == ("body", "focused_value", "ok")


def test_value_falls_through_to_ax_text() -> None:
    element = FakeNode(role="AXGroup", attrs={"AXText": "from AXText"})
    ex = extract(FakeAxReader(window=window(), element=element))
    assert (ex.text, ex.text_source) == ("from AXText", "focused_value")
    assert element.reads == [
        "AXParent",
        "AXSelectedText",
        "AXValue",
        "AXText",
    ]  # web-area check first


@pytest.mark.parametrize("value", [42, 3.5, True, b"bytes", ["a"], {"k": "v"}, object()])
def test_non_string_values_are_ignored(value: object) -> None:
    reader = FakeAxReader(
        window=FakeNode(role="AXWindow", attrs={"AXTitle": value, "AXDocument": value}),
        element=FakeNode(attrs={"AXSelectedText": value, "AXValue": value, "AXText": value}),
    )
    ex = extract(reader)
    assert (ex.title, ex.document, ex.text, ex.text_source) == (None, None, None, "none")
    assert ex.health == "empty"


def test_title_only_is_degraded_with_reason_no_text() -> None:
    ex = extract(FakeAxReader(window=window("Finder"), element=FakeNode(role="AXList")))
    assert (ex.health, ex.reasons, ex.text) == ("degraded", ("no_text",), None)


def test_nothing_at_all_is_empty() -> None:
    ex = extract(FakeAxReader())
    assert (ex.health, ex.title, ex.text) == ("empty", None, None)
    assert "no_focus" in ex.reasons


def test_prepare_makes_no_reader_calls() -> None:
    reader = FakeAxReader(window=window(), element=text_area("x"))
    GenericAdapter().prepare(reader, PID)
    assert reader.calls == []


def test_identity() -> None:
    adapter = GenericAdapter()
    assert adapter.adapter_id == "generic"
    assert adapter.version == "1.0.0"


# --- secure fields (FR-021): the adapter refuses even if the reader would answer -------------


@pytest.mark.parametrize(
    "node",
    [
        FakeNode(role="AXTextField", secure=True),
        FakeNode(role="AXTextField", subrole="AXSecureTextField"),
        FakeNode(role="AXSecureTextField"),
    ],
    ids=["is_secure", "subrole", "role"],
)
def test_secure_element_value_is_never_read(node: FakeNode) -> None:
    secret = github_pat(seeded(11))
    node.attrs.update({"AXValue": secret, "AXSelectedText": secret, "AXText": secret})
    ex = extract(FakeAxReader(window=window(), element=node))
    assert node.reads == []
    assert ex.text is None
    assert "secure_field" in ex.reasons
    assert secret not in repr(ex)


def test_secure_node_found_by_the_walk_is_not_read() -> None:
    secret = github_pat(seeded(12))
    focused = FakeNode(
        role="AXTextField", secure=True, attrs={"AXFocused": True, "AXValue": secret}
    )
    ex = extract(FakeAxReader(window=window(kids=[focused])))
    assert "AXValue" not in focused.reads
    assert ex.text is None
    assert "secure_field" in ex.reasons


# --- timeouts -> ax_health ------------------------------------------------------------------


def test_focused_element_timeout_with_title_is_partial() -> None:
    ex = extract(FakeAxReader(window=window("Mail"), element=TIMED_OUT), RAW)
    assert (ex.health, ex.title, ex.text) == ("partial", "Mail", None)
    assert "focus_timeout" in ex.reasons


def test_focus_timeout_does_not_walk_the_hung_app() -> None:
    kids = Many(10**6, lambda i: FakeNode())
    ex = extract(FakeAxReader(window=window(kids=kids), element=TIMED_OUT))
    assert kids.made == 0
    assert ex.nodes_visited == 1


@pytest.fixture(autouse=True)
def _fresh_timeouts() -> None:
    TIMEOUTS_SERVED.clear()


def test_window_timeout_makes_no_further_reader_calls() -> None:
    reader = FakeAxReader(window=TIMED_OUT, element=text_area("never read"))
    ex = extract(reader, RAW)
    assert reader.calls == ["focused_window"]
    assert ex.health == "timeout"
    assert ex.reasons == ("window_timeout",)
    assert (ex.title, ex.document, ex.text) == (None, None, None)


def test_selected_text_timeout_stops_the_cascade_as_partial() -> None:
    element = text_area(value="body", timeouts=frozenset({"AXSelectedText"}))
    ex = extract(FakeAxReader(window=window(), element=element))
    assert element.reads == ["AXParent", "AXSelectedText"]
    assert len(TIMEOUTS_SERVED) == 1
    assert (ex.text, ex.text_source, ex.health) == (None, "none", "partial")
    assert "attr_timeout" in ex.reasons


def test_every_attribute_timing_out_costs_exactly_one_timeout() -> None:
    every = frozenset({"AXTitle", "AXDocument", "AXSelectedText", "AXValue", "AXText", "AXRole"})
    win = FakeNode(role="AXWindow", timeouts=every)
    element = FakeNode(role="AXTextArea", timeouts=every)
    reader = FakeAxReader(window=win, element=element)
    ex = extract(reader, RAW)
    assert reader.calls == ["focused_window"]
    assert win.reads == ["AXTitle"]
    assert element.reads == []
    assert len(reader.calls) + len(win.reads) + len(element.reads) == 2
    assert len(TIMEOUTS_SERVED) == 1
    assert ex.health == "timeout"
    assert ex.reasons == ("attr_timeout",)


def test_document_timeout_after_a_title_is_partial_and_stops() -> None:
    win = window("Pages", timeouts=frozenset({"AXDocument"}))
    reader = FakeAxReader(window=win, element=text_area("never read"))
    ex = extract(reader, RAW)
    assert reader.calls == ["focused_window"]
    assert (ex.title, ex.health) == ("Pages", "partial")


def test_children_timeout_during_walk_is_partial() -> None:
    ex = extract(FakeAxReader(window=window("Slack", kids=TIMED_OUT)), RAW)
    assert ex.health == "partial"
    assert "children_timeout" in ex.reasons


def test_focused_attribute_timeout_during_the_walk_is_partial_and_stops_the_walk() -> None:
    hung = [FakeNode(role="AXGroup", timeouts=frozenset({"AXFocused"})) for _ in range(10)]
    ex = extract(FakeAxReader(window=window("Electron", kids=hung)), RAW)
    assert ex.health == "partial"
    assert "attr_timeout" in ex.reasons
    assert sum(1 for node in hung if node.reads) == 1  # a hung app is not walked further
    assert ex.nodes_visited == 2


def test_focused_attribute_timeout_without_title_is_timeout() -> None:
    hung = FakeNode(role="AXGroup", timeouts=frozenset({"AXFocused"}))
    ex = extract(FakeAxReader(window=window(title=None, kids=[hung])))
    assert ex.health == "timeout"


def test_children_timeout_stops_the_walk() -> None:
    later = FakeNode(role="AXGroup", kids=[focused_leaf()])
    root = window(kids=[FakeNode(role="AXGroup", kids=TIMED_OUT), later])
    ex = extract(FakeAxReader(window=root))
    assert later.child_limits == []
    assert ex.text is None


# --- the bounded walk (never recurse AXChildren unbounded) -----------------------------------


def focused_leaf(value: str = "found it") -> FakeNode:
    return FakeNode(role="AXTextArea", attrs={"AXFocused": True, "AXValue": value})


def test_walk_finds_the_focused_descendant_when_focus_is_not_reported() -> None:
    other = FakeNode(role="AXButton", attrs={"AXFocused": False})
    root = window("Code", kids=[other, FakeNode(role="AXGroup", kids=[focused_leaf()])])
    ex = extract(FakeAxReader(window=root), RAW)
    assert (ex.text, ex.text_source, ex.health) == ("found it", "focused_value", "ok")
    assert ex.nodes_visited == 4  # window + button + group + leaf


def test_very_deep_tree_stops_at_the_depth_limit_without_recursion() -> None:
    depth = sys.getrecursionlimit() * 10
    ex = extract(FakeAxReader(window=window(kids=lambda: [chain(depth, focused_leaf())])), RAW)
    assert ex.text is None
    assert ex.health == "partial"
    assert "depth_limit" in ex.reasons
    assert ex.nodes_visited <= LIMITS.max_depth + 2


def test_shallow_chain_is_walked_to_its_leaf() -> None:
    ex = extract(FakeAxReader(window=window(kids=lambda: [chain(5, focused_leaf())])))
    assert ex.text == "found it"


def test_huge_fanout_reads_at_most_max_children_per_node() -> None:
    kids = Many(10**9, lambda i: FakeNode(role="AXCell"))
    root = window(kids=kids)
    ex = extract(FakeAxReader(window=root), RAW)
    assert kids.made <= LIMITS.max_children + 1
    assert all(limit <= LIMITS.max_children + 1 for limit in root.child_limits)
    assert ex.nodes_visited == 1 + LIMITS.max_children  # the window plus one fan-out
    assert "fanout_limit" in ex.reasons
    assert ex.health == "partial"


def test_huge_tree_stops_at_the_node_budget() -> None:
    def wide() -> FakeNode:
        return FakeNode(role="AXGroup", kids=lambda: Many(10**6, lambda i: wide()))

    ex = extract(FakeAxReader(window=window(kids=lambda: Many(10**6, lambda i: wide()))), RAW)
    assert ex.nodes_visited <= LIMITS.max_nodes + 2
    assert "node_budget" in ex.reasons
    assert ex.health == "partial"


def test_cyclic_tree_terminates() -> None:
    ex = extract(FakeAxReader(window=window(kids=lambda: [cyclic()])), RAW)
    assert ex.nodes_visited <= LIMITS.max_nodes + 2
    assert ex.health == "partial"


def test_custom_limits_are_honoured() -> None:
    small = WalkLimits(max_nodes=3, max_depth=2, max_children=2)
    kids = Many(50, lambda i: FakeNode(role="AXCell"))
    ex = extract(
        FakeAxReader(window=window(kids=kids)), GenericAdapter(limits=small, allow_web_area=True)
    )
    assert ex.nodes_visited <= small.max_nodes + 2
    assert kids.made <= small.max_children + 1


@pytest.mark.parametrize(
    "limits",
    [{"max_nodes": 0}, {"max_depth": 0}, {"max_children": 0}, {"max_text_chars": 0}],
)
def test_limits_must_be_positive(limits: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="must be >= 1"):
        WalkLimits(**limits)


# --- huge text: a generous adapter cap, cut on whitespace, never mid-token -------------------


def test_huge_value_is_clipped_on_whitespace_and_marked_truncated() -> None:
    ex = extract(FakeAxReader(window=window(), element=text_area("word " * 300_000)))
    assert ex.text is not None
    assert len(ex.text) <= LIMITS.max_text_chars
    assert ex.text.endswith("word")
    assert ex.truncated
    assert "text_clipped" in ex.reasons
    assert ex.health == "ok"


def test_secret_straddling_the_cut_leaves_no_prefix_behind() -> None:
    secret = github_pat(seeded(21))
    head = "a" * (LIMITS.max_text_chars - len(secret) // 2) + " "
    ex = extract(FakeAxReader(window=window(), element=text_area(head + secret + " tail")))
    assert ex.text is not None
    assert secret[:6] not in ex.text
    assert ex.text == head.rstrip()


def test_huge_value_without_whitespace_is_dropped_not_cut() -> None:
    ex = extract(FakeAxReader(window=window("T"), element=text_area("x" * 200_000)))
    assert ex.text is None
    assert ex.text_source == "none"
    assert "text_unbounded" in ex.reasons


# --- property: any hostile tree yields a schema-valid extraction and stays bounded -----------


@settings(max_examples=150, deadline=None)
@given(seed=st.integers(0, 2**32 - 1))
def test_any_hostile_tree_gives_a_valid_bounded_extraction(seed: int) -> None:
    rng = seeded(seed)
    TIMEOUTS_SERVED.clear()
    win = hostile_tree(rng)
    element = hostile_tree(rng) if rng.random() < 0.5 else None  # half the time: walk
    reader = FakeAxReader(window=win, element=element)  # type: ignore[arg-type]
    ex = extract(reader, RAW)
    assert ex.nodes_visited <= LIMITS.max_nodes + 2
    assert len(set(ex.reasons)) == len(ex.reasons)
    for value in (ex.title, ex.document, ex.text):
        assert value is None or (isinstance(value, str) and value.strip())
    assert ex.text is None or len(ex.text) <= LIMITS.max_text_chars
    assert (ex.text is None) == (ex.text_source == "none")
    assert len(TIMEOUTS_SERVED) <= 1  # the first timeout ends the extraction's AX calls
    if TIMEOUTS_SERVED:  # no path may swallow a timeout: it must reach ax_health
        assert ex.health in ("partial", "timeout")


# --- PR #24 review round 1: an unknown browser reaching the generic adapter --------------------


def _web_page(focused: FakeNode) -> tuple[FakeNode, FakeNode]:
    """A window > web area > group > ``focused`` chain, linked upward with ``AXParent``."""
    win = window("Bank statement - Private Browsing")
    web = FakeNode(role="AXWebArea", attrs={"AXURL": "https://bank.example/", "AXParent": win})
    group = FakeNode(role="AXGroup", attrs={"AXParent": web})
    focused.attrs["AXParent"] = group
    return win, web


def test_focus_inside_a_web_area_is_an_unsupported_browser_and_nothing_is_read() -> None:
    element = text_area(value="balance 1,000", selected="account 12345678")
    win, _ = _web_page(element)
    ex = extract(FakeAxReader(window=win, element=element))
    assert ex.unsupported_browser
    assert (ex.title, ex.document, ex.url, ex.text) == (None, None, None, None)
    assert "AXSelectedText" not in element.reads
    assert "AXValue" not in element.reads
    assert "unsupported_browser" in ex.reasons


def test_focused_web_area_itself_is_an_unsupported_browser() -> None:
    web = FakeNode(role="AXWebArea", attrs={"AXValue": "page text"})
    ex = extract(FakeAxReader(window=window("Page"), element=web))
    assert ex.unsupported_browser
    assert web.reads == []


def test_web_area_found_by_the_focus_walk_is_an_unsupported_browser() -> None:
    leaf = text_area(value="typed")
    leaf.attrs["AXFocused"] = True
    web = FakeNode(role="AXWebArea", kids=[leaf])
    leaf.attrs["AXParent"] = web
    ex = extract(FakeAxReader(window=window("Page", kids=[web]), element=None))
    assert ex.unsupported_browser
    assert ex.text is None


def test_opt_in_generic_web_adapter_reads_a_web_area() -> None:
    """An Electron app the owner routes to ``generic-web`` (DESIGN 4) is read as before."""
    element = text_area(value="message draft")
    win, _ = _web_page(element)
    adapter = GenericAdapter(adapter_id="generic-web", allow_web_area=True)
    ex = extract(FakeAxReader(window=win, element=element), adapter)
    assert not ex.unsupported_browser
    assert ex.text == "message draft"
    assert adapter.adapter_id == "generic-web"


def _assert_nothing_published(ex: Extraction, element: FakeNode) -> None:
    assert ex.unsupported_browser
    assert (ex.title, ex.document, ex.url, ex.text) == (None, None, None, None)
    assert "AXSelectedText" not in element.reads
    assert "AXValue" not in element.reads
    assert "unsupported_browser" in ex.reasons


def _chain(top: FakeNode, depth: int, element: FakeNode) -> list[FakeNode]:
    """``depth`` AXGroups between ``top`` and ``element``, linked upward by ``AXParent``."""
    nodes, parent = [], top
    for _ in range(depth):
        node = FakeNode(role="AXGroup", attrs={"AXParent": parent})
        nodes.append(node)
        parent = node
    element.attrs["AXParent"] = parent
    return nodes


def test_parent_cycle_is_unproven_so_unsupported_browser() -> None:
    """PR #24 review round 2: a chain that never reaches the window proves nothing."""
    a = FakeNode(role="AXGroup")
    b = FakeNode(role="AXGroup", attrs={"AXParent": a})
    a.attrs["AXParent"] = b
    element = text_area(value="plain")
    element.attrs["AXParent"] = a
    _assert_nothing_published(extract(FakeAxReader(window=window(), element=element)), element)


def test_web_area_deeper_than_max_depth_is_still_unsupported_browser() -> None:
    win = window("Bank statement - Private Browsing")
    web = FakeNode(role="AXWebArea", attrs={"AXParent": win})
    element = text_area(value="balance 1,000", selected="account 12345678")
    _chain(web, LIMITS.max_depth + 8, element)
    _assert_nothing_published(extract(FakeAxReader(window=win, element=element)), element)


@pytest.mark.parametrize("hop", [0, 1, 5, 20])
def test_parent_timeout_at_any_hop_publishes_nothing(hop: int) -> None:
    win = window("Bank statement - Private Browsing", document="file:///x")
    element = text_area(value="x")
    nodes = _chain(win, 25, element)
    timed = element if hop == 0 else nodes[-hop]
    timed.timeouts = frozenset({"AXParent"})
    TIMEOUTS_SERVED.clear()
    ex = extract(FakeAxReader(window=win, element=element))
    _assert_nothing_published(ex, element)
    assert ex.health == "timeout"


def test_native_chain_reaching_the_window_is_read() -> None:
    """No over-blocking: a native app whose chain ends at its AXWindow within the limit."""
    win = window("Notes")
    element = text_area(value="plain")
    _chain(win, 10, element)
    ex = extract(FakeAxReader(window=win, element=element))
    assert not ex.unsupported_browser
    assert (ex.title, ex.text) == ("Notes", "plain")


def test_element_without_a_parent_attribute_is_read() -> None:
    ex = extract(FakeAxReader(window=window("Notes"), element=text_area(value="plain")))
    assert not ex.unsupported_browser
    assert ex.text == "plain"


# --- PR #24 review round 3: the guard covers the focused window, not just the focus ----------


def _browser_window(**kids_kw: object) -> tuple[FakeNode, FakeNode]:
    """An unlisted browser's private window: a toolbar with the address bar, plus the page."""
    field = FakeNode(role="AXTextField", attrs={"AXValue": "bank.example/statement"})
    toolbar = FakeNode(role="AXToolbar", kids=[field])
    page = FakeNode(role="AXWebArea", attrs={"AXValue": "balance 1,000"})
    win = window("Bank - Private Browsing", document="https://bank.example/", kids=[toolbar, page])
    field.attrs["AXParent"] = toolbar
    toolbar.attrs["AXParent"] = win
    return win, field


def _dropped(ex: Extraction) -> None:
    assert ex.unsupported_browser
    assert (ex.title, ex.document, ex.url, ex.text) == (None, None, None, None)
    assert "unsupported_browser" in ex.reasons


def test_address_bar_focus_in_an_unknown_browser_is_dropped() -> None:
    win, field = _browser_window()
    _dropped(extract(FakeAxReader(window=win, element=field)))
    assert "AXValue" not in field.reads


def test_nothing_focused_in_an_unknown_browser_is_dropped() -> None:
    win, field = _browser_window()
    field.attrs["AXFocused"] = False
    _dropped(extract(FakeAxReader(window=win)))
    assert "AXValue" not in field.reads


def test_web_area_beyond_the_scan_budget_is_dropped() -> None:
    """The scan cannot prove absence, so it fails closed (DESIGN 4 "Unknown browsers")."""
    small = WalkLimits(max_nodes=5)
    filler = [FakeNode(role="AXGroup") for _ in range(10)]
    page = FakeNode(role="AXWebArea")
    element = text_area(value="plain")
    win = window("Browser", kids=[*filler, page])
    element.attrs["AXParent"] = win
    ex = extract(FakeAxReader(window=win, element=element), GenericAdapter(limits=small))
    _dropped(ex)
    assert "node_budget" in ex.reasons
    assert ex.nodes_visited == 3 + small.max_nodes  # window, focus, one hop, then the cap


@pytest.mark.parametrize(
    "reader",
    [
        pytest.param(lambda: FakeAxReader(window=window("Bank", document="d"), element=TIMED_OUT),
                     id="focused_element"),
        pytest.param(lambda: FakeAxReader(
            window=window("Bank", timeouts=frozenset({"AXDocument"})), element=text_area("x")),
                     id="document"),
        pytest.param(lambda: FakeAxReader(window=TIMED_OUT, element=text_area("x")), id="window"),
        pytest.param(lambda: FakeAxReader(window=window("Bank", kids=TIMED_OUT)),
                     id="children"),
    ],
)  # fmt: skip
def test_a_timeout_before_the_proof_publishes_no_metadata(reader: object) -> None:
    ex = extract(reader())  # type: ignore[operator]
    _dropped(ex)
    assert ex.health == "timeout"


def test_small_native_window_fully_covered_by_the_scan_is_read() -> None:
    field = FakeNode(role="AXTextField", attrs={"AXValue": "hello"})
    group = FakeNode(role="AXGroup", kids=[field, FakeNode(role="AXButton")])
    win = window("Notes", kids=[group])
    field.attrs["AXParent"] = group
    group.attrs["AXParent"] = win
    ex = extract(FakeAxReader(window=win, element=field))
    assert not ex.unsupported_browser
    assert (ex.title, ex.text, ex.health) == ("Notes", "hello", "ok")


def test_small_native_window_with_the_focus_found_by_the_walk_is_read() -> None:
    other = FakeNode(role="AXButton", attrs={"AXFocused": False})
    root = window("Code", kids=[other, FakeNode(role="AXGroup", kids=[focused_leaf()])])
    ex = extract(FakeAxReader(window=root))
    assert (ex.text, ex.health) == ("found it", "ok")
    assert ex.nodes_visited == 4 + 3  # the focus walk, then the scan of the same 3 nodes


@pytest.mark.parametrize(
    "kids",
    [
        pytest.param(lambda: Many(10**6, lambda i: FakeNode(role="AXCell")), id="fanout"),
        pytest.param(lambda: [chain(LIMITS.max_depth + 5, FakeNode())], id="depth"),
        pytest.param(lambda: [cyclic()], id="cycle"),
    ],
)
def test_native_window_too_large_to_scan_is_dropped(kids: object) -> None:
    """The accepted trade-off (DESIGN 4): an unrouted native app whose window tree exceeds the
    walk caps cannot be proven page-free and is dropped. Route it to keep it."""
    element = text_area(value="plain")
    win = window("Big native app", kids=kids)  # type: ignore[arg-type]
    element.attrs["AXParent"] = win
    _dropped(extract(FakeAxReader(window=win, element=element)))
    assert "AXValue" not in element.reads


@settings(max_examples=150, deadline=None)
@given(seed=st.integers(0, 2**32 - 1))
def test_any_hostile_tree_guarded_publishes_nothing_or_was_proven(seed: int) -> None:
    rng = seeded(seed)
    TIMEOUTS_SERVED.clear()
    win = hostile_tree(rng)
    element = hostile_tree(rng) if rng.random() < 0.5 else None
    ex = extract(FakeAxReader(window=win, element=element))  # type: ignore[arg-type]
    assert ex.nodes_visited <= 2 * LIMITS.max_nodes + LIMITS.max_depth + 2
    assert len(TIMEOUTS_SERVED) <= 1
    if ex.unsupported_browser:
        _dropped(ex)
    elif TIMEOUTS_SERVED:  # proven page-free first; only the text read then timed out
        assert ex.text is None


# --- issue #28 acceptance: collections are not scanned (owner decision 2026-12-09) ----------

COLLECTION_ROLES = ("AXTable", "AXOutline", "AXList")


def _native_window_with(collection: FakeNode) -> tuple[FakeNode, FakeNode]:
    """A window holding a collection beside a small toolbar; the focus is a field outside it."""
    field = FakeNode(role="AXTextField", attrs={"AXValue": "query"})
    toolbar = FakeNode(role="AXToolbar", kids=[field, FakeNode(role="AXButton")])
    scroll = FakeNode(role="AXScrollArea", kids=[collection])
    win = window("Activity", kids=[toolbar, scroll])
    field.attrs["AXParent"] = toolbar
    toolbar.attrs["AXParent"] = win
    return win, field


def _rows(n: int) -> Many:
    return Many(n, lambda i: FakeNode(role="AXRow", kids=[FakeNode(role="AXCell", kids=[
        FakeNode(role="AXTextField", attrs={"AXValue": "cell"})])]))  # fmt: skip


@pytest.mark.parametrize("role", COLLECTION_ROLES)
def test_a_collection_larger_than_the_scan_caps_does_not_drop_the_frame(role: str) -> None:
    """Activity Monitor (741 rows in an AXOutline) and Finder (rows over the 200-node budget)
    dropped as unsupported_browser with no web area anywhere (owner observe run, #28)."""
    win, field = _native_window_with(FakeNode(role=role, kids=_rows(10**4)))
    ex = extract(FakeAxReader(window=win, element=field))
    assert not ex.unsupported_browser
    assert (ex.title, ex.text, ex.health) == ("Activity", "query", "ok")
    assert not {"fanout_limit", "node_budget"} & set(ex.reasons)


@pytest.mark.parametrize("role", COLLECTION_ROLES)
def test_a_collection_whose_children_cannot_be_read_is_not_scanned(role: str) -> None:
    """Reminders: a fast AXChildren failure inside its outline dropped the frame."""
    win, field = _native_window_with(FakeNode(role=role, kids=TIMED_OUT))
    ex = extract(FakeAxReader(window=win, element=field))
    assert not ex.unsupported_browser
    assert ex.text == "query"


@pytest.mark.parametrize("role", COLLECTION_ROLES)
def test_focus_inside_a_web_area_in_a_collection_cell_is_still_dropped(role: str) -> None:
    """The parent chain from the focus is not pruned."""
    inner = text_area(value="page text")
    page = FakeNode(role="AXWebArea", kids=[inner])
    cell = FakeNode(role="AXCell", kids=[page])
    collection = FakeNode(role=role, kids=[cell])
    win, _ = _native_window_with(collection)
    inner.attrs["AXParent"] = page
    page.attrs["AXParent"] = cell
    cell.attrs["AXParent"] = collection
    collection.attrs["AXParent"] = win
    ex = extract(FakeAxReader(window=win, element=inner))
    _dropped(ex)
    assert "AXValue" not in inner.reads


@pytest.mark.parametrize("container", ["AXGroup", "AXScrollArea", "AXSplitGroup"])
def test_a_web_area_beside_a_collection_is_still_found(container: str) -> None:
    """Only collections are pruned: a Mail-shaped pane next to the message list drops."""
    page = FakeNode(role=container, kids=[FakeNode(role="AXWebArea")])
    win, field = _native_window_with(FakeNode(role="AXTable", kids=_rows(3)))
    kids = win.kids
    assert isinstance(kids, list)
    kids.append(page)
    _dropped(extract(FakeAxReader(window=win, element=field)))


@pytest.mark.parametrize("role", COLLECTION_ROLES)
def test_accepted_risk_a_web_area_inside_an_unfocused_collection_cell_is_not_found(
    role: str,
) -> None:
    """The owner-accepted residual risk (2026-12-09, provisional; DESIGN v1.38): the window
    scan does not look inside collections, so a web area embedded in a cell is not found
    unless the focus is inside it. Pinned so that a change to it is deliberate."""
    cell = FakeNode(role="AXCell", kids=[FakeNode(role="AXWebArea")])
    win, field = _native_window_with(
        FakeNode(role=role, kids=[FakeNode(role="AXRow", kids=[cell])])
    )
    ex = extract(FakeAxReader(window=win, element=field))
    assert not ex.unsupported_browser


def test_search_still_matches_a_pruned_node_but_does_not_enter_it() -> None:
    from seesaw.capture.adapters.base import Probe, search

    inner = FakeNode(role="AXWebArea")
    listing = FakeNode(role="AXList", kids=[inner])
    root = window("w", kids=[listing])
    prune = frozenset({"AXList"})
    found, complete = search(root, lambda n, p: n.role == "AXList", LIMITS, Probe(), prune=prune)
    assert found is listing
    assert complete
    found, complete = search(root, lambda n, p: n.role == "AXWebArea", LIMITS, Probe(), prune=prune)
    assert (found, complete) == (None, True)
    assert listing.child_limits == []
