"""Visual assertions, portable frame goldens and cell-level differences."""

from __future__ import annotations

import dataclasses
import difflib
import itertools
import json
import re
import textwrap
import types
import unicodedata
from collections import abc
from dataclasses import dataclass
from typing import Literal

from . import _scripted, _short_repr, recorder as _recorder
from ._presentation import (
    MaskSpec,
    ScrubberSpec,
    _Rule,
    compile_masks,
    compile_rules,
    masked_cells,
    prepare,
)
from ._visual_diff import (
    _canonical_golden_gaps,
    column_lengths,
    format_vt_diff_lines,
    golden_column_lengths,
)
from .config import UnicodeBehavior
from .errors import ScreenMismatch
from .frame import (
    Cell,
    Cursor,
    Frame,
    FrameSource,
    Rect,
    Region,
    Row,
    Run,
    _display_glyph,
)
from .modes import _ANSI_INSERT, _ANSI_NEWLINE, DecMode
from .style import AnsiColor, Color, Indexed
from .unicode import graphemes, joins, width

__all__ = [
    "Actual",
    "ColorMode",
    "CursorExpectation",
    "Golden",
    "MaskSpec",
    "ScriptedTransport",
    "ScrubberSpec",
    "VtScreenView",
    "assert_box",
    "assert_screen",
    "diff",
    "format_flight_recorder",
    "format_screen_box",
    "format_vt_diff_lines",
    "golden",
    "serialize_vt_snapshot",
    "vt_screen",
]

format_flight_recorder = _recorder.format_flight_recorder
ScriptedTransport = _scripted.ScriptedTransport

type Actual = Region | FrameSource
type ColorMode = Literal["tokens", "resolved"]
type _EarlierGolden = Literal[
    "before-padding", "before-underline", "before-gaps", "with-gaps"
]
type CursorExpectation = tuple[int, int] | types.EllipsisType | None


def _one(actual: Actual) -> Region:
    return actual if isinstance(actual, Region) else actual.frame


def _printable(s: str) -> str:
    return "".join(
        f"\\u{ord(c):04x}"
        if ord(c) < 32
        or 127 <= ord(c) < 160
        or 0xD800 <= ord(c) <= 0xDFFF
        or unicodedata.bidirectional(c)
        in {"LRE", "RLE", "LRO", "RLO", "PDF", "FSI", "LRI", "RLI", "PDI"}
        else c
        for c in s
    )


def _box_parts(
    row: Row, masked: abc.Container[int] = (), *, fill_spacers: bool = True
) -> list[str]:
    """Format each physical column, including padding before a wrapped wide glyph."""
    parts = []
    cells = row.cells
    for col, cell in enumerate(cells):
        raw = _display_glyph(cells, col) if fill_spacers else cell.text
        if raw and col in masked:
            parts.append("·" * (cell.width or 1))
        else:
            parts.append(_printable(raw))
    return parts


def _assertion_point(actual: Actual) -> tuple[Region, dict[int, int | None]]:
    if not isinstance(actual, Region):
        point = getattr(actual, "_assertion_point", None)
        if callable(point):
            return point()
    return _one(actual), {}


def _check_cursor(
    actual: Region,
    expected: CursorExpectation,
    ends: dict[int, int | None],
    *,
    captured: Region,
) -> None:
    if expected is ...:
        return
    current = (
        actual.cursor.position if actual.cursor and actual.cursor.visible else None
    )
    if current != expected:
        position = tuple(current) if current is not None else None
        msg = f"Cursor differs: expected {expected!r}, actual {position!r}"
        raise ScreenMismatch(msg, actual=captured, _journal_ends=ends)


def _expected_glyph(
    text: str, offset: int, stored: str, following: str, *, clustered: bool
) -> str:
    if stored and text.startswith(stored, offset):
        end = offset + len(stored)
        # A stored boundary can divide a cluster in the current mode.
        if (
            end == len(text)
            or not joins(stored, text[end], clustered)
            or (following and joins(stored, following, clustered))
        ):
            return stored
    elif (
        not clustered
        and len(stored) > 1
        and len(graphemes(stored, clustered=False)) > 1
    ):
        clustered = True

    end = offset + 1
    while end < len(text):
        prefix = text[offset:end]
        if not joins(prefix, text[end], clustered) or (
            not clustered and not width(prefix)
        ):
            break
        end += 1
    return text[offset:end]


def _text_mismatch(row: Row, y: int, wanted: str, clustered: bool) -> str:
    observed = row.text
    stop = row.text_used
    if stop and row[stop - 1].role == "spacer":
        stop -= 1
    offset = 0
    changed = stop
    for col, cell in enumerate(row.cells[:stop]):
        got = cell.text
        if not got or cell.role == "spacer":
            continue
        end = offset + len(got)
        need = _expected_glyph(
            wanted, offset, got, observed[end : end + 1], clustered=clustered
        )
        if need != got:
            changed = col
            break
        offset = end
    else:
        got = ""
        need = _expected_glyph(wanted, offset, got, "", clustered=clustered)
    if need == got:
        return f"Row {y} has different writing or wrap information"
    left = repr(need) if need else "padding"
    padding = "outside the viewport" if changed == len(row) else "padding"
    right = repr(got) if got else padding
    return (
        f"First difference at row {y}, column {changed}: "
        f"expected {left}, actual {right}"
    )


def assert_screen(
    actual: Actual,
    expected: abc.Sequence[str] | str,
    *,
    cursor: CursorExpectation = ...,
) -> None:
    """Compare physical rows, written spaces and an optional cursor position."""
    f, ends = _assertion_point(actual)
    if isinstance(expected, str):
        block = (
            textwrap.dedent(expected).removeprefix("\n").removesuffix("\n")
            if expected.startswith("\n")
            else expected.removesuffix("\n")
        )
        lines = tuple(block.split("\n")) if block else ()
    else:
        lines = tuple(expected)
    if len(lines) > f.rows:
        msg = f"First difference at row {f.rows} beyond the viewport"
        raise ScreenMismatch(msg, actual=f, _journal_ends=ends)
    for y, row in enumerate(f.grid):
        want = lines[y] if y < len(lines) else ""
        if row.text != want:
            clustered = (
                DecMode.GRAPHEME_CLUSTERING in f.modes
                if isinstance(f, Frame)
                else f._width_model.grapheme_clustering
            )
            detail = _text_mismatch(row, y, want, clustered)
            msg = f"Screen text differs\n\n{detail}\n{format_screen_box(f)}"
            raise ScreenMismatch(msg, actual=f, _journal_ends=ends)
    _check_cursor(f, cursor, ends, captured=f)


def _box_width(
    body: str,
    cells: list[tuple[str, int]],
    model: UnicodeBehavior,
    *,
    clustered: bool,
) -> tuple[int, int | None]:
    physical = offset = 0
    changed = None
    while offset < len(body):
        stored, columns = cells[physical] if physical < len(cells) else ("", 0)
        after = physical + columns
        following = cells[after][0][:1] if after < len(cells) else ""
        glyph = _expected_glyph(body, offset, stored, following, clustered=clustered)
        offset += len(glyph)
        if stored == glyph:
            physical = after
        else:
            if changed is None:
                changed = physical
            physical += width(glyph, model)
    return physical, changed


def assert_box(
    actual: Actual,
    expected: str,
    *,
    cursor: CursorExpectation = ...,
    scrubbers: abc.Sequence[ScrubberSpec] = (),
) -> None:
    """Compare a boxed display-column expectation with literal interior cells."""
    captured, ends = _assertion_point(actual)
    f = _prepared(captured, None, compile_rules(scrubbers))
    diagram = textwrap.dedent(expected).removeprefix("\n").removesuffix("\n")
    lines = diagram.split("\n")
    top = re.fullmatch(r"┌(─+)┐", lines[0])
    if len(lines) < 3 or not top or lines[-1] != "└" + top[1] + "┘":
        msg = "expected a rectangular box with matching borders and at least one row"
        raise ValueError(msg)
    cols = len(top[1])
    clustered = (
        DecMode.GRAPHEME_CLUSTERING in f.modes
        if isinstance(f, Frame)
        else f._width_model.grapheme_clustering
    )
    rows: list[tuple[str, str, bool, int | None]] = []
    for i, line in enumerate(lines[1:-1]):
        match = re.fullmatch(r"│(.*)│([W↪↩])?", line)
        if not match:
            msg = f"box row {i} requires left and right borders"
            raise ValueError(msg)
        body = match[1]
        row = f[i] if i < f.rows else None
        observed = row.display_text if row is not None else ""
        changed = None
        if row is None or cols != f.cols or body != observed:
            cells = (
                [
                    (" " if cell.role == "spacer" else cell.text, cell.width or 1)
                    for cell in row
                ]
                if row is not None
                else []
            )
            physical, changed = _box_width(
                body, cells, f._width_model, clustered=clustered
            )
            if physical != cols:
                msg = f"box row {i} occupies {physical} columns, border spans {cols}"
                raise ValueError(msg)
        rows.append((body, observed, bool(match[2]), changed))
    if len(rows) != f.rows or cols != f.cols:
        msg = (
            f"expected {len(rows)} rows by {cols} columns, "
            f"observed {f.rows} by {f.cols}"
        )
        raise ScreenMismatch(msg, actual=captured, _journal_ends=ends)
    for i, (body, observed, wrapped, changed) in enumerate(rows):
        row = f[i]
        if observed != body:
            col = changed if changed is not None else cols
            msg = (
                f"cell ({i}, {col}) expected {body!r}, "
                f"observed {observed!r}\n{golden(f).serialize()}"
            )
            raise ScreenMismatch(msg, actual=captured, _journal_ends=ends)
        if row.wrapped != wrapped:
            msg = f"row {i} wrap expected {wrapped}, observed {row.wrapped}"
            raise ScreenMismatch(msg, actual=captured, _journal_ends=ends)
    _check_cursor(f, cursor, ends, captured=captured)


def _color(c: Color) -> str:
    if c is None:
        return "default"
    if isinstance(c, AnsiColor):
        return "ansi:" + c.name.lower()
    if isinstance(c, Indexed):
        return f"index:{c.index}"
    return "#{:02x}{:02x}{:02x}".format(*c)


@dataclass(frozen=True, slots=True)
class Golden:
    """Versioned, display-safe presentation captured for a golden assertion."""

    presentation: str

    def __post_init__(self) -> None:
        """Normalize older snapshots that explicitly record written intervals."""
        object.__setattr__(
            self, "presentation", _canonical_golden_gaps(self.presentation)
        )

    def serialize(self) -> str:
        """Return the canonical text used by snapshot comparisons."""
        return self.presentation


def golden(
    actual: Actual,
    *,
    mask: abc.Iterable[MaskSpec] = (),
    scrubbers: abc.Sequence[ScrubberSpec] = (),
    include_cursor: bool = True,
    colors: ColorMode = "tokens",
) -> Golden:
    """Capture styled cells with optional scrubbers, masks and cursor metadata.

    ``scrubbers`` replace matched text with a placeholder and move the text after
    it. ``mask`` draws ``·`` over each matched cell instead, so every column keeps
    its place. Both take a regular expression or a path object, and both match
    across the rows of one soft-wrapped line.
    """
    prepared = _prepared(actual, None, compile_rules(scrubbers))
    rules = compile_masks(mask)
    visible = range(prepared._source_at.row, prepared._source_at.row + prepared.rows)
    return _golden(
        prepared,
        masked_cells(prepared, rules, visible) if rules else None,
        include_cursor,
        colors,
    )


def _golden(
    f: Region,
    masked: abc.Mapping[int, abc.Container[int]] | None = None,
    include_cursor: bool = True,
    colors: ColorMode = "tokens",
    *,
    fill_spacers: bool = True,
    include_styles: bool = True,
    include_cursor_shape: bool = True,
    _recording_v1: _EarlierGolden | None = None,
) -> Golden:
    if colors not in ("tokens", "resolved"):
        msg = "unknown color representation"
        raise ValueError(msg)
    lines = [f"libvt-frame 2 {f.rows}x{f.cols}", "┌" + "─" * f.cols + "┐"]
    details = []
    maps = {}
    for y, row in enumerate(f.grid):
        display = _box_parts(row, (masked or {}).get(y, ()), fill_spacers=fill_spacers)
        empty = {}
        gaps = []
        gap = None
        for x, c in enumerate(row):
            if not c.written and gap is None:
                gap = x
            elif c.written and gap is not None:
                gaps.append((gap, x))
                gap = None
            if c.width == 0:
                empty[x] = c.role
            if c.width != 1:
                details.append(f"cell {y},{x} width={c.width} role={c.role}")
            if c.protected:
                details.append(f"protected {y},{x}")
        text = "".join(display)
        lines.append("│" + text + "│" + ("↪" if row.wrapped else ""))
        sizes = [len(part) for part in display]
        if not (text.isascii() and all(n == 1 for n in sizes)) and (
            golden_column_lengths(text, f.cols, empty) != sizes
        ):
            maps[y] = sizes
        if row.used or row.text_used:
            details.append(f"row {y} used={row.used} written={row.text_used}")
            if _recording_v1 in (None, "with-gaps"):
                details.extend(f"unwritten {y},{a}:{b}" for a, b in gaps)
        if not include_styles:
            continue
        for run in row.runs:
            s = run.style
            flags = [
                a.name
                for a in dataclasses.fields(s)
                if a.name not in ("fg", "bg", "underline", "underline_color")
                and getattr(s, a.name)
            ]
            attrs = (
                [f"fg={_color(s.fg)}", f"bg={_color(s.bg)}"]
                if s.fg is not None or s.bg is not None
                else []
            ) + flags
            if s.underline:
                attrs.append(f"underline={s.underline}")
            if s.underline_color:
                attrs.append("underline-color=" + _color(s.underline_color))
            if run.hyperlink:
                attrs.append(
                    "link="
                    + json.dumps(
                        [run.hyperlink.id, run.hyperlink.uri], ensure_ascii=True
                    )
                )
            if colors == "resolved":
                fg, bg = f.appearance.colors(row[run.start])
                attrs.extend((_color(fg), _color(bg)))
                if (
                    _recording_v1 in (None, "with-gaps", "before-gaps")
                    and s.underline
                    and s.underline_color is not None
                ):
                    underline = f.appearance.resolve_rgb(
                        s.underline_color, default_rgb=fg
                    )
                    attrs.append(f"underline-rgb={_color(underline)}")
            if attrs:
                details.append(f"style {y},{run.start}:{run.stop} " + " ".join(attrs))
        if (
            colors == "resolved"
            and _recording_v1 != "before-padding"
            and (used := row.used) < f.cols
        ):
            _, background = f.appearance.colors(row[used])
            details.append(f"style {y},{used}:{f.cols} bg={_color(background)}")
    lines.append("└" + "─" * f.cols + "┘")
    if include_cursor:
        c = f.cursor
        unknown = frozenset() if _recording_v1 else f._unknown_cursor_fields()
        if "cursor_position" in unknown:
            details.append("cursor unknown")
        elif c is None:
            details.append("cursor absent")
        else:
            shape = "unknown-shape" if "cursor_shape" in unknown else c.shape
            visible = (
                "unknown-visibility"
                if "cursor_visible" in unknown
                else "visible"
                if c.visible
                else "hidden"
            )
            suffix = f" {shape}" if include_cursor_shape else ""
            details.append(f"cursor {c.row},{c.col}{suffix} {visible}")
    if maps:
        details.append("columns: " + json.dumps(maps, separators=(",", ":")))
    return Golden("\n".join(lines + details))


def diff(before: Actual | Golden, after: Actual | Golden) -> str:
    """Compare two captured presentations using a unified text diff."""
    left = before if isinstance(before, Golden) else golden(before)
    right = after if isinstance(after, Golden) else golden(after)
    return "\n".join(
        difflib.unified_diff(
            left.serialize().replace("\r\n", "\n").split("\n"),
            right.serialize().replace("\r\n", "\n").split("\n"),
            fromfile="expected",
            tofile="observed",
            lineterm="",
        )
    )


_EXPLAIN_CELLS = 3
_EXPLAIN_FIELD = 60


def _field_text(value: object, other: object, width: int = _EXPLAIN_FIELD) -> str:
    """Keep the first difference in view when both values share a long prefix."""
    text = repr(value)
    if len(text) <= width:
        return text
    peer = repr(other)
    if text[:width] != peer[:width] or text == peer:
        return text[:width] + "…"
    index = next(
        (i for i, (a, b) in enumerate(zip(text, peer, strict=False)) if a != b),
        min(len(text), len(peer)),
    )
    start = index - width // 2
    end = start + width
    return "…" + text[start:end] + ("…" if end < len(text) else "")


def _glyph(cell: Cell, other: Cell) -> str:
    """Name a cell by its text, then any width, role, style or link not plain."""
    notes = []
    if cell.width != 1:
        notes.append(f"width={cell.width}")
    if cell.role != "normal":
        notes.append(f"role={cell.role}")
    if style := _short_repr._style(cell.style):
        notes.append(style)
    if cell.hyperlink is not None:
        peer = other.hyperlink
        notes.append(
            "link=" + _field_text(cell.hyperlink.uri, peer.uri if peer else None, 56)
        )
        if cell.hyperlink.id is not None:
            notes.append(
                "id=" + _field_text(cell.hyperlink.id, peer.id if peer else None, 32)
            )
    if not cell.written:
        notes.append("unwritten")
    if cell.protected:
        notes.append("protected")
    return _field_text(cell.text, other.text, 32) + (
        f" [{' '.join(notes)}]" if notes else ""
    )


def _where(cursor: Cursor | None) -> str:
    if cursor is None:
        return "none"
    text = f"({cursor.position.row}, {cursor.position.col}) {cursor.shape}"
    if not cursor.visible:
        text += " hidden"
    if cursor.blinking:
        text += " blinking"
    if cursor.pending_wrap:
        text += " pending-wrap"
    return text


def _first_differences(left: Region, right: Region) -> tuple[list[str], bool]:
    """Find the first differing cells and wrap flags, and whether more follow."""
    found: list[str] = []
    for y, (a, b) in enumerate(zip(left.grid, right.grid, strict=False)):
        if a == b:
            continue
        for x, (p, q) in enumerate(zip(a.cells, b.cells, strict=False)):
            if p != q:
                if len(found) == _EXPLAIN_CELLS:
                    return found, True
                found.append(
                    f"row {y}, col {x}: left {_glyph(p, q)}, right {_glyph(q, p)}"
                )
        if a.wrapped != b.wrapped:
            if len(found) == _EXPLAIN_CELLS:
                return found, True
            was = "soft-wrapped" if a.wrapped else "not wrapped"
            found.append(
                f"row {y}: left {was}, right "
                + ("soft-wrapped" if b.wrapped else "not wrapped")
            )
    return found, False


def _history_difference(left: tuple[Row, ...], right: tuple[Row, ...]) -> str:
    if len(left) != len(right):
        return f"history rows: left {len(left)}, right {len(right)}"
    for y, (a, b) in enumerate(zip(left, right, strict=True)):
        if a == b:
            continue
        for x, (p, q) in enumerate(zip(a, b, strict=False)):
            if p != q:
                return (
                    f"history row {y}, col {x}: "
                    f"left {_glyph(p, q)}, right {_glyph(q, p)}"
                )
        return f"history row {y}: left {a!r}, right {b!r}"
    return "history differs"


def _other_fields(left: Region, right: Region) -> list[str]:
    """Describe differing compared fields that the cells and cursor do not show."""
    both = isinstance(left, Frame) and isinstance(right, Frame)
    found = []
    for field in dataclasses.fields(Frame if both else Region):
        if not field.compare or field.name in {"grid", "cols", "cursor"}:
            continue
        a, b = getattr(left, field.name), getattr(right, field.name)
        if a == b:
            continue
        if field.name == "history":
            found.append(_history_difference(a, b))
        elif field.name == "appearance":
            found.append("appearance differs")
        else:
            found.append(
                f"{field.name}: left {_field_text(a, b)}, right {_field_text(b, a)}"
            )
    return found


def _explain_pair(
    names: str, left: str, right: str, found: abc.Sequence[str]
) -> list[str]:
    lines = [names + ": " + found[0] if found else names]
    lines.extend(f"  {line}" for line in found[1:])
    diff_lines = format_vt_diff_lines(left, right)
    if diff_lines:
        lines.append("  diff (- right, + left):")
        lines.extend("    " + line for line in diff_lines)
    return lines


def _explain_difference(left: object, right: object) -> list[str] | None:
    """Explain two unequal frames, regions or goldens, or give None for anything else.

    Lines come in the order a reader needs them, since pytest cuts a long
    explanation after a few lines: what differs, the first cells with their
    styles, then the boxed text difference.
    """
    if isinstance(left, Golden) and isinstance(right, Golden):
        one, two = left.serialize(), right.serialize()
        if one == two:
            return None
        if one + "\n" == two or two + "\n" == one:
            side = "left" if len(one) > len(two) else "right"
            return [f"Golden == Golden: extra trailing newline on the {side}"]
        n = sum(
            a != b
            for a, b in itertools.zip_longest(
                one.splitlines(keepends=True), two.splitlines(keepends=True)
            )
        )
        count = f"{n} line differs" if n == 1 else f"{n} lines differ"
        return _explain_pair("Golden == Golden", one, two, [count])
    if not (isinstance(left, Region) and isinstance(right, Region)):
        return None
    names = (
        f"{'Frame' if isinstance(left, Frame) else 'Region'} == "
        f"{'Frame' if isinstance(right, Frame) else 'Region'}"
    )
    found = []
    if left.size != right.size:
        found.append(
            f"size differs: left {left.rows}x{left.cols}, "
            f"right {right.rows}x{right.cols}"
        )
    elif (n := sum(a != b for a, b in zip(left.grid, right.grid, strict=True))) > 0:
        found.append(f"{n} of {left.rows} rows differ")
    if left.cursor != right.cursor:
        found.append(
            f"cursor differs: left {_where(left.cursor)}, right {_where(right.cursor)}"
        )
    cells, more = _first_differences(left, right)
    found.extend(cells)
    if more:
        found.append("and more differing cells")
    found.extend(_other_fields(left, right))
    if isinstance(left, Frame) != isinstance(right, Frame) and not found:
        found.append("the types differ")
    if not found:
        return None
    return _explain_pair(
        names, golden(left).serialize(), golden(right).serialize(), found
    )


def format_screen_box(
    actual: Actual,
    *,
    rows: int | None = None,
    cols: int | None = None,
    scrubbers: abc.Sequence[ScrubberSpec] = (),
) -> str:
    """Render published cells in a fixed-width box with physical wrap markers."""
    view = _prepared(actual, None, compile_rules(scrubbers))
    height = view.rows if rows is None else min(view.rows, max(0, rows))
    width_ = view.cols if cols is None else min(view.cols, max(0, cols))
    border = "─" * width_
    lines = ["┌" + border + "┐"]
    for row in view.grid[:height]:
        part = row[:width_]
        lines.append(
            "│" + "".join(_box_parts(part)) + "│" + ("↪" if row.wrapped else "")
        )
    return "\n".join([*lines, "└" + border + "┘"])


_MODE_LABELS = {
    _ANSI_INSERT: "IRM",
    _ANSI_NEWLINE: "LNM",
    DecMode.APPLICATION_CURSOR: "DECCKM",
    DecMode.COLUMN: "DECCOLM",
    DecMode.REVERSE_SCREEN: "DECSCNM",
    DecMode.ORIGIN: "DECOM",
    DecMode.X10_MOUSE: "MOUSE_X10",
    DecMode.ALLOW_80_132: "ALLOW_80_132",
    DecMode.REVERSE_WRAP: "REVERSE_WRAP",
    DecMode.APPLICATION_KEYPAD: "APPLICATION_KEYPAD",
    DecMode.BACKARROW: "BACKARROW_IS_BS",
    DecMode.LEFT_RIGHT_MARGINS: "DECLRMM",
    DecMode.SIXEL_DISPLAY: "DECSDM",
    DecMode.PRESERVE_ON_COLUMN_CHANGE: "DECNCSM",
    DecMode.MOUSE_BUTTON: "MOUSE_VT200",
    DecMode.BUTTON_MOTION: "MOUSE_BUTTON_EVENT",
    DecMode.ANY_MOTION: "MOUSE_ANY_EVENT",
    DecMode.FOCUS: "FOCUS_EVENT",
    DecMode.SGR_MOUSE: "MOUSE_SGR",
    DecMode.PIXEL_MOUSE: "MOUSE_SGR_PIXELS",
    DecMode.SAVE_CURSOR: "DECSC_1048",
    DecMode.BRACKETED_PASTE: "BRACKETED_PASTE",
    DecMode.COLOR_SCHEME_UPDATES: "COLOR_SCHEME_UPDATES",
    DecMode.RESIZE_UPDATES: "IN_BAND_RESIZE",
}
_UNDERLINES = (
    "",
    "underline",
    "underline=double",
    "underline=curly",
    "underline=dotted",
    "underline=dashed",
)


def _style_description(run: Run) -> str:
    pen = run.style
    parts = [
        name
        for enabled, name in (
            (pen.bold, "bold"),
            (pen.dim, "dim"),
            (pen.italic, "italic"),
            (pen.blink, "blink"),
            (pen.reverse, "reverse"),
            (pen.conceal, "hidden"),
            (pen.strike, "strike"),
            (pen.overline, "overline"),
        )
        if enabled
    ]
    if 0 < pen.underline < len(_UNDERLINES):
        parts.append(_UNDERLINES[pen.underline])
    for name, color in (("fg", pen.fg), ("bg", pen.bg), ("ul", pen.underline_color)):
        if color is not None:
            label = (
                f"idx({color.index})"
                if isinstance(color, Indexed)
                else _color(color).removeprefix("ansi:")
            )
            parts.append(f"{name}={label}")
    if run.hyperlink:
        parts.append("link=" + _printable(run.hyperlink.uri))
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class VtScreenView:
    """Options for presenting a publication or comparing it with another capture."""

    target: Actual
    diff: Actual | VtScreenView | None = None
    scrubbers: tuple[ScrubberSpec, ...] = dataclasses.field(default=(), compare=False)
    region: Rect | tuple[int, int, int, int] | None = None
    include_styles: bool | None = None
    include_cursor_shape: bool | None = None
    mask: tuple[MaskSpec, ...] = dataclasses.field(default=(), compare=False)
    _rules: tuple[_Rule, ...] = dataclasses.field(init=False, repr=False)
    _mask_rules: tuple[_Rule, ...] = dataclasses.field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Freeze the matchers so later draws refer to the same path spelling."""
        object.__setattr__(self, "_rules", compile_rules(self.scrubbers))
        object.__setattr__(self, "_mask_rules", compile_masks(self.mask))


def vt_screen(
    target: Actual,
    *,
    diff: Actual | VtScreenView | None = None,
    scrubbers: abc.Sequence[ScrubberSpec] = (),
    region: Rect | tuple[int, int, int, int] | None = None,
    include_styles: bool | None = None,
    include_cursor_shape: bool | None = None,
    mask: abc.Iterable[MaskSpec] = (),
) -> VtScreenView:
    """Select a ``Rect`` or half-open tuple region, masks, scrubbers and baseline."""
    return VtScreenView(
        target,
        diff,
        tuple(scrubbers),
        region,
        include_styles,
        include_cursor_shape,
        tuple(mask),
    )


def serialize_vt_snapshot(
    actual: Actual | VtScreenView,
    *,
    mask: abc.Iterable[MaskSpec] = (),
    scrubbers: abc.Sequence[ScrubberSpec] = (),
    include_cursor_shape: bool = True,
    include_styles: bool = True,
    colors: ColorMode = "tokens",
) -> str:
    """Serialize a publication, a prepared region or a cell-level transition."""
    return _serialize_view(
        actual,
        compile_rules(scrubbers),
        include_cursor_shape,
        include_styles,
        mask_rules=compile_masks(mask),
        colors=colors,
    )


def _render_golden(
    prepared: Region,
    visible: range,
    masks: tuple[_Rule, ...],
    *,
    colors: ColorMode,
    include_styles: bool,
    include_cursor_shape: bool,
) -> str:
    return _golden(
        prepared,
        masked_cells(prepared, masks, visible) if masks else None,
        colors=colors,
        include_styles=include_styles,
        include_cursor_shape=include_cursor_shape,
    ).serialize()


def _serialize_view(
    actual: Actual | VtScreenView,
    defaults: tuple[_Rule, ...],
    include_cursor_shape: bool = True,
    include_styles: bool = True,
    *,
    mask_rules: tuple[_Rule, ...] = (),
    colors: ColorMode = "tokens",
) -> str:
    view = actual if isinstance(actual, VtScreenView) else VtScreenView(actual)
    rules = defaults + view._rules
    masks = mask_rules + view._mask_rules
    styles = include_styles if view.include_styles is None else view.include_styles
    shape = (
        include_cursor_shape
        if view.include_cursor_shape is None
        else view.include_cursor_shape
    )
    prepared, visible = _prepare_view(view.target, view.region, rules)
    current = _render_golden(
        prepared,
        visible,
        masks,
        colors=colors,
        include_styles=styles,
        include_cursor_shape=shape,
    )
    if view.diff is None:
        return current
    base = view.diff if isinstance(view.diff, VtScreenView) else VtScreenView(view.diff)
    if base.diff is not None:
        msg = "a transition baseline must be a single frame"
        raise ValueError(msg)
    base_prepared, base_visible = _prepare_view(
        base.target,
        base.region if base.region is not None else view.region,
        rules + base._rules,
        context=" for diff",
    )
    previous = _render_golden(
        base_prepared,
        base_visible,
        masks + base._mask_rules,
        colors=colors,
        include_styles=styles if base.include_styles is None else base.include_styles,
        include_cursor_shape=shape
        if base.include_cursor_shape is None
        else base.include_cursor_shape,
    )
    return (
        "\n".join(format_vt_diff_lines(current, previous))
        if current != previous
        else "(unchanged)"
    )


def _prepare_view(
    target: Actual,
    bounds: Rect | tuple[int, int, int, int] | None,
    rules: tuple[_Rule, ...],
    *,
    context: str = "",
) -> tuple[Region, range]:
    try:
        source = _one(target)
    except AttributeError as exc:
        msg = "Expected Terminal, Frame or a frame source" + context
        raise TypeError(msg) from exc
    if not isinstance(source, Region):
        msg = "Expected Terminal, Frame or a frame source" + context
        raise TypeError(msg)
    model = source._width_model
    clustered = (
        DecMode.GRAPHEME_CLUSTERING in source.modes
        if isinstance(source, Frame)
        else model.grapheme_clustering
    )
    visible_rows = range(source._source_at.row, source._source_at.row + source.rows)
    if isinstance(bounds, Rect):
        if bounds.rows < 0 or bounds.cols < 0:
            msg = "region rectangle extents must be nonnegative"
            raise ValueError(msg)
        top = max(0, bounds.row)
        left = max(0, bounds.col)
        bottom = max(top, bounds.row + bounds.rows)
        right = max(left, bounds.col + bounds.cols)
        source = source[top:bottom, left:right]
    elif bounds is not None:
        top, bottom, left, right = bounds
        source = source[top:bottom, left:right]
    return prepare(source, rules, model, clustered, visible_rows), visible_rows


def _prepared(
    target: Actual,
    bounds: Rect | tuple[int, int, int, int] | None,
    rules: tuple[_Rule, ...],
    *,
    context: str = "",
) -> Region:
    return _prepare_view(target, bounds, rules, context=context)[0]


def _serialize_legacy_box(
    view: Region, include_cursor_shape: bool, include_styles: bool
) -> str:
    header = f"size={view.cols}x{view.rows}"
    if isinstance(view, Frame):
        labels = [label for mode, label in _MODE_LABELS.items() if mode in view.modes]
        missing = view.fidelity.unavailable
        if "wrap_flag" in missing:
            labels.insert(0, "?DECAWM")
        elif DecMode.AUTOWRAP not in view.modes:
            labels.insert(0, "!DECAWM")
        cur = view.cursor
        if cur is None:
            header += " cursor=unknown"
        else:
            shape = (
                f",shape={cur.shape.upper()}"
                if include_cursor_shape
                and "cursor_shape" not in view.fidelity.unavailable
                else ""
            )
            row, col = cur.position
            visible = "unknown" if "cursor_visible" in missing else str(cur.visible)
            header += f" cursor=({row},{col},vis={visible}{shape})"
        alt = (
            "unknown"
            if "alternate_on" in missing
            else str(view.buffer_kind == "alternate")
        )
        modes = "unknown" if "modes" in missing else f"[{','.join(labels)}]"
        header += f" alt={alt} modes={modes}"
    else:
        header += " region=True"
    border = "─" * view.cols
    lines = [header, "┌" + border + "┐"]
    styles: list[str] = []
    maps: dict[int, list[int]] = {}
    for y, row in enumerate(view.grid):
        parts = _box_parts(row)
        text = "".join(parts)
        mark = "W" if isinstance(view, Frame) and row.wrapped else ""
        lines.append("│" + text + "│" + mark)
        sizes = [len(part) for part in parts]
        if (
            not (text.isascii() and all(n == 1 for n in sizes))
            and column_lengths(text, view.cols) != sizes
        ):
            maps[y] = sizes
        if include_styles:
            if len(row) > 1 and row[-1].role == "spacer":
                spacer = dataclasses.replace(
                    row[-1], style=row[-2].style, hyperlink=row[-2].hyperlink
                )
                row = dataclasses.replace(row, cells=(*row.cells[:-1], spacer))
            for run in row.runs:
                label = _style_description(run)
                if label:
                    styles.append(f"  r{y}[{run.start}..{run.stop}]: {label}")
    lines.append("└" + border + "┘")
    if styles:
        lines.extend(("styles:", *styles))
    if maps:
        lines.append("columns: " + json.dumps(maps, separators=(",", ":")))
    return "\n".join(lines)
