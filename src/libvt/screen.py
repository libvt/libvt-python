"""Zero-based screen buffer, lazy cell/row/region views, reflow, and dual screens."""

from __future__ import annotations

import bisect
import collections.abc
import enum
import operator
import sys
import typing as t
from dataclasses import dataclass

from libvt._grid import (
    _EMPTY_FROZEN_HISTORY,
    _PEN_BASE_MASK,
    FrozenRow,
    RowLike,
    _CellExt,
    _FrozenHistory,
    _HistoryBuffer,
    _Row,
    _RowGenCounter,
    make_cell_ext,
    pack_pen_base,
    raw_width_bits,
    unpack_style,
    unpack_width_role,
)
from libvt._ucd import (
    SAFE_NARROW_BMP_RE,
    WidthRole,
    display_width,
    segment_graphemes,
)
from libvt.config import DEFAULT_PROFILE, Profile
from libvt.graphics import GraphicsTracker, ImageMeta, ImagePlacement
from libvt.input import KittyKeyboardStack
from libvt.modes import Mode
from libvt.status import ProgramStatus
from libvt.style import DEFAULT_APPEARANCE, DEFAULT_STYLE, Appearance, Hyperlink, Style

if t.TYPE_CHECKING:
    from libvt.terminal import Snapshot

_ITEM0 = operator.itemgetter(0)


class CursorShape(enum.StrEnum):
    """Cursor glyph shape configured via ``DECSCUSR`` (``CSI Ps SP q``)."""

    BLOCK = "block"
    UNDERLINE = "underline"
    BAR = "bar"


@dataclass(frozen=True, slots=True)
class Cursor:
    """Zero-based cursor state on a :class:`Screen`.

    Attributes
    ----------
    row : int
        Zero-based row index in ``0..rows - 1``.
    col : int
        Zero-based column index in ``0..cols - 1``.
    visible : bool
        Whether the cursor is visible (``DECTCEM`` ``?25``).
    shape : CursorShape
        Visual cursor shape.
    blinking : bool
        Whether cursor blinking is active.
    pending_wrap : bool
        ``True`` when a glyph filled ``cols - 1`` under ``DECAWM`` and the
        next printable character will wrap to the next line.
    """

    row: int = 0
    col: int = 0
    visible: bool = True
    shape: CursorShape = CursorShape.BLOCK
    blinking: bool = True
    pending_wrap: bool = False


@dataclass(frozen=True, slots=True)
class ScrollRegion:
    """Inclusive zero-based scroll margin bounds (``DECSTBM`` / ``DECSLRM``).

    Attributes
    ----------
    top : int
        Top margin row index (inclusive, ``0``-based).
    bottom : int
        Bottom margin row index (inclusive, ``0``-based).
    left : int
        Left margin column index (inclusive, ``0``-based).
    right : int
        Right margin column index (inclusive, ``0``-based).
    """

    top: int
    bottom: int
    left: int
    right: int


@dataclass(frozen=True, slots=True)
class Cell:
    r"""Immutable view of a single terminal grid cell.

    Attributes
    ----------
    text : str
        Grapheme cluster string (``" "`` for narrow blanks, ``""`` for
        :attr:`WidthRole.SPACER_TAIL` and :attr:`WidthRole.SPACER_HEAD`).
    style : Style
        Unpacked SGR rendition attributes.
    width_role : WidthRole
        Column occupancy role (narrow, wide lead, or spacer).
    hyperlink : Hyperlink | None
        Active ``OSC 8`` hyperlink, when present.
    protected : bool
        ``DECSCA`` protection attribute respected by ``DECSED`` / ``DECSEL``.

    Examples
    --------
    >>> term = Terminal(rows=1, cols=8)
    >>> term.feed("\x1b[1;32m日\x1b[0mok".encode())
    >>> snap = term.committed
    >>> snap[0, 0].text, snap[0, 0].width, snap[0, 0].style.bold
    ('日', 2, True)
    >>> snap[0, 1].width_role.name, snap[0, 1].width
    ('SPACER_TAIL', 0)
    """

    text: str = " "
    style: Style = DEFAULT_STYLE
    width_role: WidthRole = WidthRole.NARROW
    hyperlink: Hyperlink | None = None
    protected: bool = False

    @property
    def width(self) -> int:
        """Return column width (``2`` wide, ``0`` spacer, ``1`` narrow)."""
        if self.width_role == WidthRole.WIDE:
            return 2
        if self.width_role in (WidthRole.SPACER_TAIL, WidthRole.SPACER_HEAD):
            return 0
        return 1

    @property
    def is_blank(self) -> bool:
        """Return ``True`` when the cell holds an unstyled narrow space."""
        return (
            self.text == " "
            and self.style == DEFAULT_STYLE
            and self.width_role == WidthRole.NARROW
            and self.hyperlink is None
        )


BLANK_CELL = Cell()


@dataclass(frozen=True, slots=True)
class RowRun:
    r"""Contiguous run of identically styled cells within a :class:`RowView`.

    Attributes
    ----------
    start_col : int
        Inclusive zero-based start column.
    end_col : int
        Exclusive zero-based end column.
    text : str
        Rendered text across ``start_col..end_col`` (omitting spacer empty strings).
    style : Style
        Shared :class:`~libvt.style.Style` across the run.
    hyperlink : Hyperlink | None
        Shared ``OSC 8`` hyperlink across the run, if any.

    Examples
    --------
    >>> term = Terminal(rows=1, cols=12)
    >>> term.feed(b"\x1b[1;32mPASS\x1b[0m  test")
    >>> [(r.start_col, r.end_col, r.text, r.style.bold) for r in term.committed[0].runs]
    [(0, 4, 'PASS', True), (4, 10, '  test', False)]
    """

    start_col: int
    end_col: int
    text: str
    style: Style = DEFAULT_STYLE
    hyperlink: Hyperlink | None = None


def _materialize_cell(row: RowLike, col: int) -> Cell:
    ch = row.char_at(col)
    word = row.attr_at(col)
    if word == 0 and ch == " ":
        return BLANK_CELL
    ext = row.ext_at(col)
    style = unpack_style(word, ext)
    role = unpack_width_role(word)
    hyperlink = ext.hyperlink if ext is not None else None
    protected = bool(ext is not None and ext.protected)
    return Cell(
        text=ch,
        style=style,
        width_role=role,
        hyperlink=hyperlink,
        protected=protected,
    )


def _normalize_index(idx: int, length: int, *, axis: str) -> int:
    norm = idx + length if idx < 0 else idx
    if norm < 0 or norm >= length:
        msg = f"{axis} index {idx} out of range for size {length}"
        raise IndexError(msg)
    return norm


def _slice_indices(s: slice, length: int) -> range:
    start, stop, step = s.indices(length)
    if step != 1:
        msg = "grid slices only support step=1"
        raise ValueError(msg)
    return range(start, stop)


def _frozen_row_runs(
    row: FrozenRow,
    start_c: int,
    limit: int,
) -> tuple[RowRun, ...]:
    """Coalesce ``(style, hyperlink)`` spans on *row* in ``O(runs + exts)``."""
    if not row.runs and not row.exts and row.cells is None:
        t_len = len(row.text)
        if limit <= t_len:
            txt = row.text[start_c:limit]
        elif start_c >= t_len:
            txt = " " * (limit - start_c)
        else:
            txt = row.text[start_c:t_len] + (" " * (limit - t_len))
        return (
            RowRun(
                start_col=start_c,
                end_col=limit,
                text=txt,
                style=DEFAULT_STYLE,
                hyperlink=None,
            ),
        )

    out: list[RowRun] = []
    runs = row.runs
    exts = row.exts
    r_len = len(runs)
    e_len = len(exts)
    r_idx = bisect.bisect_right(runs, start_c, key=_ITEM0) if r_len else 0
    e_idx = bisect.bisect_left(exts, start_c, key=_ITEM0) if e_len else 0

    has_cur = False
    run_start = start_c
    cur_style = DEFAULT_STYLE
    cur_link: Hyperlink | None = None
    buf: list[str] = []
    pos = start_c

    while pos < limit:
        if r_idx < r_len:
            raw_r_end, word = runs[r_idx]
            r_end = min(limit, raw_r_end)
        else:
            raw_r_end = limit + 1
            word = 0
            r_end = limit

        while e_idx < e_len and exts[e_idx][0] < pos:
            e_idx += 1
        if e_idx >= e_len:
            ext: _CellExt | None = None
            e_end = limit
        elif exts[e_idx][0] > pos:
            ext = None
            e_end = min(limit, exts[e_idx][0])
        else:
            ext = exts[e_idx][1]
            scan_c = pos + 1
            scan_i = e_idx + 1
            while (
                scan_c < r_end
                and scan_i < e_len
                and exts[scan_i][0] == scan_c
                and exts[scan_i][1] == ext
            ):
                scan_c += 1
                scan_i += 1
            e_end = scan_c
            e_idx = scan_i

        seg_end = min(r_end, e_end)
        if seg_end == raw_r_end:
            r_idx += 1

        role_bits = raw_width_bits(word)
        if role_bits in (int(WidthRole.SPACER_TAIL), int(WidthRole.SPACER_HEAD)):
            if not has_cur:
                cur_style = unpack_style(word, ext)
                cur_link = ext.hyperlink if ext is not None else None
                run_start = pos
                has_cur = True
            pos = seg_end
            continue

        if row.cells is not None:
            c_len = len(row.cells)
            if seg_end <= c_len:
                seg_txt = "".join(row.cells[pos:seg_end])
            elif pos >= c_len:
                seg_txt = " " * (seg_end - pos)
            else:
                seg_txt = "".join(row.cells[pos:c_len]) + (" " * (seg_end - c_len))
        else:
            t_len = len(row.text)
            if seg_end <= t_len:
                seg_txt = row.text[pos:seg_end]
            elif pos >= t_len:
                seg_txt = " " * (seg_end - pos)
            else:
                seg_txt = row.text[pos:t_len] + (" " * (seg_end - t_len))

        st = unpack_style(word, ext)
        lnk = ext.hyperlink if ext is not None else None
        if not has_cur:
            run_start = pos
            cur_style = st
            cur_link = lnk
            buf = [seg_txt]
            has_cur = True
        elif st != cur_style or lnk != cur_link:
            out.append(
                RowRun(
                    start_col=run_start,
                    end_col=pos,
                    text="".join(buf),
                    style=cur_style,
                    hyperlink=cur_link,
                ),
            )
            run_start = pos
            cur_style = st
            cur_link = lnk
            buf = [seg_txt]
        else:
            buf.append(seg_txt)
        pos = seg_end

    out.append(
        RowRun(
            start_col=run_start,
            end_col=limit,
            text="".join(buf),
            style=cur_style,
            hyperlink=cur_link,
        ),
    )
    return tuple(out)


def _format_display_row(row: RowLike, start_c: int, stop_c: int) -> str:
    """Format ``row[start_c:stop_c]`` padded and clipped to column width."""
    if stop_c <= start_c:
        return ""
    if isinstance(row, _Row):
        if not row.has_wide:
            r_cols = row.cols
            if stop_c <= r_cols:
                return row.slice_text(start_c, stop_c)
            if start_c >= r_cols:
                return " " * (stop_c - start_c)
            return row.slice_text(start_c, r_cols) + (" " * (stop_c - r_cols))
    elif not row.runs and row.cells is None:
        t_len = len(row.text)
        if stop_c <= t_len:
            return row.text[start_c:stop_c]
        if start_c >= t_len:
            return " " * (stop_c - start_c)
        return row.text[start_c:t_len] + (" " * (stop_c - t_len))

    limit = max(start_c, min(stop_c, row.used))
    parts: list[str] = []
    for c in range(start_c, limit):
        role = raw_width_bits(row.attr_at(c))
        if role == int(WidthRole.SPACER_TAIL):
            if c == start_c:
                parts.append(" ")
        elif role == int(WidthRole.SPACER_HEAD):
            parts.append(" ")
        elif role == int(WidthRole.WIDE):
            parts.append(row.char_at(c) if c + 1 < stop_c else " ")
        else:
            parts.append(row.char_at(c))
    if stop_c > limit:
        parts.append(" " * (stop_c - limit))
    return "".join(parts)


class RowView(collections.abc.Sequence[Cell]):
    r"""Read-only sequence view over one live viewport or scrollback row.

    A whole live row follows its backing row's width. A slice retains its
    selected columns and clips them to the live width. Frozen rows keep their
    captured width.

    Examples
    --------
    >>> term = Terminal(rows=2, cols=8)
    >>> term.feed(b"long_line")
    >>> row0 = term.committed[0]
    >>> row0.text, row0.wrapped, len(row0)
    ('long_lin', True, 8)
    """

    __slots__ = ("_col_range", "_row", "_row_idx", "_screen")

    def __init__(
        self,
        row: RowLike,
        col_range: range | None = None,
        *,
        screen: Screen | None = None,
        row_idx: int = -1,
    ) -> None:
        self._row = row
        self._screen = screen
        self._row_idx = row_idx
        self._col_range = col_range

    def _current_row(self) -> RowLike:
        if self._screen is not None and 0 <= self._row_idx < len(self._screen._rows):
            return self._screen._rows[self._row_idx]
        return self._row

    def _columns_for(self, row: RowLike) -> range:
        cols = self._col_range
        if cols is None:
            return range(row.cols)
        if isinstance(row, _Row) and cols.stop > row.cols:
            return range(cols.start, row.cols, cols.step)
        return cols

    @property
    def columns(self) -> range:
        """Return the source columns currently visible through this row."""
        return self._columns_for(self._current_row())

    @property
    def used(self) -> int:
        """Return the number of visible columns through the last written cell."""
        row = self._current_row()
        cols = self._columns_for(row)
        return max(0, min(cols.stop, row.used) - cols.start)

    @property
    def text_used(self) -> int:
        """Return the visible text extent, excluding trailing background-only cells."""
        row = self._current_row()
        cols = self._columns_for(row)
        return max(0, min(cols.stop, row.text_used) - cols.start)

    @property
    def full_row(self) -> RowView:
        """Return the uncropped row with the same live or frozen backing."""
        if self._col_range is None:
            return self
        return RowView(self._current_row(), screen=self._screen, row_idx=self._row_idx)

    @property
    def wrapped(self) -> bool:
        """Return ``True`` when this row soft-wrapped onto the next line."""
        return self._current_row().wrapped

    @property
    def text(self) -> str:
        """Return right-trimmed rendered text for this row slice."""
        row = self._current_row()
        cols = self._columns_for(row)
        row_t_used = (
            row.text_used
            if isinstance(row, _Row)
            else (len(row.cells) if row.cells is not None else len(row.text))
        )
        if cols.start == 0 and cols.stop >= row_t_used:
            return row.rstrip_text()
        limit = min(cols.stop, row_t_used)
        if limit <= cols.start:
            return ""
        if isinstance(row, _Row):
            raw = row.slice_text(cols.start, limit)
        else:
            raw = "".join(row.char_at(c) for c in range(cols.start, limit))
        return raw.rstrip(" ")

    @property
    def display_text(self) -> str:
        """Return space-padded text spanning ``len(self)`` terminal columns."""
        row = self._current_row()
        cols = self._columns_for(row)
        return _format_display_row(row, cols.start, cols.stop)

    @property
    def runs(self) -> tuple[RowRun, ...]:
        """Return coalesced ``(style, hyperlink)`` spans up to ``used`` columns."""
        row = self._current_row()
        cols = self._columns_for(row)
        limit = min(cols.stop, row.used)
        start_c = cols.start
        if limit <= start_c:
            return ()
        if isinstance(row, FrozenRow):
            return _frozen_row_runs(row, start_c, limit)
        out: list[RowRun] = []
        run_start = start_c
        first_ext = row.ext_at(start_c)
        cur_style = unpack_style(row.attr_at(start_c), first_ext)
        cur_link = first_ext.hyperlink if first_ext is not None else None
        buf: list[str] = []

        for c in range(start_c, limit):
            word = row.attr_at(c)
            role_bits = raw_width_bits(word)
            if role_bits in (int(WidthRole.SPACER_TAIL), int(WidthRole.SPACER_HEAD)):
                continue
            ext = row.ext_at(c)
            st = unpack_style(word, ext)
            lnk = ext.hyperlink if ext is not None else None
            ch = row.char_at(c)
            if st != cur_style or lnk != cur_link:
                out.append(
                    RowRun(
                        start_col=run_start,
                        end_col=c,
                        text="".join(buf),
                        style=cur_style,
                        hyperlink=cur_link,
                    ),
                )
                run_start = c
                cur_style = st
                cur_link = lnk
                buf = [ch]
            else:
                buf.append(ch)

        out.append(
            RowRun(
                start_col=run_start,
                end_col=limit,
                text="".join(buf),
                style=cur_style,
                hyperlink=cur_link,
            ),
        )
        return tuple(out)

    def __len__(self) -> int:
        """Return column count in this view."""
        return len(self._columns_for(self._current_row()))

    @t.overload
    def __getitem__(self, index: int) -> Cell: ...

    @t.overload
    def __getitem__(self, index: slice) -> RowView: ...

    def __getitem__(self, index: int | slice) -> Cell | RowView:
        """Index one :class:`Cell` or slice a sub-range :class:`RowView`."""
        row = self._current_row()
        cols = self._columns_for(row)
        if isinstance(index, slice):
            sub = _slice_indices(index, len(cols))
            base = cols.start
            return RowView(
                row,
                range(base + sub.start, base + sub.stop),
                screen=self._screen,
                row_idx=self._row_idx,
            )
        norm = _normalize_index(index, len(cols), axis="col")
        return _materialize_cell(row, cols.start + norm)

    def __eq__(self, other: object) -> bool:
        """Compare two :class:`RowView` instances by wrapped state and cells."""
        if self is other:
            return True
        if not isinstance(other, RowView):
            return NotImplemented
        r1 = self._current_row()
        r2 = other._current_row()
        c1 = self._columns_for(r1)
        c2 = other._columns_for(r2)
        if len(c1) != len(c2):
            return False
        if r1 is r2 and c1 == c2:
            return True
        if c1 == c2 and c1.start == 0 and c1.step == 1:
            f1 = r1.freeze() if isinstance(r1, _Row) else r1
            f2 = r2.freeze() if isinstance(r2, _Row) else r2
            if c1.stop >= max(f1.used, f2.used):
                return _frozen_content_key(f1) == _frozen_content_key(f2)
        if r1.wrapped != r2.wrapped:
            return False
        return all(a == b for a, b in zip(self, other, strict=True))


def _frozen_content_key(
    fr: FrozenRow,
) -> tuple[
    bool,
    str,
    tuple[tuple[int, int], ...],
    tuple[tuple[int, _CellExt], ...],
    tuple[str, ...] | None,
]:
    return (
        fr.wrapped,
        fr.text,
        fr.runs,
        fr.exts,
        fr.cells,
    )


def _row_view_to_full_frozen(value: object) -> tuple[int, FrozenRow] | None:
    if not isinstance(value, RowView):
        return None
    r = value._current_row()
    fr = r.freeze() if isinstance(r, _Row) else r
    cols = value._columns_for(r)
    if cols.start == 0 and cols.step == 1 and len(cols) >= fr.used:
        return len(cols), fr
    return None


class _HistoryView(collections.abc.Sequence[RowView]):
    """Lazy ``O(1)`` immutable sequence view over scrollback :class:`RowView` lines."""

    __slots__ = ("_cols", "_data", "_range")

    def __init__(
        self,
        data: _FrozenHistory | None = None,
        index_range: range | None = None,
        *,
        cols: int | None = None,
    ) -> None:
        eff = _EMPTY_FROZEN_HISTORY if data is None else data
        self._data = eff
        self._range = range(len(eff)) if index_range is None else index_range
        self._cols = cols

    def _eff_cols(self, fr: FrozenRow) -> int:
        if self._cols is None:
            return fr.cols
        return max(self._cols, fr.used)

    def _wrap_row(self, fr: FrozenRow) -> RowView:
        return RowView(fr, range(self._eff_cols(fr)))

    def __len__(self) -> int:
        """Return number of scrollback rows in this view."""
        return len(self._range)

    def __bool__(self) -> bool:
        """Return ``True`` when at least one scrollback row is present."""
        return bool(self._range)

    @t.overload
    def __getitem__(self, index: int) -> RowView: ...

    @t.overload
    def __getitem__(self, index: slice) -> _HistoryView: ...

    def __getitem__(self, index: int | slice) -> RowView | _HistoryView:
        """Index one :class:`RowView` in ``O(1)`` or slice a sub-view."""
        if isinstance(index, slice):
            return _HistoryView(self._data, self._range[index], cols=self._cols)
        if isinstance(index, bool) or not isinstance(index, int):
            msg = f"history indices must be int or slice, got {type(index).__name__}"
            raise TypeError(msg)
        return self._wrap_row(self._data.at(self._range[index]))

    def __contains__(self, value: object) -> bool:
        """Return ``True`` when *value* matches a scrollback :class:`RowView`."""
        if not isinstance(value, RowView):
            return False
        v_len = len(value)
        if self._cols is not None and v_len < self._cols:
            return False
        full = _row_view_to_full_frozen(value)
        r = self._range
        if full is None:
            at = self._data.at
            return any(
                self._eff_cols(fr := at(idx)) == v_len and self._wrap_row(fr) == value
                for idx in r
            )
        v_cols, target_fr = full
        target_key = _frozen_content_key(target_fr)
        if r.start == 0 and r.stop == len(self._data) and r.step == 1:
            return any(
                self._eff_cols(fr) == v_cols and _frozen_content_key(fr) == target_key
                for fr in self._data
            )
        at = self._data.at
        return any(
            self._eff_cols(fr := at(idx)) == v_cols
            and _frozen_content_key(fr) == target_key
            for idx in r
        )

    def count(self, value: object) -> int:
        """Return count of scrollback rows equal to *value*."""
        if not isinstance(value, RowView):
            return 0
        v_len = len(value)
        if self._cols is not None and v_len < self._cols:
            return 0
        full = _row_view_to_full_frozen(value)
        at = self._data.at
        if full is None:
            return sum(
                1
                for idx in self._range
                if self._eff_cols(fr := at(idx)) == v_len
                and self._wrap_row(fr) == value
            )
        v_cols, target_fr = full
        target_key = _frozen_content_key(target_fr)
        return sum(
            1
            for idx in self._range
            if self._eff_cols(fr := at(idx)) == v_cols
            and _frozen_content_key(fr) == target_key
        )

    def index(
        self,
        value: object,
        start: int = 0,
        stop: int = sys.maxsize,
    ) -> int:
        """Return first zero-based index of *value* in ``[start, stop)``."""
        if isinstance(value, RowView):
            v_len = len(value)
            if self._cols is None or v_len >= self._cols:
                sub_indices = range(len(self._range))[start:stop]
                full = _row_view_to_full_frozen(value)
                at = self._data.at
                if full is None:
                    for pos in sub_indices:
                        fr = at(self._range[pos])
                        if self._eff_cols(fr) == v_len and self._wrap_row(fr) == value:
                            return pos
                else:
                    v_cols, target_fr = full
                    target_key = _frozen_content_key(target_fr)
                    for pos in sub_indices:
                        fr = at(self._range[pos])
                        if (
                            self._eff_cols(fr) == v_cols
                            and _frozen_content_key(fr) == target_key
                        ):
                            return pos
        msg = "RowView is not in history"
        raise ValueError(msg)

    def __iter__(self) -> collections.abc.Iterator[RowView]:
        """Yield :class:`RowView` items across this view."""
        r = self._range
        if not r:
            return
        if r.start == 0 and r.stop == len(self._data) and r.step == 1:
            for fr in self._data:
                yield self._wrap_row(fr)
            return
        at = self._data.at
        for idx in r:
            yield self._wrap_row(at(idx))

    def __reversed__(self) -> collections.abc.Iterator[RowView]:
        """Yield :class:`RowView` items in reverse order."""
        at = self._data.at
        for idx in reversed(self._range):
            yield self._wrap_row(at(idx))

    def __eq__(self, other: object) -> bool:
        """Compare two :class:`_HistoryView` instances by view-width rows."""
        if self is other:
            return True
        if not isinstance(other, _HistoryView):
            return NotImplemented
        if len(self._range) != len(other._range):
            return False
        if not self._range:
            return True
        if (
            self._data is other._data
            and self._range == other._range
            and self._cols == other._cols
        ):
            return True
        return all(
            self._eff_cols(f1 := self._data.at(i))
            == other._eff_cols(f2 := other._data.at(j))
            and _frozen_content_key(f1) == _frozen_content_key(f2)
            for i, j in zip(self._range, other._range, strict=True)
        )

    def __repr__(self) -> str:
        """Return concise summary representation."""
        return f"HistoryView(len={len(self._range)})"


class RegionView(collections.abc.Sequence[RowView]):
    r"""Read-only 2D rectangular slice view over ``(rows, cols)``.

    A live region follows the width of its retained rows. Regions from a
    snapshot or its viewport use the geometry captured with the frame.

    Examples
    --------
    >>> from libvt.testing import serialize_vt_snapshot
    >>> term = Terminal(rows=3, cols=10)
    >>> term.feed(b"header\r\n\x1b[1mitem 1\x1b[0m\r\nitem 2")
    >>> region = term.committed[1:3, 0:6]
    >>> print(serialize_vt_snapshot(region))
    size=6x2 region=True
    ┌──────┐
    │item 1│
    │item 2│
    └──────┘
    styles:
      r0[0..6]: bold
    """

    __slots__ = ("_col_range", "_live_rows", "_parent_cols", "_rows")

    def __init__(
        self,
        rows: collections.abc.Sequence[RowLike],
        col_range: range,
        *,
        parent_cols: int | None = None,
        live: bool = True,
    ) -> None:
        self._rows = tuple(rows)
        self._live_rows = (
            tuple(row for row in self._rows if isinstance(row, _Row)) if live else ()
        )
        self._col_range = col_range
        self._parent_cols = (
            max((row.cols for row in self._rows), default=col_range.stop)
            if parent_cols is None
            else parent_cols
        )

    def _source_width(self) -> int:
        if self._live_rows:
            return min(row.cols for row in self._live_rows)
        return self._parent_cols

    @property
    def columns(self) -> range:
        """Return the selected column coordinates in the source grid."""
        columns = self._col_range
        if self._live_rows and (width := self._source_width()) < columns.stop:
            return range(columns.start, width, columns.step)
        return columns

    @property
    def rows(self) -> int:
        """Return height of this region in rows."""
        return len(self._rows)

    @property
    def cols(self) -> int:
        """Return width of this region in columns."""
        return len(self.columns)

    @property
    def lines(self) -> tuple[str, ...]:
        """Return right-trimmed text for each row in the region."""
        return tuple(row.text for row in self)

    @property
    def display_lines(self) -> tuple[str, ...]:
        """Return space-padded text of width ``cols`` for each row in the region."""
        return tuple(row.display_text for row in self)

    @property
    def text(self) -> str:
        """Return newline-joined text with trailing empty rows omitted."""
        lines = list(self.lines)
        while lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines)

    @property
    def unwrapped_text(self) -> str:
        r"""Return newline-joined text, unwrapping full-width soft-wrapped rows.

        Full-width row slices (such as ``snap[0:5]`` or
        :meth:`~libvt.terminal.Snapshot.viewport`) join contiguous
        ``row.wrapped`` rows without ``"\n"`` when their original right margin
        is visible. The current frame determines
        the slice width even when history contains rows sealed at a different
        width. Column crops return :attr:`text`.

        Examples
        --------
        >>> term = Terminal(rows=3, cols=8)
        >>> term.feed(b"hello world\r\nok")
        >>> snap = term.committed
        >>> snap[0:2].unwrapped_text, snap[0:2, 0:4].unwrapped_text
        ('hello world', 'hell\nrld')
        """
        columns = self.columns
        if (
            columns.start == 0
            and columns.step == 1
            and columns.stop >= self._source_width()
        ):
            return _unwrapped_text(self._rows, visible_cols=len(columns))
        return self.text

    def __iter__(self) -> collections.abc.Iterator[RowView]:
        """Iterate over rows using the current rectangular extent."""
        columns = self.columns
        return (RowView(row, columns) for row in self._rows)

    def __len__(self) -> int:
        """Return number of rows in this region."""
        return len(self._rows)

    @t.overload
    def __getitem__(self, key: int) -> RowView: ...

    @t.overload
    def __getitem__(self, key: tuple[int, int]) -> Cell: ...

    @t.overload
    def __getitem__(
        self,
        key: slice | tuple[int, slice] | tuple[slice, int] | tuple[slice, slice],
    ) -> RegionView: ...

    @t.overload
    def __getitem__(
        self,
        key: tuple[slice | int, slice | int],
    ) -> Cell | RegionView: ...

    def __getitem__(
        self,
        key: int | slice | tuple[slice | int, slice | int],
    ) -> RowView | Cell | RegionView:
        """Index a row, single ``(row, col)`` cell, or 2D region view."""
        return slice_grid(
            self._rows,
            self._source_width(),
            key,
            columns=self.columns,
            live=bool(self._live_rows),
        )


def _row_groups(
    rows: collections.abc.Sequence[RowLike],
    *,
    unwrap: bool,
    visible_cols: int | None = None,
) -> collections.abc.Iterator[collections.abc.Sequence[RowLike]]:
    start = 0
    for end, row in enumerate(rows, 1):
        if (
            not unwrap
            or not row.wrapped
            or (visible_cols is not None and row.cols > visible_cols)
        ):
            yield rows[start:end]
            start = end
    if start < len(rows):
        yield rows[start:]


def _unwrapped_rows(
    group: collections.abc.Sequence[RowLike], *, include_styles: bool
) -> collections.abc.Iterator[tuple[RowLike, int]]:
    end = len(group)
    while end > 0:
        last = group[end - 1]
        used = last.used if include_styles else last.text_used
        if used:
            break
        end -= 1

    for index, row in enumerate(group[:end]):
        padding = 0
        if index + 1 < end:
            used = row.used if include_styles else row.text_used
            # The high-water marks count the wide-wrap spacer at the right edge.
            padding = max(0, row.cols - used)
        yield row, padding


def _unwrapped_text(
    rows: collections.abc.Sequence[RowLike], *, visible_cols: int | None = None
) -> str:
    lines = (
        "".join(
            row.rstrip_text() + " " * padding
            for row, padding in _unwrapped_rows(group, include_styles=False)
        )
        for group in _row_groups(rows, unwrap=True, visible_cols=visible_cols)
    )
    return "\n".join(lines).rstrip("\n")


def format_rows_text(
    rows: collections.abc.Sequence[RowLike],
    *,
    unwrap: bool = False,
) -> str:
    r"""Format *rows* as newline-joined text omitting trailing blank lines.

    Parameters
    ----------
    rows : collections.abc.Sequence[RowLike]
        Viewport or scrollback rows to format.
    unwrap : bool
        When ``True``, join contiguous ``row.wrapped`` continuation rows onto
        the same logical line without inserting ``"\n"``.

    Returns
    -------
    str
        Rendered text with trailing blank lines omitted.

    Examples
    --------
    >>> term = Terminal(rows=2, cols=8)
    >>> term.feed(b"hello world")
    >>> term.screen.text, term.screen.unwrapped_text
    ('hello wo\nrld', 'hello world')
    """
    if unwrap:
        return _unwrapped_text(rows)
    lines = [r.rstrip_text() for r in rows]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _grid_span(index: int | slice, size: int, *, axis: str) -> slice:
    if isinstance(index, slice):
        span = _slice_indices(index, size)
        return slice(span.start, span.stop)
    if isinstance(index, int):
        at = _normalize_index(index, size, axis=axis)
        return slice(at, at + 1)
    msg = f"unsupported {axis} index {index!r}"
    raise TypeError(msg)


def slice_grid(
    rows: collections.abc.Sequence[RowLike],
    cols: int,
    key: int | slice | tuple[slice | int, slice | int],
    *,
    screen: Screen | None = None,
    columns: range | None = None,
    live: bool = False,
) -> RowView | Cell | RegionView:
    """Index a grid or a rectangular view in its own coordinates."""
    height = len(rows)
    if isinstance(key, int):
        nr = _normalize_index(key, height, axis="row")
        return RowView(rows[nr], columns, screen=screen, row_idx=nr)
    visible = range(cols) if columns is None else columns
    r_key, c_key = (key, slice(None)) if isinstance(key, slice) else key
    if isinstance(r_key, int) and isinstance(c_key, int):
        nr = _normalize_index(r_key, height, axis="row")
        nc = _normalize_index(c_key, len(visible), axis="col")
        return _materialize_cell(rows[nr], visible[nc])
    row_span = _grid_span(r_key, height, axis="row")
    col_span = _grid_span(c_key, len(visible), axis="col")
    return RegionView(
        rows[row_span],
        visible[col_span],
        parent_cols=cols,
        live=screen is not None or live,
    )


class Screen:
    r"""Mutable 2D character grid with ``FrozenRow`` RLE scrollback and reflow.

    Examples
    --------
    >>> term = Terminal(rows=2, cols=10)
    >>> term.feed(b"line 1\r\nline 2\r\nline 3")
    >>> term.screen.lines, [r.text for r in term.screen.history]
    (('line 2', 'line 3'), ['line 1'])
    """

    __slots__ = (
        "_cell_height_px",
        "_cols",
        "_cur_blinking",
        "_cur_col",
        "_cur_row",
        "_cur_shape",
        "_cur_visible",
        "_evicted_total",
        "_gen_counter",
        "_gfx",
        "_history",
        "_history_clear_at",
        "_history_clear_seq",
        "_history_sever_seq",
        "_is_alt",
        "_max_image_dimension",
        "_max_images",
        "_max_placements",
        "_modify_other_keys",
        "_on_mutate",
        "_pending_wrap",
        "_profile",
        "_rows",
        "_scrolled_total",
        "_tabstops",
        "_tabstops_sorted",
        "_top_margin_scrolls_to_history",
        "keyboard_stack",
        "scroll_region",
    )

    def __init__(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        keyboard_stack_depth: int = 8,
        cell_height_px: int = 16,
        max_images: int = 256,
        max_placements: int = 1_024,
        max_image_dimension: int = 10_000,
        is_alt: bool = False,
        top_margin_scrolls_to_history: bool = False,
        profile: Profile = DEFAULT_PROFILE,
        on_mutate: collections.abc.Callable[[bool], None] | None = None,
    ) -> None:
        if rows < 1 or cols < 1:
            msg = f"rows and cols must be >= 1, got ({rows}, {cols})"
            raise ValueError(msg)
        self._cols = cols
        self._profile: Profile = profile
        self._gen_counter: _RowGenCounter = _RowGenCounter()
        self._on_mutate = on_mutate
        self._rows: list[_Row] = [
            _Row(cols, gen_counter=self._gen_counter) for _ in range(rows)
        ]
        self._history: _HistoryBuffer = _HistoryBuffer(maxlen=max(0, scrollback))
        self._scrolled_total: int = 0
        self._evicted_total: int = 0
        self._history_clear_at: int = 0
        self._history_clear_seq: int = 0
        self._history_sever_seq: int = 0
        self._is_alt: bool = is_alt
        self._top_margin_scrolls_to_history: bool = (
            top_margin_scrolls_to_history and not is_alt
        )
        self._cell_height_px: int = max(1, cell_height_px)
        self._max_images: int = max_images
        self._max_placements: int = max_placements
        self._max_image_dimension: int = max_image_dimension
        self._gfx: GraphicsTracker | None = None
        self._cur_row: int = 0
        self._cur_col: int = 0
        self._cur_visible: bool = True
        self._cur_shape: CursorShape = CursorShape.BLOCK
        self._cur_blinking: bool = True
        self._pending_wrap: bool = False
        self.scroll_region = ScrollRegion(
            top=0,
            bottom=rows - 1,
            left=0,
            right=cols - 1,
        )
        self._tabstops: set[int] = set(range(8, cols, 8))
        self._tabstops_sorted: list[int] = sorted(self._tabstops)
        self.keyboard_stack = KittyKeyboardStack(max_depth=keyboard_stack_depth)
        self._modify_other_keys: int = 0

    def _bind_counter(self, counter: _RowGenCounter) -> None:
        self._gen_counter = counter
        for r in self._rows:
            r.bind_counter(counter, stamp=False)

    @property
    def profile(self) -> Profile:
        """Return the profile used to interpret cells on this screen."""
        return self._profile

    @property
    def is_alt(self) -> bool:
        """Return whether this grid belongs to the alternate screen."""
        return self._is_alt

    @property
    def rows(self) -> int:
        """Return visible screen height in rows."""
        return len(self._rows)

    @property
    def cols(self) -> int:
        """Return screen width in columns."""
        return self._cols

    @property
    def scrolled_total(self) -> int:
        """Return cumulative primary rows scrolled off the top margin."""
        return self._scrolled_total

    @property
    def cursor(self) -> Cursor:
        """Return current zero-based :class:`Cursor`."""
        return Cursor(
            row=self._cur_row,
            col=self._cur_col,
            visible=self._cur_visible,
            shape=self._cur_shape,
            blinking=self._cur_blinking,
            pending_wrap=self._pending_wrap,
        )

    @cursor.setter
    def cursor(self, value: Cursor) -> None:
        if self._on_mutate is not None:
            self._on_mutate(False)
        self._cur_row = value.row
        self._cur_col = value.col
        self._cur_visible = value.visible
        self._cur_shape = value.shape
        self._cur_blinking = value.blinking
        self._pending_wrap = value.pending_wrap

    @property
    def history(self) -> collections.abc.Sequence[RowView]:
        """Return ``O(1)`` immutable :class:`RowView` sequence over scrollback."""
        return _HistoryView(self._history.freeze(), cols=self._cols)

    @property
    def tabstops(self) -> tuple[int, ...]:
        """Return sorted horizontal tabstop columns."""
        return tuple(self._tabstops_sorted)

    @property
    def modify_other_keys(self) -> int:
        """Return ``XTMODKEYS`` ``modifyOtherKeys`` level (``0``, ``1``, or ``2``)."""
        return self._modify_other_keys

    def add_tabstop(self, col: int) -> None:
        """Set a horizontal tabstop at *col* (``HTS``)."""
        if 0 <= col < self._cols and col not in self._tabstops:
            self._tabstops.add(col)
            self._tabstops_sorted = sorted(self._tabstops)

    def clear_tabstop(self, col: int) -> None:
        """Remove the horizontal tabstop at *col* (``TBC 0``)."""
        if col in self._tabstops:
            self._tabstops.discard(col)
            self._tabstops_sorted = sorted(self._tabstops)

    def clear_all_tabstops(self) -> None:
        """Remove all horizontal tabstops (``TBC 3``)."""
        self._tabstops.clear()
        self._tabstops_sorted.clear()

    def clear_history(self) -> None:
        """Clear all sealed scrollback rows (``ED 3``)."""
        if self._on_mutate is not None:
            self._on_mutate(False)
        self._evicted_total += len(self._history)
        self._history.clear()
        self._history_clear_at = self._scrolled_total
        self._history_clear_seq += 1
        if self._gfx is not None:
            self._gfx.clear_history(self._scrolled_total)

    def ensure_graphics(self) -> GraphicsTracker:
        """Return (lazily creating) this screen's :class:`GraphicsTracker`."""
        if self._gfx is None:
            self._gfx = GraphicsTracker(
                max_images=self._max_images,
                max_placements=self._max_placements,
                max_image_dimension=self._max_image_dimension,
            )
        return self._gfx

    @property
    def images(self) -> dict[int, ImageMeta]:
        """Return stored ``SIXEL`` / Kitty :class:`ImageMeta` records."""
        return self._gfx.images if self._gfx is not None else {}

    @property
    def placements(self) -> tuple[ImagePlacement, ...]:
        """Return active + scrollback :class:`ImagePlacement` records."""
        if self._gfx is None:
            return ()
        return self._gfx.snapshot_placements()

    def _append_history(self, frozen: FrozenRow) -> None:
        if self._history.append(frozen):
            self._evicted_total += 1

    def _clear_row_spacer_head(self, row_obj: _Row) -> bool:
        if self._cols <= 0:
            return False
        return row_obj.clear_spacer_head(self._cols - 1)

    def _sever_history_wrap(self) -> None:
        if self._history.sever_last_wrap():
            self._history_sever_seq += 1
            self._gen_counter.next()

    def _sever_incoming_wrap(
        self, row: int, *, start: int = 0, selective: bool = False
    ) -> None:
        """End the preceding soft wrap when the continuation starts in the erase."""
        target = self._rows[row]
        if start != 0 and (
            start != 1
            or raw_width_bits(target.attr_at(1)) != int(WidthRole.SPACER_TAIL)
        ):
            return
        if selective and target.is_protected(0):
            return
        if row == 0:
            if self._profile.screen.erase_severs_history_wrap:
                self._sever_history_wrap()
        else:
            prev = self._rows[row - 1]
            self._clear_row_spacer_head(prev)
            prev.wrapped = False

    def _heal_before_erase(
        self, row: int, start: int, end: int, *, selective: bool
    ) -> None:
        self._heal_before_edit(
            row,
            start,
            end,
            selective=selective,
            retain_history_wrap=not self._profile.screen.erase_severs_history_wrap,
        )

    def heal_before_edit(self, row: int, col_start: int, col_end: int) -> None:
        """Repair cross-row ``SPACER_HEAD`` pairs before mutating cells."""
        self._heal_before_edit(row, col_start, col_end)

    def _heal_before_edit(
        self,
        row: int,
        col_start: int,
        col_end: int,
        *,
        selective: bool = False,
        retain_history_wrap: bool = False,
    ) -> None:
        if not (0 <= row < len(self._rows)):
            return
        cur = self._rows[row]
        if col_start <= 1 and (not selective or not cur.is_protected(0)):
            if row > 0:
                prev = self._rows[row - 1]
                if self._clear_row_spacer_head(prev):
                    prev.wrapped = False
                    cur._heal_wide_boundary(0)
            elif (
                not retain_history_wrap
                and self._history
                and (last_h := self._history[-1]).wrapped
                and raw_width_bits(last_h.attr_at(last_h.cols - 1))
                == int(WidthRole.SPACER_HEAD)
            ):
                self._sever_history_wrap()
                cur._heal_wide_boundary(0)
        if col_end > self._cols - 1:
            next_row = self._rows[row + 1] if row + 1 < len(self._rows) else None
            if selective and (
                cur.is_protected(self._cols - 1)
                or (next_row is not None and next_row.is_protected(0))
            ):
                return
            if self._clear_row_spacer_head(cur):
                cur.wrapped = False
                if next_row is not None:
                    next_row._heal_wide_boundary(0)

    def heal_wrapped_spacer_head(self, row: int) -> None:
        """Clear preceding ``SPACER_HEAD`` and ``wrapped`` if ``(row, 0)`` splits."""
        if row <= 0 or row > len(self._rows):
            return
        prev = self._rows[row - 1]
        if not prev.has_wide:
            return
        if row == len(self._rows) or not prev.wrapped:
            if self._clear_row_spacer_head(prev):
                prev.wrapped = False
            return
        cur = self._rows[row]
        if raw_width_bits(cur.attr_at(0)) != int(
            WidthRole.WIDE
        ) and self._clear_row_spacer_head(prev):
            prev.wrapped = False

    @property
    def lines(self) -> tuple[str, ...]:
        """Return right-trimmed text for every visible row."""
        return tuple(r.rstrip_text() for r in self._rows)

    @property
    def display_lines(self) -> tuple[str, ...]:
        """Return space-padded text of width ``cols`` for every visible row."""
        cols = self._cols
        return tuple(_format_display_row(r, 0, cols) for r in self._rows)

    @property
    def text(self) -> str:
        """Return visible screen text with trailing blank rows omitted."""
        return format_rows_text(self._rows)

    @property
    def unwrapped_text(self) -> str:
        r"""Return visible screen text with soft-wrapped rows joined.

        Contiguous ``row.wrapped`` rows join without ``"\n"`` while hard
        linebreaks stay ``"\n"`` and trailing blank rows are omitted.

        Examples
        --------
        >>> term = Terminal(rows=3, cols=8)
        >>> term.feed(b"hello world\r\nok")
        >>> term.screen.unwrapped_text
        'hello world\nok'
        """
        return format_rows_text(self._rows, unwrap=True)

    @t.overload
    def __getitem__(self, key: int) -> RowView: ...

    @t.overload
    def __getitem__(self, key: tuple[int, int]) -> Cell: ...

    @t.overload
    def __getitem__(
        self,
        key: slice | tuple[int, slice] | tuple[slice, int] | tuple[slice, slice],
    ) -> RegionView: ...

    @t.overload
    def __getitem__(
        self,
        key: tuple[slice | int, slice | int],
    ) -> Cell | RegionView: ...

    def __getitem__(
        self,
        key: int | slice | tuple[slice | int, slice | int],
    ) -> RowView | Cell | RegionView:
        """Index a row, single ``(row, col)`` cell, or 2D region view."""
        return slice_grid(self._rows, self._cols, key, screen=self)

    def scroll_up(
        self,
        count: int = 1,
        *,
        top: int | None = None,
        bottom: int | None = None,
        left: int = 0,
        right: int | None = None,
        save_history: bool = True,
        bce_word: int = 0,
        is_line_op: bool = False,
    ) -> None:
        """Scroll region ``[top..bottom, left..right]`` upward by *count* lines."""
        t_row = self.scroll_region.top if top is None else top
        b_row = self.scroll_region.bottom if bottom is None else bottom
        r_col = (self._cols - 1) if right is None else right
        if count <= 0 or t_row > b_row:
            return
        if self._on_mutate is not None:
            self._on_mutate(False)
        shift = min(count, b_row - t_row + 1)
        full_width = left == 0 and r_col == self._cols - 1
        full_screen = full_width and t_row == 0 and b_row == len(self._rows) - 1

        if full_width:
            if t_row > 0:
                self._rows[t_row - 1].wrapped = False
                self._clear_row_spacer_head(self._rows[t_row - 1])
            if b_row < len(self._rows) - 1:
                self._rows[b_row].wrapped = False
                self._clear_row_spacer_head(self._rows[b_row])
            advances_abs = (
                save_history
                and not self._is_alt
                and (t_row == 0 or self._top_margin_scrolls_to_history)
            )
            eff_count = count if full_screen else shift
            has_hist_cap = self._history.maxlen is not None and self._history.maxlen > 0
            hist_adv = shift if (advances_abs and not full_screen) else 0
            if self._gfx is not None and not (full_screen and advances_abs):
                self._gfx.on_region_scroll(
                    top=t_row,
                    bottom=b_row,
                    left=left,
                    right=r_col,
                    delta_rows=-eff_count,
                    is_scroll=not is_line_op,
                    scrolled_total=self._scrolled_total,
                    cell_height_px=self._cell_height_px,
                    history_advanced=hist_adv,
                )
            evicted = self._rows[t_row : t_row + shift]
            if advances_abs:
                if t_row > 0 and evicted:
                    evicted[-1].wrapped = False
                    self._clear_row_spacer_head(evicted[-1])
                if has_hist_cap:
                    for row_ev in evicted:
                        self._append_history(row_ev.freeze())
                    extra = eff_count - shift
                    if extra > 0:
                        maxlen = self._history.maxlen or 0
                        blank_row = _Row(self._cols)
                        blank_row.reset_blank(self._cols, bce_word)
                        blank_frozen = blank_row.freeze()
                        skip_evict = max(0, extra - maxlen)
                        if skip_evict > 0:
                            self._evicted_total += len(self._history) + skip_evict
                            self._history.clear()
                        for _ in range(extra - skip_evict):
                            self._append_history(blank_frozen)
                else:
                    self._evicted_total += eff_count
                self._scrolled_total += eff_count
                if self._gfx is not None:
                    self._gfx.reap_evicted_history(
                        self._scrolled_total - len(self._history),
                    )
            del self._rows[t_row : t_row + shift]
            for row_ev in evicted:
                row_ev.reset_blank(self._cols, bce_word)
            self._rows[b_row - shift + 1 : b_row - shift + 1] = evicted
            if not (full_screen and advances_abs):
                stamp_start = 0 if hist_adv > 0 else t_row
                stamp_end = len(self._rows) if hist_adv > 0 else (b_row + 1)
                for idx_s in range(stamp_start, stamp_end):
                    self._rows[idx_s].stamp()
            return

        if self._gfx is not None:
            self._gfx.on_region_scroll(
                top=t_row,
                bottom=b_row,
                left=left,
                right=r_col,
                delta_rows=-count,
                is_scroll=not is_line_op,
                scrolled_total=self._scrolled_total,
                cell_height_px=self._cell_height_px,
            )
        for dst_r in range(t_row, b_row - shift + 1):
            src_row = self._rows[dst_r + shift]
            dst_row = self._rows[dst_r]
            dst_row.wrapped = False
            self._clear_row_spacer_head(dst_row)
            if (
                dst_r > 0
                and left <= 1
                and self._clear_row_spacer_head(self._rows[dst_r - 1])
            ):
                self._rows[dst_r - 1].wrapped = False
            dst_row.copy_region_from(src_row, left, r_col)

        for clr_r in range(b_row - shift + 1, b_row + 1):
            self._rows[clr_r].wrapped = False
            self._clear_row_spacer_head(self._rows[clr_r])
            if (
                clr_r > 0
                and left <= 1
                and self._clear_row_spacer_head(self._rows[clr_r - 1])
            ):
                self._rows[clr_r - 1].wrapped = False
            self._rows[clr_r].clear_range(left, r_col + 1, bce_word, None)

    def scroll_down(
        self,
        count: int = 1,
        *,
        top: int | None = None,
        bottom: int | None = None,
        left: int = 0,
        right: int | None = None,
        bce_word: int = 0,
        is_line_op: bool = False,
    ) -> None:
        """Scroll region ``[top..bottom, left..right]`` downward by *count* lines."""
        t_row = self.scroll_region.top if top is None else top
        b_row = self.scroll_region.bottom if bottom is None else bottom
        r_col = (self._cols - 1) if right is None else right
        if count <= 0 or t_row > b_row:
            return
        if self._on_mutate is not None:
            self._on_mutate(False)
        shift = min(count, b_row - t_row + 1)
        full_width = left == 0 and r_col == self._cols - 1

        if self._gfx is not None:
            self._gfx.on_region_scroll(
                top=t_row,
                bottom=b_row,
                left=left,
                right=r_col,
                delta_rows=count,
                is_scroll=not is_line_op,
                scrolled_total=self._scrolled_total,
                cell_height_px=self._cell_height_px,
            )

        if full_width:
            if t_row > 0:
                self._rows[t_row - 1].wrapped = False
                self._clear_row_spacer_head(self._rows[t_row - 1])
            recycled = self._rows[b_row - shift + 1 : b_row + 1]
            del self._rows[b_row - shift + 1 : b_row + 1]
            for row_ev in recycled:
                row_ev.reset_blank(self._cols, bce_word)
            self._rows[t_row:t_row] = recycled
            self._rows[b_row].wrapped = False
            self._clear_row_spacer_head(self._rows[b_row])
            for idx_s in range(t_row, b_row + 1):
                self._rows[idx_s].stamp()
            return

        for dst_r in range(b_row, t_row + shift - 1, -1):
            src_row = self._rows[dst_r - shift]
            dst_row = self._rows[dst_r]
            dst_row.wrapped = False
            self._clear_row_spacer_head(dst_row)
            if (
                dst_r > 0
                and left <= 1
                and self._clear_row_spacer_head(self._rows[dst_r - 1])
            ):
                self._rows[dst_r - 1].wrapped = False
            dst_row.copy_region_from(src_row, left, r_col)

        for clr_r in range(t_row, t_row + shift):
            self._rows[clr_r].wrapped = False
            self._clear_row_spacer_head(self._rows[clr_r])
            if (
                clr_r > 0
                and left <= 1
                and self._clear_row_spacer_head(self._rows[clr_r - 1])
            ):
                self._rows[clr_r - 1].wrapped = False
            self._rows[clr_r].clear_range(left, r_col + 1, bce_word, None)

    def push_scrollback_and_clear(
        self,
        bce_word: int = 0,
        *,
        include_cursor_row: bool = True,
    ) -> None:
        """Push active lines up to last non-blank row into history."""
        if self._on_mutate is not None:
            self._on_mutate(False)
        last_used = -1
        for idx in range(len(self._rows) - 1, -1, -1):
            has_img = self._gfx is not None and self._gfx.has_placement_on_row(
                idx,
                self._scrolled_total,
            )
            if (
                self._rows[idx].used > 0
                or (include_cursor_row and idx == self._cur_row)
                or has_img
            ):
                last_used = idx
                break
        if last_used >= 0 and not self._is_alt:
            self._rows[last_used].wrapped = False
            self._clear_row_spacer_head(self._rows[last_used])
            if self._history.maxlen is not None and self._history.maxlen > 0:
                for idx in range(last_used + 1):
                    self._append_history(self._rows[idx].freeze())
            else:
                self._evicted_total += last_used + 1
            self._scrolled_total += last_used + 1
            if self._gfx is not None:
                self._gfx.reap_evicted_history(
                    self._scrolled_total - len(self._history),
                )
        elif self._gfx is not None:
            self._gfx.clear_active_screen(self._scrolled_total, len(self._rows))
        if last_used < 0 and not self._is_alt:
            self._sever_history_wrap()
        for r in self._rows:
            r.reset_blank(self._cols, bce_word)

    def _reflow_primary(
        self,
        *,
        rows: int,
        cols: int,
        extra_pins: collections.abc.Sequence[tuple[int, int]] = (),
    ) -> tuple[tuple[int, int], ...]:
        hist_rows = list(self._history.freeze())
        hist_len = len(hist_rows)
        old_first_abs = self._scrolled_total - hist_len

        last_active = self._cur_row
        for r_idx in range(len(self._rows) - 1, self._cur_row, -1):
            if self._rows[r_idx].used > 0 or self._rows[r_idx].wrapped:
                last_active = r_idx
                break

        total = hist_len + last_active + 1
        cur_abs_idx = hist_len + self._cur_row
        eff_cur_col = self._cur_col + (1 if self._pending_wrap else 0)

        gfx_roots = self._gfx.root_placement_pins() if self._gfx is not None else []
        n_extra = len(extra_pins)
        all_pins: list[tuple[int, int]] = list(extra_pins)
        for _, g_abs, g_col in gfx_roots:
            all_pins.append((g_abs, g_col))

        mapped_out: list[tuple[int, int] | None] = [None] * len(all_pins)
        pins_by_row: dict[int, list[tuple[int, int]]] = {}
        for p_idx, (p_abs, p_col) in enumerate(all_pins):
            rel_in = p_abs - old_first_abs
            if 0 <= rel_in < total:
                pins_by_row.setdefault(rel_in, []).append((p_idx, p_col))

        new_all: list[RowLike] = []
        new_cur_abs = 0
        new_cur_col = 0
        new_pending_wrap = False
        cursor_placed = False
        viewport_start = 0

        idx = 0
        while idx < total:
            if idx < hist_len:
                fr = hist_rows[idx]
                if not fr.wrapped:
                    fr_t_cols = len(fr.cells) if fr.cells is not None else len(fr.text)
                    fr_used = (
                        fr_t_cols
                        if (not fr.runs and not fr.exts)
                        else max(
                            fr_t_cols,
                            fr.runs[-1][0] if fr.runs else 0,
                            (fr.exts[-1][0] + 1) if fr.exts else 0,
                        )
                    )
                    if fr_used <= cols:
                        out_idx = len(new_all)
                        new_all.append(fr)
                        if pins_by_row:
                            row_ps = pins_by_row.get(idx)
                            if row_ps is not None:
                                for p_idx, p_col in row_ps:
                                    mapped_out[p_idx] = (
                                        out_idx,
                                        min(cols - 1, max(0, p_col)),
                                    )
                        idx += 1
                        continue

            group_start = idx
            if group_start == hist_len:
                viewport_start = len(new_all)
            while idx + 1 < total:
                cur_src = (
                    hist_rows[idx] if idx < hist_len else self._rows[idx - hist_len]
                )
                if not cur_src.wrapped:
                    break
                idx += 1
            group_end = idx
            idx += 1

            if group_start <= cur_abs_idx < group_end:
                cur_r_src = (
                    hist_rows[cur_abs_idx]
                    if cur_abs_idx < hist_len
                    else self._rows[cur_abs_idx - hist_len]
                )
                cur_r_cols = cur_r_src.cols
                if eff_cur_col >= cur_r_cols:
                    cur_abs_idx += 1
                    eff_cur_col = 0

            cells: list[tuple[str, int, int, _CellExt | None, int]] = []
            cell_pins: dict[int, list[tuple[int, int]]] = {}
            carried_pins: list[int] = []
            after_group_pins: list[tuple[int, int]] = []
            cur_after_extra: int | None = None
            carry_cur = False

            for r_i in range(group_start, group_end + 1):
                src = hist_rows[r_i] if r_i < hist_len else self._rows[r_i - hist_len]
                is_last = r_i == group_end
                src_cols = src.cols
                src_t_used = (
                    src.text_used
                    if isinstance(src, _Row)
                    else (len(src.cells) if src.cells is not None else len(src.text))
                )
                row_limit = src_cols if not is_last else src_t_used
                if r_i == cur_abs_idx and eff_cur_col >= row_limit:
                    cur_after_extra = eff_cur_col - row_limit

                row_ps = pins_by_row.get(r_i)
                col_pins_map: dict[int, list[int]] | None = None
                if row_ps is not None:
                    col_pins_map = {}
                    for p_idx, p_col in row_ps:
                        eff_pc = max(0, p_col)
                        if eff_pc >= row_limit:
                            if is_last:
                                after_group_pins.append((p_idx, eff_pc - row_limit))
                            else:
                                carried_pins.append(p_idx)
                        else:
                            col_pins_map.setdefault(eff_pc, []).append(p_idx)

                for c_i in range(row_limit):
                    word = src.attr_at(c_i)
                    rb = raw_width_bits(word)
                    is_cur = r_i == cur_abs_idx and c_i == eff_cur_col
                    here_pins = (
                        col_pins_map.get(c_i) if col_pins_map is not None else None
                    )
                    if rb == int(WidthRole.SPACER_HEAD):
                        if is_cur:
                            carry_cur = True
                        if here_pins:
                            carried_pins.extend(here_pins)
                        continue
                    if rb == int(WidthRole.SPACER_TAIL):
                        if is_cur and cells:
                            p_ch, p_w, p_cw, p_ext, _ = cells[-1]
                            cells[-1] = (p_ch, p_w, p_cw, p_ext, 1)
                        if here_pins:
                            if cells:
                                prev_k = len(cells) - 1
                                tgt = cell_pins.setdefault(prev_k, [])
                                for p_idx in here_pins:
                                    tgt.append((p_idx, 1))
                            else:
                                carried_pins.extend(here_pins)
                        continue
                    cw = 2 if rb == int(WidthRole.WIDE) else 1
                    base_word = word & _PEN_BASE_MASK
                    cur_off = 0 if (is_cur or carry_cur) else -1
                    carry_cur = False
                    cell_k = len(cells)
                    if carried_pins or here_pins:
                        tgt = cell_pins.setdefault(cell_k, [])
                        for p_idx in carried_pins:
                            tgt.append((p_idx, 0))
                        carried_pins.clear()
                        if here_pins:
                            for p_idx in here_pins:
                                tgt.append((p_idx, 0))
                    ch_val = src.char_at(c_i)
                    cells.append(
                        (
                            ch_val,
                            base_word,
                            cw,
                            src.ext_at(c_i),
                            cur_off,
                        )
                    )

            if not cells:
                empty_row = _Row(cols, gen_counter=self._gen_counter)
                new_all.append(empty_row)
                out_idx = len(new_all) - 1
                if group_start <= cur_abs_idx <= group_end and not cursor_placed:
                    extra = 0 if cur_after_extra is None else cur_after_extra
                    new_cur_abs = out_idx
                    new_cur_col = min(cols - 1, extra)
                    new_pending_wrap = False
                    cursor_placed = True
                for p_idx in carried_pins:
                    mapped_out[p_idx] = (out_idx, 0)
                for p_idx, p_extra in after_group_pins:
                    mapped_out[p_idx] = (out_idx, min(cols - 1, p_extra))
                continue

            cur_out = _Row(cols, gen_counter=self._gen_counter)
            new_all.append(cur_out)
            out_col = 0
            for cell_k, (ch, base_w, cw, ce, cur_off) in enumerate(cells):
                eff_cw = cw
                eff_ch = ch
                if eff_cw == 2 and cols == 1:
                    eff_ch = "\ufffd"
                    eff_cw = 1

                if out_col + eff_cw > cols:
                    if out_col < cols:
                        cur_out.write_spacer_head(out_col, 0, None)
                    cur_out.wrapped = True
                    cur_out = _Row(cols, gen_counter=self._gen_counter)
                    new_all.append(cur_out)
                    out_col = 0

                out_idx = len(new_all) - 1
                if cur_off >= 0 and not cursor_placed:
                    new_cur_abs = out_idx
                    new_cur_col = min(cols - 1, out_col + cur_off)
                    new_pending_wrap = False
                    cursor_placed = True

                c_ps = cell_pins.get(cell_k)
                if c_ps is not None:
                    for p_idx, p_off in c_ps:
                        mapped_out[p_idx] = (
                            out_idx,
                            min(cols - 1, out_col + p_off),
                        )

                if eff_cw == 2:
                    cur_out.write_wide(out_col, eff_ch, base_w, ce)
                    out_col += 2
                else:
                    cur_out.write_narrow(out_col, eff_ch, base_w, ce)
                    out_col += 1

            last_out_idx = len(new_all) - 1
            for p_idx in carried_pins:
                mapped_out[p_idx] = (last_out_idx, min(cols - 1, out_col))
            for p_idx, p_extra in after_group_pins:
                mapped_out[p_idx] = (
                    last_out_idx,
                    min(cols - 1, out_col + p_extra),
                )

            if (cur_after_extra is not None or carry_cur) and not cursor_placed:
                extra = 0 if cur_after_extra is None else cur_after_extra
                new_cur_abs = last_out_idx
                if extra == 0 and out_col == cols:
                    new_cur_col = cols - 1
                    new_pending_wrap = True
                else:
                    new_cur_col = min(cols - 1, out_col + extra)
                    new_pending_wrap = False
                cursor_placed = True

        if not new_all:
            new_all.append(_Row(cols, gen_counter=self._gen_counter))

        last_in_abs = old_first_abs + total - 1
        last_out_base = len(new_all) - 1
        for p_idx, (p_abs, p_col) in enumerate(all_pins):
            if p_abs > last_in_abs:
                mapped_out[p_idx] = (
                    last_out_base + (p_abs - last_in_abs),
                    min(cols - 1, max(0, p_col)),
                )

        hist_cut = max(0, len(new_all) - rows)
        # Keep existing bottom padding from pulling hard history lines into view.
        if hist_cut < viewport_start:
            trailing_blanks = len(self._rows) - last_active - 1
            hist_cut = min(viewport_start, hist_cut + trailing_blanks)
        hist_cut = min(hist_cut, new_cur_abs)

        prev_scrolled = self._scrolled_total
        prev_evicted = self._evicted_total
        evicted_in_reflow = self._history.replace_all(new_all[:hist_cut])
        new_hist_len = len(self._history)
        new_evicted = max(
            prev_evicted + evicted_in_reflow,
            prev_scrolled - new_hist_len,
        )
        self._evicted_total = new_evicted
        self._scrolled_total = new_evicted + new_hist_len

        viewport: list[_Row] = [
            (
                r_v.thaw(cols, gen_counter=self._gen_counter)
                if isinstance(r_v, FrozenRow)
                else r_v
            )
            for r_v in new_all[hist_cut : hist_cut + rows]
        ]
        while len(viewport) < rows:
            viewport.append(_Row(cols, gen_counter=self._gen_counter))
        for r_v in viewport:
            r_v.bind_counter(self._gen_counter)
        self._rows = viewport
        self._cols = cols
        self._cur_row = max(0, min(rows - 1, new_cur_abs - hist_cut))
        self._cur_col = max(0, min(cols - 1, new_cur_col))
        self._pending_wrap = new_pending_wrap

        if not all_pins:
            if self._gfx is not None:
                self._gfx.apply_reflow_pins(
                    (),
                    new_cols=cols,
                    min_retained_abs_row=self._evicted_total,
                    max_abs=self._scrolled_total + rows,
                )
            return ()

        final_pins: list[tuple[int, int]] = []
        new_first_abs = self._scrolled_total - hist_cut
        for p_idx, (old_abs, old_col) in enumerate(all_pins):
            m_pair = mapped_out[p_idx]
            if m_pair is None:
                if old_abs < old_first_abs:
                    mapped_abs = new_first_abs + (old_abs - old_first_abs)
                else:
                    mapped_abs = old_abs
                final_pins.append((mapped_abs, min(cols - 1, max(0, old_col))))
            else:
                out_r, new_c = m_pair
                final_pins.append((new_first_abs + out_r, new_c))

        if self._gfx is not None:
            remapped_gfx = [
                (gfx_idx, final_pins[n_extra + k][0], final_pins[n_extra + k][1])
                for k, (gfx_idx, _, _) in enumerate(gfx_roots)
            ]
            self._gfx.apply_reflow_pins(
                remapped_gfx,
                new_cols=cols,
                min_retained_abs_row=self._evicted_total,
                max_abs=self._scrolled_total + rows,
            )

        return tuple(final_pins[:n_extra])

    def _resize_with_pins(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool = True,
        extra_pins: collections.abc.Sequence[tuple[int, int]] = (),
    ) -> tuple[tuple[int, int], ...]:
        if rows < 1 or cols < 1:
            msg = f"rows and cols must be >= 1, got ({rows}, {cols})"
            raise ValueError(msg)

        old_cols = self._cols
        if rows == len(self._rows) and cols == old_cols:
            return tuple(extra_pins)
        if self._on_mutate is not None:
            self._on_mutate(True)

        if reflow and cols != old_cols:
            remapped = self._reflow_primary(
                rows=rows,
                cols=cols,
                extra_pins=extra_pins,
            )
        else:
            old_cur_col = self._cur_col
            if cols != old_cols:
                for r in self._rows:
                    r.resize(cols)
                self._cols = cols

            cur_rows = len(self._rows)
            top_drop_no_hist = 0
            if rows < cur_rows:
                drop_needed = cur_rows - rows
                top_excess = max(0, self._cur_row - (rows - 1))
                top_drop = min(drop_needed, top_excess)
                if top_drop > 0:
                    if not self._is_alt:
                        if self._history.maxlen > 0:
                            for r_ev in self._rows[:top_drop]:
                                self._append_history(r_ev.freeze())
                        else:
                            self._evicted_total += top_drop
                        self._scrolled_total += top_drop
                        if self._gfx is not None:
                            self._gfx.reap_evicted_history(
                                self._scrolled_total - len(self._history),
                            )
                    else:
                        top_drop_no_hist = top_drop
                    del self._rows[:top_drop]
                    self._cur_row -= top_drop
                if len(self._rows) > rows:
                    del self._rows[rows:]
            elif rows > cur_rows:
                self._rows.extend(
                    _Row(cols, gen_counter=self._gen_counter)
                    for _ in range(rows - cur_rows)
                )

            if self._gfx is not None:
                self._gfx.on_non_reflow_resize(
                    top_drop_without_history=top_drop_no_hist,
                    new_rows=rows,
                    new_cols=cols,
                    scrolled_total=self._scrolled_total,
                    min_retained_abs_row=self._evicted_total,
                )

            for r_v in self._rows:
                r_v.bind_counter(self._gen_counter)

            self._cur_row = min(self._cur_row, rows - 1)
            self._cur_col = min(self._cur_col, cols - 1)
            self._pending_wrap = self._pending_wrap and old_cur_col < cols
            remapped = (
                tuple(
                    (p_abs, min(cols - 1, max(0, p_col))) for p_abs, p_col in extra_pins
                )
                if extra_pins
                else ()
            )

        self.scroll_region = ScrollRegion(
            top=0,
            bottom=rows - 1,
            left=0,
            right=cols - 1,
        )
        if cols > old_cols:
            first_new = ((old_cols // 8) + 1) * 8
            self._tabstops.update(range(first_new, cols, 8))
        else:
            self._tabstops = {t for t in self._tabstops if t < cols}
        self._tabstops_sorted = sorted(self._tabstops)
        return remapped

    def resize(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool = True,
    ) -> None:
        """Resize screen to ``(rows, cols)``, optionally reflowing soft wraps."""
        self._resize_with_pins(rows=rows, cols=cols, reflow=reflow)

    def reset(self) -> None:
        """Clear all visible rows, margins, cursor, keyboard stack, and tabstops."""
        if self._on_mutate is not None:
            self._on_mutate(True)
        self._sever_history_wrap()
        rows = len(self._rows)
        for r in self._rows:
            r.reset_blank(self._cols)
        self._cur_row = 0
        self._cur_col = 0
        self._cur_visible = True
        self._cur_shape = CursorShape.BLOCK
        self._cur_blinking = True
        self._pending_wrap = False
        self.scroll_region = ScrollRegion(
            top=0,
            bottom=rows - 1,
            left=0,
            right=self._cols - 1,
        )
        self._tabstops = set(range(8, self._cols, 8))
        self._tabstops_sorted = sorted(self._tabstops)
        self.keyboard_stack.reset()
        self._modify_other_keys = 0
        if self._gfx is not None:
            self._gfx.reset()

    def blit(
        self,
        source: Snapshot | Screen | RegionView,
        *,
        top: int = 0,
        left: int = 0,
        src_top: int = 0,
        src_left: int = 0,
        rows: int | None = None,
        cols: int | None = None,
        preserve_wrap: bool = False,
    ) -> None:
        r"""Copy a rectangular 2D cell region from *source* onto this screen.

        Copies packed 64-bit SGR attributes, grapheme strings,
        :class:`~libvt._ucd.WidthRole`, ``OSC 8`` hyperlinks, and ``DECSCA``
        protection without re-encoding ANSI sequences. Out-of-bounds source or
        destination coordinates clip cleanly, split wide glyphs heal to narrow
        blanks at clip boundaries, and source ``SPACER_HEAD`` soft-wrap markers
        convert to narrow blanks. Rows overwritten up to ``cols`` clear
        ``wrapped`` unless *preserve_wrap* is ``True`` on a full-width copy.

        Parameters
        ----------
        source : Snapshot | Screen | RegionView
            Source grid surface to copy cells from.
        top : int, default 0
            Destination zero-based top row offset (negative values clip).
        left : int, default 0
            Destination zero-based left column offset (negative values clip).
        src_top : int, default 0
            Source zero-based starting row offset.
        src_left : int, default 0
            Source zero-based starting column offset.
        rows : int | None, optional
            Maximum row count to copy; ``None`` copies ``source.rows - src_top``.
        cols : int | None, optional
            Maximum column count to copy; ``None`` copies ``source.cols - src_left``.
        preserve_wrap : bool, default False
            Preserve source ``wrapped`` flags when blitting full-width rows
            (``dst_col == 0`` and ``width == self.cols == source_row.cols``).

        Examples
        --------
        >>> from libvt.screen import Screen
        >>> from libvt.terminal import Terminal
        >>> pane = Terminal(rows=2, cols=6)
        >>> pane.feed("日本!\r\nok".encode())
        >>> canvas = Screen(rows=3, cols=10)
        >>> canvas.blit(pane.committed, top=1, left=2)
        >>> canvas.lines
        ('', '  日本!', '  ok')
        """
        for label, val in (
            ("top", top),
            ("left", left),
            ("src_top", src_top),
            ("src_left", src_left),
        ):
            if isinstance(val, bool) or not isinstance(val, int):
                msg = f"{label} must be int, got {type(val).__name__}"
                raise TypeError(msg)
        for label, opt_val in (("rows", rows), ("cols", cols)):
            if opt_val is not None and (
                isinstance(opt_val, bool) or not isinstance(opt_val, int)
            ):
                msg = f"{label} must be int or None, got {type(opt_val).__name__}"
                raise TypeError(msg)

        if isinstance(source, Screen):
            src_rows: collections.abc.Sequence[RowLike] = source._rows
            src_col_base = 0
            src_cols = source._cols
        elif isinstance(source, RegionView):
            src_rows = source._rows
            cols_range = source.columns
            src_col_base = cols_range.start
            src_cols = len(cols_range)
        else:
            from libvt.terminal import Snapshot as _Snapshot

            if isinstance(source, _Snapshot):
                src_rows = source._rows
                src_col_base = 0
                src_cols = source._cols
            else:
                msg = (
                    "source must be Snapshot, Screen, or RegionView, got "
                    f"{type(source).__name__}"
                )
                raise TypeError(msg)

        src_h = len(src_rows)
        dst_h = len(self._rows)
        dst_w = self._cols
        eff_rows = (src_h - src_top) if rows is None else rows
        eff_cols = (src_cols - src_left) if cols is None else cols
        if eff_rows <= 0 or eff_cols <= 0:
            return

        r_k0 = max(0, -top, -src_top)
        r_k1 = min(eff_rows, dst_h - top, src_h - src_top)
        c_j0 = max(0, -left, -src_left)
        c_j1 = min(eff_cols, dst_w - left, src_cols - src_left)
        if r_k0 >= r_k1 or c_j0 >= c_j1:
            return

        h = r_k1 - r_k0
        w = c_j1 - c_j0
        dst_r0 = top + r_k0
        src_r0 = src_top + r_k0
        dst_c0 = left + c_j0
        dst_c1 = dst_c0 + w
        raw_sc0 = src_col_base + src_left + c_j0

        if self._on_mutate is not None:
            self._on_mutate(False)

        self_ids = {id(r) for r in self._rows}
        raw_slice = src_rows[src_r0 : src_r0 + h]
        src_slice: collections.abc.Sequence[RowLike] = (
            [r.clone() if isinstance(r, _Row) else r for r in raw_slice]
            if any(id(r) in self_ids for r in raw_slice)
            else raw_slice
        )

        full_dst_width = dst_c0 == 0 and dst_c1 == dst_w and raw_sc0 == 0
        for k in range(h):
            dr = dst_r0 + k
            src_r = src_slice[k]
            self.heal_before_edit(dr, dst_c0, dst_c1)
            dst_row = self._rows[dr]
            if dst_c1 >= dst_w:
                dst_row.wrapped = bool(
                    preserve_wrap
                    and full_dst_width
                    and w == src_r.cols
                    and src_r.wrapped
                    and dr + 1 < dst_h
                )
            dst_row.blit_from(src_r, dst_col=dst_c0, src_col=raw_sc0, width=w)

        if self._gfx is not None and self._gfx.has_sixels:
            self._gfx.erase_sixel_rect(
                row=dst_r0,
                col=dst_c0,
                rows=h,
                cols=w,
                scrolled_total=self._scrolled_total,
                policy=self._profile.screen.sixel_erase_policy,
            )

    def put_text(
        self,
        row: int,
        col: int,
        text: str,
        *,
        style: Style = DEFAULT_STYLE,
        hyperlink: Hyperlink | None = None,
        protected: bool = False,
        max_cols: int | None = None,
        profile: Profile | None = None,
    ) -> int:
        r"""Write display-width-aware *text* onto *row* starting at *col*.

        Places narrow, wide, and combining grapheme clusters on a single row
        without moving :attr:`cursor` or setting ``wrapped``, clipping negative
        *col* offsets and healing split wide cells at start and end boundaries.

        Parameters
        ----------
        row : int
            Zero-based destination row index (out-of-range values return ``0``).
        col : int
            Zero-based starting column index (negative values left-clip).
        text : str
            Text to draw; control characters are skipped and wide clusters stop
            before overflowing ``max_cols`` or ``cols``.
        style : Style, default DEFAULT_STYLE
            Cell SGR rendition applied to written clusters.
        hyperlink : Hyperlink | None, optional
            ``OSC 8`` hyperlink attached to written cells.
        protected : bool, default False
            ``DECSCA`` character-protection flag respected by ``DECSED`` and
            ``DECSEL``.
        max_cols : int | None, optional
            Maximum display columns to examine from *col*; ``None`` writes up to
            ``cols - col``.
        profile : Profile | None, optional
            Compatibility profile used for grapheme display width; defaults to
            this screen's profile.

        Returns
        -------
        int
            Number of visible destination columns written on ``0..cols``.

        Examples
        --------
        >>> from libvt.screen import Screen
        >>> from libvt.style import AnsiColor, Style
        >>> scr = Screen(rows=1, cols=8)
        >>> scr.put_text(0, 1, "日本ok", style=Style(fg=AnsiColor.GREEN), max_cols=5)
        5
        >>> scr.lines, scr[0, 1].style.fg
        ((' 日本o',), <AnsiColor.GREEN: 2>)
        """
        if isinstance(row, bool) or not isinstance(row, int):
            msg = f"row must be int, got {type(row).__name__}"
            raise TypeError(msg)
        if isinstance(col, bool) or not isinstance(col, int):
            msg = f"col must be int, got {type(col).__name__}"
            raise TypeError(msg)
        if max_cols is not None and (
            isinstance(max_cols, bool) or not isinstance(max_cols, int)
        ):
            msg = f"max_cols must be int or None, got {type(max_cols).__name__}"
            raise TypeError(msg)

        if row < 0 or row >= len(self._rows) or col >= self._cols or not text:
            return 0
        stop_col = self._cols if max_cols is None else min(self._cols, col + max_cols)
        if stop_col <= 0 or (max_cols is not None and max_cols <= 0):
            return 0

        eff_profile = self._profile if profile is None else profile
        pen_word = pack_pen_base(style)
        cell_ext = make_cell_ext(style, hyperlink, protected=bool(protected))
        row_obj = self._rows[row]

        if (
            col >= 0
            and eff_profile.unicode.ambiguous_width == 1
            and SAFE_NARROW_BMP_RE.fullmatch(text) is not None
        ):
            avail = stop_col - col
            if avail <= 0:
                return 0
            sub = text[:avail]
            n = len(sub)
            if self._on_mutate is not None:
                self._on_mutate(False)
            self.heal_before_edit(row, col, col + n)
            row_obj.write_ascii_slice(col, sub, pen_word, cell_ext)
            if self._gfx is not None and self._gfx.has_sixels:
                self._gfx.erase_sixel_rect(
                    row=row,
                    col=col,
                    rows=1,
                    cols=n,
                    scrolled_total=self._scrolled_total,
                    policy=eff_profile.screen.sixel_erase_policy,
                )
            return n

        start_c = max(0, col)
        clusters: list[tuple[str, int]] = []
        pos = col
        skip_clipped_combining = False
        for cluster in segment_graphemes(text):
            cp0 = ord(cluster[0])
            if cp0 < 0x20 or 0x7F <= cp0 <= 0x9F:
                continue
            cw = display_width(cluster, profile=eff_profile)
            if cw == 0:
                if not skip_clipped_combining and clusters:
                    prev_cl, prev_cw = clusters[-1]
                    clusters[-1] = (prev_cl + cluster, prev_cw)
                continue
            if pos < 0:
                if pos + cw <= 0:
                    pos += cw
                    skip_clipped_combining = True
                    continue
                # Wide glyph straddling -1..0 clips its right half to a blank at 0.
                if stop_col < 1:
                    break
                clusters.append((" ", 1))
                pos = 1
                skip_clipped_combining = True
                continue
            skip_clipped_combining = False
            if pos + cw > stop_col:
                break
            clusters.append((cluster, cw))
            pos += cw

        cols_written = pos - start_c
        if cols_written <= 0 or not clusters:
            return 0

        if self._on_mutate is not None:
            self._on_mutate(False)
        self.heal_before_edit(row, start_c, start_c + cols_written)
        cur_c = start_c
        for cluster, cw in clusters:
            if cw == 2:
                row_obj.write_wide(cur_c, cluster, pen_word, cell_ext)
                cur_c += 2
            else:
                row_obj.write_narrow(cur_c, cluster, pen_word, cell_ext)
                cur_c += 1
        if self._gfx is not None and self._gfx.has_sixels:
            self._gfx.erase_sixel_rect(
                row=row,
                col=start_c,
                rows=1,
                cols=cols_written,
                scrolled_total=self._scrolled_total,
                policy=eff_profile.screen.sixel_erase_policy,
            )
        return cols_written

    def snapshot(
        self,
        *,
        cursor: Cursor | None = None,
        title: str = "",
        cwd: str = "",
        cwd_uri: str = "",
        modes: frozenset[Mode] = frozenset(),
        active_is_alt: bool = False,
        appearance: Appearance | None = None,
        program_status: ProgramStatus | None = None,
        program_statuses: collections.abc.Mapping[str, ProgramStatus] | None = None,
        generation: int | None = None,
        profile: Profile | None = None,
    ) -> Snapshot:
        r"""Freeze this screen into an immutable :class:`~libvt.terminal.Snapshot`.

        Clones visible viewport rows and CoW scrollback blocks so subsequent
        edits on this :class:`Screen` never mutate the returned snapshot.

        Parameters
        ----------
        cursor : Cursor | None, optional
            Explicit cursor state for the snapshot; defaults to
            :attr:`~libvt.screen.Screen.cursor`.
        title : str, default ""
            Window title metadata stored on the snapshot.
        cwd : str, default ""
            Working directory path stored on the snapshot.
        cwd_uri : str, default ""
            Raw ``OSC 7`` / ``OSC 9;9`` working directory URI.
        modes : frozenset[Mode], optional
            Enabled ANSI and DEC private modes stored on the snapshot.
        active_is_alt : bool, default False
            Whether the snapshot marks the alternate screen active (omitting
            primary scrollback when ``True``).
        appearance : Appearance | None, optional
            Theme scheme, default RGBs, palette overrides, and reverse-video
            state; inferred from *modes* when ``None``.
        program_status : ProgramStatus | None, optional
            Highest-urgency ``OSC 7501`` / ``OSC 9;4`` status record.
        program_statuses : Mapping[str, ProgramStatus] | None, optional
            Active ``OSC 7501`` task records keyed by ``id``.
        generation : int | None, optional
            Explicit generation watermark; defaults to the row mutation counter.
        profile : Profile | None, optional
            Terminal compatibility profile stored on the snapshot; defaults to
            this screen's profile.

        Returns
        -------
        Snapshot
            Point-in-time immutable screen capture.

        Examples
        --------
        >>> from libvt.screen import Cursor, Screen
        >>> scr = Screen(rows=2, cols=8)
        >>> _ = scr.put_text(0, 0, "ready")
        >>> snap = scr.snapshot(cursor=Cursor(row=0, col=5))
        >>> _ = scr.put_text(0, 0, "later")
        >>> snap.lines, (snap.cursor.row, snap.cursor.col)
        (('ready', ''), (0, 5))
        """
        from libvt.terminal import _make_snapshot

        eff_cursor = self.cursor if cursor is None else cursor
        eff_modes = frozenset(modes)
        eff_app = (
            (
                Appearance(reverse_video=True)
                if Mode.DECSCNM in eff_modes
                else DEFAULT_APPEARANCE
            )
            if appearance is None
            else appearance
        )
        return _make_snapshot(
            rows=tuple(r.clone() for r in self._rows),
            history=(
                _EMPTY_FROZEN_HISTORY if active_is_alt else self._history.freeze()
            ),
            cols=self._cols,
            cursor=eff_cursor,
            scroll_region=self.scroll_region,
            title=title,
            cwd=cwd,
            cwd_uri=cwd_uri,
            modes=eff_modes,
            active_is_alt=active_is_alt,
            prompt_zones=(),
            program_status=program_status,
            program_statuses={} if program_statuses is None else program_statuses,
            generation=self._gen_counter.value if generation is None else generation,
            appearance=eff_app,
            images=self.images,
            placements=self.placements,
            scrolled_total=0 if active_is_alt else self._scrolled_total,
            evicted_total=0 if active_is_alt else self._evicted_total,
            profile=self._profile if profile is None else profile,
        )


class ScreenSet:
    """Dual primary and alternate (``?1049``) screen pair."""

    __slots__ = ("_active_is_alt", "_gen_counter", "_on_mutate", "alternate", "primary")

    def __init__(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        keyboard_stack_depth: int = 8,
        cell_height_px: int = 16,
        max_images: int = 256,
        max_placements: int = 1_024,
        max_image_dimension: int = 10_000,
        top_margin_scrolls_to_history: bool = False,
        profile: Profile = DEFAULT_PROFILE,
        on_mutate: collections.abc.Callable[[bool], None] | None = None,
    ) -> None:
        counter = _RowGenCounter()
        self._gen_counter = counter
        self._on_mutate = on_mutate
        self.primary = Screen(
            rows=rows,
            cols=cols,
            scrollback=scrollback,
            keyboard_stack_depth=keyboard_stack_depth,
            cell_height_px=cell_height_px,
            max_images=max_images,
            max_placements=max_placements,
            max_image_dimension=max_image_dimension,
            top_margin_scrolls_to_history=top_margin_scrolls_to_history,
            profile=profile,
            on_mutate=on_mutate,
        )
        self.primary._bind_counter(counter)
        self.alternate = Screen(
            rows=rows,
            cols=cols,
            scrollback=0,
            keyboard_stack_depth=keyboard_stack_depth,
            cell_height_px=cell_height_px,
            max_images=max_images,
            max_placements=max_placements,
            max_image_dimension=max_image_dimension,
            is_alt=True,
            profile=profile,
            on_mutate=on_mutate,
        )
        self.alternate._bind_counter(counter)
        self._active_is_alt: bool = False

    @property
    def active_is_alt(self) -> bool:
        """Return ``True`` when the alternate screen is active."""
        return self._active_is_alt

    @active_is_alt.setter
    def active_is_alt(self, value: bool) -> None:
        if self._active_is_alt != value:
            if self._on_mutate is not None:
                self._on_mutate(True)
            self._active_is_alt = value

    @property
    def _row_gen(self) -> int:
        return self._gen_counter.value

    @property
    def active(self) -> Screen:
        """Return the currently active :class:`Screen`."""
        return self.alternate if self.active_is_alt else self.primary

    def _resize_with_pins(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool = True,
        primary_pins: collections.abc.Sequence[tuple[int, int]] = (),
    ) -> tuple[tuple[int, int], ...]:
        remapped = self.primary._resize_with_pins(
            rows=rows,
            cols=cols,
            reflow=reflow,
            extra_pins=primary_pins,
        )
        self.alternate._resize_with_pins(rows=rows, cols=cols, reflow=False)
        return remapped

    def resize(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool = True,
    ) -> None:
        """Resize both screens (reflowing primary when *reflow* is ``True``)."""
        self._resize_with_pins(rows=rows, cols=cols, reflow=reflow)


__all__ = [
    "BLANK_CELL",
    "Cell",
    "Cursor",
    "CursorShape",
    "RegionView",
    "RowRun",
    "RowView",
    "Screen",
    "ScreenSet",
    "ScrollRegion",
]
