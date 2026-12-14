"""Choose, once per process, whether new terminals use the optional native engine.

The first :class:`~libvt.terminal.Terminal` construction calls :func:`resolve`.
Importing :mod:`libvt` never does, so the import stays lazy and free of I/O. The
choice follows ``LIBVT_IMPLEMENTATION`` (``auto``, ``python`` or ``native``). In
``auto`` mode any failure to load or admit the engine leaves pure Python in place
and keeps its reason for :func:`libvt.contrib.accelerator.status`; ``native``
raises instead.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import threading
import typing as t

if t.TYPE_CHECKING:
    from .contrib._native_engine import NativeBinding
    from .terminal import Terminal

ENVIRONMENT = "LIBVT_IMPLEMENTATION"
CHOICES = ("auto", "python", "native")
_MACHINES = frozenset({"aarch64", "arm64", "x86_64", "amd64"})


def _cpu_supported() -> bool:
    import platform

    return sys.byteorder == "little" and platform.machine().lower() in _MACHINES


class NativeAdmissionError(RuntimeError):
    """The native library cannot serve this process, or this terminal, as asked."""


@dataclasses.dataclass(frozen=True, slots=True)
class ImplementationStatus:
    """What the first terminal construction chose, and why.

    ``requested`` is the ``LIBVT_IMPLEMENTATION`` value that applied. ``active``
    tells whether new terminals use the native engine. ``reason`` explains the
    outcome in one line. ``library`` is the engine's shared object when active.
    """

    requested: str
    active: bool
    reason: str
    library: str | None = None


class _UnavailableError(Exception):
    """The engine cannot be used; the message is the introspectable reason."""


_lock = threading.RLock()
_resolving: int | None = None  # thread id that is inside resolve(), for re-entry
_status = ImplementationStatus("auto", False, "not yet resolved")
_binding: NativeBinding | None = None


def _requested() -> str:
    raw = os.environ.get(ENVIRONMENT, "")
    value = raw.strip().lower() or "auto"
    if value not in CHOICES:
        msg = f"{ENVIRONMENT} must be one of auto, python or native, not {raw!r}"
        raise ValueError(msg)
    return value


def _load(strict: bool) -> tuple[NativeBinding, str]:
    """Import, check and admit the bundled or libvt-native engine, or say why not."""
    import importlib
    import importlib.util

    if sys.implementation.name != "cpython":
        msg = f"{sys.implementation.name} has no native engine; CPython only"
        raise _UnavailableError(msg)
    try:
        bundled = importlib.util.find_spec("libvt._vtengine") is not None
    except Exception as error:
        msg = f"libvt._vtengine does not import: {error!r}"
        raise _UnavailableError(msg) from error
    if bundled:
        if not _cpu_supported():
            msg = "libvt._vtengine does not support this CPU or byte order"
            raise _UnavailableError(msg)
        try:
            from .contrib import _native_engine

            return _native_engine.admit_package(
                strict=strict, module_name="libvt._vtengine"
            )
        except Exception as error:
            msg = f"libvt._vtengine failed admission: {error}"
            raise _UnavailableError(msg) from error
    try:
        installed = importlib.util.find_spec("libvt_native") is not None
        supported = (
            installed and importlib.import_module("libvt_native").cpu_supported()
        )
    except Exception as error:
        msg = f"libvt-native does not import: {error!r}"
        raise _UnavailableError(msg) from error
    if not installed:
        msg = "libvt-native is not installed"
        raise _UnavailableError(msg)
    if not supported:
        msg = "libvt-native does not support this CPU or byte order"
        raise _UnavailableError(msg)
    try:
        from .contrib import _native_engine

        return _native_engine.admit_package(strict=strict)
    except Exception as error:
        msg = f"libvt-native failed admission: {error}"
        raise _UnavailableError(msg) from error


def resolve(cls: type[Terminal]) -> None:
    """Pick the implementation for every new terminal; later calls return at once."""
    global _resolving, _status, _binding
    with _lock:
        if cls._resolved or _resolving == threading.get_ident():
            return  # done, or a terminal built while the engine is being admitted
        requested = _requested()
        _resolving = threading.get_ident()
        try:
            if requested == "python":
                _status = ImplementationStatus(
                    requested, False, f"{ENVIRONMENT}=python"
                )
                cls._resolved = True
                return
            try:
                binding, library = _load(requested == "native")
            except _UnavailableError as error:
                _status = ImplementationStatus(requested, False, str(error))
                if requested == "native":
                    msg = f"{ENVIRONMENT}=native but {error}"
                    raise NativeAdmissionError(msg) from error
                cls._resolved = True
                return
            _binding = binding
            _status = ImplementationStatus(
                requested, True, "native engine admitted", library
            )
            cls._native = binding
            cls._resolved = True
        finally:
            _resolving = None


def override(
    cls: type[Terminal], binding: NativeBinding | None, library: str | None
) -> None:
    """Record an explicit class-wide ``install`` or ``uninstall``, ending the choice."""
    global _status, _binding
    with _lock:
        _binding = binding
        _status = ImplementationStatus(
            "explicit",
            binding is not None,
            "selected by _native_engine.install"
            if binding is not None
            else "removed by _native_engine.uninstall",
            library,
        )
        cls._resolved = True


def status() -> ImplementationStatus:
    """Report the first construction's outcome without loading anything."""
    binding = _binding
    current = _status
    if binding is not None and binding.disabled is not None:
        return ImplementationStatus(
            current.requested,
            False,
            f"native engine disabled after a failure: {binding.disabled}",
            current.library,
        )
    return current


def counters(reset: bool = False) -> dict[str, t.Any]:
    """Report the default engine's process-wide counters; empty while inactive."""
    binding = _binding
    return {} if binding is None else binding.counters(reset=reset)
