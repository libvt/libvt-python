"""Raw diagnostic sinks for a terminal's accepted input and host resizes."""

from __future__ import annotations

import typing as t
from collections import abc

if t.TYPE_CHECKING:
    from .terminal import Terminal


@t.runtime_checkable
class TerminalRecorder(t.Protocol):
    """Observe input in wire order on the thread that owns the emulator."""

    def on_feed(self, data: memoryview, /) -> None:
        """Receive a nonempty contiguous span of unsigned bytes."""
        ...

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Receive an accepted host geometry change."""
        ...


class FlightRecorder:
    """Keep the most recent input bytes and count the entire input stream."""

    def __init__(self, *, max_bytes: int = 4096) -> None:
        if type(max_bytes) is not int or max_bytes < 0:
            msg = "max_bytes must be a nonnegative integer"
            raise ValueError(msg)
        self._capacity = max_bytes
        self._tail = bytearray()
        self._count = 0

    @property
    def total_bytes(self) -> int:
        """Number of wire bytes received since the last clear."""
        return self._count

    def record(self, data: abc.Buffer, /) -> None:
        """Append a buffer in byte order, including strided input."""
        with memoryview(data) as view:
            if not view.nbytes:
                return
            with (
                view.cast("B") if view.c_contiguous else memoryview(view.tobytes())
            ) as octets:
                self.on_feed(octets)

    def on_feed(self, data: memoryview, /) -> None:
        """Append a normalized span while keeping memory bounded."""
        self._count += len(data)
        if self._capacity:
            with data[-self._capacity :] as incoming:
                overflow = len(self._tail) + len(incoming) - self._capacity
                if overflow > 0:
                    del self._tail[:overflow]
                self._tail.extend(incoming)

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Keep the byte tail across resizes."""

    def tail(self, max_bytes: int = 256) -> bytes:
        """Return an immutable copy of up to the requested number of recent bytes."""
        return bytes(self._tail[-max_bytes:]) if max_bytes > 0 else b""

    def clear(self) -> None:
        """Start a fresh raw-byte history."""
        self._tail.clear()
        self._count = 0


_BUILTIN_FEED = FlightRecorder.on_feed
_BUILTIN_RESIZE = FlightRecorder.on_resize


def _passive_recorder(recorder: TerminalRecorder | None) -> bool:
    """Only the unmodified byte tail can run while the engine owns the grid."""
    return recorder is None or (
        type(recorder) is FlightRecorder
        and "on_feed" not in vars(recorder)
        and "on_resize" not in vars(recorder)
        and vars(FlightRecorder).get("on_feed") is _BUILTIN_FEED
        and vars(FlightRecorder).get("on_resize") is _BUILTIN_RESIZE
    )


class CompositeRecorder:
    """Deliver each operation to its attached recorders in declaration order."""

    def __init__(self, *recorders: TerminalRecorder) -> None:
        members: list[TerminalRecorder] = []
        for recorder in recorders:
            members.extend(
                recorder.recorders
                if isinstance(recorder, CompositeRecorder)
                else (recorder,)
            )
        self._members = tuple(members)

    @property
    def recorders(self) -> tuple[TerminalRecorder, ...]:
        """Read the flattened sinks in dispatch order."""
        return self._members

    def on_feed(self, data: memoryview, /) -> None:
        """Deliver an accepted input span to each sink."""
        for recorder in self._members:
            recorder.on_feed(data)

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Forward an accepted host geometry to every sink."""
        for recorder in self._members:
            recorder.on_resize(rows, cols, reflow)


def find_flight_recorder(recorder: TerminalRecorder | None) -> FlightRecorder | None:
    """Return the first available bounded raw-byte sink."""
    members = (
        recorder.recorders if isinstance(recorder, CompositeRecorder) else (recorder,)
    )
    return next((item for item in members if isinstance(item, FlightRecorder)), None)


def format_flight_recorder(target: Terminal) -> str:
    """Describe the terminal state and disassemble up to 256 recent wire bytes."""
    return _describe_flight_recorder(target, find_flight_recorder(target.recorder))


def _describe_flight_recorder(target: Terminal, sink: FlightRecorder | None) -> str:
    from .codec import format_explain
    from .modes import AnsiMode, DecMode

    frame = target.working_frame()
    cursor = frame.cursor
    modes = [mode.name for mode in DecMode if mode in frame.modes]
    modes.extend(mode.name for mode in AnsiMode if mode in frame.modes)
    current = f"({cursor.position.row}, {cursor.position.col})" if cursor else "unknown"
    alternate = frame.buffer_kind == "alternate"
    lines = [
        "Flight Recorder:",
        (
            f"  cursor={current} pending_wrap={bool(cursor and cursor.pending_wrap)} "
            f"alt={alternate} parser={target.parser_state.upper()}"
        ),
        f"  modes=[{', '.join(modes)}]",
    ]
    status = frame.statuses.most_urgent
    if status is not None:
        lines.append(
            f"  program_status={status.value} id={status.id!r} "
            f"progress={status.progress}"
        )
    if sink is not None:
        tail = sink.tail()
        lines.append(f"  recent_bytes ({len(tail)}/{sink.total_bytes}B): {tail!r}")
        lines.extend(f"    {line}" for line in format_explain(tail).splitlines()[-12:])
    return "\n".join(lines)


__all__ = [
    "CompositeRecorder",
    "FlightRecorder",
    "TerminalRecorder",
    "find_flight_recorder",
    "format_flight_recorder",
]
