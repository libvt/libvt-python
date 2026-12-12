"""Opt-in native apply for ordinary text and line controls on packed rows."""

from __future__ import annotations

import ctypes
import os
from typing import TYPE_CHECKING

from .._packed import _COLUMN, PackedCells, PackedRow
from ..frame import BLANK, Position

if TYPE_CHECKING:
    from ..terminal import Terminal

_MAX_VIEWPORT_BYTES = 4 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 1024 * 1024
_WRAPPED = 1
_MODIFIED = 2


class _Cursor(ctypes.Structure):
    _fields_ = [
        ("rows", ctypes.c_size_t),
        ("cols", ctypes.c_size_t),
        ("row", ctypes.c_size_t),
        ("col", ctypes.c_size_t),
        ("anchor_row", ctypes.c_size_t),
        ("anchor_col", ctypes.c_size_t),
        ("scrolls", ctypes.c_size_t),
        ("capacity", ctypes.c_size_t),
        ("glyph", ctypes.c_uint64),
        ("last", ctypes.c_int),
        ("pending", ctypes.c_int),
        ("options", ctypes.c_uint),
        ("base", ctypes.c_size_t),
    ]

    row: int
    col: int
    anchor_row: int
    anchor_col: int
    scrolls: int
    glyph: int
    last: int
    pending: int


class _RowMetrics(ctypes.Structure):
    _fields_ = [
        ("used", ctypes.c_size_t),
        ("written", ctypes.c_size_t),
        ("charge", ctypes.c_size_t),
    ]

    used: int
    written: int
    charge: int


class _Workspace:
    """Keep writable ring bytes apart from every published row."""

    def __init__(self, rows: tuple[PackedRow, ...], stride: int) -> None:
        self.current = rows
        self.stride = stride
        self.base = 0
        self.viewport = bytearray().join(row._columns.raw() for row in rows)
        self.marks = bytearray(int(row.wrapped) for row in rows)
        self.tabs = bytearray(stride // _COLUMN.size)
        self._known_tabs: set[int] | None = None
        self._bound: tuple[ctypes.Array[ctypes.c_uint8], ...] | None = None
        self.extents: ctypes.Array[_RowMetrics] | None = None

    def bind(self, tabs: set[int]) -> tuple[ctypes.Array[ctypes.c_uint8], ...]:
        if self._known_tabs != tabs:
            self.tabs[:] = bytes(len(self.tabs))
            for col in tabs:
                if 0 <= col < len(self.tabs):
                    self.tabs[col] = 1
            self._known_tabs = tabs.copy()
        if self._bound is None:
            self._bound = tuple(
                (ctypes.c_uint8 * len(buf)).from_buffer(buf)
                for buf in (self.viewport, self.marks, self.tabs)
            )
        return self._bound

    def sync(self, rows: tuple[PackedRow, ...]) -> int:
        copied = 0
        for y, (row, cached) in enumerate(zip(rows, self.current, strict=True)):
            if row is cached:
                continue
            slot = (self.base + y) % len(rows)
            start = slot * self.stride
            self.viewport[start : start + self.stride] = row._columns.raw()
            self.marks[slot] = int(row.wrapped)
            copied += self.stride
        self.current = rows
        return copied


class BulkInput:
    """Apply one accepted prefix and report the consumed byte count."""

    def __init__(
        self,
        library: str | os.PathLike[str],
        *,
        seed_extents: bool = False,
        persistent: bool = False,
        reuse_buffers: bool = False,
    ) -> None:
        apply = ctypes.CDLL(os.fspath(library)).libvt_apply_ascii_v3
        apply.argtypes = [
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.POINTER(_Cursor),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        apply.restype = ctypes.c_size_t
        self._apply = apply
        self._seed_extents = seed_extents
        self._persistent = persistent
        self._reuse_buffers = reuse_buffers
        self.calls = 0
        self.applied = 0
        self.viewport_bytes_in = 0

    def __call__(self, term: Terminal, raw: bytes) -> int:
        if len(raw) < 32 or not (32 <= raw[0] <= 126 or raw[0] in (9, 10, 13)):
            return 0
        grid = term._g
        rows, cols = grid.size
        stride = cols * _COLUMN.size
        if (
            not term._parser.ground
            or term._on_event is not None
            or term._pen != BLANK.style
            or term._link is not None
            or term._protected
            or term._single_shift is not None
            or term._charsets[term._charset] != "B"
            or 7 not in term._modes
            or 10004 in term._modes
            or grid.leading
            or grid.placements
            or grid.top
            or grid.left
            or grid.bottom != rows - 1
            or grid.right != cols - 1
            or grid.glyph_sequence + len(raw) >= 1 << 63
            or rows * stride > _MAX_VIEWPORT_BYTES
        ):
            return 0
        prior = tuple(grid.lines[row] for row in range(rows))
        if any(
            r._columns.needs_width_check or r._columns.extras or r._reflow_glyph
            for r in prior
        ):
            return 0
        anchor = grid.anchor
        if anchor is not None:
            ch = prior[anchor.row][anchor.col].text
            if len(ch) != 1 or not 32 <= ord(ch) <= 126:
                return 0

        retain = bool(grid.primary and grid.config.scrollback)
        persistent = self._persistent and not retain
        reuse = persistent and self._reuse_buffers
        workspace = term._bulk_workspace if persistent else None
        if (
            workspace is None
            or workspace.stride != stride
            or len(workspace.current) != rows
        ):
            workspace = _Workspace(prior, stride)
            self.viewport_bytes_in += rows * stride
            if persistent:
                term._bulk_workspace = workspace
        else:
            self.viewport_bytes_in += workspace.sync(prior)
        viewport = workspace.viewport
        marks = workspace.marks
        capacity = min(len(raw), max(1, _MAX_ARCHIVE_BYTES // stride)) if retain else 0
        archived = bytearray(capacity * stride)
        archived_marks = bytearray(capacity)
        screen = grid.config.profile.screen
        options = (
            int(10020 in term._modes)
            | int(screen.pending_wrap_phantom_col) << 1
            | int(screen.rep_uses_last_graphic) << 2
            | int(not grid.primary) << 3
            | int(retain) << 4
        )
        state = _Cursor(
            rows,
            cols,
            grid.y,
            grid.x,
            rows if anchor is None else anchor.row,
            0 if anchor is None else anchor.col,
            0,
            capacity,
            grid.glyph_sequence,
            -1,
            int(grid.pending),
            options,
            workspace.base,
        )
        if reuse:
            args = workspace.bind(grid.tabs)
            if self._seed_extents and workspace.extents is None:
                workspace.extents = (_RowMetrics * rows)()
            extents = workspace.extents
            consumed = int(
                self._apply(
                    raw, len(raw), ctypes.byref(state), *args, None, None, extents
                )
            )
        else:
            tabs = bytearray(cols)
            for col in grid.tabs:
                if 0 <= col < cols:
                    tabs[col] = 1
            buffers = (viewport, marks, tabs, archived, archived_marks)
            args = tuple(
                (ctypes.c_uint8 * len(buf)).from_buffer(buf) for buf in buffers
            )
            extents = (_RowMetrics * rows)() if self._seed_extents else None
            consumed = int(
                self._apply(raw, len(raw), ctypes.byref(state), *args, extents)
            )
        self.calls += 1
        self.applied += consumed
        if not consumed:
            return 0

        sequence = grid.sequence

        def row_at(
            ordinal: int,
            cells: memoryview,
            mark: int,
            extent: _RowMetrics | None = None,
        ) -> PackedRow:
            if ordinal < rows:
                original = prior[ordinal]
                if not mark & _MODIFIED:
                    return original
                identity = original.identity
                styles = original._columns.styles
            else:
                identity = sequence + ordinal - rows + 1
                styles = (BLANK.style,)
            return PackedRow.from_columns(
                PackedCells(bytes(cells), cols, styles, {}, needs_width_check=False),
                bool(mark & _WRAPPED),
                identity,
                metrics=(extent.used, extent.written, extent.charge)
                if extent is not None and mark & _MODIFIED
                else None,
            )

        if state.scrolls:
            if retain:
                past = memoryview(archived)
                for index in range(state.scrolls):
                    grid.remember(
                        row_at(
                            index,
                            past[index * stride : (index + 1) * stride],
                            archived_marks[index],
                        )
                    )
            grid.sequence += state.scrolls
            if grid.primary:
                grid.scrolled_total += state.scrolls
        present = memoryview(viewport)
        published = []
        next_base = (workspace.base + state.scrolls) % rows
        for row in range(rows):
            ordinal = state.scrolls + row
            slot = (next_base + row) % rows
            if state.scrolls or marks[slot] & _MODIFIED:
                start = slot * stride
                frozen = row_at(
                    ordinal,
                    present[start : start + stride],
                    marks[slot],
                    extents[slot] if extents is not None else None,
                )
                if not (reuse and state.scrolls):
                    grid.lines[row] = frozen
            else:
                frozen = prior[row]
            published.append(frozen)
        if reuse and state.scrolls:
            grid.lines[:] = published
        workspace.current = tuple(published)
        workspace.base = next_base
        grid.y, grid.x = state.row, state.col
        grid.pending = bool(state.pending)
        grid.anchor = (
            None
            if state.anchor_row == rows
            else Position(state.anchor_row, state.anchor_col)
        )
        grid.glyph_sequence = state.glyph
        if state.last >= 0:
            grid.last = chr(state.last) if state.last else ""
        return consumed


def select(
    term: Terminal,
    library: str | os.PathLike[str],
    *,
    seed_extents: bool = False,
    persistent: bool = False,
    reuse_buffers: bool = False,
) -> BulkInput:
    """Attach a caller-supplied shared object to this terminal."""
    bulk = BulkInput(
        library,
        seed_extents=seed_extents,
        persistent=persistent,
        reuse_buffers=reuse_buffers,
    )
    term._bulk_workspace = None
    term._bulk_input = bulk
    return bulk
