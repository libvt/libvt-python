"""Native terminal capability discovery."""

from __future__ import annotations

import enum
import os
from collections import abc
from dataclasses import dataclass

from ._buffers import wire_bytes
from .config import _count
from .errors import UnsafePasteError

_OUTER_TERMINAL = frozenset(
    {
        "COLUMNS",
        "LINES",
        "TERM_PROGRAM_VERSION",
        "VTE_VERSION",
        "COLORTERM",
        "TERM_SESSION_ID",
        "TMUX",
        "TMUX_PANE",
        "STY",
        "WT_SESSION",
        "WT_PROFILE_ID",
        "KITTY_WINDOW_ID",
        "WEZTERM_PANE",
        "ZELLIJ",
        "ZELLIJ_SESSION_NAME",
    }
)


def _copy_environment(env: abc.Mapping[str, str]) -> dict[str, str]:
    if not isinstance(env, abc.Mapping):
        msg = "env must be a mapping of text names to text values"
        raise TypeError(msg)
    values = {}
    for k, v in env.items():
        if not isinstance(k, str) or not isinstance(v, str):
            msg = "environment names and values must be strings"
            raise TypeError(msg)
        if not k or "=" in k or "\0" in k + v:
            msg = "invalid environment entry"
            raise ValueError(msg)
        key = k.upper() if os.name == "nt" else k
        if key in values:
            msg = "duplicate environment key"
            raise ValueError(msg)
        values[key] = v
    return values


def clean_environment(
    env: abc.Mapping[str, str] | None = None, *, term: str = "xterm-256color"
) -> dict[str, str]:
    """Copy a launch environment and remove outer terminal and pane advertisements."""
    if not term or "\0" in term:
        msg = "term must be a nonempty terminal name without NUL"
        raise ValueError(msg)
    values = _copy_environment(os.environ if env is None else env)
    for key in _OUTER_TERMINAL:
        values.pop(key, None)
    values.update(TERM=term, TERM_PROGRAM="libvt")
    return values


def canonical_line(data: str | abc.Buffer, /, *, max_bytes: int) -> bytes:
    """Encode one UTF-8 or byte line plus CR within the caller's PTY line limit."""
    limit = _count(max_bytes, "max_bytes", positive=True)
    raw = data.encode() if isinstance(data, str) else wire_bytes(data)
    if b"\r" in raw or b"\n" in raw:
        msg = "single input line contains an embedded line break"
        raise UnsafePasteError(msg)
    if len(raw) + 1 > limit:
        msg = f"canonical line needs {len(raw) + 1} bytes with Enter, limit is {limit}"
        raise ValueError(msg)
    return raw + b"\r"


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


__all__ = [
    "Backend",
    "BackendInfo",
    "ConPty",
    "Feature",
    "PosixPty",
    "canonical_line",
    "clean_environment",
    "probe",
]
