"""K4: the browser adapter (Chrome, Safari; other Chromium browsers by config) over fake AX
trees (FR-008, FR-024, SPEC US3, DESIGN 4 "Browser adapter as built").

The window title, the URL from the web area (sanitised), the selected text, else a bounded
excerpt of the page's rendered text (AC3.1, AC3.2). Private windows are detected before any
URL or text is read and nothing more is read once they are (AC3.3). Chromium's tree is woken
with ``AXManualAccessibility``, once per pid, never ``AXEnhancedUserInterface`` (AC3.4). The
golden extractions are data in ``golden/browser/*.json``; secret-shaped values in them are
``{"planted": ...}`` specs built at runtime, never literals.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from urllib.parse import quote

import pytest
from ax_fakes import (
    TIMEOUTS_SERVED,
    FakeAxReader,
    FakeNode,
    Many,
    hostile_tree,
    spec_node,
    spec_value,
    window,
)
from capture_fakes import FakePublisher, rig
from hypothesis import given, settings
from hypothesis import strategies as st
from planted import (
    PLANTERS,
    github_pat,
    high_entropy,
    jwt,
    private_key_block,
    secret_part,
    seeded,
)

from seesaw.capture.adapters.base import WalkLimits
from seesaw.capture.adapters.browser import (
    CHROMIUM_BUNDLE_IDS,
    SAFARI_BUNDLE_IDS,
    BrowserAdapter,
    chrome_app_adapter,
    chromium_adapter,
    safari_adapter,
)
from seesaw.capture.adapters.generic import GenericAdapter
from seesaw.capture.adapters.registry import AdapterRegistry, default_registry
from seesaw.capture.ports import TIMED_OUT, AppInfo, Extraction
from seesaw.contracts.models import Ax, RawEvent
from seesaw.privacy.scrubber import GitleaksScrubber

PID = 77
CHROME = AppInfo(pid=5150, bundle_id="com.google.Chrome", name="Google Chrome")
SAFARI = AppInfo(pid=5151, bundle_id="com.apple.Safari", name="Safari")
GOLDEN = sorted((Path(__file__).parent / "golden" / "browser").glob("*.json"))


@pytest.fixture(autouse=True)
def _fresh_timeouts() -> None:
    TIMEOUTS_SERVED.clear()


def extract(reader: FakeAxReader, adapter: BrowserAdapter | None = None) -> Extraction:
    result = (adapter or chromium_adapter()).extract(reader, PID)
    assert result is not None
    Ax(health=result.health, reasons=list(result.reasons), elapsed_ms=0,
       nodes_visited=result.nodes_visited)  # fmt: skip
    return result


def static(value: object) -> FakeNode:
    return FakeNode(role="AXStaticText", attrs={"AXValue": value})


def web_area(url: object = None, kids: object = (), **attrs: object) -> FakeNode:
    a: dict[str, object] = dict(attrs)
    if url is not None:
        a["AXURL"] = url
    return FakeNode(role="AXWebArea", attrs=a, kids=kids)  # type: ignore[arg-type]


def page(*texts: str, url: str = "https://example.com/p") -> tuple[FakeNode, FakeNode]:
    """A window holding one web area of static texts; returns (window, web area)."""
    web = web_area(url, [static(t) for t in texts])
    return window("Page", kids=[web]), web


def publish(app: AppInfo, reader: FakeAxReader, *, real_scrubber: bool = True) -> list[bytes]:
    r = rig(
        reader=reader,
        resolver=default_registry(),
        scrubber=GitleaksScrubber() if real_scrubber else None,
    )
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXFocusedUIElementChanged")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    return [data for _, data, _ in pub.sent]


# --- golden extractions ---------------------------------------------------------------------


def test_golden_set_covers_both_browsers_and_the_key_cases() -> None:
    assert len(GOLDEN) >= 12
    bundles = {json.loads(p.read_text(encoding="utf-8"))["bundle_id"] for p in GOLDEN}
    channels = {*CHROMIUM_CHANNELS, "com.apple.SafariTechnologyPreview"}  # routed, no goldens
    assert bundles == {*CHROMIUM_BUNDLE_IDS, *SAFARI_BUNDLE_IDS} - channels


@pytest.mark.parametrize("path", GOLDEN, ids=lambda p: p.stem)
def test_golden_extraction(path: Path) -> None:
    case = json.loads(path.read_text(encoding="utf-8"))
    win, element = spec_node(case["window"]), spec_node(case["element"])
    reader = FakeAxReader(window=win, element=element)
    adapter = default_registry()(case["bundle_id"])
    assert isinstance(adapter, BrowserAdapter)
    ex = extract(reader, adapter)
    want = dict(case["expected"])
    want["text"] = spec_value(want["text"])
    want["reasons"] = tuple(want["reasons"])
    got = {name: getattr(ex, name) for name in want}
    assert got == want
    nodes = {"window": win, "element": element}
    for which, names in case.get("unread", {}).items():
        node = nodes[which]
        assert isinstance(node, FakeNode)
        assert not set(names) & set(node.reads), f"{which} read {node.reads}"


# --- AC3.4: the Chromium wake ----------------------------------------------------------------


def test_chromium_prepare_writes_manual_accessibility_once_on_the_app_element() -> None:
    reader = FakeAxReader()
    chromium_adapter().prepare(reader, PID)
    assert reader.calls == ["app", "set_attr"]
    assert reader.writes == [(reader.app_node, "AXManualAccessibility", True)]


def test_safari_prepare_makes_no_reader_calls() -> None:
    reader = FakeAxReader()
    safari_adapter().prepare(reader, PID)
    assert reader.calls == []


@pytest.mark.parametrize("result", [True, False, TIMED_OUT], ids=["ok", "refused", "timeout"])
def test_wake_outcome_is_logged_and_never_retried_or_raised(
    result: object, caplog: pytest.LogCaptureFixture
) -> None:
    reader = FakeAxReader(set_result=result)  # type: ignore[arg-type]
    with caplog.at_level(logging.DEBUG):
        chromium_adapter().prepare(reader, PID)
    assert reader.calls == ["app", "set_attr"]
    [record] = [r for r in caplog.records if getattr(r, "event", None) == "capture_browser_wake"]
    outcome = {True: "ok", False: "refused", TIMED_OUT: "timeout"}[result]  # type: ignore[index]
    assert record.fields == {"pid": PID, "adapter": "browser", "outcome": outcome}  # type: ignore[attr-defined]


def test_wake_is_once_per_pid_through_the_service_and_again_after_relaunch() -> None:
    win, _ = page("hello")
    reader = FakeAxReader(window=win)
    r = rig(reader=reader, resolver=default_registry())
    r.service.on_launch(CHROME)
    for _ in range(3):
        r.service.signal(CHROME.pid, "AXFocusedUIElementChanged")
        r.clock.advance(1000)
        r.service.step()
    assert [name for _, name, _ in reader.writes] == ["AXManualAccessibility"]
    r.service.on_terminate(CHROME.pid)
    r.service.on_launch(CHROME)
    r.service.signal(CHROME.pid, "activate")
    r.clock.advance(1000)
    r.service.step()
    assert [name for _, name, _ in reader.writes] == ["AXManualAccessibility"] * 2
    assert all(name != "AXEnhancedUserInterface" for _, name, _ in reader.writes)
    assert all(value is True for _, _, value in reader.writes)


def test_timed_out_wake_still_publishes_the_frame() -> None:
    win, _ = page("hello world")
    reader = FakeAxReader(window=win, set_result=TIMED_OUT)
    [data] = publish(CHROME, reader)
    assert RawEvent.model_validate_json(data).text is not None


def test_safari_is_never_written_through_the_service() -> None:
    win, _ = page("hello")
    reader = FakeAxReader(window=win)
    assert len(publish(SAFARI, reader)) == 1
    assert reader.writes == []


# --- AC3.3 / FR-024: private windows ---------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    ["New Incognito Tab", "Docs - Incognito", "docs (incognito)", "x INCOGNITO y"],
)
def test_incognito_title_reads_nothing_more(title: str) -> None:
    web = web_area("https://example.com/", [static("secret page")])
    win = window(title, kids=[web], document="https://example.com/")
    reader = FakeAxReader(window=win, element=web)
    ex = extract(reader)
    assert ex.private
    assert (ex.title, ex.url, ex.text, ex.document) == (None, None, None, None)
    assert reader.calls == ["focused_window"]
    assert win.reads == ["AXTitle"]
    assert web.reads == []
    assert web.child_limits == []


@pytest.mark.parametrize("title", ["Incognito mode explained", "incognitoish", "Private equity"])
def test_chromium_title_marker_is_a_whole_word(title: str) -> None:
    win, _ = page("x")
    win.attrs["AXTitle"] = title
    ex = extract(FakeAxReader(window=win))
    assert ex.private == (title == "Incognito mode explained")


@pytest.mark.parametrize("title", ["Private Browsing", "Start Page - Private Browsing"])
def test_safari_private_browsing_title_is_private(title: str) -> None:
    win, _ = page("x")
    win.attrs["AXTitle"] = title
    assert extract(FakeAxReader(window=win), safari_adapter()).private


@pytest.mark.parametrize("value", ["BrowserWindow-Incognito", "PrivateBrowsingWindow"])
@pytest.mark.parametrize("make", [chromium_adapter, safari_adapter])
def test_private_marker_in_the_identifier(value: str, make: object) -> None:
    win, web = page("x")
    win.attrs["AXIdentifier"] = value
    reader = FakeAxReader(window=win, element=web)
    ex = extract(reader, make())  # type: ignore[operator]
    assert ex.private
    assert reader.calls == ["focused_window"]
    assert web.reads == []


def test_marker_attribute_timeout_is_private_and_stops() -> None:
    win, web = page("x")
    win.timeouts = frozenset({"AXIdentifier"})
    reader = FakeAxReader(window=win, element=web)
    ex = extract(reader)
    assert ex.private
    assert reader.calls == ["focused_window"]
    assert len(TIMEOUTS_SERVED) == 1


def test_title_timeout_is_a_plain_timeout_with_nothing_read() -> None:
    win, web = page("x")
    win.timeouts = frozenset({"AXTitle"})
    reader = FakeAxReader(window=win, element=web)
    ex = extract(reader)
    assert (ex.private, ex.health, ex.title) == (False, "timeout", None)
    assert reader.calls == ["focused_window"]
    assert win.reads == ["AXTitle"]


def test_no_window_is_empty_and_reads_nothing_more() -> None:
    reader = FakeAxReader(window=None, element=web_area("https://x.example/", [static("t")]))
    ex = extract(reader)
    assert (ex.health, ex.reasons, ex.private) == ("empty", ("no_window",), False)
    assert reader.calls == ["focused_window"]


def test_private_window_publishes_nothing_end_to_end() -> None:
    web = web_area("https://bank.example/", [static("balance 1,000")])
    reader = FakeAxReader(window=window("Bank - Incognito", kids=[web]))
    r = rig(reader=reader, resolver=default_registry())
    r.service.on_launch(CHROME)
    r.service.signal(CHROME.pid, "activate")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    assert pub.sent == []
    assert r.service.counters()["private_window"] == 1


def test_custom_markers_extend_the_defaults() -> None:
    adapter = BrowserAdapter(
        "browser",
        wake=True,
        title_markers=("guest",),
        attribute_markers=(),
        marker_attributes=(),
    )
    win, _ = page("x")
    win.attrs["AXTitle"] = "Guest session"
    reader = FakeAxReader(window=win)
    assert extract(reader, adapter).private
    assert win.reads == ["AXTitle"]


# --- AC3.1: the URL ---------------------------------------------------------------------------


def test_url_comes_from_the_web_area_and_is_sanitised() -> None:
    web = web_area("https://u:pw@Example.com/a;jsessionid=Z/b?q=words&page=2#frag", [static("t")])
    ex = extract(FakeAxReader(window=window("t", kids=[web])))
    assert ex.url == "https://example.com/a/b?q=&page="


def test_axdocument_is_the_url_fallback_never_the_document() -> None:
    web = web_area(None, [static("t")])
    win = window("t", kids=[web], document="https://example.com/x?token=abc#f")
    ex = extract(FakeAxReader(window=win), safari_adapter())
    assert (ex.url, ex.document) == ("https://example.com/x?token=", None)


def test_non_string_url_is_ignored() -> None:
    web = web_area(object(), [static("t")])
    win = window("t", kids=[web])
    ex = extract(FakeAxReader(window=win))
    assert ex.url is None
    assert "AXDocument" in win.reads


def test_unusable_url_is_dropped_with_a_reason() -> None:
    web = web_area("https://exa%2Emple.com/x", [static("t")])
    ex = extract(FakeAxReader(window=window("t", kids=[web])))
    assert ex.url is None
    assert "url_dropped" in ex.reasons


def test_url_timeout_stops_everything() -> None:
    web = web_area("https://x/", [static("never")])
    web.timeouts = frozenset({"AXURL"})
    win = window("t", kids=[web])
    reader = FakeAxReader(window=win, element=web)
    ex = extract(reader)
    assert (ex.health, ex.title, ex.text) == ("partial", "t", None)
    assert web.reads == ["AXURL"]
    assert "AXDocument" not in win.reads
    assert len(TIMEOUTS_SERVED) == 1


_URL_POSITIONS = {
    "query": "https://example.com/cb?token={enc}",
    "fragment": "https://example.com/cb#access_token={enc}",
    "bare-query": "https://example.com/cb?{enc}",
    "userinfo": "https://u:{enc}@example.com/",
    "param": "https://example.com/p;sid={enc}/x",
    "data": "data:text/plain,{enc}",
    "view-source": "view-source:https://example.com/?k={enc}",
}


@pytest.mark.parametrize("position", sorted(_URL_POSITIONS))
@pytest.mark.parametrize("name", sorted(PLANTERS))
def test_no_planted_token_in_a_url_is_published(name: str, position: str) -> None:
    """End to end through the capture service and the real scrubber: no 12-char run of the
    secret, raw or percent-encoded, reaches the raw event, from the URL or a URL title."""
    planted = PLANTERS[name](seeded(17))
    secret = secret_part(name, planted)
    enc = quote(planted, safe="")
    url = _URL_POSITIONS[position].format(enc=enc)
    web = web_area(url, [static("page text")])
    reader = FakeAxReader(window=window(url, kids=[web]))
    [data] = publish(CHROME, reader)
    body = data.decode()
    for piece in (secret, enc, json.dumps(secret)[1:-1]):
        runs = {piece[i : i + 12] for i in range(max(1, len(piece) - 11))}
        assert not [run for run in runs if run in body], (position, name)


@pytest.mark.parametrize(
    "token",
    [github_pat(seeded(21)), high_entropy(seeded(22)), jwt(seeded(23)), "9f" * 20],
    ids=["github-pat", "high-entropy", "jwt", "hex"],
)
@pytest.mark.parametrize("encoded", [False, True])
def test_path_tokens_are_not_published(token: str, encoded: bool) -> None:
    seg = "".join(f"%{b:02X}" for b in token.encode()) if encoded else token
    url = f"https://example.com/reset/{seg}"
    reader = FakeAxReader(window=window("Reset", kids=[web_area(url, [static("x")])]))
    [data] = publish(CHROME, reader)
    assert token[3:15] not in data.decode()
    assert RawEvent.model_validate_json(data).window.url == "https://example.com/reset/{token}"


# --- AC3.2: selected text, else the excerpt ---------------------------------------------------


def test_selection_on_the_focused_element_wins_and_the_page_is_not_walked() -> None:
    web = web_area("https://x.example/", [static("page")])
    field = FakeNode(role="AXTextArea", attrs={"AXSelectedText": "chosen words"})
    reader = FakeAxReader(window=window("t", kids=[web]), element=field)
    ex = extract(reader)
    assert (ex.text, ex.text_source, ex.health) == ("chosen words", "selected_text", "ok")
    assert field.reads == ["AXSelectedText"]
    assert web.child_limits == []
    assert web.reads == ["AXURL"]
    assert "AXValue" not in field.reads


def test_selection_falls_back_to_the_web_area() -> None:
    web = web_area("https://x.example/", [static("page")], AXSelectedText="from the page")
    field = FakeNode(role="AXLink", attrs={})
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=field))
    assert (ex.text, ex.text_source) == ("from the page", "selected_text")


def test_selection_timeout_does_not_fall_through_to_the_excerpt() -> None:
    web = web_area("https://x.example/", [static("page")])
    web.timeouts = frozenset({"AXSelectedText"})
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=web))
    assert (ex.text, ex.health) == (None, "partial")
    assert web.child_limits == []
    assert len(TIMEOUTS_SERVED) == 1


def test_huge_selection_keeps_its_head() -> None:
    web = web_area("https://x.example/", [], AXSelectedText="word " * 300_000)
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=web))
    assert ex.text is not None
    assert ex.text.startswith("word word")
    assert len(ex.text) <= WalkLimits().max_text_chars
    assert ex.truncated


def test_excerpt_is_capped_at_8_kib_and_cut_at_whitespace() -> None:
    full = "".join(f"sentence number {i} goes here. " for i in range(2000))
    win, _ = page(full[:30_000], full[30_000:])
    ex = extract(FakeAxReader(window=win))
    assert ex.text is not None
    assert 8000 < len(ex.text.encode()) <= 8192
    assert full.startswith(ex.text)
    assert full[len(ex.text)].isspace()
    assert ex.truncated
    assert "text_clipped" in ex.reasons


def test_multibyte_excerpt_is_capped_in_bytes_not_characters() -> None:
    win, _ = page("构建 " * 3000)
    ex = extract(FakeAxReader(window=win))
    assert ex.text is not None
    assert 8000 < len(ex.text.encode()) <= 8192
    assert ex.text.endswith("构建")


def test_excerpt_of_one_unbroken_run_over_the_cap_is_dropped() -> None:
    win, _ = page("x" * 20_000)
    ex = extract(FakeAxReader(window=win))
    assert ex.text is None
    assert "text_unbounded" in ex.reasons
    assert ex.health == "degraded"


def test_excerpt_does_not_descend_into_static_text_or_read_other_roles() -> None:
    inner = static("inline box duplicate")
    label = FakeNode(role="AXStaticText", attrs={"AXValue": "label"}, kids=[inner])
    button = FakeNode(role="AXButton", attrs={"AXValue": "nope", "AXTitle": "nope"})
    web = web_area("https://x.example/", [label, button])
    ex = extract(FakeAxReader(window=window("t", kids=[web])))
    assert ex.text == "label"
    assert label.child_limits == []
    assert button.reads == []


def test_fanout_cap_ends_the_excerpt_and_never_skips_ahead() -> None:
    limits = WalkLimits(max_children=3)
    group = FakeNode(role="AXGroup", kids=[static(f"a{i} ") for i in range(10)])
    web = web_area("https://x.example/", [group, static("AFTER")])
    adapter = BrowserAdapter("browser", wake=True, limits=limits)
    ex = extract(FakeAxReader(window=window("t", kids=[web])), adapter)
    assert ex.text == "a0 a1 a2"
    assert "fanout_limit" in ex.reasons
    assert ex.truncated


def test_node_budget_ends_the_excerpt_and_drops_the_partial_word() -> None:
    limits = WalkLimits(max_nodes=2)
    web = web_area("https://x.example/", [static("one "), static("two thr"), static("ee four")])
    adapter = BrowserAdapter("browser", wake=True, limits=limits)
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=web), adapter)
    assert ex.text == "one two"
    assert "node_budget" in ex.reasons
    assert ex.truncated


def nav(*kids: FakeNode) -> FakeNode:
    return FakeNode(role="AXGroup", subrole="AXLandmarkNavigation", kids=list(kids))


def excerpt_of(*kids: FakeNode, limits: WalkLimits | None = None) -> Extraction:
    web = web_area("https://x.example/", list(kids))
    adapter = BrowserAdapter("browser", wake=True, limits=limits or WalkLimits())
    return extract(FakeAxReader(window=window("t", kids=[web]), element=web), adapter)


def test_a_long_menu_does_not_use_up_the_excerpt() -> None:
    """Gemini, 2026-12-30: its chat list came first and used the whole node budget."""
    items = [FakeNode(role="AXGroup", kids=[static(f"chat {i} ")]) for i in range(50)]
    menus = [nav(*items) for _ in range(6)]
    main = FakeNode(
        role="AXGroup", subrole="AXLandmarkMain", kids=[*menus, static("the agent's answer")]
    )
    ex = excerpt_of(main)
    assert ex.text == "the agent's answer"
    assert not ex.truncated
    assert ex.reasons == ()
    assert all(not item.reads for item in items)


def test_a_skipped_menu_leaves_a_line_break() -> None:
    assert excerpt_of(static("before"), nav(static("menu")), static("after")).text == (
        "before\nafter"
    )


def test_a_page_that_is_only_a_menu_keeps_its_text() -> None:
    ex = excerpt_of(nav(static("Home "), static("Docs")), FakeNode(role="AXTextField"))
    assert ex.text == "Home Docs"


def test_a_secure_field_in_a_menu_is_not_read_when_the_menu_is() -> None:
    """The second walk, with the menus, for a page that has no other text."""
    secret = FakeNode(role="AXTextField", subrole="AXSecureTextField", attrs={"AXValue": "x9"})
    ex = excerpt_of(nav(static("Home "), secret, static("Docs")))
    assert ex.text == "Home \nDocs"
    assert "AXValue" not in secret.reads


def test_a_timeout_after_a_skipped_menu_does_not_start_over() -> None:
    menu = static("menu")
    ex = excerpt_of(nav(menu), FakeNode(role="AXGroup", kids=TIMED_OUT))
    assert ex.text is None
    assert "children_timeout" in ex.reasons
    assert not menu.reads


def test_the_menu_fallback_is_bounded_too() -> None:
    menu = nav(*[static(f"m{i} ") for i in range(30)])
    ex = excerpt_of(menu, limits=WalkLimits(max_nodes=8))
    assert ex.text is not None
    assert ex.text.startswith("m0 m1")
    assert ex.truncated
    assert ex.nodes_visited <= 2 * 8 + 2  # the window and the focused element are extra


def test_excerpt_child_timeout_is_partial_and_stops() -> None:
    late = FakeNode(role="AXGroup", kids=TIMED_OUT)
    web = web_area("https://x.example/", [static("kept words "), late, static("never")])
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=web))
    assert (ex.text, ex.health) == ("kept words", "partial")
    assert len(TIMEOUTS_SERVED) == 1


def test_excerpt_of_a_huge_page_is_bounded() -> None:
    web = web_area("https://x.example/", Many(10**9, lambda i: static(f"w{i} ")))
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=web))
    assert ex.nodes_visited <= 2 * WalkLimits().max_nodes + 2
    assert ex.text is not None


# --- a private key on a page: the excerpt must not split a marker ----------------------------

KEY_LINES = 40


def key_page(seed: int, *, lines: int = KEY_LINES, end: bool = True) -> tuple[str, list[str]]:
    block = private_key_block(seeded(seed), lines=lines)
    rows = block.split("\n")
    if not end:
        rows = rows[:-1]
    return "\n".join(rows), rows[1 : lines + 1]


def leaks(text: str | None, body: list[str]) -> list[str]:
    if not text:
        return []
    return [line[i : i + 16] for line in body for i in range(49) if line[i : i + 16] in text]


def published_text(nodes: list[FakeNode]) -> str | None:
    reader = FakeAxReader(window=window("Key", kids=[web_area("https://x.example/k", nodes)]))
    out = publish(CHROME, reader)
    if not out:
        return None
    event = RawEvent.model_validate_json(out[0])
    return event.text.value if event.text else None


@settings(max_examples=120, deadline=None)
@given(seed=st.integers(0, 2**16), cut=st.integers(0, 40), end=st.booleans())
def test_key_split_across_two_nodes_anywhere_is_not_published(
    seed: int, cut: int, end: bool
) -> None:
    key, body = key_page(seed, end=end)
    text = "Here is my key: " + key + " thanks"
    at = len("Here is my key: ") + cut  # anywhere inside the BEGIN marker and just after
    assert leaks(published_text([static(text[:at]), static(text[at:])]), body) == []


@pytest.mark.parametrize("end", [True, False])
def test_key_with_one_node_per_line_is_not_published(end: bool) -> None:
    key, body = key_page(3, end=end)
    assert leaks(published_text([static(row) for row in key.split("\n")]), body) == []


def test_key_longer_than_the_excerpt_is_not_published() -> None:
    key, body = key_page(4, lines=200)
    assert len(key.encode()) > 8192
    assert leaks(published_text([static("intro "), static(key)]), body) == []


def test_fanout_cap_landing_mid_key_publishes_no_body() -> None:
    key, body = key_page(5, lines=120)
    rows = [static(row) for row in key.split("\n")]
    assert leaks(published_text(rows), body) == []


def test_text_before_a_key_is_kept() -> None:
    key, _ = key_page(6)
    reader = FakeAxReader(
        window=window(
            "Key", kids=[web_area("https://x.example/k", [static("Setup steps: "), static(key)])]
        )
    )
    ex = extract(reader)
    assert ex.text == "Setup steps:"
    assert "private_key_cut" in ex.reasons


# --- properties ------------------------------------------------------------------------------

_PIECES = st.sampled_from(["alpha ", "beta", " gamma", "delta. ", "x", " ", "ε ", "token"])


def _doc(rng_seed: int, depth: int = 0) -> FakeNode:
    rng = seeded(rng_seed)
    roll = rng.random()
    if depth >= 3 or roll < 0.4:
        return static(rng.choice(["alpha ", "beta", " gamma", "delta. ", "x", " ", "ε "]))
    if roll < 0.5:
        return FakeNode(role="AXTextField", attrs={"AXValue": "typed"})
    n = rng.choice([0, 1, 2, 5, 9])
    subrole = "AXLandmarkNavigation" if roll > 0.9 else None
    return FakeNode(
        role="AXGroup",
        subrole=subrole,
        kids=[_doc(rng.getrandbits(32), depth + 1) for _ in range(n)],
    )


def _full_text(node: FakeNode, *, menus: bool) -> str:
    """Document-order text without caps, with editable subtrees (and menus, unless asked
    for) as a line break."""
    out: list[str] = []

    def visit(n: FakeNode) -> None:
        for kid in n.kids:  # type: ignore[union-attr]
            assert isinstance(kid, FakeNode)
            if kid.role == "AXStaticText":
                out.append(str(kid.attrs["AXValue"]))
            elif kid.role == "AXTextField" or (kid.subrole == "AXLandmarkNavigation" and not menus):
                out.append("\n")
            else:
                visit(kid)

    visit(node)
    return "".join(out)


@settings(max_examples=300, deadline=None)
@given(
    seed=st.integers(0, 2**32 - 1),
    nodes=st.integers(1, 40),
    children=st.integers(1, 9),
    depth=st.integers(1, 5),
)
def test_excerpt_is_a_whole_word_prefix_of_the_page_in_document_order(
    seed: int, nodes: int, children: int, depth: int
) -> None:
    web = web_area("https://x.example/", [_doc(seed)])
    limits = WalkLimits(max_nodes=nodes, max_children=children, max_depth=depth)
    adapter = BrowserAdapter("browser", wake=True, limits=limits)
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=web), adapter)
    if ex.text is None:
        return
    assert ex.text == ex.text.strip()
    norm = _normalise(_full_text(web, menus=False))
    if not norm.startswith(ex.text):  # no text before a cap without the menus: read with them
        norm = _normalise(_full_text(web, menus=True))
    assert norm.startswith(ex.text)
    rest = norm[len(ex.text) :]
    assert rest == "" or rest[0].isspace()
    assert "typed" not in ex.text


def _normalise(text: str) -> str:
    """The adapter collapses runs of skipped-field breaks and strips the ends."""
    out: list[str] = []
    for ch in text:
        if ch == "\n" and out and out[-1] == "\n":
            continue
        out.append(ch)
    return "".join(out).lstrip()


@settings(max_examples=150, deadline=None)
@given(seed=st.integers(0, 2**32 - 1), make=st.sampled_from([chromium_adapter, safari_adapter]))
def test_any_hostile_tree_gives_a_valid_bounded_browser_extraction(seed: int, make: object) -> None:
    rng = seeded(seed)
    TIMEOUTS_SERVED.clear()
    roles = ("AXGroup", "AXWebArea", "AXStaticText", "AXTextField", None)
    junk = ["https://u:p@x.example/a?b=c#d", "data:text/html,zz", "Incognito", "x" * 20_000]
    extra = ("AXURL", "AXIdentifier")
    win = hostile_tree(rng, junk=junk, roles=roles, extra_names=extra)
    element = (
        hostile_tree(rng, junk=junk, roles=roles, extra_names=extra) if rng.random() < 0.5 else None
    )
    ex = extract(FakeAxReader(window=win, element=element), make())  # type: ignore[arg-type,operator]
    assert ex.nodes_visited <= 2 * WalkLimits().max_nodes + 2
    assert len(set(ex.reasons)) == len(ex.reasons)
    assert (ex.text is None) == (ex.text_source == "none")
    assert ex.document is None
    if ex.text_source == "web_excerpt":
        assert ex.text is not None
        assert len(ex.text.encode()) <= 8192
    if ex.url is not None:
        assert "#" not in ex.url
        if "://" in ex.url:
            assert "@" not in ex.url.split("://", 1)[1].split("/", 1)[0]
    if ex.private:
        assert (ex.title, ex.url, ex.text) == (None, None, None)
    assert len(TIMEOUTS_SERVED) <= 1
    if TIMEOUTS_SERVED:
        assert ex.health in ("partial", "timeout")


# --- registry ---------------------------------------------------------------------------------


def test_default_registry_routes_the_browsers() -> None:
    r = default_registry()
    chrome, safari = r("com.google.Chrome"), r("com.apple.Safari")
    assert isinstance(chrome, BrowserAdapter)
    assert isinstance(safari, BrowserAdapter)
    assert (chrome.adapter_id, chrome.version, chrome.wake) == ("browser", "1.0.0", True)
    assert (safari.adapter_id, safari.version, safari.wake) == ("safari", "1.0.0", False)
    assert r.routes["com.google.chrome"] == "browser"
    assert r.routes["com.apple.safari"] == "safari"


CHROMIUM_CHANNELS = (
    "com.google.Chrome.beta",
    "com.google.Chrome.dev",
    "com.google.Chrome.canary",
    "com.microsoft.edgemac.Beta",
    "com.microsoft.edgemac.Dev",
    "com.microsoft.edgemac.Canary",
    "com.brave.Browser.beta",
    "com.brave.Browser.nightly",
    # PR #24 review round 1: Chromium builds that keep Chromium's private-window titles.
    "org.chromium.Chromium",
    "org.chromium.Thorium",
    "com.vivaldi.Vivaldi.snapshot",
)


@pytest.mark.parametrize("bundle_id", CHROMIUM_CHANNELS)
def test_chromium_release_channels_route_to_the_browser_adapter(bundle_id: str) -> None:
    """External review 2026-12-07: a beta or canary fell to the generic adapter, which has no
    private-window check."""
    r = default_registry()
    assert r(bundle_id) is r("com.google.Chrome")
    assert r(bundle_id.lower()) is r("com.google.Chrome")


CHROME_APP = "com.google.Chrome.app.iclpmlnembjacejeakihmcahmdoobmnl"


def test_an_installed_chrome_app_is_chrome() -> None:
    """Owner, 2026-12-30: a site installed as an app runs in Chrome. It fell to the generic
    adapter, whose unknown-browser guard dropped its pages."""
    r = default_registry(browser_title_markers=("geheim",))
    app = r(CHROME_APP)
    assert app is r(CHROME_APP.upper())
    # The id carries the browser rules for crops and the gate; the version tells them apart.
    assert app.adapter_id == r("com.google.Chrome").adapter_id == "browser"
    assert app.version == "1.0.0-app"
    assert r("com.google.Chrome").version == "1.0.0"
    # A title it can read is still checked, the owner's own markers included.
    for title in ("Page (Incognito)", "Geheim"):
        win = window(title, kids=[web_area("https://x.example/")])
        ex = app.extract(FakeAxReader(window=win), PID)
        assert ex is not None
        assert ex.private


@pytest.mark.parametrize("title", ["Page (Incognito)", "Geheim plan", "Doc - Private", "Start"])
def test_a_chrome_apps_page_title_is_checked_too(title: str) -> None:
    web = web_area("https://x.example/", [static("t")], AXTitle=title)
    ex = extract(
        FakeAxReader(window=window(None, kids=[web]), element=web),
        chrome_app_adapter(
            title_markers=("incognito", "geheim"), fail_closed_titles=frozenset({"start"})
        ),
    )
    assert ex.private
    assert (ex.title, ex.url, ex.text) == (None, None, None)
    assert "AXURL" not in web.reads


def test_a_blank_window_title_falls_back_to_the_pages_too() -> None:
    web = web_area("https://x.example/", [static("t")], AXTitle="Page")
    reader = FakeAxReader(window=window(" ", kids=[web]), element=web)
    assert extract(reader, chrome_app_adapter()).title == "Page"


def test_a_registry_without_a_chrome_app_adapter_uses_chromes() -> None:
    chrome = chromium_adapter()
    r = AdapterRegistry(GenericAdapter(), routes={"com.google.Chrome": chrome})
    assert r(CHROME_APP) is chrome


def test_only_a_chrome_app_uses_the_pages_own_title() -> None:
    web = web_area("https://x.example/", [static("t")], AXTitle="Page")
    reader = FakeAxReader(window=window(None, kids=[web]), element=web)
    assert extract(reader, chrome_app_adapter()).title == "Page"
    assert extract(reader, chromium_adapter()).title is None


@pytest.mark.parametrize(
    "bundle_id",
    [
        "com.google.Chrome.app.",  # no app id
        "com.google.Chrome.app.short",
        CHROME_APP + "x",
        CHROME_APP + ".helper",
        "com.google.Chrome.app.zclpmlnembjacejeakihmcahmdoobmnl",  # ids use a to p only
        "com.google.Chrome.helper",
        "org.example." + CHROME_APP,
    ],
)
def test_only_a_whole_chrome_app_id_is_chrome(bundle_id: str) -> None:
    r = default_registry()
    assert r(bundle_id) is r("com.example.unknown")


def test_safari_technology_preview_routes_to_the_safari_adapter() -> None:
    r = default_registry()
    assert r("com.apple.SafariTechnologyPreview") is r("com.apple.Safari")


def test_bundle_ids() -> None:
    assert (
        "com.google.Chrome",
        "com.microsoft.edgemac",
        "com.brave.Browser",
        "com.vivaldi.Vivaldi",
        *CHROMIUM_CHANNELS,
    ) == CHROMIUM_BUNDLE_IDS
    assert SAFARI_BUNDLE_IDS == ("com.apple.Safari", "com.apple.SafariTechnologyPreview")
    assert "company.thebrowser.browser" not in {b.casefold() for b in CHROMIUM_BUNDLE_IDS}


# --- review PR #23: Edge, Brave and Vivaldi by default -----------------------------------------

OTHER_CHROMIUM = {
    "com.microsoft.edgemac": ("Microsoft Edge", "Bank statement - InPrivate"),
    "com.brave.Browser": ("Brave Browser", "Bank statement - Private"),
    "com.vivaldi.Vivaldi": ("Vivaldi", "Bank statement (Private)"),
}


@pytest.mark.parametrize("bundle_id", sorted(OTHER_CHROMIUM))
def test_other_chromium_browsers_route_to_the_browser_adapter(bundle_id: str) -> None:
    r = default_registry()
    assert r(bundle_id) is r("com.google.Chrome")
    assert r.routes[bundle_id.casefold()] == "browser"


@pytest.mark.parametrize("bundle_id", sorted(OTHER_CHROMIUM))
def test_private_window_in_each_other_chromium_browser_is_suppressed(bundle_id: str) -> None:
    name, title = OTHER_CHROMIUM[bundle_id]
    app = AppInfo(pid=6100, bundle_id=bundle_id, name=name)
    web = web_area("https://bank.example/", [static("balance 1,000")])
    reader = FakeAxReader(window=window(title, kids=[web]))
    r = rig(reader=reader, resolver=default_registry())
    r.service.on_launch(app)
    r.service.signal(app.pid, "activate")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    assert pub.sent == []
    assert r.service.counters()["private_window"] == 1
    assert web.reads == []
    assert [name for _, name, _ in reader.writes] == ["AXManualAccessibility"]


@pytest.mark.parametrize(
    "title",
    [
        "New InPrivate tab",
        "Docs - InPrivate",
        "New Private Tab",
        "Private Window",
        "Docs - Private",
        "Docs — Private",
        "Docs (Private)",
        "Docs | Private",
        "Docs - Incognito",
    ],
)
def test_chromium_private_title_forms(title: str) -> None:
    win, _ = page("x")
    win.attrs["AXTitle"] = title
    assert extract(FakeAxReader(window=win)).private


@pytest.mark.parametrize(
    "title",
    [
        "Private equity explained",
        "Private - Members area",
        "Privately held firms",
        "Keep it private please",
        "GitHub - org/private-repo",
        "Docs - Privates",
        "Docs - private key rotation",
    ],
)
def test_the_private_marker_does_not_over_trigger(title: str) -> None:
    win, _ = page("x")
    win.attrs["AXTitle"] = title
    assert not extract(FakeAxReader(window=win)).private


def test_another_chromium_browser_by_config() -> None:
    r = default_registry(overrides={"company.thebrowser.dia": "browser"})
    assert r("company.thebrowser.dia") is r("com.google.Chrome")


def test_override_can_opt_a_browser_out_to_generic() -> None:
    r = default_registry(overrides={"com.google.Chrome": "generic"})
    assert isinstance(r("com.google.Chrome"), GenericAdapter)


def test_capture_service_publishes_a_browser_event() -> None:
    web = web_area("https://nextjs.org/docs/routing?x=1#y", [static("The App Router.")])
    reader = FakeAxReader(window=window("Routing", kids=[web]), element=web)
    [data] = publish(CHROME, reader)
    doc = json.loads(data)
    RawEvent.model_validate_json(data)
    assert doc["adapter"] == {"id": "browser", "version": "1.0.0"}
    assert doc["window"] == {
        "title": "Routing",
        "document": None,
        "url": "https://nextjs.org/docs/routing?x=",
        "private": False,
    }
    assert doc["text"]["source"] == "web_excerpt"
    assert doc["text"]["value"] == "The App Router."
    assert doc["ax"]["health"] == "ok"


# --- advisor review: a selected URL in the address bar ----------------------------------------

_SELECTED_URLS = {
    "query": "https://accounts.example.com/cb?code={enc}&state=x",
    "fragment": "https://app.example.com/#access_token={enc}",
    "userinfo": "https://u:{enc}@example.com/",
    "scheme-less": "app.example.com/cb?code={enc}",
    "path": "https://example.com/reset/{token}",
}


@pytest.mark.parametrize("app", [CHROME, SAFARI], ids=["chrome", "safari"])
@pytest.mark.parametrize("form", sorted(_SELECTED_URLS))
@pytest.mark.parametrize("name", sorted(PLANTERS))
def test_selected_url_in_the_address_bar_loses_its_tokens(
    app: AppInfo, form: str, name: str
) -> None:
    """Cmd-L focuses the address field with the whole URL selected: the selection is text, not
    the URL, so it must get the same URL reduction before the scrubber."""
    planted = PLANTERS[name](seeded(29))
    secret = secret_part(name, planted)
    token = high_entropy(seeded(30)) if form == "path" else planted
    selected = _SELECTED_URLS[form].format(enc=quote(planted, safe=""), token=token)
    omnibox = FakeNode(role="AXTextField", attrs={"AXSelectedText": selected, "AXValue": selected})
    web = web_area("https://example.com/", [static("page")])
    reader = FakeAxReader(window=window("Example", kids=[web]), element=omnibox)
    [data] = publish(app, reader)
    body = data.decode()
    pieces = [token] if form == "path" else [secret, quote(planted, safe="")]
    for piece in pieces:
        runs = {piece[i : i + 12] for i in range(max(1, len(piece) - 11))}
        assert not [run for run in runs if run in body], (form, name)
    assert "AXValue" not in omnibox.reads


def test_selected_and_excerpt_urls_are_reduced_but_prose_is_kept() -> None:
    web = web_area(
        "https://example.com/",
        [static("Webhook: https://hooks.example.com/in/abc?secret=xyz then more text.")],
    )
    ex = extract(FakeAxReader(window=window("Settings", kids=[web]), element=web))
    assert ex.text == "Webhook: https://hooks.example.com/in/abc?secret= then more text."
    sel = FakeNode(role="AXTextField", attrs={"AXSelectedText": "see x.example.com/a#tok ok"})
    ex = extract(FakeAxReader(window=window("t", kids=[web]), element=sel))
    assert ex.text == "see x.example.com/a ok"


# --- advisor review: an orphan END marker (BEGIN in a skipped field) ---------------------------


def test_orphan_end_marker_drops_everything_before_it() -> None:
    from seesaw.capture.adapters.base import Probe
    from seesaw.capture.adapters.browser import _before_key

    key, _ = key_page(8)
    rows = key.split("\n")
    probe = Probe()
    text = "\n".join(rows[1:]) + "\nafter the key"
    assert _before_key(text, probe) == "\nafter the key"
    assert "private_key_cut" in probe.reasons


def test_key_begin_hidden_in_a_skipped_field_publishes_no_body() -> None:
    key, body = key_page(9)
    rows = key.split("\n")
    nodes = [
        FakeNode(role="AXTextArea", attrs={"AXValue": rows[0]}, kids=[static(rows[0])]),
        *(static(row) for row in rows[1:]),
        static(" thanks for reading"),
    ]
    assert leaks(published_text(nodes), body) == []
    reader = FakeAxReader(window=window("Key", kids=[web_area("https://x.example/k", nodes)]))
    assert extract(reader).text == "thanks for reading"


@pytest.mark.parametrize("where", ["title", "selection", "excerpt"])
@pytest.mark.parametrize("sep", ["?token=", "#access_token="])
def test_scheme_less_host_query_with_no_slash_is_reduced_end_to_end(where: str, sep: str) -> None:
    token = github_pat(seeded(52))
    word = f"api.example.com{sep}{token}"
    text = f"try {word} now"
    web = web_area("https://example.com/", [static(text if where == "excerpt" else "page")])
    field = FakeNode(role="AXTextField", attrs={"AXSelectedText": text})
    reader = FakeAxReader(
        window=window(text if where == "title" else "Page", kids=[web]),
        element=field if where == "selection" else web,
    )
    [data] = publish(CHROME, reader)
    assert token[4:16] not in data.decode()


# --- E1 row 3.4 (2026-12-15): Safari's private Start Page ------------------------------------
# On macOS 27 a private window's start page is titled plain "Start Page" and carries no
# marker, so it leaked metadata-only events; and frames with no focused window were published
# empty. Safari fails closed on both: they carry nothing worth capturing anyway.


@pytest.mark.parametrize("title", ["Start Page", "start page", " Start Page "])
def test_safari_start_page_is_treated_as_private(title: str) -> None:
    win, web = page("x")
    win.attrs["AXTitle"] = title
    reader = FakeAxReader(window=win, element=web)
    ex = extract(reader, safari_adapter())
    assert ex.private
    assert "private_fail_closed" in ex.reasons  # E1 can tell the fallback from a marker
    assert "private_marker" not in ex.reasons
    assert web.reads == []  # nothing past the title is read


def test_safari_private_browsing_title_is_still_a_marker_hit() -> None:
    win, _ = page("x")
    win.attrs["AXTitle"] = "Foo \u2014 Private Browsing"
    ex = extract(FakeAxReader(window=win), safari_adapter())
    assert ex.private
    assert "private_marker" in ex.reasons
    assert "private_fail_closed" not in ex.reasons


def test_safari_with_no_focused_window_is_treated_as_private() -> None:
    ex = extract(FakeAxReader(window=None), safari_adapter())
    assert (ex.private, ex.reasons) == (True, ("no_window",))


def test_safari_page_titled_like_the_start_page_is_not_private() -> None:
    win, _ = page("x")
    win.attrs["AXTitle"] = "Start Page tips - Apple Support"
    assert not extract(FakeAxReader(window=win), safari_adapter()).private


@pytest.mark.parametrize("title", ["Start Page", None])
def test_chromium_keeps_its_rules_for_start_page_and_no_window(title: str | None) -> None:
    if title is None:
        assert not extract(FakeAxReader(window=None)).private
        return
    win, _ = page("x")
    win.attrs["AXTitle"] = title
    assert not extract(FakeAxReader(window=win)).private
