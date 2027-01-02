"""Independent stream pumping and local resize rollback."""

from __future__ import annotations

import asyncio
import collections.abc
import os
import sys
from pathlib import Path
from typing import Literal, Never

import pytest

import libvt as vt
from libvt import aio
from libvt.errors import EndOfStream, UnsafePasteError, WaitTimeout
from libvt.testing import golden


@pytest.mark.parametrize(
    ("rows", "cols", "past"),
    [(24, 80, 500), (256, 128, 0)],
    ids=["shared-scrollback", "large-viewport"],
)
def test_wait_gets_its_turn_before_a_burst_exhausts_the_queue(
    rows: int, cols: int, past: int
) -> None:
    """A matching synchronized update survives later redraws in the same read."""

    async def exercise() -> None:
        reader = asyncio.StreamReader()
        async with aio.attach(reader, rows=rows, cols=cols) as stream:
            reader.feed_data(b"past\r\n" * past + b"READY")
            await stream.wait_for("READY")
            reader.feed_data(
                b"\x1b[?2026h\rgoal\x1b[?2026l"
                + b"".join(
                    f"\x1b[?2026h\r{i:04}\x1b[?2026l".encode() for i in range(15)
                )
            )
            reader.feed_eof()
            first = await stream.wait_for("goal")
            assert first.lines[-1 if past else 0] == "goalY"
            assert (await stream.wait_eof()).lines[-1 if past else 0] == "0014Y"

    asyncio.run(exercise())


def test_active_wait_receives_a_resize_larger_than_the_observer_budget() -> None:
    """A wait gets one turn even when reflow replaces the entire archive."""
    from libvt.errors import ObservationGap

    async def check() -> None:
        reader = asyncio.StreamReader()
        async with aio.attach(reader, rows=24, cols=80) as stream:
            reader.feed_data(b"ok\r\n" * 2024 + b"ready")
            await stream.wait_for("ready", timeout=10)
            started = asyncio.Event()

            def wide(frame: vt.Frame) -> bool:
                started.set()
                return frame.cols == 260

            async with stream.observe() as bounded:
                waiting = asyncio.create_task(stream.wait_for(wide, timeout=10))
                await asyncio.wait_for(started.wait(), timeout=10)
                await stream.resize(rows=24, cols=260)
                assert (await waiting).cols == 260
                with pytest.raises(ObservationGap):
                    await bounded.wait_for(wide, timeout=0)
            reader.feed_eof()

    asyncio.run(check())


def test_poll_preserves_another_waiters_wakeup() -> None:
    """An empty poll cannot unregister the task already waiting for output."""

    async def check() -> None:
        reader = asyncio.StreamReader()
        async with (
            aio.attach(reader, rows=1, cols=8) as stream,
            stream.observe() as seen,
        ):
            waiting = asyncio.create_task(seen.wait_for("go", timeout=2))
            await asyncio.sleep(0)
            with pytest.raises(WaitTimeout):
                await seen.wait_for("go", timeout=0)
            reader.feed_data(b"go")
            assert (await waiting).text == "go"
            reader.feed_eof()

    asyncio.run(check())


def test_live_wait_and_subscribed_wait_have_different_starting_frames() -> None:
    """An observer checks its unread initial frame once, then consumes later ones."""

    async def check() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"ACK 0")
        async with aio.attach(reader, rows=1, cols=10) as session:
            initial = await session.wait_for("ACK 0")
            async with session.observe() as seen, session.observe() as next_only:
                assert seen.initial is initial
                assert await session.wait_for("ACK", timeout=0) is initial
                assert await seen.wait_for("ACK", timeout=0) is initial
                with pytest.raises(WaitTimeout, match="in next publication"):
                    await seen.wait_for("ACK", timeout=0)
                with pytest.raises(WaitTimeout, match="in next publication"):
                    await next_only.wait_for_next("ACK", timeout=0)
                reader.feed_data(
                    b"\x1b[?2026h\rACK 1\x1b[?2026l\x1b[?2026h\rACK 2\x1b[?2026l"
                )
                assert (await seen.wait_for("ACK")).text == "ACK 1"
                assert (await seen.wait_for("ACK")).text == "ACK 2"
                assert (await next_only.wait_for_next("ACK")).text == "ACK 1"
                assert (await next_only.wait_for_next("ACK")).text == "ACK 2"
                reader.feed_eof()
                final = await session.wait_eof()
                async for _ in seen:
                    pass
                with pytest.raises(EndOfStream):
                    await seen.wait_for("ACK", timeout=0)
                assert await session.wait_for("ACK", timeout=0) is final

    asyncio.run(check())


def test_failed_async_wait_gives_back_only_its_newest_publication() -> None:
    """A timeout, a cancellation or the end of the stream keeps the frame shown."""

    async def check() -> None:
        reader = asyncio.StreamReader()
        async with (
            aio.attach(reader, rows=1, cols=8) as stream,
            stream.observe() as seen,
        ):
            reader.feed_data(b"AAA")
            await stream.wait_for("AAA", timeout=2)
            reader.feed_data(b"\r\x1b[KBBB")
            await stream.wait_for("BBB", timeout=2)
            with pytest.raises(WaitTimeout):
                await seen.wait_for("never", timeout=0)
            waiting = asyncio.create_task(seen.wait_for("never", timeout=None))
            await asyncio.sleep(0)
            assert not waiting.done()
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            with pytest.raises(WaitTimeout):
                await seen.wait_for("AAA", timeout=0)
            assert (await seen.wait_for("BBB", timeout=0)).lines == ("BBB",)
            reader.feed_data(b"\r\x1b[KCCC")
            await stream.wait_for("CCC", timeout=2)
            reader.feed_eof()
            await stream.wait_eof(timeout=2)
            with pytest.raises(EndOfStream):
                await seen.wait_for("never", timeout=0)
            with pytest.raises(EndOfStream):
                await seen.wait_for("BBB", timeout=0)
            assert (await seen.wait_for("CCC", timeout=0)).lines == ("CCC",)

    asyncio.run(check())


@pytest.mark.parametrize("appearance", [False, True])
def test_cancelled_matching_predicate_gives_back_the_publication(
    appearance: bool,
) -> None:
    """A cancellation requested by the matching predicate reaches the same wait."""

    async def check() -> None:
        reader = asyncio.StreamReader()
        async with (
            aio.attach(reader, rows=1, cols=8) as stream,
            stream.observe() as seen,
        ):
            wait = seen.wait_for_appearance if appearance else seen.wait_for

            def cancel(frame: vt.Frame) -> bool:
                if frame.text != "yes":
                    return False
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
                return True

            waiting = asyncio.create_task(wait(cancel))
            await asyncio.sleep(0)
            reader.feed_data(b"yes")
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert await wait("yes", timeout=0) is stream.frame
            with pytest.raises(WaitTimeout):
                await seen.wait_for("yes", timeout=0)
            reader.feed_eof()

    asyncio.run(check())


@pytest.mark.parametrize("failing_first", [True, False])
def test_failed_async_wait_wakes_another_task_waiting_on_the_observer(
    failing_first: bool,
) -> None:
    """Whichever task asked first, the one still waiting gets the frame given back."""

    async def settle() -> None:
        for _ in range(3):
            await asyncio.sleep(0)

    async def check() -> None:
        term = vt.Terminal(rows=1, cols=8)
        async with aio.AsyncObserver(term.observe()) as seen:
            second = None
            if not failing_first:
                second = asyncio.create_task(seen.wait_for("A", timeout=2))
                await settle()
            term.feed(b"A")
            arrived = term.frame
            failing = asyncio.create_task(seen.wait_for("never", timeout=None))
            await settle()
            if second is None:
                second = asyncio.create_task(seen.wait_for("A", timeout=2))
                await settle()
            failing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await failing
            assert await second is arrived

    asyncio.run(check())


def test_blocked_writer_and_borrowed_attached_stream() -> None:
    """Output and replies continue while an attached writer is blocked."""

    class Writer:
        def __init__(self) -> None:
            self.pending = bytearray()
            self.block = asyncio.Event()
            self.closed = False

        def write(self, data: bytes) -> None:
            self.pending.extend(data)

        async def drain(self) -> None:
            await self.block.wait()

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            assert self.closed

    async def check() -> None:
        r = asyncio.StreamReader()
        w = Writer()
        async with aio.attach(r, w, rows=2, cols=12) as stream:
            await stream.send(b"input")
            async with stream.observe() as seen:
                r.feed_data(
                    b"\x1b[?2026hflash\x1b[?2026l\x1b[?2026h\r\x1b[Kbase\x1b[?2026l\x1b[6n"
                )
                assert (
                    await seen.wait_for_appearance("flash", timeout=2)
                ).text == "flash"
                assert (
                    await seen.wait_for_appearance("base", timeout=2)
                ).text == "base"
            assert not w.block.is_set() and w.pending == b"input"
            w.block.set()
            await stream.drain(timeout=2)
            assert w.pending == b"input\x1b[1;5R"
            await stream.resize(rows=3, cols=17)
            r.feed_eof()
            assert (await stream.wait_eof(timeout=2)).size == (3, 17)
        assert not w.closed

    asyncio.run(check())


def test_host_geometry_survives_native_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected PTY resize preserves both reported geometries."""
    if os.name != "posix":
        pytest.skip("POSIX ioctl boundary")
    import fcntl
    import struct
    import termios

    child_code = (
        "import os\n"
        "os.write(1, b'READY')\n"
        "reply = input()\n"
        "print()\n"
        "print('OK-' + reply[::-1])\n"
        "input()\n"
    )
    with vt.spawn(
        [sys.executable, "-u", "-c", child_code],
        rows=4,
        cols=20,
    ) as child:
        before = child.wait_for("READY", timeout=4)

        def deny(fd: int, request: int, payload: bytes) -> Never:
            assert request == termios.TIOCSWINSZ
            assert struct.unpack("HHHH", payload) == (9, 30, 0, 0)
            msg = "scripted native refusal"
            raise OSError(msg)

        with monkeypatch.context() as m:
            m.setattr(fcntl, "ioctl", deny)
            with pytest.raises(OSError, match="native refusal"):
                child.resize(rows=9, cols=30)
        assert child.frame is before and child.host_size == (4, 20)
        child.send_line("pine")
        assert "OK-enip" in child.wait_for("OK-enip", timeout=4).lines
        child.send_line("done")
        assert child.wait_exit(timeout=4) == 0


@pytest.mark.parametrize("asynchronous", [False, True], ids=("sync", "async"))
@pytest.mark.parametrize("case", ["accepted", "partial", "queued"])
def test_native_drain_accounts_for_the_write_at_eof(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    asynchronous: bool,
    case: Literal["accepted", "partial", "queued"],
) -> None:
    """Resolve a drain from the native write count after output EOF."""
    if os.name != "posix":
        pytest.skip("Requires a POSIX PTY")
    from contextlib import nullcontext
    from threading import Event

    from libvt._posix import Channel
    from libvt.backends import PosixPty
    from libvt.errors import ClosedSession

    accepted, release = Event(), Event()
    payload = b"QP" if case == "partial" else b"Q"
    native_write = Channel.write

    def delay_return(channel: Channel, data: memoryview) -> int:
        if data != payload:
            return native_write(channel, data)
        count = native_write(channel, data[:1])
        assert count == 1
        accepted.set()
        assert release.wait(5)
        return count

    monkeypatch.setattr(Channel, "write", delay_return)
    code = (
        "import os, sys, termios, time\n"
        "assert os.read(0, 1) == b'Q'\n"
        "os.write(1, b'CHILD-READ-Q\\r\\n')\n"
        "termios.tcdrain(1)\n"
        "deadline = time.monotonic() + 60\n"
        "while not os.path.exists(sys.argv[1]):\n"
        "    assert time.monotonic() < deadline\n"
        "    time.sleep(0.005)\n"
    )
    exit_gate = tmp_path / "exit"
    command = [sys.executable, "-u", "-c", code, str(exit_gate)]
    backend = PosixPty(mode="raw")
    pending = ClosedSession if case == "queued" else WaitTimeout
    outcome = nullcontext() if case == "accepted" else pytest.raises(ClosedSession)

    async def check_async() -> None:
        async with aio.spawn(command, backend=backend) as child:
            try:
                await child.send(payload)
                assert await asyncio.to_thread(accepted.wait, 5)
                if case == "queued":
                    await child.send(b"unsent")
                exit_gate.touch()
                final = await child.wait_eof(timeout=30)
                assert await child.wait_exit(timeout=30) == 0
                assert "CHILD-READ-Q" in final.text
                with pytest.raises(pending):
                    await child.drain(timeout=0)
            finally:
                release.set()
            await child.wait_closed(timeout=30)
            with outcome:
                await child.drain(timeout=0)

    if asynchronous:
        asyncio.run(check_async())
        return
    with vt.spawn(command, backend=backend) as child:
        try:
            child.send(payload)
            assert accepted.wait(5)
            if case == "queued":
                child.send(b"unsent")
            exit_gate.touch()
            final = child.wait_eof(timeout=30)
            assert child.wait_exit(timeout=30) == 0
            assert "CHILD-READ-Q" in final.text
            with pytest.raises(pending):
                child.drain(timeout=0)
        finally:
            release.set()
        child.wait_closed(timeout=30)
        with outcome:
            child.drain(timeout=0)


def test_posix_and_windows_visual_masks_retain_original_wire() -> None:
    """Presentation masks leave the recorded byte stream unchanged."""
    import pathlib

    t = vt.Terminal(rows=2, cols=24)
    wire = b"/tmp/a/x\r\nC:\\work\\a\\x"
    with t.record() as r:
        t.feed(wire)
    masks = (pathlib.PurePosixPath("/tmp/a"), pathlib.PureWindowsPath("C:/work/a"))
    visual = golden(t, mask=masks).serialize()
    assert "/tmp/a" not in visual and "work" not in visual
    assert r.replay().frame.lines == ("/tmp/a/x", "C:\\work\\a\\x")


def test_live_drag_filter_and_atomic_empty_line(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Writer admission owns drag history, text negotiation and whole-line packets."""
    from libvt.frame import CellPixels
    from libvt.input import Mouse

    class Output:
        def __init__(self) -> None:
            self.chunks: list[bytes] = []

        def write(self, data: bytes) -> None:
            self.chunks.append(data)

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    async def check() -> None:
        reader = asyncio.StreamReader()
        writer = Output()
        async with aio.attach(reader, writer, cell_pixels=CellPixels(8, 16)) as s:
            with pytest.raises(UnsafePasteError, match="newline"):
                await s.paste("one\ntwo")
            reader.feed_data(b"\x1b[?1002;1006;2004h\x1b[>31uREADY")
            await s.wait_for("READY", timeout=vt_timeout(10))
            press = Mouse("press", (1, 2), "left")
            move = Mouse("move", (1, 2), "left")
            shifted = Mouse("move", (1, 2), "left", frozenset({"shift"}))
            for event in (press, move, shifted, shifted):
                await s.send_event(event)
            await s.send_line("")
            await s.send_line("x")
            await s.send_text("水é")
            await s.drain(timeout=vt_timeout(10))
            assert writer.chunks == [
                b"\x1b[<0;3;2M",
                b"\x1b[<36;3;2M",
                b"\x1b[13u",
                b"\x1b[0;;120u\x1b[13u",
                b"\x1b[0;;27700:233u",
            ]
            click = Mouse("click", (1, 2), "left", frozenset({"shift"}))
            with monkeypatch.context() as limits:
                limits.setattr(s._stream, "_input_limit", 10)
                with pytest.raises(ValueError, match="exceeds byte limit"):
                    await s.send_event(click)
            await s.send_event(shifted)
            await s.send_event(click)
            await s.send_event(shifted)
            await s.drain(timeout=vt_timeout(10))
            assert writer.chunks[5:] == [
                b"\x1b[<4;3;2M\x1b[<4;3;2m",
                b"\x1b[<36;3;2M",
            ]
            reader.feed_data(b"\x1b[?1016hNEXT")
            await s.wait_for("NEXT", timeout=vt_timeout(10))
            for _ in range(2):
                await s.send_event(move)
            await s.drain(timeout=vt_timeout(10))
            assert writer.chunks[-2:] == [b"\x1b[<32;20;24M"] * 2

    asyncio.run(check())


def test_cancelled_mouse_input_leaves_next_motion_and_input_order_intact(
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """A stalled writer may change modes and cancel earlier work before admission."""
    from libvt.input import Mouse

    async def check() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        calls: list[bytes] = []

        class Writer:
            def write(self, data: bytes) -> None:
                calls.append(data)
                entered.set()

            async def drain(self) -> None:
                await release.wait()

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        reader = asyncio.StreamReader()
        async with aio.attach(reader, Writer()) as stream:
            reader.feed_data(b"\x1b[?1002;1006hready")
            await stream.wait_for("ready", timeout=vt_timeout(10))
            held = Mouse("move", (0, 0), "left")
            await stream.send_event(held)
            await stream.send(bytes(stream._stream._input_limit - stream._stream.bytes))
            await asyncio.wait_for(entered.wait(), vt_timeout(10))
            move = Mouse("move", (0, 1), "left", pixels=(11, 8))
            click = Mouse("click", (0, 1), "middle", pixels=(13, 8))
            for event in (move, click):
                abandoned = asyncio.create_task(stream.send_event(event))
                await asyncio.sleep(0)
                assert not abandoned.done()
                abandoned.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await abandoned
            await asyncio.wait_for(stream.send_event(held), vt_timeout(10))
            first = asyncio.create_task(stream.send_event(click))
            second = asyncio.create_task(stream.send_text("é"))
            third = asyncio.create_task(stream.send_event(move))
            await asyncio.sleep(0)
            reader.feed_data(b"\x1b[>24u\x1b[?1016hMODE")
            await stream.wait_for("MODE", timeout=vt_timeout(10))
            assert not first.done() and not second.done() and not third.done()
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second, third), vt_timeout(10))
            await stream.drain(timeout=vt_timeout(10))
            assert calls[0] == b"\x1b[<32;1;1M"
            assert calls[2:] == [
                b"\x1b[<1;13;8M\x1b[<1;13;8m",
                b"\x1b[0;;233u",
                b"\x1b[<32;11;8M",
            ]

    asyncio.run(check())


def test_async_child_and_attached_reader_respect_raw_tail_budgets() -> None:
    """A zero-byte raw capture still counts bytes and publishes the full display."""

    async def run() -> None:
        result = await aio.run(
            [sys.executable, "-u", "-c", "import os; os.write(1, b'parsed')"],
            raw_limit=2,
        )
        result.check_returncode()
        assert result.capture.eof and result.capture.truncated
        assert result.frame.text == "parsed" and len(result.capture.raw_tail) == 2
        if os.name == "posix":
            assert result.capture.raw_tail == b"ed" and result.capture.raw_total == 6
        else:
            assert result.capture.source.kind == "conpty-output"
            assert result.capture.raw_total >= len(b"parsed")
        reader = asyncio.StreamReader()
        reader.feed_data(b"split")
        reader.feed_data(b" input")
        reader.feed_eof()
        async with aio.attach(reader, rows=1, cols=18, raw_limit=0) as stream:
            frame = await stream.wait_eof(timeout=4)
            capture = stream.capture()
        assert frame.text == "split input"
        assert capture.raw_total == 11 and capture.raw_tail == b""
        assert capture.eof and capture.truncated

    asyncio.run(run())


def test_raw_send_releases_borrowed_bytearray_at_admission() -> None:
    """An attached writer owns immutable bytes while its drain is stalled."""

    async def exercise() -> None:
        written = asyncio.Event()
        release = asyncio.Event()
        received: list[bytes] = []

        class Gate:
            def write(self, data: bytes) -> None:
                received.append(data)
                written.set()

            async def drain(self) -> None:
                await release.wait()

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        reader = asyncio.StreamReader()
        async with aio.attach(reader, Gate()) as stream:
            mutable = bytearray(b"E-X-")
            with memoryview(mutable) as view, view[::2] as selection:
                await stream.send(selection)
            mutable.clear()
            await written.wait()
            assert received == [b"EX"]
            release.set()
            await stream.drain(timeout=1)

    asyncio.run(exercise())


def test_owned_eof_drains_and_closes_writer_while_reader_remains_observable() -> None:
    """wait_eof establishes the final frame before native write teardown completes."""
    from libvt.errors import WaitTimeout

    async def exercise() -> None:
        accepted = asyncio.Event()
        delivered = asyncio.Event()
        close_entered = asyncio.Event()
        close_allowed = asyncio.Event()
        asyncio.get_running_loop().call_later(2, close_allowed.set)
        calls: list[bytes | str] = []

        class Writer:
            def write(self, data: bytes) -> None:
                calls.append(data)
                accepted.set()

            async def drain(self) -> None:
                await delivered.wait()

            def close(self) -> None:
                calls.append("close")

            async def wait_closed(self) -> None:
                calls.append("wait_closed")
                close_entered.set()
                await close_allowed.wait()

        reader = asyncio.StreamReader()
        async with aio.attach(reader, Writer(), own_transport=True) as stream:
            await stream.send(b"APP")
            await accepted.wait()
            reader.feed_data(b"done\x1b[6n")
            reader.feed_eof()
            assert (await stream.wait_eof(timeout=1)).text == "done"
            with pytest.raises(WaitTimeout) as timeout:
                await stream.wait_closed(timeout=0.01)
            assert timeout.value.phase == "close"
            delivered.set()
            await asyncio.wait_for(close_entered.wait(), 1)
            close_allowed.set()
            capture = await stream.wait_closed(timeout=1)
            assert capture.eof and capture.end_reason == "eof"
        assert calls == [b"APP", b"\x1b[1;5R", "close", "wait_closed"]

    asyncio.run(exercise())


def test_drain_boundary_and_cancelled_attached_closer() -> None:
    """Only preexisting writes belong to a drain; cancelling close joins its owner."""
    from libvt.errors import ClosedSession

    async def exercise() -> None:
        started: asyncio.Queue[bytes] = asyncio.Queue()
        gate = asyncio.Semaphore(0)
        close_entered = asyncio.Event()
        closed = asyncio.Event()
        asyncio.get_running_loop().call_later(2, closed.set)

        class Writer:
            def write(self, data: bytes) -> None:
                started.put_nowait(data)

            async def drain(self) -> None:
                await gate.acquire()

            def close(self) -> None:
                close_entered.set()

            async def wait_closed(self) -> None:
                await closed.wait()

        async with aio.attach(
            asyncio.StreamReader(), Writer(), own_transport=True
        ) as stream:
            await stream.send(b"first")
            assert await started.get() == b"first"
            earlier = asyncio.create_task(stream.drain(timeout=0.5))
            await asyncio.sleep(0)
            await stream.send(b"second")
            gate.release()
            assert await started.get() == b"second"
            await earlier
            later = asyncio.create_task(stream.drain())
            closing = asyncio.create_task(stream.aclose())
            await asyncio.wait_for(close_entered.wait(), 1)
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
            closed.set()
            with pytest.raises(asyncio.CancelledError):
                await closing
            with pytest.raises(ClosedSession):
                await later
            assert (await stream.wait_closed(timeout=0)).end_reason == "closed"

    asyncio.run(exercise())


def test_concurrent_attached_close_finishes_the_current_read() -> None:
    """Two close calls and a cancelled caller preserve one accepted read and hold."""
    packet = b"\x1b[?2026hFINAL"
    calls: list[str] = []

    async def exercise() -> None:
        entered, unwinding, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Reader:
            async def read(self, n: int) -> bytes:
                calls.append("read")
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    unwinding.set()
                    await release.wait()
                    return packet
                raise AssertionError

        class Writer:
            def write(self, data: bytes) -> None:
                raise AssertionError

            async def drain(self) -> None:
                raise AssertionError

            def close(self) -> None:
                calls.append("close")

            async def wait_closed(self) -> None:
                calls.append("wait_closed")

        async with aio.attach(Reader(), Writer(), own_transport=True) as stream:
            await entered.wait()
            before = stream.frame
            closer = asyncio.create_task(stream.aclose())
            await asyncio.wait_for(unwinding.wait(), 1)
            other = asyncio.create_task(stream.aclose())
            closer.cancel()
            await asyncio.sleep(0.01)
            try:
                assert not closer.done() and not other.done()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await closer
            await other
            capture = await stream.wait_closed(timeout=1)
            assert before.text == "" and capture.frame.text == "FINAL"
            assert (capture.raw_tail, capture.raw_total) == (packet, len(packet))
            assert capture.end_reason == "closed" and not capture.eof
            assert calls == ["read", "close", "wait_closed"]

    asyncio.run(exercise())


class _BufferWriter(bytearray):
    """An initially empty transport is false until its first write."""

    def __init__(self) -> None:
        super().__init__()
        self.closed = 0
        self.waited = 0

    def write(self, data: bytes) -> None:
        self.extend(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed += 1

    async def wait_closed(self) -> None:
        self.waited += 1


@pytest.mark.parametrize("attached", [True, False], ids=["attached", "child"])
def test_full_queue_yields_before_retry(
    monkeypatch: pytest.MonkeyPatch, *, attached: bool
) -> None:
    """An async sender must let the transport drain a full queue."""
    from libvt import session

    admit = session.Session._admit
    attempts = 0
    drained = asyncio.Event()

    def block_once(
        self: session.Session,
        operation: session._Submission,
        queued: int,
        *,
        immediate: bool = False,
    ) -> bytes | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            loop = asyncio.get_running_loop()

            def complete_drain() -> None:
                drained.set()
                self._notify_state()

            loop.call_soon(complete_drain)
            queued = self._input_limit
        else:
            assert drained.is_set(), "retried before the transport got a turn"
        return admit(self, operation, queued, immediate=immediate)

    monkeypatch.setattr(session.Session, "_admit", block_once)

    async def exercise() -> None:
        if attached:
            writer = _BufferWriter()
            async with aio.attach(asyncio.StreamReader(), writer) as stream:
                await stream.send(b"next")
                await stream.drain(timeout=1)
                assert bytes(writer) == b"next"
        else:
            command = [sys.executable, "-c", "input()"]
            async with aio.spawn(command) as child:
                await child.send_line("next")
                await child.drain(timeout=1)

    asyncio.run(exercise())
    assert attempts == 2


def test_empty_attached_writer_accepts_replies_and_input_in_order() -> None:
    """Supplying an empty byte buffer still gives the caller a writable session."""

    async def check() -> None:
        reader = asyncio.StreamReader()
        writer = _BufferWriter()
        async with aio.attach(reader, writer, own_transport=True) as stream:
            assert isinstance(stream, aio.AsyncWriteSession)
            reader.feed_data(b"OK\x1b[6n")
            await stream.wait_for("OK")
            await stream.send(b"next")
            await stream.drain(timeout=1)
            assert bytes(writer) == b"\x1b[1;3Rnext"
        assert writer.closed == writer.waited == 1

    asyncio.run(check())


def test_failed_final_hold_still_closes_the_owned_writer_and_wakes_readers() -> None:
    """Close reports one callback failure and preserves the latest publication."""
    from libvt.errors import BackendError
    from libvt.events import Event, HoldChanged

    async def check() -> None:
        reader = asyncio.StreamReader()
        writer = _BufferWriter()
        writer.extend(b"ready")
        cause = LookupError("cannot finish the redraw")
        held = asyncio.Event()

        def handler(event: Event) -> None:
            if isinstance(event, HoldChanged):
                if not event.active:
                    raise cause
                held.set()

        async with (
            aio.attach(
                reader, writer, own_transport=True, on_event=handler, sync_timeout=None
            ) as stream,
            stream.observe() as seen,
        ):
            reader.feed_data(b"kept\x1b[?2026h\rheld")
            await asyncio.wait_for(held.wait(), timeout=1)
            with pytest.raises(BackendError) as closed:
                await stream.aclose()
            assert closed.value.__cause__ is cause
            assert closed.value.operation == "close"
            assert closed.value.capture.frame.text == "kept"
            assert stream.capture().end_reason == "error"
            with pytest.raises(BackendError) as waiting:
                await seen.wait_for("missing", timeout=0)
            with pytest.raises(BackendError) as finished:
                await stream.wait_closed(timeout=0)
            assert waiting.value is finished.value is closed.value
            await stream.aclose()
        assert writer.closed == writer.waited == 1

    asyncio.run(check())


@pytest.mark.parametrize("failure_at", ["read", "write", "close"])
def test_attached_endpoint_failure_keeps_cause_and_releases_owner(
    failure_at: str,
) -> None:
    """Both explicit close and final capture report the failed channel operation."""
    from libvt.errors import BackendError

    calls: list[str] = []
    cause = OSError(f"{failure_at} broke")

    async def exercise() -> None:
        reader = asyncio.StreamReader()
        closed = asyncio.Event()

        class Writer:
            def write(self, data: bytes) -> None:
                calls.append("write")

            async def drain(self) -> None:
                if failure_at == "write":
                    raise cause

            def close(self) -> None:
                calls.append("close")

            async def wait_closed(self) -> None:
                calls.append("wait_closed")
                closed.set()
                if failure_at == "close":
                    raise cause

        async with aio.attach(reader, Writer(), own_transport=True) as stream:
            reader.feed_data(b"kept")
            await stream.wait_for("kept", timeout=1)
            if failure_at == "read":
                reader.set_exception(cause)
            elif failure_at == "write":
                await stream.send(b"wire")
            else:
                reader.feed_eof()
            await asyncio.wait_for(closed.wait(), 1)
            with pytest.raises(BackendError) as close_error:
                await stream.aclose()
            with pytest.raises(BackendError) as wait_error:
                await stream.wait_closed(timeout=1)
            assert wait_error.value is close_error.value
            assert close_error.value.__cause__ is cause
            assert close_error.value.operation == failure_at
            assert close_error.value.capture.frame.text == "kept"
            assert stream.capture().end_reason == "error"
            await stream.aclose()
        assert calls.count("close") == calls.count("wait_closed") == 1

    asyncio.run(exercise())


def test_wait_errors_bound_the_excerpt_and_report_the_pending_parser() -> None:
    """A stalled stream keeps safe, bounded text, parser state and retained bytes."""
    from libvt.errors import EndOfStream, WaitTimeout

    async def exercise() -> None:
        reader = asyncio.StreamReader()
        async with aio.attach(reader, rows=80, cols=100, raw_limit=57) as stream:
            wire = ("\u202e" + "A" * 512 + "\r\nNEXT\x1b]0;waiting").encode()
            reader.feed_data(wire)
            await stream.wait_for("NEXT", timeout=2)
            with pytest.raises(WaitTimeout) as failure:
                await stream.wait_for("missing", timeout=0.01)
            error = failure.value
            assert error.capture and error.capture.frame is error.frame
            assert error.parser_state == "osc" and error.recent_bytes == wire[-57:]
            assert error.condition == "missing" and not error.eof
            assert len(str(error)) <= 360 and all(
                c not in str(error) for c in "\n\r\x1b\u202e"
            )
            assert any(
                "Flight Recorder:" in note and "waiting" in note
                for note in error.__notes__
            )
            with pytest.raises(WaitTimeout) as quiet:
                await stream.wait_for("missing", timeout=0.01, attach_note=False)
            assert not hasattr(quiet.value, "__notes__")
            reader.feed_eof()
            with pytest.raises(EndOfStream) as finished:
                await stream.wait_for("missing", timeout=1)
            assert finished.value.capture and finished.value.eof
            assert finished.value.recent_bytes == wire[-57:]
            assert finished.value.condition == "missing"

    asyncio.run(exercise())


@pytest.mark.parametrize("transport", ["attached", "pty"])
def test_registered_waiters_receive_a_burst_in_their_own_task(transport: str) -> None:
    """A registered predicate sees every synchronized publication ahead of EOF."""
    import contextlib
    import contextvars

    from libvt import events
    from libvt.backends import PosixPty
    from libvt.errors import ObservationGap

    if transport == "pty" and os.name != "posix":
        pytest.skip("literal guest PTY stream required")
    count = 75
    wire = (
        b"".join(f"\x1b[?2026h\rF{i:03}\x1b[?2026l".encode() for i in range(count))
        + b"\x1b[?2026h\rDONE"
    )
    produced = 0

    def event(e: events.Event) -> None:
        nonlocal produced
        if isinstance(e, events.HoldChanged) and e.reason == "stream" and not e.active:
            produced += 1

    async def run() -> None:
        async with contextlib.AsyncExitStack() as stack:
            reader = asyncio.StreamReader()
            if transport == "attached":
                source = await stack.enter_async_context(
                    aio.attach(
                        reader, rows=2, cols=8, on_event=event, sync_timeout=None
                    )
                )
            else:
                source = await stack.enter_async_context(
                    aio.spawn(
                        [
                            sys.executable,
                            "-u",
                            "-c",
                            f"import os; os.read(0,1); os.write(1,{wire!r})",
                        ],
                        rows=2,
                        cols=8,
                        backend=PosixPty(mode="raw"),
                        on_event=event,
                        sync_timeout=None,
                    )
                )
            ready = asyncio.Event()
            seen: list[str] = []
            context = contextvars.ContextVar("registered-consumer", default=0)

            async def verify() -> vt.Frame:
                task = asyncio.current_task()
                context.set(0)

                def predicate(f: vt.Frame) -> bool:
                    ready.set()
                    assert asyncio.current_task() is task
                    word = f.lines[0]
                    if word.startswith("F"):
                        n = context.get()
                        assert word == f"F{n:03}"
                        assert produced - n - 1 < 32
                        seen.append(word)
                        context.set(n + 1)
                    return word == "F074"

                return await source.wait_for(predicate, timeout=5)

            async def cancel_first() -> None:
                own = asyncio.current_task()
                assert own is not None

                def predicate(f: vt.Frame) -> bool:
                    if f.lines[0] == "F000":
                        assert asyncio.current_task() is own
                        own.cancel()
                        return True
                    return False

                await source.wait_for(predicate, timeout=5)

            def fail_first(f: vt.Frame) -> bool:
                if f.lines[0] == "F000":
                    msg = "failed on first publication"
                    raise LookupError(msg)
                return False

            async with source.observe(capacity=1) as slow:
                waiter = asyncio.create_task(verify())
                cancelled = asyncio.create_task(cancel_first())
                failed = asyncio.create_task(source.wait_for(fail_first, timeout=5))
                final = asyncio.create_task(
                    source.wait_for(lambda _: source.eof, timeout=5)
                )
                await ready.wait()
                await asyncio.sleep(0)
                if isinstance(source, aio.AsyncProcess):
                    await source.send(b"x")
                else:
                    reader.feed_data(wire)
                    reader.feed_eof()
                try:
                    result = await waiter
                    assert result.lines == ("F074", "")
                    assert (await final).lines == ("DONE", "")
                    assert len(seen) == count
                    with pytest.raises(asyncio.CancelledError):
                        await cancelled
                    with pytest.raises(
                        LookupError, match="failed on first publication"
                    ):
                        await failed
                    with pytest.raises(ObservationGap) as gap:
                        await slow.__anext__()
                    assert gap.value.last_revision == slow.initial.revision
                    assert gap.value.baseline is not None
                finally:
                    for task in (waiter, cancelled, failed, final):
                        task.cancel()
                    await asyncio.gather(
                        waiter, cancelled, failed, final, return_exceptions=True
                    )

    asyncio.run(run())


@pytest.mark.parametrize("unread", [b"", b"\rUNREAD"])
def test_close_finishes_all_released_frames_in_the_accepted_read(unread: bytes) -> None:
    """Two closers can join a read while one waiter consumes its last frame."""
    from libvt import events

    wire = b"".join(f"\x1b[?2026h\rF{i:03}\x1b[?2026l".encode() for i in range(130))
    closers: list[asyncio.Task[None]] = []
    commits = 0

    async def run() -> None:
        class LimitedReader(asyncio.StreamReader):
            async def read(self, n: int = -1) -> bytes:
                return await super().read(min(n, len(wire)) if n > 0 else n)

        def event(e: events.Event) -> None:
            nonlocal commits
            if isinstance(e, events.HoldChanged) and not e.active:
                commits += 1
                if commits == 1:
                    closers.extend(
                        asyncio.create_task(stream.aclose()) for _ in range(2)
                    )
                elif commits == 64:
                    asyncio.get_running_loop().call_soon(closers[0].cancel)

        r = LimitedReader()
        async with aio.attach(r, rows=2, cols=8, on_event=event) as stream:
            last = asyncio.create_task(stream.wait_for("F129", timeout=5))
            await asyncio.sleep(0)
            r.feed_data(wire + unread)
            r.feed_eof()
            try:
                frame = await last
                first, second = await asyncio.gather(*closers, return_exceptions=True)
                assert isinstance(first, asyncio.CancelledError) and second is None
                capture = await stream.wait_closed(timeout=1)
                assert frame.lines == capture.frame.lines == ("F129", "")
                assert capture.eof is (not unread)
                assert capture.raw_tail == wire and capture.raw_total == len(wire)
                assert await r.read() == unread
            finally:
                await asyncio.gather(*closers, return_exceptions=True)

    asyncio.run(run())


def test_waiter_receives_eof_without_an_extra_publication() -> None:
    """A transport predicate may first become true at an empty final read."""

    async def check() -> None:
        reader = asyncio.StreamReader()
        async with aio.attach(reader, rows=2, cols=8) as stream:
            seen: list[str] = []
            registered = asyncio.Event()

            def condition(f: vt.Frame) -> bool:
                seen.append(f.text)
                registered.set()
                return stream.eof

            waiting = asyncio.create_task(stream.wait_for(condition))
            await registered.wait()
            reader.feed_data(b"wrong\r\x1b[Kright")
            await stream.wait_for("right")
            reader.feed_eof()
            end = await waiting
            assert end is stream.frame and end.text == "right"
            assert set(seen) == {"", "right"}

    asyncio.run(check())


def test_an_already_ended_session_evaluates_its_final_revision_once() -> None:
    """A second evaluation of the same EOF state cannot satisfy a wait."""
    from libvt.errors import EndOfStream

    async def check() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x1b[?2026hFINAL")
        reader.feed_eof()
        async with aio.attach(reader, rows=1, cols=8, sync_timeout=None) as stream:
            final = await stream.wait_eof(timeout=2)
            calls: list[vt.Frame] = []

            def twice(frame: vt.Frame) -> bool:
                calls.append(frame)
                return len(calls) == 2

            with pytest.raises(EndOfStream) as ended:
                await stream.wait_for(twice, timeout=0)
            assert calls == [final]
            assert ended.value.condition is twice
            assert (await stream.wait_for("FINAL", timeout=0)) is final

    asyncio.run(check())


@pytest.mark.parametrize("fail", [False, True])
def test_hold_timeout_callback_uses_the_attachment_loop_and_releases_writer(
    fail: bool,
) -> None:
    """An idle reader expires on the event loop and propagates a failed handler."""
    import threading

    from libvt import events
    from libvt.errors import BackendError

    async def run() -> None:
        reader = asyncio.StreamReader()
        loop = asyncio.get_running_loop()
        owner = threading.get_ident()
        visits = []
        closed = asyncio.Event()
        problem = LookupError("repaint rejected")

        class Sink:
            def write(self, data: bytes) -> None:
                pass

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                closed.set()

            async def wait_closed(self) -> None:
                assert closed.is_set()

        def event(e: events.Event) -> None:
            if isinstance(e, events.HoldChanged):
                local = threading.get_ident() == owner
                visits.append(
                    (
                        e.reason,
                        local
                        and asyncio.get_running_loop() is loop
                        and asyncio.current_task() is not None,
                    )
                )
                if fail and e.reason == "timeout":
                    raise problem

        async with aio.attach(
            reader, Sink(), own_transport=True, on_event=event, sync_timeout=0.02
        ) as stream:
            reader.feed_data(b"base\x1b[?2026h\rheld")
            if fail:
                with pytest.raises(BackendError) as result:
                    await stream.wait_for("held", timeout=1)
                assert result.value.__cause__ is problem
                assert result.value.operation == "sync_timeout"
                assert result.value.capture.frame.text == "base"
                with pytest.raises(BackendError) as final:
                    await stream.wait_closed(timeout=1)
                assert final.value is result.value
                assert closed.is_set()
            else:
                assert (await stream.wait_for("held", timeout=1)).text == "held"
                reader.feed_eof()
                assert (await stream.wait_closed(timeout=1)).eof
            assert visits == [("stream", True), ("timeout", True)]

    asyncio.run(run())


def test_deferred_stream_decision_runs_in_a_task_and_expires_at_close() -> None:
    """A worker's decision uses the stream's loop even when the reader is idle."""
    import dataclasses
    import threading

    from libvt import events
    from libvt.errors import ClosedSession, RequestExpired

    requests: list[events.ClipboardRead] = []
    owners: list[tuple[int, bool]] = []
    config = vt.Config(
        policy=vt.Policy(clipboard_read="ask"),
        limits=dataclasses.replace(vt.Limits(), max_reply_bytes=12),
    )

    def receive(event: events.Event) -> None:
        if isinstance(event, (events.ClipboardRead, events.Diagnostic)):
            owners.append((threading.get_ident(), asyncio.current_task() is not None))
        if isinstance(event, events.ClipboardRead):
            requests.append(event)

    async def drive() -> None:
        reader = asyncio.StreamReader()
        async with aio.attach(reader, config=config, on_event=receive) as stream:
            reader.feed_data(b"\x1b]52;c;?\x07\x1b]52;p;?\x07READY")
            await stream.wait_for("READY", timeout=5)
            await asyncio.to_thread(requests[0].reply, "bigger than the reply budget")
            reader.feed_eof()
            final = (await stream.wait_closed(timeout=5)).frame
            assert final.text == "READY"
            with pytest.raises(ClosedSession):
                await stream.resize(rows=3, cols=15)
            with pytest.raises(ClosedSession):
                await stream.set_theme(vt.Theme(scheme="light"))
            assert stream.frame is final

    asyncio.run(drive())
    assert owners == [(threading.get_ident(), True)] * 3
    with pytest.raises(RequestExpired):
        requests[1].decline()


def test_deferred_decision_failure_releases_the_idle_attached_writer() -> None:
    """The sender and the observing stream receive the deferred handler's error."""
    import dataclasses

    from libvt import events
    from libvt.errors import BackendError

    async def drive() -> None:
        reader = asyncio.StreamReader()
        closed = asyncio.Event()
        requests: list[events.ClipboardRead] = []
        failure = LookupError("reply rejected")

        class Writer:
            def write(self, data: bytes) -> None:
                raise AssertionError(data)

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                closed.set()

            async def wait_closed(self) -> None:
                assert closed.is_set()

        def receive(event: events.Event) -> None:
            if isinstance(event, events.ClipboardRead):
                requests.append(event)
            elif isinstance(event, events.Diagnostic):
                raise failure

        cfg = vt.Config(
            policy=vt.Policy(clipboard_read="ask"),
            limits=dataclasses.replace(vt.Limits(), max_reply_bytes=4),
        )
        async with aio.attach(
            reader, Writer(), config=cfg, own_transport=True, on_event=receive
        ) as stream:
            reader.feed_data(b"READY\x1b]52;c;?\x07")
            await stream.wait_for("READY", timeout=5)
            with pytest.raises(BackendError) as sender:
                await asyncio.to_thread(requests[0].reply, "a decision")
            with pytest.raises(BackendError) as observer:
                await stream.wait_closed(timeout=5)
            assert sender.value is observer.value
            assert sender.value.operation == "host_answer"
            assert sender.value.__cause__ is failure
            assert sender.value.capture.frame.text == "READY" and closed.is_set()

    asyncio.run(drive())


def test_read_only_child_pipe_observes_queries_and_negotiated_resize() -> None:
    """An independent host can service a guest after observing its passive reports."""
    import contextlib

    from libvt import events
    from libvt.config import ColorScheme

    async def exercise() -> None:
        guest = (
            "import os, sys\n"
            "os.write(1, b'\\x1b[?996n\\x1b[?2048hREADY')\n"
            "line = sys.stdin.buffer.readline().strip()\n"
            "os.write(1, b'\\r\\nACK ' + line)\n"
        )
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-c",
            guest,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert child.stdout is not None and child.stdin is not None
            notifications: list[events.Event] = []
            loop = asyncio.get_running_loop()

            def receive(event: events.Event) -> None:
                assert (
                    asyncio.get_running_loop() is loop
                    and asyncio.current_task() is not None
                )
                notifications.append(event)

            async with aio.attach(
                child.stdout,
                rows=2,
                cols=18,
                config=vt.Config(policy=vt.Policy(emit_replies=False)),
                on_event=receive,
            ) as stream:
                assert (await stream.wait_for("READY", timeout=10)).lines[0] == "READY"
                await stream.resize(rows=3, cols=20)
                assert notifications == [
                    events.ColorSchemeQueried(ColorScheme.DARK),
                    events.Resized(3, 20),
                    events.InBandResize(3, 20),
                ]
                child.stdin.write(b"dark 3x20\n")
                await child.stdin.drain()
                final = await stream.wait_eof(timeout=10)
                assert final.lines[:2] == ("READY", "ACK dark 3x20")
            assert await asyncio.wait_for(child.wait(), timeout=10) == 0
        finally:
            if child.stdin is not None:
                child.stdin.close()
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.kill()
                await child.wait()

    asyncio.run(exercise())


def test_preloaded_reader_yields_cooperatively_before_eof() -> None:
    """A preloaded reader yields to callbacks and honors wait_eof timeouts."""
    from libvt.errors import WaitTimeout

    async def exercise_turns() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"A" * 262_144)
        reader.feed_eof()
        turns: list[bool] = []
        async with aio.attach(reader, rows=4, cols=40) as stream:
            asyncio.get_running_loop().call_soon(lambda: turns.append(stream.eof))
            await stream.wait_eof(timeout=5)
        assert turns == [False]

    async def exercise_timeout() -> None:
        class BurstReader:
            def __init__(self, chunks: int) -> None:
                self.remaining = chunks

            async def read(self, n: int) -> bytes:
                if self.remaining <= 0:
                    return b""
                self.remaining -= 1
                return b"A" * min(n, 65_536)

        async with aio.attach(BurstReader(512), rows=4, cols=40) as stream:
            with pytest.raises(WaitTimeout):
                await stream.wait_eof(timeout=0.005)

    asyncio.run(exercise_turns())
    asyncio.run(exercise_timeout())


def test_attached_writer_backpressure_wakes_without_polling() -> None:
    """A full AsyncWriteSession queue resumes promptly when the writer drains."""
    from libvt import session as vt_session

    async def exercise() -> None:
        gate = asyncio.Event()

        class GatedWriter:
            def __init__(self) -> None:
                self.received = bytearray()

            def write(self, data: bytes) -> int:
                self.received.extend(data)
                return len(data)

            async def drain(self) -> None:
                await gate.wait()

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        writer = GatedWriter()
        reader = asyncio.StreamReader()
        async with aio.attach(reader, writer) as stream:
            full = b"x" * vt_session._MAX_PENDING_INPUT
            await stream.send(full)
            blocked = asyncio.create_task(stream.send(b"tail"))
            await asyncio.sleep(0)
            assert not blocked.done()
            gate.set()
            await asyncio.wait_for(blocked, 1)
            await asyncio.wait_for(stream.drain(timeout=1), 1)
            assert bytes(writer.received) == full + b"tail"

    asyncio.run(exercise())
