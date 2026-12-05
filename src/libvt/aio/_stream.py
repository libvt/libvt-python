"""Bidirectional ``asyncio`` stream adapter over :class:`~libvt.terminal.Terminal`."""

from __future__ import annotations

import asyncio
import collections
import collections.abc
import contextlib
import errno
import time
import typing as t

from libvt._util import _byte_view
from libvt.recorder import FlightRecorder
from libvt.terminal import Terminal

from ._core import (
    _PEER_EOF_ERRNOS,
    ReplyWriter,
    _join_close_task,
    _resolve_write_limits,
    _SessionCore,
    _validate_nonneg_seconds,
    _validate_pty_dims,
    _write_aborted,
)


class AsyncTerminalStream(_SessionCore):
    """Bidirectional ``asyncio`` stream adapter over :class:`~libvt.terminal.Terminal`.

    Coalesces frame wakeups across DEC mode ``?2026`` synchronized-output
    batches (bounded by *sync_timeout* using generation-safe expiry), expires
    any active ``?2026`` hold on ``EOF`` and :meth:`aclose`, and queues outbound
    :meth:`send`, :meth:`send_event`, :meth:`send_key`, :meth:`paste`,
    :meth:`send_line`, and automatic query replies onto a non-blocking
    single-FIFO writer queue so inbound reads never block on outbound
    backpressure.
    """

    _eof_wait_reason: t.ClassVar[str] = "stream reached EOF before predicate matched"
    _closed_wait_reason: t.ClassVar[str] = "stream closed before predicate matched"
    _timeout_target_label: t.ClassVar[str] = "terminal state"

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: ReplyWriter | None = None,
        *,
        terminal: Terminal | None = None,
        rows: int = 24,
        cols: int = 80,
        chunk_size: int = 4_096,
        sync_timeout: float = 1.0,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
    ) -> None:
        if (
            isinstance(chunk_size, bool)
            or not isinstance(chunk_size, int)
            or chunk_size < 1
        ):
            msg = f"chunk_size must be >= 1, got {chunk_size!r}"
            raise ValueError(msg)
        if terminal is None:
            _validate_pty_dims(rows, cols)
        _validate_nonneg_seconds(sync_timeout, "sync_timeout")
        eff_hw, eff_max = _resolve_write_limits(write_high_water, max_write_buffer)
        self.reader = reader
        self.writer = writer
        self.chunk_size = chunk_size
        self._read_pending: tuple[bytes, int] | None = None
        self._eof_pending = False
        self._write_wakeup = asyncio.Event()
        self._write_queue: collections.deque[bytes | None] = collections.deque()
        self._writer_draining = False
        self._write_eof_queued = False
        self._write_error: OSError | None = None
        self._task: asyncio.Task[None] | None = None
        self._read_task: asyncio.Task[bool] | None = None
        self._read_waiters = 0
        self._writer_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._init_session(
            terminal=(
                terminal
                if terminal is not None
                else Terminal(rows=rows, cols=cols, recorder=FlightRecorder())
            ),
            sync_timeout=sync_timeout,
            write_high_water=eff_hw,
            max_write_buffer=eff_max,
        )

    def _is_reply_sink_open(self) -> bool:
        return self.writer is not None

    def _enqueue_outbound(
        self,
        data: collections.abc.Buffer,
        *,
        is_reply: bool = False,
    ) -> None:
        self._enqueue_stream_write(data, is_reply=is_reply)

    def _sync_timer_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._task is None or self._task.done():
            return None
        with contextlib.suppress(RuntimeError):
            return asyncio.get_running_loop()
        return None

    def _is_wait_ended(self) -> bool:
        return self._eof or (
            self._closed and self._read_pending is None and not self._eof_pending
        )

    def _on_wait_matched(self) -> None:
        if self._task is None:
            self._mark_eof_if_drained()

    def _check_wait_error(self) -> None:
        if self._task is not None and self._task.done():
            if self._task.cancelled():
                self._task = None
            else:
                task_exc = self._task.exception()
                if task_exc is not None:
                    raise task_exc

    async def _wait_for_frame(self, wait_slice: float) -> None:
        if self._task is None and not self._closed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._pump_batch(), timeout=wait_slice)
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._frame_event.wait(),
                    timeout=wait_slice,
                )
        if self.terminal.synchronized:
            self._update_sync_timer(time.monotonic())

    def _ensure_writer_task(self) -> None:
        """Spawn the background ``_writer_loop`` task when a loop is running.

        Safe to call synchronously outside an event loop; when no loop is
        running yet, the task is started lazily on the next :meth:`drain` or
        running-loop write.

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> async def _check() -> bool:
        ...     stream = AsyncTerminalStream(asyncio.StreamReader())
        ...     stream._ensure_writer_task()
        ...     return stream._writer_task is None
        >>> asyncio.run(_check())
        True
        """
        if self._closed or self.writer is None:
            return
        if self._writer_task is None or self._writer_task.done():
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop()
                self._writer_task = asyncio.create_task(self._writer_loop())

    def _enqueue_stream_write(
        self,
        data: collections.abc.Buffer,
        *,
        is_reply: bool = False,
    ) -> None:
        """Queue outbound *data* onto the single-FIFO writer without awaiting.

        Writes the first chunk synchronously to ``writer.write()`` when idle so
        non-stalled writers observe bytes immediately, while queuing subsequent
        frames in FIFO order until ``writer.drain()`` completes. Automatic
        query replies (*is_reply* ``True``) drop silently if ``writer`` is
        missing, closed, or full rather than aborting inbound parsing.

        Parameters
        ----------
        data : collections.abc.Buffer
            Outbound byte sequence.
        is_reply : bool
            ``True`` when *data* originates from automatic VT query replies.

        Raises
        ------
        RuntimeError
            If ``writer`` is ``None`` and *is_reply* is ``False``.
        OSError
            If the stream is closed or half-closed and *is_reply* is ``False``.
        BufferError
            If buffering *data* would exceed :attr:`max_write_buffer` and
            *is_reply* is ``False``.

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> class _BufWriter:
        ...     def __init__(self) -> None:
        ...         self.buf = bytearray()
        ...     def write(self, data: bytes, /) -> None:
        ...         self.buf.extend(data)
        ...     async def drain(self) -> None:
        ...         pass
        ...     def close(self) -> None:
        ...         pass
        ...     async def wait_closed(self) -> None:
        ...         pass
        >>> async def _demo() -> tuple[bytes, int]:
        ...     w = _BufWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as s:
        ...         s._enqueue_stream_write(b"ping")
        ...         size = s.write_buffer_size
        ...     return bytes(w.buf), size
        >>> asyncio.run(_demo())
        (b'ping', 4)
        """
        with _byte_view(data) as mv:
            payload = mv.tobytes()
        if not payload:
            return
        if self.writer is None:
            if is_reply:
                return
            msg = "AsyncTerminalStream has no writer attached"
            raise RuntimeError(msg)
        if self._closed or self._write_eof_queued:
            if is_reply:
                return
            raise OSError(errno.EBADF, "stream writer is closed")
        if not is_reply and self._write_error is None:
            self._attach_reply_writer()
        if self._write_error is not None:
            if is_reply:
                return
            raise self._write_error
        if self._write_buffered_bytes + len(payload) > self.max_write_buffer:
            if is_reply:
                return
            msg = (
                f"stream write buffer exceeded {self.max_write_buffer} bytes; "
                "await stream.drain()"
            )
            raise BufferError(msg)

        if not self._write_queue and not self._writer_draining:
            try:
                self.writer.write(payload)
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._write_error = exc
                if not is_reply:
                    raise
                return
            self._writer_draining = True
            self._write_buffered_bytes = len(payload)
        else:
            self._write_queue.append(payload)
            self._write_buffered_bytes += len(payload)

        self._drain_event.clear()
        self._write_wakeup.set()
        self._ensure_writer_task()

    async def _writer_loop(self) -> None:
        """Drain queued outbound payloads and half-close sentinels in FIFO order.

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> class _MemWriter:
        ...     def __init__(self) -> None:
        ...         self.buf = bytearray()
        ...     def write(self, data: bytes, /) -> None:
        ...         self.buf.extend(data)
        ...     async def drain(self) -> None:
        ...         await asyncio.sleep(0)
        ...     def close(self) -> None:
        ...         pass
        ...     async def wait_closed(self) -> None:
        ...         pass
        >>> async def _demo() -> bytes:
        ...     w = _MemWriter()
        ...     stream = AsyncTerminalStream(
        ...         asyncio.StreamReader(),
        ...         w,
        ...         write_high_water=0,
        ...     )
        ...     async with stream as s:
        ...         s.send("a")
        ...         s.send("b")
        ...         await s.drain()
        ...     return bytes(w.buf)
        >>> asyncio.run(_demo())
        b'ab'
        """
        try:
            while not self._closed:
                if self._writer_draining and self.writer is not None:
                    try:
                        await self.writer.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                        self._write_error = exc
                        self._write_queue.clear()
                        self._write_buffered_bytes = 0
                        self._writer_draining = False
                        self._drain_event.set()
                        return
                    queued_sum = sum(len(x) for x in self._write_queue if x is not None)
                    self._write_buffered_bytes = queued_sum
                    self._writer_draining = False

                if self._write_queue and not self._closed:
                    item = self._write_queue.popleft()
                    if item is None:
                        if self.writer is not None:
                            eof_fn = getattr(self.writer, "write_eof", None)
                            if callable(eof_fn):
                                with contextlib.suppress(
                                    OSError,
                                    RuntimeError,
                                    NotImplementedError,
                                ):
                                    eof_fn()
                        self._drain_event.set()
                        return
                    if self.writer is not None:
                        try:
                            self.writer.write(item)
                        except (
                            BrokenPipeError,
                            ConnectionResetError,
                            OSError,
                        ) as exc:
                            self._write_error = exc
                            self._write_queue.clear()
                            self._write_buffered_bytes = 0
                            self._writer_draining = False
                            self._drain_event.set()
                            return
                        self._writer_draining = True
                    continue

                self._write_wakeup.clear()
                if self._write_queue or self._writer_draining or self._closed:
                    continue
                self._drain_event.set()
                await self._write_wakeup.wait()
        finally:
            self._writer_draining = False
            self._drain_event.set()

    def write_eof(self) -> None:
        """Signal half-close EOF on ``writer`` after queued outbound bytes flush.

        Raises
        ------
        RuntimeError
            If no ``writer`` was attached to this stream.
        OSError
            If the stream has already been closed via :meth:`aclose`.

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> class _EofWriter:
        ...     def __init__(self) -> None:
        ...         self.eof_sent = False
        ...     def write(self, data: bytes, /) -> None:
        ...         pass
        ...     def write_eof(self) -> None:
        ...         self.eof_sent = True
        ...     async def drain(self) -> None:
        ...         pass
        ...     def close(self) -> None:
        ...         pass
        ...     async def wait_closed(self) -> None:
        ...         pass
        >>> async def _demo() -> bool:
        ...     w = _EofWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as stream:
        ...         stream.write_eof()
        ...     return w.eof_sent
        >>> asyncio.run(_demo())
        True
        """
        if self.writer is None:
            msg = "AsyncTerminalStream has no writer attached"
            raise RuntimeError(msg)
        if self._closed:
            raise OSError(errno.EBADF, "stream writer is closed")
        if self._write_eof_queued:
            return
        self._write_eof_queued = True
        if not self._write_queue and not self._writer_draining:
            eof_fn = getattr(self.writer, "write_eof", None)
            if callable(eof_fn):
                with contextlib.suppress(OSError, RuntimeError, NotImplementedError):
                    eof_fn()
            return
        self._drain_event.clear()
        self._write_queue.append(None)
        self._write_wakeup.set()
        self._ensure_writer_task()

    async def drain(self) -> None:
        """Flush queued outbound frames and await ``writer.drain()``.

        Always yields at least one event-loop turn (``await asyncio.sleep(0)``)
        and propagates non-EOF peer write errors recorded by the background
        writer task.

        Raises
        ------
        OSError
            If flushing fails or :meth:`aclose` interrupts queued writes.
            A local interruption has errno ``ECANCELED``.

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> async def _check() -> int:
        ...     s = AsyncTerminalStream(asyncio.StreamReader())
        ...     await s.drain()
        ...     return s.write_buffer_size
        >>> asyncio.run(_check())
        0
        """
        if self.writer is None:
            await asyncio.sleep(0)
            return
        if not self._write_queue and not self._writer_draining:
            await asyncio.sleep(0)
        while (
            (self._write_queue or self._writer_draining)
            and not self._closed
            and self._write_error is None
        ):
            self._ensure_writer_task()
            await self._drain_event.wait()
        if (
            self._write_error is not None
            and self._write_error.errno not in _PEER_EOF_ERRNOS
        ):
            raise self._write_error

    def _mark_eof(self) -> None:
        self._eof_pending = False
        super()._mark_eof()

    async def pump_once(self) -> bool:
        """Feed one stream read and return whether it delivered data.

        Concurrent callers join the current read and share its result.
        EOF or close returns ``False``. Cancelling the last caller releases
        the reader.
        """
        if not await self._pump_batch():
            return False
        while self._read_pending is not None and await self._pump_batch():
            pass
        if self._eof_pending:
            await self._frame_waits.drained.wait()
            if not self._closed:
                self._mark_eof()
        return True

    async def _pump_batch(self) -> bool:
        """Share the reader task that advances one frame batch."""
        while not self._closed and not self._eof:
            task = self._read_task
            if task is not None and not task.done() and task.cancelling():
                await asyncio.wait((task,))
                continue
            if task is None or task.done():
                task = asyncio.create_task(self._read_chunk())
                self._read_task = task
                self._read_waiters = 0
            self._read_waiters += 1
            try:
                # A cancelled observer must leave other observers' read running.
                await asyncio.wait((task,))
                return False if task.cancelled() else task.result()
            finally:
                if self._read_task is task:
                    self._read_waiters -= 1
                    if self._read_waiters == 0 and not task.done():
                        if not task.cancelling():
                            task.cancel()
                        # Further cancellation of this caller must not interrupt
                        # the reader while it is releasing transport resources.
                        while not task.done():
                            with contextlib.suppress(asyncio.CancelledError):
                                await asyncio.wait((task,))
                    if self._read_task is task and task.done():
                        if not task.cancelled():
                            task.exception()
                        self._read_task = None
        return False

    async def _read_chunk(self) -> bool:
        """Feed a frame batch from the current input read."""
        if self._closed:
            return False
        await self._frame_waits.drained.wait()
        if self._closed:
            return False
        self._attach_reply_writer()
        pending = self._read_pending
        chunk, offset = (
            (await self.reader.read(self.chunk_size), 0) if pending is None else pending
        )
        if not chunk:
            self._mark_eof()
            return False
        offset = self._frame_waits.feed(self.terminal, chunk, offset)
        self._read_pending = (chunk, offset) if offset < len(chunk) else None
        self._eof_pending = self.reader.at_eof()
        replies = self.terminal.drain_replies()
        self._mark_eof_if_drained()
        if not self._eof:
            self._update_sync_timer(time.monotonic())
        if replies and self.writer is not None and not self._closed:
            self._enqueue_stream_write(replies, is_reply=True)
        return True

    def _mark_eof_if_drained(self) -> None:
        if (
            self._eof_pending
            and self._read_pending is None
            and self._frame_waits.drained.is_set()
        ):
            self._mark_eof()

    async def _finish_pending_read(self) -> None:
        """Publish the remaining bytes already received from the reader."""
        while self._read_pending is not None:
            await self._frame_waits.drained.wait()
            pending = self._read_pending
            if pending is None:
                break
            chunk, offset = pending
            if offset == len(chunk):
                self._read_pending = None
                break
            self._read_pending = (
                chunk,
                self._frame_waits.feed(self.terminal, chunk, offset),
            )
            self.terminal.drain_replies()
        if self._eof_pending:
            await self._frame_waits.drained.wait()
            self._mark_eof_if_drained()

    async def _pump_loop(self) -> None:
        try:
            while await self.pump_once():
                pass
        finally:
            self._cancel_sync_timer()
            self._frame_event.set()

    def start(self) -> asyncio.Task[None]:
        """Start background stream pumping on the running event loop."""
        if self._close_task is not None and not self._close_task.done():
            msg = "Cannot start a stream while it is closing"
            raise RuntimeError(msg)
        if self._task is None or self._task.done():
            self._close_task = None
            self._closed = False
            self._attach_reply_writer()
            self._task = asyncio.create_task(self._pump_loop())
        if self._write_queue or self._writer_draining:
            self._ensure_writer_task()
        return self._task

    async def aclose(self) -> None:
        """Join owned tasks, close the writer and expire any held frame.

        Concurrent callers share cleanup. A cancelled caller receives
        :exc:`asyncio.CancelledError` once cleanup finishes.
        """
        task = self._close_task
        if task is None:
            if self._closed:
                return
            if self._write_buffered_bytes and self._write_error is None:
                self._write_error = _write_aborted()
            self._closed = True
            task = self._close_task = asyncio.create_task(self._close_stream())
        try:
            await _join_close_task(task)
        finally:
            if self._close_task is task and task.done():
                self._close_task = None

    async def _close_stream(self) -> None:
        """Close the writer after both owned tasks have stopped."""
        self._write_wakeup.set()
        self._drain_event.set()
        self._cancel_sync_timer()
        try:
            tasks = [
                task
                for task in (self._task, self._writer_task, self._read_task)
                if task is not None
            ]
            for task in tasks:
                if not task.cancelling():
                    task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if self.writer is not None:
                self.writer.close()
                with contextlib.suppress(OSError):
                    await self.writer.wait_closed()
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    raise result
        finally:
            self._detach_reply_sink()
            self._task = None
            self._writer_task = None
            try:
                await self._finish_pending_read()
            finally:
                self._read_pending = None
                self._eof_pending = False
                self._write_queue.clear()
                self._write_buffered_bytes = 0
                self._writer_draining = False
                self._drain_event.set()
                self._expire_sync_and_wake()

    async def __aenter__(self) -> t.Self:
        """Start background pumping when entering an ``async with`` block."""
        self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        """Stop background pumping and close writer when leaving ``async with``."""
        await self.aclose()
