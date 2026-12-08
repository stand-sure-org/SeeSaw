"""PyObjC implementation of ``AxApi`` (K5), the only module that touches HIServices.

PyObjC is a macOS-only dependency and is imported when a ``PyObjCAxApi`` is made, never at
module import, so Linux CI can collect and run every test that does not need a Mac.

Values are converted here, so nothing PyObjC leaves this module:
``NSString`` -> ``str``; ``CFBoolean`` -> ``bool``; ``NSNumber`` -> ``int``/``float``;
``CFURL`` (``AXURL``) -> its ``absoluteString`` as a ``str``; ``AXUIElementRef`` ->
``ElementRef``; anything else (``AXValueRef`` points and ranges, arrays, attributed
strings) -> ``None``. A ``None`` ref is never passed to an AX call: ``CFGetTypeID(NULL)``
crashes the process (seen in K5's live probe).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from seesaw.capture.axreader import (
    AX_ILLEGAL_ARGUMENT,
    AX_SUCCESS,
    AxFrames,
    ElementRef,
    ReaderLimits,
)


@dataclass(eq=False, slots=True)
class ObserverHandle:
    """An ``AXObserverRef`` with what keeps it alive: its run-loop source and the PyObjC
    callback (dropping the callback while the observer can still fire would crash)."""

    observer: Any
    source: Any
    callback: Any
    pid: int


class PyObjCAxApi:
    def __init__(self) -> None:
        import ApplicationServices as AS
        import Foundation

        self._ax: Any = AS
        self._element_type: Any = AS.AXUIElementRef
        self._url_type: Any = Foundation.NSURL
        self._number_type: Any = Foundation.NSNumber
        self._string_type: Any = Foundation.NSString

    def application(self, pid: int) -> ElementRef:
        return ElementRef(self._ax.AXUIElementCreateApplication(pid))

    def set_timeout(self, ref: ElementRef, seconds: float) -> None:
        if ref.raw is not None:
            self._ax.AXUIElementSetMessagingTimeout(ref.raw, seconds)

    def copy(self, ref: ElementRef, name: str) -> tuple[int, object]:
        if ref.raw is None:
            return AX_ILLEGAL_ARGUMENT, None
        err, value = self._ax.AXUIElementCopyAttributeValue(ref.raw, name, None)
        if err != AX_SUCCESS:
            return int(err), None
        return AX_SUCCESS, self.convert(value)

    def copy_range(
        self, ref: ElementRef, name: str, start: int, count: int
    ) -> tuple[int, list[ElementRef]]:
        if ref.raw is None:
            return AX_ILLEGAL_ARGUMENT, []
        err, values = self._ax.AXUIElementCopyAttributeValues(ref.raw, name, start, count, None)
        if err != AX_SUCCESS:
            return int(err), []
        out: list[ElementRef] = []
        for value in values or ():
            converted = self.convert(value)
            if isinstance(converted, ElementRef):
                out.append(converted)
        return AX_SUCCESS, out

    def count(self, ref: ElementRef, name: str) -> tuple[int, int]:
        if ref.raw is None:
            return AX_ILLEGAL_ARGUMENT, 0
        err, n = self._ax.AXUIElementGetAttributeValueCount(ref.raw, name, None)
        return int(err), int(n or 0)

    def write(self, ref: ElementRef, name: str, value: object) -> int:
        if ref.raw is None:
            return AX_ILLEGAL_ARGUMENT
        return int(self._ax.AXUIElementSetAttributeValue(ref.raw, name, value))

    def add_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        """``AXObserverAddNotification``: honours ``ref``'s messaging timeout (K6 probe)."""
        if ref.raw is None or not isinstance(observer, ObserverHandle):
            return AX_ILLEGAL_ARGUMENT
        return int(self._ax.AXObserverAddNotification(observer.observer, ref.raw, name, None))

    def remove_notification(self, observer: object, ref: ElementRef, name: str) -> int:
        if ref.raw is None or not isinstance(observer, ObserverHandle):
            return AX_ILLEGAL_ARGUMENT
        return int(self._ax.AXObserverRemoveNotification(observer.observer, ref.raw, name))

    def convert(self, value: object) -> object:
        """A PyObjC value as plain Python (see the module docstring)."""
        if value is None:
            return None
        if isinstance(value, bool):
            return bool(value)
        if isinstance(value, str):
            return str(value)  # pyobjc_unicode -> a real str
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            return float(value)
        if isinstance(value, self._element_type):
            return ElementRef(value)
        if isinstance(value, self._url_type):
            url = value.absoluteString()
            return None if url is None else str(url)
        if isinstance(value, self._string_type):
            return str(value)
        if isinstance(value, self._number_type):
            return float(value.doubleValue())
        return None


def is_trusted() -> bool:
    """``AXIsProcessTrusted()``: whether this process holds the Accessibility grant. It never
    prompts (``AXIsProcessTrustedWithOptions`` with the prompt option would)."""
    import ApplicationServices as AS

    return bool(AS.AXIsProcessTrusted())


def ax_frames(limits: ReaderLimits | None = None) -> AxFrames:
    """Frames over one shared ``PyObjCAxApi`` (imports PyObjC now)."""
    return AxFrames(PyObjCAxApi(), limits=limits or ReaderLimits())
