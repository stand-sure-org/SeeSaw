"""K2: the adapter registry, bundle id -> adapter with a generic fallback (FR-004, DESIGN 4)."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from ax_fakes import FakeAxReader, text_area, window
from capture_fakes import TERMINAL, FakeAdapter, FakePublisher, rig

from seesaw.capture.adapters.generic import GenericAdapter
from seesaw.capture.adapters.registry import AdapterRegistry, default_registry
from seesaw.capture.ports import AdapterResolver, AppInfo
from seesaw.contracts.models import RawEvent

GENERIC = GenericAdapter()
TERM = FakeAdapter(adapter_id="terminal")
BROWSER = FakeAdapter(adapter_id="browser")


def registry(**kw: object) -> AdapterRegistry:
    routes = {"com.mitchellh.ghostty": TERM, "com.google.Chrome": BROWSER}
    return AdapterRegistry(GENERIC, routes=kw.pop("routes", routes), **kw)  # type: ignore[arg-type]


def test_known_bundle_ids_route_to_their_adapter() -> None:
    r = registry()
    assert r("com.mitchellh.ghostty") is TERM
    assert r("com.google.Chrome") is BROWSER


@pytest.mark.parametrize("bundle_id", ["com.example.unknown", "", "   "])
def test_unknown_or_empty_bundle_ids_get_the_fallback(bundle_id: str) -> None:
    assert registry()(bundle_id) is GENERIC


def test_lookup_is_case_insensitive() -> None:
    assert registry()("COM.GOOGLE.chrome") is BROWSER


def test_duplicate_bundle_ids_after_casefolding_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        registry(routes={"com.google.Chrome": BROWSER, "com.google.chrome": TERM})


def test_empty_bundle_id_route_is_rejected() -> None:
    with pytest.raises(ValueError, match="empty"):
        registry(routes={" ": TERM})


def test_two_adapters_with_one_id_are_rejected() -> None:
    with pytest.raises(ValueError, match="adapter id"):
        registry(routes={"a.b": TERM, "c.d": FakeAdapter(adapter_id="terminal")})


def test_overrides_route_a_bundle_to_a_known_adapter_by_id() -> None:
    r = registry(overrides={"company.thebrowser.dia": "browser"})
    assert r("company.thebrowser.dia") is BROWSER


def test_override_wins_over_a_built_in_route_and_can_pick_the_fallback() -> None:
    r = registry(overrides={"com.google.chrome": "generic"})
    assert r("com.google.Chrome") is GENERIC


def test_override_keys_differing_only_in_case_or_whitespace_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate bundle id"):
        registry(overrides={"com.Foo.App": "browser", "com.foo.app ": "generic"})


def test_override_to_an_unknown_adapter_id_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown adapter"):
        registry(overrides={"a.b": "nope"})


def test_routes_snapshot_is_casefolded_and_read_only() -> None:
    routes = registry().routes
    assert routes == {"com.mitchellh.ghostty": "terminal", "com.google.chrome": "browser"}
    with pytest.raises(TypeError):
        routes["x"] = "y"  # type: ignore[index]


def test_build_logs_counts_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="seesaw")
    registry(overrides={"x.y": "browser"})
    event = "capture_adapters_registered"
    [record] = [r for r in caplog.records if getattr(r, "event", "") == event]
    assert record.event_id == 4006  # type: ignore[attr-defined]
    assert record.fields == {"routes": 3, "fallback": "generic", "overrides": 1}  # type: ignore[attr-defined]


def test_default_registry_falls_back_to_generic() -> None:
    r = default_registry()
    adapter = r("com.apple.TextEdit")
    assert isinstance(adapter, GenericAdapter)
    assert r.routes == {
        "com.mitchellh.ghostty": "terminal",
        "com.googlecode.iterm2": "terminal",
        "com.apple.terminal": "terminal",
        "com.google.chrome": "browser",
        "com.microsoft.edgemac": "browser",
        "com.brave.browser": "browser",
        "com.vivaldi.vivaldi": "browser",
        "com.google.chrome.beta": "browser",
        "com.google.chrome.dev": "browser",
        "com.google.chrome.canary": "browser",
        "com.microsoft.edgemac.beta": "browser",
        "com.microsoft.edgemac.dev": "browser",
        "com.microsoft.edgemac.canary": "browser",
        "com.brave.browser.beta": "browser",
        "com.brave.browser.nightly": "browser",
        "org.chromium.chromium": "browser",
        "org.chromium.thorium": "browser",
        "com.vivaldi.vivaldi.snapshot": "browser",
        "com.apple.safari": "safari",
        "com.apple.safaritechnologypreview": "safari",
    }


def test_registry_is_an_adapter_resolver() -> None:
    resolver: AdapterResolver = registry()
    assert resolver("com.mitchellh.ghostty") is TERM


def test_capture_service_with_registry_and_generic_adapter_publishes_a_valid_event() -> None:
    reader = FakeAxReader(
        window=window("notes.md", document="file:///tmp/notes.md"),
        element=text_area(value="TODO: ship K2"),
    )
    r = rig(reader=reader, resolver=default_registry())
    app = AppInfo(pid=TERMINAL.pid, bundle_id="com.apple.TextEdit", name="TextEdit")
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXFocusedUIElementChanged")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    [(_, data, _)] = pub.sent
    event = RawEvent.model_validate_json(data)
    doc = json.loads(data)
    assert doc["adapter"] == {"id": "generic", "version": "1.0.0"}
    assert event.text is not None
    assert event.text.value == "TODO: ship K2"
    assert doc["text"]["source"] == "focused_value"
    assert doc["window"]["title"] == "notes.md"
    assert doc["ax"]["health"] == "ok"
    assert doc["ax"]["nodes_visited"] == 2


def test_unknown_app_showing_a_web_area_is_dropped_as_unsupported_browser() -> None:
    """PR #24 review round 1: a browser on neither list falls to the generic adapter, which
    drops it rather than publish a window it cannot check for private browsing."""
    from ax_fakes import FakeNode

    win = window("Statement - Private")
    web = FakeNode(role="AXWebArea", attrs={"AXParent": win})
    element = text_area(value="balance 1,000")
    element.attrs["AXParent"] = web
    r = rig(reader=FakeAxReader(window=win, element=element), resolver=default_registry())
    app = AppInfo(pid=TERMINAL.pid, bundle_id="com.example.unknownbrowser", name="Unknown")
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXFocusedUIElementChanged")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    assert pub.sent == []
    assert r.service.counters()["unsupported_browser"] == 1
    assert "AXValue" not in element.reads


def test_generic_web_is_available_to_overrides() -> None:
    r = default_registry({"com.tinyspeck.slackmacgap": "generic-web"})
    assert r("com.tinyspeck.slackmacgap").adapter_id == "generic-web"
    assert r("com.example.other").adapter_id == "generic"


def test_parent_timeout_in_an_unknown_app_publishes_nothing_and_is_counted() -> None:
    """PR #24 review round 2: a timed-out AXParent read published the window title."""
    win = window("Statement - Private Browsing")
    element = text_area(value="balance 1,000", timeouts=frozenset({"AXParent"}))
    r = rig(reader=FakeAxReader(window=win, element=element), resolver=default_registry())
    app = AppInfo(pid=TERMINAL.pid, bundle_id="com.example.unknownbrowser", name="Unknown")
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXFocusedUIElementChanged")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    assert pub.sent == []
    assert r.service.counters()["unsupported_browser"] == 1
