"""Drive the process session's byte channel without an operating-system child."""

from __future__ import annotations

import collections
import contextlib
import threading
from collections import abc

from ._buffers import wire_bytes
from .backends import BackendInfo, Feature
from .config import _DEFAULT_CONFIG, Config, _count
from .errors import ClosedSession
from .events import Event
from .frame import CellPixels, Size
from .observation import _wait_condition
from .session import Process, Source
from .terminal import Terminal


class _Channel:
    pid = 0

    def __init__(self, credit: int | None, reject_size: Size | None) -> None:
        self.cv = threading.Condition()
        self.output: collections.deque[bytes | OSError] = collections.deque()
        self.input = bytearray()
        self.credit = credit
        self.reject_size = reject_size
        self.rc: int | None = None
        self.eof = False

    def read(self, timeout: float | None = None) -> bytes | None:
        with self.cv:
            if not self.cv.wait_for(lambda: self.output or self.eof, timeout):
                return None
            outcome = self.output.popleft() if self.output else b""
            if isinstance(outcome, OSError):
                raise outcome
            return outcome

    def write(self, data: memoryview) -> int:
        with self.cv:
            self.cv.wait_for(lambda: self.credit != 0 or self.eof)
            if self.eof:
                msg = "scripted input closed"
                raise ClosedSession(msg)
            n = len(data)
            if self.credit is not None:
                n = min(n, self.credit)
                self.credit -= n
            self.input.extend(data[:n])
            self.cv.notify_all()
            return n

    def resize(self, size: Size, _pixels: CellPixels | None, /) -> None:
        if size == self.reject_size:
            msg = f"scripted resize refused {size.rows}x{size.cols}"
            raise OSError(msg)

    def wait(self) -> int:
        with self.cv:
            self.cv.wait_for(lambda: self.rc is not None)
            assert self.rc is not None
            return self.rc

    def kill(self) -> None:
        with self.cv:
            if self.rc is None:
                self.rc = -9
            self.cv.notify_all()

    terminate = kill

    def end_console(self) -> None:
        with self.cv:
            self.eof = True
            self.cv.notify_all()

    close_stream = close = end_console


class ScriptedTransport:
    """Supply guest output, write credit, native resize refusal and child exit."""

    def __init__(
        self, *, write_credit: int | None = None, reject_size: Size | None = None
    ) -> None:
        credit = None if write_credit is None else _count(write_credit, "write_credit")
        self._channel = _Channel(credit, reject_size)
        self._opened = False

    @contextlib.contextmanager
    def open(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        config: Config = _DEFAULT_CONFIG,
        on_event: abc.Callable[[Event], None] | None = None,
        sync_timeout: float | None = None,
    ) -> abc.Generator[Process, None, None]:
        """Run one process session with the same input, reply and observation pumps."""
        term = Terminal(rows=rows, cols=cols, config=config, on_event=on_event)
        channel = self._channel
        child = Process(
            term,
            channel,
            BackendInfo(
                "scripted", True, None, frozenset((Feature.RESIZE, Feature.NATURAL_EOF))
            ),
            Source("scripted", "scripted", None),
            sync_timeout,
        )
        with channel.cv:
            if self._opened:
                msg = "scripted transport already opened"
                raise RuntimeError(msg)
            self._opened = True
        try:
            child._start()
            yield child
        finally:
            child.close()

    def feed(self, data: abc.Buffer, /) -> None:
        """Deliver a guest output chunk, including final bytes after direct exit."""
        raw = wire_bytes(data)
        ch = self._channel
        with ch.cv:
            if ch.eof:
                msg = "scripted output ended"
                raise ClosedSession(msg)
            if raw:
                ch.output.append(raw)
                ch.cv.notify_all()

    def fail_read(self, error: OSError) -> None:
        """Deliver an interrupted, temporarily unavailable or failed native read."""
        ch = self._channel
        with ch.cv:
            if ch.eof:
                msg = "scripted output ended"
                raise ClosedSession(msg)
            ch.output.append(error)
            ch.cv.notify_all()

    def take_input(self, count: int, *, timeout: float | None = 2) -> bytes:
        """Take exactly count accepted input bytes, preserving them on timeout."""
        count = _count(count, "count")
        ch = self._channel
        with ch.cv:
            if not _wait_condition(
                ch.cv, lambda: len(ch.input) >= count or ch.eof, timeout
            ):
                msg = "waiting for scripted input"
                raise TimeoutError(msg)
            if len(ch.input) < count:
                msg = "scripted input ended"
                raise ClosedSession(msg)
            result = bytes(ch.input[:count])
            del ch.input[:count]
            return result

    def allow_write(self, count: int | None = None) -> None:
        """Grant count more input bytes or release the remaining credit limit."""
        if count is not None:
            count = _count(count, "count")
        ch = self._channel
        with ch.cv:
            if count is None:
                ch.credit = None
            elif ch.credit is not None:
                ch.credit += count
            ch.cv.notify_all()

    def exit(self, returncode: int = 0) -> None:
        """Deliver direct-child exit while keeping the output channel open."""
        ch = self._channel
        with ch.cv:
            if ch.rc is not None:
                msg = "scripted child already exited"
                raise ClosedSession(msg)
            ch.rc = returncode
            ch.cv.notify_all()

    def finish(self) -> None:
        """Deliver natural EOF after all supplied output has been read."""
        self._channel.end_console()
