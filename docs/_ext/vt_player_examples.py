"""Tested catalog of 12 interactive ``libvt`` walkthrough examples.

Covers every workflow in ``README.md`` plus common terminal-emulation and
``pyte`` migration patterns. Each example executes live against :mod:`libvt`
to capture real screen cells, cursor coordinates, styles, modes, return
values, and :func:`libvt.codec.explain` traces.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass

import libvt
from libvt._ucd import WidthRole
from libvt.codec import explain
from libvt.contrib import subprocess as sp, tmux
from libvt.format import OutputFormat
from libvt.input import KeyEvent, PasteEvent
from libvt.modes import Mode
from libvt.snapshot import Snapshot
from libvt.style import AnsiColor, Color, RgbColor, Style, UnderlineStyle
from libvt.testing import assert_screen_box, serialize_vt_snapshot, vt_screen
from libvt.views import RegionView

_ANSI_16_CSS: tuple[str, ...] = (
    "#1e2430",
    "#f87171",
    "#4ade80",
    "#facc15",
    "#60a5fa",
    "#c084fc",
    "#22d3ee",
    "#e2e8f0",
    "#64748b",
    "#fca5a5",
    "#86efac",
    "#fde047",
    "#93c5fd",
    "#d8b4fe",
    "#67e8f9",
    "#f8fafc",
)
_CUBE_STEPS: tuple[int, ...] = (0, 95, 135, 175, 215, 255)
_DEFAULT_FG = "#e6edf3"
_DEFAULT_BG = "#11161f"

_ICONS: dict[str, str] = {
    "terminal": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="3" width="14" height="12" rx="2"/>'
        '<path d="m5.5 7 2.5 2-2.5 2M9.5 11h3"/></svg>'
    ),
    "snapshot": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="3" y="4" width="10" height="10" rx="1.5"/>'
        '<path d="M6 2.5h8a1.5 1.5 0 0 1 1.5 1.5v8"/></svg>'
    ),
    "subprocess": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="3" width="14" height="12" rx="2"/>'
        '<path d="M7.5 6.5 12 9l-4.5 2.5z"/></svg>'
    ),
    "box": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2.5" y="3.5" width="13" height="11" rx="1.5"/>'
        '<path d="m6 9.5 2 2 4-4.5"/></svg>'
    ),
    "diff": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M5 4v5M2.5 6.5h5M10.5 11.5h5M3.5 14h4M10.5 6.5h5"/></svg>'
    ),
    "explain": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M6.5 5 3 9l3.5 4M11.5 5 15 9l-3.5 4M10 4l-2 10"/></svg>'
    ),
    "tmux": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="3" width="14" height="12" rx="1.8"/>'
        '<path d="M9 3v12M2 12.5h14"/></svg>'
    ),
    "layers": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="m9 3 6 3.2L9 9.5 3 6.2z"/>'
        '<path d="m3 9.5 6 3.3 6-3.3M3 12.5 9 15.5l6-3"/></svg>'
    ),
    "search": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="8" cy="8" r="4.5"/>'
        '<path d="m11.5 11.5 3.5 3.5"/></svg>'
    ),
    "delta": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M3 12h4l2-7 3 9 2-4h1"/></svg>'
    ),
    "keyboard": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="4.5" width="14" height="9" rx="1.5"/>'
        '<path d="M5 8h1M8 8h2M12 8h1M5.5 11h7"/></svg>'
    ),
    "events": (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">'
        '<path d="M10 2.5 4.5 10H9l-1 5.5L13.5 8H9z"/></svg>'
    ),
}


@dataclass(frozen=True, slots=True)
class RenderedCell:
    """Single terminal cell serialized from a live ``libvt`` screen."""

    text: str
    style_css: str
    classes: tuple[str, ...]
    span: int = 1
    hyperlink: str | None = None


@dataclass(frozen=True, slots=True)
class TerminalFrame:
    """Captured terminal grid, cursor, and mode state for one player step."""

    step: int
    rows: int
    cols: int
    cursor_row: int
    cursor_col: int
    cursor_visible: bool
    sync_active: bool
    inspect_cells: tuple[tuple[int, int], ...]
    grid: tuple[tuple[RenderedCell, ...], ...]
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DemoStep:
    """One interactive step of a ``libvt`` walkthrough example."""

    index: int
    lines: tuple[int, int]
    call: str
    return_type: str
    short_tip: str
    caption: str
    result_json: str
    vt_trace: tuple[tuple[str, str, str], ...]
    frame: TerminalFrame


@dataclass(frozen=True, slots=True)
class DemoExample:
    """Complete verified recording for one selectable player example."""

    id: str
    title: str
    category: str
    summary: str
    keywords: str
    icon: str
    source: str
    rows: int
    cols: int
    steps: tuple[DemoStep, ...]


def _line_range(source: str, snippet: str) -> tuple[int, int]:
    """Return 1-based ``(start, end)`` line numbers for *snippet* in *source*."""
    idx = source.find(snippet)
    if idx < 0:
        msg = f"snippet not found in demo source: {snippet!r}"
        raise ValueError(msg)
    start = source.count("\n", 0, idx) + 1
    end = start + snippet.count("\n")
    return (start, end)


def _color_to_css(color: Color) -> str | None:
    """Resolve a ``libvt`` color to a CSS hex/rgb string."""
    if color is None:
        return None
    if isinstance(color, RgbColor):
        return f"rgb({color.r}, {color.g}, {color.b})"
    idx = int(color) if isinstance(color, AnsiColor) else color.index
    if idx < 16:
        return _ANSI_16_CSS[idx]
    if idx < 232:
        n = idx - 16
        r = _CUBE_STEPS[n // 36]
        g = _CUBE_STEPS[(n // 6) % 6]
        b = _CUBE_STEPS[n % 6]
        return f"rgb({r}, {g}, {b})"
    gray = 8 + (idx - 232) * 10
    return f"rgb({gray}, {gray}, {gray})"


def _cell_style_css(style: Style) -> tuple[str, tuple[str, ...]]:
    """Convert a ``libvt`` ``Style`` into inline CSS and semantic classes."""
    decls: list[str] = []
    classes: list[str] = []
    fg = _color_to_css(style.fg)
    bg = _color_to_css(style.bg)
    if style.reverse:
        fg, bg = (bg or _DEFAULT_BG), (fg or _DEFAULT_FG)
    if fg is not None:
        decls.append(f"color:{fg}")
    if bg is not None:
        decls.append(f"background:{bg}")
    if style.bold:
        classes.append("is-bold")
    if style.dim:
        classes.append("is-dim")
    if style.italic:
        classes.append("is-italic")
    if style.strikethrough:
        classes.append("is-strike")
    if style.underline != UnderlineStyle.NONE:
        classes.append(f"is-ul-{style.underline.name.lower()}")
        ul_color = _color_to_css(style.underline_color)
        if ul_color is not None:
            decls.append(f"text-decoration-color:{ul_color}")
    return ";".join(decls), tuple(classes)


def _capture_frame(
    target: libvt.Terminal | Snapshot | RegionView | None,
    *,
    step: int,
    rows: int,
    cols: int,
    inspect_cells: tuple[tuple[int, int], ...] = (),
) -> TerminalFrame:
    """Capture the real cell grid, cursor, and sync mode from *target*."""
    if target is None:
        empty_row = tuple(
            RenderedCell(text=" ", style_css="", classes=()) for _ in range(cols)
        )
        return TerminalFrame(
            step=step,
            rows=rows,
            cols=cols,
            cursor_row=0,
            cursor_col=0,
            cursor_visible=False,
            sync_active=False,
            inspect_cells=(),
            grid=tuple(empty_row for _ in range(rows)),
            lines=("",) * rows,
        )

    if isinstance(target, RegionView):
        cursor_row, cursor_col, cursor_visible, sync_active = (0, 0, False, False)
    else:
        cur = target.cursor
        cursor_row, cursor_col, cursor_visible = cur.row, cur.col, cur.visible
        sync_active = (
            Mode.SYNCHRONIZED_OUTPUT in target.modes
            if isinstance(target, Snapshot)
            else target.modes.is_set(Mode.SYNCHRONIZED_OUTPUT)
        )
    grid: list[tuple[RenderedCell, ...]] = []
    for r in range(target.rows):
        row_cells: list[RenderedCell] = []
        for c in range(target.cols):
            cell = target[r, c]
            if cell.width_role == WidthRole.SPACER_TAIL:
                continue
            style_css, classes = _cell_style_css(cell.style)
            span = 2 if cell.width == 2 else 1
            if span == 2:
                classes = (*classes, "is-wide")
            hyperlink_uri: str | None = None
            if cell.hyperlink is not None and cell.hyperlink.uri.startswith(
                ("http://", "https://")
            ):
                hyperlink_uri = cell.hyperlink.uri
            row_cells.append(
                RenderedCell(
                    text=cell.text or " ",
                    style_css=style_css,
                    classes=classes,
                    span=span,
                    hyperlink=hyperlink_uri,
                )
            )
        grid.append(tuple(row_cells))

    return TerminalFrame(
        step=step,
        rows=target.rows,
        cols=target.cols,
        cursor_row=cursor_row,
        cursor_col=cursor_col,
        cursor_visible=cursor_visible,
        sync_active=sync_active,
        inspect_cells=inspect_cells,
        grid=tuple(grid),
        lines=target.lines,
    )


def _trace_bytes(data: bytes) -> tuple[tuple[str, str, str], ...]:
    """Disassemble *data* with ``libvt.codec.explain`` for step inspection."""
    return tuple((tok.kind, tok.mnemonic, tok.summary) for tok in explain(data))


def _build_walkthrough() -> DemoExample:
    """Build the core terminal walkthrough example."""
    rows, cols = 6, 34
    source = """\
import libvt
from libvt.modes import Mode

term = libvt.Terminal(rows=6, cols=34)

term.feed(
    b"\\x1b[1;38;2;96;165;250mlibvt\\x1b[0m"
    b" \\x1b[2mv0.0.1a7\\x1b[0m\\r\\n"
    b"\\x1b[32m\\xe2\\x9c\\x93\\x1b[0m parser   "
    b"\\x1b[4:3;58:2::245:158:11mready\\x1b[0m\\r\\n"
    b"  build    \\x1b[33mrunning 40%\\x1b[0m"
)

term.feed(
    b"\\r\\x1b[2K\\x1b[32m\\xe2\\x9c\\x93\\x1b[0m "
    b"build    \\x1b[1;32mdone 100%\\x1b[0m"
)

term.feed(b"\\x1b[6n")
reply = term.drain_replies()

cell = term[1, 11]

term.feed(
    b"\\x1b[?2026h\\r\\n"
    b"\\x1b[7m STATUS \\x1b[0m 2/2 checks passed"
)
staged = term.committed.lines

term.feed(b"\\x1b[?2026l")
committed = term.committed.lines

snap = term.snapshot()"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No Terminal created yet",
            caption="No Terminal instance has been constructed yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(source, "term = libvt.Terminal(rows=6, cols=34)"),
            call="libvt.Terminal(rows=6, cols=34)",
            return_type="Terminal",
            short_tip="Allocate 6x34 screen buffer",
            caption="Creates an empty 6x34 terminal screen with cursor at (0, 0).",
            result_json=json.dumps(
                {
                    "rows": term.rows,
                    "cols": term.cols,
                    "cursor": [term.cursor.row, term.cursor.col],
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    feed_1 = (
        b"\x1b[1;38;2;96;165;250mlibvt\x1b[0m"
        b" \x1b[2mv0.0.1a7\x1b[0m\r\n"
        b"\x1b[32m\xe2\x9c\x93\x1b[0m parser   "
        b"\x1b[4:3;58:2::245:158:11mready\x1b[0m\r\n"
        b"  build    \x1b[33mrunning 40%\x1b[0m"
    )
    term.feed(feed_1)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                'term.feed(\n    b"\\x1b[1;38;2;96;165;250mlibvt\\x1b[0m"'
                '\n    b" \\x1b[2mv0.0.1a7\\x1b[0m\\r\\n"'
                '\n    b"\\x1b[32m\\xe2\\x9c\\x93\\x1b[0m parser   "'
                '\n    b"\\x1b[4:3;58:2::245:158:11mready\\x1b[0m\\r\\n"'
                '\n    b"  build    \\x1b[33mrunning 40%\\x1b[0m"\n)',
            ),
            call="term.feed(...)",
            return_type="None",
            short_tip="Render SGR truecolor and curly underline",
            caption=(
                "Parses truecolor, dim, ANSI green/yellow, and curly RGB underline."
            ),
            result_json=json.dumps(
                {
                    "cursor": [term.cursor.row, term.cursor.col],
                    "lines": list(term.lines[:3]),
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_1),
            frame=_capture_frame(term, step=2, rows=rows, cols=cols),
        )
    )

    feed_2 = b"\r\x1b[2K\x1b[32m\xe2\x9c\x93\x1b[0m build    \x1b[1;32mdone 100%\x1b[0m"
    term.feed(feed_2)
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                'term.feed(\n    b"\\r\\x1b[2K\\x1b[32m\\xe2\\x9c\\x93\\x1b[0m "'
                '\n    b"build    \\x1b[1;32mdone 100%\\x1b[0m"\n)',
            ),
            call="term.feed(...)",
            return_type="None",
            short_tip="CR + EL erases and rewrites row 2",
            caption="Carriage return + EL (CSI 2K) clears row 2 in place.",
            result_json=json.dumps(
                {
                    "cursor": [term.cursor.row, term.cursor.col],
                    "row_2": term.lines[2],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_2),
            frame=_capture_frame(term, step=3, rows=rows, cols=cols),
        )
    )

    feed_3 = b"\x1b[6n"
    term.feed(feed_3)
    reply = term.drain_replies()
    steps.append(
        DemoStep(
            index=4,
            lines=_line_range(
                source,
                'term.feed(b"\\x1b[6n")\nreply = term.drain_replies()',
            ),
            call="term.drain_replies()",
            return_type="bytes",
            short_tip="Read DSR cursor report reply",
            caption=(
                "CSI 6n queues a DSR cursor report; drain_replies() reads the bytes."
            ),
            result_json=json.dumps(
                {
                    "reply": repr(reply),
                    "cursor_1_based": [term.cursor.row + 1, term.cursor.col + 1],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_3),
            frame=_capture_frame(term, step=4, rows=rows, cols=cols),
        )
    )

    cell = term[1, 11]
    steps.append(
        DemoStep(
            index=5,
            lines=_line_range(source, "cell = term[1, 11]"),
            call="term[1, 11]",
            return_type="Cell",
            short_tip="Inspect cell text and curly underline",
            caption="Zero-based cell indexing exposes text, width, and SGR styles.",
            result_json=json.dumps(
                {
                    "text": cell.text,
                    "width": cell.width,
                    "underline": cell.style.underline.name,
                    "underline_color": repr(cell.style.underline_color),
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(
                term, step=5, rows=rows, cols=cols, inspect_cells=((1, 11),)
            ),
        )
    )

    feed_4 = b"\x1b[?2026h\r\n\x1b[7m STATUS \x1b[0m 2/2 checks passed"
    term.feed(feed_4)
    staged = term.committed.lines
    steps.append(
        DemoStep(
            index=6,
            lines=_line_range(
                source,
                'term.feed(\n    b"\\x1b[?2026h\\r\\n"\n'
                '    b"\\x1b[7m STATUS \\x1b[0m 2/2 checks passed"\n)\n'
                "staged = term.committed.lines",
            ),
            call="term.committed.lines",
            return_type="tuple[str, ...]",
            short_tip="Stage draw inside DEC ?2026",
            caption=(
                "While ?2026 is active, live draws stage without updating committed."
            ),
            result_json=json.dumps(
                {
                    "sync_mode": term.modes.is_set(Mode.SYNCHRONIZED_OUTPUT),
                    "live_row_3": term.lines[3],
                    "committed_row_3": staged[3],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_4),
            frame=_capture_frame(term, step=6, rows=rows, cols=cols),
        )
    )

    feed_5 = b"\x1b[?2026l"
    term.feed(feed_5)
    committed = term.committed.lines
    steps.append(
        DemoStep(
            index=7,
            lines=_line_range(
                source, 'term.feed(b"\\x1b[?2026l")\ncommitted = term.committed.lines'
            ),
            call="term.committed.lines",
            return_type="tuple[str, ...]",
            short_tip="Exit ?2026 and commit frame",
            caption="Resetting ?2026 commits the staged frame atomically.",
            result_json=json.dumps(
                {
                    "sync_mode": term.modes.is_set(Mode.SYNCHRONIZED_OUTPUT),
                    "committed_row_3": committed[3],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_5),
            frame=_capture_frame(term, step=7, rows=rows, cols=cols),
        )
    )

    snap = term.snapshot()
    steps.append(
        DemoStep(
            index=8,
            lines=_line_range(source, "snap = term.snapshot()"),
            call="term.snapshot()",
            return_type="Snapshot",
            short_tip="Capture immutable screen Snapshot",
            caption=(
                "Captures an immutable Snapshot of rows, styles, modes, and cursor."
            ),
            result_json=json.dumps(
                {
                    "rows": snap.rows,
                    "cols": snap.cols,
                    "cursor": [snap.cursor.row, snap.cursor.col],
                    "lines": list(snap.lines[:4]),
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(term, step=8, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="walkthrough",
        title="Terminal walkthrough",
        category="Core",
        summary="Truecolor, curly underlines, DSR replies, ?2026 sync, and Snapshot.",
        keywords="walkthrough terminal sgr truecolor underline dsr 2026 snapshot core",
        icon=_ICONS["terminal"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_snapshots() -> DemoExample:
    """Build the README byte-feeding and snapshot inspection example."""
    rows, cols = 2, 20
    source = """\
import libvt
from libvt.style import AnsiColor

term = libvt.Terminal(rows=2, cols=20)
term.feed(b"booting\\r\\nLoading 10%")
term.feed(
    b"\\r\\x1b[2K\\x1b[1;32mLoading 20%\\x1b[0m\\r\\ndone"
)

snap = term.committed
assert snap.lines == ("Loading 20%", "done")
assert (snap.cursor.row, snap.cursor.col) == (1, 4)
assert snap[0, 0].style.bold
assert snap[0, 0].style.fg == AnsiColor.GREEN
assert snap[0].runs[0].text == "Loading 20%" """.rstrip()

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="Empty state",
            caption="No Terminal created yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(source, "term = libvt.Terminal(rows=2, cols=20)"),
            call="libvt.Terminal(rows=2, cols=20)",
            return_type="Terminal",
            short_tip="Construct 2x20 terminal",
            caption="Constructs a 2-row, 20-column terminal buffer.",
            result_json=json.dumps({"rows": 2, "cols": 20}, indent=2),
            vt_trace=(),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    b1 = b"booting\r\nLoading 10%"
    term.feed(b1)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(source, 'term.feed(b"booting\\r\\nLoading 10%")'),
            call="term.feed(...)",
            return_type="None",
            short_tip="Feed initial two lines",
            caption="Writes 'booting' on row 0 and 'Loading 10%' on row 1.",
            result_json=json.dumps({"lines": list(term.lines)}, indent=2),
            vt_trace=_trace_bytes(b1),
            frame=_capture_frame(term, step=2, rows=rows, cols=cols),
        )
    )

    b2 = b"\r\x1b[2K\x1b[1;32mLoading 20%\x1b[0m\r\ndone"
    term.feed(b2)
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                'term.feed(\n    b"\\r\\x1b[2K\\x1b[1;32mLoading 20%\\x1b[0m'
                '\\r\\ndone"\n)',
            ),
            call="term.feed(...)",
            return_type="None",
            short_tip="Overwrite row 1 and print done",
            caption="CR + EL erases 'Loading 10%' and prints bold green 'Loading 20%'.",
            result_json=json.dumps(
                {
                    "lines": list(term.lines),
                    "cursor": [term.cursor.row, term.cursor.col],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(b2),
            frame=_capture_frame(term, step=3, rows=rows, cols=cols),
        )
    )

    snap = term.committed
    steps.append(
        DemoStep(
            index=4,
            lines=_line_range(
                source,
                'snap = term.committed\nassert snap.lines == ("Loading 20%", "done")\n'
                "assert (snap.cursor.row, snap.cursor.col) == (1, 4)\n"
                "assert snap[0, 0].style.bold\n"
                "assert snap[0, 0].style.fg == AnsiColor.GREEN\n"
                'assert snap[0].runs[0].text == "Loading 20%"',
            ),
            call="term.committed",
            return_type="Snapshot",
            short_tip="Inspect Snapshot lines, style, and runs",
            caption="Reads immutable lines, cursor, cell style, and RowRun spans.",
            result_json=json.dumps(
                {
                    "lines": list(snap.lines),
                    "cursor": [snap.cursor.row, snap.cursor.col],
                    "cell_0_0_fg": repr(snap[0, 0].style.fg),
                    "run_0": snap[0].runs[0].text,
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(snap, step=4, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="snapshots",
        title="Feed bytes & snapshots",
        category="README",
        summary="Immutable Snapshot lines, cursor, bold green cell styles, and runs.",
        keywords="readme quickstart feed committed snapshot runs style ansicolor",
        icon=_ICONS["snapshot"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_subprocess_pty() -> DemoExample:
    """Build the live PTY/ConPTY subprocess driver example."""
    rows, cols = 4, 34
    source = """\
import sys
from libvt.contrib import subprocess as sp

cmd = [
    sys.executable,
    "-u",
    "-c",
    "print('Quay'); print('Taken: ' + input())",
]
try:
    with sp.open_terminal(
        cmd, vt=sp.VT(rows=4, cols=34)
    ) as child:
        snap1 = child.wait_for("Quay", timeout=8)
        child.send_line("key")
        snap2 = child.wait_for(
            lambda s: "Taken: key" in s.lines,
            timeout=8,
        )
        rc = child.wait(timeout=8)
except NotImplementedError:
    pass"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No child process started",
            caption="No PTY/ConPTY child process has launched yet.",
            result_json=json.dumps({"child": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    cmd = [
        sys.executable,
        "-u",
        "-c",
        "print('Quay'); print('Taken: ' + input())",
    ]
    with sp.open_terminal(cmd, vt=sp.VT(rows=rows, cols=cols)) as child:
        snap1 = child.wait_for("Quay", timeout=8)
        steps.append(
            DemoStep(
                index=1,
                lines=_line_range(
                    source,
                    "    with sp.open_terminal(\n"
                    "        cmd, vt=sp.VT(rows=4, cols=34)\n"
                    "    ) as child:\n"
                    '        snap1 = child.wait_for("Quay", timeout=8)',
                ),
                call='child.wait_for("Quay")',
                return_type="Snapshot",
                short_tip="Launch child PTY and wait for prompt",
                caption="Spawns Python in a real PTY and waits for 'Quay'.",
                result_json=json.dumps(
                    {
                        "lines": list(snap1.lines[:2]),
                        "cursor": [snap1.cursor.row, snap1.cursor.col],
                    },
                    indent=2,
                ),
                vt_trace=(),
                frame=_capture_frame(snap1, step=1, rows=rows, cols=cols),
            )
        )

        child.send_line("key")
        snap2 = child.wait_for(lambda s: "Taken: key" in s.lines, timeout=8)
        steps.append(
            DemoStep(
                index=2,
                lines=_line_range(
                    source,
                    '        child.send_line("key")\n'
                    "        snap2 = child.wait_for(\n"
                    '            lambda s: "Taken: key" in s.lines,\n'
                    "            timeout=8,\n"
                    "        )",
                ),
                call="child.wait_for(predicate)",
                return_type="Snapshot",
                short_tip="Submit input line and wait for echo",
                caption="Submits 'key' atomically via send_line() and awaits output.",
                result_json=json.dumps(
                    {
                        "lines": list(snap2.lines[:3]),
                        "cursor": [snap2.cursor.row, snap2.cursor.col],
                    },
                    indent=2,
                ),
                vt_trace=(),
                frame=_capture_frame(snap2, step=2, rows=rows, cols=cols),
            )
        )

        rc = child.wait(timeout=8)
        steps.append(
            DemoStep(
                index=3,
                lines=_line_range(source, "        rc = child.wait(timeout=8)"),
                call="child.wait()",
                return_type="int",
                short_tip="Reap child exit code",
                caption="Child process exited cleanly with exit status 0.",
                result_json=json.dumps({"returncode": rc}, indent=2),
                vt_trace=(),
                frame=_capture_frame(snap2, step=3, rows=rows, cols=cols),
            )
        )

    return DemoExample(
        id="subprocess-pty",
        title="Drive a PTY subprocess",
        category="Subprocess",
        summary="Launch a live Python PTY child, wait_for() text, and send_line().",
        keywords=(
            "readme subprocess pty conpty open_terminal wait_for send_line interactive"
        ),
        icon=_ICONS["subprocess"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_assert_screen_box() -> DemoExample:
    """Build the inline CJK wide-glyph box assertion example."""
    rows, cols = 2, 8
    source = '''\
import libvt
from libvt.testing import assert_screen_box

term = libvt.Terminal(rows=2, cols=8)
term.feed_str("日本ok\\r\\ndone")

assert_screen_box(
    term,
    """
    ┌────────┐
    │日本ok  │
    │done    │
    └────────┘
    """,
    cursor=(1, 4),
)'''

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No Terminal created",
            caption="No Terminal buffer allocated yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(source, "term = libvt.Terminal(rows=2, cols=8)"),
            call="libvt.Terminal(rows=2, cols=8)",
            return_type="Terminal",
            short_tip="Allocate 2x8 viewport",
            caption="Creates a compact 2x8 terminal grid.",
            result_json=json.dumps({"rows": 2, "cols": 8}, indent=2),
            vt_trace=(),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    term.feed_str("日本ok\r\ndone")
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(source, 'term.feed_str("日本ok\\r\\ndone")'),
            call='term.feed_str("日本ok\\r\\ndone")',
            return_type="None",
            short_tip="Place double-width CJK glyphs",
            caption=(
                "'日' and '本' occupy 2 display columns each under Unicode 17 width."
            ),
            result_json=json.dumps(
                {
                    "row_0_widths": [
                        [term[0, 0].text, term[0, 0].width],
                        [term[0, 2].text, term[0, 2].width],
                        [term[0, 4].text, term[0, 4].width],
                    ]
                },
                indent=2,
            ),
            vt_trace=_trace_bytes("日本ok\r\ndone".encode()),
            frame=_capture_frame(term, step=2, rows=rows, cols=cols),
        )
    )

    box = "\n    ┌────────┐\n    │日本ok  │\n    │done    │\n    └────────┘\n"
    assert_screen_box(term, box, cursor=(1, 4))
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                'assert_screen_box(\n    term,\n    """\n    ┌────────┐\n'
                '    │日本ok  │\n    │done    │\n    └────────┘\n    """,\n'
                "    cursor=(1, 4),\n)",
            ),
            call="assert_screen_box(term, box)",
            return_type="None",
            short_tip="Verify boxed text and cursor",
            caption="Asserts column-aligned wide-glyph output and cursor (1, 4).",
            result_json=json.dumps(
                {"passed": True, "cursor": [term.cursor.row, term.cursor.col]},
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(term, step=3, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="assert-screen-box",
        title="Inline box assertions (CJK)",
        category="Testing",
        summary="Assert wide CJK column alignment and cursor position inline.",
        keywords="readme testing assert_screen_box unicode wide cjk double width",
        icon=_ICONS["box"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_testing_diffs() -> DemoExample:
    """Build the visual diff and row-scrubber testing example."""
    rows, cols = 2, 30
    source = """\
import libvt
from libvt.testing import (
    serialize_vt_snapshot,
    vt_screen,
)

term = libvt.Terminal(rows=2, cols=30)
term.feed_str("[ ] build  /tmp/run-42\\r\\nwaiting")
before = term.committed

term.feed_str("\\x1b[H[x] build\\r\\n\\x1b[1;32mdone\\x1b[0m   ")
view = vt_screen(
    term,
    diff=before,
    scrubbers=[(r"/tmp/run-\\d+", "<TMP>")],
)
diff = serialize_vt_snapshot(view)
assert "<TMP>" in diff"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No Terminal created",
            caption="No Terminal created yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    term.feed_str("[ ] build  /tmp/run-42\r\nwaiting")
    before = term.committed
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "term = libvt.Terminal(rows=2, cols=30)\n"
                'term.feed_str("[ ] build  /tmp/run-42\\r\\nwaiting")\n'
                "before = term.committed",
            ),
            call="term.committed",
            return_type="Snapshot",
            short_tip="Capture baseline before redraw",
            caption="Captures the pre-update Snapshot for transition diffing.",
            result_json=json.dumps({"before_lines": list(before.lines)}, indent=2),
            vt_trace=_trace_bytes(b"[ ] build  /tmp/run-42\r\nwaiting"),
            frame=_capture_frame(before, step=1, rows=rows, cols=cols),
        )
    )

    redraw = "\x1b[H[x] build\r\n\x1b[1;32mdone\x1b[0m   "
    term.feed_str(redraw)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                'term.feed_str("\\x1b[H[x] build\\r\\n\\x1b[1;32mdone\\x1b[0m   ")',
            ),
            call="term.feed_str(...)",
            return_type="None",
            short_tip="Home cursor and draw completion",
            caption="Homing cursor marks '[x]' and updates row 1 to bold green 'done'.",
            result_json=json.dumps({"after_lines": list(term.lines)}, indent=2),
            vt_trace=_trace_bytes(redraw.encode()),
            frame=_capture_frame(term, step=2, rows=rows, cols=cols),
        )
    )

    view = vt_screen(
        term,
        diff=before,
        scrubbers=[(r"/tmp/run-\d+", "<TMP>")],
    )
    diff = serialize_vt_snapshot(view)
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                "view = vt_screen(\n    term,\n    diff=before,\n"
                '    scrubbers=[(r"/tmp/run-\\d+", "<TMP>")],\n)\n'
                "diff = serialize_vt_snapshot(view)",
            ),
            call="serialize_vt_snapshot(view)",
            return_type="str",
            short_tip="Render scrubbed diff + styles",
            caption=(
                "Produces deterministic diff boxes with ephemeral run IDs scrubbed."
            ),
            result_json=json.dumps({"diff_lines": diff.splitlines()[:6]}, indent=2),
            vt_trace=(),
            frame=_capture_frame(term, step=3, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="testing-diffs",
        title="Visual diffs & scrubbers",
        category="Testing",
        summary="Boxed transition diffs with style deltas and regex/Path scrubbers.",
        keywords="readme pytest syrupy vt_screen serialize_vt_snapshot diff scrubbers",
        icon=_ICONS["diff"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_render_strip_explain() -> DemoExample:
    """Build the ``render()``, ``strip()``, and ``explain()`` example."""
    rows, cols = 1, 20
    source = """\
import libvt
from libvt.codec import explain

raw = b"Loading 10%\\r\\x1b[2K\\x1b[32mDone\\x1b[0m"

rendered = libvt.render(raw, rows=1, cols=20)
stripped = libvt.strip(raw)
tokens = [s.mnemonic for s in explain(raw)]

assert rendered == "Done"
assert stripped == "Loading 10%Done" """.rstrip()

    raw = b"Loading 10%\r\x1b[2K\x1b[32mDone\x1b[0m"
    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No bytes processed yet",
            caption="Raw byte stream awaiting render(), strip(), or explain().",
            result_json=json.dumps({"raw": repr(raw)}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    t1 = libvt.Terminal(rows=rows, cols=cols)
    t1.feed(b"Loading 10%")
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source, 'raw = b"Loading 10%\\r\\x1b[2K\\x1b[32mDone\\x1b[0m"'
            ),
            call="Prefix before CR+EL",
            return_type="bytes",
            short_tip="Initial bytes before overwrite",
            caption="Before CR + EL, 'Loading 10%' occupies row 0.",
            result_json=json.dumps({"raw": repr(raw)}, indent=2),
            vt_trace=_trace_bytes(raw),
            frame=_capture_frame(t1, step=1, rows=rows, cols=cols),
        )
    )

    rendered = libvt.render(raw, rows=1, cols=20)
    t2 = libvt.Terminal(rows=rows, cols=cols)
    t2.feed(raw)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(source, "rendered = libvt.render(raw, rows=1, cols=20)"),
            call="libvt.render(raw, rows=1, cols=20)",
            return_type="str",
            short_tip="Emulate overwrites cleanly",
            caption="render() replays CR and CSI 2K so only 'Done' remains.",
            result_json=json.dumps({"rendered": rendered}, indent=2),
            vt_trace=_trace_bytes(raw),
            frame=_capture_frame(t2, step=2, rows=rows, cols=cols),
        )
    )

    stripped = libvt.strip(raw)
    tokens = [s.mnemonic for s in explain(raw)]
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                "stripped = libvt.strip(raw)\n"
                "tokens = [s.mnemonic for s in explain(raw)]",
            ),
            call="strip(raw) & explain(raw)",
            return_type="list[str]",
            short_tip="Strip escapes vs disassemble VT",
            caption="strip() concatenates printable text; explain() lists mnemonics.",
            result_json=json.dumps(
                {"stripped": stripped, "tokens": tokens},
                indent=2,
            ),
            vt_trace=_trace_bytes(raw),
            frame=_capture_frame(t2, step=3, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="render-strip-explain",
        title="Render, strip & explain",
        category="Codec",
        summary="Compare emulated render(), regex-free strip(), and explain() tokens.",
        keywords="readme render strip explain codec disassembler cli pyte",
        icon=_ICONS["explain"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_tmux_composite() -> DemoExample:
    """Build the ``tmux`` capture decoding and pane compositing example."""
    rows, cols = 2, 21
    source = """\
from libvt.contrib import tmux
from libvt.style import AnsiColor

left = tmux.decode_tmux_capture(
    b"\\x1b[1;32mBUILD PASS\\x1b[0m\\n",
    rows=2,
    cols=10,
)
right = tmux.decode_tmux_capture(
    b"logs: ok\\n", rows=2, cols=10
)
layout = tmux.parse_tmux_window_layout(
    "21x2,0,0{10x2,0,0,1,10x2,11,0,2}"
)
window = tmux.composite_tmux_window(
    layout, {"%1": left, "%2": right}
)
assert window[0, 0].style.fg == AnsiColor.GREEN"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No panes decoded yet",
            caption="No tmux pane captures decoded yet.",
            result_json=json.dumps({"window": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    left = tmux.decode_tmux_capture(b"\x1b[1;32mBUILD PASS\x1b[0m\n", rows=2, cols=10)
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "left = tmux.decode_tmux_capture(\n"
                '    b"\\x1b[1;32mBUILD PASS\\x1b[0m\\n",\n'
                "    rows=2,\n    cols=10,\n)",
            ),
            call="tmux.decode_tmux_capture()",
            return_type="Snapshot",
            short_tip="Decode left tmux pane capture",
            caption="Decodes ANSI capture-pane -e output for pane %1 into a Snapshot.",
            result_json=json.dumps({"left_lines": list(left.snapshot.lines)}, indent=2),
            vt_trace=_trace_bytes(b"\x1b[1;32mBUILD PASS\x1b[0m\n"),
            frame=_capture_frame(left.snapshot, step=1, rows=2, cols=10),
        )
    )

    right = tmux.decode_tmux_capture(b"logs: ok\n", rows=2, cols=10)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                "right = tmux.decode_tmux_capture(\n"
                '    b"logs: ok\\n", rows=2, cols=10\n)',
            ),
            call="tmux.decode_tmux_capture()",
            return_type="Snapshot",
            short_tip="Decode right tmux pane capture",
            caption="Decodes pane %2 capture output as a 2x10 pane Snapshot.",
            result_json=json.dumps(
                {"right_lines": list(right.snapshot.lines)}, indent=2
            ),
            vt_trace=(),
            frame=_capture_frame(right.snapshot, step=2, rows=2, cols=10),
        )
    )

    layout = tmux.parse_tmux_window_layout("21x2,0,0{10x2,0,0,1,10x2,11,0,2}")
    window = tmux.composite_tmux_window(layout, {"%1": left, "%2": right})
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                "layout = tmux.parse_tmux_window_layout(\n"
                '    "21x2,0,0{10x2,0,0,1,10x2,11,0,2}"\n)\n'
                "window = tmux.composite_tmux_window(\n"
                '    layout, {"%1": left, "%2": right}\n)',
            ),
            call="tmux.composite_tmux_window()",
            return_type="Snapshot",
            short_tip="Composite split panes + divider",
            caption="Composites %1 and %2 with a live '│' divider into a 21x2 frame.",
            result_json=json.dumps(
                {
                    "lines": list(window.lines),
                    "left_fg": repr(window[0, 0].style.fg),
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(window, step=3, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="tmux-composite",
        title="Composite tmux panes",
        category="tmux",
        summary="Decode capture-pane -e output and composite split tmux layouts.",
        keywords="readme tmux libtmux capture-pane layout composite split panes",
        icon=_ICONS["tmux"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_alt_screen_tui() -> DemoExample:
    """Build the ``?1049`` alternate-screen TUI example."""
    rows, cols = 5, 32
    source = """\
import libvt

term = libvt.Terminal(rows=5, cols=32)
term.feed_str("$ pytest -q\\r\\n47 passed\\r\\n$ ")

term.feed(
    b"\\x1b[?1049h\\x1b[H"
    b"\\x1b[1;36mSelect file\\x1b[0m\\r\\n"
    b"\\x1b[7m > logs.py \\x1b[0m\\r\\n"
    b"   main.py "
)
in_alt = term.screens.active_is_alt

term.feed(
    b"\\x1b[2;1H   logs.py \\r\\n"
    b"\\x1b[7m > main.py \\x1b[0m"
)

term.feed(b"\\x1b[?1049l")
restored = term.lines"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="Empty screen",
            caption="No Terminal created yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    term.feed_str("$ pytest -q\r\n47 passed\r\n$ ")
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "term = libvt.Terminal(rows=5, cols=32)\n"
                'term.feed_str("$ pytest -q\\r\\n47 passed\\r\\n$ ")',
            ),
            call="Primary shell buffer",
            return_type="None",
            short_tip="Draw primary shell history",
            caption="Primary buffer holds the shell session before opening a TUI.",
            result_json=json.dumps(
                {"is_alt": term.screens.active_is_alt, "lines": list(term.lines[:3])},
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    alt_enter = (
        b"\x1b[?1049h\x1b[H"
        b"\x1b[1;36mSelect file\x1b[0m\r\n"
        b"\x1b[7m > logs.py \x1b[0m\r\n"
        b"   main.py "
    )
    term.feed(alt_enter)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                "term.feed(\n"
                '    b"\\x1b[?1049h\\x1b[H"\n'
                '    b"\\x1b[1;36mSelect file\\x1b[0m\\r\\n"\n'
                '    b"\\x1b[7m > logs.py \\x1b[0m\\r\\n"\n'
                '    b"   main.py "\n)\n'
                "in_alt = term.screens.active_is_alt",
            ),
            call="term.screens.active_is_alt",
            return_type="bool",
            short_tip="Enter ?1049 alternate screen",
            caption="CSI ?1049h swaps to the alternate buffer and renders the TUI.",
            result_json=json.dumps(
                {"is_alt": term.screens.active_is_alt, "lines": list(term.lines[:3])},
                indent=2,
            ),
            vt_trace=_trace_bytes(alt_enter),
            frame=_capture_frame(term, step=2, rows=rows, cols=cols),
        )
    )

    alt_move = b"\x1b[2;1H   logs.py \r\n\x1b[7m > main.py \x1b[0m"
    term.feed(alt_move)
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                "term.feed(\n"
                '    b"\\x1b[2;1H   logs.py \\r\\n"\n'
                '    b"\\x1b[7m > main.py \\x1b[0m"\n)',
            ),
            call="Move TUI selection",
            return_type="None",
            short_tip="Highlight second menu item",
            caption="CUP moves the inverted highlight bar to '> main.py'.",
            result_json=json.dumps({"lines": list(term.lines[:3])}, indent=2),
            vt_trace=_trace_bytes(alt_move),
            frame=_capture_frame(term, step=3, rows=rows, cols=cols),
        )
    )

    alt_leave = b"\x1b[?1049l"
    term.feed(alt_leave)
    steps.append(
        DemoStep(
            index=4,
            lines=_line_range(
                source, 'term.feed(b"\\x1b[?1049l")\nrestored = term.lines'
            ),
            call="term.lines (primary restored)",
            return_type="tuple[str, ...]",
            short_tip="Exit ?1049 and restore shell",
            caption="CSI ?1049l restores the original shell buffer untouched.",
            result_json=json.dumps(
                {"is_alt": term.screens.active_is_alt, "lines": list(term.lines[:3])},
                indent=2,
            ),
            vt_trace=_trace_bytes(alt_leave),
            frame=_capture_frame(term, step=4, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="alt-screen-tui",
        title="Alternate screen TUI (?1049)",
        category="TUI",
        summary="Switch primary/alternate screen buffers cleanly for full-screen TUIs.",
        keywords="pyte tui curses vim fzf alternate screen 1049 cup",
        icon=_ICONS["layers"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_scrollback_reflow() -> DemoExample:
    """Build the scrollback paging, ``find_cells()``, and resize example."""
    rows, cols = 4, 28
    source = """\
import libvt

term = libvt.Terminal(
    rows=4, cols=28, scrollback=100
)
term.feed(
    b"01 boot\\r\\n02 load\\r\\n"
    b"03 ok\\r\\n04 ERROR disk full\\r\\n"
    b"05 retry\\r\\n06 ready"
)
snap = term.snapshot()
older = snap.viewport(offset=2)
hits = snap.find_cells("ERROR")

term.resize(rows=4, cols=16)
reflowed = term.lines"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="Empty screen",
            caption="No Terminal created yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols, scrollback=100)
    term.feed(
        b"01 boot\r\n02 load\r\n03 ok\r\n04 ERROR disk full\r\n05 retry\r\n06 ready"
    )
    snap = term.snapshot()
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "term = libvt.Terminal(\n"
                "    rows=4, cols=28, scrollback=100\n)\n"
                "term.feed(\n"
                '    b"01 boot\\r\\n02 load\\r\\n"\n'
                '    b"03 ok\\r\\n04 ERROR disk full\\r\\n"\n'
                '    b"05 retry\\r\\n06 ready"\n)\n'
                "snap = term.snapshot()",
            ),
            call="term.snapshot()",
            return_type="Snapshot",
            short_tip="Overflow rows into scrollback",
            caption="Lines 01-02 scroll into history; lines 03-06 remain visible.",
            result_json=json.dumps(
                {
                    "history_len": len(snap.history),
                    "visible": list(snap.lines),
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(snap, step=1, rows=rows, cols=cols),
        )
    )

    older = snap.viewport(offset=2)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(source, "older = snap.viewport(offset=2)"),
            call="snap.viewport(offset=2)",
            return_type="RegionView",
            short_tip="Page backward into scrollback",
            caption="Pages 2 rows back into immutable scrollback without mutation.",
            result_json=json.dumps({"viewport_lines": list(older.lines)}, indent=2),
            vt_trace=(),
            frame=_capture_frame(older, step=2, rows=rows, cols=cols),
        )
    )

    hits = snap.find_cells("ERROR")
    hit_cells = tuple(
        (span.row, c) for span in hits for c in range(span.start, span.stop)
    )
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(source, 'hits = snap.find_cells("ERROR")'),
            call='snap.find_cells("ERROR")',
            return_type="tuple[CellSpan, ...]",
            short_tip="Locate matching cell spans",
            caption="Finds exact (row, start..stop) cell spans for 'ERROR'.",
            result_json=json.dumps(
                {
                    "matches": [
                        {"row": s.row, "start": s.start, "stop": s.stop} for s in hits
                    ]
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(
                snap, step=3, rows=rows, cols=cols, inspect_cells=hit_cells
            ),
        )
    )

    term.resize(rows=4, cols=16)
    steps.append(
        DemoStep(
            index=4,
            lines=_line_range(
                source, "term.resize(rows=4, cols=16)\nreflowed = term.lines"
            ),
            call="term.resize(rows=4, cols=16)",
            return_type="None",
            short_tip="Reflow wrapped lines on narrow resize",
            caption="Shrinking to 16 cols soft-wraps '04 ERROR disk full' cleanly.",
            result_json=json.dumps({"reflowed": list(term.lines)}, indent=2),
            vt_trace=(),
            frame=_capture_frame(term, step=4, rows=4, cols=16),
        )
    )

    return DemoExample(
        id="scrollback-reflow",
        title="Scrollback, search & reflow",
        category="History",
        summary="Page RLE history with viewport(), find_cells(), and resize reflow.",
        keywords="pyte history scrollback viewport find_cells search resize reflow",
        icon=_ICONS["search"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_incremental_deltas() -> DemoExample:
    """Build the ``sync_token()`` and ``changes_since()`` streaming example."""
    rows, cols = 4, 30
    source = """\
import libvt

term = libvt.Terminal(rows=4, cols=30)
tok0 = term.sync_token()

term.feed(
    b"svc-a  ok\\r\\n"
    b"svc-b  ok\\r\\n"
    b"svc-c  starting"
)
d1 = term.changes_since(tok0)

term.feed(b"\\x1b[3;8H\\x1b[32mready   \\x1b[0m")
d2 = term.changes_since(d1.token)"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No watermark token yet",
            caption="No Terminal or SyncToken created yet.",
            result_json=json.dumps({"token": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    tok0 = term.sync_token()
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "term = libvt.Terminal(rows=4, cols=30)\ntok0 = term.sync_token()",
            ),
            call="term.sync_token()",
            return_type="SyncToken",
            short_tip="Capture baseline sync watermark",
            caption="Records an opaque watermark before feeding remote bytes.",
            result_json=json.dumps({"initial_dirty": []}, indent=2),
            vt_trace=(),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    b1 = b"svc-a  ok\r\nsvc-b  ok\r\nsvc-c  starting"
    term.feed(b1)
    d1 = term.changes_since(tok0)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                'term.feed(\n    b"svc-a  ok\\r\\n"\n    b"svc-b  ok\\r\\n"\n'
                '    b"svc-c  starting"\n)\nd1 = term.changes_since(tok0)',
            ),
            call="term.changes_since(tok0)",
            return_type="ScreenDelta",
            short_tip="Compute dirty rows for initial draw",
            caption="Reports only rows (0, 1, 2) mutated since tok0.",
            result_json=json.dumps(
                {
                    "resync_reason": d1.resync_reason.value,
                    "dirty_rows": list(d1.dirty_rows),
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(b1),
            frame=_capture_frame(d1.snapshot, step=2, rows=rows, cols=cols),
        )
    )

    b2 = b"\x1b[3;8H\x1b[32mready   \x1b[0m"
    term.feed(b2)
    d2 = term.changes_since(d1.token)
    steps.append(
        DemoStep(
            index=3,
            lines=_line_range(
                source,
                'term.feed(b"\\x1b[3;8H\\x1b[32mready   \\x1b[0m")\n'
                "d2 = term.changes_since(d1.token)",
            ),
            call="term.changes_since(d1.token)",
            return_type="ScreenDelta",
            short_tip="Stream only row 2 incremental patch",
            caption=(
                "Only row 2 changed, letting UI/WebSocket renderers skip rows 0, 1, 3."
            ),
            result_json=json.dumps(
                {
                    "resync_reason": d2.resync_reason.value,
                    "dirty_rows": list(d2.dirty_rows),
                    "row_2": d2.snapshot.lines[2],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(b2),
            frame=_capture_frame(d2.snapshot, step=3, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="incremental-deltas",
        title="Incremental sync deltas",
        category="Streaming",
        summary="Track dirty rows across feeds with sync_token() and changes_since().",
        keywords="pyte dirty web websocket stream sync_token changes_since delta",
        icon=_ICONS["delta"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_input_protocols() -> DemoExample:
    """Build the mode-aware legacy vs. Kitty input encoding example."""
    rows, cols = 3, 30
    source = """\
import libvt
from libvt.input import KeyEvent, PasteEvent

term = libvt.Terminal(rows=3, cols=30)
legacy = term.encode(KeyEvent.parse("ctrl+k"))

term.feed(b"\\x1b[>1u\\x1b[?2004h")
kitty = term.encode(KeyEvent.parse("ctrl+k"))
pasted = term.encode(PasteEvent("a\\nb"))

assert legacy == b"\\x0b"
assert kitty == b"\\x1b[107;5u" """.rstrip()

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No Terminal created",
            caption="No Terminal mode state initialized yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols)
    legacy = term.encode(KeyEvent.parse("ctrl+k"))
    term.feed_str("mode: legacy\r\nctrl+k -> \\x0b")
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "term = libvt.Terminal(rows=3, cols=30)\n"
                'legacy = term.encode(KeyEvent.parse("ctrl+k"))',
            ),
            call='term.encode("ctrl+k") [legacy]',
            return_type="bytes",
            short_tip="Encode key in legacy mode",
            caption="Without enhanced keyboard flags, ctrl+k encodes as C0 0x0b.",
            result_json=json.dumps({"legacy": repr(legacy)}, indent=2),
            vt_trace=(),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    t2 = libvt.Terminal(rows=rows, cols=cols)
    mode_seq = b"\x1b[>1u\x1b[?2004h"
    t2.feed(mode_seq)
    kitty = t2.encode(KeyEvent.parse("ctrl+k"))
    pasted = t2.encode(PasteEvent("a\nb"))
    t2.feed_str("\x1b[32mmode: kitty + ?2004\x1b[0m\r\nctrl+k -> \\x1b[107;5u")
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                'term.feed(b"\\x1b[>1u\\x1b[?2004h")\n'
                'kitty = term.encode(KeyEvent.parse("ctrl+k"))\n'
                'pasted = term.encode(PasteEvent("a\\nb"))',
            ),
            call='term.encode("ctrl+k") [kitty]',
            return_type="bytes",
            short_tip="Encode Kitty CSI u & bracketed paste",
            caption="With Kitty CSI u & ?2004 active, encode() emits protocol bytes.",
            result_json=json.dumps(
                {
                    "kitty": repr(kitty),
                    "pasted": repr(pasted),
                    "bracketed_paste": t2.modes.is_set(Mode.BRACKETED_PASTE),
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(mode_seq),
            frame=_capture_frame(t2, step=2, rows=rows, cols=cols),
        )
    )

    return DemoExample(
        id="input-protocols",
        title="Mode-aware input encoding",
        category="Protocols",
        summary="Encode KeyEvent and PasteEvent honoring Kitty keyboard & ?2004 modes.",
        keywords="input encode keyevent pasteevent kitty keyboard bracketed paste 2004",
        icon=_ICONS["keyboard"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def _build_osc_events_export() -> DemoExample:
    """Build the events, OSC 8 hyperlink, and HTML export example."""
    rows, cols = 3, 32
    source = """\
import libvt
from libvt.format import OutputFormat

term = libvt.Terminal(
    rows=3, cols=32, record_events=True
)
term.feed(
    b"\\x1b]2;deploy\\x07\\x07"
    b"\\x1b]8;;https://libvt.git-pull.com\\x07"
    b"libvt docs\\x1b]8;;\\x07 ready"
)
events = term.drain_events()
link = term[0, 0].hyperlink
html_out = term.snapshot().format(
    OutputFormat.HTML
)"""

    steps: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No events recorded yet",
            caption="No Terminal constructed yet.",
            result_json=json.dumps({"events": []}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0, rows=rows, cols=cols),
        )
    ]

    term = libvt.Terminal(rows=rows, cols=cols, record_events=True)
    wire = (
        b"\x1b]2;deploy\x07\x07"
        b"\x1b]8;;https://libvt.git-pull.com\x07"
        b"libvt docs\x1b]8;;\x07 ready"
    )
    term.feed(wire)
    events = term.drain_events()
    steps.append(
        DemoStep(
            index=1,
            lines=_line_range(
                source,
                "term = libvt.Terminal(\n"
                "    rows=3, cols=32, record_events=True\n)\n"
                "term.feed(\n"
                '    b"\\x1b]2;deploy\\x07\\x07"\n'
                '    b"\\x1b]8;;https://libvt.git-pull.com\\x07"\n'
                '    b"libvt docs\\x1b]8;;\\x07 ready"\n)\n'
                "events = term.drain_events()",
            ),
            call="term.drain_events()",
            return_type="tuple[Event, ...]",
            short_tip="Collect TitleChanged and Bell events",
            caption="OSC 2 and BEL emit typed TitleChanged and Bell events.",
            result_json=json.dumps(
                {
                    "title": term.title,
                    "events": [type(ev).__name__ for ev in events],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(wire),
            frame=_capture_frame(term, step=1, rows=rows, cols=cols),
        )
    )

    link = term[0, 0].hyperlink
    html_out = term.snapshot().format(OutputFormat.HTML)
    steps.append(
        DemoStep(
            index=2,
            lines=_line_range(
                source,
                "link = term[0, 0].hyperlink\n"
                "html_out = term.snapshot().format(\n"
                "    OutputFormat.HTML\n)",
            ),
            call="snapshot.format(OutputFormat.HTML)",
            return_type="str",
            short_tip="Inspect OSC 8 link & HTML export",
            caption="Cell [0, 0] preserves OSC 8 URI and formats self-contained HTML.",
            result_json=json.dumps(
                {
                    "hyperlink_uri": link.uri if link else None,
                    "html_preview": html_out,
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(
                term,
                step=2,
                rows=rows,
                cols=cols,
                inspect_cells=tuple((0, c) for c in range(10)),
            ),
        )
    )

    return DemoExample(
        id="osc-events-export",
        title="Events, OSC 8 links & HTML",
        category="Events & Export",
        summary="Record typed TitleChanged/Bell events, OSC 8 links, and HTML output.",
        keywords="pyte events osc8 hyperlink title bell format html to_dict export",
        icon=_ICONS["events"],
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps),
    )


def build_demo_catalog() -> tuple[DemoExample, ...]:
    """Build and verify the full 12-example front-page catalog."""
    return (
        _build_walkthrough(),
        _build_snapshots(),
        _build_subprocess_pty(),
        _build_assert_screen_box(),
        _build_testing_diffs(),
        _build_render_strip_explain(),
        _build_tmux_composite(),
        _build_alt_screen_tui(),
        _build_scrollback_reflow(),
        _build_incremental_deltas(),
        _build_input_protocols(),
        _build_osc_events_export(),
    )


def build_demo_recording() -> DemoExample:
    """Return the default ``walkthrough`` example recording."""
    return _build_walkthrough()
