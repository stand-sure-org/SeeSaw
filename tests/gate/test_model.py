"""DispositionModel: buckets, dedupe, the disposition map and parking, at the model level."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from gate_fakes import event, ulid

from seesaw.contracts.models import SecondOpinion
from seesaw.gate.heuristic import HeuristicAnswerer
from seesaw.gate.model import DispositionModel, ModelConfig, heuristic_model
from seesaw.gate.ports import Drop, Hold, Publish, Release
from seesaw.gate.questions import Answer, GateState, Question

T0 = 1796290000000


def text(n: int, **kw: Any) -> Any:
    """A keepable terminal text event, distinct per ``n``."""
    kw.setdefault("text", f"build step {n} finished compiling the gate module")
    kw.setdefault("ts_ms", T0)
    return event(n, **kw)


def visual(n: int, related: int | None, **kw: Any) -> Any:
    return event(
        n,
        event_type="visual",
        text=None,
        related_id=None if related is None else ulid(related),
        **kw,
    )


# --- fixed buckets -----------------------------------------------------------------------


def test_lone_event_is_held_and_released_when_its_window_closes() -> None:
    m = heuristic_model()
    assert m.decide(text(1), T0) == Hold()
    assert m.tick(T0 + 4999) == []
    (release,) = m.tick(T0 + 5000)
    assert release.winner_id == ulid(1)
    assert release.held_ids == (ulid(1),)
    assert release.aggregate_count == 1
    assert release.classification.label == "terminal_output"
    assert release.related_id is None
    assert m.tick(T0 + 9000) == []


def test_window_is_fixed_not_sliding() -> None:
    m = heuristic_model()
    for i, t in enumerate([0, 2000, 4999]):
        assert m.decide(text(i), T0 + t) == Hold()
    assert m.decide(text(9), T0 + 5000) == Hold()  # opens the next bucket
    first, second = m.tick(T0 + 10000)
    assert first.held_ids == (ulid(0), ulid(1), ulid(2))
    assert first.winner_id == ulid(2)
    assert first.aggregate_count == 3
    assert second.held_ids == (ulid(9),)


def test_bucket_closed_by_decide_is_still_released_by_the_next_tick() -> None:
    m = heuristic_model()
    m.decide(text(1), T0)
    m.decide(text(2), T0 + 6000)  # no tick in between
    releases = m.tick(T0 + 6001)
    assert [r.held_ids for r in releases] == [(ulid(1),)]
    assert [r.held_ids for r in m.tick(T0 + 11000)] == [(ulid(2),)]


def test_windows_are_keyed_by_app_process_and_title() -> None:
    m = heuristic_model()
    m.decide(text(1, title="npm test"), T0)
    m.decide(text(2, title="vim"), T0)
    m.decide(text(3, title="npm test", pid=1), T0)
    m.decide(text(4, title="npm test", bundle_id="com.apple.Terminal", app="Terminal"), T0)
    assert len(m.tick(T0 + 5000)) == 4


def test_aggregate_takes_the_winners_classification() -> None:
    m = heuristic_model()
    m.decide(text(1, text="Traceback (most recent call last): KeyError"), T0)
    m.decide(text(2, text="tests rerun and everything passed this time"), T0 + 1000)
    (release,) = m.tick(T0 + 5000)
    assert release.winner_id == ulid(2)
    assert release.classification.label == "terminal_output"
    assert release.classification.method == "heuristic-v1"


# --- terminal title spinners (issue #61) -----------------------------------------------------

SAME_TEXT = "the same screen of build output as before"


@pytest.mark.parametrize(("before", "after"), ["◐◑", "✳◐", "⠋⠙", "✻✽", "·✢"])
def test_a_terminal_title_that_changes_only_its_spinner_is_the_same_window(
    before: str, after: str
) -> None:
    m = heuristic_model()
    m.decide(text(1, title=f"{before} fix the gate"), T0)
    m.decide(text(2, title=f"{after} fix the gate"), T0 + 1000)
    m.decide(text(3, title="fix the gate"), T0 + 2000)
    (release,) = m.tick(T0 + 5000)
    assert release.held_ids == (ulid(1), ulid(2), ulid(3))
    assert release.winner_id == ulid(3)


def test_a_spinner_tick_with_the_same_text_is_a_duplicate() -> None:
    m = heuristic_model()
    m.decide(text(1, title="◐ fix the gate", text=SAME_TEXT), T0)
    assert m.decide(text(2, title="◑ fix the gate", text=SAME_TEXT), T0 + 6000) == Drop("duplicate")


def test_a_spinner_tick_with_no_text_is_no_window_change() -> None:
    m = heuristic_model()
    assert m.decide(text(1, title="◐ fix the gate", text=None), T0) == Hold()
    # Past the dedupe window, so only the window rule can drop it.
    assert m.decide(text(2, title="◑ fix the gate", text=None), T0 + 31000) == Drop("low_info")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("◐ fix the gate", "◑ fix the scrubber"),  # the words changed
        ("🔔 fix the gate", "fix the gate"),  # a bell asks for attention: not a spinner
        ("◐", "◑"),  # nothing left without the glyph
        ("◐fix the gate", "◑fix the gate"),  # part of the word, not a prefix
        ("fix ◐ the gate", "fix ◑ the gate"),  # not leading
    ],
)
def test_other_title_changes_still_open_a_new_window(before: str, after: str) -> None:
    m = heuristic_model()
    m.decide(text(1, title=before, text=SAME_TEXT), T0)
    assert m.decide(text(2, title=after, text=SAME_TEXT), T0 + 1000) == Hold()
    assert len(m.tick(T0 + 6000)) == 2


def test_a_leading_middle_dot_counts_as_a_spinner_frame() -> None:
    """Accepted cost: ``·`` is one of Claude Code's frames, so a terminal title that really
    starts with a bullet is the same window as the title without it."""
    m = heuristic_model()
    m.decide(text(1, title="· notes"), T0)
    m.decide(text(2, title="notes"), T0 + 1000)
    assert len(m.tick(T0 + 5000)) == 1


def test_a_glyph_in_another_apps_title_is_part_of_the_title() -> None:
    m = heuristic_model()
    other = {"bundle_id": "com.example.notes", "app": "Notes", "adapter": "generic"}
    m.decide(text(1, title="◐ moon phases", **other), T0)
    m.decide(text(2, title="◑ moon phases", **other), T0 + 1000)
    assert len(m.tick(T0 + 6000)) == 2


# --- drop and dedupe -----------------------------------------------------------------------


def test_low_info_is_dropped_and_resolves_to_null() -> None:
    m = heuristic_model()
    assert m.decide(text(1, text="ok"), T0) == Drop("low_info")
    assert m.resolve(ulid(1)) is None


def test_duplicate_within_thirty_seconds_is_dropped_not_aggregated() -> None:
    m = heuristic_model()
    m.decide(text(1, text="same output line from the build"), T0)
    assert m.decide(text(2, text="same output line from the build"), T0 + 1000) == Drop("duplicate")
    (release,) = m.tick(T0 + 5000)
    assert release.held_ids == (ulid(1),)  # a dropped duplicate is never in held_ids
    assert m.decide(text(3, text="same output line from the build"), T0 + 29999) == Drop(
        "duplicate"
    )
    assert m.decide(text(4, text="same output line from the build"), T0 + 30000) == Hold()


def test_duplicate_of_a_pending_event_resolves_to_that_buckets_memo() -> None:
    m = heuristic_model()
    m.decide(text(1, text="same output line from the build"), T0)
    m.decide(text(2, text="same output line from the build"), T0 + 500)
    m.decide(text(3), T0 + 1000)
    assert m.resolve(ulid(2)) is None  # still pending
    m.tick(T0 + 5000)
    assert m.resolve(ulid(1)) == ulid(3)
    assert m.resolve(ulid(2)) == ulid(3)
    assert m.resolve(ulid(3)) == ulid(3)


def test_no_text_and_no_window_change_is_low_info() -> None:
    m = heuristic_model()
    assert m.decide(text(1, text="ok", title="Inbox"), T0) == Drop("low_info")
    assert m.decide(text(2, text=None, title="Inbox"), T0 + 100) == Drop("low_info")
    assert m.decide(text(3, text=None, title="Drafts"), T0 + 200) == Hold()


def test_a_repeat_of_a_kept_event_counts_as_duplicate() -> None:
    m = heuristic_model()
    assert m.decide(text(1, text=None, title="Inbox"), T0) == Hold()
    assert m.decide(text(2, text=None, title="Inbox"), T0 + 100) == Drop("duplicate")


def test_redelivery_after_a_failed_store_is_not_its_own_duplicate() -> None:
    m = heuristic_model()
    m.decide(text(1), T0)
    m.tick(T0 + 5000)  # released; the gate's store then failed and it naked the event
    assert m.decide(text(1), T0 + 7000) == Hold()
    (release,) = m.tick(T0 + 12000)
    assert release.held_ids == (ulid(1),)


def test_redelivered_title_only_event_is_not_low_info_against_itself() -> None:
    m = heuristic_model()
    m.decide(text(1, text=None, title="Inbox"), T0)
    m.tick(T0 + 5000)
    assert m.decide(text(1, text=None, title="Inbox"), T0 + 7000) == Hold()


# --- visual events and the disposition map ---------------------------------------------------


def test_visual_without_related_id_publishes_at_once() -> None:
    decision = heuristic_model().decide(visual(1, None), T0)
    assert isinstance(decision, Publish)
    assert decision.related_id is None
    assert decision.classification.label == "visual_only"


def test_visual_related_to_unknown_or_dropped_publishes_with_null() -> None:
    m = heuristic_model()
    m.decide(text(1, text="ok"), T0)
    for related in (1, 99):
        decision = m.decide(visual(10 + related, related), T0 + 1000)
        assert isinstance(decision, Publish)
        assert decision.related_id is None


def test_visual_related_to_published_resolves_at_once() -> None:
    m = heuristic_model()
    m.decide(text(1), T0)
    m.tick(T0 + 5000)
    decision = m.decide(visual(2, 1), T0 + 5500)
    assert decision == Publish(decision.classification, related_id=ulid(1))  # type: ignore[union-attr]


def test_visual_is_never_deduped() -> None:
    m = heuristic_model()
    assert isinstance(m.decide(visual(1, None), T0), Publish)
    assert isinstance(m.decide(visual(2, None), T0 + 10), Publish)


def test_parked_visual_is_released_after_its_bucket_with_the_memo_id() -> None:
    m = heuristic_model()
    m.decide(text(1), T0)
    assert m.decide(visual(2, 1), T0 + 1000) == Hold()
    assert m.tick(T0 + 4000) == []
    bucket, parked = m.tick(T0 + 5000)
    assert bucket.winner_id == ulid(1)
    assert parked == Release(ulid(2), (ulid(2),), 1, parked.classification, related_id=ulid(1))
    assert parked.classification.label == "visual_only"


def test_parked_visual_times_out_to_null() -> None:
    m = heuristic_model(ModelConfig(window_ms=10_000))
    m.decide(text(1), T0)
    m.decide(visual(2, 1), T0 + 1000)
    assert m.tick(T0 + 6999) == []
    (parked,) = m.tick(T0 + 7000)
    assert parked.winner_id == ulid(2)
    assert parked.related_id is None
    (bucket,) = m.tick(T0 + 10000)
    assert bucket.winner_id == ulid(1)


def test_map_is_bounded_and_evicts_the_oldest() -> None:
    m = heuristic_model()
    for i in range(4097):
        m.decide(text(i, title=f"w{i}"), T0)
    m.tick(T0 + 5000)
    assert m.sizes["map"] == 4096
    assert m.resolve(ulid(0)) is None
    assert m.resolve(ulid(1)) == ulid(1)


def test_map_entries_expire_after_sixty_seconds() -> None:
    m = heuristic_model()
    m.decide(text(1), T0)
    m.tick(T0 + 5000)
    m.tick(T0 + 59_999)
    assert m.resolve(ulid(1)) == ulid(1)
    m.tick(T0 + 60_001)
    assert m.resolve(ulid(1)) is None
    assert m.sizes["map"] == 0


def test_state_stays_bounded_under_many_windows() -> None:
    m = heuristic_model()
    for i in range(6000):
        m.decide(text(i, title=f"w{i}", pid=i + 1), T0 + i)
    m.tick(T0 + 70_000)
    sizes = m.sizes
    assert sizes["last_seen"] <= 1024
    assert sizes["dedupe"] == 0
    assert sizes["open_buckets"] == 0
    assert sizes["map"] <= 4096


def test_same_inputs_give_the_same_releases() -> None:
    def run() -> list[Release]:
        m = heuristic_model()
        for i, t in enumerate([0, 700, 1400, 6000]):
            m.decide(text(i, title=f"w{i % 2}"), T0 + t)
        m.decide(visual(50, 1), T0 + 1500)
        return [*m.tick(T0 + 5000), *m.tick(T0 + 12000)]

    assert run() == run()


# --- the answerer boundary --------------------------------------------------------------------


class Forced:
    """Delegates labels to the heuristic but forces the disposition answer."""

    method = "forced"

    def __init__(self, disposition: str) -> None:
        self.disposition = disposition

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        answers = dict(HeuristicAnswerer().answer(state, questions))
        answers["disposition"] = {
            "choice": self.disposition,
            "probabilities": {"publish": 0.0, "aggregate": 0.0, "drop": 0.0, self.disposition: 1.0},
            "confidence": 0.95,
        }
        return answers


def test_answerer_cannot_drop_a_visual_event() -> None:
    decision = DispositionModel(Forced("drop")).decide(visual(1, None), T0)
    assert isinstance(decision, Publish)
    assert decision.classification.method == "forced"


def test_publish_answer_publishes_a_text_event_at_once() -> None:
    m = DispositionModel(Forced("publish"))
    decision = m.decide(text(1), T0)
    assert isinstance(decision, Publish)
    assert m.resolve(ulid(1)) == ulid(1)
    assert m.tick(T0 + 5000) == []


def test_self_alias_resolves_to_null() -> None:
    m = heuristic_model()
    m._put(ulid(1), T0, "alias", ulid(1))
    assert m.resolve(ulid(1)) is None


# --- second opinion (julia-eval DESIGN 9.2): carried with its own event, decides nothing --------


class Opined:
    """The heuristic, plus an opinion named after each event's number; none for ``silent``."""

    method = "heuristic-v1"

    def __init__(self, *silent: int, publish: bool = False) -> None:
        self.silent = {ulid(n) for n in silent}
        self.publish = publish
        self.last: SecondOpinion | None = None

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        self.last = None if state.event.id in self.silent else opinion_on(state.event.id)
        answers = dict(HeuristicAnswerer().answer(state, questions))
        if self.publish:
            answers["disposition"] = {**answers["disposition"], "choice": "publish"}
        return answers


def opinion_on(raw_id: str) -> SecondOpinion:
    return SecondOpinion(label="code", confidence=0.8, method=raw_id, scores={}, decision_ms=1)


def opined(*silent: int, publish: bool = False) -> DispositionModel:
    answerer = Opined(*silent, publish=publish)
    return DispositionModel(answerer, second_opinion=lambda: answerer.last)


def test_an_aggregate_takes_the_winners_second_opinion() -> None:
    m = opined()
    m.decide(text(1), T0)
    m.decide(text(2), T0 + 1000)
    m.decide(text(3, title="another window"), T0 + 2000)
    first, other = m.tick(T0 + 7000)
    assert (first.winner_id, first.second_opinion) == (ulid(2), opinion_on(ulid(2)))
    assert other.second_opinion == opinion_on(ulid(3))


def test_a_winner_without_a_second_opinion_does_not_borrow_one() -> None:
    m = opined(2)
    m.decide(text(1), T0)
    m.decide(text(2), T0 + 1000)
    (release,) = m.tick(T0 + 5000)
    assert (release.winner_id, release.second_opinion) == (ulid(2), None)


def test_a_published_event_carries_its_second_opinion() -> None:
    decision = opined(publish=True).decide(text(1), T0)
    assert isinstance(decision, Publish)
    assert decision.second_opinion == opinion_on(ulid(1))


def test_a_visual_event_carries_its_second_opinion() -> None:
    m = opined()
    alone = m.decide(visual(1, None), T0)
    assert isinstance(alone, Publish)
    assert alone.second_opinion == opinion_on(ulid(1))
    m.decide(text(2), T0)
    assert m.decide(visual(3, 2), T0 + 10) == Hold()
    _, parked = m.tick(T0 + 5000)
    assert (parked.winner_id, parked.second_opinion) == (ulid(3), opinion_on(ulid(3)))
    late = m.decide(visual(4, 2), T0 + 5001)
    assert isinstance(late, Publish)
    assert (late.related_id, late.second_opinion) == (ulid(2), opinion_on(ulid(4)))
