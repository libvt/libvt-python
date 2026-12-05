"""Keep the controlling PTY session alive until the terminal closes."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import errno
import os
import signal
import socket
import sys
import typing as t

from libvt._util import _parse_ascii_int, _parse_ascii_uint
from libvt.aio._pty import (
    PtySession,
    _child_pty_env,
    _make_pty_terminal,
    _prepare_pty_fds,
    _resolve_python_executable,
)
from libvt.config import DEFAULT_POLICY, DEFAULT_PROFILE, Limits

from .subprocess import VT, _Attachment

# XNU revokes the slave's open descriptors when its session leader exits.
# This single trampoline becomes the session leader, acquires the controlling
# terminal, spawns the command, drops its own slave descriptors so native PTY
# EOF tracks terminal users, and relays child PID/exit over a socketpair.
_DARWIN_LEADER = (
    "stage = 'bootstrap'\n"
    "control = None\n"
    "child = None\n"
    "try:\n"
    "    import errno, fcntl, os, signal, socket, subprocess, sys, termios, threading\n"
    "    control_fd = int(sys.argv[1])\n"
    "    os.set_inheritable(control_fd, False)\n"
    "    control = socket.socket(fileno=control_fd)\n"
    "    stage = 'ctty'\n"
    "    if hasattr(termios, 'TIOCSCTTY'):\n"
    "        fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "    stage = 'signal'\n"
    "    signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
    "    if hasattr(signal, 'SIGXFSZ'):\n"
    "        signal.signal(signal.SIGXFSZ, signal.SIG_DFL)\n"
    "    stage = 'exec'\n"
    "    child = subprocess.Popen(sys.argv[2:])\n"
    "    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP):\n"
    "        signal.signal(sig, signal.SIG_IGN)\n"
    "    null_fd = os.open(os.devnull, os.O_RDWR)\n"
    "    try:\n"
    "        for fd in (0, 1, 2):\n"
    "            os.dup2(null_fd, fd)\n"
    "    finally:\n"
    "        if null_fd > 2:\n"
    "            os.close(null_fd)\n"
    "    def receive():\n"
    "        while True:\n"
    "            try:\n"
    "                command = control.recv(1)\n"
    "            except OSError:\n"
    "                command = b''\n"
    "            if command in (b'K', b''):\n"
    "                try:\n"
    "                    child.kill()\n"
    "                except OSError:\n"
    "                    pass\n"
    "            if not command:\n"
    "                return\n"
    "    control.sendall(f'pid {child.pid}\\n'.encode())\n"
    "    watcher = threading.Thread(target=receive, daemon=True)\n"
    "    watcher.start()\n"
    "    try:\n"
    "        control.sendall(f'exit {child.wait()}\\n'.encode())\n"
    "    except OSError:\n"
    "        pass\n"
    "    watcher.join()\n"
    "except BaseException as exc:\n"
    "    if child is not None:\n"
    "        try:\n"
    "            child.kill()\n"
    "            child.wait()\n"
    "        except BaseException:\n"
    "            pass\n"
    "    try:\n"
    "        import errno as _e\n"
    "        if control is not None:\n"
    "            code = getattr(exc, 'errno', None)\n"
    "            if not isinstance(code, int):\n"
    "                code = _e.ENOEXEC\n"
    "            msg = (\n"
    "                (getattr(exc, 'strerror', None) or str(exc))\n"
    "                .replace('\\r', ' ')\n"
    "                .replace('\\n', ' ')[:360]\n"
    "            )\n"
    "            control.sendall(\n"
    "                f'error {stage} {code} {msg}\\n'.encode('utf-8', 'replace')\n"
    "            )\n"
    "    except BaseException:\n"
    "        pass\n"
    "    import os as _os\n"
    "    _os._exit(127)\n"
    "finally:\n"
    "    if control is not None:\n"
    "        control.close()\n"
)


async def _read_message(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    line = await reader.readline()
    tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
    if not tag:
        msg = "PTY session leader exited before reporting child status"
        raise RuntimeError(msg)
    return tag, rest


def _raise_leader_error(payload: bytes, cmd: str) -> t.NoReturn:
    parts = payload.decode("utf-8", "replace").split(" ", 2)
    if len(parts) >= 2:
        stage, code_s = parts[0], parts[1]
        err_msg = parts[2] if len(parts) == 3 else ""
    else:
        stage, code_s, err_msg = "exec", "", payload.decode("utf-8", "replace")
    parsed_err = _parse_ascii_uint(code_s, max_val=65_535)
    err_no = errno.ENOEXEC if parsed_err is None else parsed_err
    target = cmd if stage == "exec" else f"open_darwin_pty({stage})"
    raise OSError(err_no, err_msg or os.strerror(err_no), target)


def _parse_child_pid(tag: bytes, rest: bytes) -> int:
    if tag != b"pid":
        msg = "PTY session leader did not report a child PID"
        raise RuntimeError(msg)
    child_pid = _parse_ascii_uint(
        rest.decode("ascii", "replace"), max_val=2_147_483_647
    )
    if child_pid is None or child_pid <= 0:
        msg = "PTY session leader reported an invalid child PID"
        raise RuntimeError(msg)
    return child_pid


class _Command:
    def __init__(
        self, pid: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.pid = pid
        self._writer = writer
        self._exit = asyncio.create_task(self._wait_child(reader))

    @staticmethod
    async def _wait_child(reader: asyncio.StreamReader) -> int:
        kind, data = await _read_message(reader)
        if kind != b"exit":
            msg = "PTY session leader reported an unexpected child status"
            raise RuntimeError(msg)
        code = _parse_ascii_int(
            data.decode("ascii", "replace"), min_val=-65_535, max_val=65_535
        )
        if code is None:
            msg = "PTY session leader reported an invalid child exit status"
            raise RuntimeError(msg)
        return code

    @property
    def returncode(self) -> int | None:
        return self._exit.result() if self._exit.done() else None

    async def wait(self) -> int:
        return await asyncio.shield(self._exit)

    def kill(self) -> None:
        if not self._exit.done() and not self._writer.is_closing():
            self._writer.write(b"K")


@contextlib.asynccontextmanager
async def open_darwin_pty(
    args: tuple[str, ...], options: VT, cwd: str | None, env: dict[str, str] | None
) -> collections.abc.AsyncGenerator[_Attachment]:
    """Launch the command under a single-trampoline POSIX PTY session owner."""
    if sys.platform == "win32":
        msg = "open_darwin_pty requires POSIX pty.openpty()"
        raise NotImplementedError(msg)

    import pty

    py_bin = _resolve_python_executable(None, caller="open_darwin_pty")
    limits = Limits(max_recorder_bytes=options.raw_limit)
    terminal = _make_pty_terminal(
        rows=options.rows,
        cols=options.cols,
        scrollback=options.scrollback,
        profile=DEFAULT_PROFILE,
        policy=DEFAULT_POLICY,
        limits=limits,
    )

    loop = asyncio.get_running_loop()
    master_fd, slave_fd = pty.openpty()
    parent_sock: socket.socket | None = None
    child_sock: socket.socket | None = None
    writer: asyncio.StreamWriter | None = None
    slave_closed = False
    master_handed_off = False
    proc: asyncio.subprocess.Process | None = None
    try:
        parent_sock, child_sock = socket.socketpair()
        _prepare_pty_fds(
            master_fd,
            slave_fd,
            rows=options.rows,
            cols=options.cols,
            profile=DEFAULT_PROFILE,
        )
        child_env = _child_pty_env(env)
        control_fd = child_sock.fileno()
        proc = await asyncio.create_subprocess_exec(
            py_bin,
            "-I",
            "-S",
            "-c",
            _DARWIN_LEADER,
            str(control_fd),
            *args,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=cwd,
            env=child_env,
            start_new_session=True,
            pass_fds=(control_fd,),
            close_fds=True,
        )
        os.close(slave_fd)
        slave_closed = True
        child_sock.close()
        child_sock = None

        reader, writer = await asyncio.open_connection(sock=parent_sock)
        parent_sock = None

        tag, rest = await _read_message(reader)
        if tag == b"error":
            await proc.wait()
            _raise_leader_error(rest, args[0])
        child_pid = _parse_child_pid(tag, rest)

        session = PtySession(
            master_fd=master_fd,
            process=proc,
            terminal=terminal,
            write_high_water=0,
        )
        session._loop = loop
        master_handed_off = True
    except BaseException:
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            writer = None
        if proc is not None:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await proc.wait()
        raise
    finally:
        if not slave_closed:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        if child_sock is not None:
            child_sock.close()
        if parent_sock is not None:
            parent_sock.close()
        if not master_handed_off:
            with contextlib.suppress(OSError):
                os.close(master_fd)

    try:
        session._start_reading(loop)
        child = _Command(child_pid, reader, writer)
        try:
            yield _Attachment(session, child, session.resize)
        finally:
            try:
                child.kill()
                await child.wait()
            finally:
                if not child._exit.done():
                    child._exit.cancel()
                    with contextlib.suppress(BaseException):
                        await child._exit
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
    finally:
        await session.aclose()
