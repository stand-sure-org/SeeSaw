"""JPEG header parsing for the Object Store ``CropInspector`` (DESIGN 8, crop metadata)."""

from __future__ import annotations

import pytest
from gate_fakes import jpeg_bytes
from hypothesis import given
from hypothesis import strategies as st

from seesaw.gate.jpeg import jpeg_dimensions


def test_baseline_dimensions():
    assert jpeg_dimensions(jpeg_bytes(800, 600)) == (800, 600)


@pytest.mark.parametrize("sof", [0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC9, 0xCF])
def test_every_sof_flavour(sof: int):
    assert jpeg_dimensions(jpeg_bytes(1024, 77, sof=sof)) == (1024, 77)


def test_without_app0_and_with_fill_bytes():
    data = jpeg_bytes(31, 17, app0=False)
    assert jpeg_dimensions(data) == (31, 17)
    filled = data[:2] + b"\xff\xff" + data[2:]  # fill bytes before a marker are legal
    assert jpeg_dimensions(filled) == (31, 17)


def test_dht_marker_is_not_a_frame():
    """0xC4 (DHT), 0xC8 (JPG) and 0xCC (DAC) sit in the SOF range but are not frames."""
    data = jpeg_bytes(64, 48)
    dht = b"\xff\xc4\x00\x05\x00\x00\x00"
    assert jpeg_dimensions(data[:2] + dht + data[2:]) == (64, 48)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff\xd8",
        b"\x89PNG\r\n\x1a\n" + bytes(64),
        jpeg_bytes(0, 600),
        jpeg_bytes(800, 0),
        jpeg_bytes(800, 600)[:30],  # truncated inside the SOF segment
    ],
    ids=["empty", "soi-only", "png", "zero-width", "zero-height", "truncated"],
)
def test_not_a_usable_jpeg(data: bytes):
    assert jpeg_dimensions(data) is None


def test_scan_before_frame_is_rejected():
    data = jpeg_bytes(10, 10)
    sos_at = data.index(b"\xff\xda")
    sof_at = data.index(b"\xff\xc0")
    reordered = data[:sof_at] + data[sos_at:]  # SOS with no SOF before it
    assert jpeg_dimensions(reordered) is None


@given(st.binary(max_size=512))
def test_arbitrary_bytes_never_raise(data: bytes):
    dims = jpeg_dimensions(b"\xff\xd8" + data)
    assert dims is None or (dims[0] >= 1 and dims[1] >= 1)
