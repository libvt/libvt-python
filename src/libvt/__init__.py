"""Headless terminal emulator and VT parser for Python."""

from __future__ import annotations

import importlib
import typing as t

from libvt.__about__ import __version__

if t.TYPE_CHECKING:
    from libvt.config import Limits, Policy, Profile
    from libvt.events import Event
    from libvt.exc import LibVtError, ProtocolError
    from libvt.screen import Screen
    from libvt.snapshot import Snapshot
    from libvt.style import Appearance, Style
    from libvt.terminal import Terminal, render, strip
    from libvt.views import Cell

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "Appearance": ("libvt.style", "Appearance"),
    "Cell": ("libvt.views", "Cell"),
    "Event": ("libvt.events", "Event"),
    "LibVtError": ("libvt.exc", "LibVtError"),
    "Limits": ("libvt.config", "Limits"),
    "Policy": ("libvt.config", "Policy"),
    "Profile": ("libvt.config", "Profile"),
    "ProtocolError": ("libvt.exc", "ProtocolError"),
    "Screen": ("libvt.screen", "Screen"),
    "Snapshot": ("libvt.snapshot", "Snapshot"),
    "Style": ("libvt.style", "Style"),
    "Terminal": ("libvt.terminal", "Terminal"),
    "render": ("libvt.terminal", "render"),
    "strip": ("libvt.terminal", "strip"),
}

__all__ = [
    "Appearance",
    "Cell",
    "Event",
    "LibVtError",
    "Limits",
    "Policy",
    "Profile",
    "ProtocolError",
    "Screen",
    "Snapshot",
    "Style",
    "Terminal",
    "__version__",
    "render",
    "strip",
]


def __getattr__(name: str) -> object:
    r"""Resolve top-level ``libvt`` exports lazily on first attribute access.

    Keeps cold-start ``import libvt`` and ``pytest11`` plugin discovery free of
    Unicode table decompression and emulator module imports until a symbol in
    :data:`__all__` is accessed.

    Parameters
    ----------
    name : str
        Requested top-level attribute name.

    Returns
    -------
    object
        Resolved symbol from its owning ``libvt`` submodule (cached in module
        ``globals()`` for subsequent lookups).

    Raises
    ------
    AttributeError
        If *name* is not part of :data:`__all__`.

    References
    ----------
    - `PEP 562 — Module __getattr__ and __dir__
      <https://peps.python.org/pep-0562/>`__

    Examples
    --------
    >>> import libvt
    >>> libvt.strip(b"\x1b[32mok\x1b[0m")
    'ok'
    """
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    mod_name, attr_name = target
    val = getattr(importlib.import_module(mod_name), attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    """Return sorted module attributes including lazy :data:`__all__` exports.

    References
    ----------
    - `PEP 562 — Module __getattr__ and __dir__
      <https://peps.python.org/pep-0562/>`__

    Examples
    --------
    >>> import libvt
    >>> set(libvt.__all__) <= set(dir(libvt))
    True
    """
    return sorted({*globals(), *__all__})
