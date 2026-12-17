"""Paint the captured viewport as a static HTML fragment or a VT stream."""

from __future__ import annotations

import html
import itertools

from .config import _DEFAULT_CONFIG, RGB
from .frame import BLANK, Cell, Cursor, Frame, Row, Run, _display_glyph, _spacer_pair
from .style import AnsiColor, Appearance, Hyperlink, Indexed, Style, wire
from .unicode import joins, prop, width


def _printable(text: str) -> bool:
    return all(
        ord(c) >= 32 and not (127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF)
        for c in text
    )


def _safe_text(text: str) -> str:
    if _printable(text):
        return text
    return "".join(c if _printable(c) else "�" for c in text)


def _css_color(rgb: RGB) -> str:
    return f"rgb({rgb[0]},{rgb[1]},{rgb[2]})"


def _html_run(run: Run, appearance: Appearance, row: Row) -> str:
    style = run.style
    cell = row[run.start]
    fg, bg = appearance.colors(cell)
    ink = fg
    if style.dim:
        ink = RGB((fg[0] + bg[0]) // 2, (fg[1] + bg[1]) // 2, (fg[2] + bg[2]) // 2)
    css = ["color:" + _css_color(ink), "background-color:" + _css_color(bg)]
    if style.bold:
        css.append("font-weight:bold")
    if style.italic:
        css.append("font-style:italic")
    lines = []
    if style.underline:
        lines.append("underline")
        kind = ("none", "solid", "double", "wavy", "dotted", "dashed")[style.underline]
        css.append("text-decoration-style:" + kind)
        if style.underline_color is not None:
            color = appearance.resolve_rgb(style.underline_color, default_rgb=fg)
            css.append("text-decoration-color:" + _css_color(color))
    if style.overline:
        lines.append("overline")
    if style.strike:
        lines.append("line-through")
    if lines:
        css.append("text-decoration-line:" + " ".join(lines))
    blink = ' data-blink="true"' if style.blink else ""
    glyphs = []
    cells = row.cells
    for col in range(run.start, run.stop):
        glyph = cells[col]
        if glyph.role == "continuation":
            continue
        text = _safe_text(_display_glyph(cells, col))
        escaped = html.escape(text)
        if glyph.width and (glyph.width > 1 or not text.isascii()):
            glyphs.append(
                f'<span style="display:inline-block;width:{glyph.width}ch;'
                f'overflow:hidden;vertical-align:top;text-decoration:inherit">{escaped}</span>'
            )
        else:
            glyphs.append(escaped)
    span = f'<span style="{";".join(css)}"{blink}>{"".join(glyphs)}</span>'
    link = run.hyperlink
    if link is not None and _printable(link.uri):
        scheme = link.uri.partition(":")[0].lower()
        if scheme in {"http", "https", "mailto"} and ":" in link.uri:
            address = html.escape(link.uri, quote=True)
            tag = (
                f' data-link-id="{html.escape(link.id, quote=True)}"'
                if link.id and _printable(link.id)
                else ""
            )
            return f'<a href="{address}"{tag}>{span}</a>'
    return span


def html_frame(frame: Frame, *, unwrap: bool = False) -> str:
    """Render logical lines for reading or the physical viewport with its cursor."""
    appearance = frame.appearance
    fg, bg = appearance.colors(BLANK)
    css = (
        f"color:{_css_color(fg)};background-color:{_css_color(bg)};"
        "position:relative;display:inline-block;line-height:1;font-family:monospace;"
        "font-variant-ligatures:none;white-space:pre"
    )
    if unwrap:
        lines = []
        for parts in frame._logical_lines(styled=True):
            joined = Row(
                tuple(
                    cell
                    for row, stop in parts
                    for cell in row.cells[:stop]
                    if cell.role != "spacer"
                )
            )
            lines.append(
                "".join(_html_run(run, appearance, joined) for run in joined.runs)
            )
        return f'<pre class="libvt-screen" style="{css}">' + "\n".join(lines) + "</pre>"
    css += f";width:{frame.cols}ch"
    rows = [
        "".join(_html_run(run, appearance, row) for run in row.runs)
        + " " * (frame.cols - row.used)
        for row in frame.grid
    ]
    cursor = frame.cursor
    marker = ""
    if cursor and cursor.visible:
        y, x = cursor.position
        x = min(x, frame.cols - 1)
        ink = _css_color(appearance.theme.cursor)
        shape = {
            "block": f"width:1ch;height:1em;box-shadow:inset 0 0 0 1px {ink}",
            "bar": f"width:0.12ch;height:1em;background:{ink}",
            "underline": f"width:1ch;height:1em;box-shadow:inset 0 -0.12em {ink}",
        }[cursor.shape]
        marker = (
            f'<span aria-hidden="true" data-cursor-shape="{cursor.shape}" '
            f'data-blinking="{str(cursor.blinking).lower()}" '
            f'style="position:absolute;pointer-events:none;left:{x}ch;'
            f'top:{y}em;{shape}"></span>'
        )
    return (
        f'<pre class="libvt-screen" style="{css}">'
        + "\n".join(rows)
        + marker
        + "</pre>"
    )


def retained_half(cell: Cell) -> bool:
    """Whether erasing with this cell's background would discard visible attributes."""
    return not cell.written and (
        cell.hyperlink is not None
        or cell.protected
        or (cell.style != BLANK.style and cell.style != Style(bg=cell.style.bg))
    )


def erased(cell: Cell) -> Cell:
    """Return the blank an erase leaves for a cell: only its background stays."""
    return Cell(style=Style(bg=cell.style.bg))


def displayable(row: Row, start: int, stop: int) -> tuple[Cell, ...]:
    """Return columns ``start`` to ``stop`` as a receiver can show them.

    A receiver gets a spacer from a wide glyph that wrapped, in the last column of
    a wrapped row, and from a wide glyph that a spacer completes. A spacer
    anywhere else fills one column, so it is painted as a blank and no later cell
    moves.
    """
    cells = row.cells[start:stop]
    if not any(c.role == "spacer" for c in cells):
        return cells
    edge = len(row) - 1 if row.wrapped else -1
    return tuple(
        erased(c)
        if c.role == "spacer"
        and start + i != edge
        and not _spacer_pair(row.cells, start + i)
        else c
        for i, c in enumerate(cells)
    )


def _can_seed_wrap(row: Row, col: int) -> bool:
    if col == 0 and len(row) > 1:
        return False
    cell = row[col]
    if cell.written:
        return cell.width == 1 or cell.role == "continuation"
    return (
        cell.width == 1
        and not retained_half(cell)
        and (col < len(row) - 1 or not row.wrapped)
    )


def _cursor_controls(cursor: Cursor, previous: Cursor | None = None) -> str:
    controls = ""
    if previous is None or (cursor.shape, cursor.blinking) != (
        previous.shape,
        previous.blinking,
    ):
        shape = {"block": 1, "underline": 3, "bar": 5}[cursor.shape]
        controls = f"\x1b[{shape + int(not cursor.blinking)} q"
    if previous is None or cursor.visible != previous.visible:
        controls += "\x1b[?25h" if cursor.visible else "\x1b[?25l"
    return controls


def pending_cursor_delta(previous: Frame, following: Frame) -> bytes | None:
    """Keep the receiver's existing wrap state when only presentation changes."""
    old, new = previous.cursor, following.cursor
    if (
        old is not None
        and new is not None
        and old.pending_wrap
        and new.pending_wrap
        and old.position == new.position
        and previous.input_state == following.input_state
        and previous.buffer_kind == following.buffer_kind
        and previous.modes ^ following.modes <= {12, 25}
    ):
        return _cursor_controls(new, old).encode("ascii")
    return None


class _VtPainter:
    def __init__(
        self,
        frame: Frame,
        *,
        incremental: bool = False,
        previous: Frame | None = None,
    ) -> None:
        self.pen = Style()
        self.link: Hyperlink | None = None
        self.protected = False
        self.clustering = frame.input_state is None or 2027 in frame.modes
        self.previous = ""
        self.saved: tuple[int, int, Style, Hyperlink | None, bool] | None = None
        self.pending_row = (
            frame.cursor.row
            if frame.cursor is not None
            and frame.cursor.pending_wrap
            and not frame._phantom_column
            else None
        )
        self.out = [
            (
                "\x1b%G\x0f\x1b(B\x1b[?6;69l\x1b[r\x1b[4l\x1b[?7h"
                '\x1b[0m\x1b[0"q\x1b]8;;\x1b\\'
            )
        ]
        if incremental:
            self.out.append("\x1b[?2027" + ("h" if self.clustering else "l"))
            return
        self.out.append("\x1b[2J")
        if frame.cols == 132 and 3 in frame.modes:
            self.out.append("\x1b[?40;3h")
            if 40 not in frame.modes:
                self.out.append("\x1b[?40l")
        theme = frame.appearance.theme
        self.out.append("\x1b[?5" + ("h" if frame.appearance.reverse else "l"))
        self.out.append("\x1b[?2027" + ("h" if self.clustering else "l"))
        if frame.cursor and frame.cursor.pending_wrap and not frame._phantom_column:
            y, col = frame.cursor.position
            col = min(col, frame.cols - 1)
            edge = col or frame.cols - 1
            if edge < frame.cols - 1:
                self.out.append(f"\x1b[?69h\x1b[1;{edge + 1}s")
            self.move(y, edge)
            self.out.append(" ")
            if col < edge:
                self.out.append(f"\x1b[{frame.cols}Z")
            self.save_wrap(y, col)
            self.out.append("\x1b[?69l\x1b[2J")
        for code, rgb in (
            (10, theme.foreground),
            (11, theme.background),
            (12, theme.cursor),
        ):
            self.out.append(f"\x1b]{code};#{bytes(rgb).hex()}\x1b\\")
        # A later patch can use a palette entry for the first time. Include
        # unused custom colors and restore entries reset since the last paint.
        defaults = _DEFAULT_CONFIG.theme.palette
        prior = previous.appearance.theme.palette if previous is not None else defaults
        colors = {
            i
            for i, rgb in enumerate(theme.palette)
            if rgb != defaults[i] or rgb != prior[i]
        }
        for row in frame.grid:
            for run in row.runs:
                for color in (run.style.fg, run.style.bg, run.style.underline_color):
                    if isinstance(color, (AnsiColor, Indexed)):
                        colors.add(
                            int(color) if isinstance(color, AnsiColor) else color.index
                        )
        if colors:
            entries = ";".join(
                f"{i};#{bytes(theme.palette[i]).hex()}" for i in sorted(colors)
            )
            self.out.append(f"\x1b]4;{entries}\x1b\\")

    def move(self, row: int, col: int) -> None:
        self.out.append(f"\x1b[{row + 1};{col + 1}H")
        self.previous = ""

    def select(self, cell: Cell) -> None:
        if self.pen != cell.style:
            self.out.append(wire(cell.style))
            self.pen = cell.style
        if self.protected != cell.protected:
            self.out.append(f'\x1b[{int(cell.protected)}"q')
            self.protected = cell.protected
        link = cell.hyperlink
        if link is not None and not _printable(link.uri):
            link = None
        if link != self.link:
            opts = ""
            if (
                link
                and link.id
                and _printable(link.id)
                and not {":", ";"}.intersection(link.id)
            ):
                opts = "id=" + link.id
            self.out.append(f"\x1b]8;{opts};{link.uri if link else ''}\x1b\\")
            self.link = link

    def mode(self, clustering: bool) -> None:
        if self.clustering != clustering:
            self.clustering = clustering
            self.previous = ""
            self.out.append("\x1b[?2027" + ("h" if clustering else "l"))

    def glyph(self, cell: Cell) -> None:
        self.select(cell)
        text = _safe_text(cell.text)
        if not text:
            return
        if not text.isascii():
            scalar = 1 if (prop(text[0]) >> 2) & 15 == 6 else width(text[0])
            scalar_fits = scalar == cell.width and all(
                joins(text[:i], text[i], enabled=False) for i in range(1, len(text))
            )
            full_fits = width(text) == cell.width
            if full_fits != scalar_fits:
                self.mode(full_fits)
            if joins(self.previous, text[0], self.clustering):
                mode = self.clustering
                self.mode(not mode)
                self.mode(mode)
        self.out.append(text)
        self.previous = text

    def prepare_halves(self, row: Row, y: int) -> None:
        """Recreate rich unwritten halves on a clear row before laying out its text."""
        cells = row.cells
        halves = [x for x, cell in enumerate(cells) if retained_half(cell)]
        for x in reversed(halves):
            if x:
                # Overwriting the lead leaves its former continuation unwritten.
                self.move(y, x - 1)
                self.select(cells[x])
                self.out.append("界")
                self.move(y, x - 1)
                self.select(BLANK)
                self.out.append(" ")
                self.move(y, 0)
                self.out.append(f"\x1b[{x}X")
            else:
                # Shift the pair left to place the surviving half in column zero.
                # A temporary right margin protects already prepared columns.
                stop = next(
                    (i for i, cell in enumerate(cells) if not retained_half(cell)),
                    len(cells),
                )
                if stop == len(cells):
                    msg = "painting an entirely rich unwritten row needs a spare column"
                    raise ValueError(msg)
                limited = stop < len(cells) - 1
                if limited:
                    self.out.append(f"\x1b[?69h\x1b[1;{stop + 1}s")
                self.move(y, 0)
                self.select(BLANK)
                self.out.append("\x1b[@")
                self.select(cells[0])
                self.out.append("界")
                self.move(y, 0)
                self.select(BLANK)
                self.out.append(" ")
                self.move(y, 0)
                self.out.append("\x1b[P")
                if limited:
                    self.out.append("\x1b[?69l")

    def row(self, row: Row, y: int, incoming_wrap: bool) -> None:
        if not incoming_wrap:
            self.move(y, 0)
        col = 0
        # Cross the preceding row's margin even when this row is empty.
        stop = max(row.used, int(incoming_wrap))
        for written, cells in itertools.groupby(
            displayable(row, 0, stop), key=lambda c: c.written
        ):
            group = list(cells)
            if written:
                for cell in group:
                    if cell.width:
                        self.glyph(cell)
                    col += 1
            else:
                for (saved, _), like in itertools.groupby(
                    group, key=lambda c: (retained_half(c), c.style)
                ):
                    blanks = list(like)
                    if saved:
                        col += len(blanks)
                        if col < len(row):
                            self.move(y, col)
                        continue
                    if incoming_wrap and col == 0:
                        self.out.append(" ")
                    self.move(y, col)
                    self.select(blanks[0])
                    self.out.append(f"\x1b[{len(blanks)}X")
                    col += len(blanks)
                    if col < len(row):
                        self.move(y, col)
        if row.wrapped and col < len(row):
            self.move(y, len(row) - 1)
            self.select(row[-1])
            self.out.append(" ")

    def rejoin_spacer(self, spacer: Cell, row: Row, y: int) -> None:
        head = row[0]
        self.move(y - 1, len(row) - 1)
        if head.width == 2 and spacer.style.bg == head.style.bg:
            self.glyph(head)
            return

        # Restore the spacer's pen, then vacate the two placeholder cells without
        # erasing the incoming wrap. The first cell inherits its own background.
        self.select(Cell(style=spacer.style))
        self.out.append("界\x1b[?69h\x1b[1;2s")
        self.move(y, 0)
        self.select(head)
        self.out.append("\x1b[2@\x1b[?69l")
        if head.written:
            self.glyph(head)
        second = row[1]
        if second.width:
            self.move(y, 1)
            if second.written:
                self.glyph(second)
            else:
                self.select(second)
                self.out.append("\x1b[X")

    def save_wrap(self, row: int, col: int) -> None:
        self.saved = row, col, self.pen, self.link, self.protected
        self.out.append("\x1b7")

    def restore_wrap(self) -> None:
        assert self.saved is not None
        _, _, self.pen, self.link, self.protected = self.saved
        self.out.append("\x1b8")
        self.previous = ""

    def _seed_pending(self, row: Row, y: int, col: int) -> bool:
        edge = (
            col
            if _can_seed_wrap(row, col)
            else next(
                (x for x in range(len(row) - 1, 0, -1) if _can_seed_wrap(row, x)),
                None,
            )
        )
        if edge is None:
            # A wide placeholder sets pending across columns 0 and 1. Replacing
            # its head restores column 0 and leaves the original unwritten pen at 1.
            if (
                len(row) < 2
                or row[0].width != 1
                or retained_half(row[0])
                or row[1].written
                or row[1].width != 1
            ):
                return False
            if len(row) > 2:
                self.out.append("\x1b[?69h\x1b[1;2s")
            self.move(y, 0)
            self.select(row[1])
            self.out.append("界")
            self.save_wrap(y, 1)
            if len(row) > 2:
                self.out.append("\x1b[?69l")
            self.move(y, 0)
            if row[0].written:
                self.glyph(row[0])
            else:
                self.select(row[0])
                self.out.append(" ")
                self.move(y, 0)
                self.out.append("\x1b[X")
            return True

        last = row[edge]
        limited = edge < len(row) - 1
        if limited:
            self.out.append(f"\x1b[?69h\x1b[1;{edge + 1}s")
        lead = edge - int(last.role == "continuation")
        self.move(y, lead)
        if last.written:
            self.glyph(row[lead])
        else:
            self.select(last)
            self.out.append(" ")
        self.save_wrap(y, edge)
        if limited:
            self.out.append("\x1b[?69l")
        if not last.written:
            self.move(y, edge)
            self.out.append("\x1b[X")
        return True

    def save_pending(self, frame: Frame, cursor: Cursor, rows: tuple[Row, ...]) -> bool:
        y, col = cursor.position
        col = min(col, frame.cols - 1)
        if (self.saved is None or self.saved[0] != y) and not self._seed_pending(
            rows[y], y, col
        ):
            return False
        assert self.saved is not None
        if self.saved[1] == col:
            return True

        # Tabulation can move a pending cursor without modifying cells or tab stops.
        limited = 0 < col < frame.cols - 1
        if limited:
            self.out.append(f"\x1b[?69h\x1b[1;{col + 1}s")
        self.restore_wrap()
        self.out.append(f"\x1b[{frame.cols}{'I' if col else 'Z'}")
        self.save_wrap(y, col)
        if limited:
            self.out.append("\x1b[?69l")
        return True

    def _paint_phantom(self, frame: Frame, target: int, rows: tuple[Row, ...]) -> None:
        # Restoring a saved cursor on a tmux pane cancels deferred wrapping.
        # Write the last glyph again, or erase a blank line with its own
        # background. Vertical positioning carries that wrap to the target.
        for y in itertools.chain((target,), range(frame.rows)):
            row = rows[y]
            last = row[-1]
            if last.written and last.role != "spacer":
                col = frame.cols - 1 - int(last.role == "continuation")
                self.move(y, col)
                self.glyph(row[col])
            elif not row.wrapped and not row.text_used and all(c == last for c in row):
                self.move(y, frame.cols - 1)
                self.select(last)
                self.out.append(" \x1b[2K")
            else:
                continue
            if y != target:
                self.out.append(f"\x1b[{target + 1}d")
            return
        # Non-blank rows with an unwritten right edge cannot use EL 2 for phantom wrap.
        self.move(target, min(frame.cursor.col if frame.cursor else 0, frame.cols - 1))

    def finish(self, frame: Frame, *, rows: tuple[Row, ...] | None = None) -> bytes:
        painted = rows if rows is not None else frame.grid
        cursor = frame.cursor
        if cursor:
            seeded = (
                self.save_pending(frame, cursor, painted)
                if cursor.pending_wrap and not frame._phantom_column
                else True
            )
            row, col = cursor.position
            col = min(col, frame.cols - 1)
            self.out.append(_cursor_controls(cursor))
            if cursor.pending_wrap and frame._phantom_column:
                self._paint_phantom(frame, row, painted)
            elif cursor.pending_wrap and seeded:
                self.restore_wrap()
            else:
                self.move(row, col)
        else:
            self.out.append("\x1b[?25l")
        self.select(BLANK)
        if frame.input_state is not None:
            self.mode(2027 in frame.modes)
        return "".join(self.out).encode("utf-8")


def _all_retained_halves(row: Row) -> bool:
    return all(retained_half(cell) for cell in row)


def _written_edge(row: Row) -> bool:
    edge = row[-1]
    return edge.written and edge.role != "spacer"


def _paint_rows(painter: _VtPainter, rows: tuple[Row, ...], cols: int) -> None:
    full = tuple(_all_retained_halves(row) for row in rows)
    if all(full) or (cols < 3 and any(full)):
        for y, row in enumerate(rows):
            painter.prepare_halves(row, y)
        return

    height = len(rows)
    pivot = next(y for y in reversed(range(height)) if not full[y])
    outgoing = {y for y, row in enumerate(rows) if row.wrapped and not row[-1].written}
    incoming = {
        y
        for y in range(1, height)
        if rows[y - 1].wrapped and (y in outgoing or retained_half(rows[y][0]))
    }
    before = incoming - {y + 1 for y in outgoing}
    spacers = {
        y
        for y in range(1, height)
        if cols > 1
        and rows[y - 1].wrapped
        and rows[y - 1][-1]
        == Cell("", 0, "spacer", Style(bg=rows[y - 1][-1].style.bg), written=True)
    }
    rebuilt = {
        y
        for y in spacers
        if rows[y - 1][-2].width == 2
        or rows[y][0].width != 2
        or rows[y - 1][-1].style.bg != rows[y][0].style.bg
    }
    deferred_spacers = (before & spacers) - rebuilt
    before -= spacers
    msg = "VT painting cannot preserve this wrap across decorated unwritten blanks"
    if any(not _written_edge(rows[y - 1]) or y - 1 in rebuilt for y in before) or any(
        retained_half(rows[y][x]) for y in rebuilt for x in range(2)
    ):
        raise ValueError(msg)
    if any(y > pivot for y in incoming) or any(
        y + 1 == height
        or (y >= pivot and (y + 1 in outgoing or retained_half(rows[y + 1][0])))
        for y in outgoing
    ):
        # Stage the suffix one row up to leave a donor below it. Full-width
        # scrolling carries the wrapped rows back to their target positions.
        spare = next(
            (
                y
                for y in range(min(pivot, height - 2), -1, -1)
                if not full[y]
                and (y == 0 or not rows[y - 1].wrapped or _written_edge(rows[y - 1]))
                and (
                    not rows[y].wrapped
                    or (_written_edge(rows[y]) and rows[y + 1][0].written)
                )
            ),
            None,
        )
        if spare is None or rows[-1].wrapped:
            raise ValueError(msg)
        prefix = rows[:spare]
        preceding = prefix[-1] if prefix and prefix[-1].wrapped else None
        if preceding is not None:
            prefix = (*prefix[:-1], Row(preceding.cells))
        staged = (*prefix, *rows[spare + 1 :], Row((BLANK,) * cols))
        _paint_rows(painter, staged, cols)
        painter.select(BLANK)
        painter.out.append(f"\x1b[{spare + 1};{height}r\x1b[T\x1b[r")
        if preceding is not None:
            # Rejoin the row before the scroll region through its existing glyph.
            lead = cols - 1 - int(preceding[-1].role == "continuation")
            painter.move(spare - 1, lead)
            painter.glyph(preceding[lead])
            painter.select(BLANK)
            painter.out.append(" ")
            painter.move(spare, 0)
            painter.out.append("\x1b[X")
        painter.prepare_halves(rows[spare], spare)
        painter.row(rows[spare], spare, False)
        if rows[spare].wrapped:
            painter.glyph(rows[spare + 1][0])
        return

    # Work from the outer edges toward the last row with its own scratch column.
    for y in itertools.chain(range(pivot), range(height - 1, pivot, -1), (pivot,)):
        row = rows[y]
        if y in before:
            # Mark the preceding row as wrapped before restoring this row.
            painter.select(BLANK)
            painter.move(y - 1, cols - 1)
            painter.out.append("  ")
            painter.move(y, 0)
            painter.out.append("\x1b[X")
        if y in outgoing and y < pivot and full[y]:
            # Scroll the decorated prefix over a pending placeholder. The last
            # column stays in place, and tabulation carries pending to its edge.
            painter.prepare_halves(Row((BLANK,) * (cols - 1) + (row[-1],)), y)
            painter.prepare_halves(Row((*row.cells[:-1], BLANK)), y + 1)
            painter.select(BLANK)
            painter.out.append(f"\x1b[{y + 1};{y + 2}r\x1b[?69h\x1b[1;{cols - 1}s")
            painter.move(y, cols - 2)
            painter.out.append(f" \x1b[S\x1b[?69l\x1b[{cols}I")
            if painter.pending_row == y:
                painter.save_wrap(y, cols - 1)
            painter.out.append(" ")
            painter.move(y + 1, 0)
            painter.out.append("\x1b[X\x1b[r")
            continue
        if y in outgoing:
            painter.select(BLANK)
            painter.move(y, cols - 1)
            painter.out.append(" ")
            painter.save_wrap(y, cols - 1)
            painter.move(y, cols - 1)
            painter.out.append("\x1b[X")
        if full[y]:
            neighbor = y + (1 if y < pivot else -1)
            painter.prepare_halves(Row((row[0],) + (BLANK,) * (cols - 1)), y)
            painter.prepare_halves(Row((BLANK, *row.cells[1:])), neighbor)

            # Scroll the right-hand rectangle into the target. Column zero stays put.
            top, bottom = sorted((y, neighbor))
            painter.select(BLANK)
            painter.out.append(f"\x1b[{top + 1};{bottom + 1}r\x1b[?69h\x1b[2;{cols}s")
            painter.move(top, 1)
            painter.out.append("\x1b[S" if y < neighbor else "\x1b[T")
            painter.out.append("\x1b[?69l\x1b[r")
        else:
            painter.prepare_halves(row, y)
        if y in outgoing:
            # Paint the row before setting the wrap so a trailing ECH cannot undo it.
            painter.row(Row(row.cells), y, False)
            if y in rebuilt:
                painter.rejoin_spacer(rows[y - 1][-1], row, y)
            # ECH removes the temporary space without severing its incoming wrap.
            painter.select(BLANK)
            painter.restore_wrap()
            painter.out.append(" ")
            painter.move(y + 1, 0)
            painter.out.append("\x1b[X")

    wraps = outgoing | {y - 1 for y in before | deferred_spacers | rebuilt}
    wrapped = False
    for y, row in enumerate(rows):
        if y not in outgoing:
            painter.row(row, y, wrapped)
            if y in rebuilt:
                painter.rejoin_spacer(rows[y - 1][-1], row, y)
                if row.wrapped and y not in wraps:
                    edge = row[-1]
                    lead = cols - 1 - int(edge.role == "continuation")
                    painter.move(y, lead)
                    if edge.role != "spacer":
                        painter.glyph(row[lead])
        wrapped = row.wrapped and y not in wraps

    for y in sorted(deferred_spacers):
        painter.rejoin_spacer(rows[y - 1][-1], rows[y], y)


def vt_frame(frame: Frame, *, previous: Frame | None = None) -> bytes:
    """Serialize a full paint and the palette for subsequent patches."""
    painter = _VtPainter(frame, previous=previous)
    rows = frame.grid
    if rows[-1].wrapped:
        rows = (*rows[:-1], Row(rows[-1]._unwrapped_cells(), False))
    if frame.cols == 1:
        # A receiver needs a second column to create a decorated half glyph.
        rows = tuple(
            Row((erased(row[0]),), row.wrapped) if retained_half(row[0]) else row
            for row in rows
        )
    elif frame.cols == 2:
        rows = tuple(
            Row((*row.cells[:-1], erased(row[-1])), row.wrapped)
            if _all_retained_halves(row)
            else row
            for row in rows
        )
    elif all(_all_retained_halves(row) for row in rows):
        last = rows[-1]
        rows = (*rows[:-1], Row((*last.cells[:-1], erased(last[-1])), last.wrapped))
    _paint_rows(painter, rows, frame.cols)
    return painter.finish(frame, rows=rows)
