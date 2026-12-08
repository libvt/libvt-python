"""Launching a program that does not exist."""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import threading

import pytest

import libvt as vt
from libvt.aio import open_pty

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX terminal required")


def _resources() -> tuple[int, int, bool]:
    """Count open descriptors, live threads and whether any child process exists."""
    assert sys.platform != "win32", "POSIX only"
    try:
        os.waitpid(-1, os.WNOHANG)
        has_children = True
    except ChildProcessError:
        has_children = False
    descriptors = sum(1 for _ in pathlib.Path("/dev/fd").iterdir())
    return descriptors, threading.active_count(), has_children


def test_a_missing_executable_leaves_nothing_behind(tmp_path: pathlib.Path) -> None:
    """Every launch route reports the missing program and cleans up after itself."""
    missing = [str(tmp_path / "missing-program")]

    def with_spawn() -> None:
        with vt.spawn(missing):
            pytest.fail("a missing program started")

    def with_run() -> None:
        vt.run(missing)

    async def async_launches() -> None:
        for _ in range(20):
            with pytest.raises(FileNotFoundError):
                async with open_pty(missing):
                    pytest.fail("a missing program started")

    before = _resources()
    for launch in (with_spawn, with_run):
        for _ in range(20):
            with pytest.raises(FileNotFoundError):
                launch()
    asyncio.run(async_launches())
    assert _resources() == before
