"""OpinionLog: daily files, no captured text, 30 days, one line per event when read."""

from __future__ import annotations

import json
import os
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from gate_fakes import (
    FakeClock,
    FakeCrops,
    FakePublisher,
    FakeScrubber,
    FakeStore,
    Journal,
    delivery,
    raw_event,
)
from test_second import FakeModel, eventually

from seesaw.contracts.models import SecondOpinion
from seesaw.gate.heuristic import HeuristicAnswerer
from seesaw.gate.model import DispositionModel, ModelConfig
from seesaw.gate.second import Asked, SecondOpinionAnswerer
from seesaw.gate.second_log import KEEP_DAYS, OpinionLog, read
from seesaw.gate.service import GateService

NOON = datetime(2026, 12, 17, 12, tzinfo=UTC)


class Now:
    def __init__(self, at: datetime = NOON) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def asked(raw_id: str = "A", label: str | None = "code", **kw: Any) -> Asked:
    opinion = None
    if label is not None:
        opinion = SecondOpinion(
            label=label,  # type: ignore[arg-type]
            confidence=0.7124,
            method="m@abc",
            scores={label: 0.7124, "other": 0.2876},
            decision_ms=7,
        )
    fields: dict[str, Any] = {
        "raw_id": raw_id,
        "bundle_id": "com.example.notes",
        "mode": "shadow",
        "rules": {"choice": "prose", "probabilities": {"prose": 0.6}, "confidence": 0.6},
        "opinion": opinion,
        "error": None if opinion else "JuliaError",
        "elapsed_ms": 7.44,
        "late": False,
    }
    return Asked(**{**fields, **kw})


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "SeeSaw" / "second-opinion"


# --- write -------------------------------------------------------------------------------


def test_a_line_holds_both_labels(directory: Path) -> None:
    OpinionLog(directory, now=Now()).write(asked())
    assert json.loads((directory / "2026-12-17.jsonl").read_text()) == {
        "raw_id": "A",
        "ts_ms": int(NOON.timestamp() * 1000),
        "bundle_id": "com.example.notes",
        "mode": "shadow",
        "rules_label": "prose",
        "rules_confidence": 0.6,
        "model_label": "code",
        "model_confidence": 0.7124,
        "probabilities": {"code": 0.7124, "other": 0.2876},
        "model": "m@abc",
        "ms": 7.4,
        "agree": False,
        "late": False,
        "error": None,
        "pid": None,
        "window_changed": None,
        "prev_label": None,
        "prev_ms": None,
    }


def test_a_line_holds_the_previous_label_of_the_same_process(directory: Path) -> None:
    line = asked(pid=4242, window_changed=False, prev_label="code", prev_ms=1500)
    OpinionLog(directory, now=Now()).write(line)
    written = json.loads((directory / "2026-12-17.jsonl").read_text())
    assert {k: written[k] for k in ("pid", "window_changed", "prev_label", "prev_ms")} == {
        "pid": 4242,
        "window_changed": False,
        "prev_label": "code",
        "prev_ms": 1500,
    }


def test_agreement_is_marked(directory: Path) -> None:
    OpinionLog(directory, now=Now()).write(asked(label="prose"))
    assert read(directory)[0]["agree"] is True


def test_a_failure_has_no_model_fields(directory: Path) -> None:
    OpinionLog(directory, now=Now()).write(asked(label=None, late=True))
    [line] = read(directory)
    absent = ("model_label", "model_confidence", "probabilities", "model", "agree")
    assert [line[k] for k in absent] == [None] * 5
    assert (line["error"], line["late"], line["ms"]) == ("JuliaError", True, 7.4)


def test_only_the_owner_can_read_it(directory: Path) -> None:
    old = os.umask(0)
    try:
        OpinionLog(directory, now=Now()).write(asked())
    finally:
        os.umask(old)
    assert mode_of(directory.parent) == 0o700
    assert mode_of(directory) == 0o700
    assert mode_of(directory / "2026-12-17.jsonl") == 0o600


def test_loose_permissions_are_tightened(directory: Path) -> None:
    directory.mkdir(parents=True)
    directory.chmod(0o755)
    file = directory / "2026-12-17.jsonl"
    file.touch()
    file.chmod(0o644)
    OpinionLog(directory, now=Now()).write(asked())
    assert (mode_of(directory), mode_of(file)) == (0o700, 0o600)


def test_a_symlink_is_not_followed(directory: Path, tmp_path: Path) -> None:
    directory.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.touch()
    (directory / "2026-12-17.jsonl").symlink_to(target)
    with pytest.raises(OSError, match="2026-12-17"):
        OpinionLog(directory, now=Now()).write(asked())
    assert target.read_bytes() == b""


def test_lines_append_and_each_utc_day_has_its_file(directory: Path) -> None:
    now = Now(datetime(2026, 12, 17, 23, 59, tzinfo=UTC))
    log = OpinionLog(directory, now=now)
    log.write(asked("A"))
    log.write(asked("B"))
    now.at += timedelta(minutes=2)
    log.write(asked("C"))
    lines = {p.name: len(p.read_text().splitlines()) for p in directory.iterdir()}
    assert lines == {"2026-12-17.jsonl": 2, "2026-12-18.jsonl": 1}


# --- prune -------------------------------------------------------------------------------


def daily(directory: Path, days_ago: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{(NOON - timedelta(days=days_ago)).date()}.jsonl"
    path.touch()
    return path


def test_prune_keeps_thirty_days_and_other_files(directory: Path) -> None:
    kept = [daily(directory, KEEP_DAYS), daily(directory, 0)]
    gone = [daily(directory, KEEP_DAYS + 1), daily(directory, 400)]
    for name in ("notes.txt", "2020-01-01.jsonl.bak", "x2020-01-01.jsonl", "2020-13-45.jsonl"):
        (directory / name).touch()
        kept.append(directory / name)
    assert KEEP_DAYS == 30
    assert OpinionLog(directory, now=Now()).prune() == 2
    assert all(p.exists() for p in kept)
    assert not any(p.exists() for p in gone)


def test_prune_without_a_directory_creates_nothing(directory: Path) -> None:
    assert OpinionLog(directory, now=Now()).prune() == 0
    assert not directory.parent.exists()


def test_a_gate_that_runs_for_weeks_prunes_each_day(directory: Path) -> None:
    now = Now()
    log = OpinionLog(directory, now=now)
    log.prune()
    log.write(asked("A"))
    now.at += timedelta(days=KEEP_DAYS)
    log.write(asked("B"))
    assert len(list(directory.iterdir())) == 2
    now.at += timedelta(days=1)
    log.write(asked("C"))
    assert [line["raw_id"] for line in read(directory)] == ["B", "C"]


def test_a_failed_prune_is_logged_and_does_not_keep_the_rest(
    directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (directory / "2020-01-01.jsonl").mkdir(parents=True)  # unlink fails on a directory
    gone = daily(directory, 100)
    with caplog.at_level("WARNING", logger="seesaw"):
        assert OpinionLog(directory, now=Now()).prune() == 1
    assert "could not be deleted" in caplog.text
    assert not gone.exists()


def test_a_failed_daily_prune_is_not_a_failed_write(
    directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (directory / "2020-01-01.jsonl").mkdir(parents=True)
    with caplog.at_level("WARNING", logger="seesaw"):
        OpinionLog(directory, now=Now()).write(asked("A"))  # does not raise
    assert "could not be deleted" in caplog.text
    assert (directory / "2026-12-17.jsonl").read_text().count("\n") == 1


def test_a_directory_that_cannot_be_listed_does_not_stop_the_gate(
    directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    directory.parent.mkdir(parents=True)
    directory.touch()  # a file, not a directory
    with caplog.at_level("WARNING", logger="seesaw"):
        assert OpinionLog(directory, now=Now()).prune() == 0
    assert "could not be deleted" in caplog.text


# --- read --------------------------------------------------------------------------------


def test_read_returns_one_line_per_event_preferring_an_answer(directory: Path) -> None:
    now = Now()
    log = OpinionLog(directory, now=now)
    log.write(asked("B", label=None))
    log.write(asked("B", label=None, error="Last"))
    log.write(asked("A", label="code"))
    now.at += timedelta(days=1)  # the gate restarted overnight and asked again
    log.write(asked("A", label="web_page"))
    log.write(asked("A", label=None))
    got = [(x["raw_id"], x["model_label"], x["error"]) for x in read(directory)]
    assert got == [("A", "web_page", None), ("B", None, "Last")]


def test_read_skips_what_does_not_parse(directory: Path) -> None:
    OpinionLog(directory, now=Now()).write(asked("A"))
    with (directory / "2026-12-17.jsonl").open("ab") as f:
        f.write(b'[1]\n{"raw_id": 5}\n\xff\n{"raw_id": "Z", "mod')
    assert [line["raw_id"] for line in read(directory)] == ["A"]


def test_read_takes_lines_written_before_the_previous_label(directory: Path) -> None:
    directory.mkdir(parents=True)
    older = {"raw_id": "A", "ts_ms": 1, "rules_label": "prose", "model_label": "code"}
    (directory / "2026-12-17.jsonl").write_text(json.dumps(older) + "\n")
    assert read(directory) == [older]


def test_read_without_a_directory_is_empty(directory: Path) -> None:
    assert read(directory) == []


# --- through the gate --------------------------------------------------------------------


async def test_a_failed_store_asks_twice_and_reads_once_without_captured_text(
    directory: Path,
) -> None:
    marks = ["TITLEMARK", "DOCMARK", "URLMARK", "TEXTMARK"]
    doc = raw_event(
        1, bundle_id="com.example.notes", app="Notes", adapter="base", title=f"Plan {marks[0]}",
        document=f"/Users/me/{marks[1]}.txt", url=f"https://example.com/{marks[2]}",
        text=f"some plain words about the plan for next week {marks[3]}",
    )  # fmt: skip
    model = FakeModel("code")
    second = SecondOpinionAnswerer(
        HeuristicAnswerer(),
        model,
        mode="shadow",
        below=1.0,  # a URL makes the rules sure: ask anyway
        log=OpinionLog(directory),
    )
    journal = Journal()
    clock = FakeClock(now=doc["ts_ms"])
    store = FakeStore(journal, fail_create=True)
    publisher = FakePublisher(journal)
    gate = GateService(
        model=DispositionModel(second, ModelConfig()),
        store=store,
        publisher=publisher,
        scrubber=FakeScrubber(),
        crops=FakeCrops(),
        clock=clock,
    )
    try:
        for attempt in (1, 2):
            await gate.handle(delivery(journal, doc, delivered=attempt))
            clock.now += ModelConfig().window_ms + 1
            await gate.tick()
            store.fail_create = False
        assert len(publisher.sent) == 1

        def written() -> bytes:
            return b"".join(p.read_bytes() for p in directory.glob("*.jsonl"))

        eventually(lambda: directory.exists() and written().count(b"\n") == 2)
    finally:
        second.close()
    assert [line["raw_id"] for line in read(directory)] == [doc["id"]]
    assert not [m for m in marks if m.encode() in written()]
    assert time.time() * 1000 - read(directory)[0]["ts_ms"] < 60_000  # the real clock
