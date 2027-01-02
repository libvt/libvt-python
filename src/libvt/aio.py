"""Async process facades and independently pumped attached byte streams."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import types
import typing as t
from collections import abc

from . import session
from ._aio_rows import AsyncRows, ByteWrite, Reader, Writer
from ._buffers import wire_bytes
from ._prepared_stream import AsyncTerminalStream
from ._pty_session import (
    AsyncSession,
    PtyOptions,
    PtySession,
    PtyTerminal,
    TtyMode,
    open_pty,
)
from .backends import BackendInfo, Feature
from .config import _DEFAULT_CONFIG, Config, Theme
from .errors import BackendError, ClosedSession, EndOfStream, WaitTimeout
from .events import Event
from .frame import CellPixels, Changes, Frame, Revision, Size
from .input import InputEvent, InputState, Key, NewlineMode, Paste, Text
from .observation import Condition, Observer, View, _deadline, _duration, _Scan
from .recorder import FlightRecorder
from .terminal import Terminal

if t.TYPE_CHECKING:
    from .observation import _WaitStart
    from .recording import Recording


__all__ = [
    "AsyncObserver",
    "AsyncProcess",
    "AsyncReadSession",
    "AsyncSession",
    "AsyncTerminalStream",
    "AsyncWriteSession",
    "PtyOptions",
    "PtySession",
    "PtyTerminal",
    "Reader",
    "TtyMode",
    "Writer",
    "attach",
    "open_pty",
    "run",
    "spawn",
]


class _SubmitTimeoutError(Exception):
    """Sentinel so AsyncProcess._submit builds its timeout outside _writers."""


class AsyncObserver:
    """Await publications in one bounded continuous observation interval."""

    def __init__(self, observer: Observer) -> None:
        self._o = observer

    @property
    def initial(self) -> Frame:
        """The frame captured atomically with subscription registration."""
        return self._o.initial

    async def __aenter__(self) -> t.Self:
        """Acquire this observation interval."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Release this subscription and its retained frames."""
        self._o.close()

    def __aiter__(self) -> t.Self:
        """Iterate future publications in order."""
        return self

    async def _next(self, deadline: float | None, scan: _Scan | None = None) -> Frame:
        frame = self._o._poll(scan=scan)
        if frame is not None:
            return frame
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()

        def wake() -> None:
            loop.call_soon_threadsafe(changed.set)

        remaining = None if deadline is None else deadline - time.monotonic()
        try:
            async with asyncio.timeout(remaining):
                while (frame := self._o._poll(wake, scan)) is None:
                    await changed.wait()
                    changed.clear()
        except TimeoutError as exc:
            raise self._o._wait_error(WaitTimeout) from exc
        else:
            return frame
        finally:
            self._o._unlisten(wake)

    async def __anext__(self) -> Frame:
        """Await one publication, stream completion or an observation gap."""
        try:
            return await self._next(None)
        except EndOfStream:
            raise StopAsyncIteration from None

    async def _wait(
        self,
        condition: Condition,
        timeout: float | None,
        start: _WaitStart,
        *,
        preserve: bool = False,
    ) -> Frame:
        deadline = _deadline(timeout)
        previous = self._o._initial_match(condition, start)
        if previous and start == "current":
            self._o._current_unread = False
            return self._o.last
        if start == "next":
            self._o._current_unread = False
        with self._o._scanning(preserve=preserve) as scan:
            task = asyncio.current_task() if scan is not None else None
            while True:
                try:
                    f = await self._next(deadline, scan)
                except (WaitTimeout, EndOfStream) as error:
                    error._awaiting(
                        condition,
                        timeout,
                        appearance=start == "appearance",
                        next_only=start == "next",
                    )
                    raise
                hit = self._o._matches(f, condition)
                if task is not None and task.cancelling():
                    # A predicate can cancel its own task. Deliver that request
                    # while the scan can still return this frame to the observer.
                    await asyncio.sleep(0)
                if hit and (start != "appearance" or not previous):
                    return f
                previous = hit

    async def wait_for(
        self, condition: Condition, *, timeout: float | None = 2
    ) -> Frame:
        """Consume through the first matching frame, including an unread initial frame.

        A wait that raises or is cancelled gives back the newest publication it
        read. The next read starts from that frame, the one on screen now, and the
        older publications the wait read stay consumed. A closed or gapped
        observer gives nothing back.
        """
        start: _WaitStart = "current" if self._o._current_unread else "next"
        return await self._wait(condition, timeout, start, preserve=True)

    async def wait_for_next(
        self, condition: Condition, *, timeout: float | None = 2
    ) -> Frame:
        """Consume subsequent publications through the first matching frame.

        Unlike :meth:`wait_for`, this ignores an unread initial frame and waits
        strictly for subsequent publications. A wait that raises gives back its
        newest subsequently read publication as :meth:`wait_for` does.
        """
        return await self._wait(condition, timeout, "next", preserve=True)

    async def wait_for_appearance(
        self, condition: Condition, *, timeout: float | None = 2
    ) -> Frame:
        """Await a false-to-true transition in the observed publications.

        A wait that raises or is cancelled gives back its newest publication as
        :meth:`wait_for` does. The next wait compares that frame with the one
        before it, so a change at that frame still counts as an appearance.
        """
        return await self._wait(condition, timeout, "appearance", preserve=True)


async def _join_owner[T](task: asyncio.Task[T]) -> T:
    """Delay caller cancellation until the private resource owner has finished."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _run_on_reader(
    process: session.Process,
    apply: abc.Callable[[], None],
) -> None:
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def finish(completed: session._HostCall) -> None:
        if done.done():
            return
        if completed.error is not None:
            done.set_exception(completed.error)
        else:
            done.set_result(None)

    def wake(completed: session._HostCall) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(finish, completed)

    call = process._submit_host_call(apply, on_done=wake)
    if call is None:
        return
    try:
        await done
    except asyncio.CancelledError:
        if not done.done():
            done.cancel()
        raise


class _AsyncHandle:
    def __init__(self, owner: session.Session) -> None:
        self._owner = owner

    @property
    def frame(self) -> Frame:
        """Read the latest immutable publication."""
        return self._owner.frame

    def _assertion_point(self) -> tuple[Frame, dict[int, int | None]]:
        return self._owner._assertion_point()

    @property
    def input_state(self) -> InputState:
        """Sample the modes used to encode the next input."""
        return self._owner.input_state

    @property
    def eof(self) -> bool:
        """Whether the owned channel delivered peer EOF."""
        return self._owner.eof

    def capture(self) -> session.Capture:
        """Sample the current publication and transport evidence."""
        return self._owner.capture()

    def changes_since(self, revision: Revision | None = None) -> Changes:
        """Describe renderer damage since the supplied revision."""
        return self._owner.changes_since(revision)

    def open_view(self, *, overscan: int = 0) -> View:
        """Create an independent scroll position on this session."""
        return self._owner.open_view(overscan=overscan)

    def observe(
        self, *, capacity: int = 64, max_bytes: int = 8_388_608
    ) -> AsyncObserver:
        """Start a bounded ordered subscription from the current publication.

        ``capacity`` and ``max_bytes`` bound unread publications as
        :meth:`~libvt.terminal.Terminal.observe` describes.
        """
        return AsyncObserver(
            self._owner.observe(capacity=capacity, max_bytes=max_bytes)
        )

    def record(
        self, *, max_bytes: int = 67_108_864
    ) -> contextlib.AbstractContextManager[Recording]:
        """Start a journal at the current emulator-facing byte boundary."""
        return self._owner.record(max_bytes=max_bytes)

    async def set_theme(self, theme: Theme) -> None:
        """Apply a theme in the owner's mutation order."""
        self._owner.set_theme(theme)

    async def wait_for(
        self,
        condition: Condition,
        *,
        timeout: float | None = 2,
        attach_note: bool = True,
    ) -> Frame:
        """Await a committed match and retain bounded evidence on failure."""
        evaluate = self._owner._wait_predicate(condition)
        with self._owner._waiting_observer() as subscription:
            try:
                return await AsyncObserver(subscription)._wait(
                    evaluate, timeout, "current"
                )
            except (WaitTimeout, EndOfStream) as error:
                final = self._owner._finish_wait(
                    error, condition, evaluate, attach_note
                )
                if final is not None:
                    return final
                raise

    async def _wait_state(
        self,
        ready: abc.Callable[[], bool],
        *,
        deadline: float | None = None,
        on_timeout: abc.Callable[[], Exception],
    ) -> None:
        with self._owner._cv:
            if ready():
                return
            loop = asyncio.get_running_loop()
            changed = asyncio.Event()

            def wake() -> None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(changed.set)

            self._owner._state_wakes.add(wake)
        try:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise on_timeout()
                try:
                    await asyncio.wait_for(changed.wait(), timeout=remaining)
                except TimeoutError as exc:
                    with self._owner._cv:
                        if ready():
                            return
                    raise on_timeout() from exc
                changed.clear()
                with self._owner._cv:
                    if ready():
                        return
        finally:
            with self._owner._cv:
                self._owner._state_wakes.discard(wake)

    async def wait_closed(self, *, timeout: float | None = None) -> session.Capture:
        """Wait for final capture under the backend's completion policy."""
        deadline = _deadline(timeout)
        await self._wait_state(
            self._owner._closed_ready,
            deadline=deadline,
            on_timeout=lambda: self._owner._timed_out("close", timeout),
        )
        if isinstance(self._owner, session.Process):
            remaining = (
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            try:
                return await asyncio.to_thread(
                    self._owner.wait_closed, timeout=remaining
                )
            except WaitTimeout as error:
                error._set_timeout(timeout)
                raise
        return self._owner.wait_closed(timeout=0)

    async def wait_eof(self, *, timeout: float | None = None) -> Frame:
        """Await actual peer EOF and return the final publication."""
        if (
            isinstance(self._owner, session.Process)
            and Feature.NATURAL_EOF not in self._owner.backend.features
        ):
            return self._owner.wait_eof(timeout=0)
        await self._wait_state(
            lambda: self._owner._reason != "open",
            deadline=_deadline(timeout),
            on_timeout=lambda: self._owner._timed_out("eof", timeout),
        )
        return self._owner.wait_eof(timeout=0)


class _AsyncInput:
    async def _submit(self, operation: session._Submission) -> None:
        raise NotImplementedError

    async def send(self, data: abc.Buffer) -> None:
        """Copy raw bytes into the bounded input queue."""
        await self._submit(wire_bytes(data))

    async def send_event(self, event: InputEvent) -> None:
        """Encode one logical input at its admission position."""
        await self._submit(event)

    async def send_key(self, chord: str) -> None:
        """Submit a plus-separated key chord."""
        await self.send_event(Key.parse(chord))

    async def send_text(self, text: str) -> None:
        """Submit committed Unicode text as a single input operation."""
        await self.send_event(Text(text))

    async def paste(
        self,
        text: str,
        *,
        sanitize: bool = False,
        newlines: NewlineMode = "preserve",
        allow_unbracketed_newlines: bool = False,
    ) -> None:
        """Submit a paste with the requested newline policy."""
        await self.send_event(
            Paste(text, sanitize, newlines, allow_unbracketed_newlines)
        )

    async def send_line(self, text: str, *, sanitize: bool = False) -> None:
        """Queue one single-line submission with its terminating Enter."""
        await self._submit(session._line(text, sanitize))


class AsyncProcess(_AsyncHandle, _AsyncInput):
    """An asynchronous interface to one owned native child."""

    def __init__(self, process: session.Process) -> None:
        super().__init__(process)
        self._process = process
        self._writers = asyncio.Lock()

    @property
    def pid(self) -> int:
        """Native identifier of the directly owned child."""
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        """Direct-child status once observed."""
        return self._process.returncode

    @property
    def backend(self) -> BackendInfo:
        """The native backend and its probed capabilities."""
        return self._process.backend

    @property
    def host_size(self) -> Size:
        """Last size accepted by the native terminal channel."""
        return self._process.host_size

    async def _submit(
        self, operation: session._Submission, *, deadline: float | None = None
    ) -> None:
        p = self._process
        timed_out = False
        cause: BaseException | None = None
        async with self._writers:
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
            else:

                def try_submit() -> bool:
                    p._check_write()
                    data = p._admit(operation, p._queued)
                    if data is None:
                        return False
                    if data:
                        p._enqueue(data, is_input=True)
                    return True

                try:
                    await self._wait_state(
                        try_submit,
                        deadline=deadline,
                        on_timeout=_SubmitTimeoutError,
                    )
                except _SubmitTimeoutError as exc:
                    timed_out = True
                    cause = exc.__cause__
        if timed_out:
            raise p._drain_timeout() from cause

    async def drain(self, *, timeout: float | None = None) -> None:
        """Await transport acceptance of queued input and replies."""
        p = self._process
        with p._cv:
            target = p._admitted
        await self._wait_state(
            lambda: p._drained(target),
            deadline=_deadline(timeout),
            on_timeout=lambda: p._drain_timeout(timeout),
        )

    async def set_theme(self, theme: Theme) -> None:
        """Await the native reader's ordered theme change without blocking the loop."""
        update = session.Session.set_theme
        await _run_on_reader(self._process, lambda: update(self._process, theme))

    async def resize(
        self,
        *,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
        reflow: bool | None = None,
    ) -> None:
        """Apply and publish a host-requested native size."""
        await _run_on_reader(
            self._process,
            lambda: self._process._apply_host_resize(rows, cols, cell_pixels, reflow),
        )

    async def wait_exit(self, *, timeout: float | None = None) -> int:
        """Await direct-child status independently of output EOF."""
        p = self._process
        await self._wait_state(
            lambda: p._exit_notified or p._child_error is not None,
            deadline=_deadline(timeout),
            on_timeout=lambda: p._timed_out("exit", timeout),
        )
        return p.wait_exit(timeout=0)

    async def terminate(self) -> None:
        """Request native termination of the direct child."""
        self._process.terminate()

    async def kill(self) -> None:
        """Force termination of the direct child."""
        self._process.kill()

    async def aclose(self) -> None:
        """Release the private child and channel resources."""
        await _join_owner(asyncio.create_task(asyncio.to_thread(self._process.close)))

    async def __aenter__(self) -> t.Self:
        """Enter this asynchronous process context."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Exit this asynchronous process context and close resources."""
        await self.aclose()


class _Attached(AsyncRows):
    def __init__(
        self,
        term: Terminal,
        writer: Writer | None,
        sync_timeout: float | None,
        raw_limit: int,
    ) -> None:
        super().__init__(
            term,
            session.Source("attached-stream", None, None),
            sync_timeout,
            FlightRecorder(max_bytes=raw_limit),
        )
        self.writer = writer
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.admission = asyncio.Lock()
        self.bytes = 0
        self.admitted = 0
        self.written = 0
        self.loop = asyncio.get_running_loop()
        self.write_error = None
        self._init_reads()

    def _enqueue(self, data: bytes) -> None:
        self.bytes += len(data)
        self.admitted += len(data)
        self.queue.put_nowait(data)

    def _send_replies(self) -> None:
        data = self._term.take_replies()
        if data and self.writer is not None:
            if (
                self.bytes + len(data)
                > session._MAX_PENDING_INPUT + self._term._config.limits.max_reply_bytes
            ):
                msg = "pending reply bytes exceeded"
                raise BufferError(msg)
            thread = self._term._pubs.callback_thread
            if thread is not None and thread != threading.get_ident():
                self.loop.call_soon_threadsafe(self._enqueue, data)
            else:
                self._enqueue(data)

    async def pump(self, reader: Reader) -> None:
        """Consume incoming bytes independently of pending writes."""
        self._begin_read()
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    with self._cv:
                        self._end(True, "closed" if self._closed else "eof")
                    return
                await self.consume(data)
                if self._closed or self._failure:
                    if self._reason == "open":
                        with self._cv:
                            at_eof = getattr(reader, "at_eof", None)
                            peer_eof = callable(at_eof) and at_eof() is True
                            self._end(peer_eof, "closed")
                    return
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - deliver worker failure to its owner
            with self._cv:
                self._error("read", exc)
        finally:
            self._reader_task = None

    async def flush(self) -> None:
        """Send admitted input and replies to the attached writer."""
        try:
            while True:
                data = await self.queue.get()
                try:
                    if data is None:
                        return
                    assert self.writer is not None
                    transfer = ByteWrite(data)
                    while transfer.offset < len(data):
                        transfer.offer(self.writer)
                        await self.writer.drain()
                        with self._cv:
                            self.bytes -= transfer.accepted
                            self.written += transfer.accepted
                            self._notify_state()
                        if not transfer.accepted:
                            await asyncio.sleep(0)
                finally:
                    self.queue.task_done()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - deliver worker failure to its owner
            self.write_error = exc
            with self._cv:
                self._error("write", exc)


class AsyncReadSession(_AsyncHandle):
    """A read-only emulator attached to an asynchronous byte stream."""

    def __init__(self, owner: _Attached, reader: Reader, own: bool) -> None:
        super().__init__(owner)
        self._stream = owner
        self._own = own
        self._failure_reported = False
        self._read_task = asyncio.create_task(owner.pump(reader))
        self._write_task = (
            asyncio.create_task(owner.flush()) if owner.writer is not None else None
        )
        self._close_task = asyncio.create_task(self._finish_channels())

    async def resize(
        self,
        *,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
        reflow: bool | None = None,
    ) -> None:
        """Order an externally confirmed geometry change against the stream."""
        with self._owner._cv:
            self._owner._host_update(
                "resize",
                lambda: self._owner._term.resize(
                    rows=rows, cols=cols, cell_pixels=cell_pixels, reflow=reflow
                ),
            )

    async def _finish_channels(self) -> None:
        read, write = self._read_task, self._write_task
        if write is not None:
            done, _ = await asyncio.wait(
                (read, write), return_when=asyncio.FIRST_COMPLETED
            )
            if (
                read not in done
                and not read.cancelling()
                and not self._stream._consuming
            ):
                read.cancel()
            if self._stream._eof and not self._stream._closed:
                self._stream.queue.put_nowait(None)
            elif not write.done() and not write.cancelling():
                write.cancel()
        tasks = (read, write) if write is not None else (read,)
        await asyncio.gather(*tasks, return_exceptions=True)
        while not self._stream.queue.empty():
            self._stream.queue.get_nowait()
            self._stream.queue.task_done()
        self._stream.bytes = 0
        with self._owner._cv:
            self._owner._closed = True
            if self._owner._reason == "open":
                self._owner._end(False, "closed")
            self._owner._notify_state()
        if self._own:
            assert self._stream.writer is not None
            try:
                self._stream.writer.close()
                await self._stream.writer.wait_closed()
            except Exception as exc:  # noqa: BLE001 - preserve the owning channel failure
                with self._owner._cv:
                    self._owner._error("close", exc)

    async def wait_closed(self, *, timeout: float | None = None) -> session.Capture:
        """Wait for queued writes and cleanup of any writer owned at attachment.

        :meth:`wait_eof` can return the final frame while writes are still
        draining. Cancelling this wait leaves cleanup running. A later
        wait can still report a :exc:`~libvt.errors.BackendError`, even
        after :meth:`aclose` has reported it.
        """
        timeout = _duration(timeout)
        if not self._close_task.done():
            try:
                async with asyncio.timeout(timeout):
                    await asyncio.shield(self._close_task)
            except TimeoutError as exc:
                msg = "close"
                raise WaitTimeout(
                    msg, self.frame, self.capture(), timeout=timeout
                ) from exc
        try:
            return self._owner.wait_closed(timeout=0)
        except BackendError:
            self._failure_reported = True
            raise

    async def aclose(self) -> None:
        """Finish processing bytes already read and close any owned writer.

        Closing can abandon queued writes. Concurrent callers share one
        cleanup. A cancelled caller waits for it to finish before receiving
        :exc:`asyncio.CancelledError`. This method reports an outstanding
        transport failure once.
        """
        if not self._owner._closed:
            with self._owner._cv:
                self._owner._closed = True
                self._owner._notify_state()
            if not self._stream._consuming:
                self._read_task.cancel()
            if self._write_task:
                self._write_task.cancel()
        await _join_owner(self._close_task)
        if self._owner._failure and not self._failure_reported:
            self._failure_reported = True
            raise self._owner._failure

    async def __aenter__(self) -> t.Self:
        """Enter this attached stream context."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Exit this attached stream context and close resources."""
        await self.aclose()


class AsyncWriteSession(AsyncReadSession, _AsyncInput):
    """An attached emulator with a writable, independently pumped connection."""

    async def _submit(self, operation: session._Submission) -> None:
        async with self._stream.admission:

            def try_submit() -> bool:
                if self._stream._failure:
                    raise self._stream._failure
                if self._stream._closed or self.eof:
                    msg = "stream closed"
                    raise ClosedSession(msg)
                data = self._stream._admit(operation, self._stream.bytes)
                if data is None:
                    return False
                if data:
                    self._stream._enqueue(data)
                return True

            await self._wait_state(
                try_submit,
                on_timeout=lambda: WaitTimeout("write", self.frame, self.capture()),
            )

    async def drain(self, *, timeout: float | None = None) -> None:
        """Await acceptance of previously admitted stream writes."""
        target = self._stream.admitted

        def ready() -> bool:
            if self._stream._failure:
                raise self._stream._failure
            if self._stream._closed:
                msg = "stream closed"
                raise ClosedSession(msg)
            return self._stream.written >= target

        await self._wait_state(
            ready,
            deadline=_deadline(timeout),
            on_timeout=lambda: WaitTimeout(
                "drain", self.frame, self.capture(), timeout=timeout
            ),
        )


@t.overload
def attach(
    reader: Reader,
    writer: None = None,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = None,
    config: Config = ...,
    on_event: abc.Callable[[Event], None] | None = None,
    own_transport: bool = False,
    sync_timeout: float | None = 1.0,
    raw_limit: int = 65536,
) -> contextlib.AbstractAsyncContextManager[AsyncReadSession]: ...


@t.overload
def attach(
    reader: Reader,
    writer: Writer,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = None,
    config: Config = ...,
    on_event: abc.Callable[[Event], None] | None = None,
    own_transport: bool = False,
    sync_timeout: float | None = 1.0,
    raw_limit: int = 65536,
) -> contextlib.AbstractAsyncContextManager[AsyncWriteSession]: ...


def attach(
    reader: Reader,
    writer: Writer | None = None,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = None,
    config: Config = _DEFAULT_CONFIG,
    on_event: abc.Callable[[Event], None] | None = None,
    own_transport: bool = False,
    sync_timeout: float | None = 1.0,
    raw_limit: int = 65536,
) -> contextlib.AbstractAsyncContextManager[AsyncReadSession | AsyncWriteSession]:
    """Attach an ordered emulator to a reader and optional writable connection.

    Parameters
    ----------
    reader
        Asynchronous byte source yielding terminal output chunks.
    writer
        Optional asynchronous sink for replies and submitted input.
    rows
        Initial viewport row count.
    cols
        Initial viewport column count.
    cell_pixels
        Optional cell pixel dimensions reported to geometry queries.
    config
        Terminal configuration, resource limits, and host policy.
    on_event
        Optional callback invoked for parsed terminal events.
    own_transport
        Close ``reader`` and ``writer`` when the session context exits.
    sync_timeout
        Seconds before an active synchronized hold expires automatically.
    raw_limit
        Maximum raw wire bytes kept for timeout/failure diagnostics.

    Returns
    -------
    contextlib.AbstractAsyncContextManager[AsyncReadSession | AsyncWriteSession]
        Async context manager yielding a read or read/write session.
    """
    return _attach(
        reader,
        writer,
        rows=rows,
        cols=cols,
        cell_pixels=cell_pixels,
        config=config,
        on_event=on_event,
        own_transport=own_transport,
        sync_timeout=sync_timeout,
        raw_limit=raw_limit,
    )


@contextlib.asynccontextmanager
async def _attach(
    reader: Reader,
    writer: Writer | None = None,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = None,
    config: Config = _DEFAULT_CONFIG,
    on_event: abc.Callable[[Event], None] | None = None,
    own_transport: bool = False,
    sync_timeout: float | None = 1.0,
    raw_limit: int = 65536,
) -> abc.AsyncGenerator[AsyncReadSession | AsyncWriteSession]:
    if own_transport and writer is None:
        msg = "owned transport requires a writer"
        raise ValueError(msg)
    owner = _Attached(
        Terminal(
            rows=rows,
            cols=cols,
            cell_pixels=cell_pixels,
            config=config,
            on_event=on_event,
        ),
        writer,
        sync_timeout,
        raw_limit,
    )
    handle = (AsyncWriteSession if writer is not None else AsyncReadSession)(
        owner, reader, own_transport
    )
    try:
        yield handle
    finally:
        await handle.aclose()


@contextlib.asynccontextmanager
async def _entered_process(
    context: contextlib.AbstractContextManager[session.Process],
) -> abc.AsyncGenerator[session.Process]:
    """Acquire off-loop and wait for native teardown even when the caller cancels."""
    opening = asyncio.create_task(asyncio.to_thread(context.__enter__))
    try:
        child = await asyncio.shield(opening)
    except asyncio.CancelledError:

        async def release_opening() -> None:
            await opening
            await asyncio.to_thread(context.__exit__, None, None, None)

        await _join_owner(asyncio.create_task(release_opening()))
        raise
    try:
        yield child
    finally:
        await _join_owner(
            asyncio.create_task(asyncio.to_thread(context.__exit__, None, None, None))
        )


@contextlib.asynccontextmanager
async def spawn(
    argv: session.Argv, /, **options: t.Unpack[session.SpawnOptions]
) -> abc.AsyncGenerator[AsyncProcess]:
    """Acquire a native child asynchronously and reap it at context exit.

    Parameters
    ----------
    argv
        Command and arguments for the child process.
    **options
        Session configuration options matching :func:`libvt.session.spawn`.

    Yields
    ------
    AsyncProcess
        Live async wrapper around the owned child process.
    """
    async with _entered_process(session.spawn(argv, **options)) as child:
        yield AsyncProcess(child)


async def run(
    argv: session.Argv,
    /,
    *,
    input: abc.Buffer | str | None = None,  # noqa: A002 - public keyword
    timeout: float | None = None,
    check: bool = False,
    **options: t.Unpack[session.SpawnOptions],
) -> session.Completed:
    """Run one child to output completion and release it on cancellation.

    Parameters
    ----------
    argv
        Command and arguments for the child process.
    input
        Optional bytes or text written after startup and drained.
    timeout
        Overall execution timeout in seconds.
    check
        Raise :exc:`~libvt.errors.ProcessFailed` on a non-zero exit code.
    **options
        Additional keyword options forwarded to :func:`spawn`.

    Returns
    -------
    libvt.session.Completed
        Final frame, capture snapshot, and process status.

    Raises
    ------
    libvt.errors.RunTimeout
        If ``timeout`` expires before completion.
    libvt.errors.ProcessFailed
        If ``check=True`` and the child exits non-zero.
    """
    end = _deadline(timeout)
    value = session._run_value(input)

    def remaining() -> float | None:
        return None if end is None else max(0, end - time.monotonic())

    requested = None
    child: AsyncProcess | None = None
    try:
        async with spawn(argv, **options) as child:
            if value is not None:
                # A blocking sender could occupy the executor needed by __exit__.
                requested, chunks = child._process._input_chunks(value)
                try:
                    for data in chunks:
                        await child._submit(data, deadline=end)
                        await child.drain(timeout=remaining())
                except ClosedSession:
                    if child._process._closed:
                        raise
            rc = await child.wait_exit(timeout=remaining())
            if Feature.NATURAL_EOF in child.backend.features:
                await child.wait_eof(timeout=remaining())
            await child.wait_closed(timeout=remaining())
    except WaitTimeout as exc:
        if child is None or timeout is None:
            raise
        raise child._process._run_timeout(exc, timeout) from None
    result = child._process._completed(rc, requested)
    if check:
        result.check_returncode()
    return result
