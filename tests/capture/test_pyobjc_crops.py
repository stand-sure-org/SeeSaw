"""K8 PyObjC crop edges: window matching rules (any platform, on fakes), the ScreenCaptureKit
wrapper's checks (on a fake SCK namespace), and on a Mac the real preflight and the real
ImageIO encoder over a synthetic image. No test here captures the screen: that needs the
Screen Recording grant and is the owner's (``test_crop_live.py``, ``scripts/k8_crop.py``).
"""

from __future__ import annotations

import os
import sys
import threading
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from crop_fakes import crop_rig, request

from seesaw.capture.crops import CropLimits
from seesaw.capture.ports import TIMED_OUT, ScreenRecordingDenied
from seesaw.capture.pyobjc_crops import (
    SCK_USER_DECLINED,
    AxWindowLocator,
    SCKWindowCapture,
    _Completion,
    _load_get_window,
    _raise_for,
)
from seesaw.gate.jpeg import jpeg_dimensions

mac = pytest.mark.skipif(sys.platform != "darwin", reason="PyObjC is macOS-only")


# --- window matching (fakes) ------------------------------------------------------------


@dataclass
class Ref:
    raw: object


@dataclass
class Window:
    ref: Ref | None = None


class Reader:
    def __init__(self, window: object) -> None:
        self.window = window

    def focused_window(self, pid: int) -> object:
        return self.window


def locator(spi: int | Exception | None, windows: list[int]) -> AxWindowLocator:
    def get_window(raw: object) -> int | None:
        if isinstance(spi, Exception):
            raise spi
        return spi

    return AxWindowLocator(get_window=get_window, windows=lambda pid: windows)


def test_spi_window_id_is_used_when_it_is_one_of_the_pids_windows() -> None:
    loc = locator(42, [7, 42])
    assert loc(Reader(Window(Ref("el"))), 1) == 42  # type: ignore[arg-type]


def test_spi_window_id_not_on_screen_for_the_pid_is_no_match() -> None:
    loc = locator(42, [7])
    assert loc(Reader(Window(Ref("el"))), 1) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("spi", [None, OSError("spi")])
def test_fallback_takes_the_pids_only_window(spi: Any) -> None:
    assert locator(spi, [7])(Reader(Window(Ref("el"))), 1) == 7  # type: ignore[arg-type]


@pytest.mark.parametrize("windows", [[], [7, 8]])
def test_fallback_with_no_or_several_candidates_is_no_match(windows: list[int]) -> None:
    assert locator(None, windows)(Reader(Window(Ref("el"))), 1) is None  # type: ignore[arg-type]


def test_a_node_without_a_ref_uses_the_fallback() -> None:
    assert locator(42, [9])(Reader(Window()), 1) == 9  # type: ignore[arg-type]


@pytest.mark.parametrize("focused", [None, TIMED_OUT])
def test_no_focused_window_is_no_match(focused: object) -> None:
    assert locator(42, [42])(Reader(focused), 1) is None  # type: ignore[arg-type]


def test_a_missing_spi_loads_as_none() -> None:
    assert _load_get_window("/nonexistent/ApplicationServices") is None


# --- the ScreenCaptureKit wrapper (fake namespace) -------------------------------------------


class _Size:
    def __init__(self, w: float, h: float) -> None:
        self.width, self.height = w, h


class FakeSCWindow:
    def __init__(self, wid: int, pid: int, w: float = 1000, h: float = 600) -> None:
        self._wid, self._pid = wid, pid
        self._frame = SimpleNamespace(size=_Size(w, h))

    def windowID(self) -> int:
        return self._wid

    def owningApplication(self) -> Any:
        return SimpleNamespace(processID=lambda: self._pid)

    def frame(self) -> Any:
        return self._frame


class FakeConfig:
    def __init__(self) -> None:
        self.width = self.height = 0
        self.cursor = True

    @classmethod
    def alloc(cls) -> Any:
        return cls()

    def init(self) -> FakeConfig:
        return self

    def setWidth_(self, w: int) -> None:
        self.width = w

    def setHeight_(self, h: int) -> None:
        self.height = h

    def setShowsCursor_(self, v: bool) -> None:
        self.cursor = v


class FakeFilter:
    made: ClassVar[list[Any]] = []

    @classmethod
    def alloc(cls) -> Any:
        return cls()

    def initWithDesktopIndependentWindow_(self, window: Any) -> FakeFilter:
        FakeFilter.made.append(window)
        return self

    def pointPixelScale(self) -> float:
        return 2.0


class Err:
    def __init__(self, code: int) -> None:
        self._code = code

    def code(self) -> int:
        return self._code


def fake_sck(windows: list[FakeSCWindow], *, shot: Any = "CGIMAGE", error: Any = None) -> Any:
    configs: list[FakeConfig] = []

    class Manager:
        @staticmethod
        def captureImageWithFilter_configuration_completionHandler_(f, config, done):
            configs.append(config)
            if shot is not None or error is not None:
                done(shot, error)

    class Content:
        @staticmethod
        def getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            excl, onscreen, done
        ):
            done(SimpleNamespace(windows=lambda: windows), None)

    return SimpleNamespace(
        SCScreenshotManager=Manager,
        SCShareableContent=Content,
        SCContentFilter=FakeFilter,
        SCStreamConfiguration=FakeConfig,
        configs=configs,
    )


def sck_capture(sck: Any, timeout_s: float = 0.2) -> SCKWindowCapture:
    cap = object.__new__(SCKWindowCapture)
    cap._sck = sck
    cap._timeout_s = timeout_s
    cap._ttl_s = 2.0
    cap._content = None
    cap._content_at = 0.0
    return cap


def test_sck_captures_only_the_matching_window_scaled_without_cursor() -> None:
    FakeFilter.made.clear()
    target = FakeSCWindow(77, 4242, w=1000, h=600)  # 2000 x 1200 px at 2x
    sck = fake_sck([FakeSCWindow(76, 4242), target])
    assert sck_capture(sck).capture(4242, 77, 1600) == "CGIMAGE"
    assert FakeFilter.made == [target]  # a desktop-independent window, never a display
    [config] = sck.configs
    assert (config.width, config.height) == (1600, 960)
    assert config.cursor is False


def test_sck_small_window_is_not_scaled_up() -> None:
    sck = fake_sck([FakeSCWindow(77, 4242, w=300, h=200)])
    sck_capture(sck).capture(4242, 77, 1600)
    assert (sck.configs[0].width, sck.configs[0].height) == (600, 400)


@pytest.mark.parametrize("windows", [[], [FakeSCWindow(77, 999)]])
def test_sck_no_window_or_another_pids_window_is_no_capture(windows: list[Any]) -> None:
    sck = fake_sck(windows)
    assert sck_capture(sck).capture(4242, 77, 1600) is None
    assert sck.configs == []


def test_sck_declined_is_screen_recording_denied() -> None:
    sck = fake_sck([FakeSCWindow(77, 4242)], shot=None, error=Err(SCK_USER_DECLINED))
    with pytest.raises(ScreenRecordingDenied):
        sck_capture(sck).capture(4242, 77, 1600)


def test_sck_no_shareable_content_without_an_error_is_a_capture_error() -> None:
    """Issue #31: ``(None, None)`` from the content query is a capture error, not a missing
    grant (only -3801 is), so it never turns crops off for the process."""
    sck = fake_sck([FakeSCWindow(77, 4242)])

    class NoContent:
        @staticmethod
        def getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            excl, onscreen, done
        ):
            done(None, None)

    sck.SCShareableContent = NoContent
    with pytest.raises(RuntimeError) as info:
        sck_capture(sck).capture(4242, 77, 1600)
    assert not isinstance(info.value, ScreenRecordingDenied)
    assert sck.configs == []


def test_sck_other_error_is_a_capture_error() -> None:
    sck = fake_sck([FakeSCWindow(77, 4242)], shot=None, error=Err(-3802))
    with pytest.raises(RuntimeError):
        sck_capture(sck).capture(4242, 77, 1600)


def test_sck_no_completion_in_time_is_a_timeout_and_a_late_one_is_dropped() -> None:
    sck = fake_sck([FakeSCWindow(77, 4242)], shot=None)
    with pytest.raises(TimeoutError):
        sck_capture(sck, timeout_s=0.05).capture(4242, 77, 1600)
    done = _Completion()
    with pytest.raises(TimeoutError):
        done.wait(0.01)
    done("LATE", None)  # the completion queue answers after the deadline: ignored
    assert done.value is None


def test_completion_from_another_thread() -> None:
    done = _Completion()
    threading.Timer(0.02, lambda: done("IMG", None)).start()
    assert done.wait(1.0) == ("IMG", None)


def test_raise_for_none_is_fine() -> None:
    _raise_for(None)


# --- on a Mac: the real preflight and encoder ---------------------------------------------


@mac
def test_screen_recording_preflight_answers_a_bool_without_prompting() -> None:
    from seesaw.capture.pyobjc_crops import screen_recording_granted

    assert isinstance(screen_recording_granted(), bool)


def _noise_image(w: int, h: int) -> Any:
    import Foundation
    import Quartz

    data = Foundation.NSData.dataWithBytes_length_(os.urandom(w * h * 4), w * h * 4)
    provider = Quartz.CGDataProviderCreateWithCFData(data)
    return Quartz.CGImageCreate(
        w,
        h,
        8,
        32,
        w * 4,
        Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaNoneSkipLast,
        provider,
        None,
        False,
        Quartz.kCGRenderingIntentDefault,
    )


@mac
def test_imageio_encodes_a_jpeg_capped_at_the_long_edge() -> None:
    from seesaw.capture.pyobjc_crops import ImageIOJpeg

    enc = ImageIOJpeg()
    image = _noise_image(3200, 2000)
    out = enc.encode(image, quality=0.7, long_edge=1600)
    assert (out.width, out.height) == (1600, 1000)
    assert jpeg_dimensions(out.data) == (1600, 1000)
    small = enc.encode(image, quality=0.4, long_edge=800)
    assert (small.width, small.height) == (800, 500)
    assert len(small.data) < len(out.data)
    tiny = enc.encode(_noise_image(300, 200), quality=0.7, long_edge=1600)
    assert (tiny.width, tiny.height) == (300, 200)  # never scaled up


@mac
def test_real_encoder_under_the_crop_policy_fits_one_mib() -> None:
    """AC4.2 with the real encoder: random noise (the worst case for JPEG) at 3200x2000 is
    re-encoded until it is <= 1 MiB and <= 1600 px (measured: quality 0.7 is over 1 MiB,
    0.55 gives about 800 KB)."""
    from seesaw.capture.pyobjc_crops import ImageIOJpeg

    r = crop_rig()
    r.crops._encoder = ImageIOJpeg()
    r.capture.image = _noise_image(3200, 2000)
    r.crops.request(request())
    assert r.crops.run_once() == 1  # noise always fits by 0.4 quality at 800 px
    [visual] = r.crops._visuals.drain()
    limits = CropLimits()
    assert len(visual.jpeg) <= limits.max_bytes
    dims = jpeg_dimensions(visual.jpeg)
    assert dims is not None
    assert max(dims) <= limits.long_edge
