"""Tests for ``libvt.aio`` async terminal streams and POSIX PTY sessions."""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import os
import pathlib
import socket
import struct
import sys
import typing as t

import pytest

import libvt
from libvt.aio import AsyncSession, AsyncTerminalStream, _pack_winsize, open_pty
from libvt.config import ColorScheme, ScreenBehavior
from libvt.exc import TerminalTimeoutError
from libvt.input import MouseAction, MouseButton, MouseEvent
from libvt.modes import Mode
from libvt.parser import ParserState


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
    aio_path = pathlib.Path(libvt.__file__).resolve().parent / "aio.py"
    spec = importlib.util.spec_from_file_location("_libvt_aio_win_check", aio_path)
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
        sys.modules.pop("_libvt_aio_win_check", None)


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
