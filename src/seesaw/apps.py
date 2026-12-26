"""``seesaw apps`` (DESIGN 5.2, A2): the owner's command for the known-apps list.

``set`` is the only writer. It holds an exclusive lock on ``known-apps.lock`` for the whole
read, check, write and rename, so two runs cannot drop each other's entry, and it renames a
finished file into place, so capture never reads half of one. It rewrites the whole file:
comments added by hand are lost.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from seesaw.privacy import known_apps
from seesaw.privacy.denylist import Denylist
from seesaw.privacy.known_apps import KnownApp, KnownApps
from seesaw.settings import ConfigError

LOCK_NAME = "known-apps.lock"
NEW_APP_EVENT = "capture_new_app"
HEADER = "# SeeSaw known apps. Change it with `seesaw apps set`, which rewrites this file.\n"


@dataclass(frozen=True, slots=True)
class Change:
    before: KnownApp | None
    after: KnownApp


def default_log() -> Path:
    """Where the capture LaunchAgent logs (``SEESAW_LOG_FILE`` in its config)."""
    return Path.home() / "Library" / "Logs" / "SeeSaw" / "capture.log"


def current(path: Path) -> KnownApps | None:
    """The list, or None if there never was one. ``ConfigError`` if it is bad or gone."""
    known = known_apps.read(path)
    if known is None:
        known_apps.check_never_seen(path)
    return known


def set_app(
    path: Path, bundle_id: str, *, role: str | None = None, policy: str | None = None
) -> Change:
    """Add or update one entry; what is not given stays. A role given here is the owner's.
    Raises ``ConfigError`` and leaves the file unchanged on any bad value or failure."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _locked(path):
            known = current(path) or KnownApps()
            wanted = bundle_id.casefold()
            before = next((a for a in known.apps if a.bundle_id.casefold() == wanted), None)
            after = before or KnownApp(bundle_id, known_apps.CAPTURE)
            if policy is not None:
                after = replace(after, policy=policy)
            if role is not None:
                after = replace(after, role=known_apps.check_role(role), source=known_apps.OWNER)
            entries = tuple(after if a is before else a for a in known.apps)
            _write(path, KnownApps(entries if before else (*known.apps, after)))
            known_apps.mark_seen(path)
    except OSError as exc:
        raise ConfigError(f"cannot write {path.name} ({type(exc).__name__})") from None
    return Change(before, after)


def render(known: KnownApps) -> str:
    lines = [HEADER + f"version = {known_apps.VERSION}"]
    for app in known.apps:
        lines += ["", f"[apps.{_quoted(app.bundle_id)}]", f"policy = {_quoted(app.policy)}"]
        if app.role:
            lines.append(f"role = {_quoted(app.role)}")
        lines.append(f"source = {_quoted(app.source)}")
    return "\n".join(lines) + "\n"


def new_apps(log: Path, known: KnownApps, denylist: Denylist) -> list[str]:
    """Bundle ids capture reported as new, oldest first, less those with an entry or on the
    denylist now. A line that is not capture's, or whose id is no bundle id, is skipped."""
    rotated = [p for p in log.parent.glob(log.name + ".*") if p.suffix[1:].isdigit()]
    rotated.sort(key=lambda p: int(p.suffix[1:]), reverse=True)
    found: dict[str, str] = {}
    for path in (*rotated, log):
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    app = _reported(line)
                    if app is not None and app not in known and app not in denylist:
                        found.setdefault(app.casefold(), app)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ConfigError(f"cannot read {path.name} ({type(exc).__name__})") from None
    return list(found.values())


def _reported(line: str) -> str | None:
    if NEW_APP_EVENT not in line:
        return None
    try:
        doc = json.loads(line)
    except ValueError:
        return None
    if not isinstance(doc, dict) or doc.get("event") != NEW_APP_EVENT:
        return None
    app = doc.get("bundle_id")
    return app if isinstance(app, str) and known_apps.is_bundle_id(app) else None


def _quoted(value: str) -> str:
    """A TOML basic string: JSON's escaping is a subset of TOML's for printable text."""
    return json.dumps(value, ensure_ascii=False)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    fd = os.open(path.with_name(LOCK_NAME), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the lock


def _write(path: Path, known: KnownApps) -> None:
    text = render(known)
    if known_apps.parse(text) != known:
        raise ConfigError(f"{path.name}: the new list does not read back as intended")
    if len(text.encode()) > known_apps.MAX_FILE_BYTES:
        raise ConfigError(f"{path.name}: the new list is too large")
    fd, name = tempfile.mkstemp(prefix=".known-apps.", suffix=".tmp", dir=path.parent)  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise
