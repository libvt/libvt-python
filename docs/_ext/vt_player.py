"""Render an interactive, searchable ``libvt`` example player directive.

Registers the ``vt-player`` MyST/docutils directive (``:::{vt-player}``) which
executes the 12-example catalog in :mod:`vt_player_examples` against the live
:mod:`libvt` package at build time and emits progressive-enhancement HTML
paired with ``vt-player.css`` and ``vt-player.js``.
"""

from __future__ import annotations

import functools
import html
import json
import os
import pathlib
import typing as t
import zlib

from docutils import nodes
from pygments import highlight
from pygments.formatters.html import HtmlFormatter
from pygments.lexers.python import PythonLexer
from sphinx.util.docutils import SphinxDirective

from docs._ext.vt_player_examples import (
    DemoExample,
    DemoStep,
    RenderedCell,
    TerminalFrame,
    build_demo_catalog,
    build_demo_recording,
)

if t.TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.util.typing import ExtensionMetadata

__all__ = [
    "DemoExample",
    "DemoStep",
    "RenderedCell",
    "TerminalFrame",
    "VtPlayerDirective",
    "build_demo_catalog",
    "build_demo_recording",
    "render_catalog_html",
    "render_player_html",
    "setup",
]

_SVG_ATTRS = (
    'viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"'
)
_ICON_CARET = (
    f'<svg class="vt-picker__caret" width="12" height="12" '
    f'stroke-width="1.6" {_SVG_ATTRS}><path d="m4 6 4 4 4-4"/></svg>'
)
_ICON_SEARCH = (
    '<svg class="vt-picker__search-icon" viewBox="0 0 16 16" width="14" '
    'height="14" fill="none" stroke="currentColor" stroke-width="1.5" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3.5 3.5"/></svg>'
)
_ICON_CLOSE = (
    f'<svg class="vt-icon" width="14" height="14" stroke-width="1.7" '
    f'{_SVG_ATTRS}><path d="M4 4l8 8M12 4l-8 8"/></svg>'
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
    inspect_set = set(frame.inspect_cells)
    rows_html: list[str] = []
    for r, row in enumerate(frame.grid):
        cells_html: list[str] = []
        col = 0
        for cell in row:
            cls = ["vt-cell", *cell.classes]
            if (
                frame.cursor_visible
                and frame.cursor_row == r
                and frame.cursor_col == col
            ):
                cls.append("is-cursor")
            if (r, col) in inspect_set:
                cls.append("is-inspected")
            if cell.hyperlink:
                cls.append("is-link")
            style_attr = (
                f' style="{html.escape(cell.style_css, quote=True)}"'
                if cell.style_css
                else ""
            )
            class_attr = " ".join(cls)
            text_html = html.escape(cell.text)
            if cell.hyperlink:
                href_attr = html.escape(cell.hyperlink, quote=True)
                cells_html.append(
                    f'<a class="{class_attr}" href="{href_attr}" target="_blank"'
                    f' rel="noopener noreferrer" title="{href_attr}"{style_attr}>'
                    f"{text_html}</a>"
                )
            else:
                cells_html.append(
                    f'<span class="{class_attr}"{style_attr}>{text_html}</span>'
                )
            col += cell.span
        rows_html.append(f'<div class="vt-term__row">{"".join(cells_html)}</div>')

    aria_text = " | ".join(line for line in frame.lines if line) or "Empty terminal"
    sync_flag = "true" if frame.sync_active else "false"
    return (
        f'<div class="vt-term__frame" data-vt-frame="{frame.step}"'
        f' data-size="{frame.rows}x{frame.cols}"'
        f' data-cursor="({frame.cursor_row}, {frame.cursor_col})"'
        f' data-sync="{sync_flag}"'
        f' style="--vt-cols:{frame.cols}"'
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
        "</div>"
        f'<div class="vt-inspector__json highlight"><code>{code_html}</code></div>'
        f"{trace_html}"
        "</li>"
    )


def _serialize_frame_json(frame: TerminalFrame) -> dict[str, object]:
    """Serialize *frame* compactly for client-side switching."""
    inspect_set = set(frame.inspect_cells)
    grid_rows: list[list[str | list[object]]] = []
    for r, row in enumerate(frame.grid):
        out_row: list[str | list[object]] = []
        col = 0
        for cell in row:
            cls = list(cell.classes)
            if (
                frame.cursor_visible
                and frame.cursor_row == r
                and frame.cursor_col == col
            ):
                cls.append("is-cursor")
            if (r, col) in inspect_set:
                cls.append("is-inspected")
            if cell.hyperlink:
                cls.append("is-link")
                out_row.append(
                    [
                        cell.text,
                        cell.style_css,
                        " ".join(cls),
                        cell.span,
                        cell.hyperlink,
                    ]
                )
            elif not cell.style_css and not cls and cell.span == 1:
                out_row.append(cell.text)
            else:
                out_row.append([cell.text, cell.style_css, " ".join(cls), cell.span])
            col += cell.span
        grid_rows.append(out_row)

    aria_text = " | ".join(line for line in frame.lines if line) or "Empty terminal"
    return {
        "step": frame.step,
        "rows": frame.rows,
        "cols": frame.cols,
        "cursor": [frame.cursor_row, frame.cursor_col],
        "sync": frame.sync_active,
        "aria": aria_text,
        "grid": grid_rows,
    }


def _serialize_example_json(example: DemoExample) -> dict[str, object]:
    """Serialize *example* for client-side example switching."""
    code_lines = _highlight_python_lines(example.source)
    steps_payload: list[dict[str, object]] = []
    for step in example.steps:
        result_html = highlight(
            step.result_json, PythonLexer(), HtmlFormatter(nowrap=True)
        )
        steps_payload.append(
            {
                "index": step.index,
                "lines": list(step.lines),
                "call": step.call,
                "returnType": step.return_type,
                "tip": step.short_tip,
                "caption": step.caption,
                "resultHtml": result_html,
                "trace": [list(item) for item in step.vt_trace],
                "frame": _serialize_frame_json(step.frame),
            }
        )
    return {
        "id": example.id,
        "title": example.title,
        "category": example.category,
        "summary": example.summary,
        "icon": example.icon,
        "source": example.source,
        "rows": example.rows,
        "cols": example.cols,
        "codeLines": code_lines,
        "steps": steps_payload,
    }


def _render_picker_html(examples: tuple[DemoExample, ...], default: DemoExample) -> str:
    """Render the searchable dropdown example picker in the player top bar."""
    options_html: list[str] = []
    for ex in examples:
        selected = ex.id == default.id
        sel_attr = "true" if selected else "false"
        search_text = html.escape(
            f"{ex.title} {ex.category} {ex.summary} {ex.keywords}".lower(),
            quote=True,
        )
        check_hidden = "" if selected else " hidden"
        options_html.append(
            '<button type="button" class="vt-picker__option" role="option"'
            f' data-vt-example-opt="{html.escape(ex.id, quote=True)}"'
            f' data-search="{search_text}"'
            f' aria-selected="{sel_attr}">'
            f'<span class="vt-picker__opt-icon" aria-hidden="true">{ex.icon}</span>'
            '<span class="vt-picker__opt-text">'
            '<span class="vt-picker__opt-top">'
            f'<span class="vt-picker__opt-name">{html.escape(ex.title)}</span>'
            f'<span class="vt-picker__opt-cat">{html.escape(ex.category)}</span>'
            "</span>"
            f'<small class="vt-picker__opt-sum">{html.escape(ex.summary)}</small>'
            "</span>"
            f'<span class="vt-picker__check" aria-hidden="true"{check_hidden}>'
            "✓</span>"
            "</button>"
        )

    total_count = len(examples)
    return (
        '<div class="vt-picker-wrap">'
        '<details class="vt-picker" data-vt-picker>'
        '<summary class="vt-picker__trigger"'
        f' aria-label="Example: {html.escape(default.title, quote=True)}">'
        f'<span class="vt-picker__trigger-icon" data-vt-picker-icon>'
        f"{default.icon}</span>"
        f'<span class="vt-picker__trigger-title" data-vt-picker-title>'
        f"{html.escape(default.title)}</span>"
        f"{_ICON_CARET}"
        "</summary>"
        '<div class="vt-picker__panel" data-vt-picker-panel>'
        '<div class="vt-picker__head">'
        '<span class="vt-picker__heading">Choose an example</span>'
        f'<span class="vt-picker__count" data-vt-picker-count>'
        f"{total_count}</span>"
        '<button type="button" class="vt-picker__close" data-vt-picker-close'
        f' aria-label="Close example picker">{_ICON_CLOSE}</button>'
        "</div>"
        '<div class="vt-picker__search">'
        f"{_ICON_SEARCH}"
        '<input type="search" class="vt-picker__input" data-vt-picker-input'
        ' placeholder="Find an example..." aria-label="Find an example"'
        ' autocomplete="off" spellcheck="false">'
        "</div>"
        '<div class="vt-picker__list" role="listbox" aria-label="Examples">'
        f"{''.join(options_html)}"
        "</div>"
        '<p class="vt-picker__empty" data-vt-picker-empty hidden>'
        "No matching examples.</p>"
        "</div>"
        "</details>"
        '<button type="button" class="vt-reroll"'
        ' data-vt-random aria-label="Pick a random example"'
        ' title="Pick a random example">'
        '<span class="vt-reroll__die" aria-hidden="true">🎲</span>'
        "</button>"
        '<div class="vt-picker__scrim" data-vt-picker-scrim hidden></div>'
        "</div>"
    )


def _render_code_rail_html(steps: tuple[DemoStep, ...]) -> str:
    """Render border-edge step bead buttons aligned to code start lines."""
    steps_by_start: dict[int, list[DemoStep]] = {}
    for step in steps:
        if step.index > 0 and step.lines[0] > 0:
            steps_by_start.setdefault(step.lines[0], []).append(step)

    rail_parts: list[str] = []
    for line_no, group in steps_by_start.items():
        if len(group) == 1:
            step = group[0]
            tip_attr = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
            rail_parts.append(
                '<button type="button" class="vt-code__step"'
                f' data-vt-step-btn="{step.index}"'
                f' data-vt-n="{step.index}"'
                f' data-vt-line="{line_no}"'
                f' aria-label="{tip_attr}"></button>'
            )
        else:
            btns: list[str] = []
            for step in group:
                tip_attr = html.escape(
                    f"Step {step.index}: {step.short_tip}", quote=True
                )
                btns.append(
                    '<button type="button" class="vt-code__step"'
                    f' data-vt-step-btn="{step.index}"'
                    f' data-vt-n="{step.index}"'
                    f' data-vt-line="{line_no}"'
                    " data-shared"
                    f' aria-label="{tip_attr}"></button>'
                )
            rail_parts.append(
                f'<div class="vt-code__step-group" data-vt-line="{line_no}"'
                f' data-shared-count="{len(group)}">'
                f"{''.join(btns)}</div>"
            )
    return "".join(rail_parts)


def render_catalog_html(examples: tuple[DemoExample, ...]) -> str:
    """Build complete progressive-enhancement HTML for the multi-example player."""
    default = examples[0]
    total = len(default.steps) - 1
    opening = total
    steps_by_line: dict[int, list[int]] = {}
    for step in default.steps:
        if step.index > 0 and step.lines[0] > 0:
            for line_no in range(step.lines[0], step.lines[1] + 1):
                steps_by_line.setdefault(line_no, []).append(step.index)
    highlighted_lines = _highlight_python_lines(default.source)
    rail_html = _render_code_rail_html(default.steps)

    code_rows: list[str] = []
    for line_no, line_html in enumerate(highlighted_lines, start=1):
        line_steps = steps_by_line.get(line_no)
        step_attr = (
            f' data-vt-line-step="{",".join(str(idx) for idx in line_steps)}"'
            if line_steps
            else ""
        )
        inner = line_html or "&nbsp;"
        code_rows.append(
            f'<div class="vt-code__line" data-vt-line="{line_no}"{step_attr}>'
            f'<span class="vt-code__src">{inner}</span>'
            "</div>"
        )

    frames_html = "".join(
        _render_frame_html(step.frame, opening=opening) for step in default.steps
    )
    captions_html = "".join(
        f'<p class="vt-player__caption" data-vt-caption="{step.index}"'
        f"{'' if step.index == opening else ' data-off'}>"
        f"{html.escape(step.caption)}</p>"
        for step in default.steps
    )
    results_html = "".join(
        _render_inspector_html(step, opening=opening) for step in default.steps
    )

    dots_html: list[str] = []
    for step in default.steps:
        cls = ["vt-controls__dot"]
        if step.index < opening:
            cls.append("is-done")
        elif step.index == opening:
            cls.append("is-rest")
        cur_attr = ' aria-current="step"' if step.index == opening else ""
        pct = (step.index / total) * 100 if total > 0 else 0.0
        dot_label = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
        dots_html.append(
            f'<button type="button" class="{" ".join(cls)}"'
            f' data-vt-mark="{step.index}"'
            f' aria-label="{dot_label}"'
            f'{cur_attr} style="left:{pct:.4f}%"></button>'
        )

    opening_frame = default.steps[opening].frame
    sync_hidden = "" if opening_frame.sync_active else " hidden"
    fill_pct = "100%" if total > 0 else "0%"
    catalog_payload = {
        "defaultId": default.id,
        "examples": [_serialize_example_json(ex) for ex in examples],
    }
    safe_json = json.dumps(catalog_payload, separators=(",", ":")).replace("</", "<\\/")
    stage_label = (
        "Walkthrough stage. Use Left and Right arrow keys to step, "
        "Home and End to jump."
    )
    picker_html = _render_picker_html(examples, default)

    return (
        '<section class="vt-player" data-vt-player data-vt-rest'
        ' aria-label="Interactive libvt examples player">'
        '<div class="vt-player__bar">'
        f"{picker_html}"
        '<div class="vt-player__actions">'
        '<button type="button" class="vt-btn vt-btn--text" data-vt-copy'
        ' aria-label="Copy example code">'
        f"{_ICON_COPY}<span data-vt-copy-label>Copy</span>"
        "</button>"
        '<button type="button" class="vt-btn vt-btn--text" data-vt-toggle-preview'
        ' aria-pressed="false">'
        f"{_ICON_PREVIEW}"
        '<span class="vt-btn__label-slot">'
        '<span class="vt-btn__sizer" aria-hidden="true">Show preview</span>'
        '<span class="vt-btn__sizer" aria-hidden="true">Hide preview</span>'
        "<span data-vt-preview-label>Hide preview</span>"
        "</span>"
        "</button>"
        "</div>"
        "</div>"
        f'<div class="vt-player__stage" data-vt-stage tabindex="0"'
        f' aria-label="{stage_label}">'
        '<div class="vt-player__code" data-vt-code>'
        '<div class="vt-code highlight">'
        '<div class="vt-code__rail" data-vt-code-rail>'
        f'<div class="vt-code__rail-in" data-vt-code-rail-in>{rail_html}</div>'
        "</div>"
        '<div class="vt-code__pre" data-vt-code-scroll>'
        f"<code data-vt-code-body>{''.join(code_rows)}</code>"
        "</div></div></div>"
        '<div class="vt-player__side" data-vt-side>'
        '<div class="vt-term" data-vt-term>'
        '<div class="vt-term__chrome">'
        '<div class="vt-term__dots" aria-hidden="true">'
        "<span></span><span></span><span></span></div>"
        '<span class="vt-term__label" data-vt-term-label>'
        f"Terminal {opening_frame.rows}x{opening_frame.cols}</span>"
        '<div class="vt-term__status">'
        '<span class="vt-term__pill" data-vt-cursor-pill>'
        f"cur ({opening_frame.cursor_row}, {opening_frame.cursor_col})</span>"
        '<span class="vt-term__pill vt-term__pill--sync"'
        f" data-vt-sync-pill{sync_hidden}>SYNC ?2026</span>"
        "</div></div>"
        f'<div class="vt-term__body" data-vt-frames>{frames_html}</div>'
        "</div>"
        f'<div class="vt-player__captions" data-vt-captions>{captions_html}</div>'
        f'<ol class="vt-inspector" data-vt-results>{results_html}</ol>'
        "</div></div>"
        '<div class="vt-controls" data-vt-controls>'
        '<div class="vt-controls__transport">'
        '<button type="button" class="vt-btn vt-btn--play" data-vt-action="play"'
        ' data-state="play" aria-label="Play walkthrough">'
        f"{_ICON_PLAY}{_ICON_PAUSE}{_ICON_REPLAY}"
        '<span class="vt-btn__label-slot">'
        '<span class="vt-btn__sizer" aria-hidden="true">Replay</span>'
        "<span data-vt-play-label>Play</span>"
        "</span>"
        "</button>"
        '<button type="button" class="vt-btn vt-btn--icon" data-vt-action="back"'
        f' aria-label="Previous step">{_ICON_BACK}</button>'
        '<button type="button" class="vt-btn vt-btn--icon" data-vt-action="forward"'
        f' aria-label="Next step">{_ICON_FORWARD}</button>'
        "</div>"
        '<div class="vt-controls__rail" data-vt-rail>'
        '<div class="vt-controls__track"><div class="vt-controls__line">'
        f'<div class="vt-controls__fill" data-vt-fill style="width:{fill_pct}"></div>'
        f'<div class="vt-controls__dots" data-vt-dots>{"".join(dots_html)}</div>'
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
        f'<script type="application/json" data-vt-catalog>{safe_json}</script>'
        '<span class="vt-player__end" hidden></span>'
        "</section>"
    )


def render_player_html(recording: DemoExample) -> str:
    """Render a single *recording* or full catalog around it."""
    return render_catalog_html((recording,))


class VtPlayerDirective(SphinxDirective):
    """Docutils/MyST directive emitting the searchable ``libvt`` example player."""

    has_content = False

    def run(self) -> list[nodes.Node]:
        """Execute the catalog examples and emit a raw HTML node."""
        examples = build_demo_catalog()
        markup = render_catalog_html(examples)
        return [nodes.raw("", markup, format="html")]


@functools.lru_cache(maxsize=1)
def _cached_non_default_ids() -> tuple[str, ...]:
    """Return all non-default example identifiers, cached per Sphinx build."""
    examples = build_demo_catalog()
    return tuple(ex.id for ex in examples[1:])


_PLAYER_END_SENTINEL = '<span class="vt-player__end" hidden></span></section>'
_PLAYER_JS_ASSET = "_static/js/vt-player.js"


def _vt_player_js_url(app: Sphinx, context: dict[str, t.Any]) -> str:
    """Resolve the cache-busted ``vt-player.js`` URL for *context*."""
    pathto = context.get("pathto")
    base_url = pathto(_PLAYER_JS_ASSET, 1) if callable(pathto) else _PLAYER_JS_ASSET
    srcdir = getattr(app, "srcdir", None)
    if srcdir is not None and "?" not in base_url:
        js_path = pathlib.Path(os.fspath(srcdir)) / _PLAYER_JS_ASSET
        if js_path.is_file():
            content = js_path.read_bytes().translate(None, b"\r")
            if content:
                return f"{base_url}?v={zlib.crc32(content):08x}"
    return base_url


def _inject_player_no_flicker(
    app: Sphinx,
    pagename: str,
    templatename: str,
    context: dict[str, t.Any],
    doctree: object,
) -> None:
    """Prevent layout shift and flash of default example on player pages.

    Injects a synchronous ``<style>``, ``<link rel="preload" as="script">``, and
    ``<script data-cfasync="false">`` trio into ``metatags`` when the current page
    embeds ``:::{vt-player}:::`` so:

    - ``data-vt-player-page`` sets the wide ``.content`` width before ``<body>``
      is parsed, avoiding streaming reflow when ``<section class="vt-player">``
      arrives later in the document;
    - ``data-vt-preview-hidden`` mirrors stored preview preferences before first
      paint so ``.vt-player__side`` does not flash open and collapse;
    - ``data-vt-example-pending`` hides ``.vt-player`` (preserving reserved box
      dimensions without showing an empty border) while a non-default
      ``?example=<id>`` query hydrates;
    - ``vt-player.js`` is preloaded in ``<head>`` and executed immediately after
      the player sentinel closes so deep links hydrate before waiting for trailing
      ``defer`` scripts at the end of ``<body>``.
    """
    if doctree is None or not isinstance(doctree, nodes.Node):
        return
    if not any(
        "data-vt-player" in node.astext() for node in doctree.findall(nodes.raw)
    ):
        return

    vt_js_url = _vt_player_js_url(app, context)
    vt_js_attr = html.escape(vt_js_url, quote=True)
    ids_json = json.dumps(list(_cached_non_default_ids()), separators=(",", ":"))
    snippet = (
        f'<link rel="preload" as="script" href="{vt_js_attr}" fetchpriority="high">'
        "<style>"
        "html[data-vt-player-page] .content{max-width:68rem;flex:1 1 68rem}"
        "@media (max-width:42rem){html[data-vt-player-page] .content"
        "{padding-inline:.75rem}}"
        "html[data-vt-preview-hidden] .vt-player:not([data-vt-live]) "
        ".vt-player__side{display:none}"
        "html[data-vt-example-pending] .vt-player:not([data-vt-live])"
        "{visibility:hidden}"
        ".vt-player:not(:has(.vt-player__end)){visibility:hidden}"
        "</style>"
        '<script data-cfasync="false">(function(){'
        "var d=document.documentElement;"
        'd.setAttribute("data-vt-player-page","");'
        "try{"
        'if(localStorage.getItem("libvt-docs.player-preview-hidden")==="1"){'
        'd.setAttribute("data-vt-preview-hidden","");}'
        "}catch(_e){}"
        "try{"
        f"var ids={ids_json};"
        'var q=new URLSearchParams(location.search).get("example");'
        "if(q&&ids.indexOf(q)!==-1){"
        'd.setAttribute("data-vt-example-pending","");'
        'window.addEventListener("load",function(){'
        'd.removeAttribute("data-vt-example-pending");'
        "},{once:true});}"
        "}catch(_e){}"
        "})();</script>"
    )
    context["metatags"] = context.get("metatags", "") + snippet

    body = context.get("body")
    if isinstance(body, str) and _PLAYER_END_SENTINEL in body:
        inline_script = f'<script src="{vt_js_attr}" data-cfasync="false"></script>'
        context["body"] = body.replace(
            _PLAYER_END_SENTINEL, f"{_PLAYER_END_SENTINEL}{inline_script}"
        )
        script_files = context.get("script_files")
        if isinstance(script_files, list):
            context["script_files"] = [
                js
                for js in script_files
                if os.fspath(getattr(js, "filename", js)) != _PLAYER_JS_ASSET
            ]


def setup(app: Sphinx) -> ExtensionMetadata:
    """Register the ``vt-player`` directive with Sphinx."""
    app.add_directive("vt-player", VtPlayerDirective)
    app.connect("html-page-context", _inject_player_no_flicker)
    return {
        "version": "0.2.0",
        "parallel_read_safe": True,
        "parallel_write_safe": True,
    }
