"""Owned native sessions with ordered input and independent output/exit pumps."""

from __future__ import annotations

import collections
import contextlib
import errno
import os
import sys
import threading
import time
import types
import typing as t
import warnings
import weakref
from collections import abc
from dataclasses import dataclass

from . import events
from ._buffers import accepted_prefix, wire_bytes
from ._clipboard import Decision
from .backends import (
    Backend,
    BackendInfo,
    ConPty,
    Feature,
    PosixPty,
    _copy_environment,
    probe,
)
from .config import _DEFAULT_CONFIG, Config, Theme, _count
from .errors import (
    BackendError,
    ClosedSession,
    EndOfStream,
    ProcessFailed,
    RequestExpired,
    RunTimeout,
    UnsafePasteError,
    UnsupportedFeature,
    WaitTimeout,
)
from .frame import CellPixels, Changes, Frame, Revision, Size
from .input import (
    InputEvent,
    InputState,
    Key,
    Mouse,
    MouseTracker,
    NewlineMode,
    Paste,
    Text,
    _paste_content,
)
from .observation import (
    Condition,
    Observer,
    View,
    _deadline,
    _duration,
    _wait_condition,
    matches,
)
from .recorder import FlightRecorder, _describe_flight_recorder
from .terminal import HoldToken, Terminal

if t.TYPE_CHECKING:
    from .recording import Recording


type Argv = abc.Sequence[str | os.PathLike[str]]


class _Line(tuple[InputEvent, ...]):
    """One buffered line ending with Enter, encoded when the owner admits it."""


type _Submission = bytes | InputEvent | _Line
_MAX_PENDING_INPUT = 8_388_608
_WAITER_TURN = 0.05


def _line(text: str, sanitize: bool) -> _Line:
    if "\n" in text or "\r" in text:
        msg = "single input line contains an embedded line break"
        raise UnsafePasteError(msg)
    clean = _paste_content(text, sanitize)

    enter = Key("enter")
    return _Line((Text(clean), enter) if clean else (enter,))


class SpawnOptions(t.TypedDict, total=False):
    """Keyword options for blocking and asynchronous native launch."""

    rows: int
    cols: int
    cell_pixels: CellPixels | None
    config: Config
    backend: Backend | None
    cwd: str | os.PathLike[str] | None
    env: abc.Mapping[str, str] | None
    on_event: abc.Callable[[events.Event], None] | None
    sync_timeout: float | None
    raw_limit: int


class RunOptions(SpawnOptions, total=False):
    """One-shot input, deadline and process status policy."""

    input: abc.Buffer | str | None
    timeout: float | None
    check: bool


@dataclass(frozen=True, slots=True)
class Source:
    """Identifies the captured transport, native backend and advertised TERM."""

    kind: str
    backend: str | None
    term: str | None


@dataclass(frozen=True, slots=True)
class Capture:
    """A final or in-progress publication with a bounded transport byte tail."""

    frame: Frame
    source: Source
    raw_tail: bytes
    raw_total: int
    truncated: bool
    end_reason: str
    eof: bool


@dataclass(frozen=True, slots=True)
class InputDelivery:
    """Count supplied wire bytes accepted by the transport during a one-shot run."""

    requested_bytes: int
    accepted_bytes: int

    @property
    def complete(self) -> bool:
        """Whether every supplied byte reached the native write boundary."""
        return self.requested_bytes == self.accepted_bytes


@dataclass(frozen=True, slots=True)
class Completed:
    """Direct-child status and the final output capture for one command."""

    args: tuple[str, ...]
    returncode: int
    frame: Frame
    capture: Capture
    input_delivery: InputDelivery | None = None

    def check_returncode(self) -> None:
        """Raise ProcessFailed with this completed result for a nonzero status."""
        if self.returncode:
            raise ProcessFailed(self)


class _Channel(t.Protocol):
    pid: int

    def read(self, timeout: float | None = None) -> bytes | None: ...
    def write(self, data: memoryview) -> int: ...
    def resize(self, size: Size, cell_pixels: CellPixels | None, /) -> None: ...
    def wait(self) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def end_console(self) -> None: ...
    def close_stream(self) -> None: ...
    def close(self) -> None: ...


class Session:
    """Shared operations for an owned emulator and its output transport."""

    def __init__(
        self,
        term: Terminal,
        source: Source,
        sync_timeout: float | None,
        raw: FlightRecorder | None = None,
        *,
        bind_terminal: bool = True,
    ) -> None:
        self._term = term
        self._input_limit = _MAX_PENDING_INPUT
        self._pointer = MouseTracker()
        self._waiting: set[Observer] = set()
        self._source = source
        self._sync_timeout = _duration(sync_timeout, "sync_timeout")
        self._cv = threading.Condition(threading.RLock())
        self._state_wakes: set[abc.Callable[[], None]] = set()
        self._raw = FlightRecorder(max_bytes=65536) if raw is None else raw
        self._reason = "open"
        self._eof = False
        self._closed = False
        self._releasing = False
        self._failure: BaseException | None = None
        self._timed: HoldToken | None = None
        self._hold_due: float | None = None
        if bind_terminal:
            term._request_owner = self._answer

    def _guard(self) -> None:
        self._term._pubs.guard()

    def _admit(
        self, operation: _Submission, queued: int, *, immediate: bool = False
    ) -> bytes | None:
        """Encode at admission and remember a pointer position only on success."""
        if isinstance(operation, Mouse):
            available, after = self._pointer._next(operation, self._term.input_state)
            data = self._term.encode(available) if available is not None else b""
        elif isinstance(operation, bytes):
            data = operation
        elif isinstance(operation, tuple):
            data = b"".join(self._term.encode(event) for event in operation)
        else:
            data = self._term.encode(operation)
        if immediate and data and len(data) + queued > self._input_limit:
            msg = "terminal write buffer is full"
            raise BufferError(msg)
        if len(data) > self._input_limit:
            msg = "submission exceeds byte limit"
            raise ValueError(msg)
        if data and len(data) + queued > self._input_limit:
            return None
        if isinstance(operation, Mouse):
            self._pointer._last = after
        return data

    def _check_request(self, request: events.ClipboardRead) -> None:
        if (
            self._closed
            or self._reason != "open"
            or request not in self._term._requests
        ):
            msg = "clipboard decision expired"
            raise RequestExpired(msg)

    def _answer(self, request: events.ClipboardRead, text: Decision) -> None:
        with self._cv:
            self._check_request(request)
            self._host_update("host_answer", lambda: self._term._answer(request, text))

    def _host_update(self, operation: str, change: abc.Callable[[], None]) -> None:
        if self._failure:
            raise self._failure
        if self._closed or self._reason != "open":
            msg = "terminal session closed"
            raise ClosedSession(msg)
        try:
            change()
            self._send_replies()
        except BaseException as exc:
            if self._term._failed:
                self._error(operation, exc)
                assert self._failure is not None
                raise self._failure from exc
            raise

    def _send_replies(self) -> None:
        self._term.take_replies()

    def _notify_state(self) -> None:
        with self._cv:
            self._cv.notify_all()
            wakes = tuple(self._state_wakes)
        for wake in wakes:
            with contextlib.suppress(RuntimeError):
                wake()

    def _waiter_advanced(self) -> None:
        with self._cv:
            self._notify_state()

    def _has_pending_waiter(self) -> bool:
        with self._cv, self._term._pubs.condition:
            return any(w._queue or w._evaluating for w in self._waiting)

    def _received(self, data: bytes) -> abc.Iterator[None]:
        self._raw.record(data)
        if self._waiting:
            for _ in self._term._feed_batches(data):
                self._after_input()
                yield
        else:
            self._term.feed(data)
        self._after_input()
        if self._waiting and self._has_pending_waiter():
            yield

    def _after_input(self) -> None:
        self._send_replies()
        self._set_hold(self._term.sync_hold)
        self._notify_state()

    def _set_hold(self, token: HoldToken | None) -> None:
        if token != self._timed:
            self._timed = token
            self._hold_due = (
                time.monotonic() + self._sync_timeout
                if token is not None and self._sync_timeout is not None
                else None
            )

    def _expire_hold(self, token: HoldToken) -> None:
        if self._timed != token:
            return
        self._set_hold(None)
        if self._closed or self._reason != "open":
            return
        try:
            self._term.expire_sync(token)
        except BaseException as exc:  # noqa: BLE001 - the owner delivers its handler failure
            self._error("sync_timeout", exc)
        self._notify_state()

    def _end(self, eof: bool, reason: str) -> None:
        self._set_hold(None)
        self._eof = eof
        self._reason = reason
        if not self._term._finished:
            try:
                self._term.finish()
            except BaseException as exc:  # noqa: BLE001 - report through the session
                self._error("read" if eof else "close", exc)
                return
        self._notify_state()

    def _error(self, operation: str, exc: BaseException) -> None:
        if self._failure is not None:
            return
        self._set_hold(None)
        self._reason = "error"
        fail = BackendError(
            self._source.backend or self._source.kind, operation, self.capture()
        )
        fail.__cause__ = exc
        self._failure = fail
        self._term._pubs.finish(fail)
        self._notify_state()

    @property
    def frame(self) -> Frame:
        """Read the last committed frame under the session's mutation lock."""
        with self._cv:
            return self._term.frame

    def _assertion_point(self) -> tuple[Frame, dict[int, int | None]]:
        with self._cv:
            return self._term._assertion_point()

    @property
    def eof(self) -> bool:
        """Whether the channel delivered peer EOF."""
        with self._cv:
            return self._eof

    @property
    def input_state(self) -> InputState:
        """Read the modes used to encode a logical input at this instant."""
        with self._cv:
            return self._term.input_state

    def capture(self) -> Capture:
        """Sample the published frame, raw tail and transport end reason."""
        with self._cv:
            tail = self._raw.tail(self._raw.total_bytes)
            return Capture(
                self.frame,
                self._source,
                tail,
                self._raw.total_bytes,
                self._raw.total_bytes > len(tail),
                self._reason,
                self._eof,
            )

    def _child_state(self) -> str | None:
        """Describe the direct child, or None when this session has none."""
        return None

    def _timed_out(self, phase: str, timeout: float | None = None) -> WaitTimeout:
        error = WaitTimeout(phase, self.frame, self.capture(), timeout=timeout)
        error._set_child_state(self._child_state())
        return error

    def observe(self, *, capacity: int = 64, max_bytes: int = 8_388_608) -> Observer:
        """Register a reader for subsequent publications and its initial frame.

        ``capacity`` and ``max_bytes`` bound unread publications as
        :meth:`~libvt.terminal.Terminal.observe` describes.
        """
        with self._cv:
            watcher = self._term.observe(capacity=capacity, max_bytes=max_bytes)
            watcher._child_state = weakref.WeakMethod(self._child_state)
            return watcher

    @contextlib.contextmanager
    def _waiting_observer(self) -> abc.Generator[Observer, None, None]:
        with self._cv:
            watcher = self._term._observe(coalesce=True)
            watcher._acknowledge = self._waiter_advanced
            watcher._child_state = weakref.WeakMethod(self._child_state)
            self._waiting.add(watcher)
        try:
            yield watcher
        finally:
            with self._cv:
                self._waiting.discard(watcher)
                watcher.close()
            self._waiter_advanced()

    def open_view(self, *, overscan: int = 0) -> View:
        """Create an independent scroll position over session publications."""
        return View(self, overscan=overscan, _buffers=self._term._published_buffers)

    def changes_since(self, revision: Revision | None = None) -> Changes:
        """Describe renderer damage since an earlier publication."""
        with self._cv:
            return self._term.changes_since(revision)

    def set_theme(self, theme: Theme) -> None:
        """Apply a theme and queue any negotiated device reply."""
        self._guard()
        with self._cv:
            self._host_update("theme", lambda: self._term.set_theme(theme))

    @contextlib.contextmanager
    def record(
        self, *, max_bytes: int = 67_108_864
    ) -> abc.Generator[Recording, None, None]:
        """Start a recording at the current ordered transport boundary."""
        with self._cv:
            rec = self._term.record(max_bytes=max_bytes)
            rec.source = self._source.kind
            rec.__enter__()
        try:
            yield rec
        finally:
            with self._cv:
                rec.__exit__(None, None, None)

    def _wait_predicate(self, condition: Condition) -> abc.Callable[[Frame], bool]:
        last_at_eof: Revision | None = None

        def evaluate(frame: Frame) -> bool:
            nonlocal last_at_eof
            if self.eof:
                if frame.revision == last_at_eof:
                    return False
                last_at_eof = frame.revision
            return matches(frame, condition)

        return evaluate

    def _finish_wait(
        self,
        error: WaitTimeout | EndOfStream,
        condition: Condition,
        evaluate: abc.Callable[[Frame], bool],
        attach_note: bool,
    ) -> Frame | None:
        if error.condition is not evaluate:
            return None
        error.condition = condition
        if isinstance(error, EndOfStream) and self.eof:
            final = self.frame
            if evaluate(final):
                return final
        with self._cv:
            error.capture = self.capture()
            error.parser_state = self._term.parser_state
            error.recent_bytes = self._raw.tail(256)
            error.eof = self._eof
            if error.eof and isinstance(error, EndOfStream):
                error.args = (f"{error} (peer EOF)",)
            if attach_note:
                note = _describe_flight_recorder(self._term, self._raw)
                error.add_note(note if len(note) <= 4096 else note[:4095] + "…")
        return None

    def wait_for(
        self,
        condition: Condition,
        *,
        timeout: float | None = 2,
        attach_note: bool = True,
    ) -> Frame:
        """Wait for a committed match and retain bounded evidence on failure.

        Parameters
        ----------
        condition
            Literal substring, compiled regex matched against ``logical_text``,
            or predicate receiving each published :class:`~libvt.frame.Frame`.
        timeout
            Maximum seconds to wait, or ``None`` to wait indefinitely.
        attach_note
            Attach a bounded flight-recorder note to timeout/EOF errors.

        Returns
        -------
        Frame
            First published frame matching ``condition``.

        Raises
        ------
        WaitTimeout
            If ``timeout`` expires before ``condition`` matches.
        EndOfStream
            If output ends before ``condition`` matches.
        """
        self._guard()
        evaluate = self._wait_predicate(condition)
        with self._waiting_observer() as seen:
            try:
                return seen._wait(evaluate, timeout, "current")
            except (WaitTimeout, EndOfStream) as error:
                final = self._finish_wait(error, condition, evaluate, attach_note)
                if final is not None:
                    return final
                raise

    def _wait(
        self, phase: str, check: abc.Callable[[], bool], timeout: float | None
    ) -> None:
        self._guard()
        timed_out = False
        with self._cv:
            if not _wait_condition(
                self._cv, lambda: check() or self._failure or self._closed, timeout
            ):
                timed_out = True
            elif self._failure:
                raise self._failure
            elif not check():
                raise ClosedSession(phase)
        if timed_out:
            raise self._timed_out(phase, timeout)

    def wait_eof(self, *, timeout: float | None = None) -> Frame:
        """Wait for actual peer EOF and the final parser publication."""
        self._wait("eof", lambda: self._eof, timeout)
        with self._cv:
            if self._reason == "closed":
                msg = "local close preceded peer EOF"
                raise ClosedSession(msg)
            return self.frame

    def _closed_ready(self) -> bool:
        return self._reason != "open" and not self._releasing

    def wait_closed(self, *, timeout: float | None = None) -> Capture:
        """Return the final capture or raise the stored backend failure."""
        self._guard()
        deadline = _deadline(timeout)
        timed_out = False
        with self._cv:
            if not _wait_condition(self._cv, self._closed_ready, timeout):
                timed_out = True
            elif self._failure:
                raise self._failure
        if timed_out:
            phase = "close"
            raise self._timed_out(phase, timeout)
        try:
            return self._closed_capture(deadline)
        except WaitTimeout as error:
            error._set_timeout(timeout)
            raise

    def _closed_capture(self, _deadline: float | None, /) -> Capture:
        with self._cv:
            if self._failure:
                raise self._failure
            return self.capture()


@dataclass(slots=True)
class _ChildExit:
    unavailable: ChildProcessError | None = None


@dataclass(slots=True)
class _HostCall:
    apply: abc.Callable[[], None]
    done: bool = False
    error: BaseException | None = None
    on_done: abc.Callable[[_HostCall], None] | None = None


class Process(Session):
    """A direct child and its independently pumped native terminal channel."""

    def __init__(
        self,
        term: Terminal,
        channel: _Channel,
        backend: BackendInfo,
        source: Source,
        sync_timeout: float | None,
        raw: FlightRecorder | None = None,
        *,
        command: tuple[str, ...] = (),
        input_discipline: abc.Callable[[bytes, bool], None] | None = None,
    ) -> None:
        super().__init__(term, source, sync_timeout, raw)
        self._command = command
        self._ch = channel
        self._input_discipline = input_discipline
        self.backend = backend
        self.pid = channel.pid
        self.host_size = term.frame.size
        self._rc: int | None = None
        self._child_error: BaseException | None = None
        self._exit_notified = False
        self._close_initiated = False
        self._release_master = False
        self._stream_released = False
        self._queue: collections.deque[tuple[bytes, bool]] = collections.deque()
        self._queued = 0
        self._admitted = 0
        self._written = 0
        self._write_end = 0
        self._input_written = 0
        self._write_error: BaseException | None = None
        self._writers = threading.Lock()
        self._host_changes = threading.Lock()
        self._events: collections.deque[
            bytes | _ChildExit | _HostCall | BaseException | None
        ] = collections.deque()
        self._queued_output = False
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._writer = threading.Thread(target=self._write, daemon=True)
        self._writer_started = False
        self._channel_reader = threading.Thread(target=self._read_channel, daemon=True)
        self._pumps = [
            self._channel_reader,
            threading.Thread(target=self._watch, daemon=True),
            self._reader,
            self._writer,
        ]

    def _start(self) -> None:
        try:
            for thread in self._pumps:
                if thread is not self._writer:
                    thread.start()
        except BaseException:
            # No event owner started. Let any earlier pipe reader drain to closure.
            with self._cv:
                self._events.clear()
                self._failure = ClosedSession("native pumps did not start")
                self._notify_state()
            raise

    def _error(self, operation: str, exc: BaseException) -> None:
        first = self._failure is None
        super()._error(operation, exc)
        if first and self._term._failed and not self._closed:
            # A callback runs inside a pump. Release the channel from outside it.
            threading.Thread(target=self.close, daemon=True).start()

    def _read_channel(self) -> None:
        """Keep one queued output chunk while the event owner handles native changes."""
        outcome: bytes | BaseException | None
        try:
            while True:
                try:
                    data = self._ch.read()
                except (InterruptedError, BlockingIOError):
                    continue
                if data is None:
                    with self._cv:
                        if not self._closed or self.backend.name == "conpty":
                            continue
                        # An accepted chunk can release the last slave during delivery.
                        delivered = _HostCall(lambda: None)
                        self._events.append(delivered)
                        self._notify_state()
                        while not delivered.done and self._failure is None:
                            self._cv.wait()
                    data = self._ch.read()
                if not data:
                    outcome = data
                    break
                with self._cv:
                    self._cv.wait_for(lambda: not self._queued_output or self._failure)
                    if self._failure is None:
                        self._queued_output = True
                        self._events.append(data)
                        self._notify_state()
        except BaseException as exc:  # noqa: BLE001 - preserve the native read failure
            outcome = exc
        with self._cv:
            self._events.append(outcome)
            self._notify_state()

            self._cv.wait_for(
                lambda: (
                    self._closed
                    or self._failure
                    or (
                        self._reason != "open"
                        and (
                            self.backend.name == "conpty"
                            or self._release_master
                            or self._rc is not None
                            or self._child_error is not None
                        )
                    )
                )
            )
        try:
            if self.backend.name == "conpty":
                self._ch.end_console()
            if self._writer.ident is not None:
                self._writer.join()
            self._ch.close_stream()
        except OSError as exc:
            with self._cv:
                self._error("close", exc)
        finally:
            with self._cv:
                self._queue.clear()
                self._queued = 0
                self._stream_released = True
                self._notify_state()

    def _closed_ready(self) -> bool:
        if self._failure:
            return True
        if self._reason != "open" and not self._stream_released:
            # Closing a controlling master can send SIGHUP to a live leader.
            # wait_eof() can first inspect its publication without that hangup.
            self._release_master = True
            self._notify_state()
        return self._stream_released and super()._closed_ready()

    def _closed_capture(self, deadline: float | None, /) -> Capture:
        # Joining a finished Windows thread releases its kernel handle, even
        # when the caller retains this Process and its context manager.
        with self._cv:
            child_done = self._exit_notified or self._child_error is not None
            workers = (
                self._pumps if child_done else (self._writer, self._channel_reader)
            )
        for worker in workers:
            if worker.ident is None:
                continue
            if deadline is None:
                worker.join()
            else:
                while worker.is_alive():
                    seconds = deadline - time.monotonic()
                    if seconds <= 0:
                        phase = "close"
                        raise self._timed_out(phase)
                    worker.join(min(seconds, threading.TIMEOUT_MAX))
        return super()._closed_capture(deadline)

    @staticmethod
    def _finish_host_call(call: _HostCall, error: BaseException | None = None) -> None:
        if error is not None and call.error is None:
            call.error = error
        call.done = True
        if call.on_done is not None:
            with contextlib.suppress(RuntimeError):
                call.on_done(call)

    def _read(self) -> None:
        """Deliver output, accepted geometry and child events on one session reader."""
        read_finished = False
        with self._cv:
            try:
                self._set_hold(self._term.sync_hold)
                while self._events or not (
                    read_finished
                    and (self._exit_notified or self._child_error is not None)
                ):
                    remaining = None
                    if self._hold_due is not None and self._timed is not None:
                        remaining = self._hold_due - time.monotonic()
                        if remaining <= 0:
                            self._expire_hold(self._timed)
                            continue
                    if not self._events:
                        self._cv.wait(
                            None
                            if remaining is None
                            else min(remaining, threading.TIMEOUT_MAX)
                        )
                        continue
                    item = self._events.popleft()
                    if isinstance(item, _HostCall):
                        error: BaseException | None = None
                        try:
                            item.apply()
                        except BaseException as exc:  # noqa: BLE001 - return the refusal to its caller
                            error = exc
                        self._finish_host_call(item, error)
                        self._notify_state()
                        continue
                    try:
                        if isinstance(item, _ChildExit):
                            try:
                                if self._failure is None:
                                    self._term.notify_process_exit()
                            finally:
                                if item.unavailable is not None:
                                    self._child_error = item.unavailable
                                self._exit_notified = True
                                self._notify_state()
                        elif isinstance(item, bytes) and item:
                            self._queued_output = False
                            self._notify_state()
                            if self._failure is None:
                                for _ in self._received(item):
                                    self._cv.wait_for(
                                        lambda: not self._has_pending_waiter(),
                                        _WAITER_TURN,
                                    )
                        else:
                            read_finished = True
                            self._finish_read(item)
                    except BaseException as exc:  # noqa: BLE001 - the observing caller receives its handler's error
                        self._error(
                            "process_exit" if isinstance(item, _ChildExit) else "read",
                            exc,
                        )
            finally:
                while self._events:
                    leftover = self._events.popleft()
                    if isinstance(leftover, _HostCall):
                        self._finish_host_call(
                            leftover,
                            self._failure or ClosedSession("terminal session closed"),
                        )
                self._notify_state()

    def _finish_read(self, outcome: bytes | BaseException | None) -> None:
        eof = outcome == b""
        if self._failure is not None:
            self._eof = eof
            self._cv.notify_all()
            return
        if isinstance(outcome, BaseException) and not self._closed:
            self._error("read", outcome)
            return
        if eof and self._exit_notified and self._term._transient_status_ids():
            # Buffered output can report more work after the child was reaped.
            self._term.notify_process_exit()
        if self._close_initiated:
            reason = "child_exit_close"
        elif self._closed or not eof:
            reason = "closed"
        else:
            reason = "eof"
        self._end(eof, reason)

    def _write(self) -> None:
        try:
            while True:
                with self._cv:
                    self._cv.wait_for(
                        lambda: (
                            self._queue or self._closed or self._eof or self._failure
                        )
                    )
                    if self._closed or self._failure or self._eof:
                        return
                    payload, is_input = self._queue.popleft()
                view = memoryview(payload)
                while view:
                    with self._cv:
                        if self._closed or self._eof or self._failure:
                            return
                        self._write_end = self._written + len(view)
                    try:
                        n = self._ch.write(view)
                    except (InterruptedError, BlockingIOError):
                        n = 0
                    n = accepted_prefix(n, len(view))
                    with self._cv:
                        self._write_end = 0
                        view = view[n:]
                        self._queued -= n
                        self._written += n
                        if is_input:
                            self._input_written += n
                        self._notify_state()
        except BaseException as exc:  # noqa: BLE001 - deliver worker failure to its owner
            with self._cv:
                self._write_end = 0
                self._write_error = exc
                self._notify_state()

    def _watch(self) -> None:
        try:
            try:
                rc: int | None = self._ch.wait()
                outcome = _ChildExit()
            except ChildProcessError as exc:
                rc = None
                outcome = _ChildExit(exc)
            with self._cv:
                self._rc = rc
                self._events.append(outcome)
                close_on_exit = (
                    not self._closed
                    and Feature.NATURAL_EOF not in self.backend.features
                )
                if close_on_exit:
                    self._close_initiated = True
                self._notify_state()
            if close_on_exit:
                self._ch.end_console()
        except BaseException as exc:  # noqa: BLE001 - deliver worker failure to its owner
            with self._cv:
                self._child_error = exc
                self._notify_state()

    def _child_state(self) -> str | None:
        with self._cv:
            code = self._rc
            child_error = self._child_error
            pid = self.pid
        if code is not None:
            return f"exited with status {code}"
        if (
            sys.platform != "linux"
            or isinstance(child_error, ChildProcessError)
            or pid <= 0
        ):
            return None
        from ._posix import child_state

        return child_state(pid)

    @property
    def returncode(self) -> int | None:
        """Direct-child status once observed, or None if the OS lost the status."""
        with self._cv:
            return self._rc

    def _check_write(self) -> None:
        if self._failure:
            raise self._failure
        if self._write_error:
            cause = self._write_error
            if isinstance(cause, ClosedSession):
                raise ClosedSession(str(cause)) from cause.__cause__
            if isinstance(cause, OSError) and (
                cause.errno in (errno.EPIPE, errno.ENXIO, errno.ECONNRESET)
                or getattr(cause, "winerror", None) in (109, 232)
            ):
                msg = "peer closed terminal input"
                raise ClosedSession(msg) from cause
            raise BackendError(self.backend.name, "write", self.capture()) from cause
        if self._closed or self._eof:
            msg = "terminal input closed"
            raise ClosedSession(msg)

    def _admit(
        self, operation: _Submission, queued: int, *, immediate: bool = False
    ) -> bytes | None:
        data = super()._admit(operation, queued, immediate=immediate)
        if data and self._input_discipline is not None:
            self._input_discipline(data, isinstance(operation, _Line))
        return data

    def _send_replies(self) -> None:
        with self._cv:
            reply = self._term.take_replies()
            if not reply or self._closed or self._eof or self._failure:
                return
            if (
                self._queued + len(reply)
                > self._input_limit + self._term._config.limits.max_reply_bytes
            ):
                msg = "pending reply admission exceeded"
                raise BufferError(msg)
            if self._input_discipline is not None:
                self._input_discipline(reply, False)
            self._enqueue(reply, is_input=False)

    def _enqueue(self, data: bytes, *, is_input: bool) -> None:
        if self._closed or self._eof or self._failure:
            if not is_input:
                return
            self._check_write()
        if not self._writer_started:
            self._writer_started = True
            try:
                self._writer.start()
            except BaseException as exc:
                self._writer_started = False
                self._write_error = exc
                self._notify_state()
                raise
        self._queue.append((data, is_input))
        self._queued += len(data)
        self._admitted += len(data)
        self._notify_state()

    def _submit(self, operation: _Submission, *, deadline: float | None = None) -> None:
        self._guard()
        timed_out = False
        with self._writers, self._cv:
            while True:
                self._check_write()
                data = self._admit(operation, self._queued)
                if data is not None:
                    if data:
                        self._enqueue(data, is_input=True)
                    return
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    timed_out = True
                    break
                self._cv.wait(
                    None if remaining is None else min(remaining, threading.TIMEOUT_MAX)
                )
        if timed_out:
            raise self._drain_timeout()

    def send(self, data: abc.Buffer) -> None:
        """Copy raw wire bytes into the ordered, bounded input queue.

        You can release a supplied :class:`memoryview` on return, even
        while the transport is still writing the queued bytes.

        Parameters
        ----------
        data
            Bytes-like buffer to queue verbatim.

        Raises
        ------
        ClosedSession
            If the session has already closed.
        """
        self._submit(wire_bytes(data))

    def send_event(self, event: InputEvent) -> None:
        """Encode and admit a logical input under live terminal modes."""
        self._submit(event)

    def send_key(self, chord: str) -> None:
        """Submit a plus-separated keyboard chord."""
        self.send_event(Key.parse(chord))

    def send_text(self, text: str) -> None:
        """Encode committed text and admit it as one submission.

        Parameters
        ----------
        text
            Committed Unicode text to encode and queue.
        """
        self.send_event(Text(text))

    def paste(
        self,
        text: str,
        *,
        sanitize: bool = False,
        newlines: NewlineMode = "preserve",
        allow_unbracketed_newlines: bool = False,
    ) -> None:
        """Submit a single paste under live bracket and newline policies."""
        self.send_event(Paste(text, sanitize, newlines, allow_unbracketed_newlines))

    def send_line(self, text: str, *, sanitize: bool = False) -> None:
        """Queue a single logical line and Enter together.

        Parameters
        ----------
        text
            Line payload submitted before an Enter key event.
        sanitize
            Strip disallowed control characters before encoding.
        """
        self._submit(_line(text, sanitize))

    def _drain_timeout(self, timeout: float | None = None) -> WaitTimeout:
        return self._timed_out("drain", timeout)

    def _drained(self, target: int) -> bool:
        if self._written >= target:
            return True
        # Output EOF stops new writes. A write already underway can report acceptance.
        if (
            self._closed
            or self._failure is not None
            or self._write_error is not None
            or (self._eof and self._write_end < target)
        ):
            self._check_write()
        return False

    def drain(self, *, timeout: float | None = None) -> None:
        """Wait for the native acceptance of the bytes queued at entry."""
        self._guard()
        timed_out = False
        with self._cv:
            target = self._admitted
            if not _wait_condition(self._cv, lambda: self._drained(target), timeout):
                timed_out = True
        if timed_out:
            raise self._drain_timeout(timeout)

    def _input_chunks(self, value: bytes | str) -> tuple[int, abc.Iterator[bytes]]:
        with self._cv:
            raw = self._term.encode(Text(value)) if isinstance(value, str) else value
        chunk = min(65536, _MAX_PENDING_INPUT)
        return len(raw), (raw[i : i + chunk] for i in range(0, len(raw), chunk))

    def _run_input(self, value: bytes | str, deadline: float | None) -> int:
        requested, chunks = self._input_chunks(value)
        try:
            for data in chunks:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise self._drain_timeout()
                self._submit(data, deadline=deadline)
                remaining = (
                    None if deadline is None else max(0.0, deadline - time.monotonic())
                )
                self.drain(timeout=remaining)
        except ClosedSession:
            if self._closed:
                raise
            # The peer can complete a command without consuming its offered input.
        return requested

    def _completed(self, status: int, requested: int | None) -> Completed:
        capture = self.capture()
        delivery = (
            None if requested is None else InputDelivery(requested, self._input_written)
        )
        return Completed(
            self._command,
            status,
            capture.frame,
            capture,
            delivery,
        )

    def _run_timeout(self, cause: WaitTimeout, timeout: float) -> RunTimeout:
        error = RunTimeout(
            cause.phase, self.capture(), self._command, timeout, self.returncode
        )
        # Cleanup has ended the child since the wait gave up on it.
        error._set_child_state(cause._child_state)
        return error

    def wait_exit(self, *, timeout: float | None = None) -> int:
        """Wait for the direct child's status independently of output EOF."""
        self._guard()
        timed_out = False
        with self._cv:
            if not _wait_condition(
                self._cv, lambda: self._exit_notified or self._child_error, timeout
            ):
                timed_out = True
            elif self._child_error:
                raise BackendError(
                    self.backend.name, "wait_exit", self.capture()
                ) from self._child_error
            else:
                assert self._rc is not None
                return self._rc
        if timed_out:
            phase = "exit"
            raise self._timed_out(phase, timeout)
        msg = "unreachable wait_exit state"
        raise AssertionError(msg)

    def wait_eof(self, *, timeout: float | None = None) -> Frame:
        """Wait for the final frame on a backend that supports natural EOF."""
        if Feature.NATURAL_EOF not in self.backend.features:
            msg = "backend initiates shutdown after child exit"
            raise UnsupportedFeature(msg)
        return super().wait_eof(timeout=timeout)

    def _submit_host_call(
        self,
        apply: abc.Callable[[], None],
        *,
        decision: events.ClipboardRead | None = None,
        on_done: abc.Callable[[_HostCall], None] | None = None,
    ) -> _HostCall | None:
        if threading.current_thread() is self._reader:
            apply()
            return None
        call = _HostCall(apply, on_done=on_done)
        with self._cv:
            if decision is not None:
                self._check_request(decision)
            if self._failure:
                raise self._failure
            if self._closed or self._eof:
                msg = "terminal session closed"
                raise ClosedSession(msg)
            self._events.append(call)
            self._notify_state()
        return call

    def _on_reader(
        self,
        apply: abc.Callable[[], None],
        *,
        decision: events.ClipboardRead | None = None,
    ) -> None:
        if threading.current_thread() is self._reader:
            apply()
            return
        with self._host_changes:
            call = self._submit_host_call(apply, decision=decision)
            if call is None:
                return
            with self._cv:
                self._cv.wait_for(lambda: call.done)
                if call.error is not None:
                    raise call.error

    def _answer(self, request: events.ClipboardRead, text: Decision) -> None:
        resolve = super()._answer
        self._on_reader(lambda: resolve(request, text), decision=request)

    def set_theme(self, theme: Theme) -> None:
        """Order a live theme change and its negotiated reply on the event reader."""
        self._guard()
        update = super().set_theme
        self._on_reader(lambda: update(theme))

    def resize(
        self,
        *,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
        reflow: bool | None = None,
    ) -> None:
        """Apply the native size, then publish and record the prepared viewport.

        If the host rejects the resize, both sizes stay unchanged. If
        publication fails after the host accepts it, ``host_size`` reports
        the new dimensions and :exc:`~libvt.errors.BackendError` carries
        the last consistent frame in its capture.

        Parameters
        ----------
        rows
            New viewport row count.
        cols
            New viewport column count.
        cell_pixels
            Optional updated cell pixel size, ``None`` to clear, or ``...``
            to keep existing dimensions.
        reflow
            Override profile soft-wrap reflow behavior when not ``None``.
        """
        self._guard()
        self._on_reader(
            lambda: self._apply_host_resize(rows, cols, cell_pixels, reflow)
        )

    def _apply_host_resize(
        self,
        rows: int,
        cols: int,
        pixels: CellPixels | types.EllipsisType | None,
        reflow: bool | None,
    ) -> None:
        self._check_write()
        target = self._term.validate_size(rows, cols, pixels)
        native_max = 32767 if self.backend.name == "conpty" else 65535
        if max(target) > native_max:
            msg = f"{self.backend.name} geometry exceeds native range"
            raise ValueError(msg)
        prepared = self._term._prepare_resize(target, reflow, pixels)
        self._ch.resize(target, prepared.pixels)
        self.host_size = target
        try:
            self._term._apply_resize(prepared, external=True)
        except BaseException as exc:
            self._error("resize", exc)
            assert self._failure is not None
            raise self._failure from exc
        self._send_replies()

    def _signal_child(self, send: abc.Callable[[], None]) -> None:
        self._guard()
        with self._cv:
            if self._closed:
                msg = "native process handle closed"
                raise ClosedSession(msg)
            if self._needs_reap():
                send()

    def terminate(self) -> None:
        """Request native termination of the directly owned child."""
        self._signal_child(self._ch.terminate)

    def kill(self) -> None:
        """Force termination of the directly owned child."""
        self._signal_child(self._ch.kill)

    def close(self) -> None:
        """Release this process and channel and join their private pumps."""
        self._guard()
        with self._cv:
            if self._closed:
                self._cv.wait_for(lambda: not self._releasing)
                return
            self._closed = True
            self._releasing = True
            self._term._requests.clear()
            self._notify_state()
        try:
            self._release()
        finally:
            with self._cv:
                self._releasing = False
                self._notify_state()

    def _needs_reap(self) -> bool:
        with self._cv:
            return self._rc is None and not isinstance(
                self._child_error, ChildProcessError
            )

    def _release(self) -> None:
        if self._needs_reap():
            with contextlib.suppress(ProcessLookupError, OSError):
                self._ch.kill()
        self._ch.end_console()
        for thread in self._pumps:
            if thread.ident is not None:
                thread.join()
        try:
            if self._needs_reap():
                self._rc = self._ch.wait()
        except ChildProcessError as exc:
            # Failed startup can release the child before its watcher has started.
            self._child_error = exc
        finally:
            self._ch.close()
        with self._cv:
            self._stream_released = True
            self._exit_notified = self._rc is not None
            self._queue.clear()
            self._queued = 0
            self._set_hold(None)
            if self._reason == "open":
                self._end(False, "closed")
            self._notify_state()


def _environment(env: abc.Mapping[str, str] | None, config: Config) -> dict[str, str]:
    if env is None:
        values = os.environ.copy()
        for key in ("TERM_PROGRAM_VERSION", "VTE_VERSION", "COLORTERM"):
            values.pop(key, None)
        values.update(TERM=config.profile.identity.term, TERM_PROGRAM="libvt")
        return values
    return _copy_environment(env)


@contextlib.contextmanager
def _spawn(
    argv: Argv,
    /,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = None,
    config: Config = _DEFAULT_CONFIG,
    backend: Backend | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: abc.Mapping[str, str] | None = None,
    on_event: abc.Callable[[events.Event], None] | None = None,
    sync_timeout: float | None = 1.0,
    raw_limit: int = 65536,
    _before_start: abc.Callable[[Process], None] | None = None,
) -> abc.Generator[Process, None, None]:
    if isinstance(argv, (str, bytes, bytearray, memoryview)) or not isinstance(
        argv, abc.Sequence
    ):
        msg = "argv needs a nonempty argument sequence of strings or paths"
        raise TypeError(msg)
    try:
        args = [os.fspath(v) for v in argv]
    except TypeError as exc:
        msg = "every command argument must be a NUL-free text path"
        raise ValueError(msg) from exc
    if (
        not args
        or not args[0]
        or any(not isinstance(v, str) or "\0" in v for v in args)
    ):
        msg = "expected a nonempty executable and NUL-free text arguments"
        raise ValueError(msg)
    if cwd is not None:
        cwd = os.fspath(cwd)
        if not isinstance(cwd, str):
            msg = "cwd must be a text path"
            raise TypeError(msg)
        if "\0" in cwd:
            msg = "cwd must be a NUL-free text path"
            raise ValueError(msg)
    _duration(sync_timeout, "sync_timeout")
    native_max = (
        32767
        if isinstance(backend, ConPty) or (backend is None and os.name == "nt")
        else 65535
    )
    if (
        max(_count(rows, "rows", positive=True), _count(cols, "cols", positive=True))
        > native_max
    ):
        msg = f"native rows and cols cannot exceed {native_max}"
        raise ValueError(msg)
    raw = FlightRecorder(max_bytes=_count(raw_limit, "raw_limit"))
    term = Terminal(
        rows=rows, cols=cols, cell_pixels=cell_pixels, config=config, on_event=on_event
    )
    values = _environment(env, config)
    info = probe(backend)
    if not info.available:
        raise UnsupportedFeature(info.reason)
    input_discipline = None
    if info.name == "conpty":
        if config.encoding != "utf-8":
            msg = "ConPTY uses UTF-8"
            raise UnsupportedFeature(msg)
        from ._windows import Channel

        channel = Channel(
            args,
            term.frame.size,
            backend if isinstance(backend, ConPty) else ConPty(),
            cwd,
            values,
        )
    else:
        from ._posix import Channel as Pty

        channel = Pty(
            args,
            term.frame.size,
            backend if isinstance(backend, PosixPty) else PosixPty(),
            cwd,
            values,
            term.frame.cell_pixels,
        )
        input_discipline = channel.admit_input
    process = Process(
        term,
        channel,
        info,
        Source(
            "conpty-output" if info.name == "conpty" else "posix-master",
            info.name,
            values.get("TERM"),
        ),
        sync_timeout,
        raw,
        command=tuple(args),
        input_discipline=input_discipline,
    )
    try:
        if _before_start is not None:
            _before_start(process)
        process._start()
        yield process
    finally:
        process.close()


class _NativeContext(contextlib.AbstractContextManager[Process]):
    """Release an entered public context on explicit exit, collection or shutdown."""

    def __init__(self, context: contextlib.AbstractContextManager[Process]) -> None:
        self._context = context
        self._finalizer: weakref.finalize | None = None

    def __enter__(self) -> Process:
        child = self._context.__enter__()
        self._finalizer = weakref.finalize(self, _abandoned, self._context, child)
        return child

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> bool | None:
        try:
            return self._context.__exit__(exc_type, exc, tb)
        finally:
            if self._finalizer is not None:
                self._finalizer.detach()


def _abandoned(
    context: contextlib.AbstractContextManager[Process], child: Process
) -> None:
    with child._cv:
        live = not (child._closed or (child._stream_released and child._exit_notified))
    try:
        if live:
            warnings.warn(
                f"unclosed native process {child.pid}", ResourceWarning, stacklevel=2
            )
    finally:
        # The last reference may disappear inside a callback on the child's own reader.
        if threading.current_thread() in child._pumps:
            threading.Thread(
                target=context.__exit__, args=(None, None, None), daemon=False
            ).start()
        else:
            context.__exit__(None, None, None)


def spawn(
    argv: Argv,
    /,
    *,
    rows: int = 24,
    cols: int = 80,
    cell_pixels: CellPixels | None = None,
    config: Config = _DEFAULT_CONFIG,
    backend: Backend | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: abc.Mapping[str, str] | None = None,
    on_event: abc.Callable[[events.Event], None] | None = None,
    sync_timeout: float | None = 1.0,
    raw_limit: int = 65536,
) -> contextlib.AbstractContextManager[Process]:
    """Open an owned native terminal process for the duration of a context.

    Parameters
    ----------
    argv
        Command and arguments for the child process.
    rows
        Initial viewport row count.
    cols
        Initial viewport column count.
    cell_pixels
        Measured pixel size of one terminal cell, if known.
    config
        Initial terminal configuration, limits, and host policy.
    backend
        Explicit PTY/ConPTY backend selection, or ``None`` for auto-probe.
    cwd
        Working directory for the child process.
    env
        Environment mapping overriding the cleaned base environment.
    on_event
        Optional synchronous callback receiving terminal events.
    sync_timeout
        Maximum seconds before expiring an unclosed synchronized update.
    raw_limit
        Maximum unparsed tail bytes retained for failure diagnostics.

    Returns
    -------
    contextlib.AbstractContextManager[Process]
        Context manager yielding the live :class:`Process`.
    """
    return _NativeContext(
        _spawn(
            argv,
            rows=rows,
            cols=cols,
            cell_pixels=cell_pixels,
            config=config,
            backend=backend,
            cwd=cwd,
            env=env,
            on_event=on_event,
            sync_timeout=sync_timeout,
            raw_limit=raw_limit,
        )
    )


def _run_value(value: abc.Buffer | str | None) -> bytes | str | None:
    if value is None or isinstance(value, str):
        return value
    return wire_bytes(value)


def run(
    argv: Argv,
    /,
    *,
    input: abc.Buffer | str | None = None,  # noqa: A002 - public keyword
    timeout: float | None = None,
    check: bool = False,
    **options: t.Unpack[SpawnOptions],
) -> Completed:
    """Run one child to exit and return its final capture and direct status.

    Parameters
    ----------
    argv
        Command and arguments for the child process.
    input
        Optional bytes or text written to child standard input on startup.
    timeout
        Overall timeout in seconds for execution and stream completion.
    check
        Raise :exc:`~libvt.errors.ProcessFailed` when the exit code is non-zero.
    **options
        Additional keyword options forwarded to :func:`spawn`.

    Returns
    -------
    Completed
        Final frame, capture snapshot, and process exit metadata.

    Raises
    ------
    RunTimeout
        If ``timeout`` expires before completion.
    ProcessFailed
        If ``check=True`` and the child exits non-zero.
    """
    end = _deadline(timeout)
    value = _run_value(input)

    def remaining() -> float | None:
        return None if end is None else max(0, end - time.monotonic())

    requested = None
    child: Process | None = None
    try:
        with spawn(argv, **options) as child:
            if value is not None:
                requested = child._run_input(value, end)
            rc = child.wait_exit(timeout=remaining())
            if Feature.NATURAL_EOF in child.backend.features:
                child.wait_eof(timeout=remaining())
            child.wait_closed(timeout=remaining())
    except WaitTimeout as exc:
        if child is None or timeout is None:
            raise
        raise child._run_timeout(exc, timeout) from None
    result = child._completed(rc, requested)
    if check:
        result.check_returncode()
    return result


__all__ = [
    "Argv",
    "Capture",
    "Completed",
    "InputDelivery",
    "Process",
    "RunOptions",
    "Session",
    "Source",
    "SpawnOptions",
    "run",
    "spawn",
]
