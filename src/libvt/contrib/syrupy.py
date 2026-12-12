"""Optional Amber snapshots for terminal publications."""

from __future__ import annotations

import importlib.util
import typing as t

from ._plugin_names import PluginEntryPoint

_entry_point = PluginEntryPoint(__name__)

if t.TYPE_CHECKING:
    import pytest

    from ._amber import VtSnapshotExtension
    from ._snapshot_fixture import vt_snapshot

__all__ = ["VtSnapshotExtension", "get_vt_snapshot_extension", "vt_snapshot"]


def get_vt_snapshot_extension() -> type[VtSnapshotExtension]:
    """Load the Amber extension when the snapshot extra is in use."""
    from ._amber import VtSnapshotExtension

    return VtSnapshotExtension


def __getattr__(name: str) -> object:
    if name == "VtSnapshotExtension":
        return get_vt_snapshot_extension()
    if name == "vt_snapshot":
        from ._snapshot_fixture import vt_snapshot

        return vt_snapshot
    raise AttributeError(name)


def __dir__() -> list[str]:
    names = set(globals())
    if importlib.util.find_spec("syrupy") is not None:
        names.add("VtSnapshotExtension")
    return sorted(names)


def pytest_configure(config: pytest.Config) -> None:
    """Register the fixture for consumers loading the extension as a pytest plugin."""
    from .pytest import pytest_configure as configure

    configure(config)
