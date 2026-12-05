"""Drive a child through a terminal from synchronous Python."""

from __future__ import annotations

import asyncio
import atexit
import collections.abc
import contextlib
import errno
import math
import os
import subprocess
import sys
import threading
import time
import typing as t
import warnings
import weakref
from dataclasses import dataclass

from libvt._util import _byte_view
from libvt.aio import AsyncSession, open_pty
from libvt.config import Limits
from libvt.exc import LibVtError
from libvt.input import InputEvent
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

_INPUT_CHUNK_BYTES = 65_536

_owners_lock = threading.Lock()
_active_owners: set[_TerminalOwner] = set()


def _close_active_owners() -> None:
    with _owners_lock:
        owners = tuple(_active_owners)
    for owner in owners:
        with owner._state_lock:
            already_closing = owner._closing
        if not already_closing:
            warnings.warn(
                f"unclosed TerminalProcess for {owner.args!r}",
                ResourceWarning,
                stacklevel=2,
            )
        with contextlib.suppress(BaseException):
            owner.close(timeout=5.0)


atexit.register(_close_active_owners)


def _validate_size(rows: int, cols: int) -> None:
    for name, value in (("rows", rows), ("cols", cols)):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= 32767
        ):
            msg = f"{name} must be an integer from 1 to 32767"
            raise ValueError(msg)


def _validate_timeout(timeout: float | None) -> None:
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        msg = "timeout must be finite and nonnegative"
        raise ValueError(msg)


def _copy_buffer(data: collections.abc.Buffer, *, name: str) -> bytes:
    if isinstance(data, bytes):
        return data
    try:
        with _byte_view(data) as view:
            return view.tobytes()
    except TypeError as exc:
        msg = f"{name} requires a bytes-like buffer"
        raise TypeError(msg) from exc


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
        if (
            isinstance(self.scrollback, bool)
            or not isinstance(self.scrollback, int)
            or self.scrollback < 0
        ):
            msg = "scrollback must be a nonnegative integer"
            raise ValueError(msg)
        if (
            isinstance(self.raw_limit, bool)
            or not isinstance(self.raw_limit, int)
            or self.raw_limit < 0
        ):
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


class CalledTerminalError(LibVtError, subprocess.CalledProcessError):
    """Raised when a terminal child exits with a nonzero status.

    Attributes
    ----------
    result : CompletedTerminal
        Final terminal capture and exit status for the failed process.
    """

    result: CompletedTerminal

    def __init__(self, result: CompletedTerminal) -> None:
        super().__init__(result.returncode, result.args, output=result.raw_tail)
        self.result = result


class TerminalTimeoutExpired(  # noqa: N818 - match subprocess.TimeoutExpired
    LibVtError, subprocess.TimeoutExpired
):
    """Raised when waiting for child exit, terminal EOF, or outbound drain expires.

    Attributes
    ----------
    capture : Capture
        Bounded capture observed at timeout (or final :class:`CompletedTerminal`
        when raised by :func:`run_terminal`).
    phase : Literal["process", "eof", "drain"]
        Wait stage whose deadline expired.
    """

    capture: Capture
    phase: t.Literal["process", "eof", "drain"]

    def __init__(
        self,
        args: tuple[str, ...],
        timeout: float,
        capture: Capture,
        phase: t.Literal["process", "eof", "drain"],
    ) -> None:
        super().__init__(args, timeout, output=capture.raw_tail)
        self.capture = capture
        self.phase = phase

    def __str__(self) -> str:
        """Include the timed-out phase alongside the base timeout description."""
        return f"{super().__str__()} (phase={self.phase})"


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
            write_high_water=0,
            limits=Limits(max_recorder_bytes=options.raw_limit),
        ) as pty:
            yield _Attachment(pty, pty.process, pty.resize)


class _TerminalOwner:
    """Background event-loop owner decoupled from :class:`TerminalProcess` for GC."""

    def __init__(
        self,
        args: tuple[str, ...],
        options: VT,
        cwd: str | None,
        env: dict[str, str] | None,
    ) -> None:
        self.args = args
        self.pid = -1
        self._raw_limit = options.raw_limit
        self._ready = threading.Event()
        self._done = threading.Event()
        self._state_lock = threading.Lock()
        self._closing = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._attachment: _Attachment | None = None
        self._result: CompletedTerminal | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            args=(_attach(args, options, cwd, env),),
            name="libvt-terminal",
            daemon=True,
        )
        with _owners_lock:
            _active_owners.add(self)
        try:
            self._thread.start()
        except BaseException:
            with _owners_lock:
                _active_owners.discard(self)
            raise
        try:
            self._ready.wait()
            if self._done.is_set():
                self.result()
        except BaseException:
            self._ready.wait()
            self.close()
            raise

    @property
    def is_done(self) -> bool:
        return self._done.is_set()

    def result(self) -> CompletedTerminal:
        self._done.wait()
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result

    def _run(
        self, context: contextlib.AbstractAsyncContextManager[_Attachment]
    ) -> None:
        loop_factory = (
            asyncio.ProactorEventLoop
            if sys.platform == "win32"
            else asyncio.SelectorEventLoop
        )
        try:
            with asyncio.Runner(loop_factory=loop_factory) as runner:
                self._result = runner.run(self._own(context))
        except BaseException as exc:  # noqa: BLE001 - relay worker exception to caller
            self._error = exc
        finally:
            with self._state_lock:
                self._closing = True
                self._loop = None
                self._stop = None
            self._done.set()
            self._ready.set()
            with _owners_lock:
                _active_owners.discard(self)

    async def _own(
        self, context: contextlib.AbstractAsyncContextManager[_Attachment]
    ) -> CompletedTerminal:
        async with context as attachment:
            with self._state_lock:
                self._attachment = attachment
                self.pid = attachment.process.pid
                self._loop = asyncio.get_running_loop()
                self._stop = asyncio.Event()
                if self._closing:
                    self._stop.set()
            self._ready.set()
            await self._stop.wait()
            eof = attachment.io.eof
        capture = self.capture_in_loop()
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

    def capture_in_loop(self) -> Capture:
        attachment = self._attachment
        if attachment is None:
            msg = "terminal is not attached"
            raise RuntimeError(msg)
        term = attachment.io.terminal
        recorder = find_flight_recorder(term.recorder)
        if recorder is None:
            msg = "terminal recorder is missing"
            raise RuntimeError(msg)
        return Capture(
            term.committed,
            recorder.tail(self._raw_limit),
            recorder.total_bytes,
            attachment.io.eof,
        )

    def submit[T](
        self,
        function: collections.abc.Callable[
            [], collections.abc.Coroutine[None, None, T]
        ],
    ) -> T:
        with self._state_lock:
            if self._closing or self._done.is_set() or self._loop is None:
                closed = True
                loop = None
            else:
                closed = False
                loop = self._loop
        if closed:
            if self._done.is_set():
                self.result()
            msg = "terminal is closed"
            raise ValueError(msg)
        assert loop is not None
        coro = function()
        try:
            request = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as exc:
            coro.close()
            msg = "terminal is closed"
            raise ValueError(msg) from exc
        try:
            return request.result()
        except BufferError as exc:
            text = str(exc)
            for marker in ("await session.drain()", "await stream.drain()"):
                if marker in text:
                    raise BufferError(text.replace(marker, "call drain()")) from exc
            raise
        except BaseException:
            request.cancel()
            raise

    def close(self, *, timeout: float | None = None) -> None:
        with self._state_lock:
            self._closing = True
            loop = self._loop
            stop = self._stop
        if loop is not None and stop is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(stop.set)
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)
        with _owners_lock:
            _active_owners.discard(self)


def _finalize_owner(owner: _TerminalOwner) -> None:
    if owner.is_done:
        return
    warnings.warn(
        f"unclosed TerminalProcess for {owner.args!r}",
        ResourceWarning,
        stacklevel=2,
    )
    with contextlib.suppress(BaseException):
        owner.close(timeout=5.0)


class TerminalProcess:
    """Control a terminal child from the thread that opened it.

    Obtain a handle from :func:`open_terminal`. Use the context manager
    or call :meth:`close` to shut down the terminal and reap the child.

    Attributes
    ----------
    args : tuple[str, ...]
        Normalized command sequence launched in the terminal.
    pid : int
        Process identifier of the direct child process.
    """

    args: tuple[str, ...]
    pid: int

    def __init__(
        self,
        args: tuple[str, ...],
        options: VT,
        cwd: str | None,
        env: dict[str, str] | None,
    ) -> None:
        self.args = args
        self._controller = threading.current_thread()
        self._owner = _TerminalOwner(args, options, cwd, env)
        self.pid = self._owner.pid
        self._finalizer = weakref.finalize(self, _finalize_owner, self._owner)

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
        return self._owner.submit(function)

    def _call[T](self, function: collections.abc.Callable[[], T]) -> T:
        async def invoke() -> T:
            return function()

        return self._block(invoke)

    @property
    def _attachment(self) -> _Attachment:
        attachment = self._owner._attachment
        if attachment is None:
            msg = "terminal is not attached"
            raise RuntimeError(msg)
        return attachment

    def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
        """Return ``(snapshot(), frozenset())`` for :mod:`libvt.testing`."""
        return self.snapshot(), frozenset()

    def snapshot(self) -> Snapshot:
        """Return the last committed viewport (safe before and after :meth:`close`)."""
        self._controller_only()
        if self._owner.is_done:
            return self._owner.result().snapshot
        return self._call(lambda: self._attachment.io.terminal.committed)

    def capture(self) -> Capture:
        """Return the viewport, raw tail, byte count, and EOF state."""
        self._controller_only()
        if self._owner.is_done:
            return self._owner.result()
        return self._call(self._owner.capture_in_loop)

    def wait_for(
        self,
        predicate: str | collections.abc.Callable[[Snapshot], bool],
        *,
        timeout: float = 2.0,
    ) -> Snapshot:
        """Wait for visible text or a predicate on a committed frame.

        A string *predicate* matches against
        :attr:`~libvt.snapshot.Snapshot.unwrapped_text`. A callable *predicate*
        runs on the reader thread and must inspect only the supplied
        :class:`~libvt.snapshot.Snapshot` without calling methods on this
        handle.

        Parameters
        ----------
        predicate : str | Callable[[Snapshot], bool]
            Substring to match or callable evaluated against each committed
            frame.
        timeout : float, optional
            Maximum wait time in seconds (default ``2.0``).

        Returns
        -------
        Snapshot
            First committed frame satisfying *predicate*.

        Raises
        ------
        libvt.exc.TerminalTimeoutError
            If the deadline expires or the terminal reaches EOF before
            *predicate* matches.
        ValueError
            If the handle is already closed.
        RuntimeError
            If called from a thread other than the handle's creating thread.
        """
        return self._block(
            lambda: self._attachment.io.wait_for(predicate, timeout=timeout)
        )

    def send(self, data: collections.abc.Buffer, /) -> None:
        """Queue raw input bytes for delivery to the terminal.

        Raises
        ------
        TypeError
            If *data* does not implement the bytes-like buffer protocol.
        BufferError
            If the outbound write queue exceeds its limit; call :meth:`drain`.
        ValueError
            If the handle is closed.
        """
        payload = _copy_buffer(data, name="send")
        self._call(lambda: self._attachment.io.send(payload))

    def send_event(self, event: InputEvent, /) -> None:
        """Encode and queue a structured input event for current terminal modes.

        Raises
        ------
        ValueError
            If the handle is closed.
        """
        self._call(lambda: self._attachment.io.send_event(event))

    def send_key(self, chord: str, /) -> None:
        """Queue a key chord encoded for the current terminal input modes.

        Raises
        ------
        ValueError
            If *chord* is invalid or the handle is closed.
        """
        self._call(lambda: self._attachment.io.send_key(chord))

    def paste(self, text: str, /, *, sanitize: bool = False) -> None:
        """Queue text using the active terminal paste mode.

        Raises
        ------
        libvt.exc.UnsafePasteError
            If *text* contains unsafe control bytes and *sanitize* is false.
        ValueError
            If the handle is closed.
        """
        self._call(lambda: self._attachment.io.paste(text, sanitize=sanitize))

    def send_line(self, text: str, /, *, sanitize: bool = False) -> None:
        r"""Queue single-line *text* and Enter atomically for active terminal modes.

        Respects DEC bracketed paste ``?2004`` and active keyboard modes while
        rejecting embedded ``\r`` / ``\n`` and unsafe controls unless
        *sanitize* is ``True``. Empty (or sanitized-empty) input sends only the
        encoded Enter key.

        Raises
        ------
        libvt.exc.UnsafePasteError
            If *text* contains line breaks or unsafe controls and *sanitize* is
            false.
        BufferError
            If the outbound write queue cannot fit the full line and Enter;
            call :meth:`drain`. No partial bytes are queued.
        ValueError
            If the handle is closed.
        """
        self._call(lambda: self._attachment.io.send_line(text, sanitize=sanitize))

    def drain(self, timeout: float | None = None) -> None:
        """Wait until queued outbound input bytes are written to the terminal.

        Raises
        ------
        TerminalTimeoutExpired
            If *timeout* expires before the outbound buffer drains
            (``phase="drain"``). The handle stays live.
        ValueError
            If *timeout* is invalid or the handle is closed.
        """
        _validate_timeout(timeout)
        self._wait(self._attachment.io.drain, timeout, "drain")

    def resize(self, *, rows: int, cols: int) -> None:
        """Resize both the native terminal and the libvt viewport.

        Raises
        ------
        ValueError
            If *rows* or *cols* is outside ``1..32767`` or the handle is closed.
        """
        _validate_size(rows, cols)
        self._call(lambda: self._attachment.resize(rows=rows, cols=cols))

    def poll(self) -> int | None:
        """Return the direct child's exit status, or ``None`` while it runs."""
        self._controller_only()
        if self._owner.is_done:
            return self._owner.result().returncode
        return self._call(lambda: self._attachment.process.returncode)

    @property
    def returncode(self) -> int | None:
        """Return the direct child's exit status, or ``None`` while it runs."""
        return self.poll()

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the direct child to exit while continuing to drain output.

        On timeout, raise :exc:`TerminalTimeoutExpired` (``phase="process"``)
        and keep the handle live for further interaction. Safe after
        :meth:`close`, returning the final exit status.
        """
        _validate_timeout(timeout)
        self._controller_only()
        if self._owner.is_done:
            return self._owner.result().returncode

        return self._wait(self._attachment.process.wait, timeout, "process")

    def _wait[T](
        self,
        operation: collections.abc.Callable[
            [], collections.abc.Coroutine[None, None, T]
        ],
        timeout: float | None,
        phase: t.Literal["process", "eof", "drain"],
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
                    self.args, timeout, self._owner.capture_in_loop(), phase
                ) from None

        return self._block(wait_with_timeout)

    def wait_eof(self, timeout: float | None = None) -> Capture:
        """Wait for terminal output to end, including output from descendants.

        On timeout, raise :exc:`TerminalTimeoutExpired` (``phase="eof"``) and
        keep the handle live. A closed handle returns its final capture if EOF
        was already observed; otherwise it raises :exc:`ValueError`.
        """
        _validate_timeout(timeout)
        self._controller_only()
        if self._owner.is_done and (capture := self._owner.result()).eof:
            return capture

        async def wait_output() -> Capture:
            stream = self._attachment.io
            # The session waiter wakes for EOF even if no frame changed.
            # The outer wait owns the deadline, including an unbounded wait.
            await stream.wait_for(
                lambda _: stream.eof, timeout=sys.float_info.max, attach_note=False
            )
            return self._owner.capture_in_loop()

        return self._wait(wait_output, timeout, "eof")

    def kill(self) -> None:
        """Stop the direct child while keeping the terminal open.

        No-op if the direct child has already exited. Raises :exc:`ValueError`
        after :meth:`close`.
        """

        def deliver() -> None:
            process = self._attachment.process
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()

        self._call(deliver)

    def close(self) -> CompletedTerminal:
        """Shut down the terminal, reap the child, and return its final capture.

        Wait for :meth:`wait_eof` before closing when descendant output
        matters. Repeated calls return the same result. A POSIX descendant
        that ignores hangup can outlive the terminal after the direct
        child has exited.
        """
        self._controller_only()
        self._finalizer.detach()
        self._owner.close()
        return self._owner.result()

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
    TypeError
        When *vt*, *args*, *cwd*, or *env* has an unsupported type.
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
    if isinstance(args, (str, bytes, bytearray)) or not isinstance(
        args, collections.abc.Sequence
    ):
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
    if path is not None:
        if not isinstance(path, str):
            msg = "cwd must be a string path"
            raise TypeError(msg)
        if "\0" in path:
            msg = "cwd must be a text path without NUL"
            raise ValueError(msg)
    if env is not None and not isinstance(env, collections.abc.Mapping):
        msg = "env must be a mapping of string keys and values"
        raise TypeError(msg)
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
    input: collections.abc.Buffer | None = None,  # noqa: A002 - match subprocess.run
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
    input : collections.abc.Buffer | None
        Bytes-like input to queue after launch. Terminal input stays open.
    timeout : float | None
        Shared time budget after launch for input drain, child exit, and
        terminal EOF. Native cleanup may take longer.
    check : bool
        Raise for a nonzero exit status.

    Returns
    -------
    CompletedTerminal
        Final terminal capture and direct child's status.

    Raises
    ------
    TypeError
        When *input*, *vt*, *args*, *cwd*, or *env* has an unsupported type.
    CalledTerminalError
        If *check* is true and the direct child returns a nonzero status.
    TerminalTimeoutExpired
        If the timeout expires. The terminal closes and reaps the direct
        child before raising. POSIX descendants that ignore hangup can
        outlive the terminal.
    """
    _validate_timeout(timeout)
    payload = None if input is None else _copy_buffer(input, name="input")
    child = open_terminal(args, vt=vt, cwd=cwd, env=env)
    deadline = None if timeout is None else time.monotonic() + timeout

    def remaining() -> float | None:
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    try:
        try:
            if payload is not None:
                try:
                    for offset in range(0, len(payload), _INPUT_CHUNK_BYTES):
                        child.send(payload[offset : offset + _INPUT_CHUNK_BYTES])
                        if offset + _INPUT_CHUNK_BYTES < len(payload):
                            child.drain(remaining())
                except BrokenPipeError:
                    pass
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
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
