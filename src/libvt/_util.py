"""Internal low-level buffer and ASCII integer parsing utilities."""

from __future__ import annotations

import collections.abc


def _byte_view(data: collections.abc.Buffer) -> memoryview:
    """Return a fresh flat unsigned-byte ``memoryview`` in logical order.

    Zero-copy for ``bytes``, ``bytearray``, and non-broadcast C-contiguous
    buffers; copies non-contiguous, strided, or zero-stride broadcast views
    into a contiguous ``bytes`` backing store.

    Examples
    --------
    >>> from libvt._util import _byte_view
    >>> with _byte_view(memoryview(b"hXeYlZlWo")[::2]) as mv:
    ...     bytes(mv)
    b'hello'
    """
    if isinstance(data, (bytes, bytearray)):
        return memoryview(data)
    view = memoryview(data)
    if view.nbytes == 0:
        view.release()
        return memoryview(b"")
    if view.c_contiguous:
        if view.ndim == 1 and view.format == "B":
            return view
        strides = view.strides
        if strides is None or 0 not in strides:
            try:
                return view.cast("B")
            finally:
                view.release()
    try:
        raw = view.tobytes()
    finally:
        view.release()
    return memoryview(raw)


def _parse_ascii_uint(raw: str, *, max_val: int) -> int | None:
    """Parse non-empty ASCII digits ``0..9`` up to *max_val*, else ``None``."""
    if not raw:
        return None
    acc = 0
    for ch in raw:
        code = ord(ch)
        if not (0x30 <= code <= 0x39):
            return None
        acc = acc * 10 + (code - 0x30)
        if acc > max_val:
            return None
    return acc


def _parse_ascii_int(raw: str, *, min_val: int, max_val: int) -> int | None:
    """Parse optional ``+``/``-`` plus ASCII digits within ``[min_val, max_val]``."""
    if not raw:
        return None
    neg = False
    start = 0
    first = raw[0]
    if first == "-":
        neg = True
        start = 1
    elif first == "+":
        start = 1
    if start >= len(raw):
        return None
    acc = 0
    if neg:
        limit = -min_val
        for idx in range(start, len(raw)):
            code = ord(raw[idx])
            if not (0x30 <= code <= 0x39):
                return None
            acc = acc * 10 + (code - 0x30)
            if acc > limit:
                return None
        val = -acc
        return val if val <= max_val else None
    for idx in range(start, len(raw)):
        code = ord(raw[idx])
        if not (0x30 <= code <= 0x39):
            return None
        acc = acc * 10 + (code - 0x30)
        if acc > max_val:
            return None
    return acc if acc >= min_val else None


__all__ = [
    "_byte_view",
    "_parse_ascii_int",
    "_parse_ascii_uint",
]
