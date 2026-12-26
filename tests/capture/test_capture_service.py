"""K1: CaptureService against fake ports (FR-002, FR-012, FR-020..FR-023, AC5.1-AC5.4)."""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from capture_fakes import (
    KEYCHAIN,
    TERMINAL,
    FakeAdapter,
    FakePublisher,
    FakeReader,
    PassScrubber,
    RaisingScrubber,
    Rig,
    extraction,
    rig,
)
from fake_ax_api import FakeAxApi, textedit_like
from planted import github_pat, seeded

from seesaw import __version__
from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.axreader import AxFrames, ReaderLimits
from seesaw.capture.ports import (
    TIMED_OUT,
    AppInfo,
    AxReader,
    Extraction,
    HealthSink,
    PublishDeferred,
    deferred_cause,
)
from seesaw.capture.service import CaptureConfig
from seesaw.contracts.models import RawEvent
from seesaw.nats.health import CoreHealth
from seesaw.nats.topology import HEALTH_CAPTURE
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.scrubber import GitleaksScrubber

SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "src/seesaw/contracts/schemas/raw-event.v1.producer.json"
    ).read_text()
)


def settle(r: Rig, ms: float = 1000) -> int:
    """Advance past every debounce deadline and run the worker once."""
    r.clock.advance(ms)
    return r.service.step()


async def published(r: Rig) -> list[tuple[str, bytes, str]]:
    pub = FakePublisher()
    await r.service.flush(pub)
    return pub.sent


def one_event(r: Rig, notification: str = "AXFocusedWindowChanged") -> None:
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, notification)
    settle(r)


# --- the happy path ------------------------------------------------------------------------


async def test_focus_change_publishes_one_valid_raw_event() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    assert r.observers.attached == [TERMINAL.pid]

    r.service.signal(TERMINAL.pid, "AXFocusedWindowChanged")
    r.clock.advance(199)
    assert r.service.step() == 0
    assert r.adapter.extracted == []
    r.clock.advance(1)
    assert r.service.step() == 1

    [(subject, data, msg_id)] = await published(r)
    doc = json.loads(data)
    jsonschema.validate(doc, SCHEMA)
    event = RawEvent.model_validate_json(data)
    assert subject == "seesaw.raw.v1.focus"
    assert msg_id == event.id
    assert event.app.bundle_id == TERMINAL.bundle_id
    assert event.app.pid == TERMINAL.pid
    assert event.ts_ms == r.clock.now_ms()
    assert event.adapter.id == "fake"
    assert event.text is not None
    assert event.text.value == "FAIL src/auth.test.ts"
    assert event.text.chars == len(event.text.value)
    assert event.ax.health == "ok"
    assert event.ax.nodes_visited == 3
    assert event.privacy.scrubber == "fake-1"
    assert event.privacy.secure_input is False
    assert event.capture.version == __version__
    assert event.capture.debounced_from == 1
    assert event.crop_ref is None
    assert event.related_id is None
    assert r.service.counters()["published"] == 1


async def test_burst_is_one_event_with_debounced_from() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    for _ in range(3):
        r.service.signal(TERMINAL.pid, "AXValueChanged")
        r.clock.advance(50)
    assert r.service.step() == 0  # 50 ms since the last signal
    r.clock.advance(149)
    assert r.service.step() == 0
    r.clock.advance(1)  # 200 ms after the last signal
    assert r.service.step() == 1
    [(subject, data, _)] = await published(r)
    assert subject == "seesaw.raw.v1.content"
    assert RawEvent.model_validate_json(data).capture.debounced_from == 3
    assert r.service.counters()["debounced"] == 2
    assert r.adapter.extracted == [TERMINAL.pid]


async def test_churn_is_capped_at_max_wait() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    events = 0
    for _ in range(25):  # a signal every 100 ms for 2.5 s
        r.service.signal(TERMINAL.pid, "AXValueChanged")
        events += r.service.step()
        r.clock.advance(100)
    events += settle(r)
    assert events == 3  # capped at 1 s, 2 s; then the trailing fire
    counts = [
        RawEvent.model_validate_json(d).capture.debounced_from for _, d, _ in await published(r)
    ]
    assert sum(counts) == 25


@pytest.mark.parametrize(
    ("notifications", "event_type"),
    [
        (["AXValueChanged", "AXFocusedUIElementChanged"], "focus"),
        (["AXValueChanged", "AXSelectedTextChanged"], "selection"),
        (["AXValueChanged"], "content"),
        (["activate"], "focus"),
        (["AXTitleChanged"], "focus"),
        (["SomethingNew"], "content"),
    ],
)
async def test_event_type_from_the_burst(notifications: list[str], event_type: str) -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    for n in notifications:
        r.service.signal(TERMINAL.pid, n)
    settle(r)
    [(subject, data, _)] = await published(r)
    assert subject == f"seesaw.raw.v1.{event_type}"
    assert RawEvent.model_validate_json(data).event_type == event_type


async def test_pids_debounce_independently() -> None:
    other = AppInfo(pid=77, bundle_id="com.google.Chrome", name="Chrome")
    r = rig()
    r.service.on_launch(TERMINAL)
    r.service.on_launch(other)
    # Not "activate": that makes Chrome the front app, and the terminal's burst would then
    # be dropped as background (E1 1.1). With the front app unknown, both pass.
    r.service.signal(TERMINAL.pid, "AXFocusedWindowChanged")
    r.clock.advance(150)
    r.service.signal(other.pid, "AXFocusedWindowChanged")
    r.clock.advance(50)
    assert r.service.step() == 1
    assert r.adapter.extracted == [TERMINAL.pid]
    r.clock.advance(150)
    assert r.service.step() == 1
    assert r.adapter.extracted == [TERMINAL.pid, other.pid]


# --- denylist (AC5.3, FR-022) -----------------------------------------------------------------


async def test_denylisted_pid_gets_no_observer_and_zero_reader_calls() -> None:
    r = rig()
    r.service.on_launch(KEYCHAIN)
    assert r.observers.attached == []
    for _ in range(5):  # NSWorkspace activation still reaches us for denylisted apps
        r.service.signal(KEYCHAIN.pid, "activate")
    assert settle(r, 5000) == 0
    assert r.reader.calls == []
    assert r.adapter.prepared == r.adapter.extracted == []
    assert r.secure_field.checks == 0
    assert await published(r) == []
    assert r.service.counters()["denylist"] == 5


async def test_denylist_hot_reload_detaches_and_drops_queued_signals() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")  # queued before the reload
    r.service.set_denylist(Denylist.default().with_extra([TERMINAL.bundle_id]))
    assert r.observers.detached == [TERMINAL.pid]
    assert settle(r) == 0
    assert r.reader.calls == []
    assert r.service.counters()["denylist"] == 1


async def test_denylist_reload_reattaches_when_removed() -> None:
    r = rig(denylist=Denylist.default().with_extra([TERMINAL.bundle_id]))
    r.service.on_launch(TERMINAL)
    assert r.observers.attached == []
    r.service.set_denylist(Denylist.default())
    assert r.observers.attached == [TERMINAL.pid]


async def test_burst_pending_when_denylisted_is_dropped_at_extraction() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")
    r.service.step()  # the signal is now in the debouncer, not the queue
    r.service.set_denylist(Denylist.default().with_extra([TERMINAL.bundle_id]))
    assert settle(r) == 0
    assert r.reader.calls == []


# --- secure input and secure field (AC5.1, AC5.2) ----------------------------------------------


async def test_secure_input_before_extraction_means_zero_reader_calls() -> None:
    r = rig()
    r.secure_input.on = True
    one_event(r)
    assert r.reader.calls == []
    assert r.adapter.prepared == r.adapter.extracted == []
    assert r.secure_field.checks == 0
    assert await published(r) == []
    assert r.service.counters()["secure_input"] == 1


async def test_secure_input_flipping_during_extract_drops_the_frame() -> None:
    r = rig()
    r.adapter.during_extract = lambda: setattr(r.secure_input, "on", True)
    one_event(r)
    assert r.adapter.extracted == [TERMINAL.pid]
    assert await published(r) == []
    assert r.service.counters()["secure_input"] == 1
    assert r.service.counters()["published"] == 0


async def test_secure_field_before_extraction_skips_extract() -> None:
    r = rig()
    r.secure_field.on = True
    one_event(r)
    assert r.adapter.extracted == []
    assert await published(r) == []
    assert r.service.counters()["secure_field"] == 1


async def test_secure_field_flipping_during_extract_drops_the_frame() -> None:
    r = rig()
    r.adapter.during_extract = lambda: setattr(r.secure_field, "on", True)
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["secure_field"] == 1


async def test_private_window_is_never_published() -> None:
    r = rig(adapter=FakeAdapter(result=extraction(private=True)))
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["private_window"] == 1


# --- scrubbing fails closed (FR-023; G3/K1 review tests) ----------------------------------------


@pytest.mark.parametrize("field", ["title", "document", "url", "text"])
async def test_scrubber_raising_on_any_field_yields_zero_events(field: str) -> None:
    marker = "boom-here"
    value = f"https://example.test/{marker}" if field == "url" else f"x {marker} y"
    r = rig(
        adapter=FakeAdapter(result=extraction(**{field: value})),
        scrubber=RaisingScrubber(on=marker),
    )
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["scrub_error"] == 1


@pytest.mark.parametrize("field", ["title", "document", "url", "text"])
@pytest.mark.parametrize("scrubber", [PassScrubber(), GitleaksScrubber()], ids=["pass", "real"])
async def test_lone_surrogate_is_never_published(field: str, scrubber: object) -> None:
    r = rig(adapter=FakeAdapter(result=extraction(**{field: "abc \udc80 def"})), scrubber=scrubber)
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["scrub_error"] == 1


async def test_lone_surrogate_in_app_name_is_dropped() -> None:
    r = rig()
    r.service.on_launch(AppInfo(pid=5, bundle_id="com.example.x", name="bad \ud800"))
    r.service.signal(5, "activate")
    settle(r)
    assert await published(r) == []
    assert r.service.counters()["invalid_event"] == 1


async def test_redactions_are_summed_across_fields() -> None:
    rng = seeded(3)
    r = rig(
        adapter=FakeAdapter(
            result=extraction(title=f"t {github_pat(rng)}", text=f"a {github_pat(rng)}")
        ),
        scrubber=GitleaksScrubber(),
    )
    one_event(r)
    [(_, data, _)] = await published(r)
    event = RawEvent.model_validate_json(data)
    assert [(x.rule, x.count) for x in event.privacy.redactions] == [("github-pat", 2)]


async def test_scrub_happens_before_clipping() -> None:
    """A secret straddling the 512-char title limit leaves no prefix behind."""
    secret = github_pat(seeded(5))
    title = "x" * 500 + " " + secret
    r = rig(adapter=FakeAdapter(result=extraction(title=title)), scrubber=GitleaksScrubber())
    one_event(r)
    [(_, data, _)] = await published(r)
    event = RawEvent.model_validate_json(data)
    assert event.window.title is not None
    assert len(event.window.title) == 512
    assert secret[:8] not in event.window.title


async def test_text_is_clipped_to_8_kib_and_marked_truncated() -> None:
    text = "é" * 6000  # 12000 UTF-8 bytes
    r = rig(adapter=FakeAdapter(result=extraction(text=text)))
    one_event(r)
    [(_, data, _)] = await published(r)
    event = RawEvent.model_validate_json(data)
    assert event.text is not None
    assert len(event.text.value.encode()) <= 8192
    assert event.text.value == "é" * 4096
    assert event.text.truncated is True
    assert event.text.chars == 4096


@pytest.mark.parametrize(
    ("source", "kept"),
    [("terminal_tail", "new"), ("focused_value", "old"), ("selected_text", "old")],
)
async def test_clip_keeps_the_newest_end_of_a_terminal_tail(source: str, kept: str) -> None:
    """K3: a tail that scrubbing pushed past 8 KiB keeps its newest bytes; other text its head."""
    text = ("old " * 1500 + "new " * 1500).rstrip()  # 11999 bytes, each half under 8 KiB
    r = rig(adapter=FakeAdapter(result=extraction(text=text, text_source=source)))
    one_event(r)
    [(_, data, _)] = await published(r)
    event = RawEvent.model_validate_json(data)
    assert event.text is not None
    assert len(event.text.value.encode()) == 8192
    assert event.text.truncated is True
    assert event.text.value.split().count(kept) == 1500


async def test_url_query_values_and_fragment_are_removed() -> None:
    url = "https://user:pw@example.test/a/b?q=private+words&page=2#frag"
    r = rig(adapter=FakeAdapter(result=extraction(url=url)))
    one_event(r)
    [(_, data, _)] = await published(r)
    assert RawEvent.model_validate_json(data).window.url == "https://example.test/a/b?q=&page="


async def test_url_shaped_title_and_document_lose_tokens_for_any_adapter() -> None:
    """K4 choke point: a page title or ``AXDocument`` can be a URL (an untitled page, a
    browser routed to the generic adapter, ``curl https://...`` in a terminal title)."""
    token = github_pat(seeded(41))
    title = f"curl https://api.example.test/v1?api_key={token} | jq"
    document = f"https://u:{token}@example.test/doc#k={token}"
    r = rig(
        adapter=FakeAdapter(result=extraction(title=title, document=document)),
        scrubber=GitleaksScrubber(),
    )
    one_event(r)
    [(_, data, _)] = await published(r)
    window = RawEvent.model_validate_json(data).window
    assert window.title == "curl https://api.example.test/v1?api_key= | jq"
    assert window.document == "https://example.test/doc"
    assert token[4:16] not in data.decode()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("data:text/html;base64,{token}", "data:text/html"),
        ("javascript:fetch('/x?k={token}')", "javascript:"),
        ("https://example.test/reset/{token}", "https://example.test/reset/{token}"),
        ("https://example.test/a%3Fk%3D{token}", "https://example.test/a"),
        ("not a url {token}", None),
    ],
)
async def test_any_adapters_url_goes_through_display_url(url: str, expected: str | None) -> None:
    token = github_pat(seeded(43))
    r = rig(adapter=FakeAdapter(result=extraction(url=url.format(token=token))))
    one_event(r)
    [(_, data, _)] = await published(r)
    assert RawEvent.model_validate_json(data).window.url == expected
    assert token[4:16] not in data.decode()


@pytest.mark.parametrize("text", [None, ""])
async def test_no_text_publishes_null_text(text: str | None) -> None:
    r = rig(adapter=FakeAdapter(result=extraction(text=text, text_source="none")))
    one_event(r)
    [(_, data, _)] = await published(r)
    assert RawEvent.model_validate_json(data).text is None


# --- adapters failing ---------------------------------------------------------------------------


async def test_adapter_raising_is_counted_and_step_survives() -> None:
    r = rig(adapter=FakeAdapter(raises=TimeoutError("hung app")))
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["extract_error"] == 1


async def test_adapter_raising_with_a_long_bundle_id_counts_extract_error() -> None:
    """External review 2026-12-07: the log call took the whole bundle id, the log layer refused
    a field over 128 chars, and the frame was counted as ``capture_error`` instead."""
    app = AppInfo(pid=4242, bundle_id="com.example." + "x" * 188, name="Long")
    assert len(app.bundle_id) == 200
    r = rig(adapter=FakeAdapter(raises=TimeoutError("hung app")))
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXFocusedWindowChanged")
    settle(r)
    assert await published(r) == []
    counters = r.service.counters()
    assert counters["extract_error"] == 1
    assert counters["capture_error"] == 0


async def test_adapter_returning_none_is_counted() -> None:
    r = rig(adapter=FakeAdapter(result=None))
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["no_extraction"] == 1


async def test_invalid_extraction_is_dropped_not_raised() -> None:
    r = rig(adapter=FakeAdapter(result=extraction(health="weird")))
    one_event(r)
    assert await published(r) == []
    assert r.service.counters()["invalid_event"] == 1


async def test_prepare_runs_once_per_pid_until_relaunch() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    for _ in range(3):
        r.service.signal(TERMINAL.pid, "activate")
        settle(r)
    assert r.adapter.prepared == [TERMINAL.pid]
    r.service.on_terminate(TERMINAL.pid)
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")
    settle(r)
    assert r.adapter.prepared == [TERMINAL.pid, TERMINAL.pid]


async def test_terminate_detaches_and_forgets_pending_bursts() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    r.service.signal(TERMINAL.pid, "activate")
    r.service.step()
    r.service.on_terminate(TERMINAL.pid)
    assert r.observers.detached == [TERMINAL.pid]
    r.service.signal(TERMINAL.pid, "activate")  # late signal from the dead app
    assert settle(r) == 0
    assert r.reader.calls == []
    assert r.service.counters()["unknown_app"] == 1


def _apps_out(r: Rig) -> list[str]:
    return [json.loads(built.data)["app"]["bundle_id"] for built in r.service.take_outbox()]


async def test_switching_to_a_running_app_capture_does_not_know_captures_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """2026-12-26: Zellij's app was running and in front, but not in capture's list (its launch
    was missed, or a stray terminate removed it), so every switch to it was ignored."""
    r = rig()
    caplog.set_level(logging.INFO, logger="seesaw.capture.service")
    r.service.signal(TERMINAL.pid, "activate")
    r.service.on_front(TERMINAL)
    assert settle(r) == 1
    assert r.observers.attached == [TERMINAL.pid]
    r.service.signal(TERMINAL.pid, "activate")
    r.service.on_front(TERMINAL)  # known now: nothing is attached or logged again
    settle(r)
    assert r.observers.attached == [TERMINAL.pid]
    assert [x.event for x in caplog.records].count("capture_app_found_late") == 1  # type: ignore[attr-defined]


async def test_an_app_found_late_is_captured_even_if_its_activate_was_already_dropped() -> None:
    r = rig()
    r.service.signal(TERMINAL.pid, "activate")
    r.service.step()  # the worker drained the signal before the hand-off reached it
    assert r.service.counters()["unknown_app"] == 1
    r.service.on_front(TERMINAL)
    assert settle(r) == 1


async def test_an_app_found_late_that_already_lost_the_front_is_not_captured() -> None:
    r = rig()
    other = dataclasses.replace(TERMINAL, pid=TERMINAL.pid + 1, bundle_id="com.example.other")
    r.service.on_launch(other)
    r.service.signal(TERMINAL.pid, "activate")
    r.service.signal(other.pid, "activate")
    r.service.on_front(TERMINAL)
    settle(r)
    assert _apps_out(r) == [other.bundle_id]


async def test_a_denylisted_app_found_late_is_not_attached_captured_or_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    r = rig()
    caplog.set_level(logging.DEBUG)
    r.service.set_denylist(Denylist([TERMINAL.bundle_id]))
    r.service.signal(TERMINAL.pid, "activate")
    r.service.on_front(TERMINAL)
    assert settle(r) == 0
    assert r.observers.attached == []
    assert r.reader.calls == []
    assert TERMINAL.bundle_id not in caplog.text


async def test_a_recycled_pid_is_captured_as_the_new_app() -> None:
    r = rig()
    r.service.on_launch(dataclasses.replace(TERMINAL, bundle_id="com.example.gone"))
    r.service.signal(TERMINAL.pid, "activate")
    r.service.on_front(TERMINAL)
    settle(r)
    assert _apps_out(r) == [TERMINAL.bundle_id]


async def test_observer_attach_failure_is_counted_not_raised() -> None:
    r = rig()

    def boom(pid: int) -> None:
        raise TimeoutError("app not responding")

    r.observers.attach = boom  # type: ignore[method-assign]
    r.service.on_launch(TERMINAL)
    assert r.service.counters()["observer_error"] == 1


# --- bounded queues (K1 review test) --------------------------------------------------------------


async def test_signal_queue_keeps_newest_n_and_counts_overflow() -> None:
    n = 64
    first = AppInfo(pid=1, bundle_id="com.example.first", name="First")
    r = rig(config=CaptureConfig(signal_queue=n))
    r.service.on_launch(first)
    r.service.on_launch(TERMINAL)
    for _ in range(100):  # the oldest 100: all for `first`
        r.service.signal(first.pid, "AXValueChanged")
    for _ in range(n):
        r.service.signal(TERMINAL.pid, "AXValueChanged")
    assert r.service.counters()["queue_overflow"] == 100
    settle(r)
    assert r.adapter.extracted == [TERMINAL.pid]
    [(_, data, _)] = await published(r)
    assert RawEvent.model_validate_json(data).capture.debounced_from == n


async def test_outbox_keeps_newest_and_counts_its_own_overflow() -> None:
    apps = [AppInfo(pid=p, bundle_id=f"com.example.a{p}", name=f"A{p}") for p in range(1, 6)]
    r = rig(config=CaptureConfig(outbox=2))
    for app in apps:
        r.service.on_launch(app)
        r.service.signal(app.pid, "AXFocusedWindowChanged")
    assert settle(r) == 5
    sent = await published(r)
    assert [RawEvent.model_validate_json(d).app.pid for _, d, _ in sent] == [4, 5]
    counters = r.service.counters()
    assert counters["outbox_overflow"] == 3
    assert counters["queue_overflow"] == 0


async def test_publish_failure_is_counted_and_the_event_dropped() -> None:
    r = rig()
    one_event(r)
    pub = FakePublisher(fail=True)
    assert await r.service.flush(pub) == 0
    assert r.service.counters()["publish_error"] == 1
    assert await published(r) == []


class _DeferringPublisher:
    """The K9a port's transient failure (not connected, timeout, no responders)."""

    def __init__(self) -> None:
        self.calls = 0

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        self.calls += 1
        raise PublishDeferred("TimeoutError")


async def test_a_deferred_publish_keeps_the_event_for_the_next_flush() -> None:
    """K9a slice B (AC7.3): a transient failure leaves the event at the head of the outbox,
    in memory; the next flush sends it with the same ``msg_id`` (JetStream dedupes on it)."""
    r = rig()
    one_event(r)
    pub = _DeferringPublisher()
    assert await r.service.flush(pub) == 0
    assert pub.calls == 1
    counters = r.service.counters()
    assert counters["publish_deferred"] == 1
    assert counters["publish_error"] == 0
    assert counters["published"] == 0
    assert r.service.pending() == 1
    assert r.service.latency_ms() == []  # only a real ack is a latency sample

    r.clock.advance(5000)
    good = FakePublisher()
    assert await r.service.flush(good) == 1
    [(_, data, msg_id)] = good.sent
    assert msg_id == RawEvent.model_validate_json(data).id
    assert r.service.pending() == 0
    assert r.service.counters()["published"] == 1
    assert r.service.latency_ms() == [6000.0]  # settle (1 s) + the outage (5 s)


def _queue(r: Rig, *apps: AppInfo) -> None:
    for app in apps:
        r.service.on_launch(app)
        r.service.signal(app.pid, "AXFocusedWindowChanged")
    settle(r)


APPS = [AppInfo(pid=p, bundle_id=f"com.example.a{p}", name=f"A{p}") for p in range(1, 6)]


def _pids(sent: list[tuple[str, bytes, str]]) -> list[int]:
    return [RawEvent.model_validate_json(d).app.pid for _, d, _ in sent]


async def test_a_deferred_publish_ends_the_round_and_keeps_the_order() -> None:
    r = rig()
    _queue(r, *APPS[:3])
    pub = _DeferringPublisher()
    assert await r.service.flush(pub) == 0
    assert pub.calls == 1  # the round ends: no hammering a server that is not there
    assert r.service.pending() == 3
    good = FakePublisher()
    assert await r.service.flush(good) == 3
    assert _pids(good.sent) == [1, 2, 3]


async def test_a_permanent_failure_drops_only_that_event() -> None:
    class _FailFirst:
        def __init__(self) -> None:
            self.sent: list[tuple[str, bytes, str]] = []

        async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
            if not self.sent and not hasattr(self, "failed"):
                self.failed = True
                raise ValueError("rejected subject")
            self.sent.append((subject, data, msg_id))

    r = rig()
    _queue(r, *APPS[:2])
    pub = _FailFirst()
    assert await r.service.flush(pub) == 1
    assert _pids(pub.sent) == [2]
    counters = r.service.counters()
    assert counters["publish_error"] == 1
    assert counters["publish_deferred"] == 0
    assert r.service.pending() == 0


async def test_the_outage_buffer_is_the_bounded_outbox() -> None:
    """Drop-oldest while deferred (AC7.3): the newest ``outbox`` events survive the outage."""
    r = rig(config=CaptureConfig(outbox=2))
    _queue(r, *APPS[:2])
    assert await r.service.flush(_DeferringPublisher()) == 0
    _queue(r, *APPS[2:])
    assert r.service.pending() == 2
    assert r.service.counters()["outbox_overflow"] == 3
    good = FakePublisher()
    assert await r.service.flush(good) == 2
    assert _pids(good.sent) == [4, 5]


async def test_an_eviction_during_the_ack_never_pops_the_next_event() -> None:
    """The worker can push (and evict the in-flight head) while ``flush`` awaits the ack: the
    head is popped by identity, so the next, unpublished event is never lost."""
    r = rig(config=CaptureConfig(outbox=2))
    _queue(r, *APPS[:2])
    r.service.on_launch(APPS[2])
    r.service.signal(APPS[2].pid, "activate")

    class _PushDuringAck(FakePublisher):
        async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
            if not self.sent:
                settle(r)  # the worker queues C: A (in flight) is evicted
            await super().publish(subject, data, msg_id)

    pub = _PushDuringAck()
    assert await r.service.flush(pub) == 3
    assert _pids(pub.sent) == [1, 2, 3]
    counters = r.service.counters()
    assert counters["outbox_overflow"] == 1
    assert counters["published"] == 3
    assert r.service.pending() == 0


async def test_a_deferral_is_logged_as_metadata_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    r = rig()
    one_event(r)
    await r.service.flush(_DeferringPublisher())
    [rec] = [x for x in caplog.records if getattr(x, "event", "") == "capture_publish_deferred"]
    fields = rec.fields  # type: ignore[attr-defined]
    assert fields["error"] == "PublishDeferred"
    assert fields["cause"] == "TimeoutError"
    assert fields["pending"] == 1
    assert "FAIL src" not in rec.getMessage()


async def test_core_health_is_the_capture_health_sink() -> None:
    sent: list[tuple[str, bytes]] = []

    class _Nc:
        async def publish(self, subject: str, data: bytes) -> None:
            sent.append((subject, data))

    sink: HealthSink = CoreHealth(_Nc(), HEALTH_CAPTURE)  # type: ignore[arg-type]
    await sink.publish(b"{}")
    assert sent == [(HEALTH_CAPTURE, b"{}")]


def test_next_due_reports_the_earliest_deadline() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    assert r.service.next_due_ms() is None
    r.service.signal(TERMINAL.pid, "activate")
    r.service.step()
    assert r.service.next_due_ms() == r.clock.monotonic_ms() + 200


# --- review round 1 -------------------------------------------------------------------------------


OTHER = AppInfo(pid=77, bundle_id="com.google.Chrome", name="Chrome")


def _two_due(r: Rig) -> int:
    r.service.on_launch(TERMINAL)
    r.service.on_launch(OTHER)
    r.service.signal(TERMINAL.pid, "AXFocusedWindowChanged")
    r.service.signal(OTHER.pid, "AXFocusedWindowChanged")
    return settle(r)


@pytest.mark.parametrize("fail_from", [1, 2], ids=["before-extract", "after-extract"])
async def test_raising_secure_field_drops_that_frame_only(fail_from: int) -> None:
    r = rig()
    seen: dict[int, int] = {}

    def flaky(reader: object, pid: int) -> bool:  # an AX timeout on a dead or hung pid
        seen[pid] = seen.get(pid, 0) + 1
        if pid == TERMINAL.pid and seen[pid] >= fail_from:
            raise TimeoutError("guard failed")
        return False

    r.service._secure_field = flaky  # type: ignore[attr-defined]
    assert _two_due(r) == 1  # step() did not raise
    [(_, data, _)] = await published(r)
    assert RawEvent.model_validate_json(data).app.pid == OTHER.pid
    counters = r.service.counters()
    assert counters["secure_field"] == 1
    assert counters["guard_error"] == 1


@pytest.mark.parametrize("fail_on_call", [1, 2], ids=["before-extract", "final-recheck"])
async def test_raising_secure_input_drops_that_frame_and_keeps_the_others(
    fail_on_call: int,
) -> None:
    r = rig()
    calls = {"n": 0}

    def flaky() -> bool:
        calls["n"] += 1
        if calls["n"] == fail_on_call:  # only the first frame's check raises
            raise OSError("ctypes call failed")
        return False

    r.service._secure_input = flaky  # type: ignore[attr-defined]
    assert _two_due(r) == 1  # step() did not raise; one frame survived
    assert len(await published(r)) == 1
    counters = r.service.counters()
    assert counters["secure_input"] == 1
    assert counters["guard_error"] == 1


async def test_unexpected_error_in_capture_is_counted_and_others_survive() -> None:
    r = rig()
    real = r.service._capture  # type: ignore[attr-defined]

    def boom_for_terminal(app: AppInfo, burst: object) -> object:
        if app.pid == TERMINAL.pid:
            raise RuntimeError("bug")
        return real(app, burst)

    r.service._capture = boom_for_terminal  # type: ignore[attr-defined]
    assert _two_due(r) == 1
    assert r.service.counters()["capture_error"] == 1


async def test_relaunch_of_a_tracked_pid_terminates_the_old_app_first() -> None:
    r = rig()
    r.service.on_launch(AppInfo(pid=1, bundle_id="com.example.ok", name="Ok"))
    r.service.signal(1, "activate")
    r.service.step()  # pending burst for the old app
    r.service.on_launch(AppInfo(pid=1, bundle_id=KEYCHAIN.bundle_id, name="Keychain"))
    assert r.observers.attached == [1]
    assert r.observers.detached == [1]
    assert settle(r) == 0
    assert r.reader.calls == []


async def test_relaunch_of_an_allowed_pid_does_not_double_attach() -> None:
    r = rig()
    r.service.on_launch(TERMINAL)
    r.service.on_launch(TERMINAL)
    assert r.observers.attached == [TERMINAL.pid, TERMINAL.pid]
    assert r.observers.detached == [TERMINAL.pid]


# --- K5: one time budget per frame, a fresh reader per AX use (PR #25 review round 1) --------

SLOW_PID = 4242
TEXTEDIT = AppInfo(pid=SLOW_PID, bundle_id="com.apple.TextEdit", name="TextEdit")


class SecureFocus:
    """A K7-shaped secure-field predicate: a focus that did not answer counts as secure."""

    def __init__(self) -> None:
        self.seen: list[object] = []

    def __call__(self, reader: AxReader, pid: int) -> bool:
        el = reader.focused_element(pid)
        self.seen.append(el)
        return el is TIMED_OUT or (el is not None and el.is_secure)


class Greedy(FakeAdapter):
    """An extraction that reads until its reader stops answering (spends the whole budget)."""

    def extract(self, reader: AxReader, pid: int) -> Extraction | None:
        self.extracted.append(pid)
        while reader.focused_window(pid) is not TIMED_OUT:
            pass
        return self.result


def _frame_rig(api: FakeAxApi, **kw: Any) -> tuple[Rig, SecureFocus, ReaderLimits]:
    limits = ReaderLimits()
    guard = SecureFocus()
    r = rig(frames=AxFrames(api, limits=limits, clock=api.clock), secure_field=guard, **kw)
    r.service.on_launch(TEXTEDIT)
    r.service.signal(TEXTEDIT.pid, "AXFocusedWindowChanged")
    return r, guard, limits


async def test_a_slow_app_holds_the_worker_for_one_frame_budget_at_most() -> None:
    """Every call answers in 90 ms (slow, not hung). Prepare, both guards and the extraction
    together stay within deadline_s + guard_reserve_s, and nothing is published unguarded.
    K6 (DESIGN 4 "Workers and quarantine as built"): before, this test allowed "dropped, or
    published as ``timeout``", and the drop was counted as ``secure_field``. Now the outcome
    is exactly one: the frame is dropped and counted as ``ax_timeout`` (the app is slow, no
    secure field was seen), and it is a quarantine strike."""
    api, _, _ = textedit_like(SLOW_PID, filler=40)
    api.cost_s = 0.09
    r, _guard, limits = _frame_rig(api, resolver=default_registry())
    start = api.clock.t
    settle(r)
    assert api.clock.t - start <= limits.deadline_s + limits.guard_reserve_s + 1e-9
    assert await published(r) == []
    counters = r.service.counters()
    assert counters["ax_timeout"] == 1
    assert counters["secure_field"] == 0
    assert r.service.quarantined() == frozenset()  # one strike; the second quarantines


async def test_the_reserve_keeps_the_guard_after_a_greedy_extraction() -> None:
    """An extraction that spends its whole deadline cannot starve the secure-field check
    after it: that guard gets the reserve, reads the focus and the frame is published."""
    api, _, _ = textedit_like(SLOW_PID)
    api.cost_s = 0.005
    r, guard, limits = _frame_rig(api, adapter=Greedy())
    start = api.clock.t
    settle(r)
    assert api.clock.t - start <= limits.deadline_s + limits.guard_reserve_s + 1e-9
    assert len(guard.seen) == 2
    assert all(el is not TIMED_OUT and el is not None for el in guard.seen), guard.seen
    assert len(await published(r)) == 1


async def test_a_starved_guard_after_fails_closed() -> None:
    """With a frame budget too small for the guard after, it answers TIMED_OUT and the frame
    is dropped, never published unguarded."""
    api, _, _ = textedit_like(SLOW_PID)
    api.cost_s = 0.005
    limits = ReaderLimits(guard_reserve_s=0.0)
    guard = SecureFocus()
    r = rig(
        frames=AxFrames(api, limits=limits, clock=api.clock), secure_field=guard, adapter=Greedy()
    )
    r.service.on_launch(TEXTEDIT)
    r.service.signal(TEXTEDIT.pid, "AXFocusedWindowChanged")
    settle(r)
    assert guard.seen[-1] is TIMED_OUT
    assert await published(r) == []
    # K6: dropped as before, but counted as what it is: the guard got no answer in time
    # because the frame's budget was spent on fast calls (5 ms each), not because the app
    # hung: ``ax_budget``, no strike (owner observe run 2026-12-08)
    counters = r.service.counters()
    assert counters["ax_budget"] == 1
    assert counters["ax_timeout"] == 0
    assert counters["secure_field"] == 0


async def test_a_starved_guard_after_with_slow_calls_is_ax_timeout() -> None:
    """The same starved guard, but the app answers slowly (60 ms a call): unresponsive."""
    api, _, _ = textedit_like(SLOW_PID)
    api.cost_s = 0.06
    limits = ReaderLimits(guard_reserve_s=0.0)
    guard = SecureFocus()
    r = rig(
        frames=AxFrames(api, limits=limits, clock=api.clock), secure_field=guard, adapter=Greedy()
    )
    r.service.on_launch(TEXTEDIT)
    r.service.signal(TEXTEDIT.pid, "AXFocusedWindowChanged")
    settle(r)
    assert guard.seen[-1] is TIMED_OUT
    assert await published(r) == []
    counters = r.service.counters()
    assert counters["ax_timeout"] == 1
    assert counters["ax_budget"] == 0


class _SlowWindowLookup:
    """A ``window_of`` that takes ``cost_s`` (``CGWindowListCopyWindowInfo`` has no AX
    messaging timeout and is not on the frame's budget) and records what the secure-field
    guard had seen when it was called."""

    def __init__(self, api: FakeAxApi, guard: SecureFocus, cost_s: float) -> None:
        self.api, self.guard, self.cost_s = api, guard, cost_s
        self.guards_seen_at_call: list[int] = []

    def __call__(self, reader: AxReader, pid: int) -> int | None:
        self.guards_seen_at_call.append(len(self.guard.seen))
        self.api.clock.t += self.cost_s
        return 77


async def test_a_slow_window_lookup_never_costs_the_text_event() -> None:
    """PR #51 review: the crop's window lookup runs after the closing guard, so even a
    lookup that outlasts the frame cannot starve that guard and drop the text event."""
    api, _, _ = textedit_like(SLOW_PID)
    api.cost_s = 0.005
    requests: list[Any] = []
    adapter = Greedy(result=extraction(text=None, text_source="none", health="degraded"))
    limits = ReaderLimits()
    guard = SecureFocus()
    lookup = _SlowWindowLookup(api, guard, cost_s=limits.deadline_s + limits.guard_reserve_s)
    r = rig(
        frames=AxFrames(api, limits=limits, clock=api.clock),
        secure_field=guard,
        adapter=adapter,
        crops=requests.append,
        window_of=lookup,
    )
    r.service.on_launch(TEXTEDIT)
    r.service.signal(TEXTEDIT.pid, "AXFocusedWindowChanged")
    settle(r)
    assert all(el is not TIMED_OUT for el in guard.seen), guard.seen
    assert len(await published(r)) == 1  # the text event went out
    assert lookup.guards_seen_at_call == [2]  # after both guards, the closing one included
    [req] = requests
    assert req.window_id == 77


class _RecordingFrames:
    def __init__(self) -> None:
        self.frames: list[list[tuple[bool, FakeReader]]] = []

    def __call__(self) -> _RecordingFrames:
        self.frames.append([])
        return self

    def reader(self, *, closing: bool = False) -> FakeReader:
        reader = FakeReader()
        self.frames[-1].append((closing, reader))
        return reader

    timeouts = 0
    api_disabled = False


def test_each_ax_use_gets_a_fresh_reader_from_one_frame() -> None:
    """Each AX use (prepare, the guard before, extract, the guard after) gets its own reader,
    so a spent extraction cannot fail the guard after it; all come from one frame, and only
    the guard after may use the reserve."""
    frames = _RecordingFrames()
    r = rig(frames=frames)
    one_event(r)
    [frame] = frames.frames
    [(_, prepare), (_, extract)] = r.adapter.readers
    [(guard_before, _), (guard_after, _)] = r.secure_field.args
    assert [reader for _, reader in frame] == [prepare, guard_before, extract, guard_after]
    assert [closing for closing, _ in frame] == [False, False, False, True]
    assert len({id(reader) for _, reader in frame}) == 4
    assert r.reader.calls == []


def test_without_frames_the_shared_reader_is_used() -> None:
    r = rig()
    one_event(r)
    assert r.reader.calls


@pytest.mark.parametrize(
    ("message", "shown"),
    [("TimeoutError", "TimeoutError"), ("FAIL src/auth.test.ts", "unknown"), ("", "unknown")],
)
def test_a_deferral_cause_is_a_type_name_or_unknown(message: str, shown: str) -> None:
    assert deferred_cause(PublishDeferred(message)) == shown


async def test_held_events_of_an_app_denylisted_during_an_outage_are_never_published() -> None:
    """Issue #42: events held through an outage are checked against the live denylist when
    they would go out, so a hot reload during the outage keeps them off JetStream."""
    r = rig()
    _queue(r, *APPS[:3])
    assert await r.service.flush(_DeferringPublisher()) == 0  # NATS down: all three held
    before = r.service.counters()["denylist"]
    r.service.set_denylist(Denylist.default().with_extra([APPS[1].bundle_id]))
    good = FakePublisher()
    assert await r.service.flush(good) == 2
    assert _pids(good.sent) == [1, 3]
    assert r.service.pending() == 0
    assert r.service.counters()["denylist"] == before + 1
    assert r.service.counters()["published"] == 2


async def test_a_denylisted_head_does_not_block_the_events_behind_it() -> None:
    r = rig()
    _queue(r, *APPS[:2])
    before = r.service.counters()["denylist"]
    r.service.set_denylist(Denylist.default().with_extra([APPS[0].bundle_id]))
    good = FakePublisher()
    assert await r.service.flush(good) == 1
    assert _pids(good.sent) == [2]
    assert r.service.pending() == 0  # the denied head left the outbox, not just skipped
    assert r.service.counters()["denylist"] == before + 1
