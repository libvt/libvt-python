"""Manually pumped asyncio transport for an existing terminal and endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import types
import typing as t
from collections import abc, deque
from dataclasses import dataclass

from . import session
from ._aio_rows import AsyncRows, ByteWrite, Reader, Writer
from ._buffers import wire_bytes
from ._pty_session import _watermarks
from .config import _count
from .errors import ClosedSession, EndOfStream, WaitTimeout
from .frame import CellPixels, Frame
from .input import InputEvent, Key, NewlineMode, Paste, Text
from .observation import Condition, Observer, _duration
from .terminal import Terminal


class _PreparedRows(AsyncRows):
    def _send_replies(self) -> None:
        # A read-only stream may share the terminal with a separately owned writer.
        pass

    @contextlib.contextmanager
    def _waiting_observer(self) -> abc.Generator[Observer, None, None]:
        with super()._waiting_observer() as watcher:
            if self._reason != "open":
                watcher._finish()
            yield watcher

    def end(self, *, eof: bool, finish_terminal: bool, read_owned: bool) -> None:
        with self._cv:
            if self._reason != "open":
                return
            self._reason = "eof" if eof else "closed"
            self._eof = eof
            self._set_hold(None)
            try:
                if finish_terminal:
                    self._term.finish()
                elif read_owned and self._term.sync_hold is not None:
                    self._term.expire_sync(self._term.sync_hold)
            finally:
                for watcher in self._waiting:
                    watcher._finish()
                self._notify_state()


@dataclass
class _Read:
    task: asyncio.Task[bool]
    callers: int = 0


async def _settle[T](task: asyncio.Task[T], *, cancel: bool) -> None:
    """Release an owned operation without interrupting its cancellation handler."""
    if cancel and not task.done() and not task.cancelling():
        task.cancel()
    interrupted = False
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            interrupted = True
    if not task.cancelled():
        task.exception()
    if interrupted:
        raise asyncio.CancelledError


class AsyncTerminalStream[R: Reader]:
    """Pump a reader on demand or in the background and optionally own its writer."""

    def __init__(
        self,
        reader: R,
        writer: Writer | None = None,
        *,
        terminal: Terminal | None = None,
        rows: int = 24,
        cols: int = 80,
        chunk_size: int = 4096,
        sync_timeout: float | None = 1,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
    ) -> None:
        from .aio import _AsyncHandle

        self.chunk_size = _count(chunk_size, "chunk_size", positive=True)
        self.write_high_water, self.max_write_buffer = _watermarks(
            write_high_water, max_write_buffer
        )
        self.reader = reader
        self.writer = writer
        self._owns_terminal = terminal is None
        self.terminal = Terminal(rows=rows, cols=cols) if terminal is None else terminal
        self._rows = _PreparedRows(
            self.terminal,
            session.Source("attached-stream", None, None),
            sync_timeout,
            bind_terminal=False,
        )
        self._rows._init_reads(self._close_failed)
        self._rows._input_limit = self.max_write_buffer
        self._handle = _AsyncHandle(self._rows)
        self._read: _Read | None = None
        self._driver: asyncio.Task[None] | None = None
        self._persistent = False
        self._waiters = 0
        self._read_error: Exception | None = None
        self._closing = False
        self._closed = False
        self._reported_failure = False
        self._finish_task: asyncio.Task[None] | None = None
        self._read_owned = False
        self._sink = self._accept_replies
        self._input = self._rows._answer
        self._pending: deque[bytes | None] = deque()
        self._inflight: ByteWrite | None = None
        self._size = 0
        self._write_error: Exception | None = None
        self._write_task: asyncio.Task[None] | None = None
        self._write_eof = False
        self._write_gate = asyncio.Event()
        self._claim_writer(flush=False)

    @property
    def frame(self) -> Frame:
        """Read the latest published frame, including during a held update."""
        return self.terminal.frame

    @property
    def eof(self) -> bool:
        """Whether the reader has reported natural EOF."""
        return self._rows.eof

    @property
    def write_buffer_size(self) -> int:
        """Count bytes awaiting acceptance by the supplied writer."""
        return self._size

    def _claim_writer(self, *, flush: bool = True) -> None:
        if self.writer is None:
            return
        if self.terminal._reply_listener is None and (
            self.terminal._request_owner in (None, self._input)
        ):
            self.terminal._reply_listener = self._sink
        if flush:
            if self.terminal._reply_listener is not self._sink:
                msg = "a different stream owns this terminal's replies"
                raise RuntimeError(msg)
            self._accept_replies()

    def _accept_replies(self) -> None:
        if self._closing or self._write_eof or not self.terminal._replies:
            return
        raw = self.terminal.take_replies()
        if self._write_error is None:
            try:
                self._enqueue(raw)
            except Exception as exc:  # noqa: BLE001 - deliver endpoint failure on the next write
                self._write_error = exc

    def _ensure_writer(self) -> None:
        if self._size and (self._write_task is None or self._write_task.done()):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._write_task = loop.create_task(self._flush())

    def _enqueue(self, raw: bytes) -> None:
        if self._size + len(raw) > self.max_write_buffer:
            msg = "terminal write buffer is full"
            raise BufferError(msg)
        if self._size:
            self._pending.append(raw)
        else:
            assert self.writer is not None
            try:
                transfer = ByteWrite(raw)
                transfer.offer(self.writer)
            except Exception as exc:
                self._write_error = exc
                raise
            self._inflight = transfer
        self._size += len(raw)
        self._write_gate.set()
        self._ensure_writer()

    def _half_close(self) -> None:
        action = getattr(self.writer, "write_eof", None)
        if callable(action):
            with contextlib.suppress(OSError, RuntimeError, NotImplementedError):
                action()

    async def _flush(self) -> None:
        assert self.writer is not None
        try:
            while (transfer := self._inflight) is not None:
                await self.writer.drain()
                self._size -= transfer.accepted
                self._write_gate.set()
                if not self._closing and transfer.offset < len(transfer.payload):
                    if not transfer.accepted:
                        await asyncio.sleep(0)
                    transfer.offer(self.writer)
                    continue
                self._inflight = None
                if self._closing or not self._pending:
                    return
                payload = self._pending.popleft()
                if payload is None:
                    self._half_close()
                    return
                self._inflight = ByteWrite(payload)
                self._inflight.offer(self.writer)
        except Exception as exc:  # noqa: BLE001 - propagate the supplied writer's failure
            self._write_error = exc
            self._size = 0
            self._inflight = None
            self._pending.clear()
        finally:
            self._write_gate.set()

    def _writable(self) -> None:
        if self.writer is None:
            msg = "stream has no writer"
            raise RuntimeError(msg)
        if self._closing or self._write_eof:
            msg = "stream writer is closed"
            raise OSError(errno.EBADF, msg)
        self._claim_writer()
        if self._write_error is not None:
            raise self._write_error

    def _submit(self, data: session._Submission) -> None:
        self._writable()
        raw = self._rows._admit(data, self._size, immediate=True)
        if raw:
            self._enqueue(raw)

    async def send(self, data: abc.Buffer) -> None:
        """Admit one copied byte buffer in wire order."""
        self._submit(wire_bytes(data))

    async def send_text(self, text: str) -> None:
        """Submit committed Unicode text as a single input operation."""
        await self.send_event(Text(text))

    async def send_event(self, event: InputEvent) -> None:
        """Encode and admit one event against the live input modes."""
        self._submit(event)

    async def send_key(self, chord: str) -> None:
        """Submit a named key chord."""
        await self.send_event(Key.parse(chord))

    async def paste(
        self,
        text: str,
        *,
        sanitize: bool = False,
        newlines: NewlineMode = "preserve",
        allow_unbracketed_newlines: bool = False,
    ) -> None:
        """Submit one paste with the requested newline policy."""
        await self.send_event(
            Paste(text, sanitize, newlines, allow_unbracketed_newlines)
        )

    async def send_line(self, text: str, *, sanitize: bool = False) -> None:
        """Admit a line and its encoded Enter together."""
        self._submit(session._line(text, sanitize))

    async def resize(
        self,
        *,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
        reflow: bool | None = None,
    ) -> None:
        """Apply an externally confirmed geometry change to the terminal."""
        with self._rows._cv:
            if self._closing or self._closed:
                msg = "terminal session closed"
                raise ClosedSession(msg)
            self._rows._host_update(
                "resize",
                lambda: self.terminal.resize(
                    rows=rows, cols=cols, cell_pixels=cell_pixels, reflow=reflow
                ),
            )

    def write_eof(self) -> None:
        """Queue a supported writer's half-close after previously admitted data."""
        if self._write_eof:
            return
        self._writable()
        self._write_eof = True
        self._write_gate.set()
        if self._size:
            self._pending.append(None)
        else:
            self._half_close()

    def _drain_target(self) -> int:
        return 0 if self._write_eof else self.write_high_water

    async def drain(self, *, timeout: float | None = None) -> None:
        """Wait until buffered writes drop to the high-water mark or EOF finishes."""
        self._ensure_writer()
        duration = _duration(timeout)
        try:
            async with asyncio.timeout(duration):
                while (
                    not self._closing
                    and self._write_error is None
                    and self._size > self._drain_target()
                ):
                    assert self._write_task is not None
                    self._write_gate.clear()
                    if self._size <= self._drain_target() or self._write_task.done():
                        break
                    await self._write_gate.wait()
        except TimeoutError as exc:
            msg = "drain"
            raise WaitTimeout(
                msg, self.frame, self._rows.capture(), timeout=timeout
            ) from exc
        if self._write_error is not None:
            raise self._write_error

    async def _read_once(self) -> bool:
        if self.terminal._request_owner not in (None, self._input):
            msg = "a different session owns this terminal's reader"
            raise RuntimeError(msg)
        self.terminal._request_owner = self._input
        self._read_owned = True
        self._rows._begin_read()
        try:
            data = await self.reader.read(self.chunk_size)
            if data:
                await self._rows.consume(data)
            at_eof = getattr(self.reader, "at_eof", None)
            if not data or (callable(at_eof) and at_eof() is True):
                self._rows.end(
                    eof=True, finish_terminal=self._owns_terminal, read_owned=True
                )
        except Exception as exc:
            self._read_error = exc
            self._rows.end(eof=False, finish_terminal=False, read_owned=True)
            raise
        finally:
            self._rows._reader_task = None
        return bool(data)

    async def pump_once(self) -> bool:
        """Share one read with other callers. Return False on EOF or local close."""
        while not self._closing and not self.eof:
            if self._rows._failure is not None:
                raise self._rows._failure
            if self._read_error is not None:
                raise self._read_error
            self._claim_writer()
            turn = self._read
            if turn is not None and turn.task.cancelling() and not turn.task.done():
                await asyncio.wait((turn.task,))
                continue
            if turn is None or turn.task.done():
                self._read = turn = _Read(asyncio.create_task(self._read_once()))
            turn.callers += 1
            try:
                await asyncio.wait((turn.task,))
                return not turn.task.cancelled() and turn.task.result()
            finally:
                turn.callers -= 1
                if not turn.callers and not turn.task.done():
                    await _settle(turn.task, cancel=not self._rows._consuming)
        return False

    async def _drive(self) -> None:
        while await self.pump_once():
            pass

    def _run_driver(self) -> asyncio.Task[None]:
        self._claim_writer()
        self._ensure_writer()
        if self.terminal._request_owner not in (None, self._input):
            msg = "a different session owns this terminal's reader"
            raise RuntimeError(msg)
        if self._driver is None or self._driver.done() or self._driver.cancelling():
            self._driver = asyncio.create_task(self._drive())
        return self._driver

    def start(self) -> asyncio.Task[None]:
        """Keep reading in the background until EOF or close."""
        if self._closing:
            msg = "stream is closing"
            raise RuntimeError(msg)
        self._persistent = True
        return self._run_driver()

    async def wait_for(
        self,
        condition: Condition,
        *,
        timeout: float | None = 2,
        attach_note: bool = True,
    ) -> Frame:
        """Read on demand until the condition matches a published frame."""
        self._waiters += 1
        try:
            if not self._closing and self._rows._reason == "open":
                self._run_driver()
            try:
                return await self._handle.wait_for(
                    condition, timeout=timeout, attach_note=attach_note
                )
            except EndOfStream:
                if self._read_error is not None:
                    raise self._read_error from None
                raise
        finally:
            self._waiters -= 1
            if not self._waiters and not self._persistent and self._driver is not None:
                await _settle(self._driver, cancel=True)

    async def __aenter__(self) -> t.Self:
        """Begin background reads for this context."""
        self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Join the reader, writer and owned endpoint cleanup."""
        await self.aclose()

    def _begin_close(self) -> asyncio.Task[None]:
        if self._finish_task is None:
            self._closing = True
            with self._rows._cv:
                self._rows._closed = True
                self._rows._notify_state()
            if self._size and self._write_error is None:
                msg = "session closed before queued writes finished"
                self._write_error = OSError(errno.ECANCELED, msg)
            self._write_gate.set()
            self._finish_task = asyncio.create_task(self._shutdown())
        return self._finish_task

    def _close_failed(self) -> None:
        # A timer can fail between calls to pump_once, without a waiter for cleanup.
        self._begin_close().add_done_callback(
            lambda task: None if task.cancelled() else task.exception()
        )

    async def aclose(self) -> None:
        """Finish the current read, close the writer once and preserve cancellation."""
        from .aio import _join_owner

        if not self._closed:
            await _join_owner(self._begin_close())
        if self._rows._failure is not None and not self._reported_failure:
            self._reported_failure = True
            raise self._rows._failure

    async def _shutdown(self) -> None:
        try:
            if self._driver is not None:
                await _settle(self._driver, cancel=True)
            if self._read is not None:
                await _settle(self._read.task, cancel=not self._rows._consuming)
            if self._write_task is not None:
                await _settle(self._write_task, cancel=True)
            if self.writer is not None:
                self.writer.close()
                await self.writer.wait_closed()
        finally:
            if self.terminal._reply_listener is self._sink:
                self.terminal._reply_listener = None
            if self.terminal._request_owner is self._input:
                self.terminal._request_owner = None
            self._rows.end(
                eof=False,
                finish_terminal=self._owns_terminal,
                read_owned=self._read_owned,
            )
            self._pending.clear()
            self._size = 0
            self._inflight = None
            self._closed = True
            self._write_gate.set()
        if self._read_error is not None:
            raise self._read_error
