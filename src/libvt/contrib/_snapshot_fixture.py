"""Explicit imports of the optional pytest fixture."""

from __future__ import annotations

import typing as t

import pytest

if t.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


def _explicit_assertion(request: pytest.FixtureRequest) -> SnapshotAssertion:
    """Use a published frame for the assertion, or skip when Syrupy is disabled."""
    if not request.config.pluginmanager.hasplugin("syrupy"):
        pytest.skip("the snapshot requires the Syrupy plugin")
    from ._amber import VtSnapshotExtension

    assertion: SnapshotAssertion = request.getfixturevalue("snapshot")
    return assertion.with_defaults(extension_class=VtSnapshotExtension)


vt_snapshot = pytest.fixture(_explicit_assertion)
