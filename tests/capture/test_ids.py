"""Event ids: ULIDs from the standard library (no python-ulid dependency needed in K1)."""

from __future__ import annotations

import re

from seesaw.capture.ids import new_ulid
from seesaw.contracts.models import ULID_PATTERN

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _time_part(ts_ms: int) -> str:
    out = ""
    for _ in range(10):
        ts_ms, r = divmod(ts_ms, 32)
        out = _CROCKFORD[r] + out
    return out


def test_matches_the_contract_pattern_and_encodes_the_time() -> None:
    ts = 1796290000123
    ulid = new_ulid(ts)
    assert re.fullmatch(ULID_PATTERN, ulid)
    assert ulid[:10] == _time_part(ts)


def test_ids_are_unique_and_sort_by_time() -> None:
    ids = [new_ulid(1796290000000 + i) for i in range(200)]
    assert len(set(ids)) == 200
    assert ids == sorted(ids)
    same_ms = {new_ulid(1796290000000) for _ in range(1000)}
    assert len(same_ms) == 1000
