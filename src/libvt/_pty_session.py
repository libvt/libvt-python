"""Async POSIX PTY context with synchronous, bounded input admission."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import os
import sys
import types
import typing as t
from collections import abc, deque

from . import session
from ._buffers import wire_bytes
from .backends import PosixPty, probe
from .config import _DEFAULT_CONFIG, Config, Limits, Policy, Profile, _count
from .errors import RequestExpired
from .events import ClipboardRead, Event
from .frame import CellPixels, Frame
from .input import InputEvent, Key, NewlineMode, Paste, Text
from .observation import Condition, _deadline, _duration
from .terminal import Terminal

if t.TYPE_CHECKING:
    from .aio import AsyncProcess

type TtyMode = t.Literal["cooked", "cbreak", "raw"]
type Encoding = t.Literal["utf-8", "latin-1"]
_DEFAULT_PTY_CELL = CellPixels(8, 16)


@t.runtime_checkable
class AsyncSession(t.Protocol):
    """A writable terminal session with asynchronous input and observations."""

    @property
    def frame(self) -> Frame:
        """Read the latest immutable published frame."""
        ...

    @property
    def eof(self) -> bool:
        """Report whether the transport reached end-of-stream."""
        ...

    async def send(self, data: abc.Buffer) -> None:
        """Queue raw bytes in wire order."""
        ...

    async def send_text(self, text: str) -> None:
        """Encode committed Unicode text and queue it as input."""
        ...

    async def send_event(self, event: InputEvent) -> None:
        """Encode and queue one event using the current terminal modes."""
        ...

    async def send_key(self, chord: str) -> None:
        """Queue a named key chord."""
        ...

    async def paste(
        self,
        text: str,
        *,
        sanitize: bool = False,
        newlines: NewlineMode = "preserve",
        allow_unbracketed_newlines: bool = False,
    ) -> None:
        """Queue one mode-aware paste."""
        ...

    async def send_line(self, text: str, *, sanitize: bool = False) -> None:
        """Admit the complete line and its Enter together."""
        ...

    async def resize(
        self,
        *,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
        reflow: bool | None = None,
    ) -> None:
        """Update terminal geometry in transport order."""
        ...

    async def drain(self, *, timeout: float | None = None) -> None:
        """Wait for queued writes to drain within any optional timeout."""
        ...

    async def wait_for(
        self,
        condition: Condition,
        *,
        timeout: float | None = 2,
        attach_note: bool = True,
    ) -> Frame:
        """Return the first matching published frame."""
        ...

    async def aclose(self) -> None:
        """Close the session and await resource cleanup."""
        ...

    async def __aenter__(self) -> t.Self:
        """Enter the asynchronous session context."""
        ...

    async def __aexit__(self, *exc: object) -> None:
        """Exit the asynchronous session context and close resources."""
        ...


class PtyOptions(t.TypedDict, total=False):
    """Launch options for the POSIX async context and its pytest factory."""

    rows: int
    cols: int
    cell_pixels: CellPixels | None
    scrollback: int
    env: abc.Mapping[str, str] | None
    cwd: str | os.PathLike[str] | None
    tty_mode: TtyMode
    python_executable: str | os.PathLike[str] | None
    profile: Profile
    policy: Policy
    limits: Limits
    encoding: Encoding
    record_events: bool
    sync_timeout: float | None
    write_high_water: int | None
    max_write_buffer: int


def _payload_cost(value: object) -> int:
    if isinstance(value, ClipboardRead):
        return _payload_cost(
            value._mime if value._mime is not None else value.selection
        )
    if isinstance(value, str):
        return len(value.encode("utf-8", "surrogatepass"))
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, (list, tuple)):
        return sum(map(_payload_cost, value))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return sum(
            _payload_cost(getattr(value, f.name)) for f in dataclasses.fields(value)
        )
    return 0


class _Events:
    def __init__(self, limits: Limits) -> None:
        self._limits = limits
        self._rows: deque[tuple[Event, int]] = deque()
        self._bytes = 0

    @staticmethod
    def _discard(event: Event) -> None:
        if isinstance(event, ClipboardRead):
            # A reset can expire the decision before the queue evicts it.
            with contextlib.suppress(RequestExpired):
                event.decline()

    def record(self, event: Event) -> None:
        cost = 64 + _payload_cost(event)
        if not self._limits.max_events or cost > self._limits.max_event_bytes:
            self._discard(event)
            return
        self._rows.append((event, cost))
        self._bytes += cost
        while (
            len(self._rows) > self._limits.max_events
            or self._bytes > self._limits.max_event_bytes
        ):
            prior, charge = self._rows.popleft()
            self._bytes -= charge
            self._discard(prior)

    def drain(self) -> tuple[Event, ...]:
        result = tuple(event for event, _ in self._rows)
        self._rows.clear()
        self._bytes = 0
        return result


class PtyTerminal:
    """Sample the owned terminal and drain events from before the first read."""

    __slots__ = ("_events", "_owner")

    def __init__(self, owner: session.Process, events: _Events) -> None:
        self._owner = owner
        self._events = events

    @property
    def frame(self) -> Frame:
        """Return the latest immutable publication from this child."""
        return self._owner.frame

    def working_frame(self) -> Frame:
        """Freeze the current display, including output held from publication."""
        with self._owner._cv:
            return self._owner._term.working_frame()

    @property
    def synchronized(self) -> bool:
        """Whether a guest synchronized-output hold is in effect."""
        with self._owner._cv:
            return self._owner._term.sync_hold is not None

    def _assertion_point(self) -> tuple[Frame, dict[int, int | None]]:
        return self._owner._assertion_point()

    def drain_events(self) -> tuple[Event, ...]:
        """Remove and return the events retained since the previous call."""
        with self._owner._cv:
            return self._events.drain()


class _AdoptedChild:
    """Route native pump requests to the loop that owns the supplied process."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.pid = process.pid
        self.loop: asyncio.AbstractEventLoop | None = None

    def exited(self) -> bool:
        return self.process.returncode is not None

    def wait(self) -> int:
        code = self.process.returncode
        if code is not None:
            return code
        assert self.loop is not None
        return asyncio.run_coroutine_threadsafe(self.process.wait(), self.loop).result()

    def _signal(self, action: abc.Callable[[], None]) -> None:
        assert self.loop is not None
        if self.process.returncode is not None:
            return

        async def deliver() -> None:
            if self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    action()

        asyncio.run_coroutine_threadsafe(deliver(), self.loop).result()

    async def stop(self) -> None:
        """Give the supplied process time to flush its terminal before forced exit."""
        if sys.platform == "win32":
            return
        import signal

        for signum in (signal.SIGHUP, signal.SIGTERM):
            if self.process.returncode is not None:
                return
            try:
                self.process.send_signal(signum)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(self.process.wait(), 0.2)
            except TimeoutError:
                continue
            return

    def terminate(self) -> None:
        self._signal(self.process.terminate)

    def kill(self) -> None:
        self._signal(self.process.kill)


def _watermarks(high: int | None, maximum: int) -> tuple[int, int]:
    maximum = _count(maximum, "max_write_buffer", positive=True)
    high = min(maximum, 65_536) if high is None else _count(high, "write_high_water")
    if high > maximum:
        msg = "write_high_water must not exceed max_write_buffer"
        raise ValueError(msg)
    return high, maximum


class _PtyChild:
    """Read status or signal the direct child through its native owner."""

    def __init__(self, owner: session.Process, handle: AsyncProcess) -> None:
        self._owner = owner
        self._handle = handle

    @property
    def pid(self) -> int:
        return self._owner.pid

    @property
    def returncode(self) -> int | None:
        return self._owner.returncode

    async def wait(self) -> int:
        return await self._handle.wait_exit()

    def terminate(self) -> None:
        self._owner.terminate()

    def kill(self) -> None:
        self._owner.kill()


class PtySession:
    """A POSIX child with synchronous input, resize and asynchronous waits."""

    def __init__(
        self,
        *,
        master_fd: int,
        process: asyncio.subprocess.Process,
        terminal: Terminal,
        sync_timeout: float | None = 1,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
    ) -> None:
        """Adopt a PTY master and process. Start reading on entry or with start()."""
        if os.name != "posix":
            msg = "adopting a PTY requires POSIX"
            raise NotImplementedError(msg)
        from ._posix import Channel

        high, maximum = _watermarks(write_high_water, max_write_buffer)
        _duration(sync_timeout, "sync_timeout")
        if isinstance(master_fd, bool) or not isinstance(master_fd, int):
            msg = "master_fd must be an integer file descriptor"
            raise TypeError(msg)
        os.fstat(master_fd)
        if not os.isatty(master_fd):
            msg = "master_fd must refer to a POSIX terminal"
            raise OSError(errno.ENOTTY, msg)
        native = _AdoptedChild(process)
        info = probe(PosixPty())
        events = _Events(terminal._config.limits)
        with terminal._pubs.condition:
            if (
                terminal._request_owner is not None
                or terminal._reply_listener is not None
            ):
                msg = "this terminal already has a session owner"
                raise ValueError(msg)
            initial_callback = terminal._on_event
            os.set_blocking(master_fd, False)
            channel = Channel.from_master(master_fd, native)
            owner = session.Process(
                terminal,
                channel,
                info,
                session.Source("posix-master", info.name, None),
                sync_timeout,
                input_discipline=channel.admit_input,
            )
        owner._input_limit = maximum
        self._bind(owner, events, high, maximum)
        self.process = process

        def start(loop: asyncio.AbstractEventLoop) -> None:
            native.loop = loop
            owner._start()

        def release() -> None:
            with terminal._pubs.condition:
                terminal._on_event = initial_callback
                terminal._request_owner = None

        self._start_pending = start
        self._stop_child = native.stop
        self._release_terminal = release

    @classmethod
    def _from_process(
        cls,
        owner: session.Process,
        events: _Events,
        high: int,
        maximum: int,
        stop_group: abc.Callable[[], None],
    ) -> t.Self:
        result = cls.__new__(cls)
        result._bind(owner, events, high, maximum)
        result._stop_child = lambda: asyncio.to_thread(stop_group)
        return result

    def _bind(
        self, owner: session.Process, events: _Events, high: int, maximum: int
    ) -> None:
        from .aio import AsyncProcess

        self._owner = owner
        self._handle = AsyncProcess(owner)
        self._closing = False
        self._closed_before_eof = False
        self._start_pending: abc.Callable[[asyncio.AbstractEventLoop], None] | None = (
            None
        )
        self._stop_child: abc.Callable[[], abc.Awaitable[None]]
        self._release_terminal: abc.Callable[[], None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self.process: _PtyChild | asyncio.subprocess.Process = _PtyChild(
            owner, self._handle
        )
        self._terminal = PtyTerminal(owner, events)
        self.write_high_water = high
        self.max_write_buffer = maximum

    def start(self) -> None:
        """Activate a prepared PTY after observers have registered."""
        if self._closing:
            msg = "PTY session is closing"
            raise OSError(errno.EBADF, msg)
        self._activate()

    def _activate(self) -> None:
        if self._start_pending is not None:
            loop = asyncio.get_running_loop()
            start, self._start_pending = self._start_pending, None
            start(loop)

    async def __aenter__(self) -> t.Self:
        """Start the owned PTY pumps and enter this session."""
        self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Wait for owned shutdown and close the transferred master."""
        await self.aclose()

    @property
    def terminal(self) -> PtyTerminal:
        """Read the published display, sample held output or drain recorded events."""
        return self._terminal

    @property
    def frame(self) -> Frame:
        """Read this child's latest immutable publication."""
        return self._owner.frame

    @property
    def eof(self) -> bool:
        """Whether the native master has delivered EOF."""
        return self._owner.eof

    @property
    def returncode(self) -> int | None:
        """Direct-child status once observed."""
        return self.process.returncode

    @property
    def closed_before_eof(self) -> bool:
        """Whether this session shut down without an observed peer EOF."""
        return self._closed_before_eof

    @property
    def write_buffer_size(self) -> int:
        """Queued input and reply bytes awaiting native acceptance."""
        with self._owner._cv:
            return self._owner._queued

    def _submit(self, value: session._Submission) -> None:
        self.start()
        owner = self._owner
        with owner._cv:
            if self._closing or owner._closed:
                msg = "PTY session is closing"
                raise OSError(errno.EBADF, msg)
            owner._check_write()
            data = owner._admit(value, owner._queued, immediate=True)
            if data:
                owner._enqueue(data, is_input=True)

    async def send(self, data: abc.Buffer) -> None:
        """Queue a copied byte buffer immediately."""
        self._submit(wire_bytes(data))

    async def send_text(self, text: str) -> None:
        """Submit committed Unicode text as a single input operation."""
        await self.send_event(Text(text))

    async def send_event(self, event: InputEvent) -> None:
        """Encode input using the live terminal modes."""
        self._submit(event)

    async def send_key(self, chord: str) -> None:
        """Queue one named key chord."""
        await self.send_event(Key.parse(chord))

    async def paste(
        self,
        text: str,
        *,
        sanitize: bool = False,
        newlines: NewlineMode = "preserve",
        allow_unbracketed_newlines: bool = False,
    ) -> None:
        """Queue a single mode-aware paste."""
        await self.send_event(
            Paste(text, sanitize, newlines, allow_unbracketed_newlines)
        )

    async def send_line(self, text: str, *, sanitize: bool = False) -> None:
        """Queue one line and its encoded Enter together."""
        self._submit(session._line(text, sanitize))

    async def resize(
        self,
        *,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
        reflow: bool | None = None,
    ) -> None:
        """Update the native window and the owned terminal in order."""
        from .aio import _run_on_reader

        self.start()
        await _run_on_reader(
            self._owner,
            lambda: self._owner._apply_host_resize(rows, cols, cell_pixels, reflow),
        )

    async def drain(self, *, timeout: float | None = None) -> None:
        """Wait until the transport queue reaches its configured high-water mark."""

        def ready() -> bool:
            if self._closing or self._owner._closed:
                if self._owner._written >= self._owner._admitted:
                    return True
                if self._owner._closed and not self._owner._releasing:
                    msg = "PTY session closed before queued writes finished"
                    raise OSError(errno.ECANCELED, msg)
                return False
            return self._owner._drained(self._owner._admitted - self.write_high_water)

        await self._handle._wait_state(
            ready,
            deadline=_deadline(timeout),
            on_timeout=lambda: self._owner._drain_timeout(timeout),
        )

    async def wait_for(
        self,
        condition: Condition,
        *,
        timeout: float | None = 2,
        attach_note: bool = True,
    ) -> Frame:
        """Return the first published frame satisfying the condition."""
        return await self._handle.wait_for(
            condition, timeout=timeout, attach_note=attach_note
        )

    async def aclose(self) -> None:
        """Reap the child and close its terminal, including during cancellation."""
        from .aio import _join_owner

        if self._close_task is None:
            with self._owner._cv:
                self._closing = True
                self._closed_before_eof = not self._owner.eof
                self._owner._notify_state()
            self._close_task = asyncio.create_task(self._finish())
        await _join_owner(self._close_task)

    async def _finish(self) -> None:
        try:
            try:
                self._activate()
                await self._stop_child()
            finally:
                await self._handle.aclose()
            await self._handle.wait_exit()
        finally:
            if self._release_terminal is not None:
                self._release_terminal()


def open_pty(
    argv: session.Argv, /, **options: t.Unpack[PtyOptions]
) -> contextlib.AbstractAsyncContextManager[PtySession]:
    """Open a POSIX terminal on async entry and reap the child on context exit.

    Parameters
    ----------
    argv
        Command and arguments executed in the child PTY.
    **options
        PTY geometry, tty mode, encoding, and buffer options defined by
        :class:`PtyOptions`.

    Returns
    -------
    contextlib.AbstractAsyncContextManager[PtySession]
        Async context manager yielding the live :class:`PtySession`.
    """
    return _open_pty(argv, None, **options)


@contextlib.asynccontextmanager
async def _open_pty(
    argv: session.Argv,
    before_start: abc.Callable[[session.Process], None] | None,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = _DEFAULT_PTY_CELL,
    scrollback: int = 2_000,
    env: abc.Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    tty_mode: TtyMode = "cooked",
    python_executable: str | os.PathLike[str] | None = None,
    profile: Profile = _DEFAULT_CONFIG.profile,
    policy: Policy = _DEFAULT_CONFIG.policy,
    limits: Limits = _DEFAULT_CONFIG.limits,
    encoding: Encoding = "utf-8",
    record_events: bool = False,
    sync_timeout: float | None = 1,
    write_high_water: int | None = None,
    max_write_buffer: int = 16_777_216,
) -> abc.AsyncGenerator[PtySession]:
    from .aio import _entered_process

    if os.name != "posix":
        msg = "open_pty requires a POSIX terminal"
        raise NotImplementedError(msg)
    if tty_mode not in ("raw", "cooked", "cbreak"):
        msg = f"invalid tty_mode: {tty_mode!r}"
        raise ValueError(msg)
    high, maximum = _watermarks(write_high_water, max_write_buffer)
    if python_executable is None and (
        not sys.executable or getattr(sys, "frozen", False)
    ):
        msg = "open_pty requires python_executable in a frozen or embedded runtime"
        raise RuntimeError(msg)
    config = Config(
        scrollback=scrollback,
        profile=profile,
        policy=policy,
        limits=limits,
        encoding=encoding,
    )
    from ._posix import ProcessGroup

    events = _Events(limits)
    group = ProcessGroup()

    def prepare(owner: session.Process) -> None:
        group.bind(owner.pid)
        owner._input_limit = maximum
        if before_start is not None:
            before_start(owner)

    launch = session._spawn(
        argv,
        rows=rows,
        cols=cols,
        cell_pixels=cell_pixels,
        cwd=cwd,
        env=env,
        config=config,
        backend=PosixPty(mode=tty_mode, python_executable=python_executable),
        sync_timeout=sync_timeout,
        on_event=events.record if record_events else None,
        _before_start=prepare,
    )
    with contextlib.closing(group):
        async with _entered_process(launch) as child:
            handle = PtySession._from_process(child, events, high, maximum, group.stop)
            try:
                yield handle
            finally:
                await handle.aclose()
