"""Bounded drop-oldest queue (DESIGN 3: overflow = drop oldest + counter).

Safe to push from the run-loop thread while the worker drains: one lock guards the length
check, the append and the overflow count, so every dropped item is counted exactly once.
``collections.deque(maxlen=...)`` drops silently, which is why the check comes first.
"""

from __future__ import annotations

import threading
from collections import deque


class BoundedQueue[T]:
    def __init__(self, maxlen: int) -> None:
        if maxlen < 1:
            raise ValueError(f"maxlen must be >= 1, got {maxlen}")
        self._items: deque[T] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._overflow = 0

    @property
    def maxlen(self) -> int:
        return self._items.maxlen or 0

    @property
    def overflow(self) -> int:
        """Items dropped since creation (running total)."""
        return self._overflow

    def push(self, item: T) -> bool:
        """Append ``item``; if full, the oldest item is dropped first. False if one was dropped."""
        with self._lock:
            full = len(self._items) == self._items.maxlen
            if full:
                self._overflow += 1
            self._items.append(item)
            return not full

    def pop(self) -> T | None:
        with self._lock:
            return self._items.popleft() if self._items else None

    def drain(self) -> list[T]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items

    def __len__(self) -> int:
        return len(self._items)
