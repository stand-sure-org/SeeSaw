"""The labelled set: size, committed report, an accuracy floor, determinism and decide latency."""

from __future__ import annotations

import statistics
import time

from gate_fakes import event
from labelled_eval import REPORT, Scored, _summary, report, rows, score

from seesaw.gate.model import heuristic_model

LABEL_FLOOR = 0.85
"""Regression floor, not a target: the set is synthetic (see REPORT.md)."""

T0 = 1796290000000


def test_set_has_at_least_sixty_events_across_app_families() -> None:
    data = rows()
    assert len(data) >= 60
    assert len({r["name"] for r in data}) == len(data)
    assert len({r["family"] for r in data}) >= 5


def test_committed_report_is_current() -> None:
    assert REPORT.read_text() == report(score()), "run: uv run python tests/gate/labelled_eval.py"


def test_label_accuracy_floor() -> None:
    scored = score()
    hits = sum(s.label == s.row["label"] for s in scored)
    assert hits / len(scored) >= LABEL_FLOOR


def test_scoring_is_deterministic() -> None:
    assert report(score()) == report(score())


def test_decide_p95_within_five_ms() -> None:
    data = rows()
    pathological = ("e" * 4095 + " ") * 4  # 16 KiB of near-miss "error" prefixes
    events = [
        event(
            n,
            bundle_id=r["bundle_id"],
            app=r["app"],
            adapter=r["adapter"],
            title=r["title"],
            document=r["document"],
            url=r["url"],
            text=r["text"],
            text_source=r["text_source"],
        )
        for n, r in enumerate(data, start=1)
    ]
    for i in range(10):  # terminal path (regex) and generic path (regex, code density)
        text = pathological[:-2] + f"{i:02d}"
        events.append(event(1000 + i, text=text))
        events.append(
            event(
                2000 + i,
                text=text,
                bundle_id="com.apple.TextEdit",
                app="TextEdit",
                adapter="generic",
            )
        )
    model = heuristic_model()
    timings = []
    for rnd in range(5):
        for ev in events:
            started = time.perf_counter()
            model.decide(ev, T0 + rnd * 40_000)
            timings.append((time.perf_counter() - started) * 1000)
        model.tick(T0 + rnd * 40_000 + 6000)
    p95 = statistics.quantiles(timings, n=20)[-1]
    assert p95 <= 5.0, f"p95 decide {p95:.2f} ms"


def _scored(expected: str, got: str) -> Scored:
    row = {"label": "other", "disposition": expected, "actionable": False}
    return Scored(row=row, label="other", disposition=got, actionable=False)


def test_summary_counts_keep_drop_and_wrong_drops() -> None:
    scored = [
        _scored("aggregate", "drop"),  # wrong drop
        _scored("drop", "publish"),  # wrong keep: not gated (O8)
        _scored("drop", "aggregate"),  # another wrong keep
        _scored("aggregate", "publish"),  # keep either way
        _scored("drop", "drop"),
    ]
    cells = [c.strip() for c in _summary("x", scored).strip("|").split("|")]
    assert cells[0] == "x"
    assert cells[3] == "2/5 (40.0%)"  # keep/drop correct
    assert cells[4] == "1"  # wrong drops
