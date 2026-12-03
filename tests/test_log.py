"""Structured logging: events are declared once (id, name, level, template), like
.NET LoggerMessage, and every record carries event_id/event plus the fields."""

import dataclasses
import json
import logging

import pytest
from hypothesis import given
from hypothesis import strategies as st

from seesaw import log


@pytest.fixture
def registry():
    return log.EventRegistry()


def _capture(caplog, logger_name="seesaw.test"):
    caplog.set_level(logging.DEBUG, logger=logger_name)
    return logging.getLogger(logger_name)


def test_event_logs_formatted_message_and_structured_fields(registry, caplog):
    raw_received = registry.define(
        1001, "raw_received", logging.INFO, "raw event {raw_id} received"
    )
    logger = _capture(caplog)

    raw_received(logger, raw_id="01JABC")

    (record,) = caplog.records
    assert record.getMessage() == "raw event 01JABC received"
    assert record.levelno == logging.INFO
    assert record.event_id == 1001
    assert record.event == "raw_received"
    assert record.fields == {"raw_id": "01JABC"}


def test_disabled_level_skips_formatting(registry, caplog):
    noisy = registry.define(1002, "noisy", logging.DEBUG, "value {v}")
    logger = _capture(caplog)
    logger.setLevel(logging.INFO)

    noisy(logger, v=1)

    assert caplog.records == []


def test_duplicate_event_id_is_rejected(registry):
    registry.define(2001, "a", logging.INFO, "a")
    with pytest.raises(ValueError, match="2001"):
        registry.define(2001, "b", logging.INFO, "b")


def test_duplicate_event_name_is_rejected(registry):
    registry.define(2002, "same", logging.INFO, "a")
    with pytest.raises(ValueError, match="same"):
        registry.define(2003, "same", logging.INFO, "b")


def test_missing_template_field_raises_at_call(registry, caplog):
    ev = registry.define(3001, "needs_x", logging.INFO, "x={x}")
    logger = _capture(caplog)
    with pytest.raises(TypeError, match="x"):
        ev(logger)


def test_missing_field_rejected_even_when_level_disabled(registry, caplog):
    # A wrong call site must fail in tests at INFO, not first in production at DEBUG.
    ev = registry.define(3003, "debug_needs_crop", logging.DEBUG, "crop {crop_id}")
    logger = _capture(caplog)
    logger.setLevel(logging.INFO)
    with pytest.raises(TypeError, match="crop_id"):
        ev(logger)


def test_unexpected_field_is_rejected(registry, caplog):
    ev = registry.define(3002, "only_x", logging.INFO, "x={x}")
    logger = _capture(caplog)
    with pytest.raises(TypeError, match="y"):
        ev(logger, x=1, y=2)


def test_json_formatter_emits_one_line_with_event_fields(registry, caplog):
    ev = registry.define(4001, "memo_published", logging.INFO, "memo {memo_id} published")
    logger = _capture(caplog)
    ev(logger, memo_id="01JXYZ")
    (record,) = caplog.records

    line = log.JsonFormatter().format(record)

    assert "\n" not in line
    doc = json.loads(line)
    assert doc["event_id"] == 4001
    assert doc["event"] == "memo_published"
    assert doc["level"] == "INFO"
    assert doc["logger"] == "seesaw.test"
    assert doc["message"] == "memo 01JXYZ published"
    assert doc["memo_id"] == "01JXYZ"
    assert isinstance(doc["ts_ms"], int)


def test_json_formatter_handles_plain_records():
    record = logging.LogRecord("seesaw.x", logging.WARNING, __file__, 1, "plain %s", ("msg",), None)
    doc = json.loads(log.JsonFormatter().format(record))
    assert doc["message"] == "plain msg"
    assert "event_id" not in doc


def test_template_cannot_shadow_reserved_keys(registry):
    with pytest.raises(ValueError, match="message"):
        registry.define(5001, "bad", logging.INFO, "{message}")


@pytest.mark.parametrize("template", ["{}", "{0}", "{x.attr}", "{x[0]}"])
def test_define_rejects_templates_that_cannot_be_called(registry, template):
    with pytest.raises(ValueError, match="template"):
        registry.define(5002, "uncallable", logging.INFO, template)


# NFR-S4 / AC5.5: logs carry metadata only, never captured text. The event helper is
# the only path into logs, so it admits short scalars and nothing else.


@dataclasses.dataclass
class _RawEvent:
    title: str
    text: str


@pytest.mark.parametrize(
    "value",
    [_RawEvent("Inbox", "secret body"), {"text": "x"}, ["x"], b"bytes", object()],
    ids=["dataclass", "dict", "list", "bytes", "object"],
)
def test_nfr_s4_non_scalar_field_value_rejected(registry, caplog, value):
    ev = registry.define(6001, "raw_received_s4", logging.INFO, "raw {raw_id}")
    logger = _capture(caplog)
    with pytest.raises(TypeError, match="raw_id"):
        ev(logger, raw_id=value)
    assert caplog.records == []


def test_nfr_s4_long_string_field_rejected(registry, caplog):
    ev = registry.define(6002, "title_s4", logging.INFO, "app {bundle_id}")
    logger = _capture(caplog)
    with pytest.raises(TypeError, match="bundle_id"):
        ev(logger, bundle_id="x" * (log.MAX_FIELD_STR + 1))
    assert caplog.records == []


def test_nfr_s4_value_check_runs_even_when_level_disabled(registry, caplog):
    ev = registry.define(6003, "debug_s4", logging.DEBUG, "v {v}")
    logger = _capture(caplog)
    logger.setLevel(logging.INFO)
    with pytest.raises(TypeError, match="v"):
        ev(logger, v=_RawEvent("t", "body"))


_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=log.MAX_FIELD_STR),
)


@given(value=_scalars)
def test_nfr_s4_bounded_scalars_round_trip_through_json(value):
    registry = log.EventRegistry()
    ev = registry.define(6004, "scalar_s4", logging.INFO, "v={v}")
    logger = logging.getLogger("seesaw.test.s4")
    logger.setLevel(logging.DEBUG)
    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Keep()
    logger.addHandler(handler)
    try:
        ev(logger, v=value)
    finally:
        logger.removeHandler(handler)

    (record,) = records
    doc = json.loads(log.JsonFormatter().format(record))
    assert doc["v"] == value


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nfr_s4_non_finite_float_rejected(registry, caplog, value):
    # json.dumps would write bare NaN/Infinity tokens: not valid JSON for log consumers.
    ev = registry.define(6005, "ratio_s4", logging.INFO, "ratio {ratio}")
    logger = _capture(caplog)
    with pytest.raises(TypeError, match="ratio"):
        ev(logger, ratio=value)
    assert caplog.records == []
