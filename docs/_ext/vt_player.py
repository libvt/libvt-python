"""Render an interactive, tested libvt code-and-preview player directive.

Registers the ``vt-player`` MyST/docutils directive (``:::{vt-player}``) which
executes the displayed Python walkthrough against the live :mod:`libvt`
package at build time, captures each step's real screen grid, cursor state,
SGR cell attributes, mode flags, and decoded VT sequences, and emits
accessible HTML paired with ``vt-player.css`` and ``vt-player.js``.
"""

from __future__ import annotations

import html
import json
import typing as t
from dataclasses import dataclass

from docutils import nodes
from pygments import highlight
from pygments.formatters.html import HtmlFormatter
from pygments.lexers.python import PythonLexer
from sphinx.util.docutils import SphinxDirective

import libvt
from libvt.codec import explain
from libvt.modes import Mode
from libvt.style import AnsiColor, Color, RgbColor, Style, UnderlineStyle

if t.TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.util.typing import ExtensionMetadata

_DEMO_ROWS = 6
_DEMO_COLS = 34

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

_SVG_ATTRS = (
    'viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"'
)
_ICON_PIN = (
    f'<svg class="vt-icon" width="14" height="14" stroke-width="1.5" {_SVG_ATTRS}>'
    '<path d="M5 2.5h6v11L8 11l-3 2.5z"/></svg>'
)
_ICON_COPY = (
    f'<svg class="vt-icon" width="14" height="14" stroke-width="1.5" {_SVG_ATTRS}>'
    '<rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/>'
    '<path d="M10.5 5.5v-2a1 1 0 0 0-1-1h-6a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2"/></svg>'
)
_ICON_PREVIEW = (
    f'<svg class="vt-icon" width="14" height="14" stroke-width="1.5" {_SVG_ATTRS}>'
    '<rect x="2" y="3" width="12" height="10" rx="1.5"/>'
    '<path d="M9.5 3v10"/></svg>'
)
_ICON_PLAY = (
    f'<svg class="vt-icon vt-icon--play" width="15" height="15" '
    f'stroke-width="1.6" {_SVG_ATTRS}><path d="M5 3.5v9l7-4.5z"/></svg>'
)
_ICON_PAUSE = (
    f'<svg class="vt-icon vt-icon--pause" width="15" height="15" '
    f'stroke-width="1.6" {_SVG_ATTRS}><path d="M5.5 3.5v9M10.5 3.5v9"/></svg>'
)
_ICON_REPLAY = (
    f'<svg class="vt-icon vt-icon--replay" width="15" height="15" '
    f'stroke-width="1.6" {_SVG_ATTRS}>'
    '<path d="M3 8a5 5 0 1 0 1.6-3.7M3 2.5v2.8h2.8"/></svg>'
)
_ICON_BACK = (
    f'<svg class="vt-icon" width="15" height="15" stroke-width="1.6" {_SVG_ATTRS}>'
    '<path d="M4 3.5v9M12 3.5 6 8l6 4.5z"/></svg>'
)
_ICON_FORWARD = (
    f'<svg class="vt-icon" width="15" height="15" stroke-width="1.6" {_SVG_ATTRS}>'
    '<path d="M12 3.5v9M4 3.5 10 8l-6 4.5z"/></svg>'
)
_ICON_FULLSCREEN = (
    f'<svg class="vt-icon" width="15" height="15" stroke-width="1.5" {_SVG_ATTRS}>'
    '<path d="M6 2.5H2.5V6M10 2.5h3.5V6M6 13.5H2.5V10M10 13.5h3.5V10"/></svg>'
)

_DEMO_SOURCE = """\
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


@dataclass(frozen=True, slots=True)
class RenderedCell:
    """Single terminal cell serialized from a live ``libvt`` screen."""

    text: str
    style_css: str
    classes: tuple[str, ...]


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
    inspect_cell: tuple[int, int] | None
    grid: tuple[tuple[RenderedCell, ...], ...]
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DemoStep:
    """One interactive step of the front-page ``libvt`` walkthrough."""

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
class DemoRecording:
    """Complete verified recording of the front-page walkthrough."""

    source: str
    rows: int
    cols: int
    steps: tuple[DemoStep, ...]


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
    term: libvt.Terminal | None,
    *,
    step: int,
    inspect_cell: tuple[int, int] | None = None,
) -> TerminalFrame:
    """Capture the real cell grid, cursor, and sync mode from *term*."""
    if term is None:
        empty_row = tuple(
            RenderedCell(text=" ", style_css="", classes=()) for _ in range(_DEMO_COLS)
        )
        return TerminalFrame(
            step=step,
            rows=_DEMO_ROWS,
            cols=_DEMO_COLS,
            cursor_row=0,
            cursor_col=0,
            cursor_visible=False,
            sync_active=False,
            inspect_cell=None,
            grid=tuple(empty_row for _ in range(_DEMO_ROWS)),
            lines=("",) * _DEMO_ROWS,
        )

    grid: list[tuple[RenderedCell, ...]] = []
    cur = term.cursor
    for r in range(term.rows):
        row_cells: list[RenderedCell] = []
        for c in range(term.cols):
            cell = term[r, c]
            style_css, classes = _cell_style_css(cell.style)
            text = cell.text or " "
            row_cells.append(
                RenderedCell(text=text, style_css=style_css, classes=classes)
            )
        grid.append(tuple(row_cells))

    return TerminalFrame(
        step=step,
        rows=term.rows,
        cols=term.cols,
        cursor_row=cur.row,
        cursor_col=cur.col,
        cursor_visible=cur.visible,
        sync_active=term.modes.is_set(Mode.SYNCHRONIZED_OUTPUT),
        inspect_cell=inspect_cell,
        grid=tuple(grid),
        lines=term.lines,
    )


def _trace_bytes(data: bytes) -> tuple[tuple[str, str, str], ...]:
    """Disassemble *data* with ``libvt.codec.explain`` for step inspection."""
    return tuple((tok.kind, tok.mnemonic, tok.summary) for tok in explain(data))


def build_demo_recording() -> DemoRecording:
    """Execute the front-page walkthrough on a real :class:`libvt.Terminal`."""
    steps: list[DemoStep] = []

    steps.append(
        DemoStep(
            index=0,
            lines=(0, 0),
            call="Before first call",
            return_type="None",
            short_tip="No Terminal created yet",
            caption="No Terminal instance has been constructed yet.",
            result_json=json.dumps({"terminal": None}, indent=2),
            vt_trace=(),
            frame=_capture_frame(None, step=0),
        )
    )

    # Step 1: Construct Terminal(rows=6, cols=34)
    term = libvt.Terminal(rows=_DEMO_ROWS, cols=_DEMO_COLS)
    steps.append(
        DemoStep(
            index=1,
            lines=(4, 4),
            call="libvt.Terminal(rows=6, cols=34)",
            return_type="Terminal",
            short_tip="Allocate 6x34 screen buffer",
            caption="Creates an empty 6x34 terminal screen with the cursor at (0, 0).",
            result_json=json.dumps(
                {
                    "rows": term.rows,
                    "cols": term.cols,
                    "cursor": [term.cursor.row, term.cursor.col],
                },
                indent=2,
            ),
            vt_trace=(),
            frame=_capture_frame(term, step=1),
        )
    )

    # Step 2: Feed styled output with truecolor and curly underline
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
            lines=(6, 12),
            call="term.feed(...)",
            return_type="None",
            short_tip="Render SGR truecolor and curly underline",
            caption=(
                "Parses truecolor, dim, ANSI green/yellow, and a curly RGB underline."
            ),
            result_json=json.dumps(
                {
                    "cursor": [term.cursor.row, term.cursor.col],
                    "lines": list(term.lines[:3]),
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_1),
            frame=_capture_frame(term, step=2),
        )
    )

    # Step 3: Overwrite active line via CR + EL (2K)
    feed_2 = b"\r\x1b[2K\x1b[32m\xe2\x9c\x93\x1b[0m build    \x1b[1;32mdone 100%\x1b[0m"
    term.feed(feed_2)
    steps.append(
        DemoStep(
            index=3,
            lines=(14, 17),
            call="term.feed(...)",
            return_type="None",
            short_tip="CR + EL erases and rewrites row 2",
            caption=(
                "Carriage return plus EL (CSI 2K) clears row 2 in place "
                "for 'done 100%'."
            ),
            result_json=json.dumps(
                {
                    "cursor": [term.cursor.row, term.cursor.col],
                    "row_2": term.lines[2],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_2),
            frame=_capture_frame(term, step=3),
        )
    )

    # Step 4: Device Status Report query & drain_replies()
    feed_3 = b"\x1b[6n"
    term.feed(feed_3)
    reply = term.drain_replies()
    steps.append(
        DemoStep(
            index=4,
            lines=(19, 20),
            call="term.drain_replies()",
            return_type="bytes",
            short_tip="Read DSR cursor report reply",
            caption=(
                "CSI 6n queues a DSR cursor report; drain_replies() returns the bytes."
            ),
            result_json=json.dumps(
                {
                    "reply": repr(reply),
                    "cursor_1_based": [term.cursor.row + 1, term.cursor.col + 1],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_3),
            frame=_capture_frame(term, step=4),
        )
    )

    # Step 5: Inspect cell style at (1, 11)
    cell = term[1, 11]
    steps.append(
        DemoStep(
            index=5,
            lines=(22, 22),
            call="term[1, 11]",
            return_type="Cell",
            short_tip="Inspect cell text and curly underline",
            caption=(
                "Zero-based cell indexing exposes exact text, width, and SGR "
                "attributes."
            ),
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
            frame=_capture_frame(term, step=5, inspect_cell=(1, 11)),
        )
    )

    # Step 6: Enter DEC ?2026 synchronized output
    feed_4 = b"\x1b[?2026h\r\n\x1b[7m STATUS \x1b[0m 2/2 checks passed"
    term.feed(feed_4)
    staged = term.committed.lines
    steps.append(
        DemoStep(
            index=6,
            lines=(24, 28),
            call="term.committed.lines",
            return_type="tuple[str, ...]",
            short_tip="Stage draw inside DEC ?2026",
            caption=(
                "While ?2026 is active, live draws stage without changing committed."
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
            frame=_capture_frame(term, step=6),
        )
    )

    # Step 7: Exit DEC ?2026 to commit atomically
    feed_5 = b"\x1b[?2026l"
    term.feed(feed_5)
    committed = term.committed.lines
    steps.append(
        DemoStep(
            index=7,
            lines=(30, 31),
            call="term.committed.lines",
            return_type="tuple[str, ...]",
            short_tip="Exit ?2026 and commit frame",
            caption=(
                "Resetting ?2026 commits the staged frame atomically to committed."
            ),
            result_json=json.dumps(
                {
                    "sync_mode": term.modes.is_set(Mode.SYNCHRONIZED_OUTPUT),
                    "committed_row_3": committed[3],
                },
                indent=2,
            ),
            vt_trace=_trace_bytes(feed_5),
            frame=_capture_frame(term, step=7),
        )
    )

    # Step 8: Immutable Snapshot
    snap = term.snapshot()
    steps.append(
        DemoStep(
            index=8,
            lines=(33, 33),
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
            frame=_capture_frame(term, step=8),
        )
    )

    return DemoRecording(
        source=_DEMO_SOURCE,
        rows=_DEMO_ROWS,
        cols=_DEMO_COLS,
        steps=tuple(steps),
    )


def _highlight_python_lines(source: str) -> list[str]:
    """Return one Pygments-highlighted HTML fragment per line of *source*."""
    formatter = HtmlFormatter(nowrap=True)
    rendered = highlight(source, PythonLexer(), formatter)
    lines = rendered.splitlines()
    source_lines = source.splitlines()
    while len(lines) < len(source_lines):
        lines.append("")
    return lines[: len(source_lines)]


def _render_frame_html(frame: TerminalFrame, *, opening: int) -> str:
    """Render one pre-computed terminal grid frame as HTML."""
    off_attr = "" if frame.step == opening else " data-off"
    rows_html: list[str] = []
    for r, row in enumerate(frame.grid):
        cells_html: list[str] = []
        for c, cell in enumerate(row):
            cls = ["vt-cell", *cell.classes]
            if frame.cursor_visible and frame.cursor_row == r and frame.cursor_col == c:
                cls.append("is-cursor")
            if frame.inspect_cell == (r, c):
                cls.append("is-inspected")
            style_attr = (
                f' style="{html.escape(cell.style_css, quote=True)}"'
                if cell.style_css
                else ""
            )
            cells_html.append(
                f'<span class="{" ".join(cls)}"{style_attr}>'
                f"{html.escape(cell.text)}</span>"
            )
        rows_html.append(f'<div class="vt-term__row">{"".join(cells_html)}</div>')

    aria_text = " | ".join(line for line in frame.lines if line) or "Empty terminal"
    sync_flag = "true" if frame.sync_active else "false"
    return (
        f'<div class="vt-term__frame" data-vt-frame="{frame.step}"'
        f' data-cursor="({frame.cursor_row}, {frame.cursor_col})"'
        f' data-sync="{sync_flag}"'
        f' role="img" aria-label="{html.escape(aria_text, quote=True)}"'
        f"{off_attr}>"
        f'<div class="vt-term__grid">{"".join(rows_html)}</div>'
        f"</div>"
    )


def _render_inspector_html(step: DemoStep, *, opening: int) -> str:
    """Render the inspector card for *step*."""
    off_attr = "" if step.index == opening else " data-off"
    aria_cur = ' aria-current="step"' if step.index == opening else ""
    code_html = highlight(step.result_json, PythonLexer(), HtmlFormatter(nowrap=True))

    pin_btn = ""
    if step.index > 0:
        pin_label = html.escape(f"Pin step {step.index}: {step.call}", quote=True)
        pin_btn = (
            '<button type="button" class="vt-inspector__pin" data-vt-pin'
            f' aria-pressed="false" aria-label="{pin_label}">'
            f"{_ICON_PIN}<span>Pin</span></button>"
        )

    trace_html = ""
    if step.vt_trace:
        items = "".join(
            "<li>"
            f'<span class="vt-trace__kind">{html.escape(kind)}</span>'
            f'<code class="vt-trace__mnem">{html.escape(mnemonic)}</code>'
            f'<span class="vt-trace__sum">{html.escape(summary)}</span>'
            "</li>"
            for kind, mnemonic, summary in step.vt_trace
        )
        n_tokens = len(step.vt_trace)
        trace_html = (
            '<details class="vt-trace">'
            f"<summary>{n_tokens} decoded VT tokens (<code>explain()</code>)</summary>"
            f'<ol class="vt-trace__list">{items}</ol>'
            "</details>"
        )

    return (
        f'<li class="vt-inspector__item" data-vt-result="{step.index}"'
        f"{off_attr}{aria_cur}>"
        '<div class="vt-inspector__head">'
        '<div class="vt-inspector__sig">'
        f"<code>{html.escape(step.call)}</code>"
        '<span class="vt-inspector__arrow" aria-hidden="true">-&gt;</span>'
        f'<code class="vt-inspector__type">{html.escape(step.return_type)}</code>'
        "</div>"
        f"{pin_btn}"
        "</div>"
        f'<div class="vt-inspector__json highlight"><code>{code_html}</code></div>'
        f"{trace_html}"
        "</li>"
    )


def render_player_html(recording: DemoRecording) -> str:
    """Build the complete progressive-enhancement HTML for *recording*."""
    opening = 1
    total = len(recording.steps) - 1
    step_by_start: dict[int, DemoStep] = {
        step.lines[0]: step for step in recording.steps if step.index > 0
    }
    highlighted_lines = _highlight_python_lines(recording.source)

    code_rows: list[str] = []
    for line_no, line_html in enumerate(highlighted_lines, start=1):
        step = step_by_start.get(line_no)
        if step is not None:
            tip_attr = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
            gutter = (
                '<button type="button" class="vt-code__step"'
                f' data-vt-step-btn="{step.index}"'
                f' aria-label="{tip_attr}">{step.index}</button>'
            )
        else:
            gutter = '<span class="vt-code__blank" aria-hidden="true"></span>'
        inner = line_html or "&nbsp;"
        code_rows.append(
            f'<div class="vt-code__line" data-vt-line="{line_no}">'
            f'<span class="vt-code__gutter">{gutter}</span>'
            f'<span class="vt-code__src">{inner}</span>'
            "</div>"
        )

    frames_html = "".join(
        _render_frame_html(step.frame, opening=opening) for step in recording.steps
    )
    captions_html = "".join(
        f'<p class="vt-player__caption" data-vt-caption="{step.index}"'
        f"{'' if step.index == opening else ' data-off'}>"
        f"{html.escape(step.caption)}</p>"
        for step in recording.steps
    )
    results_html = "".join(
        _render_inspector_html(step, opening=opening) for step in recording.steps
    )

    dots_html: list[str] = []
    for step in recording.steps:
        cls = ["vt-controls__dot"]
        if step.index == 0:
            cls.append("is-done")
        elif step.index == opening:
            cls.append("is-rest")
        cur_attr = ' aria-current="step"' if step.index == opening else ""
        pct = (step.index / total) * 100
        dot_label = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
        dots_html.append(
            f'<button type="button" class="{" ".join(cls)}"'
            f' data-vt-mark="{step.index}"'
            f' aria-label="{dot_label}"'
            f'{cur_attr} style="left:{pct:.4f}%"></button>'
        )

    opening_frame = recording.steps[opening].frame
    plan_payload = {
        "source": recording.source,
        "steps": [
            {
                "index": step.index,
                "lines": list(step.lines),
                "call": step.call,
                "tip": step.short_tip,
            }
            for step in recording.steps
        ],
    }
    safe_json = json.dumps(plan_payload).replace("</", "<\\/")
    version = html.escape(libvt.__version__)
    stage_label = (
        "Walkthrough stage. Use Left and Right arrow keys to step, "
        "Home and End to jump."
    )

    return (
        '<section class="vt-player" data-vt-player data-vt-rest'
        ' aria-label="Interactive libvt terminal walkthrough">'
        '<div class="vt-player__bar">'
        '<div class="vt-player__title-group">'
        '<span class="vt-player__title">Terminal walkthrough</span>'
        f'<span class="vt-player__badge">tested on libvt {version}</span>'
        "</div>"
        '<div class="vt-player__actions">'
        '<button type="button" class="vt-btn vt-btn--text" data-vt-copy'
        ' aria-label="Copy example code">'
        f"{_ICON_COPY}<span data-vt-copy-label>Copy</span>"
        "</button>"
        '<button type="button" class="vt-btn vt-btn--text" data-vt-toggle-preview'
        ' aria-pressed="false">'
        f"{_ICON_PREVIEW}<span data-vt-preview-label>Hide preview</span>"
        "</button>"
        "</div>"
        "</div>"
        f'<div class="vt-player__stage" data-vt-stage tabindex="0"'
        f' aria-label="{stage_label}">'
        '<div class="vt-player__code" data-vt-code>'
        '<div class="vt-code highlight">'
        '<div class="vt-code__pre" data-vt-code-scroll>'
        f"<code>{''.join(code_rows)}</code>"
        "</div></div></div>"
        '<div class="vt-player__side" data-vt-side>'
        '<div class="vt-term" data-vt-term>'
        '<div class="vt-term__chrome">'
        '<div class="vt-term__dots" aria-hidden="true">'
        "<span></span><span></span><span></span></div>"
        f'<span class="vt-term__label">Terminal {recording.rows}x'
        f"{recording.cols}</span>"
        '<div class="vt-term__status">'
        '<span class="vt-term__pill" data-vt-cursor-pill>'
        f"cur ({opening_frame.cursor_row}, {opening_frame.cursor_col})</span>"
        '<span class="vt-term__pill vt-term__pill--sync"'
        " data-vt-sync-pill hidden>SYNC ?2026</span>"
        "</div></div>"
        f'<div class="vt-term__body">{frames_html}</div>'
        "</div>"
        f'<div class="vt-player__captions">{captions_html}</div>'
        f'<ol class="vt-inspector" data-vt-results>{results_html}</ol>'
        "</div></div>"
        '<div class="vt-controls" data-vt-controls>'
        '<div class="vt-controls__transport">'
        '<button type="button" class="vt-btn vt-btn--icon" data-vt-action="play"'
        ' data-state="play" aria-label="Play walkthrough">'
        f"{_ICON_PLAY}{_ICON_PAUSE}{_ICON_REPLAY}</button>"
        '<button type="button" class="vt-btn vt-btn--icon" data-vt-action="back"'
        f' aria-label="Previous step">{_ICON_BACK}</button>'
        '<button type="button" class="vt-btn vt-btn--icon" data-vt-action="forward"'
        f' aria-label="Next step">{_ICON_FORWARD}</button>'
        "</div>"
        '<div class="vt-controls__rail" data-vt-rail>'
        '<div class="vt-controls__track"><div class="vt-controls__line">'
        '<div class="vt-controls__fill" data-vt-fill style="width:0%"></div>'
        f"{''.join(dots_html)}"
        "</div></div>"
        '<div class="vt-controls__tip" data-vt-tip role="tooltip" hidden></div>'
        "</div>"
        '<div class="vt-controls__meta">'
        f'<span class="vt-controls__count" data-vt-count aria-live="polite">'
        f"{opening}/{total}</span>"
        '<button type="button" class="vt-btn vt-btn--icon"'
        ' data-vt-action="fullscreen" aria-label="Toggle full screen">'
        f"{_ICON_FULLSCREEN}</button>"
        "</div></div>"
        f'<script type="application/json" data-vt-plan>{safe_json}</script>'
        "</section>"
    )


class VtPlayerDirective(SphinxDirective):
    """Docutils/MyST directive emitting the tested ``libvt`` front-page player."""

    has_content = False

    def run(self) -> list[nodes.Node]:
        """Execute the demo walkthrough and emit a raw HTML node."""
        recording = build_demo_recording()
        markup = render_player_html(recording)
        return [nodes.raw("", markup, format="html")]


def setup(app: Sphinx) -> ExtensionMetadata:
    """Register the ``vt-player`` directive with Sphinx."""
    app.add_directive("vt-player", VtPlayerDirective)
    return {
        "version": "0.1.0",
        "parallel_read_safe": True,
        "parallel_write_safe": True,
    }
