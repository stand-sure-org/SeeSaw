"""PLAN G2 cases (a)-(i) end to end: GateService + the heuristic model + in-memory ports.

Driven through the gate (not the model alone) so a Hold/Release mismatch shows up as
``release_missing`` or a stranded hold, and the payload/memo invariants are checked.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

from gate_fakes import (
    FakeClock,
    FakeCrops,
    FakePublisher,
    FakeScrubber,
    FakeStore,
    Journal,
    assert_ordered,
    delivery,
    raw_event,
    ulid,
)

from seesaw.contracts.models import Crop, RawEvent
from seesaw.gate.model import ModelConfig, heuristic_model
from seesaw.gate.service import GateService

T0 = 1796290000000


class G2:
    def __init__(self, config: ModelConfig | None = None) -> None:
        self.journal = Journal()
        self.clock = FakeClock(now=T0)
        self.model = heuristic_model(config)
        self.store = FakeStore(self.journal)
        self.publisher = FakePublisher(self.journal)
        self.crops = FakeCrops()
        self.gate = GateService(
            model=self.model,
            store=self.store,
            publisher=self.publisher,
            scrubber=FakeScrubber(),
            crops=self.crops,
            clock=self.clock,
        )
        self._seq = itertools.count(1)
        self.published_at: dict[str, int] = {}

    async def send(self, t_ms: int, doc: dict[str, Any], delivered: int = 1) -> None:
        self.clock.now = T0 + t_ms
        if doc["crop_ref"]:
            self.crops.crops[doc["crop_ref"]] = Crop(
                ref=doc["crop_ref"], mime="image/jpeg", width=800, height=600, bytes=40_000
            )
        await self.gate.handle(
            delivery(self.journal, doc, seq=next(self._seq), delivered=delivered)
        )
        self._note()

    async def tick(self, t_ms: int) -> None:
        self.clock.now = T0 + t_ms
        await self.gate.tick()
        self._note()

    async def ticks(self, until_ms: int, step_ms: int = 1000, start_ms: int = 0) -> None:
        for t in range(start_ms, until_ms + 1, step_ms):
            await self.tick(t)

    def _note(self) -> None:
        for memo in self.publisher.memos():
            self.published_at.setdefault(memo["id"], self.clock.now - T0)

    def memo(self, n: int) -> dict[str, Any]:
        (m,) = [m for m in self.publisher.memos() if m["id"] == ulid(n)]
        return m

    def memo_ids(self) -> list[str]:
        return [m["id"] for m in self.publisher.memos()]

    def payload(self, n: int) -> dict[str, Any]:
        return json.loads(self.store.data[ulid(n)])

    def assert_clean(self) -> None:
        """Every hold released, nothing missing, ordering invariants, one memo per id."""
        assert self.gate.held == 0
        assert self.gate.counters["release_missing"] == 0
        assert self.gate.counters["retry"] == 0
        assert_ordered(self.journal)
        ids = self.memo_ids()
        assert len(ids) == len(set(ids))
        for memo in self.publisher.memos():
            payload = json.loads(self.store.data[memo["id"]])
            assert memo["related_id"] == payload["lineage"]["related_id"]


def t_ev(n: int, t_ms: int, **kw: Any) -> dict[str, Any]:
    kw.setdefault("text", f"step {n}: compiled the gate module without warnings")
    kw.setdefault("title", "npm test")
    return raw_event(n, ts_ms=T0 + t_ms, **kw)


def v_ev(n: int, t_ms: int, related: int | None, **kw: Any) -> dict[str, Any]:
    kw.setdefault("title", "npm test")
    return raw_event(
        n,
        ts_ms=T0 + t_ms,
        event_type="visual",
        text=None,
        related_id=None if related is None else ulid(related),
        **kw,
    )


async def test_a_text_then_visual_for_the_same_window() -> None:
    g = G2()
    await g.send(0, t_ev(1, 0))
    await g.send(1000, v_ev(2, 1000, related=1))
    await g.ticks(6000)
    t, v = g.memo(1), g.memo(2)
    assert g.memo_ids() == [ulid(1), ulid(2)]
    assert v["has_crop"] is True
    assert v["classification"] == "visual_only"
    assert v["related_id"] == ulid(1)
    assert g.payload(2)["lineage"]["related_id"] == ulid(1)
    assert t["has_crop"] is False
    assert t["related_id"] is None
    g.assert_clean()


async def test_b_visual_alone_is_published_at_once() -> None:
    g = G2()
    await g.send(0, v_ev(1, 0, related=None))
    assert g.memo(1)["related_id"] is None
    assert g.published_at[ulid(1)] == 0
    g.assert_clean()


async def test_c_two_visuals_for_one_window_are_not_deduped() -> None:
    g = G2()
    await g.send(0, v_ev(1, 0, related=None))
    await g.send(2000, v_ev(2, 2000, related=None))
    assert g.memo_ids() == [ulid(1), ulid(2)]
    assert g.gate.counters["drop_duplicate"] == 0
    g.assert_clean()


async def test_d_visual_related_to_a_dropped_event_has_null_related_id() -> None:
    g = G2()
    await g.send(0, t_ev(1, 0, text="ok"))
    await g.send(1000, v_ev(2, 1000, related=1))
    assert g.gate.counters["drop_low_info"] == 1
    assert g.memo_ids() == [ulid(2)]
    assert g.memo(2)["related_id"] is None
    g.assert_clean()


async def test_e_parked_visual_resolves_to_the_aggregate_winner() -> None:
    g = G2()
    await g.send(0, t_ev(1, 0))
    await g.send(1000, v_ev(2, 1000, related=1))
    await g.send(3000, t_ev(3, 3000))
    await g.ticks(6000)
    assert g.memo_ids() == [ulid(3), ulid(2)]
    assert g.memo(3)["aggregate_count"] == 2
    assert g.memo(2)["related_id"] == ulid(3)
    assert g.published_at[ulid(2)] <= g.published_at[ulid(3)] + 1000
    g.assert_clean()


async def test_f_lone_text_flushes_at_five_seconds_and_names_the_visual() -> None:
    g = G2()
    await g.send(0, t_ev(1, 0))
    await g.send(1000, v_ev(2, 1000, related=1))
    await g.ticks(4000)
    assert g.memo_ids() == []
    await g.tick(5000)
    assert g.memo(2)["related_id"] == ulid(1)
    assert g.published_at[ulid(1)] == 5000
    g.assert_clean()


async def test_g_visual_whose_bucket_never_flushes_in_time_gets_null() -> None:
    g = G2(ModelConfig(window_ms=10_000))  # a bucket that outlives the 6 s park
    await g.send(0, t_ev(1, 0))
    await g.send(1000, v_ev(2, 1000, related=1))
    await g.ticks(11_000)
    assert g.published_at[ulid(2)] == 7000
    assert g.memo(2)["related_id"] is None
    assert g.published_at[ulid(1)] == 10_000
    g.assert_clean()


async def test_h_map_bound() -> None:
    m = heuristic_model()
    for i in range(4097):
        m.decide(RawEvent.model_validate(t_ev(i, 0, title=f"w{i}")), T0)
    m.tick(T0 + 5000)
    assert m.sizes["map"] == 4096
    assert m.resolve(ulid(0)) is None


async def test_i_steady_burst_gives_one_memo_per_fixed_window() -> None:
    g = G2()
    times = list(range(0, 18_001, 2000))  # T at 0, 2, ..., 18 s
    pending = {t: t_ev(t // 1000 + 1, t) for t in times}
    for now in range(0, 24_001, 1000):
        if now in pending:
            await g.send(now, pending[now])
        if now == 1000:
            await g.send(1000, v_ev(100, 1000, related=1))  # related to the T at 0 s
        await g.tick(now)
    text_memos = [m for m in g.publisher.memos() if m["classification"] != "visual_only"]
    assert [m["id"] for m in text_memos] == [ulid(5), ulid(11), ulid(17), ulid(19)]
    assert [m["aggregate_count"] for m in text_memos] == [3, 3, 3, 1]
    assert [g.published_at[m["id"]] for m in text_memos] == [5000, 11_000, 17_000, 23_000]
    assert g.memo(100)["related_id"] == ulid(5)
    assert g.published_at[ulid(100)] <= 1000 + 6000
    g.assert_clean()


# --- beyond the lettered cases -------------------------------------------------------------


async def test_repeat_within_thirty_seconds_is_dropped_as_duplicate() -> None:
    g = G2()
    same = "FAIL src/auth.test.ts Expected 200 received 500"
    await g.send(0, t_ev(1, 0, text=same))
    await g.ticks(5000)
    await g.send(10_000, t_ev(2, 10_000, text=same))
    await g.send(31_000, t_ev(3, 31_000, text=same))
    await g.ticks(37_000, start_ms=31_000)
    assert g.gate.counters["drop_duplicate"] == 1
    assert g.memo_ids() == [ulid(1), ulid(3)]
    assert g.memo(1)["classification"] == "error_output"
    g.assert_clean()


async def test_redelivery_after_a_failed_store_is_published_once() -> None:
    g = G2()
    g.store.fail_create = True
    await g.send(0, t_ev(1, 0))
    await g.tick(5000)
    assert g.gate.counters["retry"] == 1
    assert g.journal.ops(ulid(1)) == ["nak:2"]
    g.store.fail_create = False
    await g.send(7000, t_ev(1, 0), delivered=2)
    await g.ticks(12_000, start_ms=8000)
    assert g.memo_ids() == [ulid(1)]
    assert g.gate.counters["drop_duplicate"] == 0
    assert g.gate.held == 0
    assert_ordered(g.journal)


async def test_every_delivery_is_settled_exactly_once() -> None:
    g = G2()
    await g.send(0, t_ev(1, 0))
    await g.send(500, t_ev(2, 500, text="ok"))
    await g.send(800, t_ev(3, 800))
    await g.send(900, v_ev(4, 900, related=2))
    await g.send(1000, v_ev(5, 1000, related=3))
    await g.ticks(7000)
    for n in range(1, 6):
        assert g.journal.ops(ulid(n)).count("ack") == 1, n
    g.assert_clean()


async def test_redacted_url_event_is_published_without_retries() -> None:
    g = G2()
    url = "https://[REDACTED:github-pat]@github.com/o/r/blob/main/a.py"
    await g.send(0, t_ev(1, 0, adapter="browser", bundle_id="com.google.Chrome", url=url))
    await g.ticks(5000)
    assert g.memo_ids() == [ulid(1)]
    g.assert_clean()


async def test_failed_release_keeps_its_promised_winner() -> None:
    """A visual resolved during a failed release must name an id that does get a memo."""
    g = G2()
    for n, t in ((1, 0), (2, 1000), (3, 2000)):
        await g.send(t, t_ev(n, t))
    g.store.fail_create = True
    await g.tick(5000)
    g.store.fail_create = False
    await g.send(6000, v_ev(100, 6000, related=1))
    for n, t in ((3, 2000), (1, 0), (2, 1000)):  # redelivery order is not raw order
        await g.send(7000, t_ev(n, t), delivered=2)
    await g.send(8000, t_ev(4, 8000))
    await g.ticks(20_000, start_ms=9000)
    assert g.memo(100)["related_id"] == ulid(3)
    assert g.memo_ids() == [ulid(100), ulid(3), ulid(4)]  # the fresh event is not absorbed
    assert g.memo(3)["aggregate_count"] == 3
    assert g.gate.held == 0
    assert g.gate.counters["release_missing"] == 0
    assert_ordered(g.journal)
