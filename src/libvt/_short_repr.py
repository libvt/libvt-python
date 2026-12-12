"""Compact display values shared by repr, comparisons and wait errors."""

from __future__ import annotations

import typing as t

if t.TYPE_CHECKING:
    from .frame import Cell, Frame, Region, Row
    from .style import Color, Style
    from .terminal import Terminal

_LINES = 3
_WIDTH = 40


def quoted(text: str, width: int) -> str:
    """Limit the escaped text as well as the number of characters read."""
    field = repr(str.__getitem__(text, slice(width)))
    if str.__len__(text) <= width and len(field) <= width + 2:
        return field
    return field[:width] + "…" + field[0]


def excerpt(view: Region) -> str:
    """Quote the first rows that hold text, keyed by row, as ``{0: 'a', 4: 'b'}``.

    Blank rows are skipped so a prompt on row 20 still shows. Rows past the first
    few collapse into ``+N more``; an entirely blank screen reads ``blank``.
    """
    shown = []
    more = 0
    for index, row in enumerate(view.grid):
        text = row.text
        if not text.strip():
            continue
        if len(shown) < _LINES:
            # Keep text after a long cluster visible within a single line.
            if len(text) > 120:
                prefix = "".join(
                    glyph[:120] for _, _, glyph in row._glyphs(min(129, row.text_used))
                )
                if len(prefix) < len(text):
                    text = prefix + "…"
            shown.append((index, text))
        else:
            more += 1
    if not shown:
        return "blank"
    width = 128 if len(shown) == 1 else _WIDTH
    lines = ", ".join(f"{row}: {quoted(text, width)}" for row, text in shown)
    return "{" + lines + "}" + (f" +{more} more" if more else "")


def _color(color: Color) -> str:
    if isinstance(color, tuple):
        return "#{:02x}{:02x}{:02x}".format(*color)
    if isinstance(color, int):
        return color.name.lower()
    if color is None:
        return "default"
    return f"idx({color.index})"


def _style(style: Style) -> str:
    parts = [
        name
        for name in (
            "bold",
            "dim",
            "italic",
            "blink",
            "reverse",
            "conceal",
            "strike",
            "overline",
        )
        if getattr(style, name, False)
    ]
    if style.underline:
        from .style import UnderlineStyle

        kind = style.underline
        name = kind.name.lower() if isinstance(kind, UnderlineStyle) else str(kind)
        parts.append(f"underline={name}")
    parts.extend(
        f"{label}={_color(value)}"
        for label, field in (("fg", "fg"), ("bg", "bg"), ("ul", "underline_color"))
        if (value := getattr(style, field, None)) is not None
    )
    return " ".join(parts)


def cell_repr(cell: Cell) -> str:
    """Show the text and whichever other cell fields differ from a blank cell."""
    parts = [f"text={quoted(cell.text, 16)}"]
    if cell.width != 1:
        parts.append(f"width={cell.width}")
    if cell.role != "normal":
        parts.append(f"role={cell.role!r}")
    if style := _style(cell.style):
        parts.append(f"style=<{style}>")
    if cell.hyperlink is not None:
        parts.append(f"hyperlink={quoted(cell.hyperlink.uri, 40)}")
        if cell.hyperlink.id is not None:
            parts.append(f"id={quoted(cell.hyperlink.id, 20)}")
    if cell.written:
        parts.append("written=True")
    if cell.protected:
        parts.append("protected=True")
    return f"Cell({', '.join(parts)})"


def row_repr(row: Row) -> str:
    """Show the column count and the written text of one row."""
    wrapped = ", wrapped=True" if row.wrapped else ""
    return f"Row(cols={len(row)}, text={quoted(row.text, 60)}{wrapped})"


def _picture(name: str, view: Region) -> str:
    cursor = view.cursor
    if cursor is None:
        point = "None"
    else:
        point = f"({cursor.position.row}, {cursor.position.col})"
        if not cursor.visible:
            point += " hidden"
    buffer = (
        ", alternate" if getattr(view, "buffer_kind", "primary") != "primary" else ""
    )
    return (
        f"{name}(rows={view.rows}, cols={view.cols}, cursor={point}{buffer}, "
        f"lines={excerpt(view)})"
    )


def region_repr(region: Region) -> str:
    """Show a cropped or scrolled region by size, cursor and first lines."""
    return _picture("Region", region)


def frame_repr(frame: Frame) -> str:
    """Show a published frame by size, cursor and first lines.

    The class name is fixed, so the plain and the native engine print one text.
    """
    return _picture("Frame", frame)


def terminal_repr(terminal: Terminal) -> str:
    """Show a terminal by the frame it last published."""
    if "_frame" not in vars(terminal):
        return "Terminal(uninitialized)"
    return _picture("Terminal", terminal.frame)
