"""Optional native scanner or packed-row engine: automatic use, status and selection.

CPython platform wheels bundle ``libvt._vtengine`` automatically (and a separate
``libvt-native`` distribution or editable install is also supported), so the first
:class:`~libvt.terminal.Terminal` construction loads the engine and every eligible
terminal uses it. ``LIBVT_IMPLEMENTATION`` overrides the choice:
``auto`` (the default) falls back to pure Python without a message when the
engine is missing or fails its self-test; ``python`` never loads it; ``native``
raises :exc:`RuntimeError` at the first construction when it cannot be used.
:func:`status` reports what happened, :func:`counters` reports the engine's
work, and :func:`select` overrides the choice for one terminal.
"""

from __future__ import annotations

import os
import typing as t

from .. import _implementation
from .._implementation import EngineCounters, ImplementationStatus

if t.TYPE_CHECKING:
    from ..terminal import Terminal

__all__ = ["EngineCounters", "ImplementationStatus", "counters", "select", "status"]


def status() -> ImplementationStatus:
    """Report which implementation new terminals use, and why.

    Before the first :class:`~libvt.terminal.Terminal` is constructed
    ``resolved`` is ``False`` while ``requested`` reflects
    ``LIBVT_IMPLEMENTATION``. The call never loads the engine.
    """
    return _implementation.status()


def counters(reset: bool = False) -> EngineCounters:
    """Report the default engine's process-wide work since start or the last reset.

    Returns an inactive :class:`EngineCounters` (``active=False``) while no
    default engine is active. Pass ``reset=True`` to reset incremental counters;
    ``live_bytes``, ``peak_live_bytes``, and ``links_live`` retain their
    process-wide values.
    """
    return _implementation.counters(reset)


def select(
    term: Terminal,
    library: str | os.PathLike[str] | None,
    *,
    mode: t.Literal["scanner", "engine"] = "engine",
    strategy: t.Literal["cow", "copy"] = "cow",
) -> None:
    """Select the supplied shared library for this terminal or restore Python.

    ``mode="engine"`` (the default) loads a packed-row engine and raises
    :exc:`RuntimeError` when the library fails its version or known-answer
    checks. ``mode="scanner"`` loads a printable-run scanner. The engine serves
    one terminal; other terminals keep their own choice. ``strategy`` picks how
    an engine shares rows with publications: ``"cow"`` (the default) shares row
    blocks and copies one on its first write, ``"copy"`` freezes the rows a read
    wrote. Both publish the same frames. A new selection takes over from the
    previous scanner or engine on the next read. Pass ``None`` to adopt any
    engine state and restore Python in either mode.

    A terminal restored with ``None`` stays on Python even when automatic
    activation chose the engine for new terminals.

    One thread writes to a terminal. Other threads can read frames, observe
    changes or call ``select(term, None)``. The switch waits for the engine to
    finish its part of the read, then adopts its state. The writer may still
    be processing the rest in Python when the switch returns. If the engine
    stays busy until the wait times out, the call raises :exc:`RuntimeError`
    and the terminal keeps its previous selection.
    """
    if mode not in ("engine", "scanner"):
        msg = f"mode must be 'scanner' or 'engine', not {mode!r}"
        raise ValueError(msg)
    if library is None:
        _restore_engine(term)
        term._parser.__dict__.pop("_native_scan", None)
        return
    if mode == "engine":
        from . import _native_engine

        _native_engine.select(term, library, strategy=strategy, mode="strict")
        return
    import ctypes  # the scanner is the only user; importing libvt must not load it

    lib = ctypes.CDLL(os.fspath(library))
    scan = lib.libvt_printable_end_v1
    scan.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int]
    scan.restype = ctypes.c_size_t

    def scan_end(data: bytes, start: int, latin: bool) -> int:
        return scan(data, len(data), start, latin)

    _restore_engine(term)
    term._parser._native_scan = scan_end


def _restore_engine(term: Terminal) -> None:
    if term._native is not None or term._eng is not None:
        from . import _native_engine

        _native_engine.restore(term)
