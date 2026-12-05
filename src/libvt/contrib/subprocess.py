"""Drive a child through a terminal from synchronous Python."""

from __future__ import annotations

import asyncio
import collections.abc
import concurrent.futures
import contextlib
import math
import os
import subprocess
import sys
import threading
import time
import typing as t
from dataclasses import dataclass

from libvt.aio import AsyncSession, open_pty
from libvt.config import Limits
from libvt.recorder import find_flight_recorder
from libvt.snapshot import Snapshot

__all__ = [
    "VT",
    "CalledTerminalError",
    "Capture",
    "CompletedTerminal",
    "TerminalProcess",
    "TerminalTimeoutExpired",
    "open_terminal",
    "run_terminal",
]


def _validate_size(rows: int, cols: int) -> None:
    for name, value in (("rows", rows), ("cols", cols)):
        if type(value) is not int or not 1 <= value <= 32767:
            msg = f"{name} must be an integer from 1 to 32767"
            raise ValueError(msg)


def _validate_timeout(timeout: float | None) -> None:
    if timeout is not None and (
        isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0
    ):
        msg = "timeout must be finite and nonnegative"
        raise ValueError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class VT:
    """Set initial geometry and retention limits for a terminal child.

    Attributes
    ----------
    rows : int
        Initial viewport height from 1 to 32767.
    cols : int
        Initial viewport width from 1 to 32767.
    scrollback : int
        Maximum retained scrollback rows.
    raw_limit : int
        Maximum retained output bytes (``0`` disables tail retention).
    """

    rows: int = 24
    cols: int = 80
    scrollback: int = 2000
    raw_limit: int = 4096

    def __post_init__(self) -> None:
        """Validate geometry and recorder limits."""
        _validate_size(self.rows, self.cols)
        if type(self.scrollback) is not int or self.scrollback < 0:
            msg = "scrollback must be a nonnegative integer"
            raise ValueError(msg)
        if type(self.raw_limit) is not int or self.raw_limit < 0:
            msg = "raw_limit must be a nonnegative integer"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Capture:
    """Hold the viewport and bounded tail of merged terminal output.

    Attributes
    ----------
    snapshot : Snapshot
        Last committed terminal frame.
    raw_tail : bytes
        Most recent recorded output bytes, including terminal sequences.
    raw_total : int
        Number of output bytes observed, including discarded bytes.
    eof : bool
        Whether the session observed terminal end-of-stream before teardown.
    """

    snapshot: Snapshot
    raw_tail: bytes
    raw_total: int
    eof: bool

    def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
        """Return ``(snapshot, frozenset())`` for :mod:`libvt.testing`."""
        return self.snapshot, frozenset()

    @property
    def truncated(self) -> bool:
        """Return whether earlier output bytes were discarded."""
        return self.raw_total > len(self.raw_tail)


@dataclass(frozen=True, slots=True)
class CompletedTerminal(Capture):
    """Hold the final capture and direct child's exit status.

    Attributes
    ----------
    snapshot : Snapshot
        Final committed terminal frame.
    raw_tail : bytes
        Most recent recorded output bytes, including terminal sequences.
    raw_total : int
        Number of output bytes observed, including discarded bytes.
    eof : bool
        Whether the session observed terminal end-of-stream before teardown.
    args : tuple[str, ...]
        Executable and arguments passed to the child.
    returncode : int
        Exit status of the direct child.
    """

    args: tuple[str, ...]
    returncode: int

    def check_returncode(self) -> None:
        """Raise :exc:`CalledTerminalError` for a nonzero child status."""
        if self.returncode:
            raise CalledTerminalError(self)


class CalledTerminalError(subprocess.CalledProcessError):
    """Expose the completed terminal capture on the ``result`` attribute."""

    def __init__(self, result: CompletedTerminal) -> None:
        super().__init__(result.returncode, result.args, output=result.raw_tail)
        self.result = result


class TerminalTimeoutExpired(subprocess.TimeoutExpired):
    """Expose a bounded ``capture`` and the timed-out ``phase``."""

    def __init__(
        self,
        args: tuple[str, ...],
        timeout: float,
        capture: Capture,
        phase: t.Literal["process", "eof"],
    ) -> None:
        super().__init__(args, timeout, output=capture.raw_tail)
        self.capture = capture
        self.phase = phase


class _Child(t.Protocol):
    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...

    def kill(self) -> None: ...


class _Resize(t.Protocol):
    def __call__(self, *, rows: int, cols: int) -> None: ...


@dataclass(frozen=True, slots=True)
class _Attachment:
    io: AsyncSession
    process: _Child
    resize: _Resize


@contextlib.asynccontextmanager
async def _attach(
    args: tuple[str, ...], options: VT, cwd: str | None, env: dict[str, str] | None
) -> collections.abc.AsyncGenerator[_Attachment]:
    if sys.platform == "win32":
        from ._conpty import open_conpty

        async with open_conpty(args, options, cwd, env) as attachment:
            yield attachment
    elif sys.platform == "darwin":
        from ._darwin_pty import open_darwin_pty

        async with open_darwin_pty(args, options, cwd, env) as attachment:
            yield attachment
    else:
        async with open_pty(
            args,
            rows=options.rows,
            cols=options.cols,
            scrollback=options.scrollback,
            cwd=cwd,
            env=env,
            limits=Limits(max_recorder_bytes=options.raw_limit),
        ) as pty:
            yield _Attachment(pty, pty.process, pty.resize)


class TerminalProcess:
    """Control a terminal child from the thread that opened it.

    Obtain a handle from :func:`open_terminal`. Use the context manager
    or call :meth:`close` to shut down the terminal and reap the child.
    """

    def __init__(
        self,
        args: tuple[str, ...],
        options: VT,
        cwd: str | None,
        env: dict[str, str] | None,
    ) -> None:
        self.args = args
        self._raw_limit = options.raw_limit
        self._controller = threading.current_thread()
        self._ready = threading.Event()
        self._worker = concurrent.futures.ThreadPoolExecutor(
            1, thread_name_prefix="libvt-terminal"
        )
        self._done = self._worker.submit(self._run, _attach(args, options, cwd, env))
        self._done.add_done_callback(lambda _: self._ready.set())
        try:
            self._ready.wait()
            if self._done.done():
                self._done.result()
        except BaseException:
            self._ready.wait()
            self._join()
            raise

    def _run(
        self, context: contextlib.AbstractAsyncContextManager[_Attachment]
    ) -> CompletedTerminal:
        loop_factory = (
            asyncio.ProactorEventLoop
            if sys.platform == "win32"
            else asyncio.SelectorEventLoop
        )
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            return runner.run(self._own(context))

    async def _own(
        self, context: contextlib.AbstractAsyncContextManager[_Attachment]
    ) -> CompletedTerminal:
        async with context as attachment:
            self._attachment = attachment
            self.pid = attachment.process.pid
            self._loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            self._ready.set()
            await self._stop.wait()
            eof = attachment.io.eof
        capture = self._capture()
        status = attachment.process.returncode
        if status is None:
            msg = "terminal closed before its child was reaped"
            raise RuntimeError(msg)
        return CompletedTerminal(
            capture.snapshot,
            capture.raw_tail,
            capture.raw_total,
            eof,
            self.args,
            status,
        )

    def _controller_only(self) -> None:
        if threading.current_thread() is not self._controller:
            msg = "use the terminal handle from its creating thread"
            raise RuntimeError(msg)

    def _block[T](
        self,
        function: collections.abc.Callable[
            [], collections.abc.Coroutine[None, None, T]
        ],
    ) -> T:
        self._controller_only()
        if self._done.done():
            self._done.result()
            msg = "terminal is closed"
            raise ValueError(msg)
        request = asyncio.run_coroutine_threadsafe(function(), self._loop)
        try:
            return request.result()
        except BaseException:
            request.cancel()
            raise

    def _call[T](self, function: collections.abc.Callable[[], T]) -> T:
        async def invoke() -> T:
            return function()

        return self._block(invoke)

    def _capture(self) -> Capture:
        term = self._attachment.io.terminal
        recorder = find_flight_recorder(term.recorder)
        if recorder is None:
            msg = "terminal recorder is missing"
            raise RuntimeError(msg)
        return Capture(
            term.committed,
            recorder.tail(self._raw_limit),
            recorder.total_bytes,
            self._attachment.io.eof,
        )

    def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
        """Return ``(snapshot(), frozenset())`` for :mod:`libvt.testing`."""
        return self.snapshot(), frozenset()

    def snapshot(self) -> Snapshot:
        """Return the last committed viewport."""
        if self._done.done():
            return self._done.result().snapshot
        return self._call(lambda: self._attachment.io.terminal.committed)

    def capture(self) -> Capture:
        """Return the viewport, raw tail, byte count, and EOF state."""
        if self._done.done():
            return self._done.result()
        return self._call(self._capture)

    def wait_for(
        self,
        predicate: str | collections.abc.Callable[[Snapshot], bool],
        *,
        timeout: float = 2.0,
    ) -> Snapshot:
        """Wait for visible text or a predicate on a committed frame.

        The reader thread calls predicates. Use the supplied snapshot inside
        a predicate. The underlying terminal wait raises
        :exc:`~libvt.exc.TerminalTimeoutError` on timeout or EOF.
        """
        return self._block(
            lambda: self._attachment.io.wait_for(predicate, timeout=timeout)
        )

    def send(self, data: bytes, /) -> None:
        """Queue raw input bytes for delivery to the terminal."""
        if not isinstance(data, bytes):
            msg = "send requires bytes"
            raise TypeError(msg)
        self._call(lambda: self._attachment.io.send(data))

    def send_key(self, chord: str, /) -> None:
        """Queue a key chord encoded for the current terminal input modes."""
        self._call(lambda: self._attachment.io.send_key(chord))

    def paste(self, text: str, /, *, sanitize: bool = False) -> None:
        """Queue text using the active terminal paste mode."""
        self._call(lambda: self._attachment.io.paste(text, sanitize=sanitize))

    def resize(self, *, rows: int, cols: int) -> None:
        """Resize both the native terminal and the libvt viewport."""
        _validate_size(rows, cols)
        self._call(lambda: self._attachment.resize(rows=rows, cols=cols))

    def poll(self) -> int | None:
        """Return the direct child's exit status, or ``None`` while it runs."""
        if self._done.done():
            return self._done.result().returncode
        return self._call(lambda: self._attachment.process.returncode)

    @property
    def returncode(self) -> int | None:
        """Return the direct child's exit status, or ``None`` while it runs."""
        return self.poll()

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the direct child to exit while continuing to drain output.

        On timeout, raise :exc:`TerminalTimeoutExpired` and keep the handle
        live for further interaction.
        """
        _validate_timeout(timeout)
        if self._done.done():
            return self._done.result().returncode

        return self._wait(self._attachment.process.wait, timeout, "process")

    def _wait[T](
        self,
        operation: collections.abc.Callable[
            [], collections.abc.Coroutine[None, None, T]
        ],
        timeout: float | None,
        phase: t.Literal["process", "eof"],
    ) -> T:
        async def wait_with_timeout() -> T:
            scope = asyncio.timeout(timeout)
            try:
                async with scope:
                    return await operation()
            except TimeoutError:
                if timeout is None or not scope.expired():
                    raise
                raise TerminalTimeoutExpired(
                    self.args, timeout, self._capture(), phase
                ) from None

        return self._block(wait_with_timeout)

    def wait_eof(self, timeout: float | None = None) -> Capture:
        """Wait for terminal output to end, including output from descendants.

        On timeout, raise :exc:`TerminalTimeoutExpired` and keep the handle
        live. A closed handle cannot wait for further output.
        """
        _validate_timeout(timeout)
        if self._done.done() and (capture := self._done.result()).eof:
            return capture

        async def wait_output() -> Capture:
            stream = self._attachment.io
            # The session waiter wakes for EOF even if no frame changed.
            # The outer wait owns the deadline, including an unbounded wait.
            await stream.wait_for(
                lambda _: stream.eof, timeout=sys.float_info.max, attach_note=False
            )
            return self._capture()

        return self._wait(wait_output, timeout, "eof")

    def kill(self) -> None:
        """Stop the direct child while keeping the terminal open."""

        def deliver() -> None:
            process = self._attachment.process
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()

        self._call(deliver)

    def _join(self) -> None:
        if not self._done.done():
            self._loop.call_soon_threadsafe(self._stop.set)
        self._worker.shutdown()

    def close(self) -> CompletedTerminal:
        """Shut down the terminal, reap the child, and return its final capture.

        Wait for :meth:`wait_eof` before closing when descendant output
        matters. Repeated calls return the same result. A POSIX descendant
        that ignores hangup can outlive the terminal after the direct
        child has exited.
        """
        self._controller_only()
        self._join()
        return self._done.result()

    def __enter__(self) -> t.Self:
        """Return the open handle."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close the native terminal and reap the child."""
        self.close()


def open_terminal(
    args: collections.abc.Sequence[str],
    *,
    vt: VT = VT(),
    cwd: str | os.PathLike[str] | None = None,
    env: collections.abc.Mapping[str, str] | None = None,
) -> TerminalProcess:
    """Start a child with a POSIX PTY or Windows pseudoconsole.

    Parameters
    ----------
    args : collections.abc.Sequence[str]
        Executable and arguments as a nonempty sequence, such as a list.
    vt : VT
        Terminal geometry and retention limits.
    cwd : str | os.PathLike[str] | None
        Child working directory. Defaults to the parent's directory.
    env : collections.abc.Mapping[str, str] | None
        Replacement child environment. Defaults to the parent's environment.
        POSIX supplies ``TERM=xterm-256color`` when missing.

    Returns
    -------
    TerminalProcess
        Open handle that owns merged output and must be closed.

    Raises
    ------
    NotImplementedError
        When native terminal allocation is unavailable.
    OSError
        When native terminal creation or child launch fails.
    ValueError
        When arguments contain invalid values.
    """
    if not isinstance(vt, VT):
        msg = "vt must be a VT configuration"
        raise TypeError(msg)
    if isinstance(args, str) or not isinstance(args, collections.abc.Sequence):
        msg = "args must be a nonempty sequence of strings"
        raise TypeError(msg)
    argv = tuple(args)
    if (
        not argv
        or not argv[0]
        or any(not isinstance(word, str) or "\0" in word for word in argv)
    ):
        msg = "args must contain an executable and NUL-free string arguments"
        raise ValueError(msg)
    path = os.fspath(cwd) if cwd is not None else None
    if path is not None and (not isinstance(path, str) or "\0" in path):
        msg = "cwd must be a text path without NUL"
        raise ValueError(msg)
    environment = None if env is None else dict(env)
    if environment is not None:
        for key, value in environment.items():
            if not isinstance(key, str) or not isinstance(value, str):
                msg = "env keys and values must be strings"
                raise TypeError(msg)
            if not key or "=" in key or "\0" in key or "\0" in value:
                msg = "invalid environment variable name or value"
                raise ValueError(msg)
        if sys.platform == "win32" and len({key.upper() for key in environment}) != len(
            environment
        ):
            msg = "duplicate case-insensitive Windows environment variables"
            raise ValueError(msg)
    if os.name not in ("nt", "posix"):
        msg = "terminal processes require POSIX or Windows"
        raise NotImplementedError(msg)
    return TerminalProcess(argv, vt, path, environment)


def run_terminal(
    args: collections.abc.Sequence[str],
    *,
    vt: VT = VT(),
    cwd: str | os.PathLike[str] | None = None,
    env: collections.abc.Mapping[str, str] | None = None,
    input: bytes | None = None,  # noqa: A002 - match subprocess.run
    timeout: float | None = None,
    check: bool = False,
) -> CompletedTerminal:
    """Run a command through a terminal and wait for exit and terminal EOF.

    Parameters
    ----------
    args : collections.abc.Sequence[str]
        Executable and arguments as a nonempty sequence, such as a list.
    vt : VT
        Terminal geometry and retention limits.
    cwd : str | os.PathLike[str] | None
        Child working directory. Defaults to the parent's directory.
    env : collections.abc.Mapping[str, str] | None
        Replacement child environment. Defaults to the parent's environment.
    input : bytes | None
        Bytes to queue after launch. Terminal input stays open.
    timeout : float | None
        Shared time budget after launch for child exit and terminal EOF.
        Native cleanup may take longer.
    check : bool
        Raise for a nonzero exit status.

    Returns
    -------
    CompletedTerminal
        Final terminal capture and direct child's status.

    Raises
    ------
    CalledTerminalError
        If *check* is true and the direct child returns a nonzero status.
    TerminalTimeoutExpired
        If the timeout expires. The terminal closes and reaps the direct
        child before raising. POSIX descendants that ignore hangup can
        outlive the terminal.
    """
    _validate_timeout(timeout)
    if input is not None and not isinstance(input, bytes):
        msg = "input must be bytes"
        raise TypeError(msg)
    child = open_terminal(args, vt=vt, cwd=cwd, env=env)
    deadline = None if timeout is None else time.monotonic() + timeout

    def remaining() -> float | None:
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    try:
        try:
            if input is not None:
                child.send(input)
            child.wait(remaining())
            child.wait_eof(remaining())
        finally:
            result = child.close()
    except TerminalTimeoutExpired as exc:
        assert timeout is not None
        raise TerminalTimeoutExpired(result.args, timeout, result, exc.phase) from None
    if check:
        result.check_returncode()
    return result
