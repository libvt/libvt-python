"""Compose published frames in physical cells and paint their differences as VT."""

from __future__ import annotations

import dataclasses
import itertools
from collections import abc

from ._packed import as_packed
from ._paint import (
    _all_retained_halves,
    _VtPainter,
    displayable,
    erased,
    pending_cursor_delta,
    retained_half,
    vt_frame,
)
from .config import _DEFAULT_CONFIG
from .frame import (
    BLANK,
    Cursor,
    Frame,
    Position,
    Rect,
    Revision,
    Row,
    _SourceScope,
    _spacer_pair,
)
from .grid import geometry
from .style import Appearance

_ORIGIN = Position(0, 0)


def _unwrapped(row: Row) -> Row:
    """Return the row without its wrap, with a spacer at its end turned into a blank.

    A spacer that completes a wide glyph stays, so the glyph keeps both halves.
    """
    cells = row.cells
    if cells[-1].role == "spacer" and not _spacer_pair(cells, len(cells) - 1):
        cells = (*cells[:-1], erased(cells[-1]))
    return as_packed(Row(cells))


class Surface:
    """A mutable compositor whose published frames are immutable."""

    def __init__(self, rows: int, cols: int) -> None:
        size = geometry(rows, cols, _DEFAULT_CONFIG)
        self._size = size
        row = as_packed(Row((BLANK,) * cols))
        self._rows: list[Row] = [row] * rows
        self._cursor = Cursor(Position(0, 0), visible=False)
        self._scope = _SourceScope()
        self._appearance: Appearance | None = None
        self._serial = 0
        self._frame: Frame | None = None

    def blit(
        self,
        frame: Frame,
        at: Position = _ORIGIN,
        src_rect: Rect | None = None,
    ) -> None:
        """Copy intersecting source cells and translate the cursor into the surface.

        A wrap spacer copied without the row it ends becomes a blank. A spacer that
        completes a wide glyph stays when the copy holds both, and a copy that cuts
        the pair erases the glyph's other half.
        """
        source = src_rect if src_rect is not None else Rect(0, 0, *frame.size)
        if source.rows < 0 or source.cols < 0:
            msg = "source rectangle extents must be nonnegative"
            raise ValueError(msg)
        dy, dx = at.row - source.row, at.col - source.col
        top = max(0, source.row, -dy)
        left = max(0, source.col, -dx)
        bottom = min(frame.rows, source.row + source.rows, self._size.rows - dy)
        right = min(frame.cols, source.col + source.cols, self._size.cols - dx)
        if top >= bottom or left >= right:
            return
        start, stop = left + dx, right + dx
        whole = start == left == 0 and stop == frame.cols == self._size.cols
        covers_surface = whole and top + dy == 0 and bottom + dy == self._size.rows
        changed = (self._appearance is None or covers_surface) and (
            self._appearance != frame.appearance
        )
        if changed:
            self._appearance = frame.appearance
        for y in range(top, bottom):
            target_y = y + dy
            prior = self._rows[target_y]
            incoming = frame.grid[y]
            if whole:
                row = incoming
                if incoming.wrapped and target_y == self._size.rows - 1:
                    # The bottom row has no row below to wrap into.
                    row = _unwrapped(incoming)
            else:
                cells = list(prior)
                # A copied row keeps no wrap, so its spacer has no glyph to precede,
                # unless the wide glyph it completes is in the copy.
                fragment = list(incoming.cells[left:right])
                for i, c in enumerate(fragment):
                    if c.role == "spacer" and not _spacer_pair(fragment, i):
                        fragment[i] = erased(c)
                if fragment[0].role == "continuation":
                    fragment[0] = erased(fragment[0])
                if fragment[-1].width == 2:
                    fragment[-1] = erased(fragment[-1])
                if start and (
                    cells[start].role == "continuation" or _spacer_pair(cells, start)
                ):
                    cells[start - 1] = erased(cells[start - 1])
                if stop < len(cells) and (
                    cells[stop].role == "continuation" or _spacer_pair(cells, stop)
                ):
                    cells[stop] = erased(cells[stop])
                cells[start:stop] = fragment
                row = as_packed(Row(tuple(cells), prior.wrapped and stop < len(cells)))
            if row != prior:
                self._rows[target_y] = row
                changed = True
        cursor = frame.cursor
        if cursor and top <= cursor.row < bottom and left <= cursor.col < right:
            position = Position(cursor.row + dy, cursor.col + dx)
            updated = dataclasses.replace(
                cursor,
                position=position,
                pending_wrap=cursor.pending_wrap
                and position.col == self._size.cols - 1,
            )
        elif (
            top + dy <= self._cursor.row < bottom + dy
            and start <= self._cursor.col < stop
        ):
            updated = dataclasses.replace(
                self._cursor, visible=False, pending_wrap=False
            )
        else:
            updated = self._cursor
        if changed or updated != self._cursor:
            self._cursor = updated
            self._serial += 1
            self._frame = None

    def to_frame(self) -> Frame:
        """Read the last composition while earlier frames retain their cells."""
        if self._frame is None:
            self._frame = Frame(
                tuple(self._rows),
                self._size.cols,
                self._cursor,
                Revision(0, 0, self._serial, _scope=self._scope),
                appearance=self._appearance or Appearance(_DEFAULT_CONFIG.theme),
            )
        return self._frame

    @property
    def frame(self) -> Frame:
        """Return the last composed frame, satisfying ``FrameSource``."""
        return self.to_frame()


def _intervals(before: Row, after: Row) -> abc.Iterator[tuple[int, int]]:
    """Expand changed intervals to include both halves of intersected glyphs."""
    old, new = before.cells, after.cells
    start = stop = 0
    for col, (a, b) in enumerate(zip(old, new, strict=True)):
        if a == b:
            continue
        lo = max(0, col - int(a.role == "continuation" or b.role == "continuation"))
        hi = min(len(new), col + max(1, a.width, b.width))
        if lo > stop:
            if start < stop:
                yield start, stop
            start = lo
        stop = max(stop, hi)
    if start < stop:
        yield start, stop


def _paint_interval(
    painter: _VtPainter, row: Row, y: int, start: int, stop: int
) -> None:
    col = start
    for written, group in itertools.groupby(
        displayable(row, start, stop), key=lambda c: c.written
    ):
        cells = tuple(group)
        if written:
            painter.move(y, col)
            for cell in cells:
                if cell.width:
                    painter.glyph(cell)
            col += len(cells)
        else:
            for _, same_style in itertools.groupby(cells, key=lambda c: c.style):
                blanks = tuple(same_style)
                painter.move(y, col)
                painter.select(blanks[0])
                painter.out.append(f"\x1b[{len(blanks)}X")
                col += len(blanks)


def _needs_row_rebuild(before: Row, after: Row) -> bool:
    return after.text_used < before.text_used or any(retained_half(c) for c in after)


def diff_vt(previous: Frame | None, following: Frame, sync: bool = True) -> bytes:
    """Paint the changed display cells and cursor at the receiver's confirmed size.

    A spacer outside the last column of a wrapped row paints as a blank, unless it
    directly follows a wide glyph, whose second half it is.
    """
    if previous is not None and previous.size != following.size:
        msg = "resize the receiver, then pass previous=None to paint the new surface"
        raise ValueError(msg)
    wire = _vt_delta(previous, following)
    return b"\x1b[?2026h" + wire + b"\x1b[?2026l" if sync and wire else wire


def _vt_delta(previous: Frame | None, following: Frame) -> bytes:
    if (
        previous is not None
        and previous.grid == following.grid
        and previous.appearance == following.appearance
    ):
        if previous.cursor == following.cursor:
            return b""
        if (controls := pending_cursor_delta(previous, following)) is not None:
            return controls
    full = (
        previous is None
        or previous.appearance != following.appearance
        or (following.cursor is not None and following.cursor.pending_wrap)
        or any(
            before != after
            and (
                _all_retained_halves(after)
                or before.wrapped != after.wrapped
                # Erasing the last column can remove the wrapped glyph on the next row.
                or (
                    after.wrapped
                    and (before[-1] != after[-1] or _needs_row_rebuild(before, after))
                )
                or (y > 0 and following.grid[y - 1].wrapped)
            )
            for y, (before, after) in enumerate(
                zip(previous.grid, following.grid, strict=True)
            )
        )
    )
    if previous is None or full:
        return vt_frame(following, previous=previous)
    painter = _VtPainter(following, incremental=True)
    for y, (before, after) in enumerate(
        zip(previous.grid, following.grid, strict=True)
    ):
        if before == after:
            continue
        if _needs_row_rebuild(before, after):
            # Rebuild the row, including the original pen on retained wide halves.
            painter.move(y, 0)
            painter.select(BLANK)
            painter.out.append("\x1b[2K")
            painter.prepare_halves(after, y)
            painter.row(after, y, False)
        else:
            for start, stop in _intervals(before, after):
                _paint_interval(painter, after, y, start, stop)
    return painter.finish(following)


__all__ = ["Surface", "diff_vt"]
