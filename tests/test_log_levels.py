"""Which events log at which level (owner decision 2026-12-10).

Events that fire once per frame or once per event log at DEBUG: their volume is counted by
the heartbeat counters (and later a Prometheus consumer), not by log lines. Lifecycle,
health, error and warning events keep their levels.
"""

from __future__ import annotations

import logging

import pytest

from seesaw.capture import app as capture_app
from seesaw.capture import axreader, crops, guards, observer
from seesaw.capture import service as capture_service
from seesaw.capture.adapters import browser
from seesaw.gate import app as gate_app
from seesaw.gate import service as gate_service
from seesaw.log import LogEvent

PER_FRAME_OR_EVENT = [
    capture_service.DROPPED,  # capture_dropped: every dropped frame
    capture_service.NO_ANSWER,  # capture_no_answer: every frame AX did not answer
    capture_service.PUBLISH_DEFERRED,  # every kept raw event, on every retry
    axreader.EXHAUSTED,  # capture_ax_exhausted: every frame whose walk hit a limit
    crops.CROP_QUEUED,  # every crop
    crops.CROP_PUBLISH_DEFERRED,  # every kept crop, on every retry
    gate_service.DROPPED,  # gate_dropped: every dropped raw event
    gate_service.PUBLISHED,  # gate_published: every memo
]

KEEP_INFO = [
    capture_app.STARTED,
    capture_app.STOPPED,
    capture_app.RECONNECTED,
    gate_app.STARTED,
    gate_app.STOPPED,
    gate_app.RECONNECTED,
    guards.SECURE_INPUT_ON,  # a state change, not a frame
    guards.SECURE_INPUT_OFF,
    capture_service.QUARANTINE_LIFTED,  # once per pid
    browser.WAKE,  # once per pid (``_prepared``)
    observer.RETRY,  # bounded backoff per attach
]


@pytest.mark.parametrize("event", PER_FRAME_OR_EVENT, ids=lambda e: e.name)
def test_per_frame_and_per_event_logs_are_debug(event: LogEvent) -> None:
    assert event.level == logging.DEBUG


@pytest.mark.parametrize("event", KEEP_INFO, ids=lambda e: e.name)
def test_lifecycle_and_state_changes_stay_info(event: LogEvent) -> None:
    assert event.level == logging.INFO


@pytest.mark.parametrize(
    "event",
    [
        capture_app.FAILED,
        capture_app.DISCONNECTED,
        capture_service.PUBLISH_FAILED,
        capture_service.QUARANTINED,
        gate_service.RETRY,
        gate_service.GAVE_UP,
    ],
    ids=lambda e: e.name,
)
def test_warnings_and_errors_keep_their_levels(event: LogEvent) -> None:
    assert event.level >= logging.WARNING
