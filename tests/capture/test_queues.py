"""Bounded drop-oldest queues (DESIGN 3: no unbounded buffering of captured content)."""

from __future__ import annotations

import threading

import pytest

from seesaw.capture.queues import BoundedQueue


def test_keeps_newest_n_and_counts_overflow() -> None:
    q: BoundedQueue[int] = BoundedQueue(8)
    for i in range(8 + 100):
        q.push(i)
    assert len(q) == 8
    assert q.overflow == 100
    assert q.drain() == list(range(100, 108))
    assert len(q) == 0
    assert q.overflow == 100  # a running total, not reset by drain


def test_push_reports_whether_it_dropped() -> None:
    q: BoundedQueue[str] = BoundedQueue(1)
    assert q.push("a") is True
    assert q.push("b") is False
    assert q.drain() == ["b"]


def test_pop_is_fifo_and_none_when_empty() -> None:
    q: BoundedQueue[int] = BoundedQueue(4)
    q.push(1)
    q.push(2)
    assert q.pop() == 1
    assert q.pop() == 2
    assert q.pop() is None


def test_requires_positive_bound() -> None:
    with pytest.raises(ValueError, match="maxlen"):
        BoundedQueue(0)


def test_concurrent_pushes_count_every_drop() -> None:
    """The run-loop thread pushes while the worker drains: drops + kept == pushes."""
    q: BoundedQueue[int] = BoundedQueue(16)
    drained: list[int] = []
    stop = threading.Event()

    def worker() -> None:
        while not stop.is_set():
            drained.extend(q.drain())

    t = threading.Thread(target=worker)
    t.start()
    pushers = [threading.Thread(target=lambda: [q.push(i) for i in range(5000)]) for _ in range(4)]
    for p in pushers:
        p.start()
    for p in pushers:
        p.join()
    stop.set()
    t.join()
    drained.extend(q.drain())
    assert len(drained) + q.overflow == 20000
