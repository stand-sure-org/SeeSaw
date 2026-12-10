"""A bounded ``fnox get NAME`` (K9b, owner decision 1, 2026-12-10, provisional).

The capture LaunchAgent's program is the app bundle's own executable, so that the bundle stays
the responsible process for its TCC grants: no ``fnox exec`` wrapper. When
``SEESAW_NATS_CAPTURE_PASSWORD`` is not in the environment, capture runs ``fnox get`` itself.
``seesaw doctor`` uses the same call, from the same working directory, to check that path.

Bounds: an absolute fnox path (``capture.toml`` ``[secrets] fnox``, default
``DEFAULT_FNOX``), no shell, stdin closed, a timeout, a size cap, and the output captured and
returned, never logged. A failure is a ``PasswordUnavailable`` whose ``cause`` names only the
kind of failure: never fnox's output or its stderr (it could echo a value).

fnox finds the secrets in its global config (``~/.config/fnox/config.toml``, DESIGN 9.2)
through ``HOME``, which launchd sets. It runs from ``/`` (launchd's default working
directory) so that no ``fnox.toml`` on the way up from some other directory (such as
``~/fnox.toml``) can shadow the global config: verified 2026-12-10 with fnox 1.52.0 from ``/``
with only HOME, USER and PATH set.
"""

from __future__ import annotations

import os
import re
import subprocess

DEFAULT_FNOX = "/opt/homebrew/bin/fnox"
FETCH_TIMEOUT_S = 5.0
MAX_SECRET_BYTES = 4096
_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,127}")


class PasswordUnavailable(Exception):
    """``cause`` is a fixed word or an exception type name; never a value."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def fnox_get(name: str, *, fnox: str, timeout_s: float = FETCH_TIMEOUT_S, cwd: str = "/") -> str:
    """The value of secret ``name`` from ``fnox get``, without its trailing newline."""
    if not _NAME.fullmatch(name):
        raise ValueError("a secret name is upper case letters, digits and underscores")
    if not os.path.isabs(fnox):
        raise PasswordUnavailable("FnoxPathNotAbsolute")
    try:
        done = subprocess.run(  # noqa: S603 - absolute path, fixed arguments, no shell
            [fnox, "get", name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PasswordUnavailable("TimeoutExpired") from None
    except OSError as exc:
        raise PasswordUnavailable(type(exc).__name__) from None
    if done.returncode != 0:
        raise PasswordUnavailable("FnoxFailed")
    out = done.stdout
    if len(out) > MAX_SECRET_BYTES:
        raise PasswordUnavailable("FnoxOutputInvalid")
    try:
        value = out.decode("utf-8").removesuffix("\n").removesuffix("\r")
    except UnicodeDecodeError:
        raise PasswordUnavailable("FnoxOutputInvalid") from None
    if not value or "\n" in value or "\r" in value:
        raise PasswordUnavailable("FnoxOutputInvalid")
    return value
