"""``DispositionModel``: the gate's ``DecisionModel`` (G1 port) over a Julia-shaped ``Answerer``.

State (all bounded, all driven by the ``now_ms`` the gate passes in; no clock is read here):
- **last seen** per app process ``(bundle_id, pid)``: title/document/url and text hash, for
  the "no delta" and "text unchanged" rules;
- **dedupe**: SHA-256 of (bundle, title, url, text) -> first id, for ``dedupe_ms``;
- **buckets**: fixed aggregation windows keyed by ``(bundle_id, pid, title)``. A bucket opens on
  its first event and closes ``window_ms`` later whatever arrives meanwhile (DESIGN 8, FR-032);
  ``tick`` releases it with the latest event as the winner;
- **disposition map**: raw id -> pending / published(memo id) / dropped, so a ``visual`` event's
  ``related_id`` resolves to a published memo id (never a dropped or non-winning raw id);
- **parked** ``visual`` events waiting (``park_ms`` at most) for their related bucket.

Rule order is dedupe (a repeat of a kept event), then drop (low information), then
aggregate: a repeat is a ``duplicate`` drop, even if it is also low-information (AC1.4), and
never adds to an ``aggregate_count``.

Every rule that compares titles compares ``window_title``: a terminal title without its leading
spinner glyph, which changes about once a second and says nothing about the window (issue #61).
The event itself, and so the memo, keeps the title as captured.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import count
from typing import Literal

from seesaw.contracts.models import Classification, RawEvent, SecondOpinion
from seesaw.gate.heuristic import TERMINAL_BUNDLES, HeuristicAnswerer
from seesaw.gate.ports import Decision, Drop, Hold, Publish, Release
from seesaw.gate.questions import QUESTIONS, Answer, Answerer, GateState

SPINNER_RE = re.compile("^[\u2800-\u28ff◐◑◒◓·✢✳✶✻✽]\\s+(?=\\S)")
"""A leading progress glyph and the space after it: Braille dots, Claude Code's half circles and
its stars (``✳`` when idle). A bell (``🔔``) is not one: it asks for attention."""


@dataclass(frozen=True, slots=True)
class ModelConfig:
    window_ms: int = 5_000
    """Fixed aggregation window (FR-032)."""
    dedupe_ms: int = 30_000
    park_ms: int = 6_000
    """Longest a ``visual`` event waits for its related bucket: window + 1 s."""
    map_ttl_ms: int = 60_000
    map_max: int = 4096
    dedupe_max: int = 4096
    last_seen_max: int = 1024


# --- disposition map entries -------------------------------------------------------------


EntryState = Literal["pending", "published", "dropped", "alias"]


@dataclass(slots=True)
class _Entry:
    at_ms: int
    state: EntryState
    ref: str | None = None
    """published: the memo id; alias: the raw id this duplicate repeats."""


@dataclass(slots=True)
class _Bucket:
    serial: int
    opened_ms: int
    pinned: str | None = None
    """Winner promised by an earlier release whose store failed (see ``decide``)."""
    ids: list[str] = field(default_factory=list)
    classifications: dict[str, Classification] = field(default_factory=dict)
    second_opinions: dict[str, SecondOpinion | None] = field(default_factory=dict)


@dataclass(slots=True)
class _Parked:
    related_raw_id: str
    deadline_ms: int
    classification: Classification
    second_opinion: SecondOpinion | None


@dataclass(frozen=True, slots=True)
class _Seen:
    title: str | None
    document: str | None
    url: str | None
    text_digest: str


BucketKey = tuple[str, int, str] | tuple[str, str]


class DispositionModel:
    """Buckets, dedupe and the disposition map around an ``Answerer``.

    Not thread-safe; the gate calls ``decide`` and ``tick`` from one task (DESIGN 8).
    """

    def __init__(
        self,
        answerer: Answerer | None = None,
        config: ModelConfig | None = None,
        *,
        second_opinion: Callable[[], SecondOpinion | None] = lambda: None,
    ) -> None:
        """``second_opinion``: the one on the event ``answerer`` answered last, if any. It is
        carried with the event and decides nothing."""
        self._answerer: Answerer = answerer or HeuristicAnswerer()
        self._cfg = config or ModelConfig()
        self._second_opinion = second_opinion
        self._serial = count()
        self._last: OrderedDict[tuple[str, int], _Seen] = OrderedDict()
        self._seen: OrderedDict[str, tuple[int, str]] = OrderedDict()
        self._map: OrderedDict[str, _Entry] = OrderedDict()
        self._open: dict[BucketKey, _Bucket] = {}
        self._closed: list[_Bucket] = []
        self._parked: OrderedDict[str, _Parked] = OrderedDict()

    # --- DecisionModel ---------------------------------------------------------------------

    def decide(self, event: RawEvent, now_ms: int) -> Decision:
        self._expire(now_ms)
        if event.event_type == "visual":
            return self._decide_visual(event, now_ms)

        # A raw id the model already knows is a redelivery after a failed store (the gate
        # looks for a stored payload first). Judging it again would call it a duplicate of
        # itself, so it skips the drop and dedupe rules and rejoins a bucket.
        known = self._map.get(event.id)
        retry = known is not None and known.state in ("pending", "published")

        key = (event.app.bundle_id, event.app.pid)
        prev = self._last.get(key)
        digest = _digest(event)
        state = GateState(
            event=event,
            duplicate=not retry and digest in self._seen,
            window_changed=prev is None
            or (prev.title, prev.document, prev.url)
            != (window_title(event), event.window.document, event.window.url),
            text_changed=prev is None or prev.text_digest != _text_digest(event),
        )
        self._remember_window(key, event)

        answers = self._answerer.answer(state, QUESTIONS)
        second = self._second_opinion()
        disposition = answers["disposition"]["choice"]
        if disposition == "drop" and not retry:
            if state.duplicate:
                self._put(event.id, now_ms, "alias", self._seen[digest][1])
                return Drop("duplicate")
            self._put(event.id, now_ms, "dropped")
            return Drop("low_info")

        if not retry:
            self._remember_digest(digest, event.id, now_ms)
        classification = self._classification(answers["label"])
        if disposition == "publish":
            self._put(event.id, now_ms, "published", event.id)
            return Publish(classification, second_opinion=second)

        # A retry of a released member keeps the winner that release promised (a visual may
        # already name it), in a bucket of its own that fresh events cannot join.
        pinned = known.ref if retry and known is not None and known.state == "published" else None
        bucket = self._bucket_for(event, now_ms, pinned)
        bucket.ids.append(event.id)
        bucket.classifications[event.id] = classification
        bucket.second_opinions[event.id] = second
        self._put(event.id, now_ms, "pending")
        return Hold()

    def tick(self, now_ms: int) -> Sequence[Release]:
        self._expire(now_ms)
        releases: list[Release] = []

        due = [k for k, b in self._open.items() if now_ms >= b.opened_ms + self._cfg.window_ms]
        flushing = self._closed + [self._open.pop(k) for k in due]
        self._closed = []
        for bucket in sorted(flushing, key=lambda b: b.serial):
            winner = bucket.pinned if bucket.pinned in bucket.ids else bucket.ids[-1]
            for raw_id in bucket.ids:
                entry = self._map.get(raw_id)
                if entry is not None and entry.state == "pending":
                    entry.state, entry.ref = "published", winner
            releases.append(
                Release(
                    winner_id=winner,
                    held_ids=tuple(bucket.ids),
                    aggregate_count=len(bucket.ids),
                    classification=bucket.classifications[winner],
                    second_opinion=bucket.second_opinions[winner],
                )
            )

        for vid, parked in list(self._parked.items()):
            state, memo_id = self._resolve(parked.related_raw_id)
            if state == "pending" and now_ms < parked.deadline_ms:
                continue
            del self._parked[vid]
            releases.append(
                Release(
                    winner_id=vid,
                    held_ids=(vid,),
                    aggregate_count=1,
                    classification=parked.classification,
                    second_opinion=parked.second_opinion,
                    related_id=memo_id,
                )
            )
        return releases

    # --- introspection (tests, health) ------------------------------------------------------

    def resolve(self, raw_id: str) -> str | None:
        """The published memo id a raw id resolves to, or None (pending, dropped, unknown)."""
        return self._resolve(raw_id)[1]

    @property
    def sizes(self) -> dict[str, int]:
        return {
            "map": len(self._map),
            "dedupe": len(self._seen),
            "last_seen": len(self._last),
            "open_buckets": len(self._open),
            "parked": len(self._parked),
        }

    # --- visual ----------------------------------------------------------------------------

    def _decide_visual(self, event: RawEvent, now_ms: int) -> Decision:
        answers = self._answerer.answer(
            GateState(event, duplicate=False, window_changed=True, text_changed=True), QUESTIONS
        )
        second = self._second_opinion()
        # Visual events are never dropped, deduped or aggregated, whatever the answerer says.
        classification = self._classification(answers["label"])
        if event.related_id is None:
            return Publish(classification, second_opinion=second)
        state, memo_id = self._resolve(event.related_id)
        if state == "pending":
            self._parked[event.id] = _Parked(
                event.related_id, now_ms + self._cfg.park_ms, classification, second
            )
            return Hold()
        return Publish(classification, related_id=memo_id, second_opinion=second)

    # --- state helpers -----------------------------------------------------------------------

    def _resolve(self, raw_id: str) -> tuple[Literal["pending", "terminal"], str | None]:
        entry = self._map.get(raw_id)
        if entry is not None and entry.state == "alias":
            entry = self._map.get(entry.ref or "")
        if entry is None or entry.state in ("dropped", "alias"):  # alias chains: no memo
            return "terminal", None
        if entry.state == "pending":
            return "pending", None
        return "terminal", entry.ref

    def _bucket_for(self, event: RawEvent, now_ms: int, pinned: str | None) -> _Bucket:
        key: BucketKey = (
            ("retry", pinned)
            if pinned
            else (event.app.bundle_id, event.app.pid, window_title(event) or "")
        )
        bucket = self._open.get(key)
        if bucket is not None and now_ms >= bucket.opened_ms + self._cfg.window_ms:
            self._closed.append(self._open.pop(key))  # closed, awaiting tick; a new one opens
            bucket = None
        if bucket is None:
            bucket = self._open[key] = _Bucket(next(self._serial), now_ms, pinned)
        return bucket

    def _put(self, raw_id: str, now_ms: int, state: EntryState, ref: str | None = None) -> None:
        self._map.pop(raw_id, None)
        self._map[raw_id] = _Entry(now_ms, state, ref)
        while len(self._map) > self._cfg.map_max:
            self._map.popitem(last=False)

    def _remember_digest(self, digest: str, raw_id: str, now_ms: int) -> None:
        self._seen[digest] = (now_ms, raw_id)
        while len(self._seen) > self._cfg.dedupe_max:
            self._seen.popitem(last=False)

    def _remember_window(self, key: tuple[str, int], event: RawEvent) -> None:
        self._last.pop(key, None)
        self._last[key] = _Seen(
            window_title(event), event.window.document, event.window.url, _text_digest(event)
        )
        while len(self._last) > self._cfg.last_seen_max:
            self._last.popitem(last=False)

    def _expire(self, now_ms: int) -> None:
        cutoff = now_ms - self._cfg.map_ttl_ms
        while self._map:
            raw_id, entry = next(iter(self._map.items()))
            if entry.at_ms > cutoff:
                break
            del self._map[raw_id]
        cutoff = now_ms - self._cfg.dedupe_ms
        while self._seen and next(iter(self._seen.values()))[0] <= cutoff:
            self._seen.popitem(last=False)

    def _classification(self, answer: Answer) -> Classification:
        return Classification(
            label=answer["choice"],  # type: ignore[arg-type]
            confidence=round(answer["confidence"], 4),
            method=self._answerer.method,
            scores={k: round(v, 4) for k, v in answer["probabilities"].items()},
        )


def window_title(event: RawEvent) -> str | None:
    """The title to compare windows by: a terminal's without its leading spinner glyph."""
    title = event.window.title
    if not title or not (event.adapter.id == "terminal" or event.app.bundle_id in TERMINAL_BUNDLES):
        return title
    return SPINNER_RE.sub("", title)


def _digest(event: RawEvent) -> str:
    parts = [
        event.app.bundle_id,
        window_title(event),
        event.window.url,
        event.text.value if event.text else None,
    ]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _text_digest(event: RawEvent) -> str:
    value = event.text.value if event.text else ""
    return hashlib.sha256(value.encode()).hexdigest()


def heuristic_model(config: ModelConfig | None = None) -> DispositionModel:
    """The v1 gate model: ``DispositionModel`` over ``HeuristicAnswerer``."""
    return DispositionModel(HeuristicAnswerer(), config)
