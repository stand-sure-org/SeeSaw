"""``SecondOpinionAnswerer``: the rules answer; a model adds a label where they are unsure.

julia-eval DESIGN 9 (O9-O11). The primary's answers are always returned unchanged. When its
label confidence is below ``below``, and it does not drop the event, the second model is asked
the ``label`` question alone, on one worker thread:
- ``shadow``: the state goes on a bounded queue and the gate never waits for it;
- ``on``: the gate waits at most ``deadline_s``; an answer in time is ``last_opinion``.

A model that fails, is late or falls behind costs a counter (``counters``, heartbeat), never an
event. The queue holds captured text in memory only; the log (``OpinionSink``) is given ids,
labels and numbers.

Each logged question also carries the rules' label of the previous kept event from the same app
process (DESIGN 9.7): data for measuring a Markov prior offline. Nothing here uses it to decide.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from queue import Empty, Full, Queue
from typing import Literal, Protocol

from seesaw.contracts.models import SecondOpinion
from seesaw.gate.julia import CallStats
from seesaw.gate.questions import Answer, Answerer, GateState, Question

Mode = Literal["shadow", "on"]

BELOW = 0.7
"""Ask when the rules' label confidence is under this: ``other``, ``prose``, ``code`` by text."""
DEADLINE_S = 1.5
"""``on``: the longest one event waits (NFR-P8, revised 2026-12-24). Memos feed periodic
summaries, so seconds do not matter; the bound is ``ack_wait`` (see ``WAIT_BUDGET_S``)."""
WAIT_BUDGET_S = 2.5
"""``on``: the most waiting in any ``BUDGET_WINDOW_S``. The gate handles one message at a
time, so back-to-back waits in a burst delay the tick that releases held events; with the
default NATS timeouts a hold has 2.75 s to spare inside ``ack_wait`` (``check_timing``)."""
MIN_WAIT_SHARE = 0.5
"""A wait shorter than this share of a full one (the deadline, or the budget if smaller) is
not started."""
BUDGET_WINDOW_S = 30.0
"""As long as ``ack_wait``, so the budget bounds all waiting over any hold, not over a
shorter span that a hold could contain several of (review of #89)."""
QUEUE_MAX = 32
METHOD_MAX = 128
"""The contract's limit on ``second_opinion.method``; a longer model name is cut."""
PREV_MAX = 64
"""App processes whose last kept label is remembered; the least recently seen is forgotten."""


class SecondModel(Answerer, Protocol):
    """A ``JuliaAnswerer``, or anything that also says which model answered and how fast."""

    @property
    def last_call(self) -> CallStats | None: ...


@dataclass(frozen=True, slots=True)
class Asked:
    """What the log is told about one question put to the model: no captured text."""

    raw_id: str
    bundle_id: str
    mode: Mode
    rules: Answer
    opinion: SecondOpinion | None
    error: str | None
    """Exception type names only: a message can repeat what the server sent."""
    elapsed_ms: float
    late: bool
    """``on``: the gate had stopped waiting, so the event went out without this answer."""
    pid: int | None = None
    window_changed: bool | None = None
    """Title, document or URL differs from the previous event of the same app process."""
    prev_label: str | None = None
    """The rules' label of the previous event of the same app process that was not dropped."""
    prev_ms: int | None = None
    """Milliseconds from that event to this one, by their capture times."""


@dataclass(frozen=True, slots=True)
class _Seen:
    raw_id: str
    label: str
    ts_ms: int
    before: _Seen | None
    """What was seen before it: an event decided again keeps its own previous."""


class OpinionSink(Protocol):
    def write(self, asked: Asked) -> None:
        """Called on the worker thread. May raise: that costs a counter."""
        ...


@dataclass(slots=True, eq=False)
class _Job:
    state: GateState
    question: Question
    rules: Answer
    prev: _Seen | None = None
    done: threading.Event = field(default_factory=threading.Event)
    abandoned: bool = False
    """``on`` gave up waiting: already counted as an error, and nobody reads the answer."""
    opinion: SecondOpinion | None = None


class SecondOpinionAnswerer:
    """Implements ``Answerer``. Call ``answer`` and ``close`` from one thread (the gate's)."""

    def __init__(
        self,
        primary: Answerer,
        second: SecondModel,
        *,
        mode: Mode,
        below: float = BELOW,
        deadline_s: float = DEADLINE_S,
        wait_budget_s: float = WAIT_BUDGET_S,
        budget_window_s: float = BUDGET_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
        log: OpinionSink | None = None,
    ) -> None:
        self._primary = primary
        self._second = second
        self._mode = mode
        self._below = below
        self._deadline_s = deadline_s
        self._budget_s = wait_budget_s
        self._full_wait_s = min(deadline_s, wait_budget_s)
        self._window_s = budget_window_s
        self._clock = clock
        self._waits: deque[tuple[float, float]] = deque()
        """(when, how long) of each wait in the last ``budget_window_s``; the gate's thread only."""
        self._log = log
        self.last_opinion: SecondOpinion | None = None
        """``on`` only: the opinion on the event ``answer`` was last called with."""
        self._lock = threading.Lock()  # guards the counts, _pending and every job's fields
        self._counts: Counter[str] = Counter()
        self._pending = 0
        self._closed = False
        self._queue: Queue[_Job | None] = Queue(QUEUE_MAX)
        self._seen: OrderedDict[tuple[str, int], _Seen] = OrderedDict()
        """Gate thread only: per (bundle id, pid), the last event that was not dropped."""
        # Daemon: a model call in flight must not hold up the gate's exit.
        self._worker = threading.Thread(target=self._work, name="second-opinion", daemon=True)
        self._worker.start()

    @property
    def method(self) -> str:
        return self._primary.method

    @property
    def mode(self) -> Mode:
        return self._mode

    @property
    def idle(self) -> bool:
        with self._lock:
            return self._pending == 0

    @property
    def running(self) -> bool:
        return self._worker.is_alive()

    def counters(self) -> dict[str, int]:
        with self._lock:
            return {f"second_opinion_{k}": v for k, v in self._counts.items()}

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        self.last_opinion = None
        answers = self._primary.answer(state, questions)
        prev = self._previous(state, answers)
        if self._unsure(answers) and not self._closed:
            job = _Job(state, questions["label"], answers["label"], prev)
            if self._mode == "on":
                self.last_opinion = self._wait_for(job)
            elif not self._submit(job):
                self._count("dropped")
        return answers

    def close(self) -> None:
        """Discard what is queued and stop the worker, without waiting for a call in flight."""
        if self._closed:
            return
        self._closed = True
        while True:
            try:
                self._queue.get_nowait()
            except Empty:
                break
            with self._lock:
                self._pending -= 1
        self._queue.put_nowait(None)

    def _previous(self, state: GateState, answers: Mapping[str, Answer]) -> _Seen | None:
        """The previous kept event of this app process; remembers this one if it is kept."""
        event = state.event
        key = (event.app.bundle_id, event.app.pid)
        last = self._seen.get(key)
        prev = last.before if last is not None and last.raw_id == event.id else last
        dropped = "disposition" in answers and answers["disposition"]["choice"] == "drop"
        if "label" in answers and not dropped:
            self._seen[key] = _Seen(event.id, answers["label"]["choice"], event.ts_ms, prev)
            self._seen.move_to_end(key)
            if len(self._seen) > PREV_MAX:
                self._seen.popitem(last=False)
        return prev

    def _unsure(self, answers: Mapping[str, Answer]) -> bool:
        if "label" not in answers or answers["label"]["confidence"] >= self._below:
            return False
        # A dropped event gets no memo, so a second label has nowhere to go.
        return "disposition" not in answers or answers["disposition"]["choice"] != "drop"

    def _wait_for(self, job: _Job) -> SecondOpinion | None:
        now = self._clock()
        while self._waits and self._waits[0][0] <= now - self._window_s:
            self._waits.popleft()
        allowed = min(self._deadline_s, self._budget_s - sum(w for _, w in self._waits))
        # Busy with an earlier, late call: queueing behind it would miss the deadline anyway.
        # Out of budget, or a sliver too short to be answered in (it would only tie up the
        # worker): a burst is stacking waits, so this event keeps the rules' label alone.
        if allowed < self._full_wait_s * MIN_WAIT_SHARE or not self.idle or not self._submit(job):
            self._count("dropped")
            return None
        answered = job.done.wait(allowed)
        # A wait that ran out is charged its allowance exactly, so the budget is exact.
        self._waits.append((now, min(allowed, self._clock() - now) if answered else allowed))
        with self._lock:
            if not job.done.is_set():
                job.abandoned = True
                self._counts["error"] += 1
            return job.opinion

    def _submit(self, job: _Job) -> bool:
        with self._lock:
            try:
                self._queue.put_nowait(job)
            except Full:
                return False
            self._pending += 1
            self._counts["asked"] += 1
            return True

    def _count(self, key: str) -> None:
        with self._lock:
            self._counts[key] += 1

    # --- worker thread -----------------------------------------------------------------------

    def _work(self) -> None:
        while (job := self._queue.get()) is not None:
            opinion, error = None, None
            started = time.perf_counter()
            try:
                opinion, elapsed_ms = self._ask(job)
            except Exception as exc:  # whatever the model did, the next event still gets asked
                error = _type_names(exc)
                elapsed_ms = (time.perf_counter() - started) * 1000
            with self._lock:
                self._pending -= 1
                if not job.abandoned:
                    job.opinion = opinion
                    if opinion is None:
                        self._counts["error"] += 1
                    elif opinion.label != job.rules["choice"]:
                        self._counts["differed"] += 1
                late = job.abandoned
                job.done.set()
            if self._log is not None:  # after ``done``: the gate does not wait for the disk
                event = job.state.event
                try:
                    self._log.write(
                        Asked(
                            raw_id=event.id,
                            bundle_id=event.app.bundle_id,
                            mode=self._mode,
                            rules=job.rules,
                            opinion=opinion,
                            error=error,
                            elapsed_ms=elapsed_ms,
                            late=late,
                            pid=event.app.pid,
                            window_changed=job.state.window_changed,
                            prev_label=job.prev.label if job.prev else None,
                            prev_ms=event.ts_ms - job.prev.ts_ms if job.prev else None,
                        )
                    )
                except Exception:  # a full disk must not stop the worker
                    self._count("log_error")

    def _ask(self, job: _Job) -> tuple[SecondOpinion, float]:
        """The answer in contract form and its latency. Checked here, on the worker: an answer
        the contract rejects is an error like any other, never a payload that cannot be stored."""
        started = time.perf_counter()
        answer = self._second.answer(job.state, {"label": job.question})["label"]
        measured_ms = (time.perf_counter() - started) * 1000
        call = self._second.last_call
        elapsed_ms = call.elapsed_ms if call else measured_ms
        opinion = SecondOpinion(
            label=answer["choice"],  # type: ignore[arg-type]
            confidence=round(answer["confidence"], 4),
            # The server's ``model`` string, so a swapped model shows in the data.
            method=((call.model if call else "") or self._second.method)[:METHOD_MAX],
            scores={k: round(v, 4) for k, v in answer["probabilities"].items()},
            decision_ms=round(elapsed_ms),
        )
        return opinion, elapsed_ms


def _type_names(exc: Exception) -> str:
    """``JuliaError/TimeoutError``: the cause tells a slow model from one that is not there."""
    cause = exc.__cause__
    return type(exc).__name__ + (f"/{type(cause).__name__}" if cause else "")
