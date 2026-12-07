"""K1 "nothing leaks" properties (AC5.1, AC5.2, AC5.4, AC5.5, NFR-S4).

Planted secrets in any captured field never reach the published bytes or the logs, and a
frame with any guard up (secure input or secure field, before or during extraction;
private window; denylisted app) publishes nothing at all.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from capture_fakes import KEYCHAIN, TERMINAL, FakeAdapter, FakePublisher, extraction, rig
from hypothesis import HealthCheck, event, example, given, settings
from hypothesis import strategies as st
from planted import PLANTERS, secret_part, seeded

from seesaw.contracts.models import RawEvent
from seesaw.privacy.scrubber import GitleaksScrubber

SCRUBBER = GitleaksScrubber()
FIELDS = ("title", "document", "url", "text")
filler = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)), max_size=40
)  # no surrogates here: those are covered by their own drop test


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Decoded values, not repr(): repr escapes newlines, which would hide a multi-line secret.
        fields = getattr(record, "fields", {}) or {}
        self.lines.append(record.getMessage())
        self.lines.extend(str(v) for v in fields.values())


@contextmanager
def captured_logs() -> Iterator[_Records]:
    handler = _Records()
    root = logging.getLogger("seesaw")
    old = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(old)


def run(r: object, app: object = TERMINAL) -> list[tuple[str, bytes, str]]:
    service = r.service  # type: ignore[attr-defined]
    service.on_launch(app)
    service.signal(app.pid, "AXValueChanged")  # type: ignore[attr-defined]
    r.clock.advance(1000)  # type: ignore[attr-defined]
    service.step()
    pub = FakePublisher()
    asyncio.run(service.flush(pub))
    return pub.sent


def strings(doc: object) -> Iterator[str]:
    """Every decoded string in a JSON document. The wire bytes escape newlines, so a
    multi-line secret (a private-key block) can only be searched for in decoded values."""
    if isinstance(doc, str):
        yield doc
    elif isinstance(doc, dict):
        for k, v in doc.items():
            yield k
            yield from strings(v)
    elif isinstance(doc, list):
        for v in doc:
            yield from strings(v)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@example(kind="private-key", seed=0, field="text", before="", after="")
@example(kind="private-key", seed=1, field="document", before="a", after="b")
@given(
    kind=st.sampled_from(sorted(PLANTERS)),
    seed=st.integers(0, 2**32 - 1),
    field=st.sampled_from(FIELDS),
    before=filler,
    after=filler,
)
def test_planted_secret_never_published_or_logged(
    kind: str, seed: int, field: str, before: str, after: str
) -> None:
    planted = PLANTERS[kind](seeded(seed))
    secret = secret_part(kind, planted)
    sep = "/" if field == "url" else " "
    value = f"{before}{sep}{planted}{sep}{after}"
    if field == "url":
        value = f"https://example.test/{value}"
    r = rig(adapter=FakeAdapter(result=extraction(**{field: value})), scrubber=SCRUBBER)
    with captured_logs() as logs:
        sent = run(r)
    for _, data, _ in sent:
        RawEvent.model_validate_json(data)
        assert not any(secret in value for value in strings(json.loads(data)))
    assert not any(secret in line for line in logs.lines)
    # Either it was published (scrubbed) or dropped as a whole; nothing else.
    counters = r.service.counters()
    event("published" if sent else "dropped whole")
    assert len(sent) + counters["scrub_error"] + counters["invalid_event"] == 1


GUARDS = (
    "secure_input_before",
    "secure_input_during",
    "secure_field_before",
    "secure_field_during",
    "private_window",
    "denylisted",
)


@settings(max_examples=100, deadline=None)
@given(
    guards=st.sets(st.sampled_from(GUARDS), min_size=1),
    field=st.sampled_from(FIELDS),
    seed=st.integers(0, 2**32 - 1),
)
def test_any_guard_up_publishes_nothing(guards: set[str], field: str, seed: int) -> None:
    planted = PLANTERS["github-pat"](seeded(seed))
    adapter = FakeAdapter(result=extraction(private="private_window" in guards, **{field: planted}))
    r = rig(adapter=adapter, scrubber=SCRUBBER)
    r.secure_input.on = "secure_input_before" in guards
    r.secure_field.on = "secure_field_before" in guards

    def flip() -> None:
        if "secure_input_during" in guards:
            r.secure_input.on = True
        if "secure_field_during" in guards:
            r.secure_field.on = True

    adapter.during_extract = flip
    with captured_logs() as logs:
        sent = run(r, KEYCHAIN if "denylisted" in guards else TERMINAL)
    assert sent == []
    assert not any(planted in line for line in logs.lines)
    if "denylisted" in guards or "secure_input_before" in guards:
        assert r.reader.calls == []
