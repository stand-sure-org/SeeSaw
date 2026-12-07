"""Per-pid trailing debounce with a max-wait cap (FR-002, DESIGN 3).

A burst opens on the first signal for a key and fires at
``min(first + max_wait, last + trailing)``: 200 ms after the last signal, but never more
than 1 s after the first, so a continuously churning app still yields an event a second.
The next signal after a fire opens a new burst. Times are monotonic milliseconds passed in
by the caller (the service reads its injected clock), so the debouncer is pure.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Burst:
    key: int
    count: int
    kinds: frozenset[str]
    first_ms: float
    last_ms: float


@dataclass(slots=True)
class _Pending:
    first_ms: float
    last_ms: float
    count: int
    kinds: set[str]


class Debouncer:
    def __init__(self, trailing_ms: float = 200, max_wait_ms: float = 1000) -> None:
        if trailing_ms <= 0 or max_wait_ms < trailing_ms:
            raise ValueError(
                f"debounce interval: need 0 < trailing ({trailing_ms}) <= max_wait ({max_wait_ms})"
            )
        self._trailing = trailing_ms
        self._max_wait = max_wait_ms
        self._pending: dict[int, _Pending] = {}

    def signal(self, key: int, kind: str, now_ms: float) -> None:
        p = self._pending.get(key)
        if p is None:
            self._pending[key] = _Pending(now_ms, now_ms, 1, {kind})
            return
        p.last_ms = max(p.last_ms, now_ms)
        p.count += 1
        p.kinds.add(kind)

    def _deadline(self, p: _Pending) -> float:
        return min(p.first_ms + self._max_wait, p.last_ms + self._trailing)

    def due(self, now_ms: float) -> list[Burst]:
        """Remove and return the bursts whose deadline has passed, earliest deadline first."""
        ready = sorted(
            (
                (self._deadline(p), key)
                for key, p in self._pending.items()
                if self._deadline(p) <= now_ms
            ),
        )
        out = []
        for _, key in ready:
            p = self._pending.pop(key)
            out.append(Burst(key, p.count, frozenset(p.kinds), p.first_ms, p.last_ms))
        return out

    def next_due_ms(self) -> float | None:
        return min((self._deadline(p) for p in self._pending.values()), default=None)

    def forget(self, key: int) -> None:
        self._pending.pop(key, None)

    def __len__(self) -> int:
        return len(self._pending)
