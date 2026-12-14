"""Native terminal capability discovery."""

from __future__ import annotations

import enum
import os
from dataclasses import dataclass


class Feature(enum.StrEnum):
    """A capability discovered for a specific native backend request."""

    TERMIOS = "termios"
    RESIZE = "resize"
    NATURAL_EOF = "natural-eof"


@dataclass(frozen=True, kw_only=True)
class PosixPty:
    """Request a controlling PTY with an initial line discipline."""

    mode: str = "native"
    echo: bool | None = None
    python_executable: str | os.PathLike[str] | None = None


@dataclass(frozen=True, kw_only=True)
class ConPty:
    """Request a Windows pseudoconsole and select its EOF ownership policy."""

    eof: str = "natural"


type Backend = PosixPty | ConPty


@dataclass(frozen=True)
class BackendInfo:
    """Capability, availability and failure reason for a backend request."""

    name: str
    available: bool
    reason: str | None
    features: frozenset[Feature]


def probe(backend: Backend | None = None) -> BackendInfo:
    """Inspect host capabilities for a request without launching a child."""
    if backend is None:
        backend = ConPty() if os.name == "nt" else PosixPty()
    if isinstance(backend, PosixPty):
        ok = (
            os.name == "posix"
            and hasattr(os, "openpty")
            and backend.mode in ("native", "cooked", "cbreak", "raw")
        )
        return BackendInfo(
            "posix-pty",
            ok,
            None if ok else "POSIX PTY or requested discipline unavailable",
            frozenset(Feature) if ok else frozenset(),
        )
    if not isinstance(backend, ConPty):
        msg = "unknown backend request"
        raise TypeError(msg)
    if os.name != "nt":
        return BackendInfo("conpty", False, "Windows required", frozenset())
    import ctypes

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    natural = hasattr(dll, "ReleasePseudoConsole")
    ok = all(
        hasattr(dll, f)
        for f in ("CreatePseudoConsole", "ResizePseudoConsole", "ClosePseudoConsole")
    ) and (backend.eof == "close_on_exit" or (backend.eof == "natural" and natural))
    return BackendInfo(
        "conpty",
        ok,
        None if ok else "requested pseudoconsole lifecycle unavailable",
        frozenset(
            {Feature.RESIZE}
            | ({Feature.NATURAL_EOF} if backend.eof == "natural" and natural else set())
        )
        if ok
        else frozenset(),
    )
