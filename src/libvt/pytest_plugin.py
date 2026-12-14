"""Compatibility names for the fixtures implemented by libvt.contrib.pytest."""

from __future__ import annotations

import typing as t

from .contrib import pytest as _plugin

pytest_plugins = ("libvt.contrib.pytest",)

if t.TYPE_CHECKING:
    from .contrib.pytest import (
        AsyncProcessFactory,
        ProcessFactory,
        PtyFactory,
        TerminalFactory,
        TmuxServer,
        pytest_addoption,
        pytest_assertrepr_compare,
        pytest_configure,
        pytest_runtest_makereport,
        vt_async_spawn,
        vt_factory,
        vt_parser,
        vt_pty,
        vt_recorder,
        vt_spawn,
        vt_terminal,
        vt_timeout,
        vt_tmux,
    )

    __all__ = [
        "AsyncProcessFactory",
        "ProcessFactory",
        "PtyFactory",
        "TerminalFactory",
        "TmuxServer",
        "pytest_addoption",
        "pytest_assertrepr_compare",
        "pytest_configure",
        "pytest_runtest_makereport",
        "vt_async_spawn",
        "vt_factory",
        "vt_parser",
        "vt_pty",
        "vt_recorder",
        "vt_spawn",
        "vt_terminal",
        "vt_timeout",
        "vt_tmux",
    ]
else:
    __all__ = _plugin.__all__


def __getattr__(name: str) -> object:
    """Preserve explicit imports without registering a second fixture owner."""
    if name in __all__:
        return getattr(_plugin, name)
    raise AttributeError(name)
