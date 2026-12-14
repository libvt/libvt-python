"""Read the version-one pytest failure artifact and verify its captured screen."""

from __future__ import annotations

import hashlib
import json
import typing as t

from .config import Config
from .errors import CheckpointError
from .frame import Frame, Position, Region, Size
from .terminal import Terminal
from .testing import _EarlierGolden, _golden, _printable, serialize_vt_snapshot

_MAX_CELLS = 100_000
_MAX_INPUT = 1_048_576
_MAX_EVENTS = 10_000
_MAX_DIAGNOSTIC = 2048
_INVALID_VIEW = "Invalid rows, cursor, viewport or event count in replay artifact"
type _Action = bytes | tuple[Size, bool]


def _extent(rows: object, cols: object, *, bounded: bool) -> Size:
    if type(rows) is not int or type(cols) is not int or min(rows, cols) < 1:
        msg = f"{_INVALID_VIEW}: dimensions must be positive integers"
        raise ValueError(msg)
    if bounded and rows * cols > _MAX_CELLS:
        msg = "Replay geometry exceeds capture limits"
        raise ValueError(msg)
    return Size(rows, cols)


def _lines(data: object, error: str) -> tuple[str, ...]:
    if not isinstance(data, list) or not all(isinstance(s, str) for s in data):
        raise ValueError(error)
    return tuple(data)


def _actions(data: object) -> list[_Action]:
    if not isinstance(data, list) or len(data) > _MAX_EVENTS:
        msg = _INVALID_VIEW
        raise ValueError(msg)
    actions: list[_Action] = []
    total = 0
    for entry in data:
        match entry:
            case ["feed", str(text)]:
                total += len(text)
                if total > _MAX_INPUT * 2:
                    msg = "replay exceeds capture byte limit"
                    raise ValueError(msg)
                try:
                    payload = bytes.fromhex(text)
                except ValueError as exc:
                    msg = "Invalid replay event: expected hexadecimal byte pairs"
                    raise ValueError(msg) from exc
                if len(text) != 2 * len(payload):
                    msg = "Invalid replay event: expected contiguous hexadecimal pairs"
                    raise ValueError(msg)
                actions.append(payload)
            case ["resize", rows, cols, bool(reflow)]:
                try:
                    size = _extent(rows, cols, bounded=True)
                except ValueError as exc:
                    msg = "Invalid replay event: invalid resize geometry"
                    raise ValueError(msg) from exc
                actions.append((size, reflow))
            case _:
                msg = "Invalid replay event: unknown action or fields"
                raise ValueError(msg)
    return actions


def replay_failure(raw: bytes, chunk_size: int | None) -> tuple[str, int]:
    """Execute recorded input and compare the complete working-frame presentation."""
    record: object = json.loads(raw)
    match record:
        case {
            "version": version,
            "rows": rows,
            "cols": cols,
            "scrollback": scrollback,
            "events": events,
            "actual": actual,
            "frame": str(saved_box),
            "cursor": [y, x],
            "pending_wrap": bool(wrap),
            "viewport": [view_rows, view_cols],
            "expected": expected,
            "difference": difference,
            "incomplete": incomplete,
        } if type(version) is int and version == 1:
            encoding = record.get("encoding", "utf-8")
        case _:
            msg = "Invalid libvt replay artifact: expected version one and its fields"
            raise ValueError(msg)
    match encoding:
        case "utf-8":
            config_encoding = "utf-8"
        case "latin-1":
            config_encoding = "latin-1"
        case _:
            msg = f"Invalid encoding in replay artifact: {encoding!r}"
            raise ValueError(msg)
    if (
        (incomplete is not None and not isinstance(incomplete, str))
        or (difference is not None and not isinstance(difference, str))
        or type(scrollback) is not int
        or scrollback < 0
    ):
        raise ValueError(_INVALID_VIEW)
    if incomplete is None and scrollback > _MAX_CELLS:
        msg = "Replay scrollback exceeds capture limits"
        raise ValueError(msg)
    if expected is not None:
        _lines(expected, "Invalid expected rows in replay artifact")
    start = _extent(rows, cols, bounded=incomplete is None)
    viewport = _extent(view_rows, view_cols, bounded=False)
    lines = _lines(actual, _INVALID_VIEW)
    if (
        len(lines) != viewport.rows
        or type(y) is not int
        or type(x) is not int
        or not 0 <= y < viewport.rows
        or not 0 <= x < viewport.cols
    ):
        raise ValueError(_INVALID_VIEW)
    cursor = Position(y, x)
    actions = _actions(events)
    output = [f"size: {viewport.cols}x{viewport.rows}"]
    if difference is not None:
        output.append(_printable(difference))
    result = 1
    if incomplete is not None:
        output.append(f"Replay unavailable: {_printable(incomplete)}")
    else:
        terminal = Terminal(
            rows=start.rows,
            cols=start.cols,
            config=Config(encoding=config_encoding, scrollback=scrollback),
        )
        for action in actions:
            if isinstance(action, bytes):
                step = chunk_size or max(1, len(action))
                for offset in range(0, len(action), step):
                    terminal.feed(action[offset : offset + step])
            else:
                size, reflow = action
                terminal.resize(rows=size.rows, cols=size.cols, reflow=reflow)
        frame = terminal.working_frame()
        point = frame.cursor
        assert point is not None  # A standalone terminal owns its cursor.
        box = serialize_vt_snapshot(frame, include_cursor_shape=True)
        if (
            box == saved_box
            and frame.lines == lines
            and frame.size == viewport
            and point.position == cursor
            and point.pending_wrap == wrap
        ):
            result = 0
        else:
            output.append("Replayed frame differs from the artifact")
        output.append(box)
        lines = frame.lines
        cursor = point.position
    output.extend(f"row {index}: {line!r}" for index, line in enumerate(lines))
    output.append(f"cursor: ({cursor.row}, {cursor.col})")
    return "\n".join(output), result


def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class UnavailableView(t.NamedTuple):
    """A bounded observed viewport from a failed pytest capture."""

    tag: t.Literal["unavailable"]
    reason: t.Literal["initial", "position"]
    rows: int
    cols: int
    lines: tuple[str, ...]
    difference: str | None

    @classmethod
    def capture(
        cls, view: Region, *, initial: bool, difference: str | None
    ) -> UnavailableView:
        return cls(
            "unavailable",
            "position" if initial else "initial",
            view.rows,
            view.cols,
            tuple(_excerpt(row.text, 256) for row in view.grid[:32]),
            None if difference is None else _excerpt(difference, _MAX_DIAGNOSTIC),
        )

    @classmethod
    def read(cls, data: object) -> UnavailableView:
        match data:
            case (
                "unavailable",
                ("initial" | "position") as reason,
                int(rows),
                int(cols),
                tuple(lines),
                difference,
            ) if (
                type(rows) is int
                and type(cols) is int
                and min(rows, cols) >= 0
                and len(lines) <= min(rows, 32)
                and all(isinstance(s, str) and len(s) <= 256 for s in lines)
                and (
                    difference is None
                    or (
                        isinstance(difference, str)
                        and len(difference) <= _MAX_DIAGNOSTIC
                    )
                )
            ):
                return cls(
                    "unavailable",
                    "initial" if reason == "initial" else "position",
                    rows,
                    cols,
                    lines,
                    difference,
                )
            case _:
                msg = "invalid incomplete pytest observation"
                raise CheckpointError(msg)

    def output(self) -> str:
        cause = (
            "initial state was not retained"
            if self.reason == "initial"
            else "observation is outside the retained interval"
        )
        result = [
            f"Replay unavailable: {cause}",
            f"observed size: {self.cols}x{self.rows}",
        ]
        if self.difference:
            result.extend(_printable(line) for line in self.difference.splitlines())
        result.extend(
            f"row {i}: {_printable(repr(line))}" for i, line in enumerate(self.lines)
        )
        if self.rows > len(self.lines):
            result.append(f"{self.rows - len(self.lines)} additional rows")
        return "\n".join(result)


class AssertionView(t.NamedTuple):
    """Coordinates and stable presentation digest of a pytest assertion."""

    buffer: t.Literal["published", "primary", "alternate"]
    cropped: bool
    top: int
    left: int
    rows: int
    cols: int
    digest: bytes
    difference: str | None = None

    @property
    def diagnostic(self) -> str | None:
        if not self.difference:
            return None
        return "\n".join(_printable(line) for line in self.difference.splitlines())

    @staticmethod
    def _digest(
        view: Region,
        *,
        earlier: _EarlierGolden | None = None,
        fill_spacers: bool = True,
    ) -> bytes:
        cursor = view.cursor
        extra = (
            view.lines,
            (cursor.blinking, cursor.pending_wrap) if cursor else None,
            tuple(sorted(view.modes)) if isinstance(view, Frame) else None,
        )
        picture = _golden(
            view, colors="resolved", fill_spacers=fill_spacers, _recording_v1=earlier
        )
        text = picture.serialize()
        if earlier is not None:
            text = text.replace("libvt-frame 2 ", "libvt-frame 1 ", 1)
        h = hashlib.sha256(text.encode())
        h.update(repr(extra).encode())
        return h.digest()

    @classmethod
    def capture(cls, view: Region, difference: str) -> AssertionView:
        if isinstance(view, Frame) and view._source_revision is not None:
            view = view.viewport()
        buffer: t.Literal["published", "primary", "alternate"] = (
            "primary"
            if view.revision.view == -1
            else "alternate"
            if view.revision.view == -2
            else "published"
        )
        return cls(
            buffer,
            not isinstance(view, Frame),
            view._history_start + view._source_at.row,
            view._source_at.col,
            view.rows,
            view.cols,
            cls._digest(view),
            _excerpt(difference, _MAX_DIAGNOSTIC),
        )

    @classmethod
    def read(cls, data: object) -> AssertionView:
        if isinstance(data, tuple) and len(data) == 7:
            data = (*data, None)
        match data:
            case (
                ("published" | "primary" | "alternate") as buffer,
                bool(cropped),
                int(y),
                int(x),
                int(rows),
                int(cols),
                bytes(digest),
                difference,
            ) if (
                all(type(n) is int and n >= 0 for n in (y, x, rows, cols))
                and len(digest) == 32
                and (
                    difference is None
                    or (
                        isinstance(difference, str)
                        and len(difference) <= _MAX_DIAGNOSTIC
                    )
                )
            ):
                label: t.Literal["published", "primary", "alternate"]
                if buffer == "published":
                    label = "published"
                elif buffer == "primary":
                    label = "primary"
                else:
                    label = "alternate"
                return cls(label, cropped, y, x, rows, cols, digest, difference)
            case _:
                msg = "invalid asserted observation in recording"
                raise CheckpointError(msg)

    def output(self, terminal: Terminal) -> tuple[str, int]:
        full = (
            terminal.frame
            if self.buffer == "published"
            else terminal.working_frame(buffer=self.buffer)
        )
        if self.cropped:
            y = slice(self.top, self.top + self.rows)
            x = slice(self.left, self.left + self.cols)
            # Version one allows both viewport and retained-row coordinates.
            # Project only the requested rows, even with deep scrollback.
            offset = len(full.history) - self.top
            retained = (
                full._history_region(offset, self.rows)[:, x]
                if offset > 0
                else full[-offset : self.rows - offset, x]
            )
            regions = (full[y, x], retained)
        else:
            regions = (full,)
        versions: tuple[_EarlierGolden, ...] = ("with-gaps",)
        if self.difference is None:
            # The first writers recorded extents alone, without the diagnostic.
            versions += ("before-gaps", "before-underline", "before-padding")
        for region in regions:
            if self._digest(region) == self.digest:
                return region.text, 0
            for version in versions:
                # Version one initially omitted padding before a wrapped glyph.
                if (
                    self._digest(region, earlier=version, fill_spacers=False)
                    == self.digest
                ):
                    return region.text, 0
            if (
                self.difference is None
                and self._digest(region, earlier="before-padding") == self.digest
            ):
                return region.text, 0
        return "Replayed frame differs from the artifact\n" + regions[0].text, 1
