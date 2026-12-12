"""Load a pytest integration once under its Python module name."""

from __future__ import annotations

import sys
import typing as t

if t.TYPE_CHECKING:
    import pytest


class PluginEntryPoint:
    """Bridge a historical pytest11 name and an explicit Python plugin name."""

    def __init__(self, module: str) -> None:
        self.module = module

    def pytest_addoption(self, pluginmanager: pytest.PytestPluginManager) -> None:
        """Register fixtures before command-line parsing, respecting -p no:NAME."""
        if not pluginmanager.is_blocked(self.module) and not pluginmanager.hasplugin(
            self.module
        ):
            pluginmanager.register(sys.modules[self.module], self.module)
