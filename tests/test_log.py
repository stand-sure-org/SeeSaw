"""Structured logging: events are declared once (id, name, level, template), like
.NET LoggerMessage, and every record carries event_id/event plus the fields."""

import json
import logging

import pytest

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
    with pytest.raises(KeyError, match="x"):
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
