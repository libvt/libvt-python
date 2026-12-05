"""Bounded capture and offline playback of terminal assertion failures."""

from __future__ import annotations

import collections.abc
import json
import threading
import typing as t

from libvt._ucd import sanitize_terminal_text
from libvt._util import _byte_view
from libvt.parser import ParserEncoding
from libvt.snapshot import Snapshot
from libvt.terminal import Terminal
from libvt.testing import serialize_vt_snapshot

_MAX_BYTES = 1_048_576
_MAX_EVENTS = 10_000
_MAX_CELLS = 100_000

type _Event = tuple[t.Literal["feed"], str] | tuple[t.Literal["resize"], int, int, bool]


class _ReplayArtifact(t.TypedDict):
    version: int
    rows: int
    cols: int
    scrollback: int
    encoding: ParserEncoding
    events: list[_Event]
    actual: tuple[str, ...]
    frame: str
    cursor: tuple[int, int]
    pending_wrap: bool
    viewport: tuple[int, int]
    expected: list[str] | None
    difference: str | None
    incomplete: str | None


def _geometry_ok(rows: int, cols: int) -> bool:
    return (
        not isinstance(rows, bool)
        and not isinstance(cols, bool)
        and rows > 0
        and cols > 0
        and rows * cols <= _MAX_CELLS
    )


class _ReplayCapture:
    """Bounded :class:`~libvt.recorder.TerminalRecorder` for pytest failure replay."""

    __slots__ = (
        "_lock",
        "byte_count",
        "cols",
        "encoding",
        "events",
        "incomplete",
        "rows",
        "scrollback",
    )

    def __init__(
        self,
        rows: int,
        cols: int,
        scrollback: int,
        *,
        encoding: ParserEncoding = "utf-8",
        supported: bool,
    ) -> None:
        self._lock = threading.Lock()
        scrollback_ok = (
            not isinstance(scrollback, bool) and 0 <= scrollback <= _MAX_CELLS
        )
        self.rows = rows if not isinstance(rows, bool) and rows > 0 else 1
        self.cols = cols if not isinstance(cols, bool) and cols > 0 else 1
        self.scrollback = (
            scrollback if not isinstance(scrollback, bool) and scrollback >= 0 else 0
        )
        self.encoding: ParserEncoding = encoding
        self.events: list[_Event] = []
        self.byte_count = 0
        self.incomplete: str | None = None
        if not supported:
            self.incomplete = (
                "Capture requires default profile, policy, limits and no event callback"
            )
        elif not _geometry_ok(rows, cols) or not scrollback_ok:
            self.incomplete = "Initial geometry or scrollback exceeds replay bounds"

    def on_feed(self, data: memoryview, /) -> None:
        """Record a normalized 1-D C-contiguous unsigned-byte span."""
        with self._lock:
            if self.incomplete:
                return
            with _byte_view(data) as mv:
                if not mv.nbytes:
                    return
                if (
                    self.byte_count + mv.nbytes > _MAX_BYTES
                    or len(self.events) >= _MAX_EVENTS
                ):
                    self.incomplete = "Capture exceeded the byte or event limit"
                    return
                self.byte_count += mv.nbytes
                self.events.append(("feed", mv.hex()))

    def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
        """Record an explicit external terminal resize."""
        with self._lock:
            if self.incomplete:
                return
            if not _geometry_ok(rows, cols) or len(self.events) >= _MAX_EVENTS:
                self.incomplete = "Capture exceeded the geometry or event limit"
                return
            self.events.append(("resize", rows, cols, reflow))

    def artifact(
        self,
        snap: Snapshot,
        expected: list[str] | None = None,
        difference: str | None = None,
    ) -> _ReplayArtifact:
        """Build a JSON-serializable replay artifact for *snap*."""
        with self._lock:
            events = self.events.copy()
            incomplete = self.incomplete
        artifact: _ReplayArtifact = {
            "version": 1,
            "rows": self.rows,
            "cols": self.cols,
            "scrollback": self.scrollback,
            "encoding": self.encoding,
            "events": events,
            "actual": snap.lines,
            "frame": serialize_vt_snapshot(snap, include_cursor_shape=True),
            "cursor": (snap.cursor.row, snap.cursor.col),
            "pending_wrap": snap.cursor.pending_wrap,
            "viewport": (snap.rows, snap.cols),
            "expected": expected,
            "difference": difference,
            "incomplete": incomplete,
        }
        return artifact


def _frame_matches(artifact: _ReplayArtifact, snap: Snapshot, frame: str) -> bool:
    return (
        snap.lines == artifact["actual"]
        and (snap.cursor.row, snap.cursor.col) == artifact["cursor"]
        and (snap.rows, snap.cols) == artifact["viewport"]
        and snap.cursor.pending_wrap == artifact["pending_wrap"]
        and frame == artifact["frame"]
    )


def _verify_capture(artifact: _ReplayArtifact) -> None:
    if artifact["incomplete"] is not None:
        return
    replayed = _play(
        artifact["rows"],
        artifact["cols"],
        artifact["scrollback"],
        artifact["events"],
        encoding=artifact["encoding"],
    )
    if not _frame_matches(
        artifact, replayed, serialize_vt_snapshot(replayed, include_cursor_shape=True)
    ):
        artifact["incomplete"] = (
            "Feed and resize history does not reproduce the captured screen"
        )


def _play(
    rows: int,
    cols: int,
    scrollback: int,
    events: collections.abc.Sequence[_Event],
    chunk_size: int | None = None,
    *,
    encoding: ParserEncoding = "utf-8",
) -> Snapshot:
    term = Terminal(rows=rows, cols=cols, scrollback=scrollback, encoding=encoding)
    for event in events:
        match event:
            case ("feed", encoded):
                data = bytes.fromhex(encoded)
                if chunk_size is None:
                    term.feed(data)
                else:
                    for offset in range(0, len(data), chunk_size):
                        term.feed(data[offset : offset + chunk_size])
            case ("resize", new_rows, new_cols, reflow):
                term.resize(rows=new_rows, cols=new_cols, reflow=reflow)
    return term.snapshot()


def _parse_encoding(raw: object) -> ParserEncoding:
    if raw == "utf-8":
        return "utf-8"
    if raw == "latin-1":
        return "latin-1"
    msg = f"Invalid encoding in replay artifact: {raw!r}"
    raise ValueError(msg)


def _read_artifact(raw: bytes) -> _ReplayArtifact:
    record: object = json.loads(raw)
    match record:
        case {
            "version": int(version),
            "rows": int(rows),
            "cols": int(cols),
            "scrollback": int(scrollback),
            "actual": list(actual),
            "frame": str(frame),
            "cursor": [int(row), int(col)],
            "pending_wrap": bool(pending_wrap),
            "viewport": [int(view_rows), int(view_cols)],
            "events": list(events),
            "expected": expected,
            "difference": difference,
            "incomplete": incomplete,
        } if version == 1 and type(version) is int:
            encoding = _parse_encoding(record.get("encoding", "utf-8"))
        case _:
            msg = "Invalid libvt replay artifact"
            raise ValueError(msg)

    expected_lines: list[str] | None = None
    if isinstance(expected, list):
        expected_lines = [line for line in expected if isinstance(line, str)]
        if len(expected_lines) != len(expected):
            msg = "Invalid expected rows in replay artifact"
            raise ValueError(msg)
    elif expected is not None:
        msg = "Invalid expected rows in replay artifact"
        raise ValueError(msg)
    actual_lines = tuple(line for line in actual if isinstance(line, str))
    if (
        len(actual_lines) != len(actual)
        or (difference is not None and not isinstance(difference, str))
        or (incomplete is not None and not isinstance(incomplete, str))
        or any(
            isinstance(n, bool)
            for n in (rows, cols, scrollback, row, col, view_rows, view_cols)
        )
        or rows <= 0
        or cols <= 0
        or scrollback < 0
        or view_rows <= 0
        or view_cols <= 0
        or len(actual_lines) != view_rows
        or not 0 <= row < view_rows
        or not 0 <= col < view_cols
        or len(events) > _MAX_EVENTS
    ):
        msg = "Invalid rows, cursor, viewport or event count in replay artifact"
        raise ValueError(msg)
    if incomplete is None and (not _geometry_ok(rows, cols) or scrollback > _MAX_CELLS):
        msg = "Replay geometry or scrollback exceeds capture limits"
        raise ValueError(msg)

    validated: list[_Event] = []
    hex_length = 0
    for event in events:
        match event:
            case ["feed", str(encoded)]:
                hex_length += len(encoded)
                if hex_length > 2 * _MAX_BYTES:
                    msg = "Replay exceeds capture byte limit"
                    raise ValueError(msg)
                try:
                    raw_bytes = bytes.fromhex(encoded)
                except ValueError as exc:
                    msg = "Invalid replay event"
                    raise ValueError(msg) from exc
                if len(encoded) != 2 * len(raw_bytes):
                    msg = "Invalid replay event"
                    raise ValueError(msg)
                validated.append(("feed", encoded))
            case ["resize", int(new_rows), int(new_cols), bool(reflow)] if _geometry_ok(
                new_rows, new_cols
            ):
                validated.append(("resize", new_rows, new_cols, reflow))
            case _:
                msg = "Invalid replay event"
                raise ValueError(msg)
    return {
        "version": version,
        "rows": rows,
        "cols": cols,
        "scrollback": scrollback,
        "encoding": encoding,
        "events": validated,
        "actual": actual_lines,
        "frame": frame,
        "cursor": (row, col),
        "pending_wrap": pending_wrap,
        "viewport": (view_rows, view_cols),
        "expected": expected_lines,
        "difference": difference,
        "incomplete": incomplete,
    }


def _format_replay(raw: bytes, chunk_size: int | None) -> tuple[str, bool]:
    artifact = _read_artifact(raw)
    rows, cols = artifact["viewport"]
    output = [f"size: {cols}x{rows}"]
    if artifact["difference"] is not None:
        output.append(sanitize_terminal_text(artifact["difference"]))
    if artifact["incomplete"] is not None:
        reason = sanitize_terminal_text(artifact["incomplete"])
        output.append(f"Replay unavailable: {reason}")
        lines = artifact["actual"]
        row, col = artifact["cursor"]
        matches = False
    else:
        snap = _play(
            artifact["rows"],
            artifact["cols"],
            artifact["scrollback"],
            artifact["events"],
            chunk_size,
            encoding=artifact["encoding"],
        )
        frame = serialize_vt_snapshot(snap, include_cursor_shape=True)
        lines = snap.lines
        row, col = snap.cursor.row, snap.cursor.col
        matches = _frame_matches(artifact, snap, frame)
        if not matches:
            output.append("Replayed frame differs from the artifact")
        output.append(frame)
    output.extend(f"row {index}: {line!r}" for index, line in enumerate(lines))
    output.append(f"cursor: ({row}, {col})")
    return "\n".join(output), matches
