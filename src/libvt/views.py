"""Read-only cursor, cell, row, history, and rectangular region views."""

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
    _Row,
    raw_width_bits,
    unpack_style,
    unpack_width_role,
)
from libvt._ucd import WidthRole
from libvt.style import DEFAULT_STYLE, Hyperlink, Style

if t.TYPE_CHECKING:
    from libvt.screen import Screen

_ITEM0 = operator.itemgetter(0)
_EMPTY_ROW = FrozenRow(text="", cols=0)


class CursorShape(enum.StrEnum):
    """Cursor glyph shape configured via ``DECSCUSR`` (``CSI Ps SP q``)."""

    BLOCK = "block"
    UNDERLINE = "underline"
    BAR = "bar"


@dataclass(frozen=True, slots=True)
class Cursor:
    """Zero-based cursor state on a :class:`~libvt.screen.Screen`.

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
    return range(start, max(start, stop))


def _normalize_range(span: range, *, axis: str) -> range:
    if span.step != 1:
        msg = f"{axis} range only supports step=1"
        raise ValueError(msg)
    if span.start < 0 or span.stop < 0:
        msg = f"{axis} range bounds must be non-negative, got {span!r}"
        raise ValueError(msg)
    if span.stop < span.start:
        return range(span.start, span.start)
    return span


def _clip_range(span: range, limit: int) -> range:
    start = min(span.start, limit)
    stop = max(start, min(span.stop, limit))
    if start == span.start and stop == span.stop:
        return span
    return range(start, stop)


def _validate_region_binding(
    *,
    screen: Screen | None,
    live: bool | None,
    row_range: range | None,
) -> None:
    if screen is not None and live is False:
        msg = "live=False cannot be combined with screen"
        raise ValueError(msg)
    if screen is None and live is True:
        msg = "live=True requires screen"
        raise ValueError(msg)
    if screen is None and row_range is not None:
        msg = "row_range requires screen"
        raise ValueError(msg)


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


def _live_row_runs(
    row: _Row,
    start_c: int,
    limit: int,
) -> tuple[RowRun, ...]:
    """Coalesce ``(style, hyperlink)`` spans on a mutable :class:`_Row`."""
    attrs = row._attrs
    chars = row._chars
    ext_map = row._ext

    if attrs is None and not ext_map and not row._has_wide:
        return (
            RowRun(
                start_col=start_c,
                end_col=limit,
                text="".join(chars[start_c:limit]),
                style=unpack_style(row._uniform_attr, None),
                hyperlink=None,
            ),
        )

    if attrs is not None and not ext_map and not row._has_wide:
        cur_word = attrs[start_c]
        if attrs[limit - 1] == cur_word and attrs.count(cur_word) == len(attrs):
            return (
                RowRun(
                    start_col=start_c,
                    end_col=limit,
                    text="".join(chars[start_c:limit]),
                    style=unpack_style(cur_word, None),
                    hyperlink=None,
                ),
            )
        out: list[RowRun] = []
        run_start = start_c
        for c in range(start_c + 1, limit):
            word = attrs[c]
            if word != cur_word:
                out.append(
                    RowRun(
                        start_col=run_start,
                        end_col=c,
                        text="".join(chars[run_start:c]),
                        style=unpack_style(cur_word, None),
                        hyperlink=None,
                    ),
                )
                run_start = c
                cur_word = word
        out.append(
            RowRun(
                start_col=run_start,
                end_col=limit,
                text="".join(chars[run_start:limit]),
                style=unpack_style(cur_word, None),
                hyperlink=None,
            ),
        )
        return tuple(out)

    out = []
    run_start = start_c
    first_word = row._uniform_attr if attrs is None else attrs[start_c]
    first_ext = ext_map.get(start_c) if ext_map else None
    cur_word = first_word
    cur_base = first_word & _PEN_BASE_MASK
    cur_ext = first_ext
    cur_style = unpack_style(first_word, first_ext)
    cur_link = first_ext.hyperlink if first_ext is not None else None
    buf: list[str] = []
    spacer_tail = int(WidthRole.SPACER_TAIL)
    spacer_head = int(WidthRole.SPACER_HEAD)

    for c in range(start_c, limit):
        word = row._uniform_attr if attrs is None else attrs[c]
        role_bits = raw_width_bits(word)
        if role_bits in (spacer_tail, spacer_head):
            continue
        ext = ext_map.get(c) if ext_map else None
        ch = chars[c]
        if word == cur_word and ext is cur_ext:
            buf.append(ch)
            continue
        base = word & _PEN_BASE_MASK
        if base == cur_base and ext == cur_ext:
            cur_word = word
            cur_ext = ext
            buf.append(ch)
            continue
        st = unpack_style(word, ext)
        lnk = ext.hyperlink if ext is not None else None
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
        cur_word = word
        cur_base = base
        cur_ext = ext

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

    A live row resolves its viewport row index on each read and clips to the
    live screen dimensions, appearing empty while the screen is shorter than
    its row index. A slice retains its selected columns and clips them to the
    live width. Frozen rows keep their captured width.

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
        if screen is not None and row_idx < 0:
            msg = f"row_idx must be non-negative when screen is provided, got {row_idx}"
            raise ValueError(msg)
        self._row: RowLike = _EMPTY_ROW if screen is not None else row
        self._screen = screen
        self._row_idx = row_idx
        self._col_range = (
            None if col_range is None else _normalize_range(col_range, axis="col")
        )

    def _current_row(self) -> RowLike:
        if self._screen is not None:
            rows = self._screen._rows
            if 0 <= self._row_idx < len(rows):
                return rows[self._row_idx]
            return _EMPTY_ROW
        return self._row

    def _columns_for(self, row: RowLike) -> range:
        cols = self._col_range
        if cols is None:
            return range(row.cols)
        if self._screen is not None or isinstance(row, _Row):
            return _clip_range(cols, row.cols)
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
        return _live_row_runs(row, start_c, limit)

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

    A live region resolves its selected viewport coordinates from the live
    :class:`~libvt.screen.Screen` on each read, staying aligned across scrolls,
    reflows, and resizes while clipping to the current dimensions. Regions from
    a snapshot or its viewport keep the rows and geometry captured with the
    frame.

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

    __slots__ = (
        "_col_range",
        "_parent_cols",
        "_row_range",
        "_rows",
        "_screen",
    )

    def __init__(
        self,
        rows: collections.abc.Sequence[RowLike],
        col_range: range,
        *,
        parent_cols: int | None = None,
        live: bool | None = None,
        screen: Screen | None = None,
        row_range: range | None = None,
    ) -> None:
        """Create a rectangular view over live screen coordinates or frozen rows.

        Parameters
        ----------
        rows : collections.abc.Sequence[RowLike]
            Captured rows backing a frozen region. Ignored when *screen* is
            provided.
        col_range : range
            Contiguous (``step == 1``), non-negative source column range.
            Empty ranges with ``stop < start`` canonicalize to
            ``range(start, start)``.
        parent_cols : int | None, optional
            Source grid width for a frozen region; defaults to the widest row
            in *rows* or ``col_range.stop``. Ignored when *screen* is provided.
        live : bool | None, optional
            Whether the region tracks a live :class:`~libvt.screen.Screen`.
            Defaults to ``screen is not None``. Passing ``live=False`` with
            *screen* or ``live=True`` without *screen* raises
            :exc:`ValueError`.
        screen : Screen | None, optional
            Live :class:`~libvt.screen.Screen` queried on each read.
        row_range : range | None, optional
            Contiguous (``step == 1``), non-negative source row range on
            *screen*. Defaults to ``range(screen.rows)`` when *screen* is
            provided. Passing *row_range* without *screen* raises
            :exc:`ValueError`.

        Raises
        ------
        ValueError
            If *col_range* or *row_range* has ``step != 1`` or negative
            bounds, if *live* contradicts *screen*, or if *row_range* is
            supplied without *screen*.
        """
        _validate_region_binding(screen=screen, live=live, row_range=row_range)
        norm_cols = _normalize_range(col_range, axis="col")
        self._screen = screen
        self._col_range = norm_cols
        if screen is not None:
            self._row_range: range | None = (
                range(len(screen._rows))
                if row_range is None
                else _normalize_range(row_range, axis="row")
            )
            self._rows: tuple[RowLike, ...] = ()
            self._parent_cols = 0
            return
        self._row_range = None
        self._rows = tuple(rows)
        self._parent_cols = (
            max((row.cols for row in self._rows), default=norm_cols.stop)
            if parent_cols is None
            else parent_cols
        )

    def _current_row_range(self) -> range:
        if self._screen is not None and self._row_range is not None:
            return _clip_range(self._row_range, len(self._screen._rows))
        return range(len(self._rows))

    def _current_rows(self) -> collections.abc.Sequence[RowLike]:
        if self._screen is not None and self._row_range is not None:
            span = _clip_range(self._row_range, len(self._screen._rows))
            return self._screen._rows[span.start : span.stop]
        return self._rows

    def _source_width(self) -> int:
        if self._screen is not None:
            return self._screen.cols
        return self._parent_cols

    @property
    def columns(self) -> range:
        """Return the selected column coordinates in the source grid."""
        columns = self._col_range
        if self._screen is not None:
            return _clip_range(columns, self._screen.cols)
        return columns

    @property
    def rows(self) -> int:
        """Return height of this region in rows."""
        return len(self._current_row_range())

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
        :meth:`~libvt.snapshot.Snapshot.viewport`) join contiguous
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
        if not columns:
            return ""
        if columns.start == 0 and columns.stop >= self._source_width():
            return _unwrapped_text(self._current_rows(), visible_cols=len(columns))
        return self.text

    def __iter__(self) -> collections.abc.Iterator[RowView]:
        """Iterate over rows using the current rectangular extent."""
        columns = self.columns
        if self._screen is not None:
            screen = self._screen
            span = self._current_row_range()
            return (
                RowView(_EMPTY_ROW, columns, screen=screen, row_idx=r_idx)
                for r_idx in span
            )
        return (RowView(row, columns) for row in self._rows)

    def __len__(self) -> int:
        """Return number of rows in this region."""
        return len(self._current_row_range())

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
        if self._screen is not None:
            span = self._current_row_range()
            rows = self._screen._rows[span.start : span.stop]
            return slice_grid(
                rows,
                self._screen.cols,
                key,
                screen=self._screen,
                columns=self.columns,
                row_range=span,
            )
        return slice_grid(
            self._rows,
            self._parent_cols,
            key,
            columns=self.columns,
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
    row_range: range | None = None,
    live: bool | None = None,
) -> RowView | Cell | RegionView:
    """Index a grid or a rectangular view in its own coordinates."""
    _validate_region_binding(screen=screen, live=live, row_range=row_range)
    height = len(rows)
    visible_rows = (
        range(height) if row_range is None else _normalize_range(row_range, axis="row")
    )
    if row_range is not None and len(visible_rows) != height:
        msg = f"row_range length {len(visible_rows)} does not match {height} rows"
        raise ValueError(msg)
    if isinstance(key, int):
        nr = _normalize_index(key, height, axis="row")
        row_idx = visible_rows[nr] if screen is not None else -1
        return RowView(rows[nr], columns, screen=screen, row_idx=row_idx)
    visible = range(cols) if columns is None else _normalize_range(columns, axis="col")
    r_key, c_key = (key, slice(None)) if isinstance(key, slice) else key
    if isinstance(r_key, int) and isinstance(c_key, int):
        nr = _normalize_index(r_key, height, axis="row")
        nc = _normalize_index(c_key, len(visible), axis="col")
        return _materialize_cell(rows[nr], visible[nc])
    row_span = _grid_span(r_key, height, axis="row")
    col_span = _grid_span(c_key, len(visible), axis="col")
    return RegionView(
        () if screen is not None else rows[row_span],
        visible[col_span],
        parent_cols=None if screen is not None else cols,
        live=live,
        screen=screen,
        row_range=visible_rows[row_span] if screen is not None else None,
    )


__all__ = [
    "BLANK_CELL",
    "Cell",
    "Cursor",
    "CursorShape",
    "RegionView",
    "RowRun",
    "RowView",
    "ScrollRegion",
    "format_rows_text",
    "slice_grid",
]
