"""SecondOpinionAnswerer: rules first, a model's label on the side (julia-eval DESIGN 9)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import pytest
from gate_fakes import event

from seesaw.gate.heuristic import HeuristicAnswerer
from seesaw.gate.julia import CallStats, JuliaError
from seesaw.gate.questions import LABELS, QUESTIONS, Answer, GateState, Question
from seesaw.gate.second import PREV_MAX, QUEUE_MAX, Asked, SecondOpinionAnswerer

WAIT_S = 5.0
"""Generous: only a broken worker ever waits this long."""


def unsure(n: int = 1) -> GateState:
    """Plain words in an unknown app: the rules say ``prose`` at 0.6."""
    ev = event(
        n, bundle_id="com.example.notes", app="Notes", adapter="base", title="Plan", document=None,
        url=None, text="some plain words about the plan for next week",
    )  # fmt: skip
    return GateState(ev, duplicate=False, window_changed=True, text_changed=True)


def sure() -> GateState:
    ev = event(
        1, bundle_id="com.mitchellh.ghostty", app="Ghostty", adapter="terminal", title="zsh",
        document=None, url=None, text="Traceback (most recent call last): boom",
    )  # fmt: skip
    return GateState(ev, duplicate=False, window_changed=True, text_changed=True)


class FakeModel:
    """Answers ``label``; with ``hold``, not before ``release`` is set."""

    method = "fake"

    def __init__(self, label: str = "code", *, hold: bool = False) -> None:
        self.label = label
        self.error: Exception | None = None
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.started = threading.Event()
        self.asked: list[tuple[GateState, Mapping[str, Question]]] = []
        self.last_call: CallStats | None = None

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        self.asked.append((state, questions))
        self.started.set()
        self.release.wait(WAIT_S)
        if self.error is not None:
            raise self.error
        self.last_call = CallStats(elapsed_ms=7.4, input_tokens=100, model="repo/model@abc")
        rest = 0.3 / (len(LABELS) - 1)
        probs = {o: 0.7 if o == self.label else rest for o in LABELS}
        return {"label": {"choice": self.label, "probabilities": probs, "confidence": 0.7}}


Make = Callable[..., SecondOpinionAnswerer]


@pytest.fixture
def make() -> Iterator[Make]:
    made: list[tuple[SecondOpinionAnswerer, FakeModel]] = []

    def build(model: FakeModel, **kw: Any) -> SecondOpinionAnswerer:
        answerer = SecondOpinionAnswerer(HeuristicAnswerer(), model, **kw)
        made.append((answerer, model))
        return answerer

    yield build
    for answerer, model in made:
        model.release.set()
        answerer.close()


def eventually(check: Callable[[], bool]) -> None:
    end = time.monotonic() + WAIT_S
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.002)


def counts(answerer: SecondOpinionAnswerer) -> dict[str, int]:
    prefix = "second_opinion_"
    return {k.removeprefix(prefix): v for k, v in answerer.counters().items() if v}


# --- trigger -----------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_the_rules_answer_is_returned_unchanged(make: Make, mode: str) -> None:
    second = make(FakeModel("code"), mode=mode, deadline_s=WAIT_S)
    assert second.answer(unsure(), QUESTIONS) == HeuristicAnswerer().answer(unsure(), QUESTIONS)
    assert second.method == "heuristic-v1"


def test_only_the_label_is_asked(make: Make) -> None:
    model = FakeModel()
    second = make(model, mode="on", deadline_s=WAIT_S)
    state = unsure()
    second.answer(state, QUESTIONS)
    assert model.asked == [(state, {"label": QUESTIONS["label"]})]


def test_a_confident_label_is_not_asked(make: Make) -> None:
    model = FakeModel()
    second = make(model, mode="on", deadline_s=WAIT_S)
    second.answer(sure(), QUESTIONS)
    assert (model.asked, second.last_opinion, counts(second)) == ([], None, {})


@pytest.mark.parametrize(("below", "asked"), [(0.6, 0), (0.61, 1)])
def test_the_threshold_is_exclusive(make: Make, below: float, asked: int) -> None:
    model = FakeModel()
    second = make(model, mode="on", below=below, deadline_s=WAIT_S)
    second.answer(unsure(), QUESTIONS)
    assert len(model.asked) == asked


def test_an_event_the_rules_drop_is_not_asked(make: Make) -> None:
    """It gets no memo, so a second label has nowhere to go."""
    model = FakeModel()
    second = make(model, mode="on", deadline_s=WAIT_S)
    state = unsure()
    repeat = GateState(state.event, duplicate=True, window_changed=False, text_changed=False)
    answers = second.answer(repeat, QUESTIONS)
    assert answers["disposition"]["choice"] == "drop"
    assert answers["label"]["confidence"] < 0.7  # only the drop kept it from being asked
    assert model.asked == []


# --- shadow ------------------------------------------------------------------------------


def test_shadow_returns_before_the_model_does(make: Make) -> None:
    model = FakeModel("code", hold=True)
    second = make(model, mode="shadow")
    second.answer(unsure(), QUESTIONS)  # would wait for WAIT_S if it waited at all
    assert not model.release.is_set()
    assert second.last_opinion is None
    assert counts(second) == {"asked": 1}
    model.release.set()
    eventually(lambda: counts(second) == {"asked": 1, "differed": 1})
    assert second.last_opinion is None  # shadow never hands the opinion to the gate


def test_an_agreeing_label_does_not_count_as_differed(make: Make) -> None:
    second = make(FakeModel("prose"), mode="on", deadline_s=WAIT_S)
    second.answer(unsure(), QUESTIONS)
    assert counts(second) == {"asked": 1}


def test_shadow_drops_what_a_full_queue_cannot_take(make: Make) -> None:
    model = FakeModel("prose", hold=True)
    second = make(model, mode="shadow")
    second.answer(unsure(), QUESTIONS)
    assert model.started.wait(WAIT_S)  # in the model's hands, no longer queued
    for n in range(QUEUE_MAX + 2):
        second.answer(unsure(n + 2), QUESTIONS)
    assert counts(second) == {"asked": QUEUE_MAX + 1, "dropped": 2}
    model.release.set()
    eventually(lambda: len(model.asked) == QUEUE_MAX + 1)


# --- on ----------------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["code", "prose"])
def test_on_hands_over_the_opinion_even_when_it_agrees(make: Make, label: str) -> None:
    second = make(FakeModel(label), mode="on", deadline_s=WAIT_S)
    second.answer(unsure(), QUESTIONS)
    opinion = second.last_opinion
    assert opinion is not None
    assert opinion.model_dump() == {
        "label": label,
        "confidence": 0.7,
        "method": "repo/model@abc",
        "scores": {o: 0.7 if o == label else 0.0429 for o in LABELS},
        "decision_ms": 7,
    }


def test_an_opinion_never_outlives_its_event(make: Make) -> None:
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S)
    second.answer(unsure(), QUESTIONS)
    assert second.last_opinion is not None
    second.answer(sure(), QUESTIONS)
    assert second.last_opinion is None


def test_on_stops_waiting_at_the_deadline(make: Make) -> None:
    model = FakeModel("code", hold=True)
    second = make(model, mode="on", deadline_s=0.03)
    started = time.monotonic()
    answers = second.answer(unsure(), QUESTIONS)
    elapsed = time.monotonic() - started
    assert 0.03 <= elapsed < WAIT_S / 2
    assert answers["label"]["choice"] == "prose"
    assert second.last_opinion is None
    assert counts(second) == {"asked": 1, "error": 1}


def test_a_late_answer_is_not_given_to_the_next_event(make: Make) -> None:
    model = FakeModel("code", hold=True)
    second = make(model, mode="on", deadline_s=0.03)
    second.answer(unsure(1), QUESTIONS)
    # The worker is still busy with event 1: event 2 is not asked.
    second.answer(unsure(2), QUESTIONS)
    assert len(model.asked) == 1
    assert counts(second) == {"asked": 1, "error": 1, "dropped": 1}
    model.release.set()
    eventually(lambda: second.idle)
    assert second.last_opinion is None
    assert counts(second) == {
        "asked": 1,
        "error": 1,
        "dropped": 1,
    }  # the late answer is not counted again
    model.label = "web_page"
    for _ in range(100):  # a loaded machine may miss 30 ms; the answer must still be its own
        second.answer(unsure(3), QUESTIONS)
        if second.last_opinion is not None:
            break
        eventually(lambda: second.idle)
    assert second.last_opinion is not None
    assert second.last_opinion.label == "web_page"


def test_waiting_has_a_budget_so_a_burst_cannot_stack_waits(make: Make) -> None:
    # The gate handles one message at a time: back-to-back waits delay the tick, and a hold
    # must end inside ack_wait (check_timing counts the budget, not one deadline).
    offset = [0.0]
    model = FakeModel("code", hold=True)
    second = make(
        model,
        mode="on",
        deadline_s=0.03,
        wait_budget_s=0.05,
        budget_window_s=30.0,
        clock=lambda: time.monotonic() + offset[0],
    )

    def late(n: int) -> float:
        started = time.monotonic()
        second.answer(unsure(n), QUESTIONS)
        waited = time.monotonic() - started
        model.release.set()
        eventually(lambda: second.idle)
        model.release.clear()
        return waited

    assert late(1) >= 0.03  # a full deadline
    late(2)  # only what is left of the budget; a wait that runs out is charged exactly that
    assert [round(w, 6) for _, w in second._waits] == [0.03, 0.02]
    late(3)  # none left: not asked
    assert len(model.asked) == 2
    assert counts(second)["dropped"] == 1
    offset[0] = 31.0  # the window (ack_wait long) has passed
    assert late(4) >= 0.03
    assert len(model.asked) == 3


def test_a_sliver_of_budget_does_not_tie_up_the_model(make: Make) -> None:
    model = FakeModel("code", hold=True)
    second = make(model, mode="on", deadline_s=0.03, wait_budget_s=0.04)
    second.answer(unsure(1), QUESTIONS)  # waits 0.03, leaves 0.01: under half a deadline
    model.release.set()
    eventually(lambda: second.idle)
    second.answer(unsure(2), QUESTIONS)
    assert len(model.asked) == 1
    assert counts(second)["dropped"] == 1


def test_the_default_deadline_fits_its_budget_and_the_config_agrees() -> None:
    from seesaw.gate.config import DEFAULT_SECOND_OPINION_TIMEOUT_MS, MAX_SECOND_OPINION_TIMEOUT_MS
    from seesaw.gate.second import DEADLINE_S, WAIT_BUDGET_S

    assert round(DEADLINE_S * 1000) == DEFAULT_SECOND_OPINION_TIMEOUT_MS
    assert DEADLINE_S <= WAIT_BUDGET_S
    from seesaw.gate.second import BUDGET_WINDOW_S
    from seesaw.nats.topology import TOPOLOGY

    # Any hold fits in ack_wait, so a window that long bounds all waiting during one hold.
    assert TOPOLOGY.gate.ack_wait_s <= BUDGET_WINDOW_S
    # check_timing counts MAX as the budget, so the two must not drift apart either way.
    assert round(WAIT_BUDGET_S * 1000) == MAX_SECOND_OPINION_TIMEOUT_MS


# --- failures ----------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("error", [JuliaError("down"), RuntimeError("bug")], ids=repr)
def test_a_failing_model_costs_a_counter_only(make: Make, mode: str, error: Exception) -> None:
    model = FakeModel()
    model.error = error
    second = make(model, mode=mode, deadline_s=WAIT_S)
    answers = second.answer(unsure(), QUESTIONS)
    assert answers["label"]["choice"] == "prose"
    assert second.last_opinion is None
    eventually(lambda: counts(second) == {"asked": 1, "error": 1})
    model.error = None  # and the worker is still alive
    eventually(lambda: second.idle)
    second.answer(unsure(2), QUESTIONS)
    eventually(lambda: counts(second) == {"asked": 2, "differed": 1, "error": 1})


@pytest.mark.parametrize(
    "bad",
    [{"choice": "brand_new"}, {"confidence": 1.5}, {"probabilities": {"code": -1.0}}],
    ids=str,
)
def test_an_answer_the_contract_rejects_is_an_error_not_an_opinion(
    make: Make, bad: dict[str, Any]
) -> None:
    """In a payload it would fail validation, and the event would be retried until lost."""

    class Odd(FakeModel):
        def answer(
            self, state: GateState, questions: Mapping[str, Question]
        ) -> Mapping[str, Answer]:
            said = super().answer(state, questions)["label"]
            return {"label": {**said, **bad}}  # type: ignore[typeddict-item]

    second = make(Odd(), mode="on", deadline_s=WAIT_S)
    second.answer(unsure(), QUESTIONS)
    assert second.last_opinion is None
    assert counts(second) == {"asked": 1, "error": 1}


def test_a_long_model_name_is_cut_to_the_contract(make: Make) -> None:
    class LongName(FakeModel):
        def answer(
            self, state: GateState, questions: Mapping[str, Question]
        ) -> Mapping[str, Answer]:
            answers = super().answer(state, questions)
            self.last_call = CallStats(elapsed_ms=7.4, input_tokens=1, model="m" * 300)
            return answers

    second = make(LongName(), mode="on", deadline_s=WAIT_S)
    second.answer(unsure(), QUESTIONS)
    assert second.last_opinion is not None
    assert second.last_opinion.method == "m" * 128


# --- close -------------------------------------------------------------------------------


def test_close_discards_the_queue_and_does_not_wait_for_the_model(make: Make) -> None:
    model = FakeModel(hold=True)
    second = make(model, mode="shadow")
    second.answer(unsure(1), QUESTIONS)
    assert model.started.wait(WAIT_S)
    for n in range(QUEUE_MAX):  # full: close must still get its stop signal in
        second.answer(unsure(n + 2), QUESTIONS)
    started = time.monotonic()
    second.close()
    second.close()  # twice is fine
    assert time.monotonic() - started < WAIT_S / 2
    model.release.set()
    eventually(lambda: not second.running)
    assert len(model.asked) == 1


def test_after_close_the_rules_still_answer(make: Make) -> None:
    model = FakeModel()
    second = make(model, mode="on", deadline_s=WAIT_S)
    second.close()
    assert second.answer(unsure(), QUESTIONS)["label"]["choice"] == "prose"
    assert (model.asked, counts(second)) == ([], {})


# --- log ---------------------------------------------------------------------------------


class FakeLog:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.lines: list[Asked] = []

    def write(self, asked: Asked) -> None:
        self.lines.append(asked)
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_an_answer_is_logged_with_both_labels(make: Make, mode: str) -> None:
    log = FakeLog()
    second = make(FakeModel("code"), mode=mode, deadline_s=WAIT_S, log=log)
    state = unsure()
    rules = second.answer(state, QUESTIONS)["label"]
    eventually(lambda: len(log.lines) == 1)
    line = log.lines[0]
    assert (line.raw_id, line.bundle_id, line.mode) == (state.event.id, "com.example.notes", mode)
    assert line.rules == rules
    assert line.opinion is not None
    assert line.opinion.label == "code"
    assert (line.elapsed_ms, line.error, line.late) == (7.4, None, False)


def test_a_failure_is_logged_by_type_never_by_message(make: Make) -> None:
    model = FakeModel()
    model.error = JuliaError("server said: secret text")
    model.error.__cause__ = TimeoutError("more text")
    log = FakeLog()
    make(model, mode="shadow", log=log).answer(unsure(), QUESTIONS)
    eventually(lambda: len(log.lines) == 1)
    line = log.lines[0]
    assert (line.opinion, line.error, line.late) == (None, "JuliaError/TimeoutError", False)
    assert 0 < line.elapsed_ms < WAIT_S * 1000


def test_a_late_answer_is_logged_as_late(make: Make) -> None:
    """Its true latency is what says whether ``on`` could use this model."""
    model, log = FakeModel("code", hold=True), FakeLog()
    second = make(model, mode="on", deadline_s=0.03, log=log)
    second.answer(unsure(), QUESTIONS)
    assert log.lines == []
    model.release.set()
    eventually(lambda: len(log.lines) == 1)
    assert log.lines[0].late
    assert log.lines[0].opinion is not None


def test_only_asked_events_are_logged(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, log=log)
    second.answer(sure(), QUESTIONS)
    second.answer(unsure(2), QUESTIONS)
    eventually(lambda: len(log.lines) == 1)
    assert log.lines[0].raw_id == unsure(2).event.id


def test_a_failing_log_costs_a_counter_only(make: Make) -> None:
    log = FakeLog(OSError("disk full"))
    second = make(FakeModel("prose"), mode="on", deadline_s=WAIT_S, log=log)
    for n in (1, 2):  # the second one: the worker is still alive
        second.answer(unsure(n), QUESTIONS)
        assert second.last_opinion is not None
        eventually(lambda n=n: counts(second) == {"asked": n, "log_error": n})


def test_a_model_without_call_stats_is_timed_by_the_worker(make: Make) -> None:
    class NoStats(FakeModel):
        def answer(
            self, state: GateState, questions: Mapping[str, Question]
        ) -> Mapping[str, Answer]:
            time.sleep(0.02)
            answers = super().answer(state, questions)
            self.last_call = None
            return answers

    log = FakeLog()
    second = make(NoStats("code"), mode="on", deadline_s=WAIT_S, log=log)
    second.answer(unsure(), QUESTIONS)
    eventually(lambda: len(log.lines) == 1)
    assert log.lines[0].elapsed_ms >= 15
    assert second.last_opinion is not None
    assert second.last_opinion.decision_ms >= 15


# --- previous label (DESIGN 9.7, measured in the log) -------------------------------------


def state(
    n: int, *, ts_ms: int, pid: int = 4242, text: str = "some plain words about the plan",
    window_changed: bool = False, duplicate: bool = False, url: str | None = None,
) -> GateState:  # fmt: skip
    ev = event(
        n, bundle_id="com.example.notes", app="Notes", adapter="base", title="Plan",
        document=None, url=url, text=text, ts_ms=ts_ms, pid=pid,
    )  # fmt: skip
    return GateState(ev, duplicate=duplicate, window_changed=window_changed, text_changed=True)


T0 = 1796290000000


def test_the_previous_label_of_the_same_process_is_logged(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, below=1.0, log=log)
    first = second.answer(state(1, ts_ms=T0, window_changed=True), QUESTIONS)["label"]
    second.answer(state(2, ts_ms=T0 + 1500), QUESTIONS)
    eventually(lambda: len(log.lines) == 2)
    one, two = log.lines
    assert (one.pid, one.window_changed, one.prev_label, one.prev_ms) == (4242, True, None, None)
    assert (two.pid, two.window_changed) == (4242, False)
    assert (two.prev_label, two.prev_ms) == (first["choice"], 1500)


def test_an_event_the_rules_are_sure_of_is_still_a_previous(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, log=log)
    sure_ = state(1, ts_ms=T0, url="https://example.com/plan")  # a URL makes the rules sure
    rules = second.answer(sure_, QUESTIONS)
    assert rules["label"]["confidence"] >= 0.7  # not asked, not logged
    second.answer(state(2, ts_ms=T0 + 10), QUESTIONS)
    eventually(lambda: len(log.lines) == 1)
    assert log.lines[0].prev_label == rules["label"]["choice"]


def test_another_process_is_not_a_previous(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, below=1.0, log=log)
    second.answer(state(1, ts_ms=T0, pid=1), QUESTIONS)
    second.answer(state(2, ts_ms=T0 + 10, pid=2), QUESTIONS)
    eventually(lambda: len(log.lines) == 2)
    assert log.lines[1].prev_label is None


def test_a_dropped_event_is_not_a_previous(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, below=1.0, log=log)
    second.answer(state(1, ts_ms=T0), QUESTIONS)
    dropped = second.answer(state(2, ts_ms=T0 + 5, text="x", duplicate=True), QUESTIONS)
    assert dropped["disposition"]["choice"] == "drop"
    second.answer(state(3, ts_ms=T0 + 10), QUESTIONS)
    eventually(lambda: len(log.lines) == 2)
    assert log.lines[1].prev_ms == 10  # event 1, not the dropped event 2


def test_an_event_asked_again_keeps_its_own_previous(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, below=1.0, log=log)
    second.answer(state(1, ts_ms=T0), QUESTIONS)
    again = state(2, ts_ms=T0 + 20)
    second.answer(again, QUESTIONS)
    second.answer(again, QUESTIONS)  # a failed store: decided again
    eventually(lambda: len(log.lines) == 3)
    assert [x.prev_ms for x in log.lines] == [None, 20, 20]


def test_previous_labels_are_kept_for_a_bounded_number_of_processes(make: Make) -> None:
    log = FakeLog()
    second = make(FakeModel(), mode="on", deadline_s=WAIT_S, below=1.0, log=log)
    for pid in range(1, PREV_MAX + 2):  # pid 1 is pushed out
        second.answer(state(pid, ts_ms=T0, pid=pid), QUESTIONS)
    second.answer(state(PREV_MAX + 2, ts_ms=T0 + 1, pid=1), QUESTIONS)
    second.answer(state(PREV_MAX + 3, ts_ms=T0 + 1, pid=PREV_MAX + 1), QUESTIONS)
    eventually(lambda: len(log.lines) == PREV_MAX + 3)
    assert [x.prev_ms for x in log.lines[-2:]] == [None, 1]
