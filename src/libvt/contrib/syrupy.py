"""Optional Amber snapshots for terminal publications."""

from __future__ import annotations

import sys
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
    """Keep the adapter out of the names pytest reads during registration."""
    if name == "VtSnapshotExtension":
        return get_vt_snapshot_extension()
    if name == "vt_snapshot":
        from ._snapshot_fixture import vt_snapshot

        return vt_snapshot
    raise AttributeError(name)


def __dir__() -> list[str]:
    """Show the extension once loaded, without making pytest import it on startup."""
    names = set(globals())
    if "libvt.contrib._amber" in sys.modules:
        names.add("VtSnapshotExtension")
    return sorted(names)


def pytest_configure(config: pytest.Config) -> None:
    """Register the fixture for consumers loading the extension as a pytest plugin."""
    from .pytest import pytest_configure as configure

    configure(config)
