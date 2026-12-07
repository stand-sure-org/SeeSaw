"""FR-002: per-pid trailing debounce (200 ms) with a max-wait cap (1 s), on a fake clock."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from seesaw.capture.debounce import Debouncer


def test_single_signal_fires_after_trailing_interval() -> None:
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    d.signal(1, "AXFocusedWindowChanged", 0)
    assert d.due(199) == []
    assert d.next_due_ms() == 200
    [burst] = d.due(200)
    assert (burst.key, burst.count, burst.first_ms, burst.last_ms) == (1, 1, 0, 0)
    assert len(d) == 0
    assert d.next_due_ms() is None


def test_burst_coalesces_into_one_fire_counting_signals() -> None:
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    for t in (0, 50, 100):
        d.signal(1, "AXValueChanged", t)
    assert d.due(299) == []
    [burst] = d.due(300)
    assert burst.count == 3
    assert burst.kinds == frozenset({"AXValueChanged"})


def test_churn_is_capped_by_max_wait_from_first_signal() -> None:
    """A signal every 100 ms for 2.9 s fires at the 1 s cap twice, then trails off."""
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    fired: list[tuple[int, int]] = []
    for t in range(0, 4000):
        if t % 100 == 0 and t <= 2900:
            d.signal(1, "AXValueChanged", t)
        fired += [(t, b.count) for b in d.due(t)]
    # Burst 1: signals 0..1000 (11 signals; the one at 1000 arrives before the due check)
    # fires at 1000. Burst 2 opens at 1100 and is capped at 2100 (signals 1100..2100 = 11).
    # Burst 3 opens at 2200, last signal 2900, trailing fire at 3100 (8 signals).
    assert fired == [(1000, 11), (2100, 11), (3100, 8)]
    assert sum(c for _, c in fired) == 30


def test_pids_are_independent() -> None:
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    d.signal(1, "AXFocusedWindowChanged", 0)
    d.signal(2, "AXFocusedWindowChanged", 150)
    assert [b.key for b in d.due(200)] == [1]
    assert [b.key for b in d.due(350)] == [2]


def test_due_returns_oldest_deadline_first() -> None:
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    d.signal(2, "a", 10)
    d.signal(1, "a", 0)
    assert [b.key for b in d.due(500)] == [1, 2]


def test_forget_drops_pending_state() -> None:
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    d.signal(1, "a", 0)
    d.forget(1)
    assert d.due(10_000) == []
    d.forget(99)  # unknown key is fine


@pytest.mark.parametrize(("trailing", "max_wait"), [(0, 1000), (200, 100), (-1, 1000)])
def test_rejects_bad_intervals(trailing: int, max_wait: int) -> None:
    with pytest.raises(ValueError, match="interval"):
        Debouncer(trailing_ms=trailing, max_wait_ms=max_wait)


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(st.integers(1, 4), st.integers(0, 400)),  # (pid, gap before signal)
        min_size=1,
        max_size=80,
    )
)
def test_churn_property_every_signal_fires_once_within_bounds(
    signals: list[tuple[int, int]],
) -> None:
    """Many interleaved pids: no signal lost or double-counted, and no fire is late.

    A burst fires no later than its first signal + max-wait and its last signal + trailing.
    """
    d = Debouncer(trailing_ms=200, max_wait_ms=1000)
    t = 0
    fired = []
    for pid, gap in signals:
        for step in range(gap):
            fired += [(t + step, b) for b in d.due(t + step)]
        t += gap
        fired += [(t, b) for b in d.due(t)]
        d.signal(pid, "a", t)
    for step in range(1, 1201):
        fired += [(t + step, b) for b in d.due(t + step)]
    assert len(d) == 0
    assert sum(b.count for _, b in fired) == len(signals)
    for at, b in fired:
        assert at <= min(b.first_ms + 1000, b.last_ms + 200)
        assert at >= min(b.first_ms + 1000, b.last_ms + 200)
