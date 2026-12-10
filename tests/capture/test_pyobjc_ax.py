"""K5: the PyObjC adapter's conversions and its lazy import.

The conversion tests build Foundation objects locally (no Accessibility grant, no other
app), so they run on any Mac; on Linux they are skipped. The import test runs everywhere.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from seesaw.capture.axreader import AX_ILLEGAL_ARGUMENT, ElementRef

mac = pytest.mark.skipif(sys.platform != "darwin", reason="PyObjC is macOS-only")


def test_importing_the_reader_modules_does_not_import_pyobjc() -> None:
    code = (
        "import sys, seesaw.capture.axreader, seesaw.capture.pyobjc_ax,"
        " seesaw.capture.pyobjc_runloop, seesaw.capture.observer, seesaw.capture.runtime,"
        " seesaw.capture.peek, seesaw.capture.guards, seesaw.capture.crops,"
        " seesaw.capture.pyobjc_crops, seesaw.cli;"
        "bad = [m for m in ('objc', 'ApplicationServices', 'Foundation', 'AppKit',"
        " 'CoreFoundation', 'Quartz', 'ScreenCaptureKit')"
        " if m in sys.modules];"
        "sys.exit(1 if bad else 0)"
    )
    done = subprocess.run([sys.executable, "-c", code], check=False)  # noqa: S603
    assert done.returncode == 0


@pytest.fixture
def api():  # type: ignore[no-untyped-def]
    from seesaw.capture.pyobjc_ax import PyObjCAxApi

    return PyObjCAxApi()


@mac
def test_strings_numbers_and_bools_become_plain_python(api) -> None:  # type: ignore[no-untyped-def]
    from Foundation import NSNumber, NSString

    s = api.convert(NSString.stringWithString_("hello"))
    assert (type(s), s) == (str, "hello")
    assert api.convert(NSNumber.numberWithBool_(True)) is True
    n = api.convert(NSNumber.numberWithInt_(28))
    assert (type(n), n) == (int, 28)
    f = api.convert(NSNumber.numberWithDouble_(1.5))
    assert (type(f), f) == (float, 1.5)


@mac
def test_cfurl_becomes_its_absolute_string(api) -> None:  # type: ignore[no-untyped-def]
    from Foundation import NSURL

    url = api.convert(NSURL.URLWithString_("https://example.test/a?b=1#c"))
    assert (type(url), url) == (str, "https://example.test/a?b=1#c")


@mac
def test_element_becomes_an_element_ref(api) -> None:  # type: ignore[no-untyped-def]
    import ApplicationServices as AS

    ref = api.convert(AS.AXUIElementCreateApplication(os.getpid()))
    assert isinstance(ref, ElementRef)


@mac
def test_other_values_become_none(api) -> None:  # type: ignore[no-untyped-def]
    import ApplicationServices as AS
    from Foundation import NSArray, NSAttributedString, NSDictionary

    point = AS.AXValueCreate(AS.kAXValueCGPointType, (1.0, 2.0))
    assert api.convert(point) is None
    assert api.convert(NSArray.arrayWithArray_(["a"])) is None
    assert api.convert(NSDictionary.dictionaryWithDictionary_({"a": 1})) is None
    assert api.convert(NSAttributedString.alloc().initWithString_("secret")) is None
    assert api.convert(b"bytes") is None


@mac
def test_a_null_ref_never_reaches_the_ax_api(api) -> None:  # type: ignore[no-untyped-def]
    """CFGetTypeID(NULL) crashes the process (K5 live probe)."""
    null = ElementRef(None)
    assert api.copy(null, "AXRole") == (AX_ILLEGAL_ARGUMENT, None)
    assert api.copy_range(null, "AXChildren", 0, 4) == (AX_ILLEGAL_ARGUMENT, [])
    assert api.count(null, "AXChildren") == (AX_ILLEGAL_ARGUMENT, 0)
    assert api.write(null, "AXManualAccessibility", True) == AX_ILLEGAL_ARGUMENT
    api.set_timeout(null, 0.1)


@mac
def test_is_trusted_answers_a_bool_without_prompting() -> None:
    from seesaw.capture.pyobjc_ax import is_trusted

    assert type(is_trusted()) is bool
