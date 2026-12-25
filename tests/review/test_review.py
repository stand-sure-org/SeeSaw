"""``seesaw second-opinion``: list disagreements, mark them, summarise (julia-eval DESIGN 9.6)."""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from seesaw.cli import main
from seesaw.gate.app import SECOND_OPINION_DIR
from seesaw.nats.topology import TOPOLOGY
from seesaw.review import (
    MARKS,
    VERDICTS,
    MarkError,
    add_mark,
    clean,
    default_dir,
    disagreements,
    mcnemar_p,
    read_marks,
    render_review,
    summarize,
    wilson,
)

HOUR_MS = 3_600_000
NOW_MS = 1_796_300_000_000
FIXTURE = Path(__file__).resolve().parents[2] / "contracts/fixtures/typical/payload.json"


def line(raw_id: str = "01M8XKMD40R45VVG034GY7T26B", **kw: Any) -> dict[str, Any]:
    """A shadow-log line as ``second_log.read`` returns it; a disagreement by default."""
    out: dict[str, Any] = {
        "raw_id": raw_id,
        "ts_ms": NOW_MS - HOUR_MS,
        "bundle_id": "com.google.Chrome",
        "mode": "shadow",
        "rules_label": "prose",
        "rules_confidence": 0.62,
        "model_label": "web_page",
        "model_confidence": 0.71,
        "probabilities": {"web_page": 0.71, "prose": 0.29},
        "model": "ggml-org/Julia-1-GGUF@28ada03933a7",
        "ms": 9.4,
        "agree": False,
        "late": False,
        "error": None,
    }
    out.update(kw)
    return out


def payload(raw_id: str = "01M8XKMD40R45VVG034GY7T26B", **over: Any) -> bytes:
    doc = json.loads(FIXTURE.read_text())
    doc["id"] = raw_id
    doc["lineage"]["raw_id"] = raw_id
    for key, value in over.items():
        doc[key] = value
    return json.dumps(doc).encode()


class Payloads:
    def __init__(self, stored: dict[str, bytes] | None = None) -> None:
        self.stored = stored or {}
        self.asked: list[str] = []

    async def get(self, raw_id: str) -> bytes | None:
        self.asked.append(raw_id)
        return self.stored.get(raw_id)


def write_log(directory: Path, lines: list[dict[str, Any]], day: str = "2026-12-18") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{day}.jsonl").open("a") as f:
        for item in lines:
            f.write(json.dumps(item) + "\n")


# --- what counts as a disagreement ----------------------------------------------------------


def test_only_answered_lines_that_differ_are_disagreements() -> None:
    lines = [
        line("A"),
        line("B", agree=True, model_label="prose"),
        line("C", agree=None, model_label=None, error="TimeoutError"),
        line("D", agree=False, model_label=None),  # damaged: no label, nothing to review
    ]
    assert [x["raw_id"] for x in disagreements(lines)] == ["A"]


def test_the_log_directory_is_the_gates() -> None:
    assert default_dir() == Path.home() / "Library/Application Support/SeeSaw" / SECOND_OPINION_DIR


# --- marks ----------------------------------------------------------------------------------


def test_a_mark_is_stored_privately_and_read_back(tmp_path: Path) -> None:
    d = tmp_path / "second-opinion"
    got = add_mark(d, line("A"), "model", now_ms=NOW_MS)
    assert got.verdict == "model"
    assert read_marks(d)["A"] == got
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE((d / MARKS).stat().st_mode) == 0o600


def test_an_existing_directory_is_made_private(tmp_path: Path) -> None:
    d = tmp_path / "second-opinion"
    d.mkdir(mode=0o755)
    d.chmod(0o755)
    add_mark(d, line("A"), "rules", now_ms=NOW_MS)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700


def test_a_mark_holds_labels_never_text(tmp_path: Path) -> None:
    add_mark(tmp_path, line("A"), "both", now_ms=NOW_MS)
    stored = json.loads((tmp_path / MARKS).read_text())
    assert stored == {
        "raw_id": "A",
        "verdict": "both",
        "rules_label": "prose",
        "model_label": "web_page",
        "ts_ms": NOW_MS,
    }


def test_the_marks_file_is_not_a_daily_log_so_the_prune_keeps_it() -> None:
    from seesaw.gate.second_log import _FILE

    assert _FILE.fullmatch(MARKS) is None


def test_a_later_mark_replaces_an_earlier_one(tmp_path: Path) -> None:
    add_mark(tmp_path, line("A"), "rules", now_ms=NOW_MS)
    add_mark(tmp_path, line("A"), "neither", now_ms=NOW_MS + 1)
    assert read_marks(tmp_path)["A"].verdict == "neither"


@pytest.mark.parametrize("verdict", ["", "Rules", "right", "both "])
def test_an_unknown_verdict_is_refused_and_nothing_written(tmp_path: Path, verdict: str) -> None:
    with pytest.raises(MarkError):
        add_mark(tmp_path, line("A"), verdict, now_ms=NOW_MS)
    assert not (tmp_path / MARKS).exists()


def test_an_agreement_cannot_be_marked(tmp_path: Path) -> None:
    with pytest.raises(MarkError):
        add_mark(tmp_path, line("A", agree=True, model_label="prose"), "rules", now_ms=NOW_MS)


def test_damaged_mark_lines_are_skipped(tmp_path: Path) -> None:
    add_mark(tmp_path, line("A"), "rules", now_ms=NOW_MS)
    with (tmp_path / MARKS).open("a") as f:
        f.write('{"raw_id": "B", "verdict": "maybe"}\n[1]\n{"raw_id": 3}\nnot json\n')
        f.write('{"raw_id": "C", "verdict": "model"}\n')  # cut off: labels missing
        whole = {"rules_label": "prose", "model_label": "code", "ts_ms": 1}
        for bad in (
            {"raw_id": "D", "verdict": "maybe"},
            {"raw_id": 4, "verdict": "model"},
            {"raw_id": "E", "verdict": "model", "ts_ms": "1"},
            {"raw_id": "F", "verdict": "model", "model_label": None},
        ):
            f.write(json.dumps(whole | bad) + "\n")
    assert set(read_marks(tmp_path)) == {"A"}


def test_no_marks_file_is_no_marks(tmp_path: Path) -> None:
    assert read_marks(tmp_path / "missing") == {}


def test_a_symlinked_marks_file_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("")
    d = tmp_path / "second-opinion"
    d.mkdir(mode=0o700)
    (d / MARKS).symlink_to(target)
    with pytest.raises(OSError) as exc:  # noqa: PT011 - the errno is checked below
        add_mark(d, line("A"), "rules", now_ms=NOW_MS)
    assert exc.value.errno == errno.ELOOP
    assert target.read_text() == ""


# --- the text shown -------------------------------------------------------------------------


def test_clean_removes_control_characters_and_folds_whitespace() -> None:
    assert clean("a\x1b[31mred\x07\n\n  b\tc", 100) == "a?[31mred? b c"


def test_clean_cuts_long_text() -> None:
    assert clean("x" * 50, 10) == "x" * 9 + "…"
    assert clean("x" * 10, 10) == "x" * 10


# --- review ---------------------------------------------------------------------------------


async def test_review_shows_labels_text_and_how_to_mark() -> None:
    out = await render_review([line("A")], {}, Payloads({"A": payload("A")}), now_ms=NOW_MS)
    assert "rules prose 0.62" in out
    assert "model web_page 0.71" in out
    assert "Coroutines and Tasks - Python documentation" in out
    assert "https://docs.python.org/3/library/asyncio-task.html" in out
    assert "A coroutine is scheduled as a task" in out
    assert "seesaw second-opinion mark A rules|model|both|neither" in out


async def test_review_lists_the_oldest_first_and_skips_marked_ones() -> None:
    lines = [line("A"), line("B"), line("C")]
    from seesaw.review import Mark

    marks = {"B": Mark("B", "rules", "prose", "web_page", NOW_MS)}
    store = Payloads({k: payload(k) for k in "ABC"})
    out = await render_review(lines, marks, store, now_ms=NOW_MS)
    assert out.index("mark A ") < out.index("mark C ")
    assert "mark B " not in out
    everything = await render_review(lines, marks, store, now_ms=NOW_MS, show_marked=True)
    assert "B  marked rules" in everything


async def test_review_can_shuffle_so_a_session_is_not_one_burst() -> None:
    import random

    lines = [line(f"E{i}") for i in range(30)]
    store = Payloads({f"E{i}": payload(f"E{i}") for i in range(30)})
    plain = await render_review(lines, {}, store, now_ms=NOW_MS, limit=5)
    seeded = random.Random(7)  # noqa: S311 (an order, not a secret)
    mixed = await render_review(lines, {}, store, now_ms=NOW_MS, limit=5, rng=seeded)
    seeded = random.Random(7)  # noqa: S311
    again = await render_review(lines, {}, store, now_ms=NOW_MS, limit=5, rng=seeded)
    assert mixed == again
    assert mixed != plain
    assert mixed.count("seesaw second-opinion mark ") == 5
    assert "25 more with text" in mixed


async def test_review_stops_at_the_limit_and_says_how_many_are_left() -> None:
    lines = [line(f"E{i}") for i in range(5)]
    store = Payloads({f"E{i}": payload(f"E{i}") for i in range(5)})
    out = await render_review(lines, {}, store, now_ms=NOW_MS, limit=2)
    assert "mark E0 " in out
    assert "mark E1 " in out
    assert "mark E2 " not in out
    assert "3 more with text" in out


async def test_an_expired_payload_is_not_asked_for_and_not_offered() -> None:
    old = line("A", ts_ms=NOW_MS - int(TOPOLOGY.payloads.ttl_s * 1000) - 1)
    store = Payloads({"A": payload("A")})
    out = await render_review([old], {}, store, now_ms=NOW_MS)
    assert store.asked == []
    assert "mark A" not in out
    assert "1 without text: past the payload TTL" in out


async def test_a_missing_payload_inside_the_ttl_is_named_and_not_offered() -> None:
    out = await render_review([line("A")], {}, Payloads(), now_ms=NOW_MS)
    assert "mark A" not in out
    assert "1 without text: not stored under its own id" in out
    assert "aggregated" in out


async def test_an_unreadable_payload_is_counted_not_shown() -> None:
    out = await render_review([line("A")], {}, Payloads({"A": b"{not json"}), now_ms=NOW_MS)
    assert "mark A" not in out
    assert "1 without text: unreadable payload" in out


async def test_a_folded_event_says_how_many_it_stands_for() -> None:
    gate = {"decision": "publish", "aggregate_count": 4, "decision_ms": 2}
    store = Payloads({"A": payload("A", gate=gate)})
    out = await render_review([line("A")], {}, store, now_ms=NOW_MS)
    assert "stands for 4 events" in out


async def test_a_payload_without_content_still_shows_its_window() -> None:
    out = await render_review(
        [line("A")], {}, Payloads({"A": payload("A", content=None)}), now_ms=NOW_MS
    )
    assert "Coroutines and Tasks" in out
    assert "(no text)" in out


async def test_no_disagreements_says_so() -> None:
    out = await render_review([line("A", agree=True)], {}, Payloads(), now_ms=NOW_MS)
    assert out.strip() == "No disagreements to review."


async def test_captured_control_characters_never_reach_the_terminal() -> None:
    doc = json.loads(payload("A"))
    doc["content"]["text"] = "ok\x1b]52;c;ZXZpbA==\x07done"
    doc["window"]["title"] = "t\x1b[2J"
    out = await render_review(
        [line("A")], {}, Payloads({"A": json.dumps(doc).encode()}), now_ms=NOW_MS
    )
    assert "\x1b" not in out
    assert "\x07" not in out


# --- summary --------------------------------------------------------------------------------


def test_mcnemar_exact_two_sided() -> None:
    assert mcnemar_p(0, 0) == 1.0
    assert mcnemar_p(5, 5) == 1.0
    assert mcnemar_p(0, 6) == pytest.approx(2 / 64)
    assert mcnemar_p(1, 9) == pytest.approx(2 * 11 / 1024)
    assert mcnemar_p(9, 1) == mcnemar_p(1, 9)


def test_summary_counts_latency_and_pairs() -> None:
    lines = [
        line("A", ms=4.0),
        line("B", ms=8.0, agree=True, model_label="prose"),
        line("C", ms=12.0),
        line("D", ms=100.0, agree=True, model_label="prose", late=True),
        line("E", agree=None, model_label=None, model_confidence=None, error="TimeoutError"),
    ]
    out = summarize(lines, {})
    assert "5 events asked, 4 answered, 1 failed, 1 late" in out
    assert "agree 2 of 4 (50%)" in out
    assert "p50 8.0 ms, p95 100.0 ms, max 100.0 ms (Julia 1 measured 8.8 ms p50)" in out
    assert "prose -> web_page  2" in out
    assert "2 disagreements, 0 marked, 2 left" in out


def test_summary_tests_rules_against_model_and_reports_both_useful_apart() -> None:
    from seesaw.review import Mark

    marks = {f"M{i}": Mark(f"M{i}", "model", "prose", "web_page", NOW_MS) for i in range(9)} | {
        "R": Mark("R", "rules", "prose", "web_page", NOW_MS),
        "B1": Mark("B1", "both", "prose", "code", NOW_MS),
        "B2": Mark("B2", "both", "prose", "code", NOW_MS),
        "N": Mark("N", "neither", "prose", "code", NOW_MS),
    }
    out = summarize([], marks)
    assert "rules right 1, model right 9, both useful 2, neither 1" in out
    assert f"McNemar (exact): p = {2 * 11 / 1024:.3f}" in out
    assert "too few" not in out


def test_wilson_interval_matches_the_textbook() -> None:
    lo, hi = wilson(9, 15)
    assert (round(lo, 3), round(hi, 3)) == (0.357, 0.802)
    assert wilson(0, 0) == (0.0, 1.0)


def test_summary_gives_the_case_for_on_with_its_interval() -> None:
    # Model right + both useful, over all marks: how often the second label earns its place.
    from seesaw.review import Mark

    verdicts = ["model"] * 3 + ["both"] * 6 + ["rules"] * 5 + ["neither"]
    marks = {f"K{i}": Mark(f"K{i}", v, "prose", "code", NOW_MS) for i, v in enumerate(verdicts)}
    out = summarize([], marks)
    assert "second label useful (model right or both useful): 9 of 15 (60%), 95% CI 36-80%" in out


def test_summary_counts_marks_by_app_so_one_app_cannot_hide() -> None:
    from seesaw.review import Mark

    snagit = "com.TechSmith.Snagit"
    lines = [line("S1", bundle_id=snagit), line("S2", bundle_id=snagit)]
    lines.append(line("T1", bundle_id="abnerworks.Typora"))
    marks = {
        "S1": Mark("S1", "rules", "prose", "other", NOW_MS),
        "S2": Mark("S2", "rules", "prose", "other", NOW_MS),
        "T1": Mark("T1", "both", "prose", "code", NOW_MS),
        "GONE": Mark("GONE", "model", "prose", "code", NOW_MS),
    }
    out = summarize(lines, marks)
    assert "marks by app:" in out
    assert "  com.TechSmith.Snagit 2: rules 2" in out
    assert "  abnerworks.Typora 1: both 1" in out
    assert "  (not in the log) 1: model 1" in out
    assert out.index("com.TechSmith.Snagit") < out.index("abnerworks.Typora")


def test_summary_counts_answers_inside_the_on_deadline() -> None:
    from seesaw.gate.second import DEADLINE_S

    at = round(DEADLINE_S * 1000)
    ms = [12.0, float(at), at + 1.0, at * 10.0]
    out = summarize([line(k, ms=m) for k, m in zip("ABCD", ms, strict=True)], {})
    assert f"inside the default on deadline ({at} ms): 2 of 4 answered (50%)" in out


def test_summary_with_few_marks_says_it_is_too_early() -> None:
    from seesaw.review import Mark

    marks = {"R": Mark("R", "rules", "prose", "code", NOW_MS)}
    assert "too few to decide" in summarize([], marks)


def test_summary_of_an_empty_log() -> None:
    out = summarize([], {})
    assert "0 events asked" in out
    assert "no answers yet" in out


def test_marks_outlive_the_log_in_the_summary() -> None:
    from seesaw.review import Mark

    marks = {"OLD": Mark("OLD", "model", "prose", "code", NOW_MS)}
    assert "model right 1" in summarize([line("A")], marks)
    assert "1 disagreements, 0 marked, 1 left" in summarize([line("A")], marks)


def test_summary_counts_the_previous_label_by_window() -> None:
    from seesaw.review import Mark

    lines = [
        line("A", prev_label="prose", window_changed=False),  # = rules
        line("B", prev_label="web_page", window_changed=False),  # = model
        line("C", prev_label="code", window_changed=True),  # neither
        line("D", prev_label=None, window_changed=True),  # first of its process
        line("E"),  # written before the previous label was logged
    ]
    marks = {
        "A": Mark("A", "rules", "prose", "web_page", NOW_MS),  # previous right
        "B": Mark("B", "rules", "prose", "web_page", NOW_MS),  # previous wrong
        "C": Mark("C", "both", "prose", "web_page", NOW_MS),  # no single right label
    }
    out = summarize(lines, marks)
    assert "previous label (same app process): 3 of 5 events, 1 first, 1 not logged" in out
    assert "  same window 2: previous = rules 1, = model 1" in out
    assert "  window changed 1: previous = rules 0, = model 0" in out
    assert "  marked 2: previous right 1, rules right 2, model right 0" in out


def test_summary_without_previous_labels_says_so() -> None:
    assert "previous label: not logged yet" in summarize([line("A")], {})


# --- the command line -----------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "Library/Application Support/SeeSaw" / SECOND_OPINION_DIR


def test_cli_mark_then_summary(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_log(home, [line("A"), line("B", agree=True, model_label="prose")])
    assert main(["second-opinion", "mark", "A", "model"]) == 0
    assert "marked A model" in capsys.readouterr().out
    assert read_marks(home)["A"].verdict == "model"
    assert main(["second-opinion", "summary"]) == 0
    assert "model right 1" in capsys.readouterr().out


@pytest.mark.parametrize("raw_id", ["NOPE", "B"])
def test_cli_mark_refuses_an_id_that_is_not_a_disagreement(
    home: Path, capsys: pytest.CaptureFixture[str], raw_id: str
) -> None:
    write_log(home, [line("A"), line("B", agree=True, model_label="prose")])
    assert main(["second-opinion", "mark", raw_id, "rules"]) == 2
    assert "not a disagreement in the log" in capsys.readouterr().err
    assert not (home / MARKS).exists()


def test_cli_mark_offers_only_the_four_verdicts(home: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["second-opinion", "mark", "A", "maybe"])
    assert exc.value.code == 2
    assert VERDICTS == ("rules", "model", "both", "neither")


def test_cli_review_reads_payloads_as_the_consumer(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import seesaw.review.kv as kv
    from seesaw.nats.accounts import CONSUMER

    write_log(home, [line("A", ts_ms=0)])  # old: no payload asked for
    seen: dict[str, Any] = {}

    class Opened:
        async def __aenter__(self) -> Payloads:
            return Payloads()

        async def __aexit__(self, *exc: object) -> None:
            return None

    def opener(url: str, user: Any, password: str) -> Opened:
        seen.update(url=url, user=user, password=password)
        return Opened()

    import seesaw.cli as cli

    monkeypatch.setattr(kv, "open_payloads", opener)
    monkeypatch.setattr(cli, "_fnox_secret", lambda *a: pytest.fail("env comes first"))
    monkeypatch.setenv(CONSUMER.auth_env, "pw-from-env")
    monkeypatch.setenv("SEESAW_NATS_URL", "nats://127.0.0.1:4999")
    assert main(["second-opinion", "review"]) == 0
    assert seen == {"url": "nats://127.0.0.1:4999", "user": CONSUMER, "password": "pw-from-env"}
    assert "past the payload TTL" in capsys.readouterr().out


def test_cli_review_without_a_password_exits_3(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import seesaw.cli as cli
    from seesaw.fnox import PasswordUnavailable
    from seesaw.nats.accounts import CONSUMER

    write_log(home, [line("A")])
    monkeypatch.delenv(CONSUMER.auth_env, raising=False)

    def no_fnox(name: str, fnox_path: str | None) -> str:
        assert name == CONSUMER.auth_env
        raise PasswordUnavailable("FileNotFoundError")

    monkeypatch.setattr(cli, "_fnox_secret", no_fnox)
    assert main(["second-opinion", "review"]) == 3
    assert "password unavailable (FileNotFoundError)" in capsys.readouterr().err


def test_cli_review_with_nothing_to_review_needs_no_password(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import seesaw.cli as cli
    from seesaw.nats.accounts import CONSUMER

    monkeypatch.delenv(CONSUMER.auth_env, raising=False)
    monkeypatch.setattr(cli, "_fnox_secret", lambda *a: pytest.fail("asked for a password"))
    assert main(["second-opinion", "review"]) == 0
    assert "No disagreements to review." in capsys.readouterr().out


def test_cli_review_when_nats_fails_names_only_the_error_type(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import seesaw.review.kv as kv
    from seesaw.nats.accounts import CONSUMER

    write_log(home, [line("A")])

    def broken(url: str, user: Any, password: str) -> Any:
        raise ConnectionRefusedError("secret detail")

    monkeypatch.setattr(kv, "open_payloads", broken)
    monkeypatch.setenv(CONSUMER.auth_env, "pw")
    assert main(["second-opinion", "review"]) == 1
    err = capsys.readouterr().err
    assert "cannot read payloads (ConnectionRefusedError)" in err
    assert "secret detail" not in err


def test_cli_review_refuses_a_remote_url(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_log(home, [line("A")])
    assert main(["second-opinion", "review", "--url", "nats://example.com:4222"]) == 2


def test_the_cli_never_touches_the_real_support_dir(home: Path) -> None:
    assert str(home).startswith(os.environ["HOME"])


def test_cli_review_all_shows_marked_ones(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import time

    import seesaw.review.kv as kv
    from seesaw.nats.accounts import CONSUMER

    write_log(home, [line("A", ts_ms=int(time.time() * 1000))])
    add_mark(home, line("A"), "both", now_ms=NOW_MS)

    class Opened:
        async def __aenter__(self) -> Payloads:
            return Payloads({"A": payload("A")})

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(kv, "open_payloads", lambda *a: Opened())
    monkeypatch.setenv(CONSUMER.auth_env, "pw")
    assert main(["second-opinion", "review"]) == 0
    assert "No disagreements to review." in capsys.readouterr().out
    assert main(["second-opinion", "review", "--all", "--limit", "5"]) == 0
    assert "A  marked both" in capsys.readouterr().out


@pytest.mark.parametrize("limit", ["0", "-1", "x"])
def test_cli_review_limit_must_be_positive(home: Path, limit: str) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["second-opinion", "review", "--limit", limit])
    assert exc.value.code == 2
