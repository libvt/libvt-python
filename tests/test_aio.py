"""Tests for ``libvt.aio`` async terminal streams and POSIX PTY sessions."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import contextvars
import dataclasses
import errno
import importlib.util
import os
import pathlib
import runpy
import socket
import struct
import subprocess
import sys
import time
import typing as t

import pytest

import libvt
from libvt.aio import (
    AsyncSession,
    AsyncTerminalStream,
    PtySession,
    _pack_winsize,
    open_pty,
)
from libvt.aio._pty_driver import (
    _DARWIN_PTY_DRIVER,
    _LINUX_PTY_DRIVER,
    _POSIX_PTY_DRIVER,
    _PosixPtyDriver,
    _pty_driver_for_platform,
)
from libvt.config import ColorScheme, ScreenBehavior
from libvt.events import RenderHoldChanged
from libvt.exc import TerminalTimeoutError, UnsafePasteError
from libvt.input import MouseAction, MouseButton, MouseEvent
from libvt.modes import Mode
from libvt.parser import ParserState
from libvt.pytest_plugin import PtyFactory, TerminalFactory
from libvt.recorder import find_flight_recorder
from libvt.snapshot import CellSpan


class _MemoryWriter:
    """In-memory writer stub capturing outbound DSR/DA reply bytes."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes, /) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


@pytest.mark.parametrize("activate", ["start", "pump", "send"])
async def test_prepared_successor_claims_reply_writer(activate: str) -> None:
    """Deliver unsolicited replies to the successor ahead of user input."""
    terminal = libvt.Terminal()
    old_writer, new_writer = _MemoryWriter(), _MemoryWriter()
    predecessor = AsyncTerminalStream(
        asyncio.StreamReader(), old_writer, terminal=terminal
    )
    reader = asyncio.StreamReader()
    successor = AsyncTerminalStream(reader, new_writer, terminal=terminal)
    await predecessor.aclose()

    try:
        terminal.feed(b"\x1b[?2031h")
        if activate == "start":
            successor.start()
        elif activate == "pump":
            reader.feed_data(b"READY")
            assert await successor.pump_once()
        terminal.set_theme(scheme=ColorScheme.LIGHT)
        if activate != "send":
            assert bytes(new_writer.buffer) == b"\x1b[?997;2n"

        await predecessor.aclose()
        terminal.enqueue_reply(b"-")
        successor.send(b"|")
        await successor.drain()
        assert bytes(new_writer.buffer) == b"\x1b[?997;2n-|"
        assert old_writer.buffer == b""
    finally:
        await successor.aclose()


async def test_read_only_stream_leaves_reply_writer_available() -> None:
    """Attach a writer after constructing a read-only stream."""
    terminal = libvt.Terminal()
    read_only = AsyncTerminalStream(asyncio.StreamReader(), terminal=terminal)
    writer = _MemoryWriter()
    async with AsyncTerminalStream(
        asyncio.StreamReader(), writer, terminal=terminal
    ) as stream:
        terminal.enqueue_reply(b"reply")
        assert writer.buffer == b"reply"
        await read_only.aclose()
        terminal.enqueue_reply(b"!")
        await stream.drain()
        assert writer.buffer == b"reply!"


async def test_successor_reports_reply_write_error_before_sending_input() -> None:
    """Keep later input out of the writer if the earlier reply fails."""

    class RejectFirstWrite(_MemoryWriter):
        def write(self, data: bytes, /) -> None:
            super().write(data)
            if len(self.buffer) == len(data):
                raise OSError(errno.EIO, "reply write failed")

    terminal = libvt.Terminal()
    predecessor = AsyncTerminalStream(
        asyncio.StreamReader(), _MemoryWriter(), terminal=terminal
    )
    writer = RejectFirstWrite()
    successor = AsyncTerminalStream(asyncio.StreamReader(), writer, terminal=terminal)
    try:
        await predecessor.aclose()
        terminal.enqueue_reply(b"reply")
        with pytest.raises(OSError, match="reply write failed"):
            successor.send(b"input")
        assert writer.buffer == b"reply"
    finally:
        await successor.aclose()


async def test_async_terminal_stream_sync_coalescing_replies_and_timeout() -> None:
    """``AsyncTerminalStream`` coalesces ``?2026``, flushes DSR, and formats errors."""
    reader = asyncio.StreamReader()
    writer = _MemoryWriter()
    stream = AsyncTerminalStream(
        reader,
        writer,
        rows=4,
        cols=20,
        sync_timeout=0.01,
    )

    reader.feed_data(b"base\x1b[?2026h\x1b[Hwedged\x1b[6n")
    snap = await stream.wait_for("wedged", timeout=0.2)
    assert snap[0].text == "wedged"
    assert bytes(writer.buffer) == b"\x1b[1;7R"

    # Out-of-band enqueue_reply and ?2031 set_theme wake an idle stream writer.
    reader.feed_data(b"\x1b[?2031h")
    await stream.pump_once()
    stream.terminal.enqueue_reply(b"\x1b]52;c;aGk=\x07")
    stream.terminal.set_theme(scheme=ColorScheme.LIGHT)
    await stream.drain()
    assert bytes(writer.buffer) == b"\x1b[1;7R\x1b]52;c;aGk=\x07\x1b[?997;2n"
    await stream.aclose()
    assert stream.terminal._on_reply_queued is None

    async with AsyncTerminalStream(
        asyncio.StreamReader(),
        rows=2,
        cols=14,
        sync_timeout=0.01,
    ) as bg_stream:
        bg_stream.reader.feed_data(b"\x1b[?2026h\x1b[Hatomic-ok\x1b[?2026l")
        snap2 = await bg_stream.wait_for("atomic-ok", timeout=0.2)
        assert snap2[0].text == "atomic-ok"

        bg_stream.reader.feed_data(b"\x1b]0;stuck")
        with pytest.raises(TerminalTimeoutError) as exc_info:
            await bg_stream.wait_for("missing", timeout=0.005)
        err = exc_info.value
        assert err.parser_state == ParserState.OSC_STRING
        assert b"\x1b]0;stuck" in err.recent_bytes
        assert "\n" not in str(err)
        assert any("Flight Recorder:" in n for n in err.__notes__)

        with pytest.raises(TerminalTimeoutError) as quiet_exc:
            await bg_stream.wait_for("missing", timeout=0.005, attach_note=False)
        assert not hasattr(quiet_exc.value, "__notes__")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_open_pty_controlling_tty_signals_sigpipe_and_reap() -> None:
    """``open_pty`` configures ``TIOCSCTTY``, signals, and process-group cleanup."""
    with pytest.raises(FileNotFoundError):
        async with open_pty(("definitely-missing-libvt-command-xyz",)):
            pass

    host = socket.gethostname()
    child_code = (
        "import os, signal, sys, time\n"
        "tty_fd = os.open('/dev/tty', os.O_RDWR)\n"
        "os.close(tty_fd)\n"
        "fg_ok = (os.tcgetpgrp(0) == os.getpid())\n"
        # Verify preexec restored default SIGPIPE disposition before Python overrides it
        # in child exec targets by inspecting inherited mask/bg process group behavior.
        "bg_pid = os.fork()\n"
        "if bg_pid == 0:\n"
        "    time.sleep(30)\n"
        "    os._exit(0)\n"
        "winch = False\n"
        "def _on_winch(s, f):\n"
        "    global winch\n"
        "    winch = True\n"
        "signal.signal(signal.SIGWINCH, _on_winch)\n"
        f"sys.stdout.write('\\x1b]7;file://{host}/var/tmp\\x07')\n"
        "sys.stdout.write('\\x1b]7501;state=working:id=job\\x1b\\\\')\n"
        "sys.stdout.write(f'CTTY={fg_ok} BG={bg_pid} \\x1b[6n')\n"
        "sys.stdout.flush()\n"
        "reply = b''\n"
        "while not reply.endswith(b'R'):\n"
        "    ch = sys.stdin.buffer.read(1)\n"
        "    if not ch: break\n"
        "    reply += ch\n"
        "print('DSR=' + repr(reply.decode('ascii', 'replace')), flush=True)\n"
        "while not winch:\n"
        "    time.sleep(0.01)\n"
        "try:\n"
        "    print('WINCH=1', flush=True)\n"
        "    while True:\n"
        "        time.sleep(0.05)\n"
        "except KeyboardInterrupt:\n"
        "    print('SIGINT=1', flush=True)\n"
    )
    async with open_pty(
        (sys.executable, "-u", "-c", child_code),
        rows=8,
        cols=60,
        tty_mode="cbreak",
        policy=libvt.Policy(allow_passthrough=True),
    ) as pty_sess:
        await pty_sess.wait_for("DSR='\\x1b[1;", timeout=3.0)
        assert "CTTY=True" in pty_sess.terminal.text
        assert pty_sess.terminal.cwd == "/var/tmp"
        assert "job" in pty_sess.terminal.program_statuses
        pty_sess.resize(rows=10, cols=70)
        await pty_sess.wait_for("WINCH=1", timeout=3.0)
        pty_sess.send(b"\x03")
        await pty_sess.wait_for("SIGINT=1", timeout=3.0)
    assert pty_sess.terminal.program_statuses == {}

    # Fast-exiting child drains final PTY bytes cleanly across Linux EIO / Darwin EOF.
    async with open_pty(
        (
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('FAST_EXIT_DRAIN_OK\\n'); sys.stdout.flush()",
        ),
    ) as fast_sess:
        snap_fast = await fast_sess.wait_for("FAST_EXIT_DRAIN_OK", timeout=3.0)
        assert "FAST_EXIT_DRAIN_OK" in snap_fast.text


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_pty_process_group_fixture_import_and_script(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """Doctest collection can import the worker. Only its script can exit."""
    fixture = pathlib.Path(__file__).parent / "fixtures" / "pty_process_group.py"
    monkeypatch.setattr(sys, "platform", platform)
    runpy.run_path(str(fixture))
    with pytest.raises(SystemExit) as skipped:
        runpy.run_path(str(fixture), run_name="__main__")
    assert skipped.value.code == 77


@pytest.mark.skipif(sys.platform != "linux", reason="requires a Linux group pidfd")
@pytest.mark.parametrize("finish", ["natural", "abort", "cancel"])
def test_pty_process_group_lifetime(finish: str, tmp_path: pathlib.Path) -> None:
    """Exercise the native worker in a subprocess that can reap its descendants."""
    fixture = pathlib.Path(__file__).parent / "fixtures" / "pty_process_group.py"
    result = subprocess.run(
        (sys.executable, str(fixture), finish),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        start_new_session=True,
        check=False,
    )
    if result.returncode == 77:
        pytest.skip("Linux does not expose process-group signaling through pidfd")
    assert result.returncode == 0, result.stderr


async def test_stream_eof_aclose_and_straddling_sync_frame_wakeups() -> None:
    """``AsyncTerminalStream`` expires ``?2026`` on EOF/aclose and wakes mid-chunk."""
    reader = asyncio.StreamReader()
    stream = AsyncTerminalStream(reader, rows=3, cols=24, sync_timeout=10.0)
    reader.feed_data(b"before\x1b[?2026hCRASH_REASON")
    reader.feed_eof()
    await stream.pump_once()
    assert stream.terminal.synchronized is False
    assert stream.terminal.committed.text == "beforeCRASH_REASON"

    aclose_r = asyncio.StreamReader()
    aclose_s = AsyncTerminalStream(aclose_r, rows=2, cols=20, sync_timeout=10.0)
    aclose_r.feed_data(b"init\x1b[?2026hHELD_ON_CLOSE")
    await aclose_s.pump_once()
    assert aclose_s.terminal.synchronized is True
    await aclose_s.aclose()
    assert aclose_s.terminal.synchronized is False
    assert aclose_s.terminal.committed.text == "initHELD_ON_CLOSE"

    async with AsyncTerminalStream(
        asyncio.StreamReader(),
        rows=2,
        cols=20,
        sync_timeout=10.0,
    ) as straddle:
        waiter = asyncio.create_task(straddle.wait_for("FRAME_ONE", timeout=0.3))
        await asyncio.sleep(0)
        straddle.reader.feed_data(
            b"\x1b[?2026h\x1b[HFRAME_ONE\x1b[?2026l\x1b[?2026h\x1b[HFRAME_TWO"
        )
        snap = await waiter
        assert snap[0].text == "FRAME_ONE"
        assert straddle.terminal.synchronized is True
        with pytest.raises(TerminalTimeoutError):
            await straddle.wait_for("FRAME_TWO", timeout=0.01)
    assert straddle.terminal.synchronized is False
    assert straddle.terminal.committed[0].text == "FRAME_TWO"

    async with AsyncTerminalStream(
        asyncio.StreamReader(),
        rows=2,
        cols=20,
        sync_timeout=0.02,
    ) as timer_stream:
        w2 = asyncio.create_task(timer_stream.wait_for("WEDGED", timeout=5.0))
        await asyncio.sleep(0)
        timer_stream.reader.feed_data(b"\x1b[?2026hWEDGED")
        snap_w2 = await asyncio.wait_for(w2, timeout=0.4)
        assert snap_w2[0].text == "WEDGED"

    mode_term = libvt.Terminal(rows=2, cols=20)
    mode_term.feed(b"BEFORE\x1b[?2026h\x1b[HAFTER")
    mode_term.modes.set_mode(Mode.SYNCHRONIZED_OUTPUT, enabled=False)
    mode_term.feed(b" NEW")
    assert mode_term.synchronized is False
    assert mode_term.committed.text == "AFTER NEW"
    with pytest.raises(ValueError, match="finite"):
        AsyncTerminalStream(asyncio.StreamReader(), sync_timeout=float("inf"))


async def test_aio_lazy_posix_imports_under_win32_simulation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``libvt.aio`` imports cleanly when POSIX PTY modules are unavailable."""
    for mod_name in ("pty", "termios", "tty", "fcntl"):
        monkeypatch.setitem(sys.modules, mod_name, None)
    aio_dir = pathlib.Path(libvt.__file__).resolve().parent / "aio"
    spec = importlib.util.spec_from_file_location(
        "_libvt_aio_win_check",
        aio_dir / "__init__.py",
        submodule_search_locations=[str(aio_dir)],
    )
    assert spec is not None and spec.loader is not None
    fresh_mod = importlib.util.module_from_spec(spec)
    sys.modules["_libvt_aio_win_check"] = fresh_mod
    try:
        spec.loader.exec_module(fresh_mod)
        r = asyncio.StreamReader()
        s = fresh_mod.AsyncTerminalStream(r, rows=2, cols=10)
        assert s.terminal.rows == 2
        monkeypatch.setattr(sys, "platform", "win32")
        with pytest.raises(NotImplementedError, match="POSIX"):
            async with fresh_mod.open_pty(("python",)):
                pass
        await asyncio.sleep(0)
    finally:
        for key in list(sys.modules):
            if key == "_libvt_aio_win_check" or key.startswith("_libvt_aio_win_check."):
                sys.modules.pop(key, None)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_pty_session_write_queue_paste_ordering_resize_and_cancel() -> None:
    """``PtySession`` buffers pastes, orders replies, flushes ?2048, and closes."""
    child_code = (
        "import sys\n"
        "sys.stdout.write('\\x1b[?2004h\\x1b[?2048hREADY\\n')\n"
        "sys.stdout.flush()\n"
        "buf = bytearray(sys.stdin.buffer.read(512))\n"
        "sys.stdout.write('\\x1b[6n')\n"
        "sys.stdout.flush()\n"
        "target = 24576 + 12\n"
        "while len(buf) < target:\n"
        "    chunk = sys.stdin.buffer.read(min(4096, target - len(buf)))\n"
        "    if not chunk: break\n"
        "    buf.extend(chunk)\n"
        "while not (b'R' in buf[target:] and b't' in buf[target:]):\n"
        "    ch = sys.stdin.buffer.read(1)\n"
        "    if not ch: break\n"
        "    buf.extend(ch)\n"
        "paste_ok = buf[:target] == (b'\\x1b[200~' + b'P' * 24576 + b'\\x1b[201~')\n"
        "tail = bytes(buf[target:])\n"
        "dsr_ok = b'R' in tail\n"
        "rsz_ok = b'\\x1b[48;12;64;192;512t' in tail\n"
        "import fcntl, struct, termios\n"
        "ws = struct.unpack('HHHH', fcntl.ioctl(0, termios.TIOCGWINSZ, b'\\x00' * 8))\n"
        "ws_ok = ws == (12, 64, 512, 192)\n"
        "sys.stdout.write(\n"
        "    f'PASTE={paste_ok} DSR={dsr_ok} RSZ={rsz_ok} WS={ws_ok}'"
        " + '\\x1b[?2026hTAIL_EOF'\n"
        ")\n"
        "sys.stdout.flush()\n"
    )
    with pytest.raises(ValueError, match="rows and cols"):
        async with open_pty((sys.executable, "-c", "pass"), rows=0):
            pass
    async with open_pty(
        (sys.executable, "-u", "-c", child_code),
        rows=6,
        cols=50,
        tty_mode="raw",
        sync_timeout=10.0,
        write_high_water=0,
    ) as sess:
        with pytest.raises(ValueError, match="rows and cols"):
            sess.resize(rows=70_000, cols=50)
        with pytest.raises(TypeError):
            t.cast("t.Any", sess).send(12345)
        await sess.wait_for("READY", timeout=3.0)
        sess.paste("P" * 24_576)
        sess.resize(rows=12, cols=64)
        await sess.drain()
        snap = await sess.wait_for("TAIL_EOF", timeout=3.0)
        assert "PASTE=True" in snap.text
        assert "DSR=True" in snap.text
        assert "RSZ=True" in snap.text
        assert "WS=True" in snap.text
    assert sess.terminal.synchronized is False
    packed_ws = _pack_winsize(
        1_000,
        1_000,
        libvt.Profile(screen=ScreenBehavior(cell_width_px=100, cell_height_px=100)),
    )
    assert struct.unpack("HHHH", packed_ws) == (1_000, 1_000, 65_535, 65_535)
    gen_after_close = sess.terminal.committed_generation
    await sess.aclose()
    assert sess.terminal.committed_generation == gen_after_close

    async with open_pty(
        (sys.executable, "-c", "import time; time.sleep(5)"),
        tty_mode="raw",
        max_write_buffer=32_768,
    ) as hw_sess:
        hw_sess.send(b"x" * 16_384)
        await asyncio.wait_for(hw_sess.drain(), timeout=0.2)

    # Verify master_fd closes even if CancelledError interrupts aclose()/open_pty.
    ign_code = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "sys.stdout.write('UP\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    captured_fd = -1

    async def _run_and_hang_close() -> None:
        nonlocal captured_fd
        async with open_pty((sys.executable, "-u", "-c", ign_code)) as s2:
            captured_fd = s2._master_fd
            await s2.wait_for("UP", timeout=3.0)
            await asyncio.sleep(10.0)

    t_cancel = asyncio.create_task(_run_and_hang_close())
    while captured_fd < 0:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    t_cancel.cancel()
    await asyncio.sleep(0.05)
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel
    with pytest.raises(OSError) as fd_exc:  # noqa: PT011
        os.fstat(captured_fd)
    assert fd_exc.value.errno == errno.EBADF


class _StalledDrainWriter:
    """Writer stub whose ``drain()`` blocks until ``release`` is set."""

    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.eof_marked = False
        self.closed = False
        self.release = asyncio.Event()

    def write(self, data: bytes, /) -> None:
        self.frames.append(bytes(data))

    async def drain(self) -> None:
        await self.release.wait()

    def write_eof(self) -> None:
        self.eof_marked = True

    def close(self) -> None:
        self.closed = True
        self.release.set()

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


@pytest.mark.parametrize("close_first", [False, True])
async def test_stream_drain_reports_writes_aborted_by_close(close_first: bool) -> None:
    """Report an aborted queue and preserve successful FIFO delivery."""
    writer = _StalledDrainWriter()
    async with AsyncTerminalStream(asyncio.StreamReader(), writer) as stream:
        stream.send(b"one/")
        stream.send(b"two")
        waiter = asyncio.create_task(stream.drain())
        await asyncio.sleep(0)
        assert not waiter.done()
        if close_first:
            await stream.aclose()
            with pytest.raises(
                OSError, match="session closed before queued writes"
            ) as failure:
                await waiter
            assert failure.value.errno == errno.ECANCELED
        else:
            writer.release.set()
            await waiter
            await stream.aclose()
            await stream.drain()
    assert writer.frames == ([b"one/"] if close_first else [b"one/", b"two"])


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX PTY")
async def test_pty_drain_reports_writes_aborted_by_close() -> None:
    """Wake a drain waiting for a real PTY that has stopped reading."""
    child = (sys.executable, "-u", "-c", "import time; print('ready'); time.sleep(12)")
    async with open_pty(child, tty_mode="raw", write_high_water=0) as session:
        await session.wait_for("ready", timeout=3)
        session.send(b"X" * 262_144)
        assert session.write_buffer_size > 0
        waiter = asyncio.create_task(session.drain())
        await asyncio.sleep(0)
        assert not waiter.done()
        await session.aclose()
        with pytest.raises(
            OSError, match="session closed before queued writes"
        ) as failure:
            await waiter
        assert failure.value.errno == errno.ECANCELED


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX PTY")
async def test_pty_closing_rejects_new_writes() -> None:
    """Stop accepting writes before signaling the process group."""
    code = (
        "import signal,time;"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN);"
        "print('ready', flush=True);time.sleep(12)"
    )
    async with open_pty((sys.executable, "-u", "-c", code)) as session:
        await session.wait_for("ready", timeout=3)
        closing = asyncio.create_task(session.aclose())
        try:
            await asyncio.sleep(0)
            with pytest.raises(OSError, match="PTY session is closing") as failure:
                session.send(b"new input")
            assert failure.value.errno == errno.EBADF
        finally:
            await closing


async def test_async_session_bidirectional_nonblocking_paste_and_mouse_dedup() -> None:
    """``AsyncTerminalStream`` satisfies ``AsyncSession`` without reader deadlocks."""
    reader = asyncio.StreamReader()
    stalled = _StalledDrainWriter()
    async with AsyncTerminalStream(
        reader,
        stalled,
        rows=4,
        cols=30,
        write_high_water=0,
    ) as stream:
        assert isinstance(stream, AsyncSession)
        reader.feed_data(b"\x1b[?2004h\x1b[?1002;1006hREADY")
        await stream.wait_for("READY", timeout=0.5)

        # Outbound paste() stalls in writer.drain(), yet inbound reader keeps pumping
        # and auto-replies queue behind the atomic bracketed paste without splitting it!
        stream.paste("hello\nworld")
        reader.feed_data(b"\r\nAFTER_STALL\x1b[6n")
        snap = await stream.wait_for("AFTER_STALL", timeout=0.5)
        assert "AFTER_STALL" in snap.text

        # ?1002 duplicate drag cell is filtered by stream.send_event()!
        stream.send_event(
            MouseEvent(button=MouseButton.LEFT, action=MouseAction.PRESS, row=0, col=1)
        )
        stream.send_event(
            MouseEvent(button=MouseButton.LEFT, action=MouseAction.MOVE, row=0, col=1)
        )
        stream.send_event(
            MouseEvent(button=MouseButton.LEFT, action=MouseAction.MOVE, row=0, col=2)
        )
        stream.send_key("enter")
        stream.write_eof()

        stalled.release.set()
        await stream.drain()

    assert stalled.frames == [
        b"\x1b[200~hello\nworld\x1b[201~",
        b"\x1b[2;12R",
        b"\x1b[<0;2;1M",
        b"\x1b[<32;3;1M",
        b"\r",
    ]
    assert stalled.eof_marked is True

    # Default write_high_water drains all queued frames + write_eof(), pre-loop
    # writes start flushing on start(), idle _writer_loop clears _write_wakeup,
    # and TLS NotImplementedError on idle write_eof() is suppressed cleanly.
    class _AsyncDrainWriter:
        def __init__(self) -> None:
            self.frames: list[bytes] = []
            self.eof_marked = False

        def write(self, data: bytes, /) -> None:
            self.frames.append(bytes(data))

        async def drain(self) -> None:
            await asyncio.sleep(0)

        def write_eof(self) -> None:
            self.eof_marked = True

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            await asyncio.sleep(0)

    def_w = _AsyncDrainWriter()
    async with AsyncTerminalStream(asyncio.StreamReader(), def_w) as def_stream:
        def_stream.send("one\n")
        def_stream.send("two\n")
        def_stream.send("three\n")
        def_stream.write_eof()
        await def_stream.drain()
    assert def_w.frames == [b"one\n", b"two\n", b"three\n"]
    assert def_w.eof_marked is True

    pre_r = asyncio.StreamReader()
    pre_w = _AsyncDrainWriter()
    pre_stream = AsyncTerminalStream(pre_r, pre_w)
    pre_stream.send("pre1;")
    pre_stream.send("pre2")
    async with pre_stream:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert pre_w.frames == [b"pre1;", b"pre2"]
        assert pre_stream._write_wakeup.is_set() is False

    class _TlsNoEofWriter(_AsyncDrainWriter):
        def write_eof(self) -> None:
            raise NotImplementedError

    async with AsyncTerminalStream(
        asyncio.StreamReader(),
        _TlsNoEofWriter(),
    ) as tls_stream:
        tls_stream.write_eof()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_pty_rejects_bare_argv_before_allocating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command boundary rejects a bare string before opening descriptors."""
    import pty

    def unexpected_open() -> tuple[int, int]:
        pytest.fail("invalid argv reached PTY allocation")

    monkeypatch.setattr(pty, "openpty", unexpected_open)
    with pytest.raises(TypeError, match=r"argv.*sequence.*strings"):
        async with open_pty(sys.executable):
            pytest.fail("invalid argv started a process")
    with pytest.raises(ValueError, match="empty"):
        async with open_pty([]):
            pytest.fail("empty argv started a process")


async def test_stream_send_accepts_strided_and_empty_multidim_memoryviews() -> None:
    """``AsyncTerminalStream.send`` writes logical bytes for strided and empty views."""
    writer = _MemoryWriter()
    strided_buf = bytearray(b"A_B_C_D_")
    two_d_buf = bytearray(b"IJKL")

    async with AsyncTerminalStream(asyncio.StreamReader(), writer) as stream:
        with (
            memoryview(b"abcd") as empty_raw,
            empty_raw.cast("B", shape=(2, 2)) as empty_cast,
            empty_cast[:0] as empty_2d,
            memoryview(strided_buf) as strided_raw,
            strided_raw[::2] as strided,
            memoryview(b"HGFE") as rev_raw,
            rev_raw[::-1] as rev,
            memoryview(two_d_buf) as two_d_raw,
            two_d_raw.cast("B", shape=(2, 2)) as two_d,
        ):
            stream.send(empty_2d)
            stream.send(empty_2d)
            stream.send(strided)
            stream.send(rev)
            stream.send(two_d)
            await stream.drain()

    strided_buf.append(0)
    two_d_buf.append(0)
    assert bytes(writer.buffer) == b"ABCDEFGHIJKL"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_pty_session_send_accepts_strided_and_empty_multidim_memoryviews() -> (
    None
):
    """``PtySession.send`` writes logical bytes and releases intermediate views."""
    child_code = (
        "import sys\n"
        "sys.stdout.write('READY\\n')\n"
        "sys.stdout.flush()\n"
        "buf = bytearray()\n"
        "while len(buf) < 12:\n"
        "    chunk = sys.stdin.buffer.read(12 - len(buf))\n"
        "    if not chunk:\n"
        "        break\n"
        "    buf.extend(chunk)\n"
        "sys.stdout.write('GOT=' + buf.decode('ascii') + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    strided_buf = bytearray(b"A_B_C_D_")
    two_d_buf = bytearray(b"IJKL")

    async with open_pty(
        (sys.executable, "-u", "-c", child_code),
        rows=4,
        cols=40,
        tty_mode="raw",
    ) as sess:
        await sess.wait_for("READY", timeout=3.0)
        # Empty multi-D view twice verifies no shared singleton is released.
        with (
            memoryview(b"abcd") as empty_raw,
            empty_raw.cast("B", shape=(2, 2)) as empty_cast,
            empty_cast[:0] as empty_2d,
        ):
            sess.send(empty_2d)
            sess.send(empty_2d)
        with memoryview(strided_buf) as strided_raw, strided_raw[::2] as strided:
            sess.send(strided)
        strided_buf.append(0)
        with memoryview(b"HGFE") as rev_raw, rev_raw[::-1] as rev:
            sess.send(rev)
        with (
            memoryview(two_d_buf) as two_d_raw,
            two_d_raw.cast("B", shape=(2, 2)) as two_d,
        ):
            sess.send(two_d)
        two_d_buf.append(0)
        await sess.drain()
        snap = await sess.wait_for("GOT=ABCDEFGHIJKL", timeout=3.0)
        assert "GOT=ABCDEFGHIJKL" in snap.text


class _CountingReader(asyncio.StreamReader):
    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()
        self.active_reads = 0
        self.peak_reads = 0

    async def read(self, n: int = -1) -> bytes:
        self.active_reads += 1
        self.peak_reads = max(self.peak_reads, self.active_reads)
        self.reading.set()
        try:
            return await super().read(n)
        finally:
            self.active_reads -= 1


@pytest.mark.parametrize("direct", [False, True], ids=["wait", "pump"])
async def test_closed_foreground_reader_releases_successor(direct: bool) -> None:
    """Leave bytes supplied after close for the next reader."""
    reader = _CountingReader()
    stream = AsyncTerminalStream(reader, rows=2, cols=8)
    if direct:
        pump = asyncio.create_task(stream.pump_once())
    else:
        waiter = asyncio.create_task(stream.wait_for("NEXT"))
    await reader.reading.wait()
    await stream.aclose()
    reader.feed_data(b"NEXT")
    reader.feed_eof()
    if direct:
        assert await pump is False
    else:
        with pytest.raises(TerminalTimeoutError, match="stream closed"):
            await waiter
    assert await reader.read() == b"NEXT"
    assert stream.terminal.committed.lines == ("", "")


@pytest.mark.parametrize("chunk_size", [1, 65536], ids=["split", "whole"])
async def test_observers_share_one_read_and_keep_frozen_frames(chunk_size: int) -> None:
    """A direct pump and a waiter observe a committed wide, styled glyph."""
    reader = _CountingReader()
    stream = AsyncTerminalStream(reader, rows=2, cols=8, chunk_size=chunk_size)
    before = stream.terminal.committed
    pumping = asyncio.create_task(stream.pump_once())
    await reader.reading.wait()
    waiting = asyncio.Event()

    def ready(snap: libvt.Snapshot) -> bool:
        waiting.set()
        return snap[0].text == "界Z"

    waiter = asyncio.create_task(stream.wait_for(ready))
    await waiting.wait()
    reader.feed_data(b"\x1b[?2026h\x1b[32m" + "界Z".encode() + b"\x1b[?2026l")
    try:
        assert await pumping
        snap = await waiter
        assert snap.lines == ("界Z", "")
        assert (snap.cursor.row, snap.cursor.col, snap[0].wrapped) == (0, 3, False)
        assert [snap[0, i].style.fg for i in range(4)] == [2, 2, 2, None]
        assert before.lines == ("", "")
        assert reader.peak_reads == 1
    finally:
        await stream.aclose()


async def test_cancel_one_foreground_waiter_keeps_the_other_reading() -> None:
    """Cancelling one subscriber leaves the other attached to its pending read."""
    reader = _CountingReader()
    stream = AsyncTerminalStream(reader)
    first = asyncio.create_task(stream.wait_for("OLD"))
    await reader.reading.wait()
    subscribed = asyncio.Event()

    def ready(snap: libvt.Snapshot) -> bool:
        subscribed.set()
        return snap[0].text == "NEXT"

    second = asyncio.create_task(stream.wait_for(ready))
    await subscribed.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    reader.feed_data(b"NEXT")
    try:
        assert (await second)[0].text == "NEXT"
        assert reader.peak_reads == 1
    finally:
        await stream.aclose()


async def test_last_foreground_timeout_releases_reader_without_close() -> None:
    """A timed-out one-shot waiter leaves no background reader behind."""
    reader = _CountingReader()
    stream = AsyncTerminalStream(reader)
    with pytest.raises(TerminalTimeoutError):
        await stream.wait_for("OLD", timeout=0.02)
    assert reader.active_reads == 0
    reader.feed_data(b"NEXT")
    reader.feed_eof()
    assert await reader.read() == b"NEXT"
    await stream.aclose()


async def test_close_joins_an_already_cancelling_read() -> None:
    """Close allows the reader to finish asynchronous cancellation cleanup."""
    entered = asyncio.Event()
    unwinding = asyncio.Event()
    finish = asyncio.Event()
    released = asyncio.Event()

    class Reader(asyncio.StreamReader):
        async def read(self, n: int = -1) -> bytes:
            entered.set()
            try:
                return await super().read(n)
            finally:
                unwinding.set()
                await finish.wait()
                released.set()

    stream = AsyncTerminalStream(Reader())
    first = asyncio.create_task(stream.pump_once())
    await entered.wait()
    first.cancel()
    await unwinding.wait()
    closed = asyncio.create_task(stream.aclose())
    try:
        await asyncio.sleep(0)
        first.cancel("cancelled again while close is joining the read")
        await asyncio.sleep(0)
        assert not closed.done()
    finally:
        finish.set()
        await closed
        with pytest.raises(asyncio.CancelledError):
            await first
    assert released.is_set()


async def test_direct_pump_shares_a_running_background_read() -> None:
    """Feed one chunk while a direct caller and background pump both own it."""
    reader = _CountingReader()
    stream = AsyncTerminalStream(reader)
    pump = stream.start()
    await reader.reading.wait()
    direct = asyncio.create_task(stream.pump_once())
    await asyncio.sleep(0)
    reader.feed_data(b"x")
    try:
        async with asyncio.timeout(1):
            assert await direct
        reader.feed_eof()
        await pump
        assert stream.terminal.committed[0].text == "x"
        assert reader.peak_reads == 1
    finally:
        await stream.aclose()


async def test_last_observer_cancelled_during_close_leaves_cleanup_running() -> None:
    """Let close finish a cancelled read even when its last observer leaves."""
    reading = asyncio.Event()
    unwinding = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class Reader(asyncio.StreamReader):
        async def read(self, n: int = -1) -> bytes:
            reading.set()
            try:
                return await super().read(n)
            finally:
                unwinding.set()
                await release.wait()
                finished.set()

    stream = AsyncTerminalStream(Reader())
    direct = asyncio.create_task(stream.pump_once())
    await reading.wait()
    close = asyncio.create_task(stream.aclose())
    cleanup = asyncio.create_task(unwinding.wait())
    try:
        await asyncio.wait((close, cleanup), return_when=asyncio.FIRST_COMPLETED)
        assert unwinding.is_set()
        direct.cancel()
        await asyncio.sleep(0)
    finally:
        if not direct.cancelling():
            direct.cancel()
        release.set()
        await asyncio.gather(direct, close, cleanup, return_exceptions=True)
    assert finished.is_set()
    assert direct.cancelled()


@pytest.mark.parametrize("background", [False, True], ids=["foreground", "background"])
@pytest.mark.parametrize("chunk_size", [1, 65536], ids=["split", "whole"])
async def test_wait_for_first_committed_frame_in_one_read(
    background: bool, chunk_size: int
) -> None:
    """Return the earliest matching committed frame regardless of read size."""
    reader = asyncio.StreamReader()
    stream = AsyncTerminalStream(reader, rows=2, cols=4, chunk_size=chunk_size)
    if background:
        stream.start()
    subscribed = asyncio.Event()

    def first(snap: libvt.Snapshot) -> bool:
        subscribed.set()
        return snap[0].text == "界Z"

    waiter = asyncio.create_task(stream.wait_for(first))
    await subscribed.wait()
    frame = b"\x1b[?2026h\x1b[H\x1b[2J\x1b[32m" + "界Z".encode() + b"\x1b[?2026l"
    second = b"\x1b[?2026h\x1b[H\x1b[2J\x1b[31mLAST\x1b[?2026l"
    before = stream.terminal.committed
    reader.feed_data(frame + second)
    reader.feed_eof()
    try:
        snap = await waiter
        final = await stream.wait_for("LAST")
        assert snap.lines == ("界Z", "")
        assert (snap.cursor.row, snap.cursor.col, snap[0].wrapped) == (0, 3, False)
        assert [snap[0, i].style.fg for i in range(3)] == [2, 2, 2]
        assert (final.lines, final[0, 0].style.fg, before.lines) == (
            ("LAST", ""),
            1,
            ("", ""),
        )
        with pytest.raises(TerminalTimeoutError):
            await stream.wait_for(first)
    finally:
        await stream.aclose()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_pty_wait_for_transient_frame_and_predicate_failure() -> None:
    """A raised waiter predicate leaves the PTY and other observers running."""
    batch = b"\x1b[?2026hfirst\x1b[?2026l\x1b[?2026h\rfinal\x1b[?2026l"
    child = f"import os; os.read(0, 1); os.write(1, {batch!r}); os.read(0, 1)"
    async with open_pty(
        [sys.executable, "-c", child], tty_mode="raw", rows=2, cols=8
    ) as pty:

        def failing(snap: libvt.Snapshot) -> bool:
            if snap[0].text == "first":
                msg = "predicate saw first"
                raise LookupError(msg)
            return False

        first = asyncio.create_task(pty.wait_for("first"))
        failed = asyncio.create_task(pty.wait_for(failing))
        await asyncio.sleep(0)
        pty.send(b"x")
        try:
            async with asyncio.timeout(2):
                snap = await first
                with pytest.raises(LookupError, match="predicate saw first"):
                    await failed
                assert snap.lines == ("first", "")
                assert (await pty.wait_for("final")).lines == ("final", "")
        finally:
            pty.send(b"q")
            await asyncio.gather(first, failed, return_exceptions=True)


@pytest.mark.parametrize(
    "transport",
    [
        "manual",
        "background",
        pytest.param(
            "pty",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="POSIX pty required"
            ),
        ),
    ],
)
async def test_predicates_run_in_waiting_task_across_frame_batches(
    transport: str,
) -> None:
    """Keep predicate context, commits, and final EOF ordered on both transports."""
    count = 75
    data = (
        b"".join(
            f"\x1b[?2026h\rF{index:03}\x1b[?2026l".encode() for index in range(count)
        )
        + b"\x1b[?2026h\rDONE"
    )
    produced = 0

    def count_commit(event: libvt.Event) -> None:
        nonlocal produced
        if (
            isinstance(event, RenderHoldChanged)
            and not event.active
            and not event.expired
        ):
            produced += 1

    async with contextlib.AsyncExitStack() as scope:
        session: AsyncSession
        if transport == "pty":
            code = f"import os; os.read(0,1); os.write(1,{data!r})"
            session = await scope.enter_async_context(
                open_pty([sys.executable, "-c", code], tty_mode="raw", rows=2, cols=8)
            )
        else:
            reader = asyncio.StreamReader()
            terminal = libvt.Terminal(rows=2, cols=8, on_event=count_commit)
            stream = AsyncTerminalStream(reader, terminal=terminal, chunk_size=65536)
            scope.push_async_callback(stream.aclose)
            if transport == "background":
                stream.start()
            session = stream
        cursor = contextvars.ContextVar[int]("next frame")
        registered = asyncio.Event()

        async def observe() -> libvt.Snapshot:
            owner = asyncio.current_task()
            token = cursor.set(0)

            def match(frame: libvt.Snapshot) -> bool:
                registered.set()
                assert asyncio.current_task() is owner
                if not frame[0].text.startswith("F"):
                    return False
                index = int(frame[0].text[1:])
                if transport != "pty":
                    assert 0 <= produced - index - 1 < 32
                next_frame = cursor.get()
                if index != next_frame - 1:
                    assert index == next_frame
                    cursor.set(index + 1)
                return index == count - 1

            try:
                snapshot = await session.wait_for(match, timeout=2)
                assert cursor.get() == count
                return snapshot
            finally:
                cursor.reset(token)

        waiter = asyncio.create_task(observe())
        eof_waiter = (
            None
            if transport == "manual"
            else asyncio.create_task(session.wait_for(lambda _: session.eof, timeout=2))
        )
        cancelled: asyncio.Task[libvt.Snapshot] | None = None
        if transport != "manual":

            def leave_on_first(frame: libvt.Snapshot) -> bool:
                if frame[0].text != "F000":
                    return False
                current = asyncio.current_task()
                assert current is not None and current is cancelled
                current.cancel()
                return True

            cancelled = asyncio.create_task(session.wait_for(leave_on_first, timeout=2))
        try:
            await registered.wait()
            if transport == "pty":
                session.send(b"x")
            else:
                reader.feed_data(data)
                reader.feed_eof()
            final_commit = await waiter
            assert final_commit.lines == ("F074", "")
            if cancelled is not None:
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
            end = (
                await session.wait_for(lambda _: session.eof, timeout=2)
                if eof_waiter is None
                else await eof_waiter
            )
            assert end.lines == ("DONE", "")
            assert final_commit.lines == ("F074", "")
        finally:
            for observer in (eof_waiter, cancelled):
                if observer is not None:
                    if not observer.done():
                        observer.cancel()
                    await asyncio.gather(observer, return_exceptions=True)
        assert cursor.get(-1) == -1


async def test_predicate_cancellation_leaves_other_waiters_and_pump_running() -> None:
    """Deliver self-cancellation to the observer task that requested it."""
    reader = asyncio.StreamReader()
    async with AsyncTerminalStream(reader, rows=2, cols=8) as stream:

        def leave_on_first(frame: libvt.Snapshot) -> bool:
            if frame[0].text != "first":
                return False
            current = asyncio.current_task()
            assert current is cancelled
            current.cancel()
            return True

        cancelled = asyncio.create_task(stream.wait_for(leave_on_first, timeout=2))
        other = asyncio.create_task(stream.wait_for("later", timeout=2))
        try:
            await asyncio.sleep(0)
            reader.feed_data(
                b"\x1b[?2026hfirst\x1b[?2026l\x1b[?2026h\rlater\x1b[?2026l"
            )
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert (await other).lines == ("later", "")
            reader.feed_data(b"\rREADY\r\nnext")
            assert (await stream.wait_for("READY", timeout=2)).lines == (
                "READY",
                "next",
            )
        finally:
            await asyncio.gather(cancelled, other, return_exceptions=True)


@pytest.mark.parametrize("background", [False, True], ids=["foreground", "background"])
@pytest.mark.parametrize(
    ("count", "unread"),
    [(2, b""), (75, b""), (75, b"\rUNREAD")],
    ids=["single-batch-eof", "multi-batch-eof", "unread-next-chunk"],
)
async def test_stream_close_finishes_bytes_from_the_current_read(
    background: bool,
    count: int,
    unread: bytes,
) -> None:
    """Publish the retained suffix and leave the reader's next chunk unread."""
    data = b"".join(
        f"\x1b[?2026h\rF{index:03}\x1b[?2026l".encode() for index in range(count)
    )
    last = f"F{count - 1:03}"
    reader = asyncio.StreamReader()
    stream = AsyncTerminalStream(reader, rows=2, cols=8, chunk_size=len(data))
    if background:
        stream.start()

    async def close_on_first_frame() -> libvt.Snapshot:
        first = await stream.wait_for("F000", timeout=2)
        await stream.aclose()
        return first

    closing = asyncio.create_task(close_on_first_frame())
    peer: asyncio.Task[libvt.Snapshot] | None = None
    if background:
        if unread:
            peer = asyncio.create_task(stream.wait_for(last, timeout=2))
        else:
            peer = asyncio.create_task(stream.wait_for(lambda _: stream.eof, timeout=2))
    try:
        await asyncio.sleep(0)
        reader.feed_data(data + unread)
        reader.feed_eof()
        first = await closing
        assert stream.terminal.committed.lines == (last, "")
        if peer is not None:
            assert (await peer).lines == (last, "")
        assert first.lines == ("F000", "")
        assert stream.eof == (not unread)
        assert await reader.read() == unread
    finally:
        await stream.aclose()
        if peer is not None:
            await asyncio.gather(peer, return_exceptions=True)


async def test_concurrent_close_finishes_one_pending_read() -> None:
    """Let both closers join the same delivery of an already received read."""
    data = b"".join(
        f"\x1b[?2026h\rF{index:03}\x1b[?2026l".encode() for index in range(130)
    )
    closers: list[asyncio.Task[None]] = []

    def close_on_first_commit(event: libvt.Event) -> None:
        if isinstance(event, RenderHoldChanged) and not event.active and not closers:
            closers.extend(asyncio.create_task(stream.aclose()) for _ in range(2))

    reader = asyncio.StreamReader()
    terminal = libvt.Terminal(rows=2, cols=8, on_event=close_on_first_commit)
    stream = AsyncTerminalStream(reader, terminal=terminal, chunk_size=len(data))
    stream.start()
    observer = asyncio.create_task(stream.wait_for("F129", timeout=2))
    try:
        await asyncio.sleep(0)
        reader.feed_data(data)
        reader.feed_eof()
        observed = await asyncio.gather(observer, return_exceptions=True)
        assert len(closers) == 2
        assert await asyncio.gather(*closers, return_exceptions=True) == [None, None]
        assert isinstance(observed[0], libvt.Snapshot)
        assert observed[0].lines == terminal.committed.lines == ("F129", "")
        assert stream.eof
    finally:
        await stream.aclose()


@pytest.mark.parametrize("cancel_first", [False, True], ids=["join", "cancel-one"])
async def test_pty_concurrent_close_finishes_buffered_frames(
    cancel_first: bool,
) -> None:
    """Close after native output was written but before the master was read."""
    if sys.platform == "win32":
        pytest.skip("POSIX pty required")

    import pty
    import tty

    # Cross a frame-batch boundary with a small unread PTY write.
    data = b"".join(
        f"\x1b[?2026h\rF{index:03}\x1b[?2026l".encode() for index in range(34)
    )
    last = "F033"
    master, slave = pty.openpty()
    process: asyncio.subprocess.Process | None = None
    session: PtySession | None = None
    slave_open = True
    try:
        tty.setraw(slave)
        os.set_blocking(master, False)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            f"import os; assert os.write(1, {data!r}) == {len(data)}",
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        assert await asyncio.wait_for(process.wait(), 3) == 0
        terminal = libvt.Terminal(rows=2, cols=8)
        session = PtySession(master_fd=master, process=process, terminal=terminal)
        closers: list[asyncio.Task[int]] = []

        def last_frame(snapshot: libvt.Snapshot) -> bool:
            nonlocal slave_open
            if cancel_first and snapshot[0].text == "F000":
                closers[0].cancel()
            if snapshot[0].text != last:
                return False
            # Darwin can discard unread output when the last slave fd closes.
            slave_open = False
            os.close(slave)
            return True

        observer = asyncio.create_task(session.wait_for(last_frame, timeout=2))
        await asyncio.sleep(0)
        closers.extend(asyncio.create_task(session.aclose()) for _ in range(2))
        ended = await asyncio.gather(*closers, observer, return_exceptions=True)
        if cancel_first:
            assert isinstance(ended[0], asyncio.CancelledError)
            assert ended[1] == 0
        else:
            assert ended[:2] == [0, 0]
        assert isinstance(ended[2], libvt.Snapshot)
        assert ended[2].lines == terminal.committed.lines == (last, "")
        assert session.eof
    finally:
        if slave_open:
            os.close(slave)
        if session is None:
            os.close(master)
        else:
            await session.aclose()
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


@pytest.mark.parametrize("background", [False, True], ids=["foreground", "background"])
@pytest.mark.parametrize("unread", [b"", b"next chunk"], ids=["eof", "unread"])
async def test_coalesced_read_is_shared_with_direct_pumps(
    background: bool,
    unread: bytes,
) -> None:
    """Joined callers advance one read even when it spans several batches."""

    class Reader(asyncio.StreamReader):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[int] = []

        async def read(self, n: int = -1) -> bytes:
            self.requests.append(n)
            return await super().read(n)

    data = b"".join(
        f"\x1b[?2026h\rF{index:03}\x1b[?2026l".encode() for index in range(130)
    )
    direct: list[asyncio.Task[bool]] = []
    pumping: asyncio.Task[None] | None = None

    def frame_event(event: libvt.Event) -> None:
        if not isinstance(event, RenderHoldChanged) or event.active:
            return
        if not direct:
            direct.extend(asyncio.create_task(stream.pump_once()) for _ in range(2))
            asyncio.get_running_loop().call_soon(direct[1].cancel)
        if unread and pumping is not None and terminal.text == "F129":
            pumping.cancel()

    reader = Reader()
    terminal = libvt.Terminal(rows=2, cols=8, on_event=frame_event)
    stream = AsyncTerminalStream(reader, terminal=terminal, chunk_size=len(data))
    if background:
        pumping = stream.start()
    observer = asyncio.create_task(stream.wait_for("F129", timeout=2))
    try:
        await asyncio.sleep(0)
        reader.feed_data(data + unread)
        reader.feed_eof()
        assert (await observer).lines == ("F129", "")
        results = await asyncio.gather(*direct, return_exceptions=True)
        assert results[0] is True
        assert isinstance(results[1], asyncio.CancelledError)
        if pumping is not None:
            await asyncio.gather(pumping, return_exceptions=True)
        assert reader.requests == [len(data)]
        assert stream.eof == (not unread)
    finally:
        await stream.aclose()
        await asyncio.gather(*direct, return_exceptions=True)
    assert await reader.read() == unread


async def test_stream_close_cancelled_during_received_frame_drain() -> None:
    """Deliver the complete read when one observer leaves a shared drain."""
    data = b"".join(
        f"\x1b[?2026h\rF{index:03}\x1b[?2026l".encode() for index in range(130)
    )
    commits = 0
    closers: list[asyncio.Task[None]] = []

    def on_event(event: libvt.Event) -> None:
        nonlocal commits
        if not isinstance(event, RenderHoldChanged) or event.active:
            return
        commits += 1
        if commits == 1:
            closers.extend(asyncio.create_task(stream.aclose()) for _ in range(2))
        elif commits == 64:
            asyncio.get_running_loop().call_soon(closers[0].cancel)

    reader = asyncio.StreamReader()
    terminal = libvt.Terminal(rows=2, cols=8, on_event=on_event)
    stream = AsyncTerminalStream(reader, terminal=terminal, chunk_size=len(data))
    stream.start()
    observer = asyncio.create_task(stream.wait_for("F129"))
    try:
        await asyncio.sleep(0)
        reader.feed_data(data)
        reader.feed_eof()
        async with asyncio.timeout(3):
            (snap,) = await asyncio.gather(observer)
            results = await asyncio.gather(*closers, return_exceptions=True)
        assert len(results) == 2
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is None
        assert snap.lines == terminal.committed.lines == ("F129", "")
        assert stream.eof
    finally:
        await stream.aclose()
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)


class _ClosingWriter(_MemoryWriter):
    def __init__(self) -> None:
        super().__init__()
        self.close_calls = 0
        self.wait_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        super().close()

    async def wait_closed(self) -> None:
        self.wait_calls += 1
        await super().wait_closed()


async def test_failed_pump_closes_writer_and_preserves_read_error() -> None:
    """Return the original read error after closing the independent writer."""
    reader = asyncio.StreamReader()
    writer = _ClosingWriter()
    stream = AsyncTerminalStream(reader, writer)
    pumping = stream.start()
    error = OSError("read failed")
    reader.set_exception(error)
    with pytest.raises(OSError, match="read failed") as pump_error:
        await pumping
    with pytest.raises(OSError, match="read failed") as close_error:
        await stream.aclose()
    assert pump_error.value is close_error.value is error
    assert (writer.close_calls, writer.wait_calls) == (1, 1)
    assert stream.terminal._on_reply_queued is None
    await stream.aclose()
    assert (writer.close_calls, writer.wait_calls) == (1, 1)


async def test_cancelled_closer_waits_for_the_pump_and_writer() -> None:
    """Deliver owner cancellation after the read and write endpoints unwind."""
    reading = asyncio.Event()
    unwinding = asyncio.Event()
    release = asyncio.Event()

    class Reader(asyncio.StreamReader):
        async def read(self, n: int = -1) -> bytes:
            reading.set()
            try:
                return await super().read(n)
            finally:
                unwinding.set()
                await release.wait()

    writer = _ClosingWriter()
    stream = AsyncTerminalStream(Reader(), writer)
    stream.start()
    await reading.wait()
    owner = asyncio.create_task(stream.aclose())
    await unwinding.wait()
    owner.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert (writer.close_calls, writer.wait_calls) == (1, 1)
    assert stream.terminal._on_reply_queued is None


async def test_concurrent_close_waits_for_writer_and_releases_held_frame() -> None:
    """Concurrent closes wait for one writer and publish one final frame."""
    closing = asyncio.Event()
    finish = asyncio.Event()

    class Writer(_ClosingWriter):
        async def wait_closed(self) -> None:
            await super().wait_closed()
            closing.set()
            await finish.wait()

    writer = Writer()
    stream = AsyncTerminalStream(asyncio.StreamReader(), writer, rows=2, cols=4)
    stream.terminal.feed(b"base")
    before = stream.terminal.committed
    stream.terminal.feed(b"\x1b[?2026h\r\x1b[32m" + "界Z ".encode())
    first = asyncio.create_task(stream.aclose())
    await closing.wait()
    second = asyncio.create_task(stream.aclose())
    try:
        await asyncio.sleep(0)
        assert not second.done()
        assert stream.terminal.synchronized
        assert stream.terminal.committed.lines == before.lines == ("base", "")
    finally:
        finish.set()
        await asyncio.gather(first, second)
    snap = stream.terminal.committed
    assert snap.lines == ("界Z ", "")
    assert (snap.cursor.row, snap.cursor.col, snap[0].wrapped) == (0, 3, False)
    assert [cell.style.fg for cell in snap[0]] == [2, 2, 2, 2]
    assert before.lines == ("base", "")
    assert (writer.close_calls, writer.wait_calls) == (1, 1)


async def test_close_joins_a_pump_cancelled_by_its_caller() -> None:
    """Finish a publicly cancelled pump before closing the writer."""
    reading = asyncio.Event()
    unwinding = asyncio.Event()
    release = asyncio.Event()
    released = asyncio.Event()

    class Reader(asyncio.StreamReader):
        async def read(self, n: int = -1) -> bytes:
            reading.set()
            try:
                return await super().read(n)
            finally:
                unwinding.set()
                await release.wait()
                released.set()

    writer = _ClosingWriter()
    stream = AsyncTerminalStream(Reader(), writer)
    pump = stream.start()
    await reading.wait()
    pump.cancel()
    await unwinding.wait()
    closing = asyncio.create_task(stream.aclose())
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not writer.closed
    finally:
        release.set()
        await closing
    assert released.is_set()
    assert (writer.close_calls, writer.wait_calls) == (1, 1)


def test_size_and_factory_keep_the_initial_parser_settings(
    vt_factory: TerminalFactory,
) -> None:
    """Apply decoding and event recording before the first feed."""
    from libvt.events import Bell

    terminals = (
        libvt.Terminal.from_size(
            os.terminal_size((6, 2)), encoding="latin-1", record_events=True
        ),
        vt_factory(rows=2, cols=6, encoding="latin-1", record_events=True),
    )
    for terminal in terminals:
        before = terminal.committed
        terminal.feed(b"\x1b[32mcaf\xe9\x07")
        snap = terminal.committed
        assert (snap.lines, snap.cursor.col, snap[0].wrapped) == (
            ("café", ""),
            4,
            False,
        )
        assert [snap[0, col].style.fg for col in range(4)] == [2, 2, 2, 2]
        assert terminal.drain_events() == (Bell(),)
        assert before.lines == ("", "")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal required")
async def test_pty_startup_keeps_the_first_byte_and_bell(vt_pty: PtyFactory) -> None:
    """Read the first Latin-1 output from a child that exits immediately."""
    from libvt.events import Bell

    child = [sys.executable, "-c", r"import os; os.write(1, b'\x1b[32mcaf\xe9\x07')"]
    for start in (open_pty, vt_pty):
        async with start(
            child,
            rows=2,
            cols=6,
            tty_mode="raw",
            encoding="latin-1",
            record_events=True,
        ) as session:
            snap = await session.wait_for(lambda _: session.eof)
            assert (snap.lines, snap.cursor.col, snap[0].wrapped) == (
                ("café", ""),
                4,
                False,
            )
            assert snap[0, 3].style.fg == 2
            assert session.terminal.drain_events() == (Bell(),)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal required")
async def test_pty_validates_startup_options_before_openpty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate serialized encoding settings before opening the PTY."""
    import json
    import pty

    def unexpected_openpty() -> t.NoReturn:
        pytest.fail("allocated a PTY before validating the startup encoding")

    monkeypatch.setattr(pty, "openpty", unexpected_openpty)
    options = json.loads('{"encoding": "latin-2"}')
    with pytest.raises(ValueError, match="unsupported parser encoding: 'latin-2'"):
        async with open_pty([sys.executable, "-c", "pass"], **options):
            pytest.fail("opened a PTY with an unsupported encoding")


async def test_async_terminal_stream_wait_for_soft_wrapped_substring() -> None:
    """``AsyncTerminalStream.wait_for`` matches strings split across soft wraps."""
    reader = asyncio.StreamReader()
    reader.feed_data(
        b"fatal: could not read Username for 'http://127.0.0.1:44765': "
        b"terminal prompts disabled\r\n",
    )
    reader.feed_eof()
    async with AsyncTerminalStream(
        reader,
        terminal=libvt.Terminal(rows=3, cols=80),
    ) as stream:
        snap = await stream.wait_for("terminal prompts disabled", timeout=0.2)
        assert snap[0].wrapped is True
        assert "terminal prompts di\nsabled" in snap.text
        assert "terminal prompts disabled" in snap.unwrapped_text
        with pytest.raises(TerminalTimeoutError):
            await stream.wait_for(
                "terminal prompts di\nsabled", timeout=0.05, attach_note=False
            )

    hard_reader = asyncio.StreamReader()
    hard_reader.feed_data(b"alpha\r\nbeta\r\n")
    hard_reader.feed_eof()
    async with AsyncTerminalStream(
        hard_reader,
        terminal=libvt.Terminal(rows=3, cols=20),
    ) as hard_stream:
        hard_snap = await hard_stream.wait_for("alpha\nbeta", timeout=0.2)
        assert hard_snap.unwrapped_text == "alpha\nbeta"
        with pytest.raises(TerminalTimeoutError):
            await hard_stream.wait_for("alphabeta", timeout=0.05, attach_note=False)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_open_pty_wait_for_soft_wrapped_substring() -> None:
    """``PtySession.wait_for`` matches strings split across soft-wrapped PTY rows."""
    child_code = (
        "import sys\n"
        "sys.stdout.write("
        "\"fatal: could not read Username for 'http://127.0.0.1:44765': "
        'terminal prompts disabled\\nnext-line\\n"'
        ")\n"
        "sys.stdout.flush()\n"
    )
    async with open_pty(
        (sys.executable, "-u", "-c", child_code),
        rows=4,
        cols=80,
    ) as pty_sess:
        snap = await pty_sess.wait_for("terminal prompts disabled", timeout=3.0)
        await pty_sess.wait_for("next-line", timeout=3.0)
        final_snap = pty_sess.terminal.committed
        assert snap[0].wrapped is True
        assert "terminal prompts disabled" in final_snap.unwrapped_text
        assert "disablednext-line" not in final_snap.unwrapped_text


async def test_async_terminal_stream_string_wait_uses_logical_rows() -> None:
    """A physical newline can be inspected with a callable predicate."""
    reader = asyncio.StreamReader()
    reader.feed_data(b"hello world\r\nnext")
    reader.feed_eof()
    async with AsyncTerminalStream(
        reader, terminal=libvt.Terminal(rows=3, cols=8)
    ) as stream:
        snapshot = await stream.wait_for(lambda snap: "hello wo\nrld" in snap.text)
        assert snapshot.text == "hello wo\nrld\nnext"
        assert snapshot[0].wrapped
        with pytest.raises(TerminalTimeoutError, match="EOF"):
            await stream.wait_for("hello wo\nrld", attach_note=False)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_pty_string_wait_uses_logical_rows() -> None:
    """A PTY wait exposes the same logical text contract as a stream wait."""
    async with open_pty(
        (sys.executable, "-u", "-c", "print('hello world'); print('next')"),
        rows=4,
        cols=8,
    ) as session:
        snapshot = await session.wait_for(lambda snap: "hello wo\nrld" in snap.text)
        assert snapshot[0].wrapped
        with pytest.raises(TerminalTimeoutError, match="EOF"):
            await session.wait_for("hello wo\nrld", attach_note=False)


async def test_async_terminal_stream_waits_for_wrapped_committed_frame() -> None:
    """A held wrap becomes visible to a wait when its frame closes."""
    reader = asyncio.StreamReader()
    terminal = libvt.Terminal(rows=2, cols=3)
    terminal.feed(b"old")
    before = terminal.committed
    baseline = before.text
    stream = AsyncTerminalStream(reader, terminal=terminal)
    try:
        reader.feed_data(b"\x1b[?2026h\x1b[2J\x1b[HAB\xe7\x95")
        await stream.pump_once()
        reader.feed_data(b"\x8c")
        await stream.pump_once()
        assert terminal.text == "AB\n界"
        assert terminal.committed.text == baseline
        with pytest.raises(TerminalTimeoutError, match="waiting for terminal state"):
            await stream.wait_for("AB界", timeout=0, attach_note=False)

        reader.feed_data(b"\x1b[?2026l")
        reader.feed_eof()
        result = await stream.wait_for("AB界", timeout=0.2)
        assert result.text == "AB\n界"
        assert result[0].wrapped
        assert result.cursor.row == 1 and result.cursor.col == 2
        assert before.text == baseline == "old"
    finally:
        await stream.aclose()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_open_pty_closes_pty_fds_when_handoff_socket_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``open_pty`` closes both PTY fds if ``socket.socketpair()`` raises."""
    if sys.platform == "win32":
        pytest.skip("POSIX pty required")
    import pty
    import socket

    opened: list[tuple[int, int]] = []
    real_openpty = pty.openpty

    def _tracking_openpty() -> tuple[int, int]:
        pair = real_openpty()
        opened.append(pair)
        return pair

    def _failing_socketpair() -> tuple[socket.socket, socket.socket]:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(pty, "openpty", _tracking_openpty)
    monkeypatch.setattr(socket, "socketpair", _failing_socketpair)

    with pytest.raises(OSError) as exc_info:  # noqa: PT011
        async with open_pty((sys.executable, "-c", "pass")):
            pass
    assert exc_info.value.errno == errno.EMFILE
    assert len(opened) == 1
    master_fd, slave_fd = opened[0]
    for fd in (master_fd, slave_fd):
        with pytest.raises(OSError) as fd_exc:  # noqa: PT011
            os.fstat(fd)
        assert fd_exc.value.errno == errno.EBADF


async def test_aio_sessions_support_vt_target_and_strided_buffers() -> None:
    """Sessions implement ``SupportsVtTarget`` and accept strided buffers."""
    from libvt.testing import SupportsVtTarget, serialize_vt_snapshot

    writer = _MemoryWriter()
    async with AsyncTerminalStream(
        asyncio.StreamReader(),
        writer,
        rows=2,
        cols=10,
    ) as stream:
        assert isinstance(stream, SupportsVtTarget)
        stream.reader.feed_data(b"STREAM_OK")
        await stream.wait_for("STREAM_OK", timeout=0.5)
        assert "│STREAM_OK │" in serialize_vt_snapshot(stream)
        stream.send(memoryview(b"aXbYc")[::2])
        await stream.drain()
        assert bytes(writer.buffer) == b"abc"
        bad_input: t.Any = 12345
        with pytest.raises(TypeError):
            stream.send(bad_input)

    if sys.platform != "win32":
        async with open_pty(
            (sys.executable, "-u", "-c", "import sys; print('PTY_OK', flush=True)"),
            rows=2,
            cols=10,
        ) as pty_sess:
            assert isinstance(pty_sess, SupportsVtTarget)
            await pty_sess.wait_for("PTY_OK", timeout=3.0)
            assert "│PTY_OK    │" in serialize_vt_snapshot(pty_sess)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_snapshot_find_cells_clicks_child_target() -> None:
    """The child observes a different selection from a string-index click."""
    child = r"""
import sys

out = sys.stdout.buffer
out.write("\x1b[?1000;1006h\x1b[2;1H界界e\u0301界·Go".encode())
for _ in range(2):
    packet = bytearray()
    while (byte := sys.stdin.buffer.read(1)) != b"M":
        if not byte:
            raise EOFError("incomplete mouse event")
        packet.extend(byte)
    button, column, row = map(int, packet.removeprefix(b"\x1b[<").split(b";"))
    assert button == 0
    choice = "Ferry" if (row, column) == (2, 9) else "Harbor"
    out.write(f"\x1b[3;1HACK {choice} row={row} col={column}\x1b[K\r\nDONE".encode())
"""
    async with open_pty(
        (sys.executable, "-u", "-c", child), tty_mode="raw", rows=5, cols=32
    ) as session:
        snap = await session.wait_for("Go", timeout=5)
        (hit,) = snap.find_cells("Go")
        assert hit == CellSpan(1, 8, 10)

        session.send_event(
            MouseEvent(MouseButton.LEFT, MouseAction.PRESS, hit.row, hit.start)
        )
        selected = await session.wait_for(
            lambda view: view.lines[2].startswith("ACK ") and view.lines[3] == "DONE",
            timeout=5,
        )
        assert selected.lines[2] == "ACK Ferry row=2 col=9"

        text_index = snap.lines[hit.row].index("Go")
        session.send_event(
            MouseEvent(MouseButton.LEFT, MouseAction.PRESS, hit.row, text_index)
        )
        await session.wait_for("ACK Harbor row=2 col=7", timeout=5)


async def test_async_stream_send_line_modes_sanitization_and_atomicity() -> None:
    """``send_line`` honors paste/key modes, rejects CR/LF, and enqueues atomically."""

    class _ChunkWriter:
        def __init__(self, *, hold_drain: bool = False) -> None:
            self.chunks: list[bytes] = []
            self.hold_drain = hold_drain
            self.release = asyncio.Event()
            self.drain_entered = asyncio.Event()

        def write(self, data: bytes, /) -> None:
            self.chunks.append(bytes(data))

        async def drain(self) -> None:
            self.drain_entered.set()
            if self.hold_drain:
                await self.release.wait()

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    writer = _ChunkWriter()
    async with AsyncTerminalStream(asyncio.StreamReader(), writer) as stream:
        assert isinstance(stream, AsyncSession)

        # Unbracketed (?2004l) + legacy Enter
        stream.send_line("pear")
        await stream.drain()
        assert writer.chunks == [b"pear\r"]
        writer.chunks.clear()

        # Tab allowed; empty line emits only Enter
        stream.send_line("a\tb")
        stream.send_line("")
        await stream.drain()
        assert writer.chunks == [b"a\tb\r", b"\r"]
        writer.chunks.clear()

        # Bracketed paste (?2004h): single atomic frame + Enter; empty skips brackets
        stream.terminal.feed(b"\x1b[?2004h")
        stream.send_line("pear")
        stream.send_line("")
        stream.send_line("a\tb")
        await stream.drain()
        assert writer.chunks == [
            b"\x1b[200~pear\x1b[201~\r",
            b"\r",
            b"\x1b[200~a\tb\x1b[201~\r",
        ]
        writer.chunks.clear()

        # Kitty REPORT_ALL_KEYS (>8u and >31u) encodes Enter as CSI 13 u
        for kitty_seq in (b"\x1b[>8u", b"\x1b[>31u"):
            stream.terminal.feed(b"\x1b[?2004h" + kitty_seq)
            stream.send_line("pear")
            stream.send_line("")
            stream.terminal.feed(b"\x1b[?2004l")
            stream.send_line("pear")
            await stream.drain()
            assert writer.chunks == [
                b"\x1b[200~pear\x1b[201~\x1b[13u",
                b"\x1b[13u",
                b"pear\x1b[13u",
            ]
            writer.chunks.clear()
            stream.terminal.feed(b"\x1b[<u")

        # Disallowed characters (incl. CR/LF and C1 edges) raise UnsafePasteError
        bad_expectations = (
            ("a\nb", "embedded line break"),
            ("a\rb", "embedded line break"),
            ("a\x1bb", "unsafe control/escape"),
            ("a\x00b", "unsafe control/escape"),
            ("a\x7fb", "unsafe control/escape"),
            ("a\x80b", "unsafe control/escape"),
            ("a\x9bb", "unsafe control/escape"),
            ("a\x9fb", "unsafe control/escape"),
            ("a\x03b", "disallowed control"),
        )
        for mode_seq in (b"\x1b[?2004l", b"\x1b[?2004h"):
            stream.terminal.feed(mode_seq)
            for bad, msg_part in bad_expectations:
                with pytest.raises(UnsafePasteError, match=msg_part) as exc_info:
                    stream.send_line(bad)
                if mode_seq == b"\x1b[?2004h":
                    assert "disabled" not in str(exc_info.value)
            assert writer.chunks == []
            assert stream.write_buffer_size == 0

            # sanitize=True strips CR/LF and controls; all-stripped skips brackets
            stream.send_line("a\x1bb\nc\rd\x00\x7f\x80\x9b\x9f", sanitize=True)
            stream.send_line("\x1b\n\r", sanitize=True)
            await stream.drain()
            expected_first = (
                b"\x1b[200~abcd\x1b[201~\r" if mode_seq == b"\x1b[?2004h" else b"abcd\r"
            )
            assert writer.chunks == [expected_first, b"\r"]
            writer.chunks.clear()

        # Left-to-right validation: ESC before LF reports U+001B; LF before ESC U+000A
        with pytest.raises(UnsafePasteError, match="U\\+001B"):
            stream.send_line("\x1b\n")
        with pytest.raises(UnsafePasteError, match="U\\+000A"):
            stream.send_line("\n\x1b")

    # Missing writer raises RuntimeError; closed stream raises OSError(EBADF)
    ro_stream = AsyncTerminalStream(asyncio.StreamReader())
    with pytest.raises(RuntimeError, match="no writer"):
        ro_stream.send_line("pear")
    await ro_stream.aclose()

    closed_writer = _ChunkWriter()
    closed_stream = AsyncTerminalStream(asyncio.StreamReader(), closed_writer)
    await closed_stream.aclose()
    with pytest.raises(OSError, match="closed") as closed_err:
        closed_stream.send_line("pear")
    assert closed_err.value.errno == errno.EBADF
    assert closed_writer.chunks == []

    # Half-closed write_eof() raises OSError(EBADF)
    eof_writer = _ChunkWriter()
    async with AsyncTerminalStream(asyncio.StreamReader(), eof_writer) as eof_stream:
        eof_stream.write_eof()
        with pytest.raises(OSError, match="closed") as eof_err:
            eof_stream.send_line("pear")
        assert eof_err.value.errno == errno.EBADF
        assert eof_writer.chunks == []

    # Atomic BufferError: neither partial text nor Enter is queued when cap exceeded
    capped_writer = _ChunkWriter(hold_drain=True)
    async with AsyncTerminalStream(
        asyncio.StreamReader(),
        capped_writer,
        max_write_buffer=16,
    ) as capped:
        capped.terminal.feed(b"\x1b[?2004h")
        with pytest.raises(BufferError):
            capped.send_line("pear")  # 17 bytes > 16
        assert capped.write_buffer_size == 0
        assert capped_writer.chunks == []

        capped.terminal.feed(b"\x1b[?2004l")
        capped.send(b"123456789012")  # 12 bytes buffered
        assert capped.write_buffer_size == 12
        with pytest.raises(BufferError):
            capped.send_line("pear")  # 12 + 5 = 17 > 16
        assert capped.write_buffer_size == 12
        assert capped_writer.chunks == [b"123456789012"]
        capped_writer.release.set()
        await capped.drain()

    # Concurrent aclose() discards queued send_line atomically and reports ECANCELED
    cancel_writer = _ChunkWriter(hold_drain=True)
    cancel_stream = AsyncTerminalStream(asyncio.StreamReader(), cancel_writer)
    cancel_stream.terminal.feed(b"\x1b[?2004h")
    cancel_stream.send(b"HEAD")
    await cancel_writer.drain_entered.wait()
    cancel_stream.send_line("pear")
    assert cancel_stream.write_buffer_size == 4 + len(b"\x1b[200~pear\x1b[201~\r")
    drain_task = asyncio.create_task(cancel_stream.drain())
    await asyncio.sleep(0)
    close_task = asyncio.create_task(cancel_stream.aclose())
    cancel_writer.release.set()
    with pytest.raises(OSError, match="closed") as cancel_err:
        await drain_task
    assert cancel_err.value.errno == errno.ECANCELED
    await close_task
    assert cancel_writer.chunks == [b"HEAD"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
async def test_open_pty_send_line_repro_and_atomicity() -> None:
    """``PtySession.send_line`` adapts to ``?2004`` transitions and enforces caps."""
    guest = (
        "import os\n"
        "for n, mode in enumerate((b'l', b'h')):\n"
        "    hdr = b'\\x1b[?2004' + mode + b'PROMPT' + str(n).encode() + b'\\r\\n'\n"
        "    os.write(1, hdr)\n"
        "    seen = b''\n"
        "    while not seen.endswith(b'\\r'):\n"
        "        seen += os.read(0, 1)\n"
        "    os.write(1, b'RECEIVED=' + seen.hex().encode() + b'\\r\\n')\n"
    )
    async with open_pty(
        (sys.executable, "-c", guest),
        rows=8,
        cols=80,
        tty_mode="raw",
        max_write_buffer=32,
    ) as session:
        assert isinstance(session, AsyncSession)
        for i in range(2):
            await session.wait_for(f"PROMPT{i}", timeout=5.0)
            if i == 1:
                # 6 + 20 + 6 = 32 paste bytes fit alone, + 1 CR = 33 > 32 ->
                # atomic rejection prevents a split write from corrupting guest.
                with pytest.raises(BufferError):
                    session.send_line("x" * 20)
                assert session.write_buffer_size == 0
            session.send_line("pear")
            await session.drain()
        snap = await session.wait_for(
            lambda s: s.text.count("RECEIVED=") == 2,
            timeout=5.0,
        )
        received = [
            bytes.fromhex(line.removeprefix("RECEIVED="))
            for line in snap.lines
            if line.startswith("RECEIVED=")
        ]
        assert received == [b"pear\r", b"\x1b[200~pear\x1b[201~\r"]
        assert await session.process.wait() == 0

    # Concurrent aclose() cancels a queued PtySession.send_line() with ECANCELED
    stalled_guest = (
        "import os, time\nos.write(1, b'\\x1b[?2004hSTALLED\\r\\n')\ntime.sleep(10)\n"
    )
    async with open_pty(
        (sys.executable, "-c", stalled_guest),
        rows=4,
        cols=40,
        tty_mode="raw",
        write_high_water=0,
        max_write_buffer=262_144,
    ) as stalled_sess:
        await stalled_sess.wait_for("STALLED", timeout=5.0)
        # Fill PTY kernel buffer so the next send_line queues in user space.
        stalled_sess.send(b"z" * 131_072)
        assert stalled_sess.write_buffer_size > 0
        queued_before = stalled_sess.write_buffer_size
        stalled_sess.send_line("pear")
        assert stalled_sess.write_buffer_size == queued_before + len(
            b"\x1b[200~pear\x1b[201~\r"
        )
        drain_task = asyncio.create_task(stalled_sess.drain())
        await asyncio.sleep(0)
        close_task = asyncio.create_task(stalled_sess.aclose())
        with pytest.raises(OSError, match="closed") as pty_cancel_err:
            await drain_task
        assert pty_cancel_err.value.errno == errno.ECANCELED
        await close_task


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX PTY")
async def test_pty_session_paces_large_cooked_writes_without_echo_starvation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cap per-turn master writes so cooked echoes cannot overflow during bursts."""
    line = b"a" * 63 + b"\n"
    reader = (
        "import sys\n"
        "count = 0\n"
        "for row in sys.stdin:\n"
        "    if row.strip() == 'END':\n"
        "        break\n"
        "    count += 1\n"
        "print(f'LINES={count}')\n"
    )
    master_fd = -1
    write_sizes: list[int] = []
    real_write = os.write

    def tracked_write(fd: int, data: collections.abc.Buffer) -> int:
        n = real_write(fd, data)
        if fd == master_fd:
            write_sizes.append(n)
            time.sleep(0.002)
        return n

    monkeypatch.setattr(os, "write", tracked_write)
    async with open_pty(
        (sys.executable, "-u", "-c", reader),
        rows=24,
        cols=80,
        tty_mode="cooked",
        write_high_water=0,
    ) as session:
        master_fd = session._master_fd
        driver_limit = session._driver.write_chunk_bytes
        session.send(line * 1_024)
        await session.drain()
        for _ in range(226):
            session.send(line)
        session.send(b"END\n")
        await session.drain()
        snap = await session.wait_for("LINES=1250", timeout=10.0)
        assert await session.process.wait() == 0

    assert write_sizes
    assert max(write_sizes) <= driver_limit
    assert "LINES=1250" in snap.text
    recorder = find_flight_recorder(session.terminal.recorder)
    assert recorder is not None
    assert recorder.total_bytes == 81_267
    assert recorder.tail(64).endswith(b"END\r\nLINES=1250\r\n")


async def test_posix_pty_driver_selection_and_darwin_drain_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify OS PTY driver selection, looped 1 KiB XNU reads, and read-before-write."""
    assert _pty_driver_for_platform("linux") is _LINUX_PTY_DRIVER
    assert _pty_driver_for_platform("linux-musl") is _LINUX_PTY_DRIVER
    assert _pty_driver_for_platform("darwin") is _DARWIN_PTY_DRIVER
    assert _pty_driver_for_platform("freebsd14") is _POSIX_PTY_DRIVER
    assert _DARWIN_PTY_DRIVER.write_chunk_bytes == 512

    monkeypatch.setattr(sys, "platform", "darwin")
    assert _pty_driver_for_platform() is _DARWIN_PTY_DRIVER

    # Simulate macOS XNU capping each os.read(master_fd, N) at 1,024 bytes.
    xnu_chunks = iter([b"A" * 1_024, b"B" * 1_024, b"C" * 1_024, b"D" * 1_024, b""])

    def fake_xnu_read(fd: int, size: int) -> bytes:
        assert fd == 123
        assert size <= _DARWIN_PTY_DRIVER.read_chunk_bytes
        nxt = next(xnu_chunks)
        if not nxt:
            raise BlockingIOError
        return nxt

    monkeypatch.setattr(os, "read", fake_xnu_read)
    data, hit_eof, err = _DARWIN_PTY_DRIVER.read_nonblocking(123)
    assert len(data) == 4_096
    assert data == (b"A" * 1_024 + b"B" * 1_024 + b"C" * 1_024 + b"D" * 1_024)
    assert hit_eof is False
    assert err is None

    # Simulate kqueue delivering _on_writable before _on_readable on Darwin.
    ops: list[tuple[str, int]] = []
    inbound_queue = iter([b"ECHO_FIRST\r\n"])

    def fake_kqueue_read(fd: int, size: int) -> bytes:
        assert fd == 456
        try:
            chunk = next(inbound_queue)
        except StopIteration as exc:
            raise BlockingIOError from exc
        ops.append(("read", len(chunk)))
        return chunk

    def fake_kqueue_write(fd: int, buf: collections.abc.Buffer) -> int:
        assert fd == 456
        raw = bytes(buf)
        assert len(raw) <= 512
        ops.append(("write", len(raw)))
        return len(raw)

    monkeypatch.setattr(os, "read", fake_kqueue_read)
    monkeypatch.setattr(os, "write", fake_kqueue_write)

    term = libvt.Terminal(rows=4, cols=40)
    session = PtySession(
        master_fd=456,
        process=t.cast("asyncio.subprocess.Process", object()),
        terminal=term,
        write_high_water=0,
        _driver=_DARWIN_PTY_DRIVER,
    )
    session._loop = asyncio.get_running_loop()
    session._write_queue.append(bytearray(b"x" * 1_200))
    session._write_buffered_bytes = 1_200
    session._drain_event.clear()

    session._on_writable()
    assert ops == [("read", 12), ("write", 512)]
    assert session.write_buffer_size == 688
    assert "ECHO_FIRST" in term.committed.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes and PtySession")
async def test_pty_eof_waits_for_final_frame_batch_drain() -> None:
    """Defer EOF/read-error publication until active frame batches drain."""
    count = 75
    data = (
        b"".join(f"\x1b[?2026h\rF{i:03d}\x1b[?2026l".encode() for i in range(count))
        + b"\x1b[?2026h\rDONE"
    )

    @dataclasses.dataclass(frozen=True, slots=True)
    class _SplitEofDriver(_PosixPtyDriver):
        reads_iter: collections.abc.Iterator[tuple[bytes, bool, OSError | None]] = (
            dataclasses.field(default_factory=lambda: iter(()))
        )

        def read_nonblocking(
            self,
            fd: int,
            *,
            max_bytes: int | None = None,
        ) -> tuple[bytes, bool, OSError | None]:
            del fd, max_bytes
            return next(self.reads_iter, (b"", False, None))

    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    try:
        term = libvt.Terminal(rows=2, cols=8)
        proc = t.cast("asyncio.subprocess.Process", type("_P", (), {"returncode": 0})())
        driver = _SplitEofDriver(
            name="split-eof",
            write_chunk_bytes=512,
            read_chunk_bytes=4_096,
            read_turn_budget=65_536,
            reads_iter=iter([(data[:1_024], False, None), (data[1_024:], True, None)]),
        )
        session = PtySession(
            master_fd=r_fd,
            process=proc,
            terminal=term,
            _driver=driver,
        )
        seen: list[int] = []
        registered = asyncio.Event()

        def match(frame: libvt.Snapshot) -> bool:
            registered.set()
            if not frame[0].text.startswith("F"):
                return False
            idx = int(frame[0].text[1:])
            if not seen or seen[-1] != idx:
                seen.append(idx)
            return idx == count - 1

        waiter = asyncio.create_task(session.wait_for(match, timeout=2.0))
        eof_waiter = asyncio.create_task(
            session.wait_for(lambda _: session.eof, timeout=2.0)
        )
        await registered.wait()
        session._start_reading(asyncio.get_running_loop())
        os.write(w_fd, b"x")
        try:
            final_commit = await waiter
            end = await eof_waiter
        finally:
            session._remove_reader()
            for task in (waiter, eof_waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiter, eof_waiter, return_exceptions=True)

        assert seen == list(range(count))
        assert final_commit.lines == ("F074", "")
        assert end.lines == ("DONE", "")
    finally:
        os.close(r_fd)
        os.close(w_fd)

    # Non-EOF read error on a short read (< 32 frames) must still deliver frames first.
    err_data = b"".join(f"\x1b[?2026h\rF{i:03d}\x1b[?2026l".encode() for i in range(5))
    r2, w2 = os.pipe()
    os.set_blocking(r2, False)
    try:
        err_driver = _SplitEofDriver(
            name="split-eof",
            write_chunk_bytes=512,
            read_chunk_bytes=4_096,
            read_turn_budget=65_536,
            reads_iter=iter([(err_data, False, OSError(errno.ENODEV, "boom"))]),
        )
        term2 = libvt.Terminal(rows=2, cols=8)
        proc2 = t.cast(
            "asyncio.subprocess.Process", type("_P2", (), {"returncode": 0})()
        )
        session2 = PtySession(
            master_fd=r2,
            process=proc2,
            terminal=term2,
            _driver=err_driver,
        )
        wait_f4 = asyncio.create_task(session2.wait_for("F004", timeout=2.0))
        await asyncio.sleep(0)
        session2._start_reading(asyncio.get_running_loop())
        os.write(w2, b"x")
        try:
            snap = await wait_f4
            assert snap.lines == ("F004", "")
            with pytest.raises(OSError, match="boom"):
                await session2.wait_for(lambda _: False, timeout=1.0)
        finally:
            session2._remove_reader()
            if not wait_f4.done():
                wait_f4.cancel()
            await asyncio.gather(wait_f4, return_exceptions=True)
    finally:
        os.close(r2)
        os.close(w2)
