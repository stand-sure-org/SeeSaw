"""Capture configuration: ``~/Library/Application Support/SeeSaw/capture.toml`` (K9a).

The owner's file, mode 600, read with stdlib ``tomllib``. Every section is optional and a
missing file means the defaults. The NATS password never comes from the file: it is read from
``SEESAW_NATS_CAPTURE_PASSWORD`` (a ``password`` key is an unknown key) or, when that is not
set and the caller passes ``fetch`` (the CLI does, K9b), from ``fnox get`` run at the absolute
path in ``[secrets] fnox`` (default ``seesaw.fnox.DEFAULT_FNOX``).

Rules (owner decisions, provisional):

- An unknown key or a bad value is a ``ConfigError`` (the CLI exits 2). The message names the
  key, never the value: a value can be anything, including a secret pasted into the wrong
  place. TOML and UTF-8 errors give only a position.
- Add-only: ``[denylist] extra`` adds to the built-in denylist and ``[browser]
  extra_title_markers`` to the built-in private-window markers; neither can remove a
  built-in entry. An override cannot route a built-in browser to an adapter without the
  private-window check.
- A denylist hot reload (``reload_denylist``) starts from the built-in default every time,
  and on any failure keeps the last good denylist.

What the settings map onto, unchanged: ``service.CaptureConfig`` (limits, crops),
``Denylist.default().with_extra`` and ``default_registry(overrides, browser_title_markers=)``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from seesaw.capture.adapters.browser import CHROMIUM_BUNDLE_IDS, SAFARI_BUNDLE_IDS
from seesaw.capture.adapters.registry import (
    ADAPTER_IDS,
    AdapterRegistry,
    default_registry,
)
from seesaw.capture.build import Limits
from seesaw.capture.crops import CropConfig
from seesaw.capture.service import CaptureConfig
from seesaw.fnox import DEFAULT_FNOX
from seesaw.log import EVENTS, MAX_FIELD_STR, parse_level
from seesaw.nats.accounts import CAPTURE
from seesaw.privacy.denylist import Denylist
from seesaw.settings import (
    NATS_URL_ENV,
    ConfigError,
    check_nats_url,
    check_range,
    resolve_nats_url,
)

log = logging.getLogger(__name__)

LOADED = EVENTS.define(
    4027,
    "capture_config_loaded",
    logging.INFO,
    "capture config: {denylist_extra} denylist additions, {overrides} adapter overrides, "
    "{markers} extra browser markers, crops enabled {crops}",
)
RELOADED = EVENTS.define(
    4028,
    "capture_denylist_reloaded",
    logging.INFO,
    "denylist reloaded: {entries} entries ({extra} from config)",
)
NEEDS_RESTART = EVENTS.define(
    4045,
    "capture_reload_needs_restart",
    logging.WARNING,
    "capture.toml changed {keys}: these apply on restart only (launchctl kickstart -k); "
    "the denylist applied now",
)
CROPS_SWITCHED_OFF = EVENTS.define(
    4046,
    "capture_crops_switched_off",
    logging.WARNING,
    "crops switched off by a reload (crops.enabled = false); turning them on again needs a restart",
)
RELOAD_FAILED = EVENTS.define(
    4029,
    "capture_denylist_reload_failed",
    logging.WARNING,
    "denylist reload failed ({error}: {reason}); keeping the last good denylist",
)

DEFAULT_URL = "nats://127.0.0.1:4222"
"""Loopback by address, not ``localhost`` (DESIGN 9.3)."""
PASSWORD_ENV = CAPTURE.auth_env
FILE_NAME = "capture.toml"
MAX_FILE_BYTES = 64 * 1024
MAX_BUNDLE_ID_CHARS = 255
"""The raw contract's ``app.bundle_id`` limit."""
MAX_DENYLIST_EXTRA = 1024
MAX_MARKERS = 32
MAX_MARKER_CHARS = 64
MAX_URL_CHARS = 2048
HEARTBEAT_ENV = "SEESAW_CAPTURE_HEARTBEAT_S"
"""Issue #48: the environment layer for ``[nats] heartbeat_s``."""
MAX_PATH_CHARS = 1024
_KEY_SHOWN = 64
"""Longest key echoed in a message (a key is named, but never at any length)."""

_DEFAULT_LIMITS = Limits()
_DEFAULT_CROPS = CropConfig()
_LIMIT_KEYS = ("text_bytes", "title_chars", "document_chars", "url_chars")
"""Each 1..its FR-009 default: the owner can lower a limit, never raise it past the default
(which the raw contract and the gate's budget assume)."""
CROP_INTERVAL_S = (1.0, 3600.0)
HEARTBEAT_S = (0.1, 3600.0)

_SCHEMA: Mapping[str, frozenset[str]] = {
    "denylist": frozenset({"extra"}),
    "adapters": frozenset({"overrides"}),
    "browser": frozenset({"extra_title_markers"}),
    "limits": frozenset(_LIMIT_KEYS),
    "crops": frozenset({"enabled", "min_interval_s"}),
    "nats": frozenset({"url", "heartbeat_s"}),
    "secrets": frozenset({"fnox"}),
    "log": frozenset({"level"}),
}
_BUILT_IN_BROWSERS = frozenset(b.casefold() for b in (*CHROMIUM_BUNDLE_IDS, *SAFARI_BUNDLE_IDS))


@dataclass(frozen=True, slots=True)
class NatsSettings:
    url: str = DEFAULT_URL
    heartbeat_s: float = 30.0
    """Capture heartbeat interval on ``seesaw.ops.v1.health.capture`` (AC7.2)."""
    password: str = field(default="", repr=False)
    """From ``SEESAW_NATS_CAPTURE_PASSWORD`` only (``load``); never in the file."""


_DEFAULT_NATS = NatsSettings()


@dataclass(frozen=True, slots=True)
class CaptureSettings:
    """Everything in ``capture.toml``, validated. ``load`` adds the password."""

    denylist_extra: tuple[str, ...] = ()
    adapter_overrides: tuple[tuple[str, str], ...] = ()
    """(bundle id, adapter id) pairs, in file order."""
    browser_title_markers: tuple[str, ...] = ()
    limits: Limits = Limits()  # noqa: RUF009 - frozen dataclass, safe as a default
    crops: CropConfig = CropConfig()  # noqa: RUF009 - frozen dataclass, safe as a default
    nats: NatsSettings = NatsSettings()
    fnox: str | None = None
    """``[secrets] fnox``: the absolute fnox path for the password fetch; None means
    ``seesaw.fnox.DEFAULT_FNOX`` (read when fetching)."""
    log_level: str | None = None
    """``[log] level``, lower case (one of ``seesaw.log.LEVELS``); None means unset. The
    lowest layer: ``--log-level`` and ``SEESAW_LOG_LEVEL`` win (``seesaw.log.resolve_level``).
    Read at start only: change it, then ``launchctl kickstart -k`` capture."""
    overridden: frozenset[str] = frozenset()
    """Issue #48 / PR #53 review: the file keys an argument or the environment overrode at
    ``load``. Editing them in the file changes nothing, even after a restart, so a reload
    never reports them as needing one. Empty for ``read_settings``."""

    def capture_config(self) -> CaptureConfig:
        return CaptureConfig(limits=self.limits, crops=self.crops)

    def denylist(self) -> Denylist:
        """The built-in default plus this file's additions (add-only)."""
        return Denylist.default().with_extra(self.denylist_extra)

    def registry(self) -> AdapterRegistry:
        return default_registry(
            dict(self.adapter_overrides), browser_title_markers=self.browser_title_markers
        )


def default_path() -> Path:
    return Path.home() / "Library" / "Application Support" / "SeeSaw" / FILE_NAME


PasswordFetch = Callable[[str | None], str]
"""Takes ``[secrets] fnox`` (None: the default path), returns the password or raises
``seesaw.fnox.PasswordUnavailable``."""


def load(
    path: Path,
    env: Mapping[str, str],
    *,
    url: str | None = None,
    fetch: PasswordFetch | None = None,
) -> CaptureSettings:
    """``read_settings`` plus the password from ``env`` or, if ``env`` has none, from
    ``fetch`` (after the file is read, so a bad file never runs fnox). Issue #48: ``url``
    (the CLI's ``--url``), then ``SEESAW_NATS_URL``, then ``[nats] url``; and
    ``SEESAW_CAPTURE_HEARTBEAT_S`` over ``[nats] heartbeat_s``. Raises ``ConfigError``
    before anything starts, or whatever ``fetch`` raises (``PasswordUnavailable``)."""
    settings = read_settings(path)
    password = env.get(PASSWORD_ENV, "")
    if not password and fetch is not None:
        password = fetch(settings.fnox)
    if not password:
        raise ConfigError(f"set {PASSWORD_ENV} (e.g. via fnox exec)")
    nats = replace(  # issue #48: arguments, then the environment, then the file
        settings.nats,
        password=password,
        url=resolve_nats_url(url, env, settings.nats.url),
        heartbeat_s=resolve_capture_heartbeat(env, settings.nats.heartbeat_s),
    )
    overridden = {"nats.url"} if url is not None or env.get(NATS_URL_ENV, "") else set()
    if env.get(HEARTBEAT_ENV, ""):
        overridden.add("nats.heartbeat_s")
    settings = replace(settings, nats=nats, overridden=frozenset(overridden))
    LOADED(
        log,
        denylist_extra=len(settings.denylist_extra),
        overrides=len(settings.adapter_overrides),
        markers=len(settings.browser_title_markers),
        crops=settings.crops.enabled,
    )
    return settings


def read_settings(path: Path, *, missing_ok: bool = True) -> CaptureSettings:
    """The file's settings, without the password. A missing file means the defaults (unless
    ``missing_ok`` is False). The file must be a regular file of at most 64 KiB, owned by
    this user, with no group or other access (mode 600 or stricter)."""
    text = _read_text(path, missing_ok=missing_ok)
    return CaptureSettings() if text is None else parse(text)


def restart_keys(started: CaptureSettings, now: CaptureSettings) -> tuple[str, ...]:
    """Issue #44: the settings in ``now`` that differ from those in force since start and
    that a reload does not apply, as ``capture.toml`` key names (never values: a value can
    be a bundle id or a URL). The denylist applies live, and the password is not in the
    file; ``crops.enabled`` is listed either way, and the watcher applies the off direction."""
    pairs = (
        ("adapters.overrides", started.adapter_overrides, now.adapter_overrides),
        ("browser.title_markers", started.browser_title_markers, now.browser_title_markers),
        ("limits", started.limits, now.limits),
        ("crops.enabled", started.crops.enabled, now.crops.enabled),
        ("crops.min_interval_s", started.crops.min_interval_s, now.crops.min_interval_s),
        ("nats.url", started.nats.url, now.nats.url),
        ("nats.heartbeat_s", started.nats.heartbeat_s, now.nats.heartbeat_s),
        ("secrets.fnox", started.fnox, now.fnox),
        ("log.level", started.log_level, now.log_level),
    )
    return tuple(
        key for key, before, after in pairs if before != after and key not in started.overridden
    )


def reload_settings(path: Path, last_good: Denylist) -> tuple[Denylist, CaptureSettings] | None:
    """``reload_denylist``, also returning the file's settings (issue #44: the watcher says
    which of them need a restart). None if the file is missing, unreadable or invalid."""
    try:
        settings = read_settings(path, missing_ok=False)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ConfigError) else "unexpected"
        RELOAD_FAILED(log, error=type(exc).__name__, reason=reason[:MAX_FIELD_STR])
        return None
    denylist = settings.denylist().with_extra(last_good.bundle_ids)
    RELOADED(log, entries=len(denylist.bundle_ids), extra=len(settings.denylist_extra))
    return denylist, settings


def reload_denylist(path: Path, last_good: Denylist) -> tuple[Denylist, bool]:
    """A denylist hot reload: ``(denylist, True)`` = ``last_good`` plus the built-in default
    plus the file's ``[denylist] extra``, or ``(last_good, False)`` if the file is missing,
    unreadable or invalid anywhere. A reload only adds (owner decision 2026-12-10): no file
    can lift a built-in entry or an extra already in force, so a valid but shorter file (an
    editor's empty write mid-save) lifts nothing; removing an extra takes effect on restart,
    through ``load``. Pure: no threads, no observers."""
    reloaded = reload_settings(path, last_good)
    return (last_good, False) if reloaded is None else (reloaded[0], True)


# --- reading ------------------------------------------------------------------------------------


def _read_text(path: Path, *, missing_ok: bool) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # NONBLOCK: a FIFO cannot hang us
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ConfigError(f"{FILE_NAME} is missing") from None
    except OSError as exc:
        raise ConfigError(f"cannot read {FILE_NAME} ({type(exc).__name__})") from None
    try:
        st = os.fstat(fd)  # the file we opened, not whatever the path names by now
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{FILE_NAME} must be a regular file")
        if st.st_mode & 0o077:
            raise ConfigError(f"{FILE_NAME} must be mode 600 (no access for group or others)")
        if st.st_uid != os.getuid():
            raise ConfigError(f"{FILE_NAME} must be owned by the user running capture")
        data = b""
        while len(data) <= MAX_FILE_BYTES and (chunk := os.read(fd, MAX_FILE_BYTES + 1)):
            data += chunk
    except OSError as exc:
        raise ConfigError(f"cannot read {FILE_NAME} ({type(exc).__name__})") from None
    finally:
        os.close(fd)
    if len(data) > MAX_FILE_BYTES:
        raise ConfigError(f"{FILE_NAME} is larger than {MAX_FILE_BYTES // 1024} KiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{FILE_NAME} is not UTF-8") from None


def parse(text: str) -> CaptureSettings:
    """Validate a ``capture.toml`` document (no file checks, no password)."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        m = re.search(r"line (\d+), column (\d+)", str(exc))
        where = f" (line {m[1]}, column {m[2]})" if m else ""
        raise ConfigError(f"{FILE_NAME} is not valid TOML{where}") from None
    _known(doc, frozenset(_SCHEMA), "")
    sections: dict[str, dict[str, Any]] = {}
    for name in _SCHEMA:
        table = doc.get(name, {})
        if not isinstance(table, dict):
            raise ConfigError(f"{name} must be a table")
        _known(table, _SCHEMA[name], f"{name}.")
        sections[name] = table
    limits = sections["limits"]
    crops = sections["crops"]
    nats = sections["nats"]
    fnox = sections["secrets"].get("fnox")
    level = sections["log"].get("level")
    return CaptureSettings(
        denylist_extra=_strings(
            sections["denylist"].get("extra", []),
            "denylist.extra",
            max_items=MAX_DENYLIST_EXTRA,
            max_chars=MAX_BUNDLE_ID_CHARS,
        ),
        adapter_overrides=_overrides(sections["adapters"].get("overrides", {})),
        browser_title_markers=_strings(
            sections["browser"].get("extra_title_markers", []),
            "browser.extra_title_markers",
            max_items=MAX_MARKERS,
            max_chars=MAX_MARKER_CHARS,
        ),
        limits=Limits(
            **{
                k: _int(limits, k, "limits.", getattr(_DEFAULT_LIMITS, k), lo=1)
                for k in _LIMIT_KEYS
            }
        ),
        crops=CropConfig(
            enabled=_bool(crops, "enabled", "crops.", _DEFAULT_CROPS.enabled),
            min_interval_s=_float(
                crops, "min_interval_s", "crops.", _DEFAULT_CROPS.min_interval_s, CROP_INTERVAL_S
            ),
        ),
        nats=NatsSettings(
            url=_url(nats["url"], "nats.url") if "url" in nats else DEFAULT_URL,
            heartbeat_s=_float(
                nats, "heartbeat_s", "nats.", _DEFAULT_NATS.heartbeat_s, HEARTBEAT_S
            ),
        ),
        fnox=None if fnox is None else _abs_path(fnox, "secrets.fnox"),
        log_level=None if level is None else _log_level(level),
    )


def render(settings: CaptureSettings) -> str:
    """``settings`` as a ``capture.toml`` that ``parse`` reads back equal (never the
    password). For the install script (K9b) and the round-trip test."""
    s = settings
    lines = [
        "[denylist]",
        f"extra = {_toml_list(s.denylist_extra)}",
        "",
        "[adapters.overrides]",
        *(f"{_toml_str(b)} = {_toml_str(a)}" for b, a in s.adapter_overrides),
        "",
        "[browser]",
        f"extra_title_markers = {_toml_list(s.browser_title_markers)}",
        "",
        "[limits]",
        *(f"{k} = {getattr(s.limits, k)}" for k in _LIMIT_KEYS),
        "",
        "[crops]",
        f"enabled = {'true' if s.crops.enabled else 'false'}",
        f"min_interval_s = {float(s.crops.min_interval_s)!r}",
        "",
        "[nats]",
        f"url = {_toml_str(s.nats.url)}",
        f"heartbeat_s = {float(s.nats.heartbeat_s)!r}",
        "",
        "[secrets]",
        "# The password is SEESAW_NATS_CAPTURE_PASSWORD, or `fnox get` of it at this path.",
        f"fnox = {_toml_str(s.fnox)}" if s.fnox else f"# fnox = {_toml_str(DEFAULT_FNOX)}",
        "",
        "[log]",
        "# debug, info, warning or error; SEESAW_LOG_LEVEL and --log-level win over this.",
        f"level = {_toml_str(s.log_level)}" if s.log_level else '# level = "info"',
    ]
    return "\n".join(lines) + "\n"


def create_default(path: Path) -> bool:
    """Create ``path`` with the default settings (``crops.enabled`` false), mode 600, and
    its directory mode 700 if missing; True if created. Never overwrites and never follows
    a symlink: an existing entry of any kind is left alone (False). For the install script
    (``seesaw init-config``, K9b)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return False
    header = "# SeeSaw capture configuration (created by seesaw init-config). Keep it mode 600.\n\n"
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)  # whatever the umask
        f.write(header + render(CaptureSettings()))
    return True


# --- validators (messages name the key, never the value) ---------------------------------------


def _shown(key: str) -> str:
    cut = "".join(c if c.isprintable() else "?" for c in key[:_KEY_SHOWN])
    return cut + ("..." if len(key) > _KEY_SHOWN else "")


def _known(table: Mapping[str, Any], allowed: frozenset[str], prefix: str) -> None:
    for key in table:
        if key not in allowed:
            hint = f" (the password comes from {PASSWORD_ENV} only)" if key == "password" else ""
            raise ConfigError(f"unknown key '{prefix}{_shown(key)}'{hint}")


def _text_ok(value: str, max_chars: int) -> bool:
    return bool(value.strip()) and len(value) <= max_chars and value.isprintable()


def _strings(value: object, name: str, *, max_items: int, max_chars: int) -> tuple[str, ...]:
    rule = f"{name} must be a list of at most {max_items} non-empty strings of at most "
    rule += f"{max_chars} printable characters"
    if not isinstance(value, list) or len(value) > max_items:
        raise ConfigError(rule)
    for item in value:
        if not isinstance(item, str) or not _text_ok(item, max_chars):
            raise ConfigError(rule)
    return tuple(item.strip() for item in value)


def _overrides(value: object) -> tuple[tuple[str, str], ...]:
    name = "adapters.overrides"
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a table")
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for bundle_id, adapter_id in value.items():
        if isinstance(adapter_id, dict):
            raise ConfigError(
                f'{name}: quote each bundle id, e.g. "com.example.App" = "browser" '
                "(an unquoted dotted key is read as nested tables)"
            )
        if not _text_ok(bundle_id, MAX_BUNDLE_ID_CHARS):
            raise ConfigError(f"{name} has a key that is not a bundle id")
        key = f'{name}."{_shown(bundle_id)}"'
        if not isinstance(adapter_id, str) or adapter_id not in ADAPTER_IDS:
            raise ConfigError(f"{key} names an unknown adapter (one of {sorted(ADAPTER_IDS)})")
        folded = bundle_id.strip().casefold()
        if folded in seen:
            raise ConfigError(f"{name} repeats {key} (bundle ids are case-insensitive)")
        seen.add(folded)
        if folded in _BUILT_IN_BROWSERS:  # PR #38 review: Chrome -> safari loses its markers
            raise ConfigError(
                f"{key}: a built-in browser cannot be re-routed (its adapter holds its "
                "private-window markers)"
            )
        out.append((bundle_id.strip(), adapter_id))
    return tuple(out)


def _int(table: Mapping[str, Any], key: str, prefix: str, default: int, *, lo: int) -> int:
    """At least ``lo``, at most ``default`` (a limit can be lowered, never raised)."""
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{prefix}{key} must be an integer")
    return check_range(f"{prefix}{key}", value, lo=lo, hi=default)


def _float(
    table: Mapping[str, Any],
    key: str,
    prefix: str,
    default: float,
    bounds: tuple[float, float],
) -> float:
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{prefix}{key} must be a number")
    return check_range(f"{prefix}{key}", float(value), lo=bounds[0], hi=bounds[1])


def _bool(table: Mapping[str, Any], key: str, prefix: str, default: bool) -> bool:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, bool):
        raise ConfigError(f"{prefix}{key} must be true or false")
    return value


def _log_level(value: object) -> str:
    try:
        level = parse_level(value, "log.level")
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    return logging.getLevelName(level).casefold()


def check_url(value: object, name: str = "--url") -> str:
    """The NATS URL rule every SeeSaw client follows: ``nats://`` or ``tls://``, no
    credentials, and a loopback IP (not ``localhost``). Raises ``ConfigError``."""
    return _url(value, name)


def resolve_capture_heartbeat(env: Mapping[str, str], file_value: float) -> float:
    """``SEESAW_CAPTURE_HEARTBEAT_S`` (empty counts as unset) over the file's value."""
    raw = env.get(HEARTBEAT_ENV, "")
    if not raw:
        return file_value
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{HEARTBEAT_ENV} must be a number of seconds") from None
    return check_range(HEARTBEAT_ENV, value, lo=HEARTBEAT_S[0], hi=HEARTBEAT_S[1])


def _url(value: object, name: str) -> str:
    return check_nats_url(value, name)


def _abs_path(value: object, name: str) -> str:
    rule = f"{name} must be an absolute path of at most {MAX_PATH_CHARS} printable characters"
    if not isinstance(value, str) or not value.isprintable() or len(value) > MAX_PATH_CHARS:
        raise ConfigError(rule)
    if not value.startswith("/"):
        raise ConfigError(rule)
    return value


def _toml_str(value: str) -> str:
    """A TOML basic string: JSON's escaping is a subset of TOML's for printable text."""
    return json.dumps(value, ensure_ascii=False)


def _toml_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"
