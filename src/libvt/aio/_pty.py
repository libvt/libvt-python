"""POSIX pseudo-terminal session and ``open_pty`` launcher."""

from __future__ import annotations

import asyncio
import collections
import collections.abc
import contextlib
import dataclasses
import errno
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
from libvt.parser import ParserEncoding
from libvt.recorder import FlightRecorder
from libvt.terminal import Terminal

from ._core import (
    _PEER_EOF_ERRNOS,
    TtyMode,
    _join_close_task,
    _pack_winsize,
    _resolve_write_limits,
    _SessionCore,
    _validate_nonneg_seconds,
    _validate_pty_dims,
    _write_aborted,
)
from ._pty_driver import _PosixPtyDriver, _pty_driver_for_platform

_COALESCE_SLAB = 16_384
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


class PtySession(_SessionCore):
    """Async POSIX PTY subprocess session over :class:`~libvt.terminal.Terminal`.

    Outbound bytes from :meth:`send`, :meth:`send_event`, :meth:`send_key`,
    :meth:`paste`, :meth:`send_line`, and synchronous terminal query
    auto-replies share a single bounded FIFO queue drained via
    ``loop.add_writer``, paired with :meth:`drain` for high-water backpressure.
    Before writing, queued turns drain ready inbound output first and pace
    writes for the host POSIX PTY discipline so large bursts keep cooked echoes
    intact alongside child output.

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
    _eof_wait_reason: t.ClassVar[str] = "PTY reached EOF before predicate matched"
    _closed_wait_reason: t.ClassVar[str] = "PTY session closed before predicate matched"
    _timeout_target_label: t.ClassVar[str] = "PTY state"

    def __init__(
        self,
        *,
        master_fd: int,
        process: asyncio.subprocess.Process,
        terminal: Terminal,
        sync_timeout: float = 1.0,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
        _driver: _PosixPtyDriver | None = None,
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
        self._read_followup: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[int] | None = None
        self._draining_master = False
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
        self._turn_written: int = 0
        self._turn_reset_scheduled: bool = False
        self._pending_eof: bool = False
        self._pending_read_error: OSError | None = None
        self._driver = _pty_driver_for_platform() if _driver is None else _driver
        self._loop: asyncio.AbstractEventLoop | None = None
        self._init_session(
            terminal=terminal,
            sync_timeout=sync_timeout,
            write_high_water=eff_hw,
            max_write_buffer=eff_max,
        )

    @property
    def closed_before_eof(self) -> bool:
        """Return whether close began before the PTY master reported EOF."""
        return self._closed_before_eof

    def _is_reply_sink_open(self) -> bool:
        return not self._fd_closed and not self._write_closed

    def _enqueue_outbound(
        self,
        data: collections.abc.Buffer,
        *,
        is_reply: bool = False,
    ) -> None:
        self._enqueue_write(data, is_reply=is_reply)

    def _sync_timer_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._loop is None or self._closed or self._eof:
            return None
        return self._loop

    def _check_wait_error(self) -> None:
        if self._read_error is not None:
            err = self._read_error
            self._read_error = None
            raise err

    async def _wait_for_frame(self, wait_slice: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._frame_event.wait(), timeout=wait_slice)

    def _start_reading(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        loop.add_reader(self._master_fd, self._on_readable)
        self._reader_registered = True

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

    def _reset_turn_written(self) -> None:
        self._turn_written = 0
        self._turn_reset_scheduled = False

    def _schedule_turn_reset(self) -> None:
        if self._turn_reset_scheduled or self._loop is None:
            return
        try:
            self._loop.call_soon(self._reset_turn_written)
        except RuntimeError:
            return
        self._turn_reset_scheduled = True

    def _mark_eof(self) -> None:
        self._remove_reader()
        super()._mark_eof()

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
        if (
            not is_reply
            and not self._write_queue
            and self._reader_registered
            and self._driver.drain_readable_before_write
        ):
            self._drain_readable_step()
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
                budget = self._driver.write_chunk_bytes - self._turn_written
                if budget > 0:
                    try:
                        n, _ = self._driver.write_nonblocking(
                            self._master_fd, mv, max_bytes=budget
                        )
                    except (BlockingIOError, InterruptedError):
                        n = 0
                    except OSError as exc:
                        self._write_closed = True
                        self._write_error = exc
                        if is_reply:
                            self._async_write_error = exc
                            return
                        raise
                    if n > 0:
                        pos = n
                        self._turn_written += n
                if pos >= n_total:
                    if self._turn_written > 0:
                        self._schedule_turn_reset()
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
        if self._turn_written > 0:
            self._schedule_turn_reset()

    def _on_writable(self) -> None:
        if self._driver.drain_readable_before_write:
            self._drain_readable_step()
        if self._closed or self._fd_closed or not self._write_queue:
            self._remove_writer()
            self._drain_event.set()
            return
        if self._write_closed:
            self._remove_writer()
            return
        max_chunk = self._driver.write_chunk_bytes
        written = 0
        try:
            while self._write_queue and written < max_chunk:
                head = self._write_queue[0]
                budget = max_chunk - written
                try:
                    with (
                        memoryview(head) as mv,
                        mv[self._write_head_offset :] as tail,
                    ):
                        n, attempted = self._driver.write_nonblocking(
                            self._master_fd, tail, max_bytes=budget
                        )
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
                written += n
                self._write_head_offset += n
                self._write_buffered_bytes -= n
                if self._write_head_offset >= len(head):
                    self._write_queue.popleft()
                    self._write_head_offset = 0
                if self._write_buffered_bytes <= self.write_high_water:
                    self._drain_event.set()
                if n < attempted:
                    return
        finally:
            if written > 0:
                self._turn_written = min(max_chunk, self._turn_written + written)
                self._schedule_turn_reset()
        if not self._write_queue:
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
            chunk, hit_eof, read_err = self._driver.read_nonblocking(self._master_fd)
            if chunk:
                offset = 0
                while offset < len(chunk):
                    await self._frame_waits.drained.wait()
                    offset = self._frame_waits.feed(self.terminal, chunk, offset)
            if hit_eof:
                await self._frame_waits.drained.wait()
                self._eof = True
                break
            if read_err is not None or not chunk:
                break
        self.terminal.drain_replies()

    def _feed_read_batch(self, chunk: bytes, offset: int = 0) -> int:
        offset = self._frame_waits.feed(self.terminal, chunk, offset)
        if not self._draining_master:
            replies = self.terminal.drain_replies()
            if replies:
                self._enqueue_write(replies, is_reply=True)
            self._update_sync_timer(time.monotonic())
        return offset

    async def _continue_read(self, chunk: bytes, offset: int) -> None:
        try:
            while offset < len(chunk):
                await self._frame_waits.drained.wait()
                offset = self._feed_read_batch(chunk, offset)
            await self._frame_waits.drained.wait()
            if self._pending_read_error is not None or self._pending_eof:
                err, self._pending_read_error = self._pending_read_error, None
                self._pending_eof = False
                if err is not None:
                    self._read_error = err
                self._mark_eof()
        finally:
            self._read_followup = None
            if not (self._draining_master or self._closed or self._eof):
                loop = asyncio.get_running_loop()
                loop.add_reader(self._master_fd, self._on_readable)
                self._reader_registered = True

    def _delay_read(self, chunk: bytes, offset: int) -> None:
        self._remove_reader()
        self._read_followup = asyncio.create_task(self._continue_read(chunk, offset))

    def _drain_readable_step(self, *, from_reader: bool = False) -> None:
        if self._closed or self._fd_closed or self._draining_master or self._eof:
            return
        if not self._frame_waits.drained.is_set() or self._read_followup is not None:
            if from_reader and self._read_followup is None:
                self._delay_read(b"", 0)
            return
        chunk, hit_eof, read_err = self._driver.read_nonblocking(self._master_fd)
        if chunk:
            self._turn_written = 0
            offset = self._feed_read_batch(chunk)
            if offset < len(chunk) or (
                (hit_eof or read_err is not None)
                and not self._frame_waits.drained.is_set()
            ):
                self._pending_eof = hit_eof
                self._pending_read_error = read_err
                self._delay_read(chunk, offset)
                return
        if read_err is not None:
            self._read_error = read_err
            self._mark_eof()
        elif hit_eof:
            self._mark_eof()

    def _on_readable(self) -> None:
        self._drain_readable_step(from_reader=True)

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
        self._update_sync_timer(time.monotonic())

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
            self._detach_reply_sink()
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
                self._turn_written = 0
                self._turn_reset_scheduled = False
                self._pending_eof = False
                self._pending_read_error = None
                self._drain_event.set()
                if not self._fd_closed:
                    self._fd_closed = True
                    with contextlib.suppress(OSError):
                        os.close(self._master_fd)
                if not was_closed:
                    self.terminal.notify_process_exit()
                self._expire_sync_and_wake()

        return self.process.returncode or 0


def _resolve_python_executable(
    python_executable: str | os.PathLike[str] | None,
    *,
    caller: str = "open_pty",
) -> str:
    if python_executable is None:
        if getattr(sys, "frozen", False) or not sys.executable:
            msg = (
                f"{caller} requires python_executable in frozen or embedded "
                "Python runtimes"
            )
            raise RuntimeError(msg)
        return sys.executable
    return os.fspath(python_executable)


def _make_pty_terminal(
    *,
    rows: int,
    cols: int,
    scrollback: int,
    profile: Profile,
    policy: Policy,
    limits: Limits,
    encoding: ParserEncoding = "utf-8",
    record_events: bool = False,
) -> Terminal:
    recorder = FlightRecorder(max_bytes=limits.max_recorder_bytes)
    eff_policy = policy
    if policy.osc7_hosts is None:
        fqdn = socket.gethostname().lower()
        short = fqdn.partition(".")[0]
        eff_policy = dataclasses.replace(
            policy,
            osc7_hosts=DEFAULT_OSC7_HOSTS | frozenset({fqdn, short}),
        )
    return Terminal(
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


def _prepare_pty_fds(
    master_fd: int,
    slave_fd: int,
    *,
    rows: int,
    cols: int,
    profile: Profile,
    tty_mode: TtyMode = "cooked",
) -> None:
    if sys.platform == "win32":
        msg = "POSIX PTY setup requires termios"
        raise NotImplementedError(msg)
    import fcntl
    import termios
    import tty

    fcntl.ioctl(
        slave_fd,
        termios.TIOCSWINSZ,
        _pack_winsize(rows, cols, profile),
    )
    if hasattr(termios, "IUTF8"):
        with contextlib.suppress(termios.error):
            attrs = termios.tcgetattr(slave_fd)
            attrs[0] |= termios.IUTF8
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
    if tty_mode == "cbreak":
        tty.setcbreak(slave_fd)
    elif tty_mode == "raw":
        tty.setraw(slave_fd)
    os.set_blocking(master_fd, False)


def _child_pty_env(env: collections.abc.Mapping[str, str] | None) -> dict[str, str]:
    child_env = dict(os.environ if env is None else env)
    child_env.setdefault("TERM", "xterm-256color")
    return child_env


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
    py_bin = _resolve_python_executable(python_executable, caller="open_pty")
    terminal = _make_pty_terminal(
        rows=rows,
        cols=cols,
        scrollback=scrollback,
        profile=profile,
        policy=policy,
        limits=limits,
        encoding=encoding,
        record_events=record_events,
    )

    import pty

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
        _prepare_pty_fds(
            master_fd,
            slave_fd,
            rows=rows,
            cols=cols,
            profile=profile,
            tty_mode=tty_mode,
        )
        receiver.setblocking(False)
        child_env = _child_pty_env(env)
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
        session._start_reading(loop)
        yield session
    finally:
        await session.aclose()
