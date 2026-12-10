"""K8 PyObjC edges for crops (DESIGN 6): the Screen Recording preflight, window matching,
ScreenCaptureKit single-window capture and the ImageIO JPEG encoder.

Like ``pyobjc_ax``, nothing here imports PyObjC (or loads a library) at module import:
``Quartz``, ``ScreenCaptureKit`` and the ApplicationServices SPI are loaded when an object is
made, so Linux CI collects and runs every test that does not need a Mac.

- ``screen_recording_granted`` is ``CGPreflightScreenCaptureAccess()``, which never prompts.
  ``CGRequestScreenCaptureAccess`` is never called.
- ``AxWindowLocator`` maps the AX focused window to its ``CGWindowID`` with the private
  ``_AXUIElementGetWindow`` (through ctypes; verified live on a private TextEdit, macOS 27),
  and requires the id to be one of the pid's on-screen, layer-0 windows. Without the SPI, or
  when it fails, the fallback takes the pid's only such window; two or more, or none, is no
  certain match: no crop.
- ``SCKWindowCapture`` captures that one window (``SCContentFilter`` with a desktop-
  independent window, never a display), checks that ScreenCaptureKit's window has the same
  id and belongs to the same pid, scales the long edge to the limit in pixels, hides the
  cursor, and waits at most ``timeout_s`` for the completion (Thread D). A late completion is
  dropped. ``SCShareableContent`` is cached for 2 s (enumeration is expensive).
- ``ImageIOJpeg`` encodes with ``CGImageDestination`` (``public.jpeg``), no Pillow; the long
  edge is capped by ``kCGImageDestinationImageMaxPixelSize`` (set only for a larger image:
  ImageIO scales a smaller one up to it), and the result's dimensions are read back from its
  SOF header, so the caller checks what was really written.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from seesaw.capture.ports import TIMED_OUT, AxReader, EncodedJpeg, ScreenRecordingDenied
from seesaw.gate.jpeg import jpeg_dimensions

APPLICATION_SERVICES = (
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)
SCK_USER_DECLINED = -3801
"""``SCStreamErrorUserDeclined``: Screen Recording is not granted (or was declined)."""


def screen_recording_granted() -> bool:
    """``ports.ScreenRecording``: the non-prompting preflight."""
    import Quartz

    return bool(Quartz.CGPreflightScreenCaptureAccess())


def _load_get_window(path: str = APPLICATION_SERVICES) -> Callable[[Any], int | None] | None:
    """``_AXUIElementGetWindow`` as ``raw element -> window id or None``; None if the SPI is
    not there (a later macOS may drop it: the fallback then applies)."""
    import ctypes

    try:
        fn = ctypes.CDLL(path)._AXUIElementGetWindow
    except (OSError, AttributeError):
        return None
    fn.restype = ctypes.c_int32
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]

    def get_window(raw: Any) -> int | None:
        wid = ctypes.c_uint32(0)
        err = fn(raw.__c_void_p__(), ctypes.byref(wid))
        return wid.value if err == 0 and wid.value else None

    return get_window


def _onscreen_windows(pid: int) -> list[int]:
    """The pid's on-screen, layer-0 (normal) window ids, from ``CGWindowListCopyWindowInfo``
    (not obsoleted, unlike ``CGWindowListCreateImage``). Titles are not used."""
    import Quartz

    opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    infos = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or []
    return [
        int(i["kCGWindowNumber"])
        for i in infos
        if i.get("kCGWindowOwnerPID") == pid and i.get("kCGWindowLayer") == 0
    ]


class AxWindowLocator:
    """``ports.WindowLocator``. ``get_window`` and ``windows`` are injectable for tests."""

    def __init__(
        self,
        *,
        get_window: Callable[[Any], int | None] | None = None,
        windows: Callable[[int], list[int]] | None = None,
        load: Callable[[], Callable[[Any], int | None] | None] = _load_get_window,
    ) -> None:
        self._get_window = get_window if get_window is not None else load()
        self._windows = windows or _onscreen_windows

    def __call__(self, reader: AxReader, pid: int) -> int | None:
        window = reader.focused_window(pid)
        if window is None or window is TIMED_OUT:
            return None
        candidates = self._windows(pid)
        raw = getattr(getattr(window, "ref", None), "raw", None)
        wid = None
        if raw is not None and self._get_window is not None:
            try:
                wid = self._get_window(raw)
            except Exception:
                wid = None
        if wid is not None:
            return wid if wid in candidates else None  # must be this pid's, on screen
        return candidates[0] if len(candidates) == 1 else None


class _Completion:
    """One completion handler's result, waited for with a timeout. A late call is ignored."""

    def __init__(self) -> None:
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._closed = False
        self.value: Any = None
        self.error: Any = None

    def __call__(self, value: Any, error: Any) -> None:
        with self._lock:
            if self._closed:
                return
            self.value, self.error = value, error
            self._done.set()

    def wait(self, timeout_s: float) -> tuple[Any, Any]:
        ok = self._done.wait(timeout_s)
        with self._lock:
            self._closed = True
        if not ok:
            raise TimeoutError("ScreenCaptureKit did not complete in time")
        return self.value, self.error


def _raise_for(error: Any) -> None:
    if error is None:
        return
    if int(error.code()) == SCK_USER_DECLINED:
        raise ScreenRecordingDenied("Screen Recording is not granted")
    raise RuntimeError(f"ScreenCaptureKit error {int(error.code())}")


class SCKWindowCapture:
    """``ports.WindowCapture`` over ScreenCaptureKit (macOS 14+). Call it only after the
    preflight said granted: enumerating shareable content without the grant can prompt."""

    def __init__(self, *, timeout_s: float = 1.5, content_ttl_s: float = 2.0) -> None:
        import ScreenCaptureKit

        self._sck: Any = ScreenCaptureKit
        self._timeout_s = timeout_s
        self._ttl_s = content_ttl_s
        self._content: Any = None
        self._content_at = 0.0

    def capture(self, pid: int, window_id: int, long_edge: int) -> object | None:
        start = time.monotonic()
        window = self._window(window_id)
        if window is None:
            return None
        app = window.owningApplication()
        if app is None or int(app.processID()) != pid:
            return None  # not the same window with certainty
        sck = self._sck
        content_filter = sck.SCContentFilter.alloc().initWithDesktopIndependentWindow_(window)
        scale = float(content_filter.pointPixelScale() or 1.0)
        frame = window.frame()
        w_px = max(1.0, frame.size.width * scale)
        h_px = max(1.0, frame.size.height * scale)
        f = min(1.0, long_edge / max(w_px, h_px))
        config = sck.SCStreamConfiguration.alloc().init()
        config.setWidth_(max(1, int(w_px * f)))
        config.setHeight_(max(1, int(h_px * f)))
        config.setShowsCursor_(False)
        done = _Completion()
        sck.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
            content_filter, config, done
        )
        left = max(0.0, self._timeout_s - (time.monotonic() - start))
        image, error = done.wait(left)
        _raise_for(error)
        return image

    def _window(self, window_id: int) -> Any:
        now = time.monotonic()
        if self._content is None or now - self._content_at > self._ttl_s:
            done = _Completion()
            self._sck.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                True, True, done
            )
            content, error = done.wait(self._timeout_s)
            _raise_for(error)
            if content is None:  # not a missing grant (only -3801 is): issue #31
                raise RuntimeError("no shareable content")
            self._content, self._content_at = content, now
        for window in self._content.windows() or []:
            if int(window.windowID()) == window_id:
                return window
        return None


class ImageIOJpeg:
    """``ports.JpegEncoder`` with ImageIO (Quartz): no Pillow."""

    def __init__(self) -> None:
        import Foundation
        import Quartz

        self._q: Any = Quartz
        self._data: Any = Foundation.NSMutableData

    def encode(self, image: object, *, quality: float, long_edge: int) -> EncodedJpeg:
        q = self._q
        data = self._data.data()
        dest = q.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
        if dest is None:
            raise RuntimeError("CGImageDestinationCreateWithData failed")
        options: dict[Any, Any] = {q.kCGImageDestinationLossyCompressionQuality: float(quality)}
        if max(q.CGImageGetWidth(image), q.CGImageGetHeight(image)) > long_edge:
            # only ever down: ImageIO scales a smaller image UP to this size (found in test)
            options[q.kCGImageDestinationImageMaxPixelSize] = int(long_edge)
        q.CGImageDestinationAddImage(dest, image, options)
        if not q.CGImageDestinationFinalize(dest):
            raise RuntimeError("CGImageDestinationFinalize failed")
        out = bytes(data)
        dims = jpeg_dimensions(out)
        if dims is None:
            raise RuntimeError("ImageIO wrote no readable JPEG")
        return EncodedJpeg(out, dims[0], dims[1])
