"""Width and height from a JPEG header, for the payload's ``crop`` (DESIGN 8, crop metadata).

Walks the marker segments from SOI to the first frame header (SOFn). Bounded by the data
length; never raises on malformed input.
"""

from __future__ import annotations

_SOF = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})
"""Frame headers. 0xC4 (DHT), 0xC8 (JPG) and 0xCC (DAC) share the range but are not frames."""
_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})
"""Markers without a length field (TEM, RST0-7)."""
_SOS = 0xDA
_EOI = 0xD9


def jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """``(width, height)`` from the first frame header, or None if this is not a usable JPEG."""
    if data[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i < n:
        if data[i] != 0xFF:
            return None
        while i < n and data[i] == 0xFF:  # fill bytes may precede a marker
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in _STANDALONE:
            continue
        if marker in (_SOS, _EOI):  # image data (or the end) before any frame header
            return None
        if i + 2 > n:
            return None
        length = int.from_bytes(data[i : i + 2], "big")
        if length < 2 or i + length > n:
            return None
        if marker in _SOF:
            if length < 7:
                return None
            height = int.from_bytes(data[i + 3 : i + 5], "big")
            width = int.from_bytes(data[i + 5 : i + 7], "big")
            return (width, height) if width and height else None
        i += length
    return None
