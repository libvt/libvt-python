"""Pure-Python virtual terminal and process sessions."""

from __future__ import annotations

import importlib
import typing as t

if t.TYPE_CHECKING:
    from . import (
        aio,
        backends,
        errors,
        events,
        input as input,  # noqa: A004 - public input module
        modes,
        profiles,
        style,
        testing,
    )
    from .config import Config, Limits, Policy, Profile, Theme
    from .frame import Frame, FrameSource
    from .session import run, spawn
    from .style import Style
    from .terminal import Terminal, render, strip

__version__ = "0.0.1a8+packed.cells.1"

_exports = {
    "Frame": "frame",
    "FrameSource": "frame",
    "Terminal": "terminal",
    "render": "terminal",
    "strip": "terminal",
    "Config": "config",
    "Profile": "config",
    "Policy": "config",
    "Limits": "config",
    "Theme": "config",
    "Style": "style",
    "spawn": "session",
    "run": "session",
}
__all__ = [
    "Config",
    "Frame",
    "FrameSource",
    "Limits",
    "Policy",
    "Profile",
    "Style",
    "Terminal",
    "Theme",
    "__version__",
    "render",
    "run",
    "spawn",
    "strip",
]


_submodules = {
    "aio",
    "backends",
    "errors",
    "events",
    "input",
    "modes",
    "profiles",
    "style",
    "testing",
}


def __dir__() -> list[str]:
    """List lazy names without importing their modules."""
    return sorted(globals().keys() | _exports.keys() | _submodules)


def __getattr__(name: str) -> object:
    """Resolve a public API only when it is first used."""
    if name in _exports:
        result = getattr(importlib.import_module("." + _exports[name], __name__), name)
    elif name in _submodules:
        result = importlib.import_module("." + name, __name__)
    else:
        raise AttributeError(name)
    globals()[name] = result
    return result
