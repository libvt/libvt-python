"""Terminal input/resize recorder protocol and bounded diagnostic ring buffer."""

from __future__ import annotations

import collections.abc
import typing as t

from libvt._util import _byte_view


@t.runtime_checkable
class TerminalRecorder(t.Protocol):
    r"""Structural recorder hook receiving normalized bytes and host resizes.

    Implementations receive every non-empty byte span fed into
    :meth:`~libvt.terminal.Terminal.feed` or
    :meth:`~libvt.terminal.Terminal.feed_until` as a contiguous 1-D unsigned
    byte :class:`memoryview`, plus every explicit host-initiated
    :meth:`~libvt.terminal.Terminal.resize` (excluding internal ``DECCOLM``
    column switches already present in the recorded VT stream).

    Recorders that retain input beyond :meth:`on_feed` must copy bytes (for
    example ``bytes(data)``) before returning because callers may reuse or
    mutate the underlying buffer after ``feed()`` completes.
    """

    def on_feed(self, data: memoryview, /) -> None:
        """Record a contiguous 1-D ``"B"`` byte span fed to the terminal."""

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Record an explicit external terminal resize to ``(rows, cols)``."""


class FlightRecorder:
    r"""Bounded raw-byte ring buffer capturing recent VT traffic for diagnostics.

    Implements :class:`TerminalRecorder` so it can be attached directly to
    :class:`~libvt.terminal.Terminal` via ``recorder=FlightRecorder()``.

    Examples
    --------
    >>> from libvt.recorder import FlightRecorder
    >>> from libvt.terminal import Terminal
    >>> rec = FlightRecorder(max_bytes=128)
    >>> term = Terminal(rows=2, cols=10, recorder=rec)
    >>> term.feed(b"\x1b[1;32mREADY\x1b[0m")
    >>> rec.total_bytes, rec.tail()
    (16, b'\x1b[1;32mREADY\x1b[0m')
    """

    __slots__ = ("_buf", "_max_bytes", "_total_bytes")

    def __init__(self, *, max_bytes: int = 4_096) -> None:
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 0
        ):
            msg = f"max_bytes must be a nonnegative integer, got {max_bytes!r}"
            raise ValueError(msg)
        self._max_bytes = max_bytes
        self._buf = bytearray()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        """Return total byte count observed since initialization or ``clear()``."""
        return self._total_bytes

    def _append_view(self, mv: memoryview) -> None:
        n = len(mv)
        if n == 0:
            return
        self._total_bytes += n
        if self._max_bytes == 0:
            return
        if n >= self._max_bytes:
            self._buf[:] = mv[n - self._max_bytes :]
            return
        overflow = len(self._buf) + n - self._max_bytes
        if overflow > 0:
            del self._buf[:overflow]
        self._buf.extend(mv)

    def on_feed(self, data: memoryview, /) -> None:
        """Append normalized *data* span into the bounded diagnostic buffer."""
        with _byte_view(data) as mv:
            self._append_view(mv)

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Ignore external resizes (ring buffer records raw VT bytes only)."""

    def record(self, data: collections.abc.Buffer) -> None:
        """Append *data*, retaining at most ``max_bytes`` trailing bytes."""
        with _byte_view(data) as mv:
            self._append_view(mv)

    def tail(self, max_bytes: int = 256) -> bytes:
        """Return up to *max_bytes* of the most recently recorded input bytes."""
        if max_bytes <= 0 or not self._buf:
            return b""
        return bytes(self._buf[-max_bytes:])

    def clear(self) -> None:
        """Clear recorded bytes and reset ``total_bytes``."""
        self._buf.clear()
        self._total_bytes = 0


class CompositeRecorder:
    r"""Fan-out :class:`TerminalRecorder` dispatching to multiple child recorders.

    Flattens nested :class:`CompositeRecorder` instances at construction so
    hot-path dispatch remains a single flat tuple loop and
    :func:`find_flight_recorder` inspects every member in ``O(k)``.
    """

    __slots__ = ("_recorders",)

    def __init__(self, *recorders: TerminalRecorder) -> None:
        flat: list[TerminalRecorder] = []
        for rec in recorders:
            if isinstance(rec, CompositeRecorder):
                flat.extend(rec._recorders)
            else:
                flat.append(rec)
        self._recorders: tuple[TerminalRecorder, ...] = tuple(flat)

    @property
    def recorders(self) -> tuple[TerminalRecorder, ...]:
        """Return flattened child :class:`TerminalRecorder` instances."""
        return self._recorders

    def on_feed(self, data: memoryview, /) -> None:
        """Forward normalized *data* span to every child recorder in order."""
        with _byte_view(data) as mv:
            for rec in self._recorders:
                rec.on_feed(mv)

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Forward external resize to every child recorder in order."""
        for rec in self._recorders:
            rec.on_resize(rows, cols, reflow)


def find_flight_recorder(
    recorder: TerminalRecorder | None,
) -> FlightRecorder | None:
    """Return the first :class:`FlightRecorder` in *recorder*, unwrapping composites."""
    if isinstance(recorder, FlightRecorder):
        return recorder
    if isinstance(recorder, CompositeRecorder):
        for child in recorder.recorders:
            if isinstance(child, FlightRecorder):
                return child
    return None


__all__ = [
    "CompositeRecorder",
    "FlightRecorder",
    "TerminalRecorder",
    "find_flight_recorder",
]
