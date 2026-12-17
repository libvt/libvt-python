"""Describe a tmux window and paint its addressed pane publications."""

from __future__ import annotations

import dataclasses
import json
import re
import typing as t
from collections import abc
from dataclasses import dataclass, field

from ..config import Limits
from ..frame import (
    BLANK,
    Cell,
    Cursor,
    Fidelity,
    Frame,
    FrameSource,
    Position,
    Rect,
    Row,
    Size,
)
from ..style import RGB, AnsiColor, Color, Indexed, Style
from ..unicode import graphemes, width
from ._tmux_profile import parse_version

type BorderLines = t.Literal[
    "single", "double", "heavy", "simple", "spaces", "none", "number"
]
type BorderStatus = t.Literal["off", "top", "bottom"]
type _Pane = tuple[str, Rect]


def _is_lines(value: str) -> t.TypeGuard[BorderLines]:
    return value in t.get_args(BorderLines.__value__)


def _is_status(value: str) -> t.TypeGuard[BorderStatus]:
    return value in t.get_args(BorderStatus.__value__)


@dataclass(frozen=True, slots=True)
class PaneBorder:
    """Native style declarations and expanded status text for an addressed pane."""

    inactive_style: str = ""
    active_style: str = ""
    text: str | None = None


@dataclass(frozen=True, slots=True)
class Layout:
    """Window geometry, addressed panes, focus and decoration options."""

    size: Size
    panes: tuple[_Pane, ...]
    active: str | None = None
    window_id: str | None = field(default=None, kw_only=True)
    descriptor: str | None = field(default=None, kw_only=True)
    zoomed: bool = field(default=False, kw_only=True)
    border_lines: BorderLines = field(default="single", kw_only=True)
    border_status: BorderStatus = field(default="off", kw_only=True)
    floating: tuple[str, ...] = field(default=(), kw_only=True)
    indexes: tuple[tuple[str, int], ...] = field(default=(), kw_only=True)

    borders: tuple[tuple[str, PaneBorder], ...] = field(default=(), kw_only=True)
    _theme: tuple[tuple[str, Color], ...] = field(default=(), kw_only=True, repr=False)

    def __post_init__(self) -> None:
        """Reject ambiguous IDs, invalid geometry and unknown border choices."""
        _check_size(*self.size)
        ids = {name for name, _ in self.panes}
        if len(ids) != len(self.panes) or any(
            name not in ids for name in self.floating
        ):
            msg = "ambiguous tmux pane IDs"
            raise ValueError(msg)
        for _, rect in self.panes:
            _check_size(rect.rows, rect.cols)
        if not _is_lines(self.border_lines):
            msg = "invalid tmux border lines"
            raise ValueError(msg)
        if not _is_status(self.border_status):
            msg = "invalid tmux border status"
            raise ValueError(msg)


def _check_size(rows: int, cols: int) -> None:
    if rows < 1 or cols < 1 or rows * cols > Limits().max_cells:
        msg = "invalid tmux window geometry"
        raise ValueError(msg)


_RECT = re.compile(r"([0-9]+)x([0-9]+),([0-9]+),([0-9]+)")
_ID = re.compile(r",([0-9]+)")


def _legacy_tree(raw: str) -> tuple[Rect, tuple[_Pane, ...]]:
    raw = re.sub(r"^[a-fA-F0-9]{4},(?=[0-9]+x)", "", raw)
    panes: list[_Pane] = []

    def read(pos: int) -> tuple[Rect, int]:
        match = _RECT.match(raw, pos)
        if not match:
            msg = "invalid tmux layout rectangle"
            raise ValueError(msg)
        width, height, x, y = map(int, match.groups())
        _check_size(height, width)
        rect = Rect(y, x, height, width)
        pos = match.end()
        leaf = _ID.match(raw, pos)
        if leaf:
            panes.append(("%" + leaf[1], rect))
            return rect, leaf.end()
        if raw[pos : pos + 1] not in ("{", "["):
            msg = "missing pane ID or child layout"
            raise ValueError(msg)
        closing = "}" if raw[pos] == "{" else "]"
        while True:
            _, pos = read(pos + 1)
            token = raw[pos : pos + 1]
            if token == closing:
                return rect, pos + 1
            if token != ",":
                msg = "invalid tmux layout separator"
                raise ValueError(msg)

    root, end = read(0)
    if end != len(raw):
        msg = "trailing tmux layout data"
        raise ValueError(msg)
    return root, tuple(panes)


def _json_tree(
    raw: str,
) -> tuple[
    Rect, tuple[_Pane, ...], tuple[str, ...], tuple[tuple[str, int], ...], str | None
]:
    document = json.loads(raw)
    if not isinstance(document, dict) or document.get("V") != 2:
        msg = "expected a V2 tmux layout"
        raise ValueError(msg)
    leaves: list[tuple[int | None, int, str, Rect]] = []
    active = None

    def read(entry: object) -> Rect:
        nonlocal active
        if not isinstance(entry, dict) or "t" not in entry:
            msg = "invalid tmux layout node"
            raise ValueError(msg)
        coords: list[int] = []
        for key in ("y", "x", "h", "w"):
            value = entry.get(key)
            if type(value) is not int:
                msg = f"invalid tmux rectangle field {key!r}"
                raise ValueError(msg)
            coords.append(value)
        rect = Rect(*coords)
        _check_size(rect.rows, rect.cols)
        if entry.get("t") == "p":
            index = entry.get("i", len(leaves))
            layer = entry.get("z")
            if type(index) is not int or (layer is not None and type(layer) is not int):
                msg = "invalid tmux pane index or stacking order"
                raise ValueError(msg)
            name = entry.get("I", f"%{index}")
            if not isinstance(name, str) or not re.fullmatch(r"%[0-9]+", name):
                msg = "invalid tmux pane ID"
                raise ValueError(msg)
            leaves.append((layer, index, name, rect))
            if entry.get("a"):
                active = name
        else:
            children = entry.get("c")
            if (
                entry.get("t") not in ("h", "v")
                or not isinstance(children, list)
                or not children
            ):
                msg = "expected a tmux split with child panes"
                raise ValueError(msg)
            for child in children:
                read(child)
        return rect

    root = read(document.get("L"))
    ordered = sorted(
        leaves,
        key=lambda item: (item[0] is not None, item[1] if item[0] is None else item[0]),
    )
    return (
        root,
        tuple((name, rect) for _, _, name, rect in ordered),
        tuple(name for layer, _, name, _ in ordered if layer is not None),
        tuple((name, i) for _, i, name, _ in ordered),
        active,
    )


def parse_layout(
    text: str,
    *,
    active: str | None = None,
    window_id: str | None = None,
    zoomed: bool = False,
    border_lines: BorderLines = "single",
    border_status: BorderStatus = "off",
) -> Layout:
    """Decode legacy and V2 layout strings, preserving pane IDs and floating order."""
    raw = text.strip()
    floating: tuple[str, ...] = ()
    indexes: tuple[tuple[str, int], ...] = ()
    try:
        if raw.startswith("{"):
            root, panes, floating, indexes, selected = _json_tree(raw)
            if active is None:
                active = selected
        else:
            root, panes = _legacy_tree(raw)
    except RecursionError as exc:
        msg = "tmux layout nesting exceeds the parser limit"
        raise ValueError(msg) from exc
    size = Size(root.rows + (border_status != "off"), root.cols)
    return Layout(
        size,
        panes,
        active,
        window_id=window_id,
        descriptor=raw,
        zoomed=zoomed,
        border_lines=border_lines,
        border_status=border_status,
        floating=floating,
        indexes=indexes,
    )


_UP, _RIGHT, _DOWN, _LEFT = 1, 2, 4, 8
_GLYPHS = {
    "single": " │─└││┌├─┘─┴┐┤┬┼",
    "heavy": " ┃━┗┃┃┏┣━┛━┻┓┫┳╋",
    "double": " ║═╚║║╔╠═╝═╩╗╣╦╬",
    "simple": " |-+||++-+-+++++",
}
_INACTIVE = Style(fg=AnsiColor.WHITE)
_ACTIVE = Style(fg=AnsiColor.GREEN)
_OUTSIDE = Cell(style=Style(fg=AnsiColor.WHITE, bg=AnsiColor.BLACK), written=True)


def _border_color(text: str, fallback: Color, theme: dict[str, Color]) -> Color:
    if text in ("default", "terminal"):
        return None
    if re.fullmatch(r"#[0-9a-f]{6}", text):
        r, g, b = bytes.fromhex(text[1:])
        return RGB(r, g, b)
    if indexed := re.fullmatch(r"colou?r(\d{1,3})", text):
        n = int(indexed[1])
        if n <= 255:
            return AnsiColor(n) if n < 16 else Indexed(n)
    if text in theme:
        return theme[text]
    if text.startswith("theme"):
        text = text[5:].replace("lightgrey", "white")
    return AnsiColor.__members__.get(
        text.replace("bright", "bright_").upper(), fallback
    )


def _border_style(
    base: Style, pen: Style, tokens: list[str], theme: dict[str, Color]
) -> Style:
    flags = {
        "bright": "bold",
        "bold": "bold",
        "dim": "dim",
        "italics": "italic",
        "blink": "blink",
        "reverse": "reverse",
        "hidden": "conceal",
        "strikethrough": "strike",
        "overline": "overline",
    }
    underlines = {
        "underscore": 1,
        "double-underscore": 2,
        "curly-underscore": 3,
        "dotted-underscore": 4,
        "dashed-underscore": 5,
    }
    original = pen
    for item in tokens:
        token = item.strip().lower()
        if token == "default":
            pen = base
        elif token == "none":
            pen = Style(fg=pen.fg, bg=pen.bg)
        elif token.startswith(("fg=", "bg=", "us=")):
            name, color = token.split("=", 1)
            attr = "underline_color" if name == "us" else name
            pen = dataclasses.replace(
                pen, **{attr: _border_color(color, getattr(pen, attr), theme)}
            )
        elif token in underlines or token == "nounderscore":
            pen = dataclasses.replace(pen, underline=underlines.get(token, 0))
        elif (flag := token.removeprefix("no")) in flags:
            pen = dataclasses.replace(pen, **{flags[flag]: token == flag})
        elif token and not token.startswith(
            ("align=", "range=", "norange", "fill=", "list=")
        ):
            return original
    return pen


def _label_cells(
    text: str, base: Style, background: list[Cell], theme: dict[str, Color]
) -> tuple[Cell, ...]:
    available = len(background)
    if not available:
        return ()
    sections: dict[str, list[Cell]] = {
        "left": [],
        "centre": [],
        "right": [],
        "absolute-centre": [],
    }
    section = "left"
    style = base
    for part in re.split(r"(#\[[^\]]*\]|##)", text):
        if part.startswith("#[") and part.endswith("]"):
            tokens = part[2:-1].split(",")
            for token in tokens:
                name = (
                    token.strip()
                    .lower()
                    .removeprefix("align=")
                    .replace("center", "centre")
                )
                if token.strip().startswith("align=") and name in sections:
                    section = name
            style = _border_style(base, style, tokens, theme)
            continue
        for glyph in graphemes("#" if part == "##" else part):
            if any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in glyph):
                continue
            wide = width(glyph)
            if wide < 1:
                continue
            sections[section].append(Cell(glyph, width=wide, style=style, written=True))
            if wide == 2:
                sections[section].append(
                    Cell("", width=0, role="continuation", style=style, written=True)
                )

    slots = background.copy()

    def paint(cells: list[Cell], offset: int, start: int, stop: int) -> None:
        for x in range(max(start, offset), min(stop, offset + len(cells))):
            cell = cells[x - offset]
            if x + cell.width <= stop:
                slots[x] = cell

    left, right = sections["left"], sections["right"]
    start = min(available, len(left))
    stop = max(start, available - len(right))
    paint(left, 0, 0, start)
    paint(right, available - len(right), stop, available)
    for centre, first, end in (
        (sections["centre"], start, stop),
        (sections["absolute-centre"], 0, available),
    ):
        middle = first + (end - first) // 2
        paint(centre, middle - len(centre) // 2, first, end)
    # tmux composes physical slots, then emits glyphs. An absolute label may
    # cover one slot of a wide glyph that was already placed.
    output: list[Cell] = []
    for cell in slots:
        if cell.role == "continuation":
            continue
        if len(output) + cell.width > available:
            break
        output.append(cell)
        if cell.width == 2:
            output.append(
                dataclasses.replace(cell, text="", width=0, role="continuation")
            )
    output.extend([BLANK] * (available - len(output)))
    return tuple(output)


@dataclass(slots=True)
class _Edge:
    mask: int = 0
    neighbors: dict[int, str] = field(default_factory=dict)


def _perimeter(
    size: Size,
    rect: Rect,
    name: str,
    status: BorderStatus,
    edges: dict[Position, _Edge],
) -> None:
    top, left = rect.row - 1, rect.col - 1
    bottom, right = rect.row + rect.rows, rect.col + rect.cols

    def mark(y: int, x: int, direction: int, mask: int) -> None:
        edge = edges.setdefault(Position(y, x), _Edge())
        edge.mask |= mask
        edge.neighbors.setdefault(direction, name)

    for y, direction in ((top, _DOWN), (bottom, _UP)):
        if not 0 <= y < size.rows:
            continue
        if (direction == _UP and status == "top") or (
            direction == _DOWN and status == "bottom"
        ):
            continue
        for x in range(max(0, left), min(size.cols, right + 1)):
            mark(
                y,
                x,
                direction,
                (_LEFT if x > left else 0) | (_RIGHT if x < right else 0),
            )
    for x, direction in ((left, _RIGHT), (right, _LEFT)):
        if 0 <= x < size.cols:
            for y in range(max(0, top), min(size.rows, bottom + 1)):
                mark(
                    y,
                    x,
                    direction,
                    (_UP if y > top else 0) | (_DOWN if y < bottom else 0),
                )


def _cursor(rect: Rect, cursor: Cursor, size: Size, version: tuple[int, int]) -> Cursor:
    row, col = cursor.position
    x = rect.col + (
        rect.cols if cursor.pending_wrap else min(rect.cols - 1, max(0, col))
    )
    y = rect.row + min(rect.rows - 1, max(0, row))
    visible = (
        cursor.visible
        and 0 <= row < rect.rows
        and 0 <= y < size.rows
        and 0 <= x < size.cols + (version < (3, 7))
    )
    return dataclasses.replace(
        cursor,
        position=Position(min(size.rows - 1, max(0, y)), min(size.cols - 1, max(0, x))),
        visible=visible,
        pending_wrap=False,
    )


def compose(
    layout: Layout,
    panes: abc.Mapping[str, FrameSource | Frame],
    *,
    tmux_version: str | tuple[int, int] = "3.8a",
) -> Frame:
    """Paint one published frame per source into window-local display coordinates."""
    version = parse_version(tmux_version)
    rows, cols = layout.size
    names = [name for name, _ in layout.panes]
    index = {name: i for i, name in enumerate(names)} | dict(layout.indexes)
    active = layout.active or next(iter(names), None)
    visible = layout.panes
    if layout.zoomed:
        dy = int(layout.border_status == "top" and rows > 1)
        height = rows - int(layout.border_status != "off" and rows > 1)
        visible = tuple(
            (name, Rect(dy, 0, height, cols)) for name in names if name == active
        )
    snapshots: dict[int, Frame] = {}
    sampled: dict[str, Frame] = {}
    for name, _ in visible:
        if name in panes:
            source = panes[name]
            key = id(source)
            if key not in snapshots:
                snapshots[key] = source.frame
            sampled[name] = snapshots[key]
    borders = dict(layout.borders)
    theme = dict(layout._theme)
    pens: dict[str, Style] = {}
    for name in names:
        base = _ACTIVE if name == active else _INACTIVE
        border = borders.get(name, PaneBorder())
        spec = border.active_style if name == active else border.inactive_style
        if spec:
            base = Style()
        pens[name] = _border_style(base, base, spec.split(","), theme)
    data = [[_OUTSIDE] * cols for _ in range(rows)]
    wraps = [False] * rows
    floating = set(layout.floating) if not layout.zoomed else set()
    tiled = tuple((name, r) for name, r in visible if name not in floating)
    floaters = tuple((name, r) for name, r in reversed(visible) if name in floating)
    missing = {name for name, _ in visible if name not in sampled}

    def draw(group: tuple[_Pane, ...]) -> None:
        edges: dict[Position, _Edge] = {}
        for name, rect in group:
            frame = sampled.get(name)
            left, right = max(0, rect.col), min(cols, rect.col + rect.cols)
            if left < right:
                for y in range(max(0, rect.row), min(rows, rect.row + rect.rows)):
                    row = y - rect.row
                    data[y][left:right] = [BLANK] * (right - left)
                    wraps[y] = False
                    if frame is None or row >= frame.rows:
                        continue
                    cells = frame[row, left - rect.col : right - rect.col]
                    wraps[y] = (
                        cells.wrapped
                        and rect.col == 0
                        and rect.cols == cols == frame.cols
                        and name not in floating
                    )
                    data[y][left : left + len(cells)] = (
                        cells.cells if wraps[y] else cells._unwrapped_cells()
                    )
            if name not in floating or layout.border_lines != "none":
                _perimeter(layout.size, rect, name, layout.border_status, edges)

        for (y, x), edge in edges.items():
            neighbors = edge.neighbors
            if len(tiled) == 2 and _LEFT in neighbors and _RIGHT in neighbors:
                owner = neighbors[_LEFT if y <= rows // 2 else _RIGHT]
            elif len(tiled) == 2 and _UP in neighbors and _DOWN in neighbors:
                owner = neighbors[_UP if x <= cols // 2 else _DOWN]
            else:
                owner = (
                    active
                    if active in neighbors.values()
                    else next(iter(neighbors.values()))
                )
            pen = pens.get(owner or "", _INACTIVE)
            if layout.border_lines == "number":
                glyph_owner = (
                    next(iter(neighbors.values())) if version == (3, 7) else owner
                )
                glyph = str(index.get(glyph_owner or "", 0) % 10)
            else:
                table = _GLYPHS.get(layout.border_lines)
                glyph = table[edge.mask] if table else " "
            data[y][x] = Cell(glyph, style=pen, written=True)
            wraps[y] = False
        if layout.border_status != "off":
            for name, rect in group:
                y = (
                    rect.row - 1
                    if layout.border_status == "top"
                    else rect.row + rect.rows
                )
                if rect.cols < 4 or not 0 <= y < rows:
                    continue
                available = rect.cols - (4 if version < (3, 6) else 2)
                text = borders[name].text if name in borders else None
                if text is None:
                    title = sampled[name].title if name in sampled else ""
                    prefix = "#[reverse]" if name == active else ""
                    escaped = title.replace("#", "##")
                    text = f'{prefix}{index[name]}#[default] "{escaped}"'
                first = rect.col + 2
                background = [
                    data[y][x] if 0 <= x < cols else BLANK
                    for x in range(first, first + available)
                ]
                for offset, cell in enumerate(
                    _label_cells(text, pens[name], background, theme)
                ):
                    x = first + offset
                    if Position(y, x) in edges:
                        data[y][x] = cell

    draw(tiled)
    for pane in floaters:
        draw((pane,))
    if floaters:
        for cells in data:
            for x, cell in enumerate(cells):
                if (
                    cell.width == 2
                    and (x + 1 == cols or cells[x + 1].role != "continuation")
                ) or (
                    cell.role == "continuation" and (x == 0 or cells[x - 1].width != 2)
                ):
                    cells[x] = Cell(
                        style=cell.style,
                        protected=cell.protected,
                        hyperlink=cell.hyperlink,
                    )

    unavailable = {"independent pane captures", "parser prefix", "modes"}
    if missing:
        unavailable.add("missing_panes")
    focused = sampled.get(active or "")
    cursor = (
        Cursor(Position(0, 0), visible=False) if focused is None else focused.cursor
    )
    if focused is None or cursor is None:
        unavailable.add("active_pane_cursor")
    elif active is not None:
        cursor = _cursor(dict(visible)[active], cursor, layout.size, version)
    return Frame(
        tuple(
            Row(tuple(cells), wrapped, i + 1)
            for i, (cells, wrapped) in enumerate(zip(data, wraps, strict=True))
        ),
        cols,
        cursor,
        buffer_kind="composite",
        title=focused.title if focused else "",
        cwd=focused.cwd if focused else None,
        fidelity=Fidelity(
            not missing and all(f.fidelity.exact_cells for f in sampled.values()),
            not missing and all(f.fidelity.exact_wraps for f in sampled.values()),
            False,
            frozenset(unavailable),
        ),
    )


__all__ = [
    "BorderLines",
    "BorderStatus",
    "Layout",
    "PaneBorder",
    "compose",
    "parse_layout",
]
