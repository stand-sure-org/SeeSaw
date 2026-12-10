"""What gate and capture config share: the error type and the range check (K9a).

Every message names the setting, never its value: a value can be anything the owner typed,
including a secret pasted into the wrong place.
"""

from __future__ import annotations

import math


class ConfigError(ValueError):
    """A missing or invalid setting. The message names the setting, never its value."""


def check_range[N: (int, float)](name: str, value: N, *, lo: N, hi: N) -> N:
    """``value`` if it is finite and within ``lo..hi``, else ``ConfigError`` naming ``name``."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{name} must be finite")
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return value
