"""K8, the service side: which frames ask for a crop (AC4.1 (a); PLAN K8).

A crop is asked for only from the success path, after the text event is in the outbox, and
only for a ``degraded``/``empty`` frame. A frame dropped for any reason never asks, so the
structural guarantee "no crop for a dropped frame" does not depend on the crop worker. The
crop worker re-checks everything anyway (``test_crops.py``); these tests pin the service.
"""

from __future__ import annotations

from typing import Any

import pytest
from capture_fakes import TERMINAL, FakeAdapter, extraction, rig

from seesaw.capture.ports import CropRequest
from seesaw.capture.service import CaptureConfig
from seesaw.contracts.models import RawEvent
from seesaw.privacy.denylist import Denylist


class Sink:
    def __init__(self, raises: bool = False) -> None:
        self.requests: list[CropRequest] = []
        self.outbox_at_request: list[int] = []
        self.raises = raises
        self.service: Any = None

    def __call__(self, req: CropRequest) -> None:
        self.requests.append(req)
        self.outbox_at_request.append(self.service.counters()["queued"])
        if self.raises:
            raise RuntimeError("crop queue blew up")


def crop_rig(sink: Sink | None = None, **kw: Any) -> tuple[Any, Sink]:
    sink = sink or Sink()
    r = rig(crops=sink, **kw)
    sink.service = r.service
    return r, sink


def frame(r: Any, notification: str = "AXFocusedWindowChanged") -> int:
    if TERMINAL.pid not in {p for p in r.service._apps}:
        r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, notification)
    r.clock.advance(1000)
    return r.service.step()


def degraded(**kw: Any) -> FakeAdapter:
    return FakeAdapter(
        adapter_id="terminal",
        result=extraction(
            title="vim notes.md", text=None, text_source="none", health="degraded", **kw
        ),
    )


@pytest.mark.parametrize("health", ["degraded", "empty"])
def test_a_degraded_frame_asks_for_a_crop_after_its_text_event_is_queued(health: str) -> None:
    adapter = FakeAdapter(
        adapter_id="terminal",
        result=extraction(title="vim notes.md", text=None, text_source="none", health=health),
    )
    r, sink = crop_rig(adapter=adapter)
    assert frame(r) == 1
    [req] = sink.requests
    assert sink.outbox_at_request == [1]  # the text event was already queued
    [built] = r.service.take_outbox()
    assert req.raw_id == built.id
    assert req.raw == built.data
    assert RawEvent.model_validate_json(req.raw).crop_ref is None
    assert (req.pid, req.bundle_id, req.adapter_id) == (
        TERMINAL.pid,
        TERMINAL.bundle_id,
        "terminal",
    )
    assert req.health == health
    assert req.private is False
    assert req.title == "vim notes.md"
    assert req.requested_ms == r.clock.monotonic_ms()


@pytest.mark.parametrize("health", ["ok", "partial"])
def test_a_frame_with_text_asks_for_no_crop(health: str) -> None:
    r, sink = crop_rig(adapter=FakeAdapter(result=extraction(health=health)))
    assert frame(r) == 1
    assert sink.requests == []


def test_without_a_crop_sink_nothing_is_asked() -> None:
    r = rig(adapter=degraded())
    assert frame(r) == 1  # and nothing breaks


def test_a_sink_that_raises_never_touches_the_text_event() -> None:
    r, _ = crop_rig(Sink(raises=True), adapter=degraded())
    assert frame(r) == 1
    assert len(r.service.take_outbox()) == 1
    assert r.service.counters()["crop_request_error"] == 1


def _secure_input(r: Any) -> None:
    r.secure_input.on = True


def _secure_field(r: Any) -> None:
    r.secure_field.on = True


def _denylist(r: Any) -> None:
    r.service.set_denylist(Denylist.default().with_extra([TERMINAL.bundle_id]))


def _revoked(r: Any) -> None:
    r.service._trusted_fn = lambda: False  # AXIsProcessTrusted() says no


def _quarantined(r: Any) -> None:
    r.service._quarantine_pid(TERMINAL, "ax_timeout")


def _set(**kw: Any):  # type: ignore[no-untyped-def]
    def apply(r: Any) -> None:
        r.adapter.result = extraction(
            title="vim notes.md", text=None, text_source="none", **{"health": "degraded", **kw}
        )

    return apply


def _extract_raises(r: Any) -> None:
    r.adapter.raises = RuntimeError("adapter bug")


def _no_extraction(r: Any) -> None:
    r.adapter.result = None


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (_secure_input, "secure_input"),
        (_secure_field, "secure_field"),
        (_denylist, "denylist"),
        (_revoked, "permission_missing"),
        (_quarantined, "quarantined"),
        (_set(private=True), "private_window"),
        (_set(unsupported_browser=True), "unsupported_browser"),
        (_set(health="timeout"), "ax_timeout"),
        (_extract_raises, "extract_error"),
        (_no_extraction, "no_extraction"),
    ],
)
def test_a_dropped_frame_never_asks_for_a_crop(setup: Any, reason: str) -> None:
    r, sink = crop_rig(adapter=degraded())
    r.service.on_launch(TERMINAL)
    setup(r)
    assert frame(r) == 0
    assert sink.requests == []
    assert r.service.counters()[reason] >= 1


def test_a_scrub_error_never_asks_for_a_crop() -> None:
    from capture_fakes import RaisingScrubber

    r, sink = crop_rig(adapter=degraded(), scrubber=RaisingScrubber())
    assert frame(r) == 0
    assert sink.requests == []
    assert r.service.counters()["scrub_error"] == 1


def test_secure_input_turning_on_after_the_build_asks_for_no_crop() -> None:
    adapter = degraded()
    r, sink = crop_rig(adapter=adapter)
    adapter.during_extract = lambda: setattr(r.secure_input, "on", True)
    assert frame(r) == 0
    assert sink.requests == []


def test_capture_config_carries_the_crop_settings_disabled() -> None:
    assert CaptureConfig().crops.enabled is False
    assert CaptureConfig().crops.min_interval_s == 5.0


# --- issue #43: the request carries the window's id, resolved in the frame ------------------


class Locator:
    def __init__(self, answer: int | None = 77, raises: bool = False) -> None:
        self.answer = answer
        self.raises = raises
        self.calls: list[tuple[int, int]] = []  # (pid, extractions before the call)
        self.adapter: Any = None

    def __call__(self, reader: Any, pid: int) -> int | None:
        self.calls.append((pid, len(self.adapter.extracted)))
        if self.raises:
            raise OSError("SPI gone")
        return self.answer


def located_rig(locator: Locator, adapter: FakeAdapter | None = None) -> tuple[Any, Sink]:
    sink = Sink()
    adapter = adapter or degraded()
    locator.adapter = adapter
    r = rig(crops=sink, adapter=adapter, window_of=locator)
    sink.service = r.service
    return r, sink


def test_the_request_carries_the_window_id_resolved_after_the_extraction() -> None:
    locator = Locator(answer=77)
    r, sink = located_rig(locator)
    assert frame(r) == 1
    [req] = sink.requests
    assert req.window_id == 77
    assert locator.calls == [(TERMINAL.pid, 1)]  # once, in the frame, after the extraction


def test_without_a_window_locator_the_request_has_no_window_id() -> None:
    r, sink = crop_rig(adapter=degraded())
    assert frame(r) == 1
    [req] = sink.requests
    assert req.window_id is None  # so the crop worker takes no crop


def test_an_unresolved_window_still_asks_but_with_no_id() -> None:
    r, sink = located_rig(Locator(answer=None))
    assert frame(r) == 1
    [req] = sink.requests
    assert req.window_id is None


def test_a_locator_that_raises_never_touches_the_text_event() -> None:
    r, sink = located_rig(Locator(raises=True))
    assert frame(r) == 1
    assert len(r.service.take_outbox()) == 1
    [req] = sink.requests
    assert req.window_id is None
    assert r.service.counters()["crop_request_error"] == 1


def test_a_frame_with_text_never_looks_up_its_window() -> None:
    locator = Locator()
    r, sink = located_rig(locator, adapter=FakeAdapter(result=extraction(health="ok")))
    assert frame(r) == 1
    assert sink.requests == []
    assert locator.calls == []


@pytest.mark.parametrize("flag", ["private", "unsupported_browser"])
def test_a_dropped_degraded_frame_never_looks_up_its_window(flag: str) -> None:
    """PR #51 review: the lookup runs after the private and unsupported-browser drops."""
    locator = Locator()
    r, sink = located_rig(locator, adapter=degraded(**{flag: True}))
    assert frame(r) == 0
    assert sink.requests == []
    assert locator.calls == []


@pytest.mark.parametrize("adapter_id", ["browser", "safari", "generic-web"])
def test_an_adapter_that_never_gets_a_crop_never_looks_up_its_window(adapter_id: str) -> None:
    """PR #52 review: the crop worker suppresses these as ``browser_unverified``, so the
    service spends no AX call on their window."""
    locator = Locator()
    adapter = FakeAdapter(
        adapter_id=adapter_id,
        result=extraction(title="t", text=None, text_source="none", health="degraded"),
    )
    r, sink = located_rig(locator, adapter=adapter)
    assert frame(r) == 1
    [req] = sink.requests
    assert req.window_id is None
    assert locator.calls == []


def test_without_a_crop_sink_the_window_is_never_looked_up() -> None:
    locator = Locator()
    adapter = degraded()
    locator.adapter = adapter
    r = rig(adapter=adapter, window_of=locator)
    assert frame(r) == 1
    assert locator.calls == []
