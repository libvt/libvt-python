"""Visual assertions, portable frame goldens and cell-level differences."""

from __future__ import annotations

import dataclasses
import difflib
import json
import pathlib
import re
import textwrap
import types
import unicodedata
from collections import abc
from dataclasses import dataclass
from itertools import zip_longest

from . import _scripted, recorder as _recorder
from ._presentation import ScrubberSpec, _Rule, compile_rules, prepare
from ._visual_diff import column_lengths, format_vt_diff_lines, golden_column_lengths
from .errors import ScreenMismatch
from .frame import Frame, FrameSource, Region, Row, Run, _display_glyph
from .style import AnsiColor, Color, Indexed
from .unicode import graphemes, width

__all__ = [
    "Actual",
    "CursorExpectation",
    "Golden",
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
    "path_mask",
    "serialize_vt_snapshot",
    "vt_screen",
]

format_flight_recorder = _recorder.format_flight_recorder
ScriptedTransport = _scripted.ScriptedTransport

type Actual = Region | FrameSource
type CursorExpectation = tuple[int, int] | types.EllipsisType | None


def _one(actual: Actual) -> Region:
    return actual if isinstance(actual, Region) else actual.frame


def _printable(s: str) -> str:
    return "".join(
        f"\\u{ord(c):04x}"
        if ord(c) < 32
        or 127 <= ord(c) < 160
        or unicodedata.bidirectional(c)
        in {"LRE", "RLE", "LRO", "RLO", "PDF", "FSI", "LRI", "RLI", "PDI"}
        else c
        for c in s
    )


def _box_parts(
    row: Row, masks: tuple[re.Pattern[str], ...] = (), *, fill_spacers: bool = True
) -> list[str]:
    """Format each physical column, including padding before a wrapped wide glyph."""
    ranges = [
        (m.start(), m.end()) for rule in masks for m in rule.finditer(row.display_text)
    ]
    parts = []
    offset = 0
    cells = row.cells
    for col, cell in enumerate(cells):
        raw = _display_glyph(cells, col) if fill_spacers else cell.text
        if raw and any(a < offset + len(raw) and offset < b for a, b in ranges):
            parts.append("·" * (cell.width or 1))
        else:
            parts.append(_printable(raw))
        offset += len(raw)
    return parts


def path_mask(value: str | pathlib.PurePath) -> re.Pattern[str]:
    """Match a literal path in native or slash-normalized terminal output."""
    s = str(value)
    if not s:
        msg = "empty path"
        raise ValueError(msg)
    if isinstance(value, pathlib.PureWindowsPath) or re.match(
        r"^(?:[A-Za-z]:[\\/]|\\\\)", s
    ):
        return re.compile(
            r"[\\/]".join(map(re.escape, re.split(r"[\\/]", s))), re.IGNORECASE
        )
    return re.compile(re.escape(s))


def _assertion_point(actual: Actual) -> tuple[Region, dict[int, int | None]]:
    if not isinstance(actual, Region):
        point = getattr(actual, "_assertion_point", None)
        if callable(point):
            return point()
    return _one(actual), {}


def _check_cursor(
    actual: Region, expected: CursorExpectation, ends: dict[int, int | None]
) -> None:
    if expected is ...:
        return
    current = (
        actual.cursor.position if actual.cursor and actual.cursor.visible else None
    )
    if current != expected:
        position = tuple(current) if current is not None else None
        msg = f"Cursor differs: expected {expected!r}, actual {position!r}"
        raise ScreenMismatch(msg, actual=actual, _journal_ends=ends)


def _text_mismatch(row: Row, y: int, wanted: str, clustered: bool) -> str:
    expected = graphemes(wanted, clustered=clustered)
    stop = row.text_used
    if stop and row[stop - 1].role == "spacer":
        stop -= 1
    leads = (
        (col, c.text)
        for col, c in enumerate(row.cells[:stop])
        if c.text and c.role != "spacer"
    )
    for need, found in zip_longest(expected, leads):
        col, got = found if found is not None else (stop, None)
        if need != got:
            left = repr(need) if need is not None else "padding"
            right = (
                repr(got)
                if got is not None
                else ("outside the viewport" if col == len(row) else "padding")
            )
            return (
                f"First difference at row {y}, column {col}: "
                f"expected {left}, actual {right}"
            )
    return f"Row {y} has different writing or wrap information"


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
            if "\n" in expected
            else expected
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
                2027 in f.modes
                if isinstance(f, Frame)
                else f._width_model.grapheme_clustering
            )
            detail = _text_mismatch(row, y, want, clustered)
            msg = f"Screen text differs\n\n{detail}\n{format_screen_box(f)}"
            raise ScreenMismatch(msg, actual=f, _journal_ends=ends)
    _check_cursor(f, cursor, ends)


def assert_box(
    actual: Actual, expected: str, *, cursor: CursorExpectation = ...
) -> None:
    """Compare a boxed display-column expectation with literal interior cells."""
    f, ends = _assertion_point(actual)
    diagram = textwrap.dedent(expected).removeprefix("\n").removesuffix("\n")
    lines = diagram.split("\n")
    top = re.fullmatch(r"┌(─+)┐", lines[0])
    if len(lines) < 3 or not top or lines[-1] != "└" + top[1] + "┘":
        msg = "expected a rectangular box with matching borders and at least one row"
        raise ValueError(msg)
    cols = len(top[1])
    clustered = (
        2027 in f.modes if isinstance(f, Frame) else f._width_model.grapheme_clustering
    )
    rows: list[tuple[str, bool]] = []
    for i, line in enumerate(lines[1:-1]):
        match = re.fullmatch(r"│(.*)│([W↪↩])?", line)
        if not match:
            msg = f"box row {i} requires left and right borders"
            raise ValueError(msg)
        body = match[1]
        # Equal cell content can have stored widths from an earlier Unicode mode.
        if i >= f.rows or cols != f.cols or body != f[i].display_text:
            physical = 0
            for glyph in graphemes(body, clustered=clustered):
                cell = f[i, physical] if i < f.rows and physical < f.cols else None
                physical += (
                    cell.width
                    if cell and cell.text == glyph
                    else width(glyph, f._width_model)
                )
            if physical != cols:
                msg = f"box row {i} occupies {physical} columns, border spans {cols}"
                raise ValueError(msg)
        rows.append((body, bool(match[2])))
    if len(rows) != f.rows or cols != f.cols:
        msg = (
            f"expected {len(rows)} rows by {cols} columns, "
            f"observed {f.rows} by {f.cols}"
        )
        raise ScreenMismatch(msg, actual=f, _journal_ends=ends)
    for i, (body, wrapped) in enumerate(rows):
        row = f[i]
        if row.display_text != body:
            col = 0
            for a, b in zip(graphemes(body), graphemes(row.display_text), strict=False):
                if a != b:
                    break
                col += (
                    row.cells[col].width if col < f.cols else width(a, f._width_model)
                )
            msg = (
                f"cell ({i}, {col}) expected {body!r}, "
                f"observed {row.display_text!r}\n{golden(f).serialize()}"
            )
            raise ScreenMismatch(msg, actual=f, _journal_ends=ends)
        if row.wrapped != wrapped:
            msg = f"row {i} wrap expected {wrapped}, observed {row.wrapped}"
            raise ScreenMismatch(msg, actual=f, _journal_ends=ends)
    _check_cursor(f, cursor, ends)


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

    def serialize(self) -> str:
        """Return the canonical text used by snapshot comparisons."""
        return self.presentation


def golden(
    actual: Actual,
    *,
    mask: abc.Iterable[re.Pattern[str]] = (),
    include_cursor: bool = True,
    colors: str = "tokens",
) -> Golden:
    """Capture styled cells with optional display masks and cursor metadata."""
    return _golden(_one(actual), tuple(mask), include_cursor, colors)


def _golden(
    f: Region,
    masks: tuple[re.Pattern[str], ...],
    include_cursor: bool,
    colors: str,
    *,
    fill_spacers: bool = True,
    legacy: bool = False,
) -> Golden:
    if colors not in ("tokens", "resolved"):
        msg = "unknown color representation"
        raise ValueError(msg)
    version = 1 if legacy else 2
    lines = [f"libvt-frame {version} {f.rows}x{f.cols}", "┌" + "─" * f.cols + "┐"]
    details = []
    maps = {}
    for y, row in enumerate(f.grid):
        display = _box_parts(row, masks, fill_spacers=fill_spacers)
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
            if not legacy:
                details.extend(f"unwritten {y},{a}:{b}" for a, b in gaps)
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
                attrs.extend(_color(c) for c in f.appearance.colors(row[run.start]))
            if attrs:
                details.append(f"style {y},{run.start}:{run.stop} " + " ".join(attrs))
    lines.append("└" + "─" * f.cols + "┘")
    if include_cursor:
        c = f.cursor
        details.append(
            "cursor absent"
            if c is None
            else f"cursor {c.position.row},{c.position.col} {c.shape} "
            + ("visible" if c.visible else "hidden")
        )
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


def format_screen_box(
    actual: Actual, *, rows: int | None = None, cols: int | None = None
) -> str:
    """Render published cells in a fixed-width box with physical wrap markers."""
    view = _one(actual)
    height = view.rows if rows is None else min(view.rows, max(0, rows))
    width_ = view.cols if cols is None else min(view.cols, max(0, cols))
    border = "─" * width_
    lines = ["┌" + border + "┐"]
    for row in view.grid[:height]:
        part = row[:width_]
        lines.append(
            "│" + "".join(_box_parts(part)) + "│" + ("W" if row.wrapped else "")
        )
    return "\n".join([*lines, "└" + border + "┘"])


_MODE_LABELS = {
    10004: "IRM",
    10020: "LNM",
    1: "DECCKM",
    3: "DECCOLM",
    5: "DECSCNM",
    6: "DECOM",
    9: "MOUSE_X10",
    40: "ALLOW_80_132",
    45: "REVERSE_WRAP",
    66: "APPLICATION_KEYPAD",
    67: "BACKARROW_IS_BS",
    69: "DECLRMM",
    80: "DECSDM",
    95: "DECNCSM",
    1000: "MOUSE_VT200",
    1002: "MOUSE_BUTTON_EVENT",
    1003: "MOUSE_ANY_EVENT",
    1004: "FOCUS_EVENT",
    1006: "MOUSE_SGR",
    1016: "MOUSE_SGR_PIXELS",
    1048: "DECSC_1048",
    2004: "BRACKETED_PASTE",
    2031: "COLOR_SCHEME_UPDATES",
    2048: "IN_BAND_RESIZE",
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
    region: tuple[int, int, int, int] | None = None
    include_styles: bool | None = None
    include_cursor_shape: bool | None = None
    _rules: tuple[_Rule, ...] = dataclasses.field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Freeze the matchers so later draws refer to the same path spelling."""
        object.__setattr__(self, "_rules", compile_rules(self.scrubbers))


def vt_screen(
    target: Actual,
    *,
    diff: Actual | VtScreenView | None = None,
    scrubbers: abc.Sequence[ScrubberSpec] = (),
    region: tuple[int, int, int, int] | None = None,
    include_styles: bool | None = None,
    include_cursor_shape: bool | None = None,
) -> VtScreenView:
    """Select a half-open row/column rectangle, ordered substitutions and baseline."""
    return VtScreenView(
        target, diff, tuple(scrubbers), region, include_styles, include_cursor_shape
    )


def serialize_vt_snapshot(
    actual: Actual | VtScreenView,
    *,
    scrubbers: abc.Sequence[ScrubberSpec] = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    """Serialize a publication, a prepared region or a cell-level transition."""
    return _serialize_view(
        actual, compile_rules(scrubbers), include_cursor_shape, include_styles
    )


def _serialize_view(
    actual: Actual | VtScreenView,
    defaults: tuple[_Rule, ...],
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    view = actual if isinstance(actual, VtScreenView) else VtScreenView(actual)
    rules = defaults + view._rules
    styles = include_styles if view.include_styles is None else view.include_styles
    shape = (
        include_cursor_shape
        if view.include_cursor_shape is None
        else view.include_cursor_shape
    )
    current = _serialize(_prepared(view.target, view.region, rules), shape, styles)
    if view.diff is None:
        return current
    base = view.diff if isinstance(view.diff, VtScreenView) else VtScreenView(view.diff)
    if base.diff is not None:
        msg = "a transition baseline must be a single frame"
        raise ValueError(msg)
    previous = _serialize(
        _prepared(
            base.target,
            base.region if base.region is not None else view.region,
            rules + base._rules,
            context=" for diff",
        ),
        shape if base.include_cursor_shape is None else base.include_cursor_shape,
        styles if base.include_styles is None else base.include_styles,
    )
    return (
        "\n".join(format_vt_diff_lines(current, previous))
        if current != previous
        else "(unchanged)"
    )


def _prepared(
    target: Actual,
    bounds: tuple[int, int, int, int] | None,
    rules: tuple[_Rule, ...],
    *,
    context: str = "",
) -> Region:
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
        2027 in source.modes if isinstance(source, Frame) else model.grapheme_clustering
    )
    visible_rows = range(source._source_at.row, source._source_at.row + source.rows)
    if bounds is not None:
        top, bottom, left, right = bounds
        source = source[top:bottom, left:right]
    return prepare(source, rules, model, clustered, visible_rows)


def _serialize(view: Region, include_cursor_shape: bool, include_styles: bool) -> str:
    header = f"size={view.cols}x{view.rows}"
    if isinstance(view, Frame):
        labels = [label for mode, label in _MODE_LABELS.items() if mode in view.modes]
        missing = view.fidelity.unavailable
        if "wrap_flag" in missing:
            labels.insert(0, "?DECAWM")
        elif 7 not in view.modes:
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
