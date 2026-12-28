"""A mutable viewport backed by immutable row versions."""

from __future__ import annotations

import copy
import dataclasses
import typing as t
from collections import abc

from ._packed import PackedRow, Viewport, as_packed, blank_columns, blank_metrics
from .config import Config, _count
from .frame import (
    BLANK,
    Cell,
    Position,
    PromptZone,
    Rect,
    Row,
    Size,
    _continuation,
    _spacer_pair,
)
from .graphics import Placement, _anchored, _crop, _erase_sixel, _scroll_placement
from .modes import _ANSI_INSERT, DecMode
from .style import Hyperlink, Style
from .unicode import joins, prop, width


def geometry(rows: int, cols: int, config: Config) -> Size:
    """Validate positive display dimensions against the configured cell budget."""
    rows = _count(rows, "rows", positive=True)
    cols = _count(cols, "cols", positive=True)
    if not config.limits._within("max_cells", rows * cols):
        msg = "geometry exceeds max_cells"
        raise ValueError(msg)
    return Size(rows, cols)


def _same_row_objects(previous: tuple[Row, ...], current: tuple[Row, ...]) -> bool:
    """Detect replacements even when the inactive rows still look identical."""
    return len(previous) == len(current) and all(
        old is new for old, new in zip(previous, current, strict=True)
    )


def _same_origins(previous: tuple[Row, ...], current: tuple[Row, ...]) -> bool:
    """Compare the row and glyph identities excluded from display equality."""
    if previous is current:
        return True
    if len(previous) != len(current):
        return False
    for old, new in zip(previous, current, strict=True):
        if old is new:
            continue
        if old.identity != new.identity or len(old) != len(new):
            return False
        before, after = old._origin_reader(), new._origin_reader()
        if any(before(i) != after(i) for i in range(len(old))):
            return False
    return True


class Grid:
    """Mutable viewport and archive for a single terminal buffer."""

    glyph_sequence: int = 0
    leading: str = ""
    saved_charset: tuple[tuple[str, ...], int, int | None] = (("B",) * 4, 0, None)
    saved_modes: tuple[bool, bool] = (False, True)
    modify_other_keys: int = 0
    scrolled_total: int = 0
    history_clear: tuple[int, int] = (0, 0)
    _history_snapshot: tuple[Row, ...] | None = None
    zones: tuple[PromptZone, ...] = ()

    def __init__(
        self, size: Size, config: Config, primary: bool, *, archive: Grid | None = None
    ) -> None:
        self.size = size
        self.primary = primary
        self.config = config
        self.sequence = archive.sequence if archive is not None else 0
        self.glyph_sequence = archive.glyph_sequence if archive is not None else 0
        self.lines = Viewport(self.blank() for _ in range(size.rows))
        self.placements: list[Placement] = []
        self.history: list[Row] = archive.history if archive is not None else []
        self.hist_bytes = archive.hist_bytes if archive is not None else 0
        if archive is not None:
            self.scrolled_total = archive.viewport_origin
            self.history_clear = archive.history_clear
        self.y = self.x = 0
        self.top = self.left = 0
        self.bottom = size.rows - 1
        self.right = size.cols - 1
        self.pending = False
        self.anchor: Position | None = None
        self.last = ""
        self.tabs = set(range(8, size.cols, 8))
        self.saved: tuple[int, int, bool, Style, Hyperlink | None, bool] = (
            0,
            0,
            False,
            Style(),
            None,
            False,
        )
        self.keys = [0]

    def blank(self, style: Style = BLANK.style) -> Row:
        """Allocate a blank row with this buffer's next row identity."""
        self.sequence += 1
        if style.bg is None:
            cols = self.size.cols
            return PackedRow.from_columns(
                blank_columns(cols), False, self.sequence, metrics=blank_metrics(cols)
            )
        return PackedRow(
            (dataclasses.replace(BLANK, style=Style(bg=style.bg)),) * self.size.cols,
            False,
            self.sequence,
        )

    def new_origin(self) -> int:
        """Allocate a content identity scoped to this source, buffer and epoch."""
        self.glyph_sequence += 1
        return self.glyph_sequence if self.primary else -self.glyph_sequence

    @property
    def _phantom(self) -> bool:
        """Whether the host addresses the column beyond the right edge."""
        return self.pending and self.config.profile.screen.pending_wrap_phantom_col

    def goto(self, y: int, x: int) -> None:
        """Clamp the cursor to the viewport and cancel pending autowrap."""
        self.y = max(0, min(self.size.rows - 1, y))
        self.x = max(0, min(self.size.cols - 1, x))
        self.anchor = None
        self.leading = ""
        self.pending = False

    @staticmethod
    def cost(row: Row) -> int:
        """Count bytes charged to the primary archive for one row."""
        return row._retained_bytes

    @property
    def history_snapshot(self) -> tuple[Row, ...]:
        """Share the immutable archive until an operation changes a retained row."""
        if self._history_snapshot is None:
            frozen = getattr(self.history, "_frozen", None)
            self._history_snapshot = tuple(self.history) if frozen is None else frozen()
        return self._history_snapshot

    def restore_history(self, rows: tuple[Row, ...]) -> None:
        """Install an immutable archive from a capture or restored checkpoint."""
        self.history = [as_packed(row).archived() for row in rows]
        self.hist_bytes = sum(row._retained_bytes for row in rows)
        self._history_snapshot = tuple(self.history)

    def remember(self, row: Row) -> None:
        """Append a retained primary row and evict over-budget history."""
        if not self.primary or not self.config.scrollback:
            return
        self._history_snapshot = None
        self.history.append(as_packed(row).archived())
        self.hist_bytes += self.cost(row)
        while len(
            self.history
        ) > self.config.scrollback or not self.config.limits._within(
            "max_scrollback_bytes", self.hist_bytes
        ):
            self.hist_bytes -= self.cost(self.history.pop(0))

    @property
    def viewport_origin(self) -> int:
        """Absolute coordinate of the first visible row in this buffer."""
        return max(self.scrolled_total, len(self.history)) if self.primary else 0

    def _clip_placements(self) -> None:
        top = self.viewport_origin - len(self.history)
        bottom = self.viewport_origin + self.size.rows
        self.placements = _anchored(
            [
                part
                for p in self.placements
                if (
                    part := p
                    if p.virtual
                    else _crop(p, p.rect.row, p.rect.col, top, bottom, self.size.cols)
                )
                is not None
            ]
        )

    def clear_viewport_placements(self) -> None:
        """Remove physical images intersecting the current viewport."""
        origin = self.viewport_origin
        self.placements = _anchored(
            [
                p
                for p in self.placements
                if p.virtual
                or p.rect.row >= origin + self.size.rows
                or p.rect.row + p.rect.rows <= origin
            ]
        )

    def _erase_graphic_cells(self, y: int, start: int, stop: int) -> None:
        if self.placements:
            whole = self.config.profile.screen.sixel_erase_policy == "whole_image"
            absolute_row = self.viewport_origin + y
            self.placements = [
                part
                for placement in self.placements
                if (
                    part := _erase_sixel(
                        placement, absolute_row, start, stop, whole=whole
                    )
                )
                is not None
            ]

    def clear_history(self) -> None:
        """Discard archived rows while retaining the visible viewport."""
        if self.history:
            self.history_clear = (self.history_clear[0] + 1, self.scrolled_total)
            self.history.clear()
            self._history_snapshot = ()
            self.hist_bytes = 0
            self._clip_placements()

    def set_row(self, y: int, cells: list[Cell], wrapped: bool | None = None) -> None:
        """Install cells and repair any orphaned wide-glyph halves."""
        row = self.lines[y]
        for i, c in enumerate(cells):
            if c.width == 2 and (i + 1 >= len(cells) or cells[i + 1].width != 0):
                cells[i] = BLANK
            if c.role == "continuation" and (not i or cells[i - 1].width != 2):
                cells[i] = BLANK
        self.lines[y] = Row(
            tuple(cells),
            row.wrapped if wrapped is None else wrapped,
            row.identity,
            _reflow_glyph=(
                row._reflow_glyph
                if row._reflow_glyph
                and cells[0] == row[0]
                and cells[0]._origin == row[0]._origin
                else ""
            ),
        )

    def scroll(
        self,
        n: int,
        style: Style = BLANK.style,
        *,
        top: int | None = None,
        save: bool = True,
        wrapping: bool = False,
        on_scroll: abc.Callable[[Rect], None] | None = None,
    ) -> None:
        """Move rows within the active margins and optionally archive lost rows."""
        first = self.top if top is None else top
        end = self.bottom + 1
        if first >= end:
            return
        count = min(abs(n), end - first)
        archives = (
            n > 0
            and save
            and self.primary
            and (first == 0 or self.config.profile.screen.top_margin_scrolls_to_history)
            and self.left == 0
            and self.right == self.size.cols - 1
        )
        full_width = self.left == 0 and self.right == self.size.cols - 1
        if full_width:
            if first:
                self._end_incoming(first)
                if archives:
                    self._end_incoming(first + count)
            if end < self.size.rows and not wrapping:
                self._end_incoming(end)
            if n < 0:
                self._end_incoming(end - count)
        else:
            for y in range(first, end):
                if self.left <= 1:
                    self._end_incoming(y, spacer_only=True)
                if self.lines[y][-1].role == "spacer":
                    row = self.lines[y]
                    self.set_row(y, list(row._unwrapped_cells()), False)
        if archives and self.zones and (first or end < self.size.rows):
            self._archive_zones(first, end, count)
        if self.placements:
            origin = self.viewport_origin
            area = Rect(
                origin + first, self.left, end - first, self.right - self.left + 1
            )
            self.placements = _anchored(
                [
                    part
                    for p in self.placements
                    if (
                        part := _scroll_placement(
                            p,
                            area,
                            origin=origin,
                            delta=-count if n > 0 else count,
                            archived=count if archives else 0,
                            line_edit=not save,
                            cols=self.size.cols,
                        )
                    )
                    is not None
                ]
            )
        for _ in range(count):
            if self.left == 0 and self.right == self.size.cols - 1:
                if n > 0:
                    lost = self.lines.pop(first)
                    if archives:
                        self.scrolled_total += 1
                        self.remember(lost)
                    self.lines.insert(end - 1, self.blank(style))
                else:
                    self.lines.pop(end - 1)
                    self.lines.insert(first, self.blank(style))
            else:
                previous = self.lines[first:end]
                for y in range(first, end):
                    src = y - first + (1 if n > 0 else -1)
                    cells = list(self.lines[y].cells)
                    incoming = (
                        previous[src] if 0 <= src < len(previous) else self.blank(style)
                    )
                    cells[self.left : self.right + 1] = incoming.cells[
                        self.left : self.right + 1
                    ]
                    dest = self.lines[y]
                    prefix = min(self.left, dest.text_used)
                    if (
                        dest[self.left].role == "continuation"
                        and dest.text_used == self.left + 1
                    ):
                        prefix -= 1
                    self.set_row(y, cells, False)
                    if prefix and self.lines[y].text_used < prefix:
                        cells = list(self.lines[y].cells)
                        cells[prefix - 1] = dataclasses.replace(
                            cells[prefix - 1], written=True
                        )
                        self.set_row(y, cells)
        self.anchor = None
        if archives:
            self._clip_placements()
        if on_scroll and count:
            on_scroll(
                Rect(
                    end - count if n > 0 else first,
                    self.left,
                    count,
                    self.right - self.left + 1,
                )
            )

    def _archive_zones(self, first: int, end: int, count: int) -> None:
        origin = self.viewport_origin
        moved = []
        for zone in self.zones:
            y = zone.abs_row - origin
            if y < 0:
                moved.append(zone)
            elif y < first or y >= end:
                moved.append(dataclasses.replace(zone, abs_row=zone.abs_row + count))
            elif y < first + count and first:
                moved.append(dataclasses.replace(zone, abs_row=zone.abs_row - first))
            else:
                moved.append(zone)
        self.zones = tuple(moved)

    def advance_graphic(
        self,
        distance: int,
        final_column: int,
        style: Style,
        *,
        on_scroll: abc.Callable[[Rect], None] | None = None,
    ) -> int:
        """Move the cursor below an image and return its scrolled anchor row."""
        start = self.y
        bottom = self.bottom if self.top <= start <= self.bottom else self.size.rows - 1
        shift = max(0, start + distance - bottom)
        if shift and self.top <= start <= self.bottom:
            height = self.bottom - self.top + 1
            # Skip identical blank rows beyond the viewport and archive.
            retained = (
                min(
                    self.config.scrollback,
                    self.config.limits.max_scrollback_bytes
                    // max(1, self.cost(self.lines[0])),
                )
                if self.primary
                and self.left == 0
                and self.right == self.size.cols - 1
                and self.top == 0
                and self.bottom == self.size.rows - 1
                else 0
            )
            needed = min(shift, height + retained)
            remaining = needed
            while remaining:
                count = min(remaining, height)
                self.scroll(count, style)
                remaining -= count
            if shift > needed and self.top == 0 and self.bottom == self.size.rows - 1:
                self.scrolled_total += shift - needed
                self._clip_placements()
            if on_scroll:
                exposed = min(shift, height)
                on_scroll(
                    Rect(
                        bottom - exposed + 1,
                        self.left,
                        exposed,
                        self.right - self.left + 1,
                    )
                )
        self.goto(min(bottom, start + distance), final_column)
        return start - shift

    def newline(
        self,
        style: Style,
        cr: bool = False,
        *,
        wrapping: bool = False,
        on_scroll: abc.Callable[[Rect], None] | None = None,
    ) -> None:
        """Move to the following line, scrolling at the bottom margin."""
        keep_wrap = self._phantom and not (cr or wrapping)
        self.anchor = None
        self.leading = ""
        if self.y == self.bottom and self.left <= self.x <= self.right:
            self.scroll(1, style, wrapping=wrapping, on_scroll=on_scroll)
        else:
            self.y = min(self.size.rows - 1, self.y + 1)
        if cr:
            self.x = self.left
        self.pending = keep_wrap

    def _end_incoming(self, y: int, *, spacer_only: bool = False) -> None:
        if not y and not self.history:
            return
        store = self.lines if y else self.history
        idx = y - 1
        previous = store[idx]
        if not previous.wrapped:
            return
        spacer = previous[-1].role == "spacer"
        if spacer_only and not spacer:
            return
        updated = PackedRow(
            previous._unwrapped_cells(),
            False,
            previous.identity,
            _reflow_glyph=previous._reflow_glyph,
        )
        store[idx] = updated if y else updated.archived()
        if not y:
            self._history_snapshot = None
            self.hist_bytes += self.cost(store[idx]) - self.cost(previous)

    def archive_display(self) -> None:
        """Archive populated rows through the last display content."""
        stop = next(
            (i + 1 for i in reversed(range(self.size.rows)) if self.lines[i].used), 0
        )
        origin = self.viewport_origin
        for p in self.placements:
            if not p.virtual and p.rect.row < origin + self.size.rows:
                stop = max(stop, min(self.size.rows, p.rect.row + p.rect.rows - origin))
        for row in self.lines[:stop]:
            self.remember(row)
        if self.primary:
            self.scrolled_total += stop
            self._clip_placements()

    def erase(
        self,
        y: int,
        start: int,
        stop: int,
        style: Style,
        protect: bool = False,
        *,
        command: t.Literal["ED", "EL", "ECH"] | None = None,
    ) -> None:
        """Erase a half-open cell interval, optionally preserving protected cells."""
        row = self.lines[y]
        start = max(start, 0)
        stop = min(stop, self.size.cols)
        if start >= stop:
            return
        if not protect:
            self._erase_graphic_cells(y, start, stop)
        requested_start, requested_stop = start, stop
        if row[start].role == "continuation" or (
            start > 0 and _spacer_pair(row.cells, start)
        ):
            start -= 1
        if row[stop - 1].width == 2:
            stop = min(stop + 1, self.size.cols)
        keep_history = (
            command is not None
            and not self.config.profile.screen.erase_severs_history_wrap
        )
        if (
            start == 0
            and not (protect and row[0].protected)
            and (y or not keep_history)
        ):
            prefix_erase = command == "ED" and y == 0
            self._end_incoming(
                y,
                spacer_only=command == "ECH"
                or (stop < self.size.cols and not prefix_erase),
            )
        if (
            not protect
            and requested_start == 0
            and requested_stop == self.size.cols
            and style.bg is None
            and row[-1].role != "spacer"
            and not row._reflow_glyph
        ):
            cols = self.size.cols
            self.lines[y] = PackedRow.from_columns(
                blank_columns(cols), False, row.identity, metrics=blank_metrics(cols)
            )
            self.anchor = None
            return
        cells = list(row.cells)
        blank = dataclasses.replace(BLANK, style=Style(bg=style.bg))
        next_wide = (
            row[-1].role == "spacer"
            and y + 1 < self.size.rows
            and self.lines[y + 1][0].width == 2
        )
        protected_head = protect and next_wide and self.lines[y + 1][0].protected
        if stop == self.size.cols and next_wide and not protected_head:
            following = list(self.lines[y + 1].cells)
            following[:2] = (blank, blank)
            self.set_row(y + 1, following)
        for i in range(start, stop):
            if protect and cells[i].protected:
                continue
            if (
                protect
                and i
                and (cells[i].role == "continuation" or _spacer_pair(row.cells, i))
                and cells[i - 1].width == 2
                and cells[i - 1].protected
            ):
                # Keep a wrap spacer only when the next row keeps its protected head.
                if i == self.size.cols - 1 and protected_head:
                    continue
                cells[i] = _continuation(cells[i - 1])
                continue
            cells[i] = (
                dataclasses.replace(BLANK, style=Style(bg=row[i].style.bg))
                if i < requested_start or i >= requested_stop
                else blank
            )
        sever = stop == self.size.cols and not (
            (protect and row[-1].protected) or protected_head
        )
        if (
            protect
            and any(c.protected for c in cells)
            and not (stop == self.size.cols and next_wide and not protected_head)
        ):
            sever = False
        self.set_row(y, cells, False if sever else None)
        self.anchor = None

    def edit(self, count: int, insert: bool, style: Style) -> None:
        """Insert or delete cells from the cursor through the right margin."""
        if not self.left <= self.x <= self.right:
            return
        current = self.lines[self.y]
        row = list(current.cells)
        end = self.right + 1
        self._erase_graphic_cells(self.y, self.x, end)
        n = min(count, end - self.x)
        cuts = [self.x, end] if insert else [self.x, self.x + n, end]
        for col in cuts:
            if 0 < col < len(row) and row[col].role == "continuation":
                for index in (col - 1, col):
                    row[index] = dataclasses.replace(
                        BLANK, style=Style(bg=row[index].style.bg)
                    )
        if current[-1].role == "spacer" and end == self.size.cols:
            self.erase(self.y, self.right, end, style)
            row[-1] = self.lines[self.y][-1]
        blanks = [dataclasses.replace(BLANK, style=Style(bg=style.bg))] * n
        row[self.x : end] = (
            (blanks + row[self.x : end - n])
            if insert
            else (row[self.x + n : end] + blanks)
        )
        self.set_row(self.y, row, False)
        self.anchor = None
        self.leading = ""
        self.pending = False

    def _overwritten_half(self, old: Cell, pen: Style, *, written: bool) -> Cell:
        if self.config.profile.screen.wide_overwrite == "background":
            return Cell(style=Style(bg=pen.bg), written=written)
        return dataclasses.replace(
            old, text=" ", width=1, role="normal", written=written, _origin=0
        )

    def put_ascii(
        self,
        text: str,
        style: Style,
        link: Hyperlink | None,
        protected: bool,
        modes: set[int],
        *,
        on_scroll: abc.Callable[[Rect], None] | None = None,
    ) -> None:
        """Place a printable ASCII run, installing each ordinary row once."""
        index = 0
        while index < len(text):
            if self.pending or (
                not index and (self.leading or self.anchor is not None)
            ):
                # The first glyph can join a prior cluster or wrap at the margin.
                self.put(
                    text[index], style, link, protected, modes, on_scroll=on_scroll
                )
                index += 1
                continue
            right = self.right if self.x <= self.right else self.size.cols - 1
            count = min(right + 1 - self.x, len(text) - index)
            end = self.x + count
            run = text[index : index + count]
            direction = 1 if self.primary else -1
            if not self.lines.write_ascii(
                self.y,
                self.x,
                run,
                style,
                link,
                protected,
                direction * (self.glyph_sequence + 1),
                direction,
            ):
                self.put(
                    text[index], style, link, protected, modes, on_scroll=on_scroll
                )
                index += 1
                continue
            self.glyph_sequence += count
            self.anchor = Position(self.y, end - 1)
            self.last = run[-1]
            self.x = min(right, end)
            self.pending = end > right
            index += count

    def put(
        self,
        ch: str,
        style: Style,
        link: Hyperlink | None,
        protected: bool,
        modes: set[int],
        *,
        on_scroll: abc.Callable[[Rect], None] | None = None,
    ) -> None:
        """Write or extend a grapheme at the current cursor."""
        origin = 0
        replaced_width = 0
        replaced_pos: tuple[int, int] | None = None
        clustering = DecMode.GRAPHEME_CLUSTERING in modes
        if self.leading:
            prefix, self.leading = self.leading, ""
            if len(ch) == 1 and joins(prefix, ch):
                if not self.config.limits._within(
                    "max_grapheme_codepoints", len(prefix) + 1
                ):
                    return
                ch = prefix + ch
        if clustering and (prop(ch[-1]) >> 2) & 15 == 7:
            self.leading = ch
            self.anchor = None
            return
        a = self.anchor
        if a is not None:
            old = self.lines.column(a.row, a.col)
            if len(ch) == 1 and joins(
                old.text, ch, DecMode.GRAPHEME_CLUSTERING in modes
            ):
                if not self.config.limits._within(
                    "max_grapheme_codepoints", len(old.text) + 1
                ):
                    return
                cluster = old.text + ch
                span = (
                    width(cluster, self.config.profile.unicode)
                    if clustering
                    else old.width
                )
                if span > old.width and (
                    self.size.cols < span
                    or (DecMode.AUTOWRAP not in modes and a.col + span > self.right + 1)
                ):
                    return
                if span == old.width:
                    self.lines.set_column(
                        a.row, a.col, dataclasses.replace(old, text=cluster)
                    )
                    if not self.config.profile.screen.rep_uses_last_graphic:
                        self.last = cluster
                    return
                replaced_width = old.width
                replaced_pos = (a.row, a.col)
                self.erase(a.row, a.col, a.col + old.width, old.style)
                self.goto(a.row, a.col)
                origin = old._origin
                ch, style, link, protected = (
                    cluster,
                    old.style,
                    old.hyperlink,
                    old.protected,
                )
        span = width(ch, self.config.profile.unicode)
        if not clustering and (prop(ch[0]) >> 2) & 15 == 6:
            span = 1
        if span <= 0:
            self.anchor = None
            return
        left = self.left if self.x >= self.left else 0
        right = self.right if self.x <= self.right else self.size.cols - 1
        if span > right - left + 1 or (
            DecMode.AUTOWRAP not in modes and self.x + span - 1 > right
        ):
            ch, span = "�", 1
        made_spacer = False
        if self.pending or self.x + span - 1 > right:
            if DecMode.AUTOWRAP in modes:
                full = (
                    left == 0
                    and right == self.size.cols - 1
                    and self.x + span - 1 >= right
                )
                if not self.pending and span == 2 and self.x == right:
                    made_spacer = full
                    padding = Style(bg=style.bg)
                    spacer = (
                        Cell("", 0, "spacer", padding, written=True)
                        if full
                        else dataclasses.replace(BLANK, style=padding, written=True)
                    )
                    self.lines.set_column(self.y, right, spacer)
                self.lines.set_wrapped(self.y, full)
                self.newline(style, wrapping=True, on_scroll=on_scroll)
                self.x = left
            elif self.x + span - 1 > right:
                return
        if _ANSI_INSERT in modes:
            if replaced_pos is not None and (self.y, self.x) == replaced_pos:
                delta = span - replaced_width
                if delta > 0:
                    self.edit(delta, True, style)
                elif delta < 0:
                    self.edit(-delta, False, style)
            else:
                self.edit(span, True, style)
        x, y = self.x, self.y
        self._erase_graphic_cells(y, x, x + span)
        if (
            x + span == self.size.cols
            and self.lines.column(y, self.size.cols - 1).role == "spacer"
        ):
            self.erase(y, self.size.cols - 1, self.size.cols, style)
        first = self.lines.column(y, x)
        if not made_spacer and (
            (x == 0 and first.width == 2) or (x == 1 and first.role == "continuation")
        ):
            self._end_incoming(y, spacer_only=True)
        if first.role == "continuation" and x:
            self.lines.set_column(
                y,
                x - 1,
                self._overwritten_half(
                    self.lines.column(y, x - 1), style, written=True
                ),
            )
        end = x + span
        if end < self.size.cols:
            tail = self.lines.column(y, end)
            if tail.role == "continuation":
                self.lines.set_column(
                    y, end, self._overwritten_half(tail, style, written=False)
                )
        cell = Cell(
            ch,
            span,
            "wide" if span == 2 else "normal",
            style,
            link,
            True,
            protected,
            _origin=origin or self.new_origin(),
        )
        self.lines.set_column(y, x, cell)
        if span == 2:
            self.lines.set_column(
                y,
                x + 1,
                dataclasses.replace(cell, text="", width=0, role="continuation"),
            )
        self.anchor = Position(y, x)
        self.last = ch[0] if self.config.profile.screen.rep_uses_last_graphic else ch
        self.pending = end > right and DecMode.AUTOWRAP in modes
        self.x = min(right, end)

    def resized(self, size: Size, reflow: bool) -> Grid:
        """Prepare a new viewport while readers retain the current one."""
        if self.size == size:
            return self
        result = copy.copy(self)
        result.tabs = self.tabs.copy()
        result.placements = self.placements.copy()
        result.resize(size, reflow)
        return result

    def resize(self, size: Size, reflow: bool) -> None:
        """Reflow or crop the viewport and map live and saved cursor positions."""
        if self.size == size:
            return
        old = self.size
        old_lines = [*self.history, *self.lines]
        sy, sx, saved_pending, style, link, protected = self.saved
        flowing = self.primary and reflow and size.cols != old.cols
        cursors = [
            Position(
                len(self.history) + self.y, self.x + int(flowing and self.pending)
            ),
            Position(len(self.history) + sy, sx + int(flowing and saved_pending)),
        ]
        retained_origin = self.viewport_origin - len(self.history)
        cursors.extend(
            Position(p.rect.row - retained_origin, p.rect.col) for p in self.placements
        )
        zone_index = len(cursors)
        cursors.extend(Position(z.abs_row - retained_origin, z.col) for z in self.zones)
        viewport_index = len(cursors)
        cursors.append(Position(len(self.history), 0))
        mapped = cursors.copy()
        pending = [self.pending, saved_pending]
        self.size = size
        rebuilt: list[Row] = []
        if flowing:
            logical: list[Cell] = []
            anchors: dict[int, int] = {}
            last = max(
                self.y,
                *(i for i, row in enumerate(self.lines) if row.used or row.wrapped),
                0,
            )
            trailing = old.rows - 1 - last
            active = old_lines[: len(self.history) + last + 1]
            pins: dict[int, list[tuple[int, int]]] = {}
            for index, point in enumerate(cursors):
                pins.setdefault(point.row, []).append((index, point.col))
            for i, row in enumerate(active):
                cells = row._unwrapped_cells()
                stop = len(row) if row.wrapped else row.text_used
                padding = row[-1].role == "spacer" and not cells[-1].written
                if padding:
                    stop = min(stop, len(row) - 1)
                glyph = row._reflow_glyph
                for index, col in pins.get(i, ()):
                    if glyph:
                        column = 2 if col else 0
                    else:
                        column = col - int(padding and col >= len(row))
                    anchors[index] = len(logical) + column
                if glyph:
                    lead = dataclasses.replace(row[0], text=glyph, width=2, role="wide")
                    tail = dataclasses.replace(
                        lead, text="", width=0, role="continuation"
                    )
                    logical.extend((lead, tail))
                else:
                    logical.extend(cells[:stop])
                if row.wrapped and i + 1 < len(active):
                    continue
                # Keep erase colors in the remaining columns of the last
                # physical row. Unwritten blanks never start another row.
                paint = cells[stop:] if not row.wrapped else ()
                pos = 0
                while pos < len(logical) or pos == 0:
                    folded = (
                        size.cols == 1
                        and pos + 1 < len(logical)
                        and logical[pos].width == 2
                        and logical[pos + 1].role == "continuation"
                    )
                    span = size.cols + int(folded)
                    end = min(pos + span, len(logical))
                    needs_spacer = (
                        end < len(logical)
                        and logical[end].role == "continuation"
                        and end > pos + 1
                    )
                    if needs_spacer:
                        end -= 1
                    for index, anchor in anchors.items():
                        last_part = end == len(logical)
                        if pos <= anchor < end or (last_part and anchor >= end):
                            column = max(0, anchor - pos)
                            mapped[index] = Position(
                                len(rebuilt), min(column, size.cols - 1)
                            )
                            if index < 2:
                                pending[index] = (
                                    last_part and anchor == end and column == span
                                )
                    if folded:
                        cells = [
                            dataclasses.replace(
                                logical[pos], text=" ", width=1, role="normal"
                            )
                        ]
                    else:
                        cells = logical[pos:end] + [BLANK] * (size.cols - (end - pos))
                    if end == len(logical) and paint and not folded:
                        start = end - pos
                        cells[start : start + len(paint)] = paint[: size.cols - start]
                    if needs_spacer:
                        cells[-1] = Cell(
                            "",
                            0,
                            "spacer",
                            Style(bg=logical[end].style.bg),
                            written=True,
                        )
                    if cells and cells[0].width == 0:
                        cells[0] = BLANK
                    if cells and cells[-1].width == 2:
                        cells[-1] = BLANK
                    if end < len(logical) and cells and not cells[-1].written:
                        cells[-1] = dataclasses.replace(cells[-1], written=True)
                    rebuilt.append(
                        Row(
                            tuple(cells),
                            end < len(logical),
                            self.blank().identity,
                            _reflow_glyph=logical[pos].text if folded else "",
                        )
                    )
                    if end >= len(logical):
                        break
                    pos = end
                logical = []
                anchors.clear()
            cut = max(0, len(rebuilt) - size.rows)
            viewport = mapped[viewport_index].row
            if cut < viewport:
                cut = min(viewport, cut + trailing)
            cut = min(cut, mapped[0].row)
            minimum = cut + size.rows
            while len(rebuilt) > minimum and not (
                rebuilt[-1].used or rebuilt[-1].wrapped
            ):
                rebuilt.pop()
        else:
            drop = max(0, self.y + 1 - size.rows)
            if self.primary:
                self.scrolled_total += drop
            rebuilt.extend(self.history)
            for row in self.lines[: drop + size.rows]:
                r = row[: size.cols]
                cells = list(r._unwrapped_cells() if old.cols != size.cols else r.cells)
                used = min(row.text_used, size.cols)
                if (
                    used
                    and used < len(row)
                    and row[used - 1].width != 2
                    and cells[used - 1].role == "normal"
                ):
                    cells[used - 1] = dataclasses.replace(cells[used - 1], written=True)
                cells.extend([BLANK] * (size.cols - len(cells)))
                rebuilt.append(
                    Row(
                        tuple(cells),
                        row.wrapped and size.cols == old.cols,
                        row.identity,
                        _reflow_glyph=row._reflow_glyph
                        if size.cols == old.cols
                        else "",
                    )
                )
            minimum = len(self.history) + drop + size.rows
            pending = [
                self.pending and self.x < size.cols,
                saved_pending and sx < size.cols,
            ]
        (cy, cx), (sy, sx) = mapped[:2]
        while len(rebuilt) < minimum:
            rebuilt.append(self.blank())
        self.restore_history(())
        for row in rebuilt[: -size.rows]:
            self.remember(row)
        self.lines = Viewport(rebuilt[-size.rows :])
        self.top = self.left = 0
        self.bottom = size.rows - 1
        self.right = size.cols - 1
        self.tabs.update(range((old.cols + 7) // 8 * 8, size.cols, 8))
        first = len(rebuilt) - size.rows
        if flowing:
            self.scrolled_total = max(self.scrolled_total, retained_origin + first)
        top = self.viewport_origin - len(self.history)
        bottom = self.viewport_origin + size.rows
        self.zones = tuple(
            dataclasses.replace(
                zone, abs_row=absolute, col=min(point.col, size.cols - 1)
            )
            for zone, point in zip(
                self.zones, mapped[zone_index:viewport_index], strict=True
            )
            if top <= (absolute := self.viewport_origin + point.row - first) < bottom
        )

        def project(
            index: int, placement: Placement, parent: Placement | None
        ) -> Placement | None:
            if parent is None:
                position = mapped[2 + index]
                row = position.row - first + self.viewport_origin
                col = position.col
            else:
                row = parent.rect.row + placement.offset.row
                col = parent.rect.col + placement.offset.col
            return _crop(placement, row, col, top, bottom, size.cols)

        self.placements = _anchored(self.placements, project)
        self.goto(cy - first, cx)
        self.pending = pending[0] and (not flowing or self.x == self.right)
        self.saved = (
            min(self.bottom, max(0, sy - first)),
            min(self.right, sx),
            pending[1] and (not flowing or sx >= self.right),
            style,
            link,
            protected,
        )


__all__ = ["Grid", "geometry"]
