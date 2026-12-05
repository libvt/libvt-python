"""``asyncio`` stream and POSIX PTY adapters over :class:`~libvt.terminal.Terminal`."""

from __future__ import annotations

import asyncio
import collections
import collections.abc
import contextlib
import dataclasses
import errno
import math
import os
import signal
import socket
import struct
import sys
import time
import typing as t

from libvt._util import _byte_view, _parse_ascii_uint
from libvt.config import (
    DEFAULT_LIMITS,
    DEFAULT_OSC7_HOSTS,
    DEFAULT_POLICY,
    DEFAULT_PROFILE,
    Limits,
    Policy,
    Profile,
)
from libvt.exc import TerminalTimeoutError
from libvt.input import (
    InputEvent,
    KeyEvent,
    MouseEvent,
    MouseTracker,
    PasteEvent,
)
from libvt.parser import ParserEncoding
from libvt.recorder import find_flight_recorder
from libvt.terminal import FlightRecorder, Snapshot, StopOn, Terminal

type TtyMode = t.Literal["cooked", "cbreak", "raw"]

_PIDFD_SIGNAL_PROCESS_GROUP = 1 << 2
_PIDFD_WIRE = struct.Struct("i")

_PTY_TRAMPOLINE = (
    "stage = 'bootstrap'\n"
    "err_fd = -1\n"
    "try:\n"
    "    import errno, fcntl, os, signal, sys, termios\n"
    "    err_fd = int(sys.argv[1])\n"
    "    os.set_inheritable(err_fd, False)\n"
    "    stage = 'ctty'\n"
    "    if hasattr(termios, 'TIOCSCTTY'):\n"
    "        fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "    stage = 'signal'\n"
    "    signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
    "    if hasattr(signal, 'SIGXFSZ'):\n"
    "        signal.signal(signal.SIGXFSZ, signal.SIG_DFL)\n"
    "    if sys.platform == 'linux':\n"
    "        stage = 'group'\n"
    "        import socket, struct\n"
    "        pidfd = None\n"
    "        try:\n"
    "            pidfd = os.pidfd_open(os.getpid())\n"
    "            signal.pidfd_send_signal("
    f"pidfd, 0, None, {_PIDFD_SIGNAL_PROCESS_GROUP})\n"
    "        except (AttributeError, OSError):\n"
    "            pass\n"
    "        else:\n"
    "            with socket.socket(fileno=os.dup(err_fd)) as channel:\n"
    "                rights = (socket.SOL_SOCKET, socket.SCM_RIGHTS,\n"
    "                          struct.pack('i', pidfd))\n"
    "                channel.sendmsg([b'\\x02'], [rights])\n"
    "                if channel.recv(1) != b'\\x00':\n"
    "                    raise OSError(errno.EPIPE, 'PTY launch channel closed')\n"
    "        finally:\n"
    "            if pidfd is not None:\n"
    "                os.close(pidfd)\n"
    "    stage = 'exec'\n"
    "    os.write(err_fd, b'\\x00')\n"
    "    os.execvp(sys.argv[2], sys.argv[2:])\n"
    "except BaseException as exc:\n"
    "    try:\n"
    "        import errno as _e, os as _os\n"
    "        if err_fd >= 0:\n"
    "            code = getattr(exc, 'errno', None)\n"
    "            if not isinstance(code, int):\n"
    "                code = _e.ENOEXEC\n"
    "            msg = (getattr(exc, 'strerror', None) or str(exc))[:360]\n"
    "            pkt = b'\\x01' + f'{stage}:{code}:{msg}'.encode('utf-8', 'replace')\n"
    "            _os.write(err_fd, pkt[:500])\n"
    "    except BaseException:\n"
    "        pass\n"
    "    import os as _os2\n"
    "    _os2._exit(127)\n"
)


def _raise_exec_error(err_payload: bytes, cmd: str, default_errno: int) -> t.NoReturn:
    if not err_payload:
        msg = f"PTY launcher exited before pre-exec handoff while starting {cmd!r}"
        raise RuntimeError(msg)
    idx = err_payload.find(b"\x01")
    body = err_payload[idx + 1 :] if idx != -1 else err_payload
    parts = body.decode("utf-8", "replace").split(":", 2)
    if len(parts) == 3:
        stage, code_s, err_msg = parts
    else:
        stage, code_s, err_msg = "exec", "", body.decode("utf-8", "replace")
    parsed_err = _parse_ascii_uint(code_s, max_val=65_535)
    err_no = default_errno if parsed_err is None else parsed_err
    target = cmd if stage == "exec" else f"open_pty({stage})"
    raise OSError(err_no, err_msg or os.strerror(err_no), target)


class _PtyGroup:
    """Own the Linux launcher identity used for process-group signals."""

    def __init__(self) -> None:
        self.pidfd: int | None = None

    def send(self, process: asyncio.subprocess.Process, signum: int) -> bool:
        try:
            if sys.platform == "linux" and self.pidfd is not None:
                signal.pidfd_send_signal(
                    self.pidfd, signum, None, _PIDFD_SIGNAL_PROCESS_GROUP
                )
            elif sys.platform != "win32" and process.returncode is None:
                os.killpg(process.pid, signum)
            else:
                return False
        except (ProcessLookupError, PermissionError):
            return False
        return True

    def close(self) -> None:
        fd, self.pidfd = self.pidfd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


async def _read_pty_handoff(
    loop: asyncio.AbstractEventLoop,
    channel: socket.socket,
    group: _PtyGroup,
) -> bytes:
    """Receive the launcher identity and collect its exec status through EOF."""
    chunks: list[bytes] = []
    done = loop.create_future()

    def _on_ready() -> None:
        if done.done():
            return
        while True:
            try:
                if sys.platform == "linux":
                    data, ancillary, _, _ = channel.recvmsg(
                        4_096,
                        socket.CMSG_SPACE(_PIDFD_WIRE.size),
                        socket.MSG_CMSG_CLOEXEC,
                    )
                else:
                    data, ancillary = channel.recv(4_096), []
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                loop.remove_reader(channel)
                if not done.done():
                    done.set_exception(exc)
                return
            if sys.platform == "linux" and (ancillary or data == b"\x02"):
                fds = [
                    fd
                    for level, kind, raw in ancillary
                    if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS
                    for (fd,) in _PIDFD_WIRE.iter_unpack(raw)
                ]
                if data != b"\x02" or group.pidfd is not None or len(fds) != 1:
                    for fd in fds:
                        os.close(fd)
                    done.set_exception(OSError(errno.EIO, "invalid PTY group handoff"))
                    loop.remove_reader(channel)
                    return
                group.pidfd = fds[0]
                try:
                    channel.sendall(b"\x00")
                except OSError as exc:
                    done.set_exception(exc)
                    loop.remove_reader(channel)
                    return
                continue
            if not data:
                loop.remove_reader(channel)
                if not done.done():
                    done.set_result(b"".join(chunks))
                return
            chunks.append(data)

    loop.add_reader(channel, _on_ready)
    try:
        return await done
    finally:
        with contextlib.suppress(Exception):
            loop.remove_reader(channel)


def _make_timeout_error(
    terminal: Terminal,
    snap: Snapshot,
    header: str,
    *,
    eof: bool,
    attach_note: bool = True,
) -> TerminalTimeoutError:
    from libvt.testing import format_flight_recorder, format_screen_box

    rec = find_flight_recorder(terminal.recorder)
    recent = rec.tail(256) if rec is not None else b""
    box = format_screen_box(snap, rows=min(snap.rows, 12), cols=min(snap.cols, 80))
    diag = format_flight_recorder(terminal)
    return TerminalTimeoutError(
        header,
        parser_state=terminal.parser_state,
        screen_text=snap.text,
        recent_bytes=recent,
        eof=eof,
        diagnostics=f"{box}\n{diag}",
        attach_note=attach_note,
    )


class ReplyWriter(t.Protocol):
    """Structural writer protocol satisfied by :class:`asyncio.StreamWriter`."""

    def write(self, data: bytes, /) -> object:
        """Buffer outbound *data* bytes."""

    async def drain(self) -> None:
        """Flush buffered outbound bytes."""

    def close(self) -> object:
        """Initiate writer close."""

    async def wait_closed(self) -> None:
        """Wait until writer close completes."""


@t.runtime_checkable
class AsyncSession(t.Protocol):
    """Bidirectional interactive terminal session shared by streams and PTYs.

    Satisfied by both :class:`AsyncTerminalStream` (cross-platform pipes,
    sockets, and SSH channels) and :class:`PtySession` (POSIX pseudo-terminals).

    Examples
    --------
    >>> import asyncio
    >>> from libvt.aio import AsyncSession, AsyncTerminalStream
    >>> async def _check() -> bool:
    ...     return isinstance(AsyncTerminalStream(asyncio.StreamReader()), AsyncSession)
    >>> asyncio.run(_check())
    True
    """

    @property
    def terminal(self) -> Terminal:
        """Return attached :class:`~libvt.terminal.Terminal`."""

    @property
    def eof(self) -> bool:
        """Return ``True`` once inbound terminal output reaches end-of-stream."""

    def send(self, data: collections.abc.Buffer | str, /) -> None:
        """Enqueue raw *data* bytes (or UTF-8 string) for outbound delivery."""

    def send_event(self, event: InputEvent, /) -> None:
        """Encode *event* against active modes and enqueue outbound bytes."""

    def send_key(self, chord: str, /) -> None:
        """Parse *chord* (e.g. ``"ctrl+c"``) and enqueue outbound bytes."""

    def paste(self, text: str, /, *, sanitize: bool = False) -> None:
        """Encode *text* as an atomic :class:`~libvt.input.PasteEvent` frame."""

    async def drain(self) -> None:
        """Pause while outbound buffered bytes exceed ``write_high_water``."""

    async def wait_for(
        self,
        predicate: collections.abc.Callable[[Snapshot], bool] | str,
        *,
        timeout: float = 2.0,
        attach_note: bool = True,
    ) -> Snapshot:
        r"""Wait until *predicate* matches a committed ``Snapshot``.

        ``str`` predicates match against ``snapshot.unwrapped_text``. Pass a
        callable using ``snapshot.text`` to test physical rows.
        """

    async def aclose(self) -> object:
        """Close the session and expire any active ``?2026`` hold."""


_PEER_EOF_ERRNOS = (
    errno.EIO,
    errno.EPIPE,
    errno.ENXIO,
    errno.ECONNRESET,
    errno.ECONNABORTED,
)
_COALESCE_SLAB = 16_384


def _write_aborted() -> OSError:
    message = "terminal session closed before queued writes drained"
    return OSError(errno.ECANCELED, message)


def _snapshot_matches(
    snapshot: Snapshot, predicate: collections.abc.Callable[[Snapshot], bool] | str
) -> bool:
    if isinstance(predicate, str):
        return predicate in snapshot.unwrapped_text
    return predicate(snapshot)


def _validate_nonneg_seconds(value: float, name: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        msg = f"{name} must be a finite non-negative number, got {value!r}"
        raise ValueError(msg)


def _validate_pty_dims(rows: int, cols: int) -> None:
    if (
        isinstance(rows, bool)
        or isinstance(cols, bool)
        or not isinstance(rows, int)
        or not isinstance(cols, int)
        or not (1 <= rows <= 65_535)
        or not (1 <= cols <= 65_535)
    ):
        msg = f"rows and cols must be integers in 1..65535, got ({rows!r}, {cols!r})"
        raise ValueError(msg)


def _pack_winsize(rows: int, cols: int, profile: Profile) -> bytes:
    xpixel = min(65_535, max(0, cols * profile.screen.cell_width_px))
    ypixel = min(65_535, max(0, rows * profile.screen.cell_height_px))
    return struct.pack("HHHH", rows, cols, xpixel, ypixel)


def _resolve_write_limits(
    write_high_water: int | None,
    max_write_buffer: int,
) -> tuple[int, int]:
    """Validate and resolve ``(write_high_water, max_write_buffer)`` byte caps.

    Parameters
    ----------
    write_high_water : int | None
        Optional outbound high-water mark in bytes; ``None`` selects
        ``min(65_536, max_write_buffer)``.
    max_write_buffer : int
        Hard cap in bytes above which outbound writes raise :exc:`BufferError`.

    Returns
    -------
    tuple[int, int]
        Validated ``(effective_high_water, max_write_buffer)`` pair.

    Raises
    ------
    ValueError
        If either bound is ``bool``, negative, or ``max_write_buffer`` is less
        than ``write_high_water`` or ``1``.

    Examples
    --------
    >>> from libvt.aio import _resolve_write_limits
    >>> _resolve_write_limits(None, 4096)
    (4096, 4096)
    >>> _resolve_write_limits(1024, 8192)
    (1024, 8192)
    """
    if (
        isinstance(max_write_buffer, bool)
        or not isinstance(max_write_buffer, int)
        or max_write_buffer < 1
    ):
        msg = f"max_write_buffer must be an int >= 1, got {max_write_buffer!r}"
        raise ValueError(msg)
    if write_high_water is None:
        eff_hw = min(65_536, max_write_buffer)
    else:
        if (
            isinstance(write_high_water, bool)
            or not isinstance(write_high_water, int)
            or write_high_water < 0
        ):
            msg = f"write_high_water must be >= 0, got {write_high_water!r}"
            raise ValueError(msg)
        if max_write_buffer < write_high_water:
            msg = (
                "max_write_buffer must be >= write_high_water, "
                f"got {max_write_buffer!r} < {write_high_water!r}"
            )
            raise ValueError(msg)
        eff_hw = write_high_water
    return eff_hw, max_write_buffer


async def _join_close_task[T](task: asyncio.Task[T]) -> T:
    """Join the cleanup task even when its caller is cancelled."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError as error:
            cancelled = error
    if cancelled is not None:
        raise cancelled from task.exception()
    return task.result()


@dataclasses.dataclass(eq=False, slots=True)
class _FrameWait:
    """Hold one published batch for an observer."""

    predicate: collections.abc.Callable[[Snapshot], bool]
    frames: tuple[Snapshot, ...] = ()


_FRAMES_PER_BATCH = 32


class _FrameWaits:
    """Publish one shared batch, then let its observers consume it."""

    def __init__(self, changed: asyncio.Event) -> None:
        self._active: set[_FrameWait] = set()
        self._changed = changed
        self.drained = asyncio.Event()
        self.drained.set()

    @contextlib.contextmanager
    def watch(
        self, predicate: collections.abc.Callable[[Snapshot], bool]
    ) -> collections.abc.Generator[_FrameWait, None, None]:
        waiter = _FrameWait(predicate)
        self._active.add(waiter)
        try:
            yield waiter
        finally:
            self._active.remove(waiter)
            self._release_batch()

    def _release_batch(self) -> None:
        if not any(waiter.frames for waiter in self._active):
            self.drained.set()

    def match(self, waiter: _FrameWait, current: Snapshot) -> Snapshot | None:
        frames, waiter.frames = waiter.frames, ()
        self._release_batch()
        for frame in frames:
            if waiter.predicate(frame):
                return frame
        if frames and frames[-1] is current:
            return None
        return current if waiter.predicate(current) else None

    def feed(self, terminal: Terminal, data: bytes, offset: int = 0) -> int:
        """Feed until the chunk ends or one frame batch is ready."""
        assert self.drained.is_set()
        if not self._active:
            terminal.feed(data if offset == 0 else memoryview(data)[offset:])
            return len(data)
        frames: list[Snapshot] = []
        while offset < len(data) and len(frames) < _FRAMES_PER_BATCH:
            before = terminal.committed_generation
            offset = terminal.feed_until(
                data, offset=offset, stop=StopOn.SYNC_START | StopOn.SYNC_END
            ).offset
            if terminal.committed_generation != before:
                frames.append(terminal.committed)
        if frames:
            batch = tuple(frames)
            self.drained.clear()
            for waiter in self._active:
                waiter.frames = batch
            self._changed.set()
        return offset


class AsyncTerminalStream:
    """Bidirectional ``asyncio`` stream adapter over :class:`~libvt.terminal.Terminal`.

    Coalesces frame wakeups across DEC mode ``?2026`` synchronized-output
    batches (bounded by *sync_timeout* using generation-safe expiry), expires
    any active ``?2026`` hold on ``EOF`` and :meth:`aclose`, and queues outbound
    :meth:`send`, :meth:`send_event`, :meth:`send_key`, :meth:`paste`, and
    automatic query replies onto a non-blocking single-FIFO writer queue so
    inbound reads never block on outbound backpressure.
    """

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
        self.terminal = (
            terminal
            if terminal is not None
            else Terminal(rows=rows, cols=cols, recorder=FlightRecorder())
        )
        self.chunk_size = chunk_size
        self.sync_timeout = sync_timeout
        self.write_high_water = eff_hw
        self.max_write_buffer = eff_max
        self._mouse_tracker = MouseTracker()
        self._frame_event = asyncio.Event()
        self._frame_waits = _FrameWaits(self._frame_event)
        self._read_pending: tuple[bytes, int] | None = None
        self._eof_pending = False
        self._drain_event = asyncio.Event()
        self._drain_event.set()
        self._write_wakeup = asyncio.Event()
        self._write_queue: collections.deque[bytes | None] = collections.deque()
        self._write_buffered_bytes: int = 0
        self._writer_draining = False
        self._write_eof_queued = False
        self._write_error: OSError | None = None
        self._eof = False
        self._closed = False
        self._sync_started_at: float | None = None
        self._sync_gen_tracked: int | None = None
        self._sync_timer_handle: asyncio.TimerHandle | None = None
        self._sync_timer_gen: int | None = None
        self._last_committed_gen: int = self.terminal.committed_generation
        self._task: asyncio.Task[None] | None = None
        self._read_task: asyncio.Task[bool] | None = None
        self._read_waiters = 0
        self._writer_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._attach_reply_writer(flush_pending=False)

    def _attach_reply_writer(self, *, flush_pending: bool = True) -> None:
        if self.writer is None:
            return
        owner = self.terminal._on_reply_queued
        if owner is None:
            self.terminal._on_reply_queued = self._flush_terminal_replies
        if flush_pending and (owner is None or owner == self._flush_terminal_replies):
            self._flush_terminal_replies()

    def _flush_terminal_replies(self) -> None:
        r"""Flush out-of-band :meth:`~libvt.terminal.Terminal.enqueue_reply` bytes.

        References
        ----------
        - `xterm Control Sequences — Manipulate Selection Data (OSC 52)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> async def _demo() -> bytes:
        ...     buf = bytearray()
        ...     class _W:
        ...         def write(self, data: bytes, /) -> None: buf.extend(data)
        ...         async def drain(self) -> None: pass
        ...         def close(self) -> None: pass
        ...         async def wait_closed(self) -> None: pass
        ...     stream = AsyncTerminalStream(asyncio.StreamReader(), _W())
        ...     stream.terminal.enqueue_reply(b"\x1b]52;c;aGk=\x07")
        ...     await stream.aclose()
        ...     return bytes(buf)
        >>> asyncio.run(_demo())
        b'\x1b]52;c;aGk=\x07'
        """
        if self._closed or self.writer is None:
            return
        replies = self.terminal.drain_replies()
        if replies:
            self._enqueue_stream_write(replies, is_reply=True)

    @property
    def eof(self) -> bool:
        """Return ``True`` once ``reader`` reaches end-of-stream."""
        return self._eof

    @property
    def write_buffer_size(self) -> int:
        """Return number of outbound bytes currently buffered for ``writer``.

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> async def _check() -> int:
        ...     return AsyncTerminalStream(asyncio.StreamReader()).write_buffer_size
        >>> asyncio.run(_check())
        0
        """
        return self._write_buffered_bytes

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
        payload = bytes(data)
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

    def send(self, data: collections.abc.Buffer | str, /) -> None:
        r"""Enqueue raw *data* bytes (or UTF-8 string) onto the stream write queue.

        Parameters
        ----------
        data : collections.abc.Buffer | str
            Raw outbound bytes or text encoded as UTF-8.

        Raises
        ------
        RuntimeError
            If no ``writer`` was attached to this stream.
        OSError
            If the stream writer has been closed or half-closed via
            :meth:`write_eof`.
        BufferError
            If buffered outbound bytes exceed :attr:`max_write_buffer`.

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
        ...         pass
        ...     def close(self) -> None:
        ...         pass
        ...     async def wait_closed(self) -> None:
        ...         pass
        >>> async def _demo() -> bytes:
        ...     w = _MemWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as stream:
        ...         stream.send("ls\n")
        ...     return bytes(w.buf)
        >>> asyncio.run(_demo())
        b'ls\n'
        """
        if isinstance(data, str):
            self._enqueue_stream_write(data.encode("utf-8"))
        else:
            self._enqueue_stream_write(data)

    def send_event(self, event: InputEvent, /) -> None:
        r"""Encode *event* (filtering ``?1002`` drags) and enqueue outbound bytes.

        Parameters
        ----------
        event : InputEvent
            Keyboard, mouse, focus, or paste event to encode against
            ``self.terminal.modes``.

        References
        ----------
        - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L385-L393>`__

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream
        >>> from libvt.input import KeyEvent
        >>> class _MemWriter:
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
        >>> async def _demo() -> bytes:
        ...     w = _MemWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as stream:
        ...         stream.send_event(KeyEvent("up"))
        ...     return bytes(w.buf)
        >>> asyncio.run(_demo())
        b'\x1b[A'
        """
        if isinstance(event, MouseEvent):
            filtered = self._mouse_tracker.filter_event(
                event,
                modes=self.terminal.modes,
            )
            if filtered is None:
                return
            event = filtered
        encoded = self.terminal.encode(event)
        if encoded:
            self._enqueue_stream_write(encoded)

    def send_key(self, chord: str, /) -> None:
        r"""Parse *chord* (e.g. ``"ctrl+c"``, ``"enter"``) and enqueue outbound.

        Parameters
        ----------
        chord : str
            Human-readable key chord parsed via :meth:`~libvt.input.KeyEvent.parse`.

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
        ...         pass
        ...     def close(self) -> None:
        ...         pass
        ...     async def wait_closed(self) -> None:
        ...         pass
        >>> async def _demo() -> bytes:
        ...     w = _MemWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as stream:
        ...         stream.send_key("ctrl+c")
        ...     return bytes(w.buf)
        >>> asyncio.run(_demo())
        b'\x03'
        """
        self.send_event(KeyEvent.parse(chord))

    def paste(self, text: str, /, *, sanitize: bool = False) -> None:
        r"""Encode *text* as an atomic :class:`~libvt.input.PasteEvent` frame.

        Wraps *text* in ``ESC [ 200 ~ ... ESC [ 201 ~`` when DEC mode ``?2004``
        is enabled on ``self.terminal`` and enqueues the entire bracketed frame
        as a single FIFO item so concurrent replies never interleave inside it.

        Parameters
        ----------
        text : str
            Clipboard text to paste.
        sanitize : bool
            When ``False`` (default), raise :exc:`~libvt.exc.UnsafePasteError`
            on control/escape injection bytes; when ``True``, strip them.

        Raises
        ------
        UnsafePasteError
            If *sanitize* is ``False`` and *text* contains disallowed controls.

        References
        ----------
        - `xterm Control Sequences — Bracketed Paste Mode (?2004)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
        - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L401>`__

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
        ...         pass
        ...     def close(self) -> None:
        ...         pass
        ...     async def wait_closed(self) -> None:
        ...         pass
        >>> async def _demo() -> bytes:
        ...     w = _MemWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as stream:
        ...         stream.terminal.feed(b"\x1b[?2004h")
        ...         stream.paste("line1\nline2")
        ...     return bytes(w.buf)
        >>> asyncio.run(_demo())
        b'\x1b[200~line1\nline2\x1b[201~'
        """
        self.send_event(PasteEvent(text=text, sanitize=sanitize))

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

    def _cancel_sync_timer(self) -> None:
        if self._sync_timer_handle is not None:
            self._sync_timer_handle.cancel()
            self._sync_timer_handle = None
        self._sync_timer_gen = None

    def _on_sync_timeout(self) -> None:
        self._sync_timer_handle = None
        self._sync_timer_gen = None
        self._update_sync_timer(time.monotonic())

    def _mark_eof(self) -> None:
        self._eof = True
        self._eof_pending = False
        self._cancel_sync_timer()
        self.terminal.expire_synchronized_output()
        self._sync_started_at = None
        self._sync_gen_tracked = None
        self._last_committed_gen = self.terminal.committed_generation
        self._frame_event.set()

    def _update_sync_timer(self, now: float) -> None:
        if self.terminal.synchronized:
            cur_gen = self.terminal.sync_generation
            if self._sync_gen_tracked != cur_gen or self._sync_started_at is None:
                self._sync_gen_tracked = cur_gen
                self._sync_started_at = now
            if (
                now - self._sync_started_at >= self.sync_timeout
                and self.terminal.expire_synchronized_output(cur_gen)
            ):
                self._cancel_sync_timer()
                self._sync_started_at = None
                self._sync_gen_tracked = None
            elif (
                self._task is not None
                and not self._task.done()
                and self._sync_timer_gen != cur_gen
            ):
                self._cancel_sync_timer()
                delay = max(0.0, self._sync_started_at + self.sync_timeout - now)
                with contextlib.suppress(RuntimeError):
                    loop = asyncio.get_running_loop()
                    self._sync_timer_gen = cur_gen
                    self._sync_timer_handle = loop.call_later(
                        delay,
                        self._on_sync_timeout,
                    )
        else:
            self._cancel_sync_timer()
            self._sync_started_at = None
            self._sync_gen_tracked = None
        cur_committed = self.terminal.committed_generation
        if cur_committed != self._last_committed_gen:
            self._last_committed_gen = cur_committed
            self._frame_event.set()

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
            if self.terminal._on_reply_queued == self._flush_terminal_replies:
                self.terminal._on_reply_queued = None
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
                self._cancel_sync_timer()
                self.terminal.expire_synchronized_output()
                self._sync_started_at = None
                self._sync_gen_tracked = None
                self._last_committed_gen = self.terminal.committed_generation
                self._frame_event.set()

    def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
        """Return ``(committed_snapshot, empty_unexposed)`` for :mod:`libvt.testing`."""
        return self.terminal.committed, frozenset()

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

    async def wait_for(
        self,
        predicate: collections.abc.Callable[[Snapshot], bool] | str,
        *,
        timeout: float = 2.0,
        attach_note: bool = True,
    ) -> Snapshot:
        r"""Wait until *predicate* matches :class:`~libvt.terminal.Snapshot`.

        Parameters
        ----------
        predicate : collections.abc.Callable[[Snapshot], bool] | str
            Callable evaluated in the waiting task at read and synchronized
            frame boundaries, or a substring matched against
            :attr:`~libvt.terminal.Snapshot.unwrapped_text` across soft-wrapped
            rows. Hard linebreaks remain ``"\n"``. Use a callable with
            :attr:`~libvt.terminal.Snapshot.text` to match physical rows.
        timeout : float
            Maximum wait duration in seconds before raising
            :exc:`~libvt.exc.TerminalTimeoutError`.
        attach_note : bool
            When ``True`` (default), attach multi-line screen and flight
            recorder diagnostics via PEP 678 ``__notes__``.

        Returns
        -------
        Snapshot
            First matching :class:`~libvt.terminal.Snapshot`.

        Raises
        ------
        TerminalTimeoutError
            If the stream reaches EOF/close before matching or *timeout*
            expires.
        """
        _validate_nonneg_seconds(timeout, "timeout")
        check = (
            (lambda snap: _snapshot_matches(snap, predicate))
            if isinstance(predicate, str)
            else predicate
        )
        with self._frame_waits.watch(check) as waiter:
            deadline = time.monotonic() + timeout
            while True:
                if self._task is not None and self._task.done():
                    if self._task.cancelled():
                        self._task = None
                    else:
                        task_exc = self._task.exception()
                        if task_exc is not None:
                            raise task_exc
                now = time.monotonic()
                if self.terminal.synchronized:
                    self._update_sync_timer(now)
                ended = self._eof or (
                    self._closed
                    and self._read_pending is None
                    and not self._eof_pending
                )
                snap = self.terminal.snapshot() if ended else self.terminal.committed
                match = self._frame_waits.match(waiter, snap)
                if match is not None:
                    if self._task is None:
                        self._mark_eof_if_drained()
                    return match
                if ended:
                    reason = (
                        "stream reached EOF before predicate matched"
                        if self._eof
                        else "stream closed before predicate matched"
                    )
                    raise _make_timeout_error(
                        self.terminal,
                        snap,
                        reason,
                        eof=self._eof,
                        attach_note=attach_note,
                    )
                remaining = deadline - now
                if remaining <= 0:
                    live = self.terminal.snapshot()
                    raise _make_timeout_error(
                        self.terminal,
                        live,
                        f"timed out after {timeout:.2f}s waiting for terminal state",
                        eof=False,
                        attach_note=attach_note,
                    )
                self._frame_event.clear()
                if self.terminal.synchronized:
                    sync_rem = (
                        self.sync_timeout
                        if self._sync_started_at is None
                        else max(0.0, self._sync_started_at + self.sync_timeout - now)
                    )
                    wait_slice = min(remaining, sync_rem)
                else:
                    wait_slice = remaining
                if self._task is None and not self._closed:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._pump_batch(), timeout=wait_slice)
                    if self.terminal.synchronized:
                        self._update_sync_timer(time.monotonic())
                else:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._frame_event.wait(),
                            timeout=wait_slice,
                        )
                    if self.terminal.synchronized:
                        self._update_sync_timer(time.monotonic())


class PtySession:
    """Async POSIX PTY subprocess session over :class:`~libvt.terminal.Terminal`.

    Outbound bytes from :meth:`send`, :meth:`send_event`, :meth:`send_key`,
    :meth:`paste`, and synchronous terminal query auto-replies share a single
    bounded FIFO queue drained via ``loop.add_writer``, paired with
    :meth:`drain` for high-water backpressure.

    Attributes
    ----------
    process : asyncio.subprocess.Process
        Managed child process attached to the slave PTY.
    terminal : Terminal
        Live :class:`~libvt.terminal.Terminal` fed from ``master_fd``.
    sync_timeout : float
        Watchdog timeout in seconds before expiring stalled ``?2026`` frames.
    write_high_water : int
        High-water mark in bytes above which :meth:`drain` suspends.
    max_write_buffer : int
        Hard cap in bytes above which :meth:`send` raises :exc:`BufferError`.
    """

    process: asyncio.subprocess.Process
    terminal: Terminal
    sync_timeout: float
    write_high_water: int
    max_write_buffer: int

    def __init__(
        self,
        *,
        master_fd: int,
        process: asyncio.subprocess.Process,
        terminal: Terminal,
        sync_timeout: float = 1.0,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
    ) -> None:
        """Initialize a :class:`PtySession` around an open non-blocking *master_fd*.

        Parameters
        ----------
        master_fd : int
            Non-blocking master pseudo-terminal file descriptor.
        process : asyncio.subprocess.Process
            Spawned child process bound to the slave PTY.
        terminal : Terminal
            Target :class:`~libvt.terminal.Terminal` instance.
        sync_timeout : float
            Watchdog timeout in seconds before expiring stalled ``?2026`` holds.
        write_high_water : int | None
            Outbound high-water mark in bytes (defaults to
            ``min(65_536, max_write_buffer)``).
        max_write_buffer : int
            Maximum queued outbound bytes before raising :exc:`BufferError`.
        """
        _validate_nonneg_seconds(sync_timeout, "sync_timeout")
        eff_hw, eff_max = _resolve_write_limits(write_high_water, max_write_buffer)
        self._master_fd = master_fd
        self.process = process
        self.terminal = terminal
        self.sync_timeout = sync_timeout
        self.write_high_water = eff_hw
        self.max_write_buffer = eff_max
        self._mouse_tracker = MouseTracker()
        self._frame_event = asyncio.Event()
        self._frame_waits = _FrameWaits(self._frame_event)
        self._read_followup: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[int] | None = None
        self._draining_master = False
        self._drain_event = asyncio.Event()
        self._drain_event.set()
        self._eof = False
        self._closed = False
        self._fd_closed = False
        self._closed_before_eof = False
        self._group = _PtyGroup()
        self._reader_registered = False
        self._writer_registered = False
        self._write_closed = False
        self._write_error: OSError | None = None
        self._async_write_error: OSError | None = None
        self._read_error: OSError | None = None
        self._write_queue: collections.deque[bytearray] = collections.deque()
        self._write_head_offset: int = 0
        self._write_buffered_bytes: int = 0
        self._sync_started_at: float | None = None
        self._sync_gen_tracked: int | None = None
        self._sync_timer_handle: asyncio.TimerHandle | None = None
        self._sync_timer_gen: int | None = None
        self._last_committed_gen: int = self.terminal.committed_generation
        self._loop: asyncio.AbstractEventLoop | None = None
        if self.terminal._on_reply_queued is None:
            self.terminal._on_reply_queued = self._flush_terminal_replies

    def _flush_terminal_replies(self) -> None:
        """Enqueue out-of-band terminal replies onto the PTY write FIFO.

        References
        ----------
        - `xterm Control Sequences — Manipulate Selection Data (OSC 52)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__

        Examples
        --------
        >>> hasattr(PtySession, "_flush_terminal_replies")
        True
        """
        if self._closed or self._fd_closed:
            return
        replies = self.terminal.drain_replies()
        if replies:
            self._enqueue_write(replies, is_reply=True)

    @property
    def eof(self) -> bool:
        """Return ``True`` once the PTY master reaches EOF."""
        return self._eof

    @property
    def closed_before_eof(self) -> bool:
        """Return whether close began before the PTY master reported EOF."""
        return self._closed_before_eof

    @property
    def write_buffer_size(self) -> int:
        """Return number of outbound bytes currently buffered for ``master_fd``."""
        return self._write_buffered_bytes

    def _cancel_sync_timer(self) -> None:
        if self._sync_timer_handle is not None:
            self._sync_timer_handle.cancel()
            self._sync_timer_handle = None
        self._sync_timer_gen = None

    def _on_sync_timeout(self) -> None:
        self._sync_timer_handle = None
        self._sync_timer_gen = None
        self._sync_frame_wakeup(time.monotonic())

    def _remove_reader(self) -> None:
        if self._loop is not None and self._reader_registered:
            self._reader_registered = False
            with contextlib.suppress(Exception):
                self._loop.remove_reader(self._master_fd)

    def _remove_writer(self) -> None:
        if self._loop is not None and self._writer_registered:
            self._writer_registered = False
            with contextlib.suppress(Exception):
                self._loop.remove_writer(self._master_fd)

    def _ensure_writer(self) -> None:
        if (
            self._writer_registered
            or self._closed
            or self._fd_closed
            or self._write_closed
        ):
            return
        loop = self._loop
        if loop is None:
            loop = asyncio.get_running_loop()
            self._loop = loop
        loop.add_writer(self._master_fd, self._on_writable)
        self._writer_registered = True

    def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
        """Return ``(committed_snapshot, empty_unexposed)`` for :mod:`libvt.testing`."""
        return self.terminal.committed, frozenset()

    def _mark_eof(self) -> None:
        self._eof = True
        self._cancel_sync_timer()
        self._remove_reader()
        self.terminal.expire_synchronized_output()
        self._sync_started_at = None
        self._sync_gen_tracked = None
        self._last_committed_gen = self.terminal.committed_generation
        self._frame_event.set()

    def _sync_frame_wakeup(self, now: float) -> None:
        if self.terminal.synchronized:
            cur_gen = self.terminal.sync_generation
            if self._sync_gen_tracked != cur_gen or self._sync_started_at is None:
                self._sync_gen_tracked = cur_gen
                self._sync_started_at = now
            if (
                now - self._sync_started_at >= self.sync_timeout
                and self.terminal.expire_synchronized_output(cur_gen)
            ):
                self._cancel_sync_timer()
                self._sync_started_at = None
                self._sync_gen_tracked = None
            elif (
                self._loop is not None
                and not self._closed
                and not self._eof
                and self._sync_timer_gen != cur_gen
            ):
                self._cancel_sync_timer()
                delay = max(0.0, self._sync_started_at + self.sync_timeout - now)
                with contextlib.suppress(RuntimeError):
                    self._sync_timer_gen = cur_gen
                    self._sync_timer_handle = self._loop.call_later(
                        delay,
                        self._on_sync_timeout,
                    )
        else:
            self._cancel_sync_timer()
            self._sync_started_at = None
            self._sync_gen_tracked = None
        cur_committed = self.terminal.committed_generation
        if cur_committed != self._last_committed_gen:
            self._last_committed_gen = cur_committed
            self._frame_event.set()

    def _append_queued_bytes(self, mv: memoryview) -> None:
        if (
            self._write_queue
            and (len(self._write_queue) > 1 or self._write_head_offset == 0)
            and len(self._write_queue[-1]) + len(mv) <= _COALESCE_SLAB
        ):
            self._write_queue[-1].extend(mv)
        else:
            self._write_queue.append(bytearray(mv))
        self._write_buffered_bytes += len(mv)

    def _enqueue_write(
        self,
        data: collections.abc.Buffer,
        *,
        is_reply: bool = False,
    ) -> None:
        with _byte_view(data) as mv:
            n_total = len(mv)
            if n_total == 0:
                return
            if self._closed or self._fd_closed:
                if is_reply:
                    return
                raise OSError(errno.EBADF, "PTY session is closed")
            if self._write_closed:
                if is_reply:
                    return
                if self._write_error is not None:
                    raise self._write_error
                raise OSError(errno.EBADF, "PTY session is closing")
            if self._write_buffered_bytes + n_total > self.max_write_buffer:
                if is_reply:
                    return
                msg = (
                    f"PTY write buffer exceeded {self.max_write_buffer} bytes; "
                    "await session.drain()"
                )
                raise BufferError(msg)

            if not self._write_queue:
                pos = 0
                while pos < n_total:
                    try:
                        with mv[pos:] as tail:
                            n = os.write(self._master_fd, tail)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError as exc:
                        self._write_closed = True
                        self._write_error = exc
                        if is_reply:
                            self._async_write_error = exc
                            return
                        raise
                    if n <= 0:
                        break
                    pos += n
                if pos >= n_total:
                    return
                with mv[pos:] as rem:
                    self._write_queue.append(bytearray(rem))
                    self._write_head_offset = 0
                    self._write_buffered_bytes = len(rem)
            else:
                self._append_queued_bytes(mv)

        if self._write_buffered_bytes > 0:
            if self._write_buffered_bytes > self.write_high_water:
                self._drain_event.clear()
            self._ensure_writer()

    def _on_writable(self) -> None:
        if self._closed or self._fd_closed or not self._write_queue:
            self._remove_writer()
            self._drain_event.set()
            return
        while self._write_queue:
            head = self._write_queue[0]
            try:
                with memoryview(head) as mv, mv[self._write_head_offset :] as tail:
                    n = os.write(self._master_fd, tail)
            except (BlockingIOError, InterruptedError):
                if self._write_buffered_bytes <= self.write_high_water:
                    self._drain_event.set()
                return
            except OSError as exc:
                self._write_closed = True
                self._write_error = exc
                self._async_write_error = exc
                self._write_queue.clear()
                self._write_head_offset = 0
                self._write_buffered_bytes = 0
                self._remove_writer()
                self._drain_event.set()
                return
            if n <= 0:
                if self._write_buffered_bytes <= self.write_high_water:
                    self._drain_event.set()
                return
            self._write_head_offset += n
            self._write_buffered_bytes -= n
            if self._write_head_offset >= len(head):
                self._write_queue.popleft()
                self._write_head_offset = 0
            if self._write_buffered_bytes <= self.write_high_water:
                self._drain_event.set()
        self._remove_writer()
        self._drain_event.set()

    async def drain(self) -> None:
        """Pause while outbound buffered bytes exceed :attr:`write_high_water`.

        Raises
        ------
        OSError
            If writing fails or :meth:`aclose` interrupts queued writes.
            A local interruption has errno ``ECANCELED``.
        """
        if self._write_buffered_bytes <= self.write_high_water:
            if self._write_buffered_bytes > 0:
                self._ensure_writer()
            await asyncio.sleep(0)
        while (
            self._write_buffered_bytes > self.write_high_water
            and not self._closed
            and not self._fd_closed
            and not self._write_closed
        ):
            self._ensure_writer()
            await self._drain_event.wait()
        if (
            self._async_write_error is not None
            and self._async_write_error.errno not in _PEER_EOF_ERRNOS
        ):
            raise self._async_write_error

    async def _drain_nonblocking_master(self) -> None:
        """Consume buffered non-blocking bytes from ``master_fd`` on teardown."""
        if self._read_followup is not None:
            await self._read_followup
        if self._closed or self._fd_closed or self._eof:
            return
        for _ in range(256):
            await self._frame_waits.drained.wait()
            try:
                chunk = os.read(self._master_fd, 16_384)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as exc:
                if exc.errno in _PEER_EOF_ERRNOS:
                    chunk = b""
                else:
                    break
            if not chunk:
                self._eof = True
                break
            offset = 0
            while offset < len(chunk):
                await self._frame_waits.drained.wait()
                offset = self._frame_waits.feed(self.terminal, chunk, offset)
        self.terminal.drain_replies()

    def _feed_read_batch(self, chunk: bytes, offset: int = 0) -> int:
        offset = self._frame_waits.feed(self.terminal, chunk, offset)
        if not self._draining_master:
            replies = self.terminal.drain_replies()
            if replies:
                self._enqueue_write(replies, is_reply=True)
            self._sync_frame_wakeup(time.monotonic())
        return offset

    async def _continue_read(self, chunk: bytes, offset: int) -> None:
        try:
            while offset < len(chunk):
                await self._frame_waits.drained.wait()
                offset = self._feed_read_batch(chunk, offset)
            await self._frame_waits.drained.wait()
        finally:
            self._read_followup = None
            if not (self._draining_master or self._closed or self._eof):
                loop = asyncio.get_running_loop()
                loop.add_reader(self._master_fd, self._on_readable)
                self._reader_registered = True

    def _delay_read(self, chunk: bytes, offset: int) -> None:
        self._remove_reader()
        self._read_followup = asyncio.create_task(self._continue_read(chunk, offset))

    def _on_readable(self) -> None:
        if self._closed or self._fd_closed or self._draining_master:
            return
        if not self._frame_waits.drained.is_set():
            self._delay_read(b"", 0)
            return
        try:
            chunk = os.read(self._master_fd, 16_384)
        except (BlockingIOError, InterruptedError):
            return
        except OSError as exc:
            if exc.errno in _PEER_EOF_ERRNOS:
                chunk = b""
            else:
                self._read_error = exc
                self._mark_eof()
                return
        if not chunk:
            self._mark_eof()
            return
        offset = self._feed_read_batch(chunk)
        if offset < len(chunk):
            self._delay_read(chunk, offset)

    def send(self, data: collections.abc.Buffer | str, /) -> None:
        """Enqueue raw *data* bytes (or UTF-8 string) onto the PTY write queue."""
        if isinstance(data, str):
            self._enqueue_write(data.encode("utf-8"))
        else:
            self._enqueue_write(data)

    def send_event(self, event: InputEvent, /) -> None:
        """Encode *event* via :meth:`~libvt.terminal.Terminal.encode` and enqueue."""
        if isinstance(event, MouseEvent):
            filtered = self._mouse_tracker.filter_event(
                event,
                modes=self.terminal.modes,
            )
            if filtered is None:
                return
            event = filtered
        encoded = self.terminal.encode(event)
        if encoded:
            self._enqueue_write(encoded)

    def send_key(self, chord: str, /) -> None:
        """Parse *chord* (e.g. ``"ctrl+c"``, ``"enter"``) and enqueue for the PTY."""
        self.send_event(KeyEvent.parse(chord))

    def paste(self, text: str, /, *, sanitize: bool = False) -> None:
        """Encode *text* as an atomic :class:`~libvt.input.PasteEvent` on the queue."""
        self.send_event(PasteEvent(text=text, sanitize=sanitize))

    def resize(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool | None = None,
    ) -> None:
        """Update ``TIOCSWINSZ``, resize :attr:`terminal`, and flush ``?2048``."""
        if sys.platform == "win32":
            msg = "PtySession.resize requires POSIX termios"
            raise NotImplementedError(msg)
        _validate_pty_dims(rows, cols)
        if self._closed or self._fd_closed:
            raise OSError(errno.EBADF, "PTY session is closed")
        import fcntl
        import termios

        winsz = _pack_winsize(rows, cols, self.terminal.profile)
        fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsz)
        self.terminal.resize(rows=rows, cols=cols, reflow=reflow)
        replies = self.terminal.drain_replies()
        if replies:
            self._enqueue_write(replies, is_reply=True)
        self._sync_frame_wakeup(time.monotonic())

    async def wait_for(
        self,
        predicate: collections.abc.Callable[[Snapshot], bool] | str,
        *,
        timeout: float = 2.0,
        attach_note: bool = True,
    ) -> Snapshot:
        r"""Wait until *predicate* matches :class:`~libvt.terminal.Snapshot`.

        Parameters
        ----------
        predicate : collections.abc.Callable[[Snapshot], bool] | str
            Callable evaluated in the waiting task at read and synchronized
            frame boundaries, or a substring matched against
            :attr:`~libvt.terminal.Snapshot.unwrapped_text` across soft-wrapped
            rows. Hard linebreaks remain ``"\n"``. Use a callable with
            :attr:`~libvt.terminal.Snapshot.text` to match physical rows.
        timeout : float
            Maximum wait duration in seconds before raising
            :exc:`~libvt.exc.TerminalTimeoutError`.
        attach_note : bool
            When ``True`` (default), attach multi-line screen and flight
            recorder diagnostics via PEP 678 ``__notes__``.

        Returns
        -------
        Snapshot
            First matching :class:`~libvt.terminal.Snapshot`.

        Raises
        ------
        TerminalTimeoutError
            If the PTY reaches EOF/close before matching or *timeout* expires.
        """
        _validate_nonneg_seconds(timeout, "timeout")
        check = (
            (lambda snap: _snapshot_matches(snap, predicate))
            if isinstance(predicate, str)
            else predicate
        )
        with self._frame_waits.watch(check) as waiter:
            deadline = time.monotonic() + timeout
            while True:
                if self._read_error is not None:
                    err = self._read_error
                    self._read_error = None
                    raise err
                now = time.monotonic()
                if self.terminal.synchronized:
                    self._sync_frame_wakeup(now)
                ended = self._eof or self._closed
                snap = self.terminal.snapshot() if ended else self.terminal.committed
                match = self._frame_waits.match(waiter, snap)
                if match is not None:
                    return match
                if ended:
                    reason = (
                        "PTY reached EOF before predicate matched"
                        if self._eof
                        else "PTY session closed before predicate matched"
                    )
                    raise _make_timeout_error(
                        self.terminal,
                        snap,
                        reason,
                        eof=self._eof,
                        attach_note=attach_note,
                    )
                remaining = deadline - now
                if remaining <= 0:
                    live = self.terminal.snapshot()
                    raise _make_timeout_error(
                        self.terminal,
                        live,
                        f"timed out after {timeout:.2f}s waiting for PTY state",
                        eof=False,
                        attach_note=attach_note,
                    )
                self._frame_event.clear()
                if self.terminal.synchronized:
                    sync_rem = (
                        self.sync_timeout
                        if self._sync_started_at is None
                        else max(0.0, self._sync_started_at + self.sync_timeout - now)
                    )
                    wait_slice = min(remaining, sync_rem)
                else:
                    wait_slice = remaining
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._frame_event.wait(), timeout=wait_slice)

    async def _stop_process(self) -> None:
        if sys.platform != "win32":
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGHUP, signal.SIGTERM):
                if not self._group.send(self.process, sig):
                    break
                if self._group.pidfd is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.process.wait(), timeout=0.4)
                else:
                    deadline = loop.time() + 0.4
                    while self._group.send(self.process, 0):
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        await asyncio.sleep(min(0.02, remaining))
            self._group.send(self.process, signal.SIGKILL)
        elif self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.terminate()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.process.wait(), timeout=0.4)
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()

    async def aclose(self) -> int:
        """Signal the owned process group, drain PTY output, and close master fd."""
        task = self._close_task
        if task is None:
            if self._closed:
                return self.process.returncode or 0
            if not self._eof:
                self._closed_before_eof = True
            if self._write_buffered_bytes and self._async_write_error is None:
                failure = _write_aborted()
                self._async_write_error = failure
                self._write_error = failure
            self._write_closed = True
            self._remove_writer()
            self._drain_event.set()
            task = self._close_task = asyncio.create_task(self._close_pty())
        try:
            return await _join_close_task(task)
        finally:
            if self._close_task is task and task.done():
                self._close_task = None

    async def _close_pty(self) -> int:
        """Tear down the child and deliver the final output as one operation."""
        try:
            await self._stop_process()
        except BaseException:
            if sys.platform != "win32":
                self._group.send(self.process, signal.SIGKILL)
            if self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()
            raise
        finally:
            self._group.close()
            if self.terminal._on_reply_queued == self._flush_terminal_replies:
                self.terminal._on_reply_queued = None
            self._draining_master = True
            self._cancel_sync_timer()
            self._remove_reader()
            self._remove_writer()
            try:
                await self._drain_nonblocking_master()
            finally:
                was_closed = self._closed
                self._closed = True
                self._write_queue.clear()
                self._write_head_offset = 0
                self._write_buffered_bytes = 0
                self._drain_event.set()
                if not self._fd_closed:
                    self._fd_closed = True
                    with contextlib.suppress(OSError):
                        os.close(self._master_fd)
                self.terminal.expire_synchronized_output()
                self._sync_started_at = None
                self._sync_gen_tracked = None
                if not was_closed:
                    self.terminal.notify_process_exit()
                self._last_committed_gen = self.terminal.committed_generation
                self._frame_event.set()

        return self.process.returncode or 0


@contextlib.asynccontextmanager
async def open_pty(
    argv: collections.abc.Sequence[str],
    *,
    rows: int = 24,
    cols: int = 80,
    scrollback: int = 2_000,
    env: collections.abc.Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    tty_mode: TtyMode = "cooked",
    python_executable: str | os.PathLike[str] | None = None,
    profile: Profile = DEFAULT_PROFILE,
    policy: Policy = DEFAULT_POLICY,
    limits: Limits = DEFAULT_LIMITS,
    encoding: ParserEncoding = "utf-8",
    record_events: bool = False,
    sync_timeout: float = 1.0,
    write_high_water: int | None = None,
    max_write_buffer: int = 16_777_216,
) -> collections.abc.AsyncGenerator[PtySession]:
    """Spawn *argv* on a POSIX PTY driven by :class:`~libvt.terminal.Terminal`.

    Parameters
    ----------
    argv : collections.abc.Sequence[str]
        Command and arguments executed via ``os.execvp``.
    rows : int
        Initial PTY height in rows (``1..65535``).
    cols : int
        Initial PTY width in columns (``1..65535``).
    scrollback : int
        Primary-screen scrollback line capacity (``>= 0``).
    env : collections.abc.Mapping[str, str] | None
        Environment variables passed to the child process (defaults to
        ``os.environ`` with ``TERM=xterm-256color``).
    cwd : str | os.PathLike[str] | None
        Working directory for the child process.
    tty_mode : TtyMode
        Initial slave terminal mode (``"cooked"``, ``"cbreak"``, or ``"raw"``).
    python_executable : str | os.PathLike[str] | None
        Python interpreter used for the ``TIOCSCTTY`` pre-exec trampoline.
    profile : Profile
        Terminal compatibility profile.
    policy : Policy
        Host security and query policy.
    limits : Limits
        Parser and state resource ceilings.
    encoding : ParserEncoding
        Initial byte encoding for child output (``"utf-8"`` or ``"latin-1"``).
    record_events : bool
        Retain events from the first read for
        ``session.terminal.drain_events()``.
    sync_timeout : float
        Watchdog timeout in seconds before expiring stalled ``?2026`` frames.
    write_high_water : int | None
        High-water mark in bytes for outbound PTY writes (defaults to
        ``min(65_536, max_write_buffer)``).
    max_write_buffer : int
        Maximum outbound bytes queued before :meth:`PtySession.send` raises
        :exc:`BufferError`.

    Yields
    ------
    PtySession
        Active session connected to the child process and master PTY fd.

    Raises
    ------
    NotImplementedError
        On platforms lacking POSIX ``pty.openpty()`` (Windows).
    TypeError
        If *argv* is a bare string. Use ``[executable]`` for one command.
    ValueError
        If *argv*, dimensions, *tty_mode*, *encoding*, *sync_timeout*, or
        buffer sizes are invalid.
    OSError
        If PTY allocation or ``execvp`` fails.
    """
    if sys.platform == "win32":
        msg = "open_pty requires POSIX pty.openpty()"
        raise NotImplementedError(msg)
    if isinstance(argv, str):
        msg = "argv must be a sequence of strings such as [executable]"
        raise TypeError(msg)
    if not argv:
        msg = "argv must not be empty"
        raise ValueError(msg)
    _validate_pty_dims(rows, cols)
    if (
        isinstance(scrollback, bool)
        or not isinstance(scrollback, int)
        or scrollback < 0
    ):
        msg = f"scrollback must be an int >= 0, got {scrollback!r}"
        raise ValueError(msg)
    if tty_mode not in ("cooked", "cbreak", "raw"):
        msg = f"unsupported tty_mode: {tty_mode!r}"
        raise ValueError(msg)
    _validate_nonneg_seconds(sync_timeout, "sync_timeout")
    eff_hw, eff_max = _resolve_write_limits(write_high_water, max_write_buffer)
    recorder = FlightRecorder(max_bytes=limits.max_recorder_bytes)

    if python_executable is None:
        if getattr(sys, "frozen", False) or not sys.executable:
            msg = (
                "open_pty requires python_executable in frozen or embedded "
                "Python runtimes"
            )
            raise RuntimeError(msg)
        py_bin = sys.executable
    else:
        py_bin = os.fspath(python_executable)

    eff_policy = policy
    if policy.osc7_hosts is None:
        fqdn = socket.gethostname().lower()
        short = fqdn.partition(".")[0]
        eff_policy = dataclasses.replace(
            policy,
            osc7_hosts=DEFAULT_OSC7_HOSTS | frozenset({fqdn, short}),
        )

    terminal = Terminal(
        rows=rows,
        cols=cols,
        scrollback=scrollback,
        profile=profile,
        policy=eff_policy,
        limits=limits,
        encoding=encoding,
        record_events=record_events,
        recorder=recorder,
    )

    import fcntl
    import pty
    import termios
    import tty

    loop = asyncio.get_running_loop()
    master_fd, slave_fd = pty.openpty()
    receiver: socket.socket | None = None
    sender: socket.socket | None = None
    group = _PtyGroup()
    slave_closed = False
    master_handed_off = False
    proc: asyncio.subprocess.Process | None = None
    try:
        receiver, sender = socket.socketpair()
        fcntl.ioctl(
            slave_fd,
            termios.TIOCSWINSZ,
            _pack_winsize(rows, cols, profile),
        )
        if tty_mode == "cbreak":
            tty.setcbreak(slave_fd)
        elif tty_mode == "raw":
            tty.setraw(slave_fd)
        os.set_blocking(master_fd, False)
        receiver.setblocking(False)
        child_env = dict(os.environ if env is None else env)
        child_env.setdefault("TERM", "xterm-256color")
        launch_fd = sender.fileno()
        proc = await asyncio.create_subprocess_exec(
            py_bin,
            "-I",
            "-S",
            "-c",
            _PTY_TRAMPOLINE,
            str(launch_fd),
            *argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=cwd,
            env=child_env,
            start_new_session=True,
            pass_fds=(launch_fd,),
            close_fds=True,
        )
        os.close(slave_fd)
        slave_closed = True
        sender.close()

        err_payload = await _read_pty_handoff(loop, receiver, group)
        if err_payload != b"\x00":
            await proc.wait()
            _raise_exec_error(err_payload, argv[0], errno.ENOEXEC)

        session = PtySession(
            master_fd=master_fd,
            process=proc,
            terminal=terminal,
            sync_timeout=sync_timeout,
            write_high_water=eff_hw,
            max_write_buffer=eff_max,
        )
        session._loop = loop
        session._group = group
        master_handed_off = True
    except BaseException:
        if proc is not None:
            group.send(proc, signal.SIGKILL)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        raise
    finally:
        if not slave_closed:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        if sender is not None:
            sender.close()
        if receiver is not None:
            receiver.close()
        if not master_handed_off:
            group.close()
            with contextlib.suppress(OSError):
                os.close(master_fd)

    try:
        loop.add_reader(master_fd, session._on_readable)
        session._reader_registered = True
        yield session
    finally:
        await session.aclose()


__all__ = [
    "AsyncSession",
    "AsyncTerminalStream",
    "PtySession",
    "ReplyWriter",
    "TtyMode",
    "open_pty",
]
