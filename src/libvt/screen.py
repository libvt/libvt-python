"""Zero-based screen buffer, dual primary/alternate screens, and resize."""

from __future__ import annotations

import collections.abc
import typing as t

from libvt._grid import (
    _EMPTY_FROZEN_HISTORY,
    FrozenRow,
    RowLike,
    _HistoryBuffer,
    _Row,
    _RowGenCounter,
    make_cell_ext,
    pack_pen_base,
    raw_width_bits,
)
from libvt._reflow import reflow_primary_screen
from libvt._ucd import (
    SAFE_NARROW_BMP_RE,
    WidthRole,
    display_width,
    segment_graphemes,
)
from libvt.config import DEFAULT_PROFILE, Profile
from libvt.input import KittyKeyboardStack
from libvt.modes import Mode
from libvt.snapshot import Snapshot, _make_snapshot
from libvt.status import ProgramStatus
from libvt.style import DEFAULT_APPEARANCE, DEFAULT_STYLE, Appearance, Hyperlink, Style
from libvt.views import (
    BLANK_CELL,
    Cell,
    Cursor,
    CursorShape,
    RegionView,
    RowRun,
    RowView,
    ScrollRegion,
    _format_display_row,
    _frozen_row_runs,  # noqa: F401
    _HistoryView,
    _materialize_cell,  # noqa: F401
    _row_groups,  # noqa: F401
    _unwrapped_rows,  # noqa: F401
    format_rows_text,
    slice_grid,
)

if t.TYPE_CHECKING:
    from libvt._grid import _CellExt
    from libvt.graphics import GraphicsTracker, ImageMeta, ImagePlacement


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
    def rows(self) -> int:
        """Return visible screen height in rows."""
        return len(self._rows)

    @property
    def cols(self) -> int:
        """Return screen width in columns."""
        return self._cols

    @property
    def profile(self) -> Profile:
        """Return :class:`~libvt.config.Profile` governing width and grid behavior."""
        return self._profile

    @property
    def is_alt(self) -> bool:
        """Return ``True`` when this screen is an alternate screen buffer."""
        return self._is_alt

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
        """Lazily create and return this screen's graphics tracker."""
        if self._gfx is None:
            from libvt.graphics import GraphicsTracker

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

    def _clear_rows(
        self,
        start: int,
        stop: int,
        bce_word: int,
        bce_ext: _CellExt | None,
        *,
        selective: bool = False,
        sever_boundary: bool = True,
    ) -> None:
        """Clear full viewport rows ``[start, stop)`` with boundary wrap handling.

        When ``sever_boundary`` is ``True``, check and sever an incoming wrap
        from the row before ``start`` (or scrollback when ``start == 0``).
        Pass ``sever_boundary=False`` only when the caller already cleared the
        predecessor's wrap link; selective erases still check internal rows
        ``idx > start`` because protected cells may keep a prior row wrapped.
        """
        if start >= stop:
            return
        rows = self._rows
        cols = self._cols
        if not selective:
            if sever_boundary:
                self._sever_incoming_wrap(start)
            target_rows = rows if start == 0 and stop == len(rows) else rows[start:stop]
            for row_obj in target_rows:
                row_obj.reset_blank(cols, bce_word, bce_ext)
            return
        for idx in range(start, stop):
            if sever_boundary or idx > start:
                self._sever_incoming_wrap(idx, selective=True)
            rows[idx].clear_range(0, cols, bce_word, bce_ext, selective=True)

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
            remapped = reflow_primary_screen(
                self,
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
            src_rows = source._current_rows()
            cols_range = source.columns
            src_col_base = cols_range.start
            src_cols = len(cols_range)
        elif isinstance(source, Snapshot):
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
        r"""Freeze this screen into an immutable :class:`~libvt.snapshot.Snapshot`.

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
