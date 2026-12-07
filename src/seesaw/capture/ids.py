"""ULIDs from the standard library: 48-bit ms time + 80 random bits, Crockford base32.

Ids are only unique, not monotonic within one millisecond; the gate and consumers key on
the id and never order events by it inside a millisecond. A ~10-line encoder avoids adding
``python-ulid`` for K1 (DESIGN 2 lists it; it can replace this without a contract change).
"""

from __future__ import annotations

import secrets

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_MAX_MS = (1 << 48) - 1


def new_ulid(ts_ms: int) -> str:
    if not 0 <= ts_ms <= _MAX_MS:
        raise ValueError(f"timestamp out of ULID range: {ts_ms}")
    n = (ts_ms << 80) | secrets.randbits(80)
    out = []
    for _ in range(26):
        n, r = divmod(n, 32)
        out.append(_CROCKFORD[r])
    return "".join(reversed(out))
