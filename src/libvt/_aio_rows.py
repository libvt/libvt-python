"""Cooperative publication of a received byte chunk for async stream readers."""

from __future__ import annotations

import asyncio
import contextlib
import time
import typing as t
from collections import abc

from . import session
from ._buffers import accepted_prefix
from ._clipboard import Decision
from .events import ClipboardRead
from .terminal import HoldToken


class Reader(t.Protocol):
    """A cancellation-aware asynchronous source of terminal bytes."""

    async def read(self, n: int) -> bytes:
        """Return up to the requested byte count or empty bytes at EOF."""
        ...


class Writer(t.Protocol):
    """An attached connection's write, drain and close operations."""

    def write(self, data: bytes) -> int | None:
        """Return the accepted prefix length, or None after accepting all bytes."""
        ...

    async def drain(self) -> None:
        """Wait for the transport's write buffer to accept queued bytes."""
        ...

    def close(self) -> None:
        """Start closing an owned connection."""
        ...

    async def wait_closed(self) -> None:
        """Wait until connection close finishes."""
        ...


class ByteWrite:
    """Track accepted prefixes across drain calls on an attached byte writer."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.offset = self.accepted = 0
        self.window = len(payload)

    def offer(self, writer: Writer) -> None:
        end = min(len(self.payload), self.offset + self.window)
        offered = self.payload[self.offset : end]
        n = accepted_prefix(writer.write(offered), len(offered))
        self.offset += n
        self.accepted = n
        self.window = max(1, 2 * n if n == len(offered) else n)


_COOPERATIVE_QUANTUM = 0.004
_COOPERATIVE_BYTES = 65_536
_PURE_SLICE = 4_096
_NATIVE_SLICE = 16_384


class AsyncRows(session.Session):
    """Let registered waiters inspect one bounded group of publications at a time."""

    def _init_reads(self, close_failed: abc.Callable[[], None] | None = None) -> None:
        self._close_failed = close_failed
        self._consuming = False
        self._advanced = asyncio.Event()
        self._read_loop: asyncio.AbstractEventLoop | None = None
        self._alarm: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[object] | None = None
        self._quantum_start = 0.0
        self._quantum_bytes = 0
        self._last_consume_end = 0.0

    def _begin_read(self) -> None:
        self._read_loop = asyncio.get_running_loop()
        self._reader_task = asyncio.current_task()
        self._set_hold(self._term.sync_hold)

    def _set_hold(self, token: HoldToken | None) -> None:
        if token == self._timed:
            return
        super()._set_hold(token)
        if self._alarm is not None:
            self._alarm.cancel()
            self._alarm = None
        if token is not None and self._hold_due is not None:
            self._alarm = asyncio.create_task(
                self._wait_until_due(token, self._hold_due)
            )

    async def _wait_until_due(self, token: HoldToken, due: float) -> None:
        while (remaining := due - time.monotonic()) > 0:
            await asyncio.sleep(remaining)
        with self._cv:
            self._alarm = None
            self._expire_hold(token)

    def _error(self, operation: str, exc: BaseException) -> None:
        first = self._failure is None
        super()._error(operation, exc)
        if not first or not (self._term._failed or operation == "sync_timeout"):
            return
        if (
            self._reader_task is not None
            and self._reader_task is not asyncio.current_task()
        ):
            self._reader_task.cancel()
        if self._close_failed is not None:
            self._close_failed()

    def _answer(self, request: ClipboardRead, text: Decision) -> None:
        with self._cv:
            self._check_request(request)
        loop = self._read_loop
        resolve = super()._answer

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if loop is None or loop is current:
            resolve(request, text)
            return

        async def deliver() -> None:
            resolve(request, text)

        operation = deliver()
        try:
            future = asyncio.run_coroutine_threadsafe(operation, loop)
        except RuntimeError:
            operation.close()
            raise
        future.result()

    def _waiter_advanced(self) -> None:
        super()._waiter_advanced()
        if self._read_loop is not None:
            self._read_loop.call_soon_threadsafe(self._advanced.set)

    async def _yield_if_quantum_elapsed(self) -> None:
        now = time.monotonic()
        if (
            now - self._quantum_start >= _COOPERATIVE_QUANTUM
            or self._quantum_bytes >= _COOPERATIVE_BYTES
        ):
            await asyncio.sleep(0)
            self._quantum_start = time.monotonic()
            self._quantum_bytes = 0

    async def consume(self, data: bytes) -> None:
        self._read_loop = asyncio.get_running_loop()
        self._consuming = True
        now = time.monotonic()
        if not self._quantum_start or now - self._last_consume_end > 0.001:
            self._quantum_start = now
            self._quantum_bytes = 0
        try:
            offset = 0
            view = memoryview(data)
            while offset < len(data):
                with self._cv:
                    if self._failure is not None:
                        return
                    has_waiters = bool(self._waiting)
                if has_waiters:
                    chunk = data if offset == 0 else bytes(view[offset:])
                    offset = len(data)
                    batches = self._received(chunk)
                    while True:
                        with self._cv:
                            try:
                                next(batches)
                            except StopIteration:
                                break
                        with contextlib.suppress(TimeoutError):
                            async with asyncio.timeout(session._WAITER_TURN):
                                while self._has_pending_waiter():
                                    self._advanced.clear()
                                    await self._advanced.wait()
                    self._quantum_bytes += len(chunk)
                    await self._yield_if_quantum_elapsed()
                else:
                    step = _PURE_SLICE if self._term._native is None else _NATIVE_SLICE
                    end = min(len(data), offset + step)
                    chunk = (
                        data
                        if offset == 0 and end == len(data)
                        else bytes(view[offset:end])
                    )
                    offset = end
                    with self._cv:
                        if self._failure is not None:
                            return
                        for _ in self._received(chunk):
                            pass
                    self._quantum_bytes += len(chunk)
                    await self._yield_if_quantum_elapsed()
        finally:
            self._consuming = False
            self._last_consume_end = time.monotonic()
