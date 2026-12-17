"""``SecondOpinionAnswerer``: the rules answer; a model adds a label where they are unsure.

julia-eval DESIGN 9 (O9-O11). The primary's answers are always returned unchanged. When its
label confidence is below ``below``, and it does not drop the event, the second model is asked
the ``label`` question alone, on one worker thread:
- ``shadow``: the state goes on a bounded queue and the gate never waits for it;
- ``on``: the gate waits at most ``deadline_s``; an answer in time is ``last_opinion``.

A model that fails, is late or falls behind costs a counter (``counters``, heartbeat), never an
event. The queue holds captured text in memory only, and nothing here logs it.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from queue import Empty, Full, Queue
from typing import Literal, Protocol

from seesaw.gate.julia import CallStats
from seesaw.gate.questions import Answer, Answerer, GateState, Question

Mode = Literal["shadow", "on"]

BELOW = 0.7
"""Ask when the rules' label confidence is under this: ``other``, ``prose``, ``code`` by text."""
DEADLINE_S = 0.04
"""NFR-P8."""
QUEUE_MAX = 32


class SecondModel(Answerer, Protocol):
    """A ``JuliaAnswerer``, or anything that also says which model answered and how fast."""

    @property
    def last_call(self) -> CallStats | None: ...


@dataclass(frozen=True, slots=True)
class Opinion:
    answer: Answer
    method: str
    """The server's ``model`` string, so a swapped model shows in the data."""
    elapsed_ms: float


@dataclass(slots=True, eq=False)
class _Job:
    state: GateState
    question: Question
    rules_label: str | None
    done: threading.Event = field(default_factory=threading.Event)
    abandoned: bool = False
    """``on`` gave up waiting: already counted as an error, and nobody reads the answer."""
    opinion: Opinion | None = None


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
    ) -> None:
        self._primary = primary
        self._second = second
        self._mode = mode
        self._below = below
        self._deadline_s = deadline_s
        self.last_opinion: Opinion | None = None
        """``on`` only: the opinion on the event ``answer`` was last called with."""
        self._lock = threading.Lock()  # guards the counts, _pending and every job's fields
        self._counts: Counter[str] = Counter()
        self._pending = 0
        self._closed = False
        self._queue: Queue[_Job | None] = Queue(QUEUE_MAX)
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
        if self._unsure(answers) and not self._closed:
            job = _Job(state, questions["label"], answers["label"]["choice"])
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

    def _unsure(self, answers: Mapping[str, Answer]) -> bool:
        if "label" not in answers or answers["label"]["confidence"] >= self._below:
            return False
        # A dropped event gets no memo, so a second label has nowhere to go.
        return "disposition" not in answers or answers["disposition"]["choice"] != "drop"

    def _wait_for(self, job: _Job) -> Opinion | None:
        # Busy with an earlier, late call: queueing behind it would miss the deadline anyway.
        if not self.idle or not self._submit(job):
            self._count("dropped")
            return None
        job.done.wait(self._deadline_s)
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
            try:
                opinion = self._ask(job)
            except Exception:  # whatever the model did, the next event still gets asked
                opinion = None
            with self._lock:
                self._pending -= 1
                if not job.abandoned:
                    job.opinion = opinion
                    if opinion is None:
                        self._counts["error"] += 1
                    elif opinion.answer["choice"] != job.rules_label:
                        self._counts["differed"] += 1
                job.done.set()

    def _ask(self, job: _Job) -> Opinion:
        answer = self._second.answer(job.state, {"label": job.question})["label"]
        call = self._second.last_call
        return Opinion(
            answer=answer,
            method=(call.model if call else "") or self._second.method,
            elapsed_ms=call.elapsed_ms if call else 0.0,
        )
