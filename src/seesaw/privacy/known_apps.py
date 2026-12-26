"""The known-apps list (D9, DESIGN 5.2): ``known-apps.toml``, one entry per bundle id.

Each entry has a policy (``capture`` or ``ignore``), and optionally a role (what the app is
for) and where the role came from. Capture turns every ``ignore`` into a denylist entry, so
the checks that keep a denylisted app from being observed or read cover it too. An entry can
never lift the denylist. The gate never imports this module.

The file is the owner's: mode 600, a regular file, not a symlink. Every error names the key,
never a role. A list that was read before and is now gone is an error, because starting
without it would capture the apps the owner chose to ignore; ``known-apps.seen`` beside it
tells that case from a list that was never made.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from seesaw.settings import ConfigError, read_owner_file, shown_key, toml_error

FILE_NAME = "known-apps.toml"
MARKER_NAME = "known-apps.seen"
VERSION = 1
CAPTURE = "capture"
IGNORE = "ignore"
OWNER = "owner"
POLICIES = frozenset({CAPTURE, IGNORE})
SOURCES = frozenset({OWNER, "builtin", "model"})
MAX_APPS = 1024
MAX_ROLE_CHARS = 60
MAX_FILE_BYTES = 256 * 1024
_BUNDLE_ID = re.compile(r"[A-Za-z0-9._-]{1,255}")
"""255: the raw contract's ``app.bundle_id`` limit."""
_ENTRY_KEYS = frozenset({"role", "policy", "source"})


@dataclass(frozen=True, slots=True)
class KnownApp:
    bundle_id: str
    policy: str
    role: str = ""
    """What the app is for; empty if the entry has none."""
    source: str = OWNER
    """Where the role came from. Only the owner sets a policy (FR-029)."""


@dataclass(frozen=True, slots=True)
class KnownApps:
    apps: tuple[KnownApp, ...] = ()
    folded: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "folded", frozenset(a.bundle_id.casefold() for a in self.apps))

    @property
    def ignored(self) -> tuple[str, ...]:
        return tuple(a.bundle_id for a in self.apps if a.policy == IGNORE)

    def __contains__(self, bundle_id: object) -> bool:
        return isinstance(bundle_id, str) and bundle_id.strip().casefold() in self.folded


def is_bundle_id(value: str) -> bool:
    return _BUNDLE_ID.fullmatch(value) is not None


def parse(text: str) -> KnownApps:
    """Validate a ``known-apps.toml`` document (no file checks)."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise toml_error(FILE_NAME, exc) from None
    version = doc.get("version", VERSION)
    if type(version) is not int or version != VERSION:
        raise ConfigError(f"{FILE_NAME}: version must be {VERSION}, the only one this SeeSaw reads")
    _known(doc, frozenset({"version", "apps"}), "")
    apps = doc.get("apps", {})
    if not isinstance(apps, dict):
        raise ConfigError(f"{FILE_NAME}: apps must be a table")
    if len(apps) > MAX_APPS:
        raise ConfigError(f"{FILE_NAME}: at most {MAX_APPS} apps")
    seen: set[str] = set()
    out: list[KnownApp] = []
    for bundle_id, table in apps.items():
        app = _entry(bundle_id, table)
        folded = bundle_id.casefold()
        if folded in seen:
            raise ConfigError(
                f'{FILE_NAME} repeats apps."{shown_key(bundle_id)}" '
                "(bundle ids are case-insensitive)"
            )
        seen.add(folded)
        out.append(app)
    return KnownApps(tuple(out))


def read(path: Path) -> KnownApps | None:
    """The list at ``path``, or None if there is no file. Raises ``ConfigError``."""
    text = read_owner_file(
        path, FILE_NAME, max_bytes=MAX_FILE_BYTES, missing_ok=True, follow_symlinks=False
    )
    return None if text is None else parse(text)


def load(path: Path) -> KnownApps:
    """The list for a start: ``read``, plus the marker. Raises ``ConfigError`` if the list
    is bad, or was read before and is gone."""
    known = read(path)
    if known is None:
        check_never_seen(path)
        return KnownApps()
    mark_seen(path)
    return known


def check_never_seen(path: Path) -> None:
    """For a missing list: ``ConfigError`` if the marker says there was one."""
    marker = path.with_name(MARKER_NAME)
    if os.path.lexists(marker):
        raise ConfigError(
            f"{FILE_NAME} was there before and is missing at {path}. Restore it, or delete "
            f"{MARKER_NAME} beside it to start with no list (apps it ignored are then captured)"
        )


def mark_seen(path: Path) -> None:
    """Leave the empty, mode 600 marker beside ``path`` if there is none."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(path.with_name(MARKER_NAME), flags, 0o600)
    except FileExistsError:
        return
    except OSError as exc:
        raise ConfigError(f"cannot write the marker {MARKER_NAME} ({type(exc).__name__})") from None
    os.close(fd)


def _entry(bundle_id: str, table: object) -> KnownApp:
    if not is_bundle_id(bundle_id):
        raise ConfigError(f"{FILE_NAME}: apps has a key that is not a bundle id")
    key = f'apps."{shown_key(bundle_id)}"'
    if not isinstance(table, dict):
        raise ConfigError(f"{FILE_NAME}: {key} must be a table")
    if any(isinstance(v, dict) for v in table.values()):
        raise ConfigError(
            f'{FILE_NAME}: {key}: quote each bundle id, e.g. [apps."com.example.App"] '
            "(an unquoted dotted key is read as nested tables)"
        )
    _known(table, _ENTRY_KEYS, f"{key}.")
    return KnownApp(
        bundle_id,
        policy=_choice(table.get("policy"), f"{key}.policy", POLICIES),
        role=check_role(table["role"], f"{key}.role") if "role" in table else "",
        source=_choice(table.get("source", OWNER), f"{key}.source", SOURCES),
    )


def _known(table: Mapping[str, Any], allowed: frozenset[str], prefix: str) -> None:
    for key in table:
        if key not in allowed:
            raise ConfigError(f"{FILE_NAME}: unknown key '{prefix}{shown_key(key)}'")


def _choice(value: object, name: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ConfigError(f"{FILE_NAME}: {name} must be one of {', '.join(sorted(allowed))}")
    return value


def check_role(value: object, name: str = "role") -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_ROLE_CHARS
        or not value.isprintable()
    ):
        raise ConfigError(f"{FILE_NAME}: {name} must be 1 to {MAX_ROLE_CHARS} characters, one line")
    return value
