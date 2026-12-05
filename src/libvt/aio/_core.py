"""Shared ``asyncio`` session base, protocols, and validation helpers."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import dataclasses
import errno
import math
import struct
import time
import typing as t

from libvt.config import Profile
from libvt.exc import TerminalTimeoutError
from libvt.input import (
    InputEvent,
    KeyEvent,
    MouseEvent,
    MouseTracker,
    PasteEvent,
    _encode_line_payload,
)
from libvt.modes import Mode
from libvt.recorder import find_flight_recorder
from libvt.snapshot import Snapshot
from libvt.terminal import StopOn, Terminal

type TtyMode = t.Literal["cooked", "cbreak", "raw"]

_PEER_EOF_ERRNOS = (
    errno.EIO,
    errno.EPIPE,
    errno.ENXIO,
    errno.ECONNRESET,
    errno.ECONNABORTED,
)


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

    def send_line(self, text: str, /, *, sanitize: bool = False) -> None:
        """Encode *text* as one line followed by Enter and enqueue atomically."""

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


def _write_aborted() -> OSError:
    message = "terminal session closed before queued writes drained"
    return OSError(errno.ECANCELED, message)


def _snapshot_matches(
    snapshot: Snapshot,
    predicate: collections.abc.Callable[[Snapshot], bool] | str,
) -> bool:
    if isinstance(predicate, str):
        return predicate in snapshot.unwrapped_text
    return predicate(snapshot)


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


def _noop_detach() -> None:
    pass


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


class _SessionCore:
    """Shared sync-timer, input-encoding, reply-sink, and ``wait_for`` base."""

    terminal: Terminal
    sync_timeout: float
    write_high_water: int
    max_write_buffer: int

    _eof_wait_reason: t.ClassVar[str]
    _closed_wait_reason: t.ClassVar[str]
    _timeout_target_label: t.ClassVar[str]

    def _init_session(
        self,
        *,
        terminal: Terminal,
        sync_timeout: float,
        write_high_water: int,
        max_write_buffer: int,
    ) -> None:
        self.terminal = terminal
        self.sync_timeout = sync_timeout
        self.write_high_water = write_high_water
        self.max_write_buffer = max_write_buffer
        self._mouse_tracker = MouseTracker()
        self._frame_event = asyncio.Event()
        self._frame_waits = _FrameWaits(self._frame_event)
        self._drain_event = asyncio.Event()
        self._drain_event.set()
        self._write_buffered_bytes: int = 0
        self._eof = False
        self._closed = False
        self._sync_started_at: float | None = None
        self._sync_gen_tracked: int | None = None
        self._sync_timer_handle: asyncio.TimerHandle | None = None
        self._sync_timer_gen: int | None = None
        self._last_committed_gen: int = terminal.committed_generation
        self._detach_reply_sink: collections.abc.Callable[[], None] = _noop_detach
        self._attach_reply_writer(flush_pending=False)

    def _attach_reply_writer(self, *, flush_pending: bool = True) -> None:
        if not self._is_reply_sink_open():
            return
        if self.terminal._on_reply_queued is None:
            self._detach_reply_sink = self.terminal._attach_reply_sink(
                self._flush_terminal_replies,
            )
        if (
            flush_pending
            and self.terminal._on_reply_queued == self._flush_terminal_replies
        ):
            self._flush_terminal_replies()

    def _is_wait_ended(self) -> bool:
        return self._eof or self._closed

    def _on_wait_matched(self) -> None:
        pass

    def _is_reply_sink_open(self) -> bool:
        raise NotImplementedError

    def _enqueue_outbound(
        self,
        data: collections.abc.Buffer,
        *,
        is_reply: bool = False,
    ) -> None:
        raise NotImplementedError

    def _sync_timer_loop(self) -> asyncio.AbstractEventLoop | None:
        raise NotImplementedError

    def _check_wait_error(self) -> None:
        raise NotImplementedError

    async def _wait_for_frame(self, wait_slice: float) -> None:
        raise NotImplementedError

    def _flush_terminal_replies(self) -> None:
        r"""Flush out-of-band :meth:`~libvt.terminal.Terminal.enqueue_reply` bytes.

        References
        ----------
        - `xterm Control Sequences — Manipulate Selection Data (OSC 52)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__

        Examples
        --------
        >>> import asyncio
        >>> from libvt.aio import AsyncTerminalStream, PtySession
        >>> hasattr(PtySession, "_flush_terminal_replies")
        True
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
        if self._closed or not self._is_reply_sink_open():
            return
        replies = self.terminal.drain_replies()
        if replies:
            self._enqueue_outbound(replies, is_reply=True)

    def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
        """Return ``(committed, frozenset())`` for :mod:`libvt.testing`."""
        return self.terminal.committed, frozenset()

    @property
    def eof(self) -> bool:
        """Return ``True`` once inbound terminal output reaches end-of-stream."""
        return self._eof

    @property
    def write_buffer_size(self) -> int:
        """Return number of outbound bytes currently buffered for writing.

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

    def send(self, data: collections.abc.Buffer | str, /) -> None:
        r"""Enqueue raw *data* bytes (or UTF-8 string) onto the outbound write queue.

        Parameters
        ----------
        data : collections.abc.Buffer | str
            Raw outbound bytes or text encoded as UTF-8.

        Raises
        ------
        RuntimeError
            If no outbound writer is attached.
        OSError
            If the outbound transport is closed or half-closed.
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
            self._enqueue_outbound(data.encode("utf-8"))
        else:
            self._enqueue_outbound(data)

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
            self._enqueue_outbound(encoded)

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

    def send_line(self, text: str, /, *, sanitize: bool = False) -> None:
        r"""Encode *text* as a single line followed by Enter and enqueue atomically.

        Respects DEC bracketed paste mode ``?2004`` and active keyboard encoding
        modes (such as Kitty ``REPORT_ALL_KEYS`` for Enter), enqueueing the line
        text and Enter as one atomic outbound write so the payload and Enter
        either fit together or fail together with :exc:`BufferError`.

        Embedded ``\r`` and ``\n`` are always rejected when *sanitize* is
        ``False``, even when ``?2004`` is active. When *text* is empty (or
        becomes empty after sanitization), only the encoded Enter key is sent.

        Parameters
        ----------
        text : str
            Single-line text to submit.
        sanitize : bool
            When ``False`` (default), raise :exc:`~libvt.exc.UnsafePasteError`
            on embedded line breaks or disallowed control/escape characters;
            when ``True``, strip them before encoding.

        Raises
        ------
        UnsafePasteError
            If *sanitize* is ``False`` and *text* contains ``\r``, ``\n``, or
            other disallowed control/escape characters.
        RuntimeError
            If no outbound writer is attached.
        OSError
            If the outbound transport is closed or half-closed.
        BufferError
            If buffered outbound bytes plus the combined line and Enter would
            exceed :attr:`max_write_buffer`; no partial bytes are queued.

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
        >>> async def _demo() -> tuple[bytes, bytes]:
        ...     w = _MemWriter()
        ...     async with AsyncTerminalStream(asyncio.StreamReader(), w) as s:
        ...         s.send_line("pear")
        ...         await s.drain()
        ...         plain = bytes(w.buf)
        ...         w.buf.clear()
        ...         s.terminal.feed(b"\x1b[?2004h")
        ...         s.send_line("pear")
        ...         await s.drain()
        ...         bracketed = bytes(w.buf)
        ...     return plain, bracketed
        >>> asyncio.run(_demo())
        (b'pear\r', b'\x1b[200~pear\x1b[201~\r')
        """
        paste_bytes = _encode_line_payload(
            text,
            bracketed=self.terminal.modes.is_set(Mode.BRACKETED_PASTE),
            sanitize=sanitize,
        )
        enter_bytes = self.terminal.encode(KeyEvent("enter"))
        self._enqueue_outbound(paste_bytes + enter_bytes)

    def _cancel_sync_timer(self) -> None:
        if self._sync_timer_handle is not None:
            self._sync_timer_handle.cancel()
            self._sync_timer_handle = None
        self._sync_timer_gen = None

    def _on_sync_timeout(self) -> None:
        self._sync_timer_handle = None
        self._sync_timer_gen = None
        self._update_sync_timer(time.monotonic())

    def _expire_sync_and_wake(self) -> None:
        self._cancel_sync_timer()
        self.terminal.expire_synchronized_output()
        self._sync_started_at = None
        self._sync_gen_tracked = None
        self._last_committed_gen = self.terminal.committed_generation
        self._frame_event.set()

    def _mark_eof(self) -> None:
        self._eof = True
        self._expire_sync_and_wake()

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
            elif self._sync_timer_gen != cur_gen:
                loop = self._sync_timer_loop()
                if loop is not None:
                    self._cancel_sync_timer()
                    delay = max(0.0, self._sync_started_at + self.sync_timeout - now)
                    with contextlib.suppress(RuntimeError):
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

    async def wait_for(
        self,
        predicate: collections.abc.Callable[[Snapshot], bool] | str,
        *,
        timeout: float = 2.0,
        attach_note: bool = True,
    ) -> Snapshot:
        r"""Wait until *predicate* matches :class:`~libvt.snapshot.Snapshot`.

        Parameters
        ----------
        predicate : collections.abc.Callable[[Snapshot], bool] | str
            Callable evaluated in the waiting task at read and synchronized
            frame boundaries, or a substring matched against
            :attr:`~libvt.snapshot.Snapshot.unwrapped_text` across soft-wrapped
            rows. Hard linebreaks remain ``"\n"``. Use a callable with
            :attr:`~libvt.snapshot.Snapshot.text` to match physical rows.
        timeout : float
            Maximum wait duration in seconds before raising
            :exc:`~libvt.exc.TerminalTimeoutError`.
        attach_note : bool
            When ``True`` (default), attach multi-line screen and flight
            recorder diagnostics via PEP 678 ``__notes__``.

        Returns
        -------
        Snapshot
            First matching :class:`~libvt.snapshot.Snapshot`.

        Raises
        ------
        TerminalTimeoutError
            If the session reaches EOF/close before matching or *timeout*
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
                self._check_wait_error()
                now = time.monotonic()
                if self.terminal.synchronized:
                    self._update_sync_timer(now)
                ended = self._is_wait_ended()
                snap = self.terminal.snapshot() if ended else self.terminal.committed
                match = self._frame_waits.match(waiter, snap)
                if match is not None:
                    self._on_wait_matched()
                    return match
                if ended:
                    reason = (
                        self._eof_wait_reason if self._eof else self._closed_wait_reason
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
                    msg = (
                        f"timed out after {timeout:.2f}s waiting for "
                        f"{self._timeout_target_label}"
                    )
                    raise _make_timeout_error(
                        self.terminal,
                        live,
                        msg,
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
                await self._wait_for_frame(wait_slice)
