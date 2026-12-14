"""Explicit selection of an optional native printable-run scanner."""

from __future__ import annotations

import ctypes
import os
import typing as t

if t.TYPE_CHECKING:
    from ..terminal import Terminal


def select(term: Terminal, library: str | os.PathLike[str] | None) -> None:
    """Select the supplied shared library for this terminal or restore Python."""
    if library is None:
        term._parser.__dict__.pop("_native_scan", None)
        return
    lib = ctypes.CDLL(os.fspath(library))
    scan = lib.libvt_printable_end_v1
    scan.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int]
    scan.restype = ctypes.c_size_t

    def scan_end(data: bytes, start: int, latin: bool) -> int:
        return scan(data, len(data), start, latin)

    term._parser._native_scan = scan_end
