"""Optional native packed-row engine for libvt (the ``libvt-native`` distribution).

Importing this package loads nothing native. libvt imports ``libvt_native._vtengine``
itself after :func:`cpu_supported` says the host can run it.
"""

from __future__ import annotations

import platform
import sys
import typing as t

__all__ = ["ABI", "cpu_supported"]

_MACHINES = frozenset({"aarch64", "arm64", "x86_64", "amd64"})


def cpu_supported() -> bool:
    """Say whether the engine's build baseline runs on this host."""
    return sys.byteorder == "little" and platform.machine().lower() in _MACHINES


def __getattr__(name: str) -> t.Any:
    if name == "ABI":  # reading it loads the shim, so it stays lazy
        from . import _vtengine

        return _vtengine.ABI
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
