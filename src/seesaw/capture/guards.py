"""The real secure-input and secure-field guards (K7; DESIGN 4 "K7 as built").

Both are the predicates ``CaptureService`` takes (``ports.SecureInput``/``SecureField``).
The service runs them, in order, before and after each extraction, and treats a guard that
raises as up (fail closed: the frame drops under the guard's reason and ``guard_error`` is
counted too).

- **Secure input** (``CarbonSecureInput``): ``IsSecureEventInputEnabled()`` from Carbon,
  through ctypes. The library is loaded when the predicate is made, never at module import,
  so Linux CI collects and runs everything. If the load failed, every call raises; so does
  a call that fails. A raise is "up", so a Mac where the call cannot be made captures
  nothing rather than capturing blind. ``kCGSSessionSecureInputPID`` (which process holds
  secure input) is read for the log only, on an off-to-on change; no decision depends on it.
- **Secure field** (``focus_is_secure``): the focused element is an ``AXSecureTextField``
  (role or subrole). A focus, role or subrole read that got no answer (``TIMED_OUT``) counts
  as secure. The reader it is given is a fresh one from the frame (the service hands each
  guard its own; only the guard after the extraction gets the closing reserve), and the real
  reader reads role and subrole before it hands out a node, so a secure field's value never
  crosses IPC (K5 guard). The service counts a guard that is up only because its reads got
  no answer by cause (``ax_timeout``/``ax_budget``/``ax_error``, K6), never as
  ``secure_field``: that counter means a secure field was seen.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from seesaw.capture.adapters.base import is_secure
from seesaw.capture.ports import TIMED_OUT, AxReader
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

CARBON = "/System/Library/Frameworks/Carbon.framework/Carbon"
SECURE_INPUT_PID_KEY = "kCGSSessionSecureInputPID"

SECURE_INPUT_ON = EVENTS.define(
    4018,
    "capture_secure_input_on",
    logging.INFO,
    "secure event input is on (held by pid {holder}): frames drop as secure_input",
)
"""Logged once per off-to-on change. ``holder`` is diagnostic only (None if unknown)."""
SECURE_INPUT_OFF = EVENTS.define(
    4019,
    "capture_secure_input_off",
    logging.INFO,
    "secure event input is off",
)
SECURE_INPUT_UNAVAILABLE = EVENTS.define(
    4020,
    "capture_secure_input_unavailable",
    logging.ERROR,
    "IsSecureEventInputEnabled could not be loaded ({error}): every frame drops as secure_input",
)


class SecureInputUnavailable(RuntimeError):
    """``IsSecureEventInputEnabled`` could not be loaded; the guard counts it as up."""


def secure_input_holder() -> int | None:
    """The pid holding secure event input (``kCGSSessionSecureInputPID`` in the session
    dictionary), or None. Diagnostic only: best effort, never raises, imports Quartz lazily.
    No guard decision may depend on it."""
    try:
        import Quartz  # type: ignore[import-not-found]

        session = Quartz.CGSessionCopyCurrentDictionary()
        if session is None:
            return None
        value = session.get(SECURE_INPUT_PID_KEY)
        if value is None or isinstance(value, bool):
            return None
        pid = int(value)
    except Exception:
        return None
    return pid if pid > 0 else None


class CarbonSecureInput:
    """``ports.SecureInput`` over ``IsSecureEventInputEnabled()`` (Carbon, via ctypes).

    ``load`` (default ``ctypes.CDLL``) and ``path`` are injectable for tests. The load
    happens here, once; a failure is kept and re-raised by every call, so the predicate
    raises and the service drops the frame (fail closed). The answer is never cached."""

    def __init__(
        self,
        *,
        load: Callable[[str], Any] | None = None,
        path: str = CARBON,
        holder: Callable[[], int | None] = secure_input_holder,
    ) -> None:
        self._holder = holder
        self._fn: Callable[[], object] | None = None
        self._load_error: Exception | None = None
        self._on: bool | None = None
        try:
            import ctypes

            lib = (load or ctypes.CDLL)(path)
            fn = lib.IsSecureEventInputEnabled
            fn.restype = ctypes.c_bool
            fn.argtypes = []
            self._fn = fn
        except Exception as exc:
            self._load_error = exc
            SECURE_INPUT_UNAVAILABLE(log, error=type(exc).__name__)

    @property
    def available(self) -> bool:
        return self._fn is not None

    def __call__(self) -> bool:
        if self._fn is None:
            raise SecureInputUnavailable("IsSecureEventInputEnabled not loaded") from (
                self._load_error
            )
        answer = self._fn()
        if not isinstance(answer, bool):
            raise SecureInputUnavailable(f"unexpected answer type {type(answer).__name__}")
        self._changed(answer)
        return answer

    def _changed(self, on: bool) -> None:
        if on == self._on:
            return
        self._on = on
        if not on:
            SECURE_INPUT_OFF(log)
            return
        try:
            holder = self._holder()
        except Exception:
            holder = None
        if not isinstance(holder, int) or isinstance(holder, bool):
            holder = None
        SECURE_INPUT_ON(log, holder=holder)


def focus_is_secure(reader: AxReader, pid: int) -> bool:
    """``ports.SecureField``: True if ``pid``'s focused element is an ``AXSecureTextField``,
    or if the focus (or its role or subrole, which the real reader reads before handing the
    node out) got no answer. Nothing but the focus is read; no value is ever requested."""
    element = reader.focused_element(pid)
    if element is TIMED_OUT:
        return True
    return element is not None and is_secure(element)
