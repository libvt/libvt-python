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
from collections import abc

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
    ``resolved`` tells whether the process choice has been finalized yet.
    """

    requested: str
    active: bool
    reason: str
    library: str | None = None
    resolved: bool = True


@dataclasses.dataclass(frozen=True, slots=True)
class EngineCounters:
    """Process-wide counters reported by the active native engine."""

    active: bool = False
    native_calls: int = 0
    bytes_applied: int = 0
    bytes_handed_back: int = 0
    publications: int = 0
    snapshots: int = 0
    rows_sealed: int = 0
    rows_copied: int = 0
    bytes_copied: int = 0
    allocations: int = 0
    live_bytes: int = 0
    peak_live_bytes: int = 0
    scrolls: int = 0
    csi_applied: int = 0
    sgr_applied: int = 0
    cursor_applied: int = 0
    erase_applied: int = 0
    rep_applied: int = 0
    rep_cells: int = 0
    strings_skipped: int = 0
    string_bytes: int = 0
    tokens: int = 0
    continuations: int = 0
    pending_reclaimed: int = 0
    styles_interned: int = 0
    hist_pushed: int = 0
    hist_evicted: int = 0
    hist_replaced: int = 0
    hist_views: int = 0
    hist_recycled: int = 0
    hist_loaded: int = 0
    styles_rolled: int = 0
    hist_compacted: int = 0
    hist_compact_saved: int = 0
    scalars: int = 0
    scalars_wide: int = 0
    joins: int = 0
    spacers: int = 0
    utf8_pending: int = 0
    links: int = 0
    links_live: int = 0
    attaches: int = 0
    detaches: int = 0
    tokens_applied: int = 0
    strategy: str | None = None
    mode: str | None = None
    disabled: str | None = None
    stops: dict[str, int] = dataclasses.field(default_factory=dict)
    csi_finals: dict[str, int] = dataclasses.field(default_factory=dict)
    refusals: dict[str, int] = dataclasses.field(default_factory=dict)
    handles: dict[str, int] = dataclasses.field(default_factory=dict)


def _int_value(raw: abc.Mapping[str, object], key: str) -> int:
    value = raw.get(key, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _opt_str(raw: abc.Mapping[str, object], key: str) -> str | None:
    value = raw.get(key)
    return value if isinstance(value, str) else None


def _int_map(raw: abc.Mapping[str, object], key: str) -> dict[str, int]:
    value = raw.get(key)
    if not isinstance(value, abc.Mapping):
        return {}
    return {
        str(k): int(v)
        for k, v in value.items()
        if isinstance(v, int) and not isinstance(v, bool)
    }


def _engine_counters(raw: abc.Mapping[str, object]) -> EngineCounters:
    handles = {
        key.removeprefix("runs_handle_"): value
        for key, value in raw.items()
        if key.startswith("runs_handle_")
        and isinstance(value, int)
        and not isinstance(value, bool)
    }
    return EngineCounters(
        active=True,
        native_calls=_int_value(raw, "native_calls"),
        bytes_applied=_int_value(raw, "bytes_applied"),
        bytes_handed_back=_int_value(raw, "bytes_handed_back"),
        publications=_int_value(raw, "publications"),
        snapshots=_int_value(raw, "snapshots"),
        rows_sealed=_int_value(raw, "rows_sealed"),
        rows_copied=_int_value(raw, "rows_copied"),
        bytes_copied=_int_value(raw, "bytes_copied"),
        allocations=_int_value(raw, "allocations"),
        live_bytes=_int_value(raw, "live_bytes"),
        peak_live_bytes=_int_value(raw, "peak_live_bytes"),
        scrolls=_int_value(raw, "scrolls"),
        csi_applied=_int_value(raw, "csi_applied"),
        sgr_applied=_int_value(raw, "sgr_applied"),
        cursor_applied=_int_value(raw, "cursor_applied"),
        erase_applied=_int_value(raw, "erase_applied"),
        rep_applied=_int_value(raw, "rep_applied"),
        rep_cells=_int_value(raw, "rep_cells"),
        strings_skipped=_int_value(raw, "strings_skipped"),
        string_bytes=_int_value(raw, "string_bytes"),
        tokens=_int_value(raw, "tokens"),
        continuations=_int_value(raw, "continuations"),
        pending_reclaimed=_int_value(raw, "pending_reclaimed"),
        styles_interned=_int_value(raw, "styles_interned"),
        hist_pushed=_int_value(raw, "hist_pushed"),
        hist_evicted=_int_value(raw, "hist_evicted"),
        hist_replaced=_int_value(raw, "hist_replaced"),
        hist_views=_int_value(raw, "hist_views"),
        hist_recycled=_int_value(raw, "hist_recycled"),
        hist_loaded=_int_value(raw, "hist_loaded"),
        styles_rolled=_int_value(raw, "styles_rolled"),
        hist_compacted=_int_value(raw, "hist_compacted"),
        hist_compact_saved=_int_value(raw, "hist_compact_saved"),
        scalars=_int_value(raw, "scalars"),
        scalars_wide=_int_value(raw, "scalars_wide"),
        joins=_int_value(raw, "joins"),
        spacers=_int_value(raw, "spacers"),
        utf8_pending=_int_value(raw, "utf8_pending"),
        links=_int_value(raw, "links"),
        links_live=_int_value(raw, "links_live"),
        attaches=_int_value(raw, "attaches"),
        detaches=_int_value(raw, "detaches"),
        tokens_applied=_int_value(raw, "tokens_applied"),
        strategy=_opt_str(raw, "strategy"),
        mode=_opt_str(raw, "mode"),
        disabled=_opt_str(raw, "disabled"),
        stops=_int_map(raw, "stops"),
        csi_finals=_int_map(raw, "csi_finals"),
        refusals=_int_map(raw, "refusals"),
        handles=handles,
    )


class _UnavailableError(Exception):
    """The engine cannot be used; the message is the introspectable reason."""


_lock = threading.RLock()
_resolving: int | None = None  # thread id that is inside resolve(), for re-entry
_status = ImplementationStatus("auto", False, "not yet resolved", resolved=False)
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
    if not current.resolved:
        requested = os.environ.get(ENVIRONMENT, "").strip().lower() or "auto"
        return ImplementationStatus(
            requested, False, current.reason, None, resolved=False
        )
    if binding is not None and binding.disabled is not None:
        return ImplementationStatus(
            current.requested,
            False,
            f"native engine disabled after a failure: {binding.disabled}",
            current.library,
        )
    return current


def counters(reset: bool = False) -> EngineCounters:
    """Report the default engine's process-wide counters; inactive until active."""
    binding = _binding
    return (
        EngineCounters()
        if binding is None
        else _engine_counters(binding.counters(reset=reset))
    )
