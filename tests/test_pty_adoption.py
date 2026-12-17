"""Native ownership, prepared observations and input on an adopted POSIX PTY."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import sys

import pytest

from libvt import Frame, Terminal
from libvt.aio import PtySession
from libvt.events import Bell, Event

if sys.platform == "win32":
    pytest.skip("POSIX terminal required", allow_module_level=True)


@pytest.mark.parametrize(
    ("cancel_first", "count"),
    [
        pytest.param(False, 34, id="join"),
        pytest.param(True, 34, id="cancel-one"),
        pytest.param(
            False,
            450,
            marks=pytest.mark.skipif(
                not sys.platform.startswith("linux"),
                reason="Linux raw PTY accepts 9,450 bytes before the first read",
            ),
            id="several-linux-reads",
        ),
    ],
)
def test_close_delivers_each_buffered_publication(
    cancel_first: bool, count: int
) -> None:
    """Both closers share the master drain. A cancelled closer retains its outcome."""
    import tty

    async def exercise() -> None:
        payload = b"".join(
            f"\x1b[?2026h\rF{i:03}\x1b[?2026l".encode() for i in range(count)
        )
        master, slave = os.openpty()
        closers: list[asyncio.Task[None]] = []
        seen: list[Frame] = []
        handle = None
        try:
            tty.setraw(slave)
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-c",
                f"import os; assert os.write(1, {payload!r}) == {len(payload)}",
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
            assert await asyncio.wait_for(proc.wait(), 30) == 0
            term = Terminal(rows=2, cols=8)
            handle = PtySession(master_fd=master, process=proc, terminal=term)
            assert handle.process is proc

            def inspect(frame: Frame) -> bool:
                nonlocal slave
                if not frame.lines[0]:
                    return False
                seen.append(frame)
                if cancel_first and frame.lines[0] == "F000":
                    closers[0].cancel()
                if frame.lines[0] != f"F{count - 1:03}":
                    return False
                os.close(slave)
                slave = -1
                return True

            waiting = asyncio.create_task(handle.wait_for(inspect, timeout=30))
            await asyncio.sleep(0)
            assert handle.frame.lines == ("", "")
            closers.extend(asyncio.create_task(handle.aclose()) for _ in range(2))
            left, right = await asyncio.gather(*closers, return_exceptions=True)
            assert (
                isinstance(left, asyncio.CancelledError)
                if cancel_first
                else left is None
            )
            assert right is None
            assert await waiting is seen[-1]
            assert term.frame.lines == handle.frame.lines == (f"F{count - 1:03}", "")
            assert [f.lines[0] for f in seen] == [f"F{i:03}" for i in range(count)]
            assert handle.eof and handle.closed_before_eof
            assert await handle.aclose() is None
            assert handle.returncode == 0
            with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as closed:
                os.fstat(master)
            assert closed.value.errno == errno.EBADF
        finally:
            if slave != -1:
                os.close(slave)
            if handle is None:
                os.close(master)
            else:
                await handle.aclose()

    asyncio.run(exercise())


def test_adoption_keeps_parser_and_child_authority() -> None:
    """The child completes the existing CSI and checks its cursor reply."""
    import tty

    async def exercise() -> None:
        events: list[Event] = []
        term = Terminal(rows=4, cols=30, on_event=events.append)
        term.feed(b"\x1b[3")
        master, slave = os.openpty()
        tty.setraw(slave)
        program = """import os
os.write(1, b'2mX\\x07\\x1b[6n')
reply = b''
while not reply.endswith(b'R'):
    reply += os.read(0, 1)
os.write(1, b'READY')
while os.read(0, 1) != b'!': pass
size = os.get_terminal_size()
os.write(1, f'\\r\\nACK {reply.hex()} {size.columns}x{size.lines}'.encode())
"""
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", program, stdin=slave, stdout=slave, stderr=slave
        )
        handle = None
        try:
            with contextlib.ExitStack() as pipes:
                reader, writer = os.pipe()
                pipes.callback(os.close, reader)
                pipes.callback(os.close, writer)
                with pytest.raises(OSError, match="POSIX terminal") as invalid:
                    PtySession(master_fd=reader, process=proc, terminal=term)
                assert invalid.value.errno == errno.ENOTTY
                os.write(writer, b"ok")
                assert os.read(reader, 2) == b"ok"
            with pytest.raises(ValueError, match="write_high_water"):
                PtySession(
                    master_fd=master,
                    process=proc,
                    terminal=term,
                    max_write_buffer=2,
                    write_high_water=3,
                )
            assert os.get_blocking(master)
            handle = PtySession(master_fd=master, process=proc, terminal=term)
            with pytest.raises(ValueError, match="session owner"):
                PtySession(master_fd=master, process=proc, terminal=term)
            async with handle:
                os.close(slave)
                slave = -1
                frame = await handle.wait_for("XREADY", timeout=30)
                assert frame[0, 0].style.fg == 2 and Bell() in events
                await handle.resize(rows=6, cols=38)
                await handle.send(b"!")
                await handle.drain()
                assert await proc.wait() == 0
                final = await handle.wait_for(lambda _: handle.eof, timeout=30)
                assert final.lines[1] == "ACK 1b5b313b3252 38x6"
                assert term.frame is final
            assert handle.eof and not handle.closed_before_eof
            term.reset()
            term.feed(b"reused\x07")
            assert term.frame.lines[0] == "reused" and events.count(Bell()) == 2
        finally:
            if slave != -1:
                os.close(slave)
            if handle is None:
                os.close(master)
            else:
                await handle.aclose()
            if proc.returncode is None:
                proc.kill()
            await proc.wait()

    asyncio.run(exercise())


def test_adopted_close_leaves_callers_slave_and_reused_descriptor_open() -> None:
    """Close terminates the transferred live child and releases only its master."""

    async def exercise() -> None:
        master, slave = os.openpty()
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            "import time; time.sleep(60)",
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        try:
            handle = PtySession(master_fd=master, process=proc, terminal=Terminal())
            await asyncio.wait_for(handle.aclose(), 30)
            code = handle.returncode
            assert code is not None and code == proc.returncode and code < 0
            assert handle.closed_before_eof and not handle.eof
            os.fstat(slave)
            with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as failure:
                os.fstat(master)
            assert failure.value.errno == errno.EBADF
            reader, writer = os.pipe()
            try:
                assert await handle.aclose() is None
                assert handle.returncode == code
                os.write(writer, b"r")
                assert os.read(reader, 1) == b"r"
            finally:
                os.close(reader)
                os.close(writer)
        finally:
            os.close(slave)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await proc.wait()

    asyncio.run(exercise())


def test_adopted_child_can_publish_from_its_hangup_handler() -> None:
    """Close lets the transferred direct child finish its terminal cleanup."""

    async def exercise() -> None:
        master, slave = os.openpty()
        script = """import os, signal
def finish(signum, frame):
    os.write(1, b'FINAL')
    os._exit(12)
receive, send = os.pipe()
os.set_blocking(send, False)
signal.set_wakeup_fd(send)
signal.signal(signal.SIGHUP, finish)
os.write(1, b'READY\\r\\n')
os.read(receive, 1)
"""
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", script, stdin=slave, stdout=slave, stderr=slave
        )
        handle = PtySession(master_fd=master, process=proc, terminal=Terminal())
        os.close(slave)
        async with handle:
            ready = await handle.wait_for("READY", timeout=30)
            assert await handle.aclose() is None
            assert handle.returncode == 12
            assert proc.returncode == 12 and handle.eof
            assert ready.lines[:2] == ("READY", "")
            assert handle.frame.lines[:2] == ("READY", "FINAL")
        assert await handle.aclose() is None

    asyncio.run(exercise())
