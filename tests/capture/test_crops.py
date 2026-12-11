"""K8 crop worker (Thread E): AC4.1 (a)-(h), AC4.2, AC4.3, all on fakes and fake time.

"No crop" is asserted as zero calls on the capture port: the pixels never entered the
process. Each AC4.1 negative condition has its own test and its own counter; a guard that
raises means no crop (fail closed). The Hypothesis property at the end draws every
condition at once.
"""

from __future__ import annotations

import json
import logging

import pytest
from capture_fakes import FakeAdapter, extraction
from crop_fakes import (
    GHOSTTY,
    TEXT_ID,
    FakeCapture,
    FakeEncoder,
    FakeStore,
    OrderedPublisher,
    crop_rig,
    denied,
    request,
    text_event,
)
from hypothesis import example, given, settings
from hypothesis import strategies as st

from seesaw.capture.crops import (
    CROP_HEALTH,
    CropConfig,
    CropLimits,
    HealthSignal,
    build_visual_event,
)
from seesaw.capture.ports import PublishDeferred, ScreenRecordingDenied
from seesaw.contracts.models import RawEvent

MiB = 1024 * 1024


def NO_TEXT() -> bool:
    """``text_pending`` for a flush with no text event waiting in the service outbox."""
    return False


def run(r, *reqs) -> int:  # type: ignore[no-untyped-def]
    for q in reqs or (request(),):
        r.crops.request(q)
    return r.crops.run_once()


def suppressed(r, reason: str) -> None:  # type: ignore[no-untyped-def]
    """No pixels: the capture port was never called, nothing queued, and the one counter."""
    assert r.capture.calls == []
    assert r.crops.pending_visuals() == 0
    counters = r.crops.counters()
    assert counters[f"crop_{reason}"] == 1, dict(counters)
    assert counters["crop_queued"] == 0


# --- the happy path -------------------------------------------------------------------------


async def test_ac4_2_crop_is_put_then_published_as_a_follow_up_visual_event() -> None:
    r = crop_rig()
    assert run(r) == 1
    assert r.capture.calls == [(4242, 77, 1600)]
    store = FakeStore()
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 1

    [(subject, data, msg_id)] = pub.sent
    event = RawEvent.model_validate_json(data)
    assert subject == "seesaw.raw.v1.visual"
    assert event.event_type == "visual"
    assert msg_id == event.id
    assert event.id != TEXT_ID
    assert event.related_id == TEXT_ID
    assert event.crop_ref == f"obj://SEESAW_CROPS/{event.id}.jpg"
    assert event.text is None
    assert event.ts_ms == r.clock.now_ms()
    text = json.loads(text_event())
    assert event.window.model_dump() == text["window"]
    assert event.app.model_dump() == text["app"]
    assert event.ax.health == "degraded"
    # put acked before the publish, under the visual event's own id
    assert store.order == [("put", f"{event.id}.jpg"), ("publish", event.id)]
    assert store.objects[f"{event.id}.jpg"].startswith(b"\xff\xd8")
    counters = r.crops.counters()
    assert counters["crop_queued"] == 1
    assert counters["crop_published"] == 1


def test_visual_event_is_built_from_the_scrubbed_text_event_only() -> None:
    built = build_visual_event(text_event(), event_id="01M8XKMJZG20VPSTFN12AFJ7FY", ts_ms=5)
    doc = json.loads(built.data)
    assert doc["related_id"] == TEXT_ID
    assert doc["text"] is None
    assert doc["privacy"]["redactions"] == [{"rule": "jwt", "count": 1}]
    assert doc["capture"]["debounced_from"] == 2
    assert built.subject == "seesaw.raw.v1.visual"


def test_default_config_is_disabled_and_makes_no_crop() -> None:
    assert CropConfig().enabled is False  # K8: ships disabled; E1 must verify first
    assert CropConfig().min_interval_s == 5.0
    r = crop_rig(enabled=False)
    assert run(r) == 0
    suppressed(r, "disabled")
    assert r.frames.readers == []  # not even an AX read
    assert r.locate_calls == []
    r.crops.request(request())
    assert r.crops.queued() == 0  # never queued


def test_ac4_1_g_disabled_after_the_request_was_queued_is_honoured() -> None:
    """A request queued while enabled, then crops switched off (a config reload, K9)."""
    r = crop_rig()
    r.crops.request(request())
    r.crops._config = CropConfig(enabled=False)
    r.crops.run_once()
    suppressed(r, "disabled")


# --- AC4.1: one test per negative condition ------------------------------------------------


@pytest.mark.parametrize("health", ["ok", "partial", "timeout"])
def test_ac4_1_a_a_healthy_frame_gets_no_crop(health: str) -> None:
    r = crop_rig()
    run(r, request(health=health))
    suppressed(r, "not_degraded")
    assert r.frames.readers == []


@pytest.mark.parametrize("health", ["ok", "partial", "timeout"])
def test_ac4_1_a_rechecked_at_capture_time(health: str) -> None:
    r = crop_rig(health=health)  # the window has text again by the time the crop runs
    run(r)
    suppressed(r, "not_degraded")


def test_ac4_1_a_degraded_and_empty_are_the_only_crop_healths() -> None:
    assert frozenset({"degraded", "empty"}) == CROP_HEALTH


def test_ac4_1_b_a_denylisted_app_gets_no_crop() -> None:
    r = crop_rig()
    r.denylist[0] = denied(GHOSTTY)
    run(r)
    suppressed(r, "denylist")
    assert r.frames.readers == []


def test_ac4_1_b_denylist_hot_reload_before_capture_is_honoured() -> None:
    r = crop_rig()
    r.crops.request(request())
    r.denylist[0] = denied(GHOSTTY)  # reloaded while the request waited
    r.crops.run_once()
    suppressed(r, "denylist")


def test_ac4_1_b_denylist_hot_reload_during_the_capture_discards_the_image() -> None:
    """Issue #32: a denylist reload while ``capture()`` waits (up to 1.5 s) must not let
    one crop of the now-denylisted app through."""
    r = crop_rig()
    r.capture.during = lambda: r.denylist.__setitem__(0, denied(GHOSTTY))
    run(r)
    assert len(r.capture.calls) == 1
    assert r.crops.pending_visuals() == 0
    assert r.encoder.calls == []  # discarded before encoding
    assert r.crops.counters()["crop_denylist"] == 1


def test_ac4_1_c_secure_input_gets_no_crop() -> None:
    r = crop_rig()
    r.secure_input.on = True
    run(r)
    suppressed(r, "secure_input")
    assert r.frames.readers == []


def test_ac4_1_c_secure_input_during_the_capture_discards_the_image() -> None:
    r = crop_rig()
    r.capture.during = lambda: setattr(r.secure_input, "on", True)
    run(r)
    assert len(r.capture.calls) == 1
    assert r.crops.pending_visuals() == 0
    assert r.encoder.calls == []  # discarded before encoding
    assert r.crops.counters()["crop_secure_input"] == 1


def test_ac4_1_d_a_secure_field_gets_no_crop() -> None:
    r = crop_rig()
    r.secure_field.on = True
    run(r)
    suppressed(r, "secure_field")


def test_ac4_1_d_secure_field_during_the_capture_discards_the_image() -> None:
    r = crop_rig()
    r.capture.during = lambda: setattr(r.secure_field, "on", True)
    run(r)
    assert len(r.capture.calls) == 1
    assert r.encoder.calls == []
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_secure_field"] == 1


def test_ac4_1_e_without_screen_recording_no_crop_and_one_health_signal() -> None:
    r = crop_rig()
    r.screen.on = False
    run(r)
    suppressed(r, "permission_missing")
    assert r.crops.take_health_signals() == [
        HealthSignal(name="permission_missing", permission="screen_recording")
    ]
    run(r)  # AC4.3: published once, crops stay disabled
    assert r.crops.take_health_signals() == []
    assert r.crops.permission_missing is True
    assert r.crops.counters()["crop_permission_missing"] == 2
    assert r.capture.calls == []


def test_ac4_3_a_capture_denied_disables_crops_once() -> None:
    r = crop_rig(capture=FakeCapture(raises=ScreenRecordingDenied("declined")))
    run(r)
    assert len(r.capture.calls) == 1
    assert r.crops.pending_visuals() == 0
    assert [s.name for s in r.crops.take_health_signals()] == ["permission_missing"]
    r.clock.advance(10_000)
    r.screen.on = True  # a stale "granted" does not re-enable them (restart needed)
    run(r, request(requested_ms=r.clock.monotonic_ms()))
    assert len(r.capture.calls) == 1
    assert r.crops.take_health_signals() == []
    assert r.crops.counters()["crop_permission_missing"] == 2


def test_ac4_3_a_denied_grant_never_reaches_the_queue() -> None:
    r = crop_rig()
    r.screen.on = False
    run(r)
    r.crops.request(request())
    assert r.crops.queued() == 0


def test_ac4_1_f_rate_limit_one_per_five_seconds_per_app() -> None:
    r = crop_rig()
    assert run(r) == 1
    r.clock.advance(4999)
    assert run(r, request(requested_ms=r.clock.monotonic_ms())) == 0
    assert len(r.capture.calls) == 1
    assert r.crops.counters()["crop_rate_limited"] == 1
    # another app is not limited by Ghostty's crop
    other = request(bundle_id="com.example.canvas", requested_ms=r.clock.monotonic_ms())
    assert run(r, other) == 1
    r.clock.advance(1)
    assert run(r, request(requested_ms=r.clock.monotonic_ms())) == 1
    assert len(r.capture.calls) == 3


def test_ac4_1_f_rate_limited_crop_makes_no_ax_read() -> None:
    r = crop_rig()
    run(r)
    before = len(r.frames.readers)
    r.clock.advance(1000)
    run(r, request(requested_ms=r.clock.monotonic_ms()))
    assert len(r.frames.readers) == before


def test_ac4_1_g_disabled_gets_no_crop() -> None:
    r = crop_rig(enabled=False)
    run(r)
    suppressed(r, "disabled")


def test_ac4_1_h_a_private_window_gets_no_crop() -> None:
    r = crop_rig(
        adapter=FakeAdapter(
            adapter_id="terminal", result=extraction(health="degraded", private=True)
        )
    )
    run(r)
    suppressed(r, "private_window")


def test_ac4_1_h_a_private_request_gets_no_crop() -> None:
    r = crop_rig()
    run(r, request(private=True))
    suppressed(r, "private_window")
    assert r.frames.readers == []


def test_ac4_1_h_a_web_page_in_an_unrouted_app_gets_no_crop() -> None:
    r = crop_rig(
        adapter=FakeAdapter(
            adapter_id="generic",
            result=extraction(health="empty", unsupported_browser=True),
        )
    )
    run(r, request(adapter_id="generic"))
    suppressed(r, "private_window")


@pytest.mark.parametrize("adapter_id", ["browser", "safari", "generic-web"])
def test_ac4_1_h_browsers_get_no_crop_until_e1(adapter_id: str) -> None:
    """K4 owner decision 10: private-window markers are unverified until E1, and pixels
    cannot be scrubbed, so browser frames get no crop (provisional). Issue #44 (owner,
    2026-12-11): ``generic-web`` has no private-window check at all, so it gets none either."""
    r = crop_rig()
    run(r, request(adapter_id=adapter_id, bundle_id="com.google.Chrome"))
    suppressed(r, "browser_unverified")
    assert r.frames.readers == []


# --- fail closed --------------------------------------------------------------------------


class Boom:
    def __call__(self, *args: object) -> bool:
        raise RuntimeError("guard blew up")


@pytest.mark.parametrize(
    ("port", "reason"),
    [
        ("secure_input", "secure_input"),
        ("secure_field", "secure_field"),
        ("screen", "guard_error"),  # issue #33: never a false permission_missing
        ("denylist", "denylist"),
    ],
)
def test_a_guard_that_raises_means_no_crop(port: str, reason: str) -> None:
    r = crop_rig()
    if port == "denylist":
        r.crops._denylist = Boom()  # type: ignore[assignment]
    elif port == "screen":
        r.crops._screen_recording = Boom()  # type: ignore[assignment]
    else:
        setattr(r.crops, f"_{port}", Boom())
    run(r)
    suppressed(r, reason)
    assert r.crops.counters()["crop_guard_error"] == 1


def test_a_preflight_that_raises_once_is_not_a_missing_grant() -> None:
    """Issue #33: a raising preflight fails closed for that request only. Crops stay on,
    no ``permission_missing`` signal goes out, and the next request captures."""
    r = crop_rig()
    calls = []

    def flaky() -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bridging error")
        return True

    r.crops._screen_recording = flaky  # type: ignore[assignment]
    run(r)
    suppressed(r, "guard_error")
    assert r.crops.permission_missing is False
    assert r.crops.take_health_signals() == []
    run(r)
    assert len(r.capture.calls) == 1
    assert r.crops.pending_visuals() == 1


def test_a_preflight_that_raises_after_the_capture_drops_the_image_only() -> None:
    """Issue #33, the post-capture re-check: the image already exists, so it is dropped
    before encoding, and crops stay on with no ``permission_missing``."""
    r = crop_rig()

    def boom() -> bool:
        raise RuntimeError("bridging error")

    r.capture.during = lambda: setattr(r.crops, "_screen_recording", boom)
    run(r)
    assert len(r.capture.calls) == 1
    assert r.encoder.calls == []
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_guard_error"] == 1
    assert r.crops.permission_missing is False
    assert r.crops.take_health_signals() == []


def test_an_adapter_that_raises_means_no_crop() -> None:
    r = crop_rig(adapter=FakeAdapter(adapter_id="terminal", raises=RuntimeError("x")))
    run(r)
    suppressed(r, "extract_error")


def test_a_locator_that_raises_means_no_crop() -> None:
    r = crop_rig()

    def boom(reader: object, pid: int) -> int | None:
        raise OSError("SPI gone")

    r.crops._locate = boom  # type: ignore[assignment]
    run(r)
    suppressed(r, "no_window")


def test_no_certain_window_match_means_no_crop() -> None:
    r = crop_rig()
    r.located[0] = None
    run(r)
    suppressed(r, "no_window")


def test_capture_finding_no_matching_window_means_no_crop() -> None:
    r = crop_rig(capture=FakeCapture(image=None))
    run(r)
    assert len(r.capture.calls) == 1
    assert r.crops.counters()["crop_no_window"] == 1
    assert r.crops.pending_visuals() == 0


def test_a_different_focused_window_means_no_crop() -> None:
    r = crop_rig(
        adapter=FakeAdapter(
            adapter_id="terminal", result=extraction(title="other window", health="degraded")
        )
    )
    run(r)
    suppressed(r, "window_changed")


def test_a_stale_request_is_not_captured() -> None:
    r = crop_rig()
    r.crops.request(request(requested_ms=0.0))
    r.clock.advance(CropLimits().max_age_ms + 1)
    r.crops.run_once()
    suppressed(r, "stale")


@pytest.mark.parametrize(
    ("exc", "reason"), [(TimeoutError(), "capture_timeout"), (RuntimeError(), "capture_error")]
)
def test_a_failed_capture_spends_the_rate_slot(exc: BaseException, reason: str) -> None:
    r = crop_rig(capture=FakeCapture(raises=exc))
    run(r)
    assert r.crops.counters()[f"crop_{reason}"] == 1
    r.clock.advance(1000)
    run(r, request(requested_ms=r.clock.monotonic_ms()))
    assert len(r.capture.calls) == 1  # no hammering a failing capture
    assert r.crops.counters()["crop_rate_limited"] == 1


# --- AC4.2: encoding within 1 MiB and 1600 px ------------------------------------------------


def test_ac4_2_re_encodes_at_lower_quality_then_smaller_until_under_one_mib() -> None:
    sizes = {(0.7, 1600): 3 * MiB, (0.55, 1600): 2 * MiB, (0.4, 1600): MiB + 1, (0.7, 1200): MiB}
    enc = FakeEncoder(size=lambda q, e: sizes.get((q, e), 5 * MiB))
    r = crop_rig(encoder=enc)
    assert run(r) == 1
    assert enc.calls == [(0.7, 1600), (0.55, 1600), (0.4, 1600), (0.7, 1200)]


def test_ac4_2_too_large_at_every_step_means_no_crop() -> None:
    enc = FakeEncoder(size=lambda q, e: 2 * MiB)
    r = crop_rig(encoder=enc)
    assert run(r) == 0
    assert r.crops.counters()["crop_too_large"] == 1
    assert r.crops.pending_visuals() == 0
    assert len(enc.calls) == len(CropLimits().qualities) * len(CropLimits().edges)


def test_ac4_2_an_encoder_ignoring_the_long_edge_is_rejected() -> None:
    class Liar(FakeEncoder):
        def encode(self, image, *, quality, long_edge):  # type: ignore[no-untyped-def]
            out = super().encode(image, quality=quality, long_edge=4000)
            return out

    enc = Liar(width=3200, height=2000)
    r = crop_rig(encoder=enc)
    assert run(r) == 0
    assert r.crops.counters()["crop_too_large"] == 1


def test_an_encoder_that_raises_means_no_crop() -> None:
    r = crop_rig(encoder=FakeEncoder(raises=RuntimeError("imageio")))
    assert run(r) == 0
    assert r.crops.counters()["crop_encode_error"] == 1


# --- the queue and the flush ---------------------------------------------------------------


def test_request_queue_is_bounded_drop_oldest() -> None:
    r = crop_rig(limits=CropLimits(queue=2))
    for n in range(5):
        r.crops.request(request(raw_id=f"01M8XK{n:020d}", requested_ms=0.0))
    assert r.crops.queued() == 2
    assert r.crops.counters()["crop_queue_overflow"] == 3


async def test_a_failed_put_publishes_no_visual_event() -> None:
    r = crop_rig()
    run(r)
    store = FakeStore(fail=True)
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert pub.sent == []
    assert r.crops.counters()["crop_store_error"] == 1


async def test_a_failed_publish_is_counted() -> None:
    r = crop_rig()
    run(r)
    store = FakeStore()
    pub = OrderedPublisher(store, fail=True)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert r.crops.counters()["crop_publish_error"] == 1


def test_logs_carry_no_title_text_or_pixels(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    r = crop_rig()
    run(r)
    r.secure_input.on = True
    r.clock.advance(6000)
    run(r, request(requested_ms=r.clock.monotonic_ms()))
    assert caplog.records
    for rec in caplog.records:
        blob = rec.getMessage() + json.dumps(getattr(rec, "fields", {}))
        assert "vim notes" not in blob
        assert "IMAGE" not in blob


# --- the property: no crop unless every condition holds -------------------------------------


@settings(max_examples=300, deadline=None)
@example(
    healthy=False,
    denylisted=False,
    secure_input=False,
    secure_field=False,
    granted=True,
    rate_limited=False,
    enabled=True,
    private="no",
    located=True,
    raising="none",
)
@given(
    healthy=st.booleans(),
    denylisted=st.booleans(),
    secure_input=st.booleans(),
    secure_field=st.booleans(),
    granted=st.booleans(),
    rate_limited=st.booleans(),
    enabled=st.booleans(),
    private=st.sampled_from(["no", "extraction", "request", "browser", "unsupported"]),
    located=st.booleans(),
    raising=st.sampled_from(["none", "secure_input", "secure_field", "screen"]),
)
def test_no_crop_unless_every_ac4_1_condition_holds(
    healthy: bool,
    denylisted: bool,
    secure_input: bool,
    secure_field: bool,
    granted: bool,
    rate_limited: bool,
    enabled: bool,
    private: str,
    located: bool,
    raising: str,
) -> None:
    health = "ok" if healthy else "degraded"
    result = extraction(
        title="vim notes.md",
        health=health,
        private=private == "extraction",
        unsupported_browser=private == "unsupported",
    )
    r = crop_rig(enabled=enabled, adapter=FakeAdapter(adapter_id="terminal", result=result))
    if rate_limited:
        r.crops._last[GHOSTTY] = r.clock.monotonic_ms()
    if denylisted:
        r.denylist[0] = denied(GHOSTTY)
    r.secure_input.on = secure_input
    r.secure_field.on = secure_field
    r.screen.on = granted
    r.located[0] = 77 if located else None
    if raising == "secure_input":
        r.crops._secure_input = Boom()  # type: ignore[assignment]
    elif raising == "secure_field":
        r.crops._secure_field = Boom()  # type: ignore[assignment]
    elif raising == "screen":
        r.crops._screen_recording = Boom()  # type: ignore[assignment]
    q = request(
        private=private == "request",
        adapter_id="browser" if private == "browser" else "terminal",
    )
    run(r, q)
    allowed = (
        not healthy
        and not denylisted
        and not secure_input
        and not secure_field
        and granted
        and not rate_limited
        and enabled
        and private == "no"
        and located
        and raising == "none"
    )
    assert bool(r.capture.calls) == allowed
    assert (r.crops.pending_visuals() == 1) == allowed


def test_ac4_1_b_the_denylist_is_read_again_for_every_crop() -> None:
    r = crop_rig()
    assert run(r) == 1
    r.denylist[0] = denied(GHOSTTY)  # hot reload after a crop was taken
    r.clock.advance(6000)
    assert run(r, request(requested_ms=r.clock.monotonic_ms())) == 0
    assert len(r.capture.calls) == 1
    assert r.crops.counters()["crop_denylist"] == 1


def test_ac4_3_losing_the_grant_twice_signals_once() -> None:
    r = crop_rig()
    r.crops._lose_permission()
    r.crops._lose_permission()  # e.g. a preflight and a capture answer in a race
    assert len(r.crops.take_health_signals()) == 1


# --- K9a slice B: crops are kept across an outage, and never overtake text -----------------


class _Deferring:
    """A store or publisher that defers (transient) until ``up`` is set."""

    def __init__(self, store: FakeStore, *, up: bool = False) -> None:
        self.store = store
        self.up = up
        self.calls = 0

    async def put(self, name: str, data: bytes) -> None:
        self.calls += 1
        if not self.up:
            raise PublishDeferred("NoServersError")
        await self.store.put(name, data)


def _queued(r, n: int = 1) -> None:  # type: ignore[no-untyped-def]
    for i in range(n):
        r.clock.advance(6000)  # past the per-app rate limit
        r.crops.request(request(requested_ms=r.clock.monotonic_ms()))
        assert r.crops.run_once() == 1, i


async def test_a_visual_event_waits_while_any_text_event_is_pending() -> None:
    """A visual event refers to its text event (``related_id``): it never goes out first."""
    r = crop_rig()
    _queued(r)
    store = FakeStore()
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=lambda: True) == 0
    assert store.order == []
    assert r.crops.pending_visuals() == 1
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 1
    assert [op for op, _ in store.order] == ["put", "publish"]


async def test_text_pending_is_asked_before_each_visual_event() -> None:
    r = crop_rig()
    _queued(r, 2)
    answers = iter([False, True])
    store = FakeStore()
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=lambda: next(answers)) == 1
    assert r.crops.pending_visuals() == 1


async def test_a_deferred_put_keeps_the_crop_for_the_next_flush() -> None:
    r = crop_rig()
    _queued(r, 2)
    store = FakeStore()
    deferring = _Deferring(store)
    pub = OrderedPublisher(store)
    assert await r.crops.flush(deferring, pub, text_pending=NO_TEXT) == 0
    assert deferring.calls == 1  # the round ends at the first deferral
    counters = r.crops.counters()
    assert counters["crop_publish_deferred"] == 1
    assert counters["crop_store_error"] == 0
    assert r.crops.pending_visuals() == 2
    deferring.up = True
    assert await r.crops.flush(deferring, pub, text_pending=NO_TEXT) == 2
    assert r.crops.counters()["crop_published"] == 2


async def test_a_deferred_publish_after_the_put_only_publishes_again() -> None:
    r = crop_rig()
    _queued(r)
    store = FakeStore()

    class _Pub(OrderedPublisher):
        up = False

        async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
            if not self.up:
                raise PublishDeferred("TimeoutError")
            await super().publish(subject, data, msg_id)

    pub = _Pub(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert r.crops.counters()["crop_publish_deferred"] == 1
    assert r.crops.pending_visuals() == 1
    pub.up = True
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 1
    assert [op for op, _ in store.order] == ["put", "publish"]  # one put, not two


async def test_a_permanent_put_failure_drops_that_crop_and_goes_on() -> None:
    r = crop_rig()
    _queued(r, 2)
    store = FakeStore()

    class _FailFirst:
        calls = 0

        async def put(self, name: str, data: bytes) -> None:
            self.calls += 1
            if self.calls == 1:
                raise ValueError("bucket not found")
            await store.put(name, data)

    pub = OrderedPublisher(store)
    assert await r.crops.flush(_FailFirst(), pub, text_pending=NO_TEXT) == 1
    assert r.crops.counters()["crop_store_error"] == 1
    assert r.crops.pending_visuals() == 0


async def test_an_eviction_during_the_put_never_pops_the_next_crop() -> None:
    r = crop_rig(limits=CropLimits(outbox=2))
    _queued(r, 2)
    store = FakeStore()

    class _QueueDuringPut:
        calls = 0

        async def put(self, name: str, data: bytes) -> None:
            self.calls += 1
            if self.calls == 1:
                _queued(r)  # the crop thread queues a third: the in-flight head is evicted
            await store.put(name, data)

    pub = OrderedPublisher(store)
    assert await r.crops.flush(_QueueDuringPut(), pub, text_pending=NO_TEXT) == 3
    assert r.crops.counters()["crop_outbox_overflow"] == 1
    assert r.crops.pending_visuals() == 0


async def test_a_held_crop_of_an_app_denylisted_in_an_outage_is_never_put_or_published() -> None:
    """Issue #42: a crop waiting out an outage is checked against the live denylist when it
    would go out; the JPEG never reaches the Object Store."""
    r = crop_rig()
    _queued(r)
    store = FakeStore()
    deferring = _Deferring(store)
    pub = OrderedPublisher(store)
    assert await r.crops.flush(deferring, pub, text_pending=NO_TEXT) == 0  # held
    r.denylist[0] = denied(GHOSTTY)  # hot reload during the outage
    deferring.up = True
    assert await r.crops.flush(deferring, pub, text_pending=NO_TEXT) == 0
    assert store.objects == {}
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_denylist"] == 1
    assert r.crops.counters()["crop_published"] == 0


async def test_a_denylist_that_raises_at_flush_drops_the_crop_as_a_guard_error() -> None:
    """Review of #42: the flush-time read fails closed like every other denylist read."""
    r = crop_rig()
    _queued(r)
    r.crops._denylist = Boom()  # type: ignore[assignment]
    store = FakeStore()
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert store.objects == {}
    assert pub.sent == []
    assert r.crops.pending_visuals() == 0
    counters = r.crops.counters()
    assert counters["crop_guard_error"] == 1
    assert counters["crop_denylist"] == 1


async def test_a_crop_put_before_a_reload_is_not_published_and_stays_until_its_ttl() -> None:
    """Issue #42's residual: the put was acked, the publish deferred, then the app was
    denylisted. The visual event never goes out; the object waits out its TTL."""
    r = crop_rig()
    _queued(r)
    store = FakeStore()

    class _Pub(OrderedPublisher):
        up = False

        async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
            if not self.up:
                raise PublishDeferred("TimeoutError")
            await super().publish(subject, data, msg_id)

    pub = _Pub(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert len(store.objects) == 1  # the put was acked
    r.denylist[0] = denied(GHOSTTY)
    pub.up = True
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert pub.sent == []
    assert len(store.objects) == 1  # the residual: no delete on the store port
    assert r.crops.pending_visuals() == 0
    assert r.crops._stored is None
    assert r.crops.counters()["crop_denylist"] == 1


async def test_a_denylisted_head_crop_does_not_block_the_crop_behind_it() -> None:
    r = crop_rig()
    _queued(r)
    other = "com.example.canvas"
    r.crops.request(request(bundle_id=other, requested_ms=r.clock.monotonic_ms()))
    assert r.crops.run_once() == 1
    r.denylist[0] = denied(GHOSTTY)
    store = FakeStore()
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 1
    assert len(pub.sent) == 1
    assert len(store.objects) == 1
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_denylist"] == 1


# --- issue #43: the window is identified by its CGWindowID, not by its title ----------------


def _degraded(title: str | None, **kw) -> FakeAdapter:  # type: ignore[no-untyped-def]
    return FakeAdapter(
        adapter_id="terminal",
        result=extraction(title=title, text=None, text_source="none", health="degraded", **kw),
    )


@pytest.mark.parametrize("title", [None, "", "vim notes.md"])
def test_another_window_with_the_same_or_no_title_gets_no_crop(title: str | None) -> None:
    """Degraded (Metal, canvas) windows often have no title, and two windows of one app can
    share one: a title match is not the same window (red team defect 1)."""
    r = crop_rig(adapter=_degraded(title))
    r.located[0] = 78  # the focus moved to another window of the app
    run(r, request(title=title, window_id=77))
    suppressed(r, "window_changed")


def test_a_request_with_no_window_id_gets_no_crop() -> None:
    r = crop_rig()
    run(r, request(window_id=None))
    suppressed(r, "no_window")
    assert r.locate_calls == []  # decided before any AX read


def test_a_window_swapped_during_the_capture_discards_the_image() -> None:
    r = crop_rig()
    r.capture.during = lambda: r.located.__setitem__(0, 78)
    run(r)
    assert len(r.capture.calls) == 1
    assert r.encoder.calls == []  # discarded before encoding
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_window_changed"] == 1


def test_a_window_lost_during_the_capture_discards_the_image() -> None:
    r = crop_rig()
    r.capture.during = lambda: r.located.__setitem__(0, None)
    run(r)
    assert r.encoder.calls == []
    assert r.crops.counters()["crop_no_window"] == 1


def test_a_window_that_turns_private_during_the_capture_discards_the_image() -> None:
    r = crop_rig()
    r.capture.during = lambda: setattr(
        r.adapter, "result", _degraded("vim notes.md", private=True).result
    )
    run(r)
    assert len(r.capture.calls) == 1
    assert r.encoder.calls == []
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_private_window"] == 1


def test_an_extraction_that_fails_after_the_capture_discards_the_image() -> None:
    r = crop_rig()
    r.capture.during = lambda: setattr(r.adapter, "raises", RuntimeError("AX gone"))
    run(r)
    assert r.encoder.calls == []
    assert r.crops.counters()["crop_extract_error"] == 1


def test_the_window_is_checked_again_on_a_fresh_frame_after_the_capture() -> None:
    r = crop_rig()
    assert run(r) == 1
    assert len(r.locate_calls) == 2  # before and after the capture
    assert len(r.adapter.extracted) == 2
    # the last AX read is still the secure-field guard, on the closing reserve
    assert r.frames.readers[-1][0] is True


def test_after_the_capture_each_ax_use_gets_a_fresh_reader() -> None:
    """A reader's node budget and deadline are its own: an extraction that spends them must
    not make the window lookup after it answer "no window" (as before the capture)."""
    r = crop_rig()
    assert run(r) == 1
    extract_readers = [reader for stage, reader in r.adapter.readers if stage == "extract"]
    after_extract, after_locate = extract_readers[-1], r.locate_readers[-1]
    assert after_locate is not after_extract


def test_a_secure_field_after_the_capture_is_seen_before_any_extraction() -> None:
    """DESIGN 5's order holds after the capture too: the secure field first, then extract."""
    r = crop_rig()
    r.capture.during = lambda: setattr(r.secure_field, "on", True)
    run(r)
    assert r.encoder.calls == []
    assert len(r.adapter.extracted) == 1  # only the one before the capture
    assert r.crops.counters()["crop_secure_field"] == 1


# --- issue #44: crops.enabled = false on a reload is a one-way kill switch -------------------


def test_switched_off_crops_take_no_new_request() -> None:
    r = crop_rig()
    r.crops.switch_off()
    assert r.crops.enabled is False
    run(r)
    suppressed(r, "disabled")


def test_switched_off_crops_drop_a_queued_request() -> None:
    r = crop_rig()
    r.crops.request(request(requested_ms=r.clock.monotonic_ms()))
    r.crops.switch_off()
    assert r.crops.run_once() == 0
    suppressed(r, "disabled")


async def test_switched_off_crops_drop_held_crops_without_a_put() -> None:
    r = crop_rig()
    _queued(r, 2)
    r.crops.switch_off()
    store = FakeStore()
    pub = OrderedPublisher(store)
    assert await r.crops.flush(store, pub, text_pending=NO_TEXT) == 0
    assert store.objects == {}
    assert pub.sent == []
    assert r.crops.pending_visuals() == 0
    assert r.crops.counters()["crop_disabled"] == 2


def test_the_service_window_lookup_stops_once_crops_are_switched_off() -> None:
    """PR #52 review: ``build_live`` wires this as the service's ``window_of``, so a
    switched-off crop path costs the AX worker no window lookup."""
    r = crop_rig()
    assert r.crops.locate_while_enabled(object(), 4242) == 77  # type: ignore[arg-type]
    r.crops.switch_off()
    assert r.crops.locate_while_enabled(object(), 4242) is None  # type: ignore[arg-type]
    assert r.locate_calls == [4242]
