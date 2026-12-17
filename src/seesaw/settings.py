"""What gate and capture config share: the error type and the range check (K9a).

Every message names the setting, never its value: a value can be anything the owner typed,
including a secret pasted into the wrong place.
"""

from __future__ import annotations

import ipaddress
import math
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_NATS_URL = "nats://127.0.0.1:4222"
"""Loopback by address, not ``localhost`` (DESIGN 9.3)."""
NATS_URL_ENV = "SEESAW_NATS_URL"
MAX_URL_CHARS = 2048


def support_dir() -> Path:
    """Where SeeSaw keeps its files on this Mac (mode 700)."""
    return Path.home() / "Library" / "Application Support" / "SeeSaw"


class ConfigError(ValueError):
    """A missing or invalid setting. The message names the setting, never its value."""


def check_range[N: (int, float)](name: str, value: N, *, lo: N, hi: N) -> N:
    """``value`` if it is finite and within ``lo..hi``, else ``ConfigError`` naming ``name``."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{name} must be finite")
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return value


def check_nats_url(value: object, name: str) -> str:
    """The NATS URL rule every SeeSaw client follows: ``nats://`` or ``tls://``, no
    credentials, and a loopback IP (not ``localhost``). Raises ``ConfigError`` naming
    ``name``, never the value."""
    rule = f"{name} must be a nats:// or tls:// URL with a host"
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS or not value.isprintable():
        raise ConfigError(rule)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise ConfigError(rule) from None
    if "@" in parts.netloc:
        raise ConfigError(f"{name} must not carry credentials (the password comes from env)")
    if parts.scheme not in ("nats", "tls") or not host:
        raise ConfigError(rule)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ConfigError(rule)
    try:  # NFR-S1: this Mac only; loopback by address, not ``localhost`` (DESIGN 9.3)
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ConfigError(f"{name} must name a loopback address (127.0.0.1 or ::1)")
    return value


def resolve_nats_url(arg: str | None, env: Mapping[str, str], file_value: str | None) -> str:
    """Issue #48, the owner's rule: ``--url``, then ``SEESAW_NATS_URL`` (empty counts as
    unset), then the config file's ``[nats] url`` (already checked when the file was read),
    then the default. Only the winning layer is checked; an error names it."""
    if arg is not None:
        return check_nats_url(arg, "--url")
    if env.get(NATS_URL_ENV, ""):
        return check_nats_url(env[NATS_URL_ENV], NATS_URL_ENV)
    if file_value is not None:
        return file_value
    return DEFAULT_NATS_URL
