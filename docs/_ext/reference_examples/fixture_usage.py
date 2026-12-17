"""Executable examples for libvt's function-scoped pytest and Syrupy fixtures."""

from __future__ import annotations

import asyncio
import os
import sys
import typing as t

import pytest

from libvt.events import Bell

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from syrupy.assertion import SnapshotAssertion

    from libvt import Terminal
    from libvt.contrib.pytest import (
        AsyncProcessFactory,
        ProcessFactory,
        PtyFactory,
        TerminalFactory,
        TmuxServer,
    )
    from libvt.parser import Parser
    from libvt.recorder import FlightRecorder


def test_factory_geometry(vt_factory: TerminalFactory) -> None:
    """Retain two independent viewport sizes inside one test."""
    narrow = vt_factory(rows=2, cols=3)
    wide = vt_factory(rows=2, cols=7)
    for term in (narrow, wide):
        term.feed(b"abcd")
    assert narrow.frame.lines == ("abc", "d")
    assert wide.frame.lines == ("abcd", "")


def test_process_factory(vt_spawn: ProcessFactory) -> None:
    """Launch a real child at the requested geometry."""
    child = vt_spawn(
        [sys.executable, "-c", "print('worker', flush=True)"], rows=3, cols=14
    )
    published = child.wait_for("worker", timeout=10)
    assert published.size == (3, 14)
    assert child.wait_exit(timeout=10) == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY fixture")
def test_pty_factory(vt_pty: PtyFactory) -> None:
    """Acquire an async context and check output produced by the child."""
    argv = [sys.executable, "-c", "print('size OK', flush=True)"]

    async def run() -> None:
        async with vt_pty(argv, rows=3, cols=16) as child:
            await child.wait_for("size OK", timeout=10)
            assert child.frame.size == (3, 16)

    asyncio.run(run())


def test_event_callback(vt_factory: TerminalFactory) -> None:
    """Create a terminal with a test-owned event callback."""
    events = []
    term = vt_factory(rows=1, cols=6, on_event=events.append)
    term.feed(b"ok\x07")
    assert term.frame.text == "ok"
    assert events == [Bell()]


def test_incremental_parser(vt_parser: Parser) -> None:
    """Feed a cursor query in two pieces."""
    from libvt.parser import Csi

    assert vt_parser.feed(b"\x1b[6") == []
    (item,) = vt_parser.feed(b"n")
    assert isinstance(item, Csi)
    assert (item.params.get(), item.final) == (6, "n")


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY fixture")
def test_pty_input(vt_pty: PtyFactory) -> None:
    """Check what a POSIX child acknowledges after submitted input."""
    code = "print('READY', flush=True); print('got '+input(), flush=True)"

    async def run() -> None:
        async with vt_pty([sys.executable, "-c", code]) as child:
            await child.wait_for("READY", timeout=10)
            await child.send_line("Ada")
            await child.drain()
            await child.wait_for("got Ada", timeout=10)
            assert child.frame.find("got Ada")

    asyncio.run(run())


def test_raw_tail(vt_terminal: Terminal, vt_recorder: FlightRecorder) -> None:
    """Read the same bytes processed by the default terminal."""
    vt_terminal.feed(b"AB\rX")
    assert vt_terminal.frame.text == "XB"
    assert vt_recorder.total_bytes == 4
    assert vt_recorder.tail(2) == b"\rX"


def test_spawn_ack(vt_spawn: ProcessFactory) -> None:
    """Wait for a prompt and an acknowledgment from one owned child."""
    code = "print('GO', flush=True); print('done '+input(), flush=True)"
    child = vt_spawn([sys.executable, "-c", code])
    child.wait_for("GO", timeout=10)
    child.send_line("task")
    assert child.wait_for("done task", timeout=10).find("done task")


def test_default_terminal(vt_terminal: Terminal) -> None:
    """Observe a style on the default function-scoped terminal."""
    vt_terminal.feed(b"\x1b[1mOK\x1b[0m")
    assert vt_terminal.frame[0, 0].style.bold
    assert vt_terminal.frame[0].text == "OK"


def test_saved_snapshot(
    vt_factory: TerminalFactory, vt_snapshot: SnapshotAssertion
) -> None:
    """Store an actual wide, bold cell and its physical row in the Amber file."""
    term = vt_factory(rows=1, cols=5)
    term.feed_text("\x1b[1m界OK\x1b[0m")
    assert term.frame == vt_snapshot


def test_async_geometry(vt_async_spawn: AsyncProcessFactory) -> None:
    """Check the geometry of a child owned by an async context."""

    async def run() -> None:
        argv = [sys.executable, "-c", "print('ready')"]
        async with vt_async_spawn(argv, rows=3, cols=12) as child:
            ready = await child.wait_for("ready")
            assert ready.size == (3, 12)

    asyncio.run(run())


def test_async_reply(vt_async_spawn: AsyncProcessFactory) -> None:
    """Read the reply before leaving the child's context."""

    async def run() -> None:
        code = "print('name?', flush=True); print('hello ' + input())"
        async with vt_async_spawn([sys.executable, "-c", code]) as child:
            await child.wait_for("name?")
            await child.send_line("Ada")
            assert "hello Ada" in (await child.wait_eof()).lines

    asyncio.run(run())


def test_pane_size(vt_tmux: TmuxServer) -> None:
    """Ask the server for the size of the pane it just created."""
    pane = vt_tmux.new_session("demo", "sh", rows=8, cols=40)
    size = vt_tmux.run("display-message", "-pt", pane, "#{pane_width}x#{pane_height}")
    assert size.strip() == "40x8"


def test_private_session(vt_tmux: TmuxServer) -> None:
    """Start a session and find it on this test's private socket."""
    vt_tmux.new_session("demo", "sh")
    names = vt_tmux.run("list-sessions", "-F", "#{session_name}")
    assert names.splitlines() == ["demo"]


def test_scaled_wait(
    vt_timeout: Callable[[float], float], vt_spawn: ProcessFactory
) -> None:
    """Pass a deadline in seconds to a wait for output."""
    child = vt_spawn([sys.executable, "-c", "print('ready')"])
    assert "ready" in child.wait_for("ready", timeout=vt_timeout(5)).lines
