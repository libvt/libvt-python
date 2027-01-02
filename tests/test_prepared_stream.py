"""Prepared stream ownership, terminal reply order and shared reads."""

from __future__ import annotations

import asyncio
import collections.abc
import errno
from pathlib import Path

import pytest

from libvt import Config, Frame, Limits, Policy, Terminal, Theme
from libvt.aio import AsyncObserver, AsyncSession, AsyncTerminalStream
from libvt.errors import ClosedSession, EndOfStream, UnsafePasteError, WaitTimeout
from libvt.recording import Recording


class _Writer:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.accept = asyncio.Event()
        self.accept.set()
        self.closed = 0
        self.half_closed = False
        self.failure: OSError | None = None

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        if self.failure:
            raise self.failure

    async def drain(self) -> None:
        await self.accept.wait()

    def write_eof(self) -> None:
        self.half_closed = True

    def close(self) -> None:
        self.closed += 1

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


def test_a_timeout_can_cross_a_worker_boundary_without_a_local_predicate() -> None:
    """A callable can hold a stream or a closure that cannot be pickled."""
    import copy
    import pickle

    async def check() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"READY")
        async with AsyncTerminalStream(reader, rows=1, cols=8) as stream:
            await stream.wait_for("READY")

            def done(frame: Frame) -> bool:
                return "done" in frame.lines

            with pytest.raises(WaitTimeout) as failure:
                await stream.wait_for(done, timeout=0)
            original = failure.value
            restored = pickle.loads(pickle.dumps(original))
            assert original.condition is done
            assert (
                copy.copy(original).condition
                is copy.deepcopy(original).condition
                is done
            )
            assert restored.condition is None
            assert restored.phase == original.phase
            assert restored.capture == original.capture
            assert restored.frame.text == "READY" and restored.recent_bytes == b"READY"

    asyncio.run(check())


def test_stream_waits_preserve_gaps_and_do_not_consume_invalid_searches() -> None:
    """A cursor jump leaves a visible space even when a prompt soft wraps."""

    async def exercise() -> None:
        reader = asyncio.StreamReader()
        term = Terminal(rows=2, cols=5)
        async with (
            AsyncTerminalStream(reader, terminal=term) as stream,
            AsyncObserver(term.observe()) as seen,
        ):
            reader.feed_data(b"RE\x1b[5GADY")
            reader.feed_eof()
            with pytest.raises(EndOfStream):
                await stream.wait_for("READY")
            assert (await stream.wait_for("RE  ADY")).lines == ("RE  A", "DY")
            with pytest.raises(ValueError, match="empty search"):
                await seen.wait_for("", timeout=0)
            assert (await seen.wait_for("RE  ADY", timeout=0)).text == "RE  A\nDY"

    asyncio.run(exercise())


@pytest.mark.parametrize("prepared", [False, True])
def test_counted_byte_writer_commits_each_prefix_once(prepared: bool) -> None:
    """Read output during a blocked short write, then drain user input and replies."""
    from libvt.aio import attach

    async def run() -> None:
        reader = asyncio.StreamReader()
        pause = asyncio.Event()
        stalled = asyncio.Event()
        output = bytearray()

        class Writer:
            attempts = 0

            def write(self, data: bytes) -> int:
                self.attempts += 1
                if self.attempts == 1:
                    return 0
                count = min(2, len(data))
                output.extend(data[:count])
                return count

            async def drain(self) -> None:
                if not pause.is_set():
                    stalled.set()
                    await pause.wait()

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        if prepared:
            stream = AsyncTerminalStream(reader, Writer(), write_high_water=0)
            try:
                await stream.send(b"abcdef")
                await asyncio.wait_for(stalled.wait(), 2)
                reader.feed_data(b"\x1b[5nREADY")
                assert "READY" in (await stream.wait_for("READY")).text
                pause.set()
                await asyncio.wait_for(stream.drain(), 2)
            finally:
                await stream.aclose()
        else:
            async with attach(reader, Writer()) as attached:
                await attached.send(b"abcdef")
                await asyncio.wait_for(stalled.wait(), 2)
                reader.feed_data(b"\x1b[5nREADY")
                assert "READY" in (await attached.wait_for("READY")).text
                pause.set()
                await attached.drain(timeout=2)
                reader.feed_eof()
        assert output == b"abcdef\x1b[0n"

    asyncio.run(run())


@pytest.mark.parametrize("activate", ["start", "read", "send"])
def test_only_the_current_writer_receives_terminal_replies(activate: str) -> None:
    """Attach a prepared successor by starting, reading or sending."""

    async def exercise() -> None:
        term = Terminal(rows=2, cols=12)
        old, new = _Writer(), _Writer()
        first = AsyncTerminalStream(asyncio.StreamReader(), old, terminal=term)
        reader = asyncio.StreamReader()
        following = AsyncTerminalStream(reader, new, terminal=term, write_high_water=0)
        passive = AsyncTerminalStream(asyncio.StreamReader(), terminal=term)
        assert isinstance(following, AsyncSession)
        term.enqueue_reply(b"old")
        await first.aclose()
        await passive.aclose()
        term.feed(b"\x1b[?2031h")
        if activate == "start":
            following.start()
        elif activate == "read":
            reader.feed_data(b"next")
            assert await following.pump_once()
        term.set_theme(Theme(scheme="light"))
        term.enqueue_reply(b"-")
        await first.aclose()
        await following.send(b"|")
        await following.drain()
        await following.aclose()
        assert b"".join(new.writes) == b"\x1b[?997;2n-|"
        assert old.writes == [b"old"] and old.closed == new.closed == 1
        term.enqueue_reply(b"after")
        assert term.take_replies() == b"after"

    asyncio.run(exercise())


def test_a_failed_prior_reply_blocks_later_input() -> None:
    """Preserve a transport failure ahead of later input."""

    async def exercise() -> None:
        term = Terminal()
        previous = AsyncTerminalStream(asyncio.StreamReader(), _Writer(), terminal=term)
        writer = _Writer()
        failed = OSError(errno.EIO, "reply failed")
        writer.failure = failed
        following = AsyncTerminalStream(asyncio.StreamReader(), writer, terminal=term)
        await previous.aclose()
        term.enqueue_reply(b"reply")
        with pytest.raises(OSError, match="reply failed") as send_error:
            await following.send_text("input")
        with pytest.raises(OSError, match="reply failed") as drain_error:
            await following.drain()
        assert send_error.value is drain_error.value is failed
        await following.aclose()
        assert writer.writes == [b"reply"] and writer.closed == 1

    asyncio.run(exercise())


def test_manual_waiter_releases_the_reader_after_its_timeout() -> None:
    """A foreground wait neither abandons its publications nor retains an idle read."""

    async def exercise() -> None:
        class CountingReader(asyncio.StreamReader):
            active = 0
            peak = 0

            async def read(self, n: int = -1) -> bytes:
                self.active += 1
                self.peak = max(self.active, self.peak)
                try:
                    return await super().read(n)
                finally:
                    self.active -= 1

        reader = CountingReader()
        stream = AsyncTerminalStream(reader, rows=2, cols=9)
        with pytest.raises(WaitTimeout):
            await stream.wait_for("never", timeout=0.02)
        assert reader.active == 0
        ready = asyncio.Event()
        seen: list[Frame] = []

        def inspect(frame: Frame) -> bool:
            ready.set()
            if frame.lines[0]:
                seen.append(frame)
            return frame.lines[0] == "119"

        waiter = asyncio.create_task(stream.wait_for(inspect, timeout=10))
        await ready.wait()
        one = asyncio.create_task(stream.pump_once())
        await asyncio.sleep(0)
        reader.feed_data(
            b"".join(f"\x1b[?2026h\r{i:03}\x1b[?2026l".encode() for i in range(120))
        )
        reader.feed_eof()
        assert await one
        assert (await waiter).lines == ("119", "")
        assert [frame.lines[0] for frame in seen] == [f"{i:03}" for i in range(120)]
        assert reader.peak == 1 and stream.eof
        with pytest.raises(EndOfStream):
            await stream.wait_for("absent")
        await stream.aclose()

    asyncio.run(exercise())


@pytest.mark.parametrize("abandon", [False, True])
def test_stalled_writer_leaves_inbound_publications_observable(abandon: bool) -> None:
    """A blocked drain leaves incoming bytes and replies in order."""

    async def exercise() -> None:
        writer = _Writer()
        writer.accept.clear()
        reader = asyncio.StreamReader()
        async with AsyncTerminalStream(reader, writer, rows=2, cols=15) as stream:
            with pytest.raises(UnsafePasteError, match="newline"):
                await stream.paste("one\ntwo")
            await stream.send(b"one")
            await stream.send(bytearray(b"two"))
            reader.feed_data(b"ALIVE\x1b[6n")
            assert (await stream.wait_for("ALIVE")).lines == ("ALIVE", "")
            assert writer.writes == [b"one"]
            stream.write_eof()
            drain = asyncio.create_task(stream.drain())
            await asyncio.sleep(0)
            assert not drain.done()
            if abandon:
                await stream.aclose()
                with pytest.raises(OSError, match="before queued writes") as exc:
                    await drain
                assert exc.value.errno == errno.ECANCELED
                assert writer.writes == [b"one"] and not writer.half_closed
            else:
                writer.accept.set()
                await drain
                assert writer.writes == [b"one", b"two", b"\x1b[1;6R"]
                assert writer.half_closed
        assert writer.closed == 1

    asyncio.run(exercise())


def test_explicit_host_reply_is_bounded_and_replays_without_a_writer(
    tmp_path: Path,
) -> None:
    """An explicit reply survives replay and observes its whole-message budget."""
    term = Terminal(
        config=Config(
            policy=Policy(emit_replies=False), limits=Limits(max_reply_bytes=3)
        )
    )
    data = bytearray(b"12345")
    with term.record() as journal:
        term.feed(b"\x1b[6n")
        with memoryview(data) as root, root[::2] as every_other:
            term.enqueue_reply(every_other)
        data.extend(b"!")
        term.enqueue_reply(b"extra")
    saved = tmp_path / "replies.vtr"
    journal.save(saved)
    assert term.take_replies() == b"135"
    assert Recording.load(saved).replay().take_replies() == b"135"


def test_network_peer_accepts_cursor_reply_and_acknowledges_input() -> None:
    """A real socket peer verifies both the reply and line encoding."""

    async def exercise() -> None:
        acknowledged = asyncio.get_running_loop().create_future()

        async def guest(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                writer.write(b"PEER\x1b[6n")
                await writer.drain()
                reply = await reader.readuntil(b"R")
                line = await reader.readuntil(b"\r")
                writer.write(b"\r\nACK " + line[:-1][::-1])
                await writer.drain()
                acknowledged.set_result((reply, line))
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(guest, host="127.0.0.1", port=0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            async with AsyncTerminalStream(
                reader, writer, rows=3, cols=12, write_high_water=0
            ) as stream:
                assert (await stream.wait_for("PEER", timeout=5)).lines[0] == "PEER"
                await stream.send_line("iris")
                await stream.drain()
                assert await asyncio.wait_for(acknowledged, 5) == (
                    b"\x1b[1;5R",
                    b"iris\r",
                )
                assert (await stream.wait_for("ACK siri", timeout=5)).lines[
                    1
                ] == "ACK siri"

    asyncio.run(exercise())


def test_second_wait_can_begin_during_the_first_readers_cancellation() -> None:
    """A new foreground waiter gets the next read after the first reader unwinds."""

    async def exercise() -> None:
        reading = asyncio.Event()
        leaving = asyncio.Event()
        release = asyncio.Event()

        class Reader(asyncio.StreamReader):
            async def read(self, n: int = -1) -> bytes:
                reading.set()
                try:
                    return await super().read(n)
                except asyncio.CancelledError:
                    leaving.set()
                    await release.wait()
                    raise

        reader = Reader()
        stream = AsyncTerminalStream(reader)
        first = asyncio.create_task(stream.wait_for("old"))
        await reading.wait()
        first.cancel()
        await leaving.wait()
        next_wait = asyncio.create_task(stream.wait_for("next", timeout=1))
        await asyncio.sleep(0)
        reader.feed_data(b"next")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        try:
            assert (await next_wait).lines[0] == "next"
        finally:
            await stream.aclose()

    asyncio.run(exercise())


def test_attaching_an_idle_reader_starts_the_existing_holds_timeout() -> None:
    """A borrowed terminal may already be holding a repaint before its first read."""

    async def run() -> None:
        term = Terminal(rows=1, cols=8)
        term.feed(b"base\x1b[?2026h\rheld")
        reader = asyncio.StreamReader()
        async with AsyncTerminalStream(
            reader, terminal=term, sync_timeout=0.02
        ) as stream:
            assert (await stream.wait_for("held", timeout=1)).text == "held"
            assert not stream.eof
        term.feed(b"!")
        assert term.frame.text == "held!"

    asyncio.run(run())


def test_prepared_timeout_failure_releases_the_writer_and_borrowed_terminal() -> None:
    """A manually pumped stream owns its writer even between reads."""
    from libvt import events
    from libvt.errors import BackendError

    cause = LookupError("declined late repaint")

    def handler(e: events.Event) -> None:
        if isinstance(e, events.HoldChanged) and e.reason == "timeout":
            raise cause

    async def run() -> None:
        reader = asyncio.StreamReader()
        writer = _Writer()
        term = Terminal(rows=1, cols=8, on_event=handler)
        stream = AsyncTerminalStream(reader, writer, terminal=term, sync_timeout=0.02)
        reader.feed_data(b"base\x1b[?2026h\rheld")
        assert await stream.pump_once()
        try:
            with pytest.raises(BackendError) as failure:
                await stream.wait_for("held", timeout=1)
            assert failure.value.__cause__ is cause
            async with asyncio.timeout(1):
                while not writer.closed:
                    await asyncio.sleep(0.01)
            assert writer.closed == 1
        finally:
            with pytest.raises(BackendError) as finished:
                await stream.aclose()
            assert finished.value.__cause__ is cause
        term.reset()
        term.feed(b"ready")
        assert term.frame.text == "ready"

    asyncio.run(run())


def test_write_high_water_backpressure_and_eof() -> None:
    """drain() waits only above write_high_water, then drains to zero on write_eof()."""

    async def exercise() -> None:
        writer = _Writer()
        writer.accept.clear()
        reader = asyncio.StreamReader()
        async with AsyncTerminalStream(
            reader, writer, write_high_water=4, max_write_buffer=32
        ) as stream:
            await stream.resize(rows=4, cols=20)
            assert stream.frame.size == (4, 20)
            await stream.send(b"ab")
            assert stream.write_buffer_size == 2
            await asyncio.wait_for(stream.drain(), 0.2)

            await stream.send(b"cdef")
            assert stream.write_buffer_size == 6
            with pytest.raises(WaitTimeout):
                await stream.drain(timeout=0)
            waiting = asyncio.create_task(stream.drain())
            await asyncio.sleep(0)
            assert not waiting.done()

            writer.accept.set()
            await asyncio.wait_for(waiting, 1)
            assert stream.write_buffer_size <= 4

            writer.accept.clear()
            await stream.send(b"gh")
            stream.write_eof()
            eof_drain = asyncio.create_task(stream.drain())
            await asyncio.sleep(0)
            assert not eof_drain.done()

            writer.accept.set()
            await asyncio.wait_for(eof_drain, 1)
            assert stream.write_buffer_size == 0
            assert writer.half_closed

    asyncio.run(exercise())


def test_prepared_stream_resize_while_closing_raises_closed_session() -> None:
    """Calling resize() while close is joining a writer raises ClosedSession."""

    class _SlowCloseWriter(_Writer):
        def __init__(self) -> None:
            super().__init__()
            self.closing = asyncio.Event()
            self.release = asyncio.Event()

        async def wait_closed(self) -> None:
            self.closing.set()
            await self.release.wait()

    async def exercise() -> None:
        writer = _SlowCloseWriter()
        stream = AsyncTerminalStream(asyncio.StreamReader(), writer, rows=2, cols=8)
        closer = asyncio.create_task(stream.aclose())
        await writer.closing.wait()
        with pytest.raises(ClosedSession):
            await stream.resize(rows=4, cols=10)
        assert stream.frame.size == (2, 8)
        writer.release.set()
        await closer

    asyncio.run(exercise())


def test_click_admission_requires_room_for_both_edges(
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Refusal leaves a drag active even when the press alone would fit."""
    from libvt.input import Mouse

    async def run() -> None:
        reader = asyncio.StreamReader()
        writer = _Writer()
        writer.accept.clear()
        drag = Mouse("move", (0, 1), "left")
        click = Mouse("click", (0, 1), "left")
        packet = b"\x1b[<0;2;1M\x1b[<0;2;1m"
        async with AsyncTerminalStream(
            reader, writer, max_write_buffer=len(packet), write_high_water=0
        ) as stream:
            reader.feed_data(b"\x1b[?1002;1006hREADY")
            await stream.wait_for("READY", timeout=vt_timeout(10))
            await stream.send_event(Mouse("press", (0, 1), "left"))
            with pytest.raises(BufferError, match="full"):
                await stream.send_event(click)
            await stream.send_event(drag)
            writer.accept.set()
            await asyncio.wait_for(stream.drain(), vt_timeout(10))
            await stream.send_event(click)
            await asyncio.wait_for(stream.drain(), vt_timeout(10))
            await stream.send_event(drag)
            await asyncio.wait_for(stream.drain(), vt_timeout(10))
            assert writer.writes == [b"\x1b[<0;2;1M", packet, b"\x1b[<32;2;1M"]

    asyncio.run(run())
