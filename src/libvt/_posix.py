"""POSIX master byte channel and direct child ownership."""

from __future__ import annotations

import sys

if sys.platform == "win32":
    msg = "a POSIX terminal is required"
    raise ImportError(msg)

import contextlib
import errno
import fcntl
import math
import os
import pathlib
import select
import signal
import struct
import subprocess
import termios
import threading
import time
import tty
import typing as t

from ._canonical import CanonicalInput
from .backends import PosixPty
from .errors import ClosedSession
from .frame import CellPixels, Size

_PIDFD_SIGNAL_PROCESS_GROUP = 4
_CLOSE_READ_LIMIT = 256
_CHILD_STATES = {
    b"R": "running",
    b"S": "sleeping",
    b"D": "in uninterruptible sleep",
    b"T": "stopped",
    b"t": "stopped by a tracer",
    b"Z": "exited",
    b"X": "exited",
}


def child_state(pid: int) -> str | None:
    """Describe a direct child from Linux ``/proc``, or None when unknown."""
    if sys.platform != "linux" or pid <= 0:
        return None
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_bytes()
        # The command name can contain spaces and parentheses.
        state, parent = stat.rpartition(b") ")[2].split()[:2]
        # A reaped PID can already name a process that somebody else started.
        ours = int(parent) == os.getpid()
    except (OSError, ValueError):
        return None
    return _CHILD_STATES.get(state) if ours else None


def _open_pidfd(pid: int) -> int | None:
    """Pin a Linux PID when the running kernel supports process descriptors."""
    if (
        sys.platform != "linux"
        or not hasattr(os, "pidfd_open")
        or not hasattr(signal, "pidfd_send_signal")
    ):
        return None
    try:
        return os.pidfd_open(pid)
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.EPERM, errno.ESRCH, errno.EINVAL):
            raise
        return None


def _wait_pidfd(pid: int) -> bool:
    """Wait until *pid* exits via Linux pidfd when supported."""
    try:
        fd = _open_pidfd(pid)
    except OSError as exc:
        if exc.errno not in (errno.EMFILE, errno.ENFILE, errno.ENOMEM):
            raise
        return False
    if fd is None:
        return False
    try:
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        while True:
            try:
                if poller.poll():
                    return True
            except InterruptedError:
                continue
    finally:
        os.close(fd)


def _wait_kqueue(pid: int) -> bool:
    """Wait until *pid* exits via BSD/macOS kqueue when supported."""
    kqueue_type = getattr(select, "kqueue", None)
    kevent_type = getattr(select, "kevent", None)
    proc_filter = getattr(select, "KQ_FILTER_PROC", None)
    note_exit = getattr(select, "KQ_NOTE_EXIT", None)
    ev_add = getattr(select, "KQ_EV_ADD", None)
    ev_oneshot = getattr(select, "KQ_EV_ONESHOT", None)
    if (
        kqueue_type is None
        or kevent_type is None
        or proc_filter is None
        or note_exit is None
        or ev_add is None
        or ev_oneshot is None
    ):
        return False
    kq = kqueue_type()
    try:
        kev = kevent_type(
            pid,
            filter=proc_filter,
            flags=ev_add | ev_oneshot,
            fflags=note_exit,
        )
        try:
            events = kq.control([kev], 1)
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return True
            if exc.errno == errno.EINTR:
                events = []
            elif exc.errno in (errno.EACCES, errno.EPERM, errno.EINVAL):
                return False
            else:
                raise
        while not events:
            try:
                events = kq.control(None, 1)
            except InterruptedError:
                continue
    finally:
        kq.close()
    return True


class ProcessGroup:
    """Signal the original Linux process group through its pinned leader."""

    def __init__(self) -> None:
        self._fd: int | None = None

    def bind(self, pid: int) -> None:
        """Pin the direct child before its watcher can reap and recycle its PID."""
        fd = _open_pidfd(pid)
        if sys.platform != "linux" or fd is None:
            return
        try:
            signal.pidfd_send_signal(fd, 0, None, _PIDFD_SIGNAL_PROCESS_GROUP)
        except OSError as exc:
            os.close(fd)
            if exc.errno not in (errno.ENOSYS, errno.EPERM, errno.ESRCH, errno.EINVAL):
                raise
        else:
            self._fd = fd

    def _signal(self, signum: int) -> bool:
        if sys.platform == "linux" and self._fd is not None:
            try:
                signal.pidfd_send_signal(
                    self._fd, signum, None, _PIDFD_SIGNAL_PROCESS_GROUP
                )
            except ProcessLookupError:
                return False
            return True
        return False

    def stop(self) -> None:
        """Allow hangup and termination handlers to finish before forcing exit."""
        try:
            for signum in (signal.SIGHUP, signal.SIGTERM):
                if not self._signal(signum):
                    return
                deadline = time.monotonic() + 0.2
                while time.monotonic() < deadline:
                    if not self._signal(0):
                        return
                    time.sleep(0.01)
        finally:
            self.close()

    def close(self) -> None:
        """Release the pinned identity, including an interrupted acquisition."""
        if self._fd is not None:
            try:
                self._signal(signal.SIGKILL)
            finally:
                os.close(self._fd)
                self._fd = None


def _set_winsize(fd: int, size: Size, pixels: CellPixels | None) -> None:
    """Install character dimensions and the native unsigned-short pixel extents."""
    width = min(65_535, size.cols * pixels.width) if pixels else 0
    height = min(65_535, size.rows * pixels.height) if pixels else 0
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", *size, width, height))


class _DirectChild(t.Protocol):
    @property
    def pid(self) -> int: ...

    def exited(self) -> bool: ...
    def wait(self) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


class _SpawnedChild:
    """Keep the native wait status, including loss of the parent's right to reap."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.pid = process.pid
        self._process = process
        self._lock = threading.Lock()
        self._lost: ChildProcessError | None = None

    def _record(self, status: int) -> int:
        code = os.waitstatus_to_exitcode(status)
        self._process.returncode = code
        return code

    def exited(self) -> bool:
        with self._lock:
            return self._process.returncode is not None or self._lost is not None

    def _finalize_lost(self, exc: ChildProcessError) -> int:
        with self._lock:
            if self._lost is not None:
                raise self._lost from None
            if self._process.returncode is not None:
                return self._process.returncode
            self._lost = exc
            # Poll without blocking; under SIGCHLD=SIG_IGN, Popen.wait() calls
            # waitpid(pid, 0), which blocks on live siblings on XNU/macOS.
            if self._process.poll() is None:
                self._process.returncode = 0
        raise exc

    def _reap_after_exit(self, *, waited: bool) -> int:
        if not waited:
            _, status = os.waitpid(self.pid, 0)
            with self._lock:
                return self._record(status)
        pid, status = os.waitpid(self.pid, os.WNOHANG)
        if pid:
            with self._lock:
                return self._record(status)
        # Under SIGCHLD=SIG_IGN on XNU, exit notification can race ahead of
        # zombie teardown; avoid waitpid(pid, 0) which waits on all siblings.
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            for _ in range(50):
                time.sleep(0.001)
                pid, status = os.waitpid(self.pid, os.WNOHANG)
                if pid:
                    with self._lock:
                        return self._record(status)
            msg = os.strerror(errno.ECHILD)
            raise ChildProcessError(errno.ECHILD, msg)
        _, status = os.waitpid(self.pid, 0)
        with self._lock:
            return self._record(status)

    def wait(self) -> int:
        with self._lock:
            if self._lost is not None:
                raise self._lost
            if self._process.returncode is not None:
                return self._process.returncode
        # A signal request can collect an already-exited child while the watcher waits.
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                with self._lock:
                    return self._record(status)
            waited = _wait_pidfd(self.pid) or _wait_kqueue(self.pid)
            return self._reap_after_exit(waited=waited)
        except ChildProcessError as exc:
            return self._finalize_lost(exc)

    def _signal(self, signum: signal.Signals) -> None:
        with self._lock, contextlib.ExitStack() as handles:
            if self._process.returncode is not None or self._lost is not None:
                return
            try:
                fd = _open_pidfd(self.pid)
            except OSError as exc:
                if exc.errno not in (errno.EMFILE, errno.ENFILE, errno.ENOMEM):
                    raise
                fd = None
            if fd is not None:
                handles.callback(os.close, fd)
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                return
            if pid:
                self._record(status)
                return
            with contextlib.suppress(ProcessLookupError):
                if sys.platform == "linux" and fd is not None:
                    signal.pidfd_send_signal(fd, signum)
                else:
                    os.kill(self.pid, signum)

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)


class Channel:
    process: _DirectChild

    def __init__(
        self,
        args: list[str],
        size: Size,
        request: PosixPty,
        cwd: str | os.PathLike[str] | None,
        env: dict[str, str],
        cell_pixels: CellPixels | None = None,
    ) -> None:
        if max(size) > 65535:
            msg = "PTY geometry exceeds native range"
            raise ValueError(msg)
        with contextlib.ExitStack() as handoff, contextlib.ExitStack() as stack:
            master, slave = os.openpty()
            handoff.callback(os.close, master)
            stack.callback(os.close, slave)
            os.set_blocking(master, False)
            failed, report = os.pipe()
            stack.callback(os.close, failed)
            with contextlib.ExitStack() as transient:
                transient.callback(os.close, report)
                _set_winsize(slave, size, cell_pixels)
                if request.mode == "raw":
                    tty.setraw(slave)
                elif request.mode == "cbreak":
                    tty.setcbreak(slave)
                if request.echo is not None:
                    attrs = termios.tcgetattr(slave)
                    attrs[3] = (
                        (attrs[3] | termios.ECHO)
                        if request.echo
                        else (attrs[3] & ~termios.ECHO)
                    )
                    termios.tcsetattr(slave, termios.TCSANOW, attrs)
                launcher = pathlib.Path(__file__).with_name("_exec_pty.py")
                process: subprocess.Popen[bytes] = subprocess.Popen(
                    [
                        sys.executable
                        if request.python_executable is None
                        else os.fspath(request.python_executable),
                        "-I",
                        "-S",
                        str(launcher),
                        str(report),
                        *args,
                    ],
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    cwd=cwd,
                    env=env,
                    pass_fds=(report,),
                    start_new_session=True,
                )
                self.process = _SpawnedChild(process)
            handoff.callback(self._abort_launch)
            error = os.read(failed, 32)
            if error:
                n = int(error)
                raise OSError(n, os.strerror(n), args[0])
            self._bind(master)
            handoff.pop_all()

    @classmethod
    def from_master(cls, fd: int, process: _DirectChild) -> t.Self:
        """Adopt an existing non-blocking POSIX master without launching a child."""
        channel = cls.__new__(cls)
        channel.process = process
        channel._bind(fd)
        return channel

    def _bind(self, fd: int) -> None:
        self._input_lock = threading.Lock()
        self._packets = False
        if (
            sys.platform in ("linux", "darwin")
            and hasattr(termios, "TIOCPKT")
            and hasattr(termios, "TIOCPKT_FLUSHREAD")
            and hasattr(termios, "TIOCPKT_FLUSHWRITE")
        ):
            with contextlib.suppress(OSError):
                fcntl.ioctl(fd, termios.TIOCPKT, struct.pack("i", 1))
                self._packets = True
        self._input = CanonicalInput(fd, packets=self._packets)
        self.fd = fd
        self.pid = self.process.pid
        self.stopping = False
        self._close_reads = 0
        self._read_progress = threading.Condition()

    def _control(self, flags: int) -> None:
        if flags & termios.TIOCPKT_FLUSHREAD:
            self._input.flushed(output=bool(flags & termios.TIOCPKT_FLUSHWRITE))

    def _pending_control(self) -> None:
        if self._packets and self._poll(select.POLLPRI, 0) & select.POLLPRI:
            # A one-byte read consumes only the header, never guest output.
            with contextlib.suppress(BlockingIOError):
                if packet := os.read(self.fd, 1):
                    self._control(packet[0])

    def admit_input(self, data: bytes, line: bool) -> None:
        """Process an already pending flush before counting another submission."""
        with self._input_lock:
            self._pending_control()
            self._input.admit(data, line)

    def _abort_launch(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self.process.kill()
        with contextlib.suppress(ChildProcessError):
            self.process.wait()

    def _poll(self, events: int, timeout: float) -> int:
        # Reader and writer can wait concurrently on the same high-numbered fd.
        status = select.poll()
        status.register(self.fd, events)
        ready = status.poll(math.ceil(1000 * max(0.0, timeout)))
        return ready[0][1] if ready else 0

    def _hung_up(self) -> bool:
        return bool(self._poll(select.POLLIN, 0) & select.POLLHUP)

    def read(self, timeout: float | None = None) -> bytes | None:
        # A descendant may retain its slave after local teardown has begun.
        if (
            self.stopping
            and self._close_reads >= _CLOSE_READ_LIMIT
            and not self._hung_up()
            and self.process.exited()
        ):
            return None
        duration = 0.05 if timeout is None else min(timeout, 0.05)
        if not self._poll(select.POLLIN, duration):
            return None
        try:
            with self._input_lock:
                while True:
                    data = os.read(self.fd, 65537 if self._packets else 65536)
                    if not self._packets or not data:
                        break
                    if data[0] == 0:
                        data = data[1:]
                        if data:
                            break
                    else:
                        self._control(data[0])
        except BlockingIOError:
            return None
        except OSError as exc:
            if (
                exc.errno == errno.EIO
                and sys.platform.startswith("linux")
                and self._hung_up()
            ):
                return b""
            raise
        if self.stopping:
            self._close_reads += 1
        with self._read_progress:
            self._read_progress.notify_all()
        return data

    def write(self, data: memoryview) -> int:
        if not self._poll(select.POLLOUT, 0.05):
            return 0
        try:
            echo = termios.tcgetattr(self.fd)[3] & termios.ECHO
        except termios.error:
            # A revoked slave may reject termios before the master write reports EOF.
            echo = 0
        if echo:
            # Give the line discipline's finite echo buffer a reader between writes.
            # Continuous unrelated output must still allow input to make progress.
            with self._read_progress:
                self._read_progress.wait_for(
                    lambda: not self._poll(select.POLLIN, 0), timeout=0.01
                )
            data = data[:512]
        try:
            with self._input_lock:
                self._pending_control()
                written = os.write(self.fd, data)
                self._input.written(written)
                return written
        except BlockingIOError:
            return 0
        except OSError as exc:
            if exc.errno == errno.EIO and self._hung_up():
                msg = "peer closed terminal input"
                raise ClosedSession(msg) from exc
            raise

    def resize(self, size: Size, cell_pixels: CellPixels | None, /) -> None:
        if max(size) > 65535:
            msg = "PTY geometry exceeds native range"
            raise ValueError(msg)
        _set_winsize(self.fd, size, cell_pixels)

    def wait(self) -> int:
        return self.process.wait()

    def terminate(self) -> None:
        self.process.terminate()

    def kill(self) -> None:
        self.process.kill()

    def end_console(self) -> None:
        self.stopping = True

    def close_stream(self) -> None:
        if self.fd != -1:
            os.close(self.fd)
            self.fd = -1

    def close(self) -> None:
        self.close_stream()
