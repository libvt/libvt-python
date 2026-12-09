"""Render the interactive, searchable ``libvt`` example player directive.

Registers the ``vt-player`` MyST/docutils directive (``:::{vt-player}``),
which emits:

- Progressive-enhancement SSR HTML for each page's default example (zero CLS
  and full no-JS fallback across ``terminal``, ``diff``, ``bytes``, and
  ``events`` step views).
- A compact ``<script type="application/json" data-vt-bootstrap>`` payload
  carrying the tiny manifest index and initial example only.
- A shared static container under ``_vt_examples/`` (``schema.v1.json``,
  ``manifest.json``, and content-hashed ``items/<id>[--<variant>].<hash8>.json``)
  written once per Sphinx build and lazily fetched by ``vt-player.js``.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import html
import json
import os
import pathlib
import re
import types
import typing as t
import zlib
from collections.abc import Callable, Mapping

from docutils import nodes
from docutils.parsers.rst import directives
from sphinx.util.docutils import SphinxDirective

from docs._ext.vt_player_runner import (
    CompiledStoreItem,
    compile_all,
    compile_variant,
    discover_example_specs,
    highlight_json_inline,
    highlight_python_lines,
    variant_requirements_met,
    write_static_store,
)
from docs._ext.vt_player_schema import (
    DemoExample,
    DemoStep,
    RenderedCell,
    SigRefRun,
    TerminalFrame,
    validate_example_payload_dict,
    validate_manifest_dict,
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
    "render_player_from_bootstrap",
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
    f'<svg class="vt-icon vt-icon--expand" width="15" height="15" stroke-width="1.5" '
    f"{_SVG_ATTRS}>"
    '<path d="M6 2.5H2.5V6M10 2.5h3.5V6M6 13.5H2.5V10M10 13.5h3.5V10"/></svg>'
)
_ICON_COMPRESS = (
    f'<svg class="vt-icon vt-icon--compress" width="15" height="15" stroke-width="1.5" '
    f"{_SVG_ATTRS}>"
    '<path d="M2.5 6H6V2.5M13.5 6H10V2.5M2.5 10H6v3.5M13.5 10H10v3.5"/></svg>'
)
_ICON_SHUFFLE = (
    f'<svg class="vt-icon" width="14" height="14" stroke-width="1.5" {_SVG_ATTRS}>'
    '<path d="M2 4.5h2.4c1 0 1.7.5 2.4 1.5l2.4 3.5c.7 1 1.4 1.5 2.4 1.5H14"/>'
    '<path d="M11.8 9l2.2 2-2.2 2"/>'
    '<path d="M2 11.5h2.4c1 0 1.7-.5 2.4-1.5l.6-.9m1.8-2.7c.7-1 1.4-1.4 2.4-1.4H14"/>'
    '<path d="M11.8 3l2.2 2-2.2 2"/></svg>'
)


_ICON_RECIPE = (
    f'<svg class="vt-icon" width="14" height="14" stroke-width="1.5" {_SVG_ATTRS}>'
    '<path d="M3 2.5h7.5l2.5 2.5v8.5H3z"/>'
    '<path d="M10.5 2.5v2.5H13M5.5 8h5M5.5 10.5h3.5"/></svg>'
)


def _render_terminal_grid_html(frame: TerminalFrame) -> str:
    """Render the CSS Grid cells and optional graphics overlays of *frame*."""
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

    under_html = ""
    over_html = ""
    legend_html = ""
    if frame.graphics:
        under_items: list[tuple[int, int, str]] = []
        over_items: list[tuple[int, int, str]] = []
        legend_items: list[str] = []
        total_r = max(1, frame.rows)
        total_c = max(1, frame.cols)
        for idx, gfx in enumerate(frame.graphics):
            left_pct = (gfx.col / total_c) * 100.0
            top_pct = (gfx.row / total_r) * 100.0
            width_pct = (gfx.cols / total_c) * 100.0
            height_pct = (gfx.rows / total_r) * 100.0
            proto_upper = gfx.protocol.upper()
            tag_raw = gfx.label or f"#{gfx.placement_id} {proto_upper}"
            tag = html.escape(tag_raw)
            title_attr = html.escape(
                f"{tag_raw} \u00b7 {gfx.rows}\u00d7{gfx.cols} @({gfx.row},{gfx.col})",
                quote=True,
            )
            if gfx.cols >= 6:
                box_tag_text = tag_raw
            elif gfx.cols >= 3:
                id_match = re.match(r"^(#\d+)\b", tag_raw.strip())
                box_tag_text = id_match.group(1) if id_match else f"#{gfx.placement_id}"
            else:
                box_tag_text = ""
            img_src = html.escape(gfx.image_data_uri, quote=True)
            img_offset_style = ""
            if gfx.offset_x_pct or gfx.offset_y_pct:
                img_offset_style = (
                    f' style="transform:translate('
                    f'{gfx.offset_x_pct:.4f}%,{gfx.offset_y_pct:.4f}%)"'
                )
            img_html = (
                f'<img class="vt-gfx-img" src="{img_src}" alt=""'
                f' decoding="async"{img_offset_style}>'
                if gfx.image_data_uri
                else ""
            )
            tag_html = (
                f'<span class="vt-gfx-box__tag">{html.escape(box_tag_text)}</span>'
                if box_tag_text
                else ""
            )
            z_style = f";z-index:{gfx.z_index}" if gfx.z_index else ""
            w_attr = f' data-gfx-width-px="{gfx.width_px}"' if gfx.width_px else ""
            h_attr = f' data-gfx-height-px="{gfx.height_px}"' if gfx.height_px else ""
            box_html = (
                f'<div class="vt-gfx-box vt-gfx-box--{gfx.protocol}"'
                f' data-gfx-idx="{idx}"'
                f' data-gfx-protocol="{gfx.protocol}"'
                f' data-gfx-z-index="{gfx.z_index}"'
                f' data-gfx-row="{gfx.row}"'
                f' data-gfx-col="{gfx.col}"'
                f' data-gfx-rows="{gfx.rows}"'
                f' data-gfx-cols="{gfx.cols}"'
                f"{w_attr}{h_attr}"
                f' title="{title_attr}"'
                f' style="left:{left_pct:.4f}%;top:{top_pct:.4f}%;'
                f'width:{width_pct:.4f}%;height:{height_pct:.4f}%{z_style}">'
                f"{img_html}{tag_html}</div>"
            )
            if gfx.z_index < 0:
                under_items.append((gfx.z_index, idx, box_html))
            else:
                over_items.append((gfx.z_index, idx, box_html))
            legend_items.append(
                f'<span class="vt-gfx-legend__item'
                f' vt-gfx-legend__item--{gfx.protocol}"'
                f' data-gfx-idx="{idx}" tabindex="0">'
                '<span class="vt-gfx-legend__swatch" aria-hidden="true"></span>'
                '<span class="vt-gfx-legend__text">'
                f"{tag} \u00b7 {gfx.rows}\u00d7{gfx.cols} @({gfx.row},{gfx.col})"
                "</span></span>"
            )
        if under_items:
            under_items.sort(key=lambda item: (item[0], item[1]))
            under_html = (
                '<div class="vt-gfx-layer vt-gfx-layer--under" aria-hidden="true">'
                f"{''.join(item[2] for item in under_items)}</div>"
            )
        if over_items:
            over_items.sort(key=lambda item: (item[0], item[1]))
            over_html = (
                '<div class="vt-gfx-layer" aria-hidden="true">'
                f"{''.join(item[2] for item in over_items)}</div>"
            )
        mode_buttons = "".join(
            f'<button type="button" class="vt-gfx-modes__btn"'
            f' data-gfx-mode-btn="{mode_key}"'
            f' aria-pressed="{"true" if mode_key == "both" else "false"}">'
            f"{mode_label}</button>"
            for mode_key, mode_label in (
                ("pixels", "Pixels"),
                ("both", "Both"),
                ("bounds", "Bounds"),
            )
        )
        modes_html = (
            '<div class="vt-gfx-modes" role="group" aria-label="Graphics overlay mode">'
            f"{mode_buttons}</div>"
        )
        legend_html = (
            '<div class="vt-gfx-legend">'
            f'<div class="vt-gfx-legend__items">{"".join(legend_items)}</div>'
            f"{modes_html}"
            '<div class="vt-gfx-probe" data-gfx-probe hidden>'
            '<span class="vt-gfx-probe__swatch" data-gfx-probe-swatch'
            ' aria-hidden="true"></span>'
            '<span class="vt-gfx-probe__text" data-gfx-probe-text></span>'
            "</div></div>"
        )

    return (
        f'<div class="vt-term__grid" style="--vt-cols:{frame.cols};'
        f'--vt-rows:{frame.rows}">'
        f'<div class="vt-term__cells">{under_html}{"".join(rows_html)}{over_html}</div>'
        "</div>"
        f"{legend_html}"
    )


def _render_step_view_html(step: DemoStep, *, opening: int) -> str:
    """Render one pre-computed step view (``terminal|diff|bytes|events``)."""
    frame = step.frame
    view = step.view_dict or {}
    kind = str(view.get("kind", "terminal"))
    off_attr = "" if step.index == opening else " data-off"
    sync_flag = "true" if frame.sync_active else "false"

    if kind == "diff":
        b_label = html.escape(str(view.get("beforeLabel", "Before")))
        a_label = html.escape(str(view.get("afterLabel", "After")))
        raw_lines = t.cast("list[dict[str, str]]", view.get("lines", []))
        lines_parts: list[str] = []
        for item in raw_lines:
            kind_cls = html.escape(str(item.get("kind", "ctx")), quote=True)
            line_txt = html.escape(str(item.get("text", "")))
            lines_parts.append(
                f'<span class="vt-diff__line is-{kind_cls}">{line_txt}</span>'
            )
        lines_html = "".join(lines_parts)
        inner_html = (
            '<div class="vt-diff" role="region" aria-label="Visual terminal diff">'
            '<div class="vt-diff__meta">'
            f'<span class="vt-diff__tag is-before">{b_label}</span>'
            '<span class="vt-diff__arrow" aria-hidden="true">&#8594;</span>'
            f'<span class="vt-diff__tag is-after">{a_label}</span>'
            "</div>"
            f'<pre class="vt-diff__lines">{lines_html}</pre>'
            "</div>"
        )
        aria_text = f"Diff {b_label} to {a_label}"
        view_label = "Diff view"
    elif kind == "bytes":
        title = html.escape(str(view.get("title", "Byte stream")))
        chunks = t.cast("list[dict[str, object]]", view.get("chunks", []))
        chunks_parts: list[str] = []
        for ch in chunks:
            ch_label = html.escape(str(ch.get("label", "")))
            ch_hex = html.escape(str(ch.get("hex", "")))
            ch_size = int(t.cast("int", ch.get("size", 0)))
            chunks_parts.append(
                '<div class="vt-bytes__chunk">'
                f'<span class="vt-bytes__label">{ch_label}</span>'
                f'<code class="vt-bytes__hex">{ch_hex}</code>'
                f'<span class="vt-bytes__len">{ch_size}B</span>'
                "</div>"
            )
        chunks_html = "".join(chunks_parts)
        tokens = t.cast("list[list[str]]", view.get("tokens", []))
        tokens_html = ""
        if tokens:
            items = "".join(
                '<li class="vt-bytes__tok">'
                f'<span class="vt-trace__kind">{html.escape(str(tok[0]))}</span>'
                f'<code class="vt-trace__mnem">{html.escape(str(tok[1]))}</code>'
                "</li>"
                for tok in tokens[:12]
            )
            tokens_html = f'<ul class="vt-bytes__tokens">{items}</ul>'
        inner_html = (
            f'<div class="vt-bytes" role="region" aria-label="{title}">'
            f'<div class="vt-bytes__head">{title}</div>'
            f'<div class="vt-bytes__chunks">{chunks_html}</div>'
            f"{tokens_html}"
            "</div>"
        )
        aria_text = str(view.get("title", "Byte stream"))
        view_label = "Bytes view"
    elif kind == "events":
        title = html.escape(str(view.get("title", "Events")))
        items = t.cast("list[dict[str, object]]", view.get("items", []))
        items_parts: list[str] = []
        for it in items:
            ev_kind = html.escape(str(it.get("kind", "")))
            ev_badge = html.escape(str(it.get("badge", "")))
            ev_detail = html.escape(str(it.get("detail", "")))
            items_parts.append(
                '<li class="vt-events__item">'
                '<div class="vt-events__top">'
                f'<span class="vt-events__kind">{ev_kind}</span>'
                f'<span class="vt-events__badge">{ev_badge}</span>'
                "</div>"
                f'<div class="vt-events__detail">{ev_detail}</div>'
                "</li>"
            )
        items_html = "".join(items_parts)
        inner_html = (
            f'<div class="vt-events" role="region" aria-label="{title}">'
            f'<div class="vt-events__head">{title}</div>'
            f'<ul class="vt-events__list">{items_html}</ul>'
            "</div>"
        )
        aria_text = str(view.get("title", "Events"))
        view_label = "Events view"
    else:
        inner_html = _render_terminal_grid_html(frame)
        aria_text = " | ".join(line for line in frame.lines if line) or "Empty terminal"
        view_label = f"Terminal {frame.rows}\u00d7{frame.cols}"

    role_desc = ' aria-roledescription="terminal output"' if kind == "terminal" else ""
    gfx_mode_attr = (
        ' data-gfx-mode="both"' if kind == "terminal" and frame.graphics else ""
    )
    return (
        f'<div class="vt-term__frame" data-vt-frame="{frame.step}"'
        f' data-view-kind="{html.escape(kind, quote=True)}"'
        f' data-view-label="{html.escape(view_label, quote=True)}"'
        f' data-size="{frame.rows}x{frame.cols}"'
        f' data-cursor="({frame.cursor_row}, {frame.cursor_col})"'
        f' data-sync="{sync_flag}"'
        f"{gfx_mode_attr}"
        f' style="--vt-cols:{frame.cols};--vt-rows:{frame.rows}"'
        f' role="region"{role_desc} aria-label="{html.escape(aria_text, quote=True)}"'
        f"{off_attr}>"
        f"{inner_html}"
        "</div>"
    )


def _render_sig_runs_html(
    runs: t.Sequence[SigRefRun],
    fallback: str,
    *,
    doc_prefix: str = "",
) -> str:
    """Render clickable Sphinx autodoc/intersphinx links inside a signature."""
    if not runs:
        return html.escape(fallback)
    parts: list[str] = []
    for item in runs:
        if isinstance(item, str):
            parts.append(html.escape(item))
            continue
        text, href, title = item
        is_ext = href.startswith(("http://", "https://"))
        resolved_href = href if is_ext else f"{doc_prefix}{href}"
        cls = "vt-sig-link is-external" if is_ext else "vt-sig-link"
        title_attr = f' title="{html.escape(title, quote=True)}"' if title else ""
        ext_attrs = ' target="_blank" rel="noopener noreferrer"' if is_ext else ""
        parts.append(
            f'<a class="{cls}" href="{html.escape(resolved_href, quote=True)}"'
            f"{title_attr}{ext_attrs}>{html.escape(text)}</a>"
        )
    return "".join(parts)


def _render_inspector_html(
    step: DemoStep,
    *,
    opening: int,
    doc_prefix: str = "",
    total_steps: int = 2,
) -> str:
    """Render the inspector card for *step*."""
    off_attr = "" if step.index == opening else " data-off"
    aria_cur = ' aria-current="step"' if step.index == opening else ""
    stripped_json = step.result_json.strip()
    is_empty_init = step.index == 0 and stripped_json in ("{}", '{"ready": false}')
    if is_empty_init:
        empty_msg = (
            "Initial state \u2014 toggle Result to inspect output."
            if total_steps == 1
            else "Initial state \u2014 press Play or select a step."
        )
        body_html = f'<p class="vt-inspector__empty">{empty_msg}</p>'
    else:
        code_html = highlight_json_inline(step.result_json)
        body_html = (
            f'<div class="vt-inspector__json highlight"><code>{code_html}</code></div>'
        )
    call_html = _render_sig_runs_html(step.call_refs, step.call, doc_prefix=doc_prefix)
    return_html = _render_sig_runs_html(
        step.return_type_refs, step.return_type, doc_prefix=doc_prefix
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
            f"<summary><code>explain()</code> \u00b7 {n_tokens} tokens</summary>"
            f'<ol class="vt-trace__list">{items}</ol>'
            "</details>"
        )

    return (
        f'<li class="vt-inspector__item" data-vt-result="{step.index}"'
        f"{off_attr}{aria_cur}>"
        '<div class="vt-inspector__head">'
        '<div class="vt-inspector__sig">'
        f"<code>{call_html}</code>"
        '<span class="vt-inspector__arrow" aria-hidden="true">&#8594;</span>'
        f'<code class="vt-inspector__type">{return_html}</code>'
        "</div>"
        "</div>"
        f"{body_html}"
        f"{trace_html}"
        "</li>"
    )


def _render_picker_from_manifest(
    manifest: dict[str, object],
    default_id: str,
) -> str:
    """Render the searchable dropdown example picker from *manifest*."""
    from docs._ext.vt_examples import recipe_search_text

    icons = t.cast("dict[str, str]", manifest["icons"])
    entries = t.cast("list[dict[str, object]]", manifest["examples"])
    default_entry = next(
        (ex for ex in entries if ex["id"] == default_id),
        entries[0],
    )

    grouped_entries: dict[str, list[dict[str, object]]] = {}
    for ex in entries:
        cat = str(ex["category"])
        grouped_entries.setdefault(cat, []).append(ex)

    groups_html: list[str] = []
    for cat, cat_entries in grouped_entries.items():
        options_html: list[str] = []
        for ex in cat_entries:
            ex_id = str(ex["id"])
            title = str(ex["title"])
            primary_mod = str(ex["primaryModule"])
            mods = [str(m) for m in t.cast("list[object]", ex["modules"])]
            summary = str(ex["summary"])
            keywords = " ".join(
                str(k) for k in t.cast("list[object]", ex.get("keywords", []))
            )
            selected = ex_id == default_id
            sel_attr = "true" if selected else "false"
            search_text = recipe_search_text(
                ex_id,
                title,
                cat,
                str(ex.get("navTitle", "")),
                str(ex.get("recipeTitle", "")),
                str(ex.get("topic", "")),
                primary_mod,
                *mods,
                summary,
                keywords,
            )
            check_hidden = "" if selected else " hidden"
            opt_id = html.escape(f"vt-opt-{ex_id}", quote=True)
            options_html.append(
                f'<button type="button" id="{opt_id}" class="vt-picker__option"'
                ' role="option"'
                f' data-vt-example-opt="{html.escape(ex_id, quote=True)}"'
                f' data-search="{search_text}"'
                f' aria-selected="{sel_attr}">'
                '<span class="vt-picker__opt-text">'
                '<span class="vt-picker__opt-top">'
                f'<span class="vt-picker__opt-name">{html.escape(title)}</span>'
                f'<code class="vt-picker__opt-mod">{html.escape(primary_mod)}</code>'
                f'<span class="vt-picker__check" aria-hidden="true"{check_hidden}>'
                "\u2713</span>"
                "</span>"
                f'<small class="vt-picker__opt-sum">{html.escape(summary)}</small>'
                "</span>"
                "</button>"
            )
        groups_html.append(
            '<div class="vt-picker__group" data-vt-picker-group>'
            f'<div class="vt-picker__group-label">{html.escape(cat)}</div>'
            f"{''.join(options_html)}"
            "</div>"
        )

    total_count = len(entries)
    def_title = str(default_entry["title"])
    def_mod = str(default_entry["primaryModule"])
    def_icon = icons.get(str(default_entry["icon"]), "")
    sizer_titles: list[str] = []
    for entry in sorted(entries, key=lambda e: len(str(e["title"])), reverse=True):
        title_str = str(entry["title"])
        if title_str not in sizer_titles:
            sizer_titles.append(title_str)
        if len(sizer_titles) >= 3:
            break
    sizers_html = "".join(
        '<span class="vt-picker__trigger-sizer" aria-hidden="true">'
        f"{html.escape(title_str)}</span>"
        for title_str in sizer_titles
    )
    return (
        '<div class="vt-picker-wrap">'
        '<details class="vt-picker" data-vt-picker>'
        '<summary class="vt-picker__trigger"'
        f' aria-label="Example: {html.escape(def_title, quote=True)}">'
        f'<span class="vt-picker__trigger-icon" data-vt-picker-icon>'
        f"{def_icon}</span>"
        '<span class="vt-picker__trigger-title">'
        f"{sizers_html}"
        '<span class="vt-picker__trigger-text" data-vt-picker-title>'
        f"{html.escape(def_title)}</span>"
        "</span>"
        f"{_ICON_CARET}"
        "</summary>"
        '<div class="vt-picker__panel" data-vt-picker-panel>'
        '<div class="vt-picker__search">'
        f"{_ICON_SEARCH}"
        '<input type="search" class="vt-picker__input" data-vt-picker-input'
        ' role="combobox" aria-autocomplete="list" aria-expanded="false"'
        ' aria-controls="vt-picker-list"'
        ' placeholder="Find example or module..." aria-label="Find an example"'
        ' autocomplete="off" spellcheck="false">'
        f'<span class="vt-picker__count" data-vt-picker-count>'
        f"{total_count}</span>"
        '<button type="button" class="vt-picker__close" data-vt-picker-close'
        f' aria-label="Close example picker">{_ICON_CLOSE}</button>'
        "</div>"
        '<div id="vt-picker-list" class="vt-picker__list" role="listbox"'
        ' aria-label="Examples">'
        f"{''.join(groups_html)}"
        "</div>"
        '<p class="vt-picker__empty" data-vt-picker-empty hidden>'
        "No matching examples.</p>"
        "</div>"
        "</details>"
        '<button type="button" class="vt-btn vt-btn--icon vt-btn--ghost"'
        ' data-vt-random aria-label="Random example"'
        f' title="Random example">{_ICON_SHUFFLE}</button>'
        f'<code class="vt-picker__mod" data-vt-picker-mod>{html.escape(def_mod)}</code>'
        '<div class="vt-picker__scrim" data-vt-picker-scrim hidden></div>'
        "</div>"
    )


def _render_step_gutter_html(
    line_no: int,
    group: t.Sequence[DemoStep] | None,
) -> str:
    """Render sticky inline line number or step chip(s) for *line_no*."""
    if not group:
        return (
            '<span class="vt-code__gutter">'
            f'<span class="vt-code__ln" aria-hidden="true">{line_no}</span>'
            "</span>"
        )
    if len(group) == 1:
        step = group[0]
        tip_attr = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
        btn = (
            '<button type="button" class="vt-code__step"'
            f' data-vt-step-btn="{step.index}"'
            f' data-vt-n="{step.index}"'
            f' data-vt-line="{line_no}"'
            f' aria-label="{tip_attr}">{step.index}</button>'
        )
        return f'<span class="vt-code__gutter">{btn}</span>'
    btns: list[str] = []
    for step in group:
        tip_attr = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
        btns.append(
            '<button type="button" class="vt-code__step"'
            f' data-vt-step-btn="{step.index}"'
            f' data-vt-n="{step.index}"'
            f' data-vt-line="{line_no}"'
            " data-shared"
            f' aria-label="{tip_attr}">{step.index}</button>'
        )
    return (
        '<span class="vt-code__gutter">'
        f'<span class="vt-code__step-group" data-vt-line="{line_no}"'
        f' data-shared-count="{len(group)}">'
        f"{''.join(btns)}</span></span>"
    )


def _render_variants_bar_html(
    variants: t.Sequence[t.Mapping[str, object]],
    active_variant: str,
) -> str:
    """Render variant segmented buttons when an example has multiple variants."""
    if len(variants) <= 1:
        return '<div class="vt-variants" data-vt-variants hidden></div>'
    btns = "".join(
        '<button type="button" class="vt-variants__btn"'
        f' data-vt-variant-btn="{html.escape(str(var["id"]), quote=True)}"'
        f' aria-pressed="{"true" if str(var["id"]) == active_variant else "false"}">'
        f"{html.escape(str(var['label']))}</button>"
        for var in variants
    )
    return (
        '<div class="vt-variants" data-vt-variants role="group"'
        f' aria-label="Example variants">{btns}</div>'
    )


def _render_recipe_header_html(example: DemoExample) -> str:
    """Render a compact static title bar for dedicated recipe pages."""
    mod_html = html.escape(example.primary_module)
    return (
        '<div class="vt-recipe-header">'
        f'<span class="vt-recipe-header__icon" aria-hidden="true">'
        f"{example.icon}</span>"
        f'<span class="vt-recipe-header__title">{html.escape(example.title)}</span>'
        f'<code class="vt-recipe-header__mod">{mod_html}</code>'
        "</div>"
    )


def render_player_from_bootstrap(
    *,
    manifest: dict[str, object],
    initial_example: DemoExample,
    initial_payload: dict[str, object],
    store_base: str = "_vt_examples",
    compact: bool = False,
    recipe: bool = False,
) -> str:
    """Render SSR HTML + compact ``data-vt-bootstrap`` (manifest + default payload)."""
    default = initial_example
    total = max(0, len(default.steps) - 1)
    opening = total
    is_overview = total >= 2
    is_single = total <= 1
    steps_by_line: dict[int, list[int]] = {}
    steps_by_start: dict[int, list[DemoStep]] = {}
    for step in default.steps:
        if step.index > 0 and step.lines[0] > 0:
            steps_by_start.setdefault(step.lines[0], []).append(step)
            for line_no in range(step.lines[0], step.lines[1] + 1):
                steps_by_line.setdefault(line_no, []).append(step.index)
    highlighted_lines = highlight_python_lines(default.source)
    has_shared = any(len(group) > 1 for group in steps_by_start.values())

    code_rows: list[str] = []
    for line_no, line_html in enumerate(highlighted_lines, start=1):
        line_steps = steps_by_line.get(line_no)
        step_attr = (
            f' data-vt-line-step="{",".join(str(idx) for idx in line_steps)}"'
            if line_steps
            else ""
        )
        gutter_html = _render_step_gutter_html(line_no, steps_by_start.get(line_no))
        inner = line_html or "&nbsp;"
        code_rows.append(
            f'<div class="vt-code__line" data-vt-line="{line_no}"{step_attr}>'
            f"{gutter_html}"
            f'<span class="vt-code__src">{inner}</span>'
            "</div>"
        )

    frames_html = "".join(
        _render_step_view_html(step, opening=opening) for step in default.steps
    )
    captions_html = "".join(
        f'<p class="vt-player__caption" data-vt-caption="{step.index}"'
        f"{'' if step.index == opening else ' data-off'}>"
        f"{html.escape(step.caption)}</p>"
        for step in default.steps
    )
    doc_prefix = ""
    if store_base != "_vt_examples" and store_base.endswith("/_vt_examples"):
        doc_prefix = store_base[: -len("_vt_examples")]
    results_html = "".join(
        _render_inspector_html(
            step, opening=opening, doc_prefix=doc_prefix, total_steps=total
        )
        for step in default.steps
    )

    segs_html: list[str] = []
    for step in default.steps:
        if step.index < 1:
            continue
        seg_label = html.escape(f"Step {step.index}: {step.short_tip}", quote=True)
        segs_html.append(
            f'<button type="button" class="vt-scrubber__seg"'
            f' data-vt-mark="{step.index}" tabindex="-1"'
            f' aria-label="{seg_label}" title="{seg_label}"></button>'
        )

    opening_step = default.steps[opening]
    opening_frame = opening_step.frame
    opening_view = opening_step.view_dict or {}
    opening_kind = str(opening_view.get("kind", "terminal"))
    if opening_kind == "terminal":
        open_label = f"Terminal {opening_frame.rows}\u00d7{opening_frame.cols}"
    elif opening_kind == "diff":
        open_label = "Diff view"
    elif opening_kind == "bytes":
        open_label = "Bytes view"
    else:
        open_label = "Events view"

    sync_hidden = "" if opening_frame.sync_active else " hidden"
    cursor_hidden = "" if opening_kind == "terminal" else " hidden"
    count_text = (
        f"Final \u00b7 {total} steps"
        if is_overview
        else ("Result" if total == 1 else "")
    )
    valuetext = (
        f"Overview, final result of {total} steps"
        if is_overview
        else f"Step {opening} of {total}: {opening_step.short_tip}"
    )

    manifest_entries = t.cast("list[dict[str, object]]", manifest["examples"])
    cur_manifest_entry = next(
        (e for e in manifest_entries if e["id"] == default.id),
        manifest_entries[0],
    )
    variant_bar_html = _render_variants_bar_html(
        t.cast("list[dict[str, object]]", cur_manifest_entry["variants"]),
        default.variant,
    )

    bootstrap_payload = {
        "defaultId": default.id,
        "defaultVariant": default.variant,
        "storeBase": store_base,
        "manifest": manifest,
        "initial": initial_payload,
    }
    safe_json = json.dumps(bootstrap_payload, separators=(",", ":")).replace(
        "</", "<\\/"
    )
    stage_label = (
        "Walkthrough stage. Use Left and Right arrow keys to step, "
        "Home and End to jump."
    )
    picker_html = (
        _render_recipe_header_html(default)
        if recipe
        else _render_picker_from_manifest(manifest, default.id)
    )
    compact_attr = " data-vt-compact" if compact else ""
    recipe_attr = " data-vt-recipe" if recipe else ""
    overview_attr = " data-vt-overview" if is_overview else ""
    single_attr = " data-vt-single-step" if is_single else ""
    shared_attr = " data-has-shared" if has_shared else ""
    back_disabled = " disabled" if is_overview or opening <= 0 else ""
    single_toggle_hidden = "" if total == 1 else " hidden"
    raw_page_url = str(cur_manifest_entry.get("pageUrl", "") or default.page_url or "")
    recipe_link_html = ""
    if not recipe:
        recipe_href = (
            html.escape(f"{doc_prefix}{raw_page_url}", quote=True)
            if raw_page_url
            else "#"
        )
        hidden_attr = "" if raw_page_url else " hidden"
        recipe_link_html = (
            f'<a class="vt-btn vt-btn--text vt-btn--ghost vt-btn--recipe"'
            " data-vt-recipe-link"
            f' href="{recipe_href}" aria-label="Open full recipe page"'
            f' title="Open full recipe page"{hidden_attr}>'
            f"{_ICON_RECIPE}"
            "<span>Recipe</span>"
            "</a>"
        )

    return (
        '<section class="vt-player" data-vt-player'
        f"{overview_attr}{single_attr}{compact_attr}{recipe_attr}"
        f' data-vt-store-base="{html.escape(store_base, quote=True)}"'
        f' data-vt-default-id="{html.escape(default.id, quote=True)}"'
        f' data-vt-default-variant="{html.escape(default.variant, quote=True)}"'
        ' aria-label="Interactive libvt examples player">'
        '<div class="vt-player__bar">'
        f"{picker_html}"
        '<div class="vt-player__actions">'
        f"{recipe_link_html}"
        '<button type="button" class="vt-btn vt-btn--text vt-btn--ghost" data-vt-copy'
        ' aria-label="Copy example code" title="Copy example code">'
        f"{_ICON_COPY}"
        '<span class="vt-btn__label-slot">'
        '<span class="vt-btn__sizer" aria-hidden="true">Copied</span>'
        "<span data-vt-copy-label>Copy</span>"
        "</span>"
        "</button>"
        '<button type="button" class="vt-btn vt-btn--text vt-btn--ghost"'
        ' data-vt-toggle-preview aria-pressed="false"'
        ' aria-label="Hide preview" title="Hide preview">'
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
        f"{variant_bar_html}"
        f'<div class="vt-code highlight"{shared_attr}>'
        '<div class="vt-code__pre" data-vt-code-scroll>'
        f"<code data-vt-code-body>{''.join(code_rows)}</code>"
        "</div></div></div>"
        '<div class="vt-player__side" data-vt-side>'
        '<div class="vt-term" data-vt-term>'
        '<div class="vt-term__chrome">'
        f'<span class="vt-term__label" data-vt-term-label>{open_label}</span>'
        '<div class="vt-term__status">'
        f'<span class="vt-term__pill" data-vt-cursor-pill{cursor_hidden}>'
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
        '<button type="button" class="vt-btn vt-btn--icon vt-btn--ghost"'
        f' data-vt-action="back" aria-label="Previous step"{back_disabled}>'
        f"{_ICON_BACK}</button>"
        '<button type="button" class="vt-btn vt-btn--icon vt-btn--ghost"'
        ' data-vt-action="forward"'
        f' aria-label="Next step">{_ICON_FORWARD}</button>'
        "</div>"
        '<div class="vt-controls__rail" data-vt-rail>'
        '<div class="vt-scrubber" data-vt-scrubber role="slider" tabindex="0"'
        ' aria-label="Walkthrough step" aria-valuemin="0"'
        f' aria-valuemax="{total}" aria-valuenow="{opening}"'
        f' aria-valuetext="{html.escape(valuetext, quote=True)}">'
        f"{''.join(segs_html)}"
        "</div>"
        '<span class="vt-controls__tip" data-vt-tip hidden></span>'
        "</div>"
        '<div class="vt-single-toggle" data-vt-single-toggle role="group"'
        f' aria-label="Output state"{single_toggle_hidden}>'
        '<button type="button" class="vt-single-toggle__btn" data-vt-single-btn="0"'
        ' aria-pressed="false">Initial</button>'
        '<button type="button" class="vt-single-toggle__btn" data-vt-single-btn="1"'
        ' aria-pressed="true">Result</button>'
        "</div>"
        '<div class="vt-controls__meta">'
        f'<span class="vt-controls__count" data-vt-count aria-live="polite">'
        f"{html.escape(count_text)}</span>"
        '<button type="button" class="vt-btn vt-btn--icon vt-btn--ghost"'
        ' data-vt-action="fullscreen" aria-pressed="false"'
        ' aria-label="Enter full screen">'
        f"{_ICON_FULLSCREEN}{_ICON_COMPRESS}</button>"
        "</div></div>"
        f'<script type="application/json" data-vt-bootstrap>{safe_json}</script>'
        '<span class="vt-player__end" hidden></span>'
        "</section>"
    )


def render_player_html(recording: DemoExample) -> str:
    """Render standalone player HTML for a single *recording*."""
    variants_list = [
        {
            "id": v.id,
            "label": v.label,
            "url": "",
            "digest": "",
            "default": v.default,
        }
        for v in recording.variants
    ] or [
        {
            "id": recording.variant,
            "label": recording.variant_label,
            "url": "",
            "digest": "",
            "default": True,
        }
    ]
    manifest_entry: dict[str, object] = {
        "id": recording.id,
        "title": recording.title,
        "category": recording.category,
        "modules": list(recording.modules),
        "primaryModule": recording.primary_module,
        "apiRefs": list(recording.api_refs),
        "summary": recording.summary,
        "keywords": recording.keywords.split(),
        "icon": recording.icon_name,
        "defaultVariant": recording.variant,
        "variants": variants_list,
    }
    manifest: dict[str, object] = {
        "$schema": "./schema.v1.json#/$defs/Manifest",
        "schemaVersion": 1,
        "defaultId": recording.id,
        "icons": {recording.icon_name: recording.icon},
        "examples": [manifest_entry],
    }
    payload: dict[str, object] = {
        "$schema": "../schema.v1.json#/$defs/ExamplePayload",
        "schemaVersion": 1,
        "id": recording.id,
        "variant": recording.variant,
        "variantLabel": recording.variant_label,
        "params": recording.params,
        "title": recording.title,
        "category": recording.category,
        "modules": list(recording.modules),
        "primaryModule": recording.primary_module,
        "apiRefs": list(recording.api_refs),
        "summary": recording.summary,
        "icon": recording.icon_name,
        "source": recording.source,
        "codeLines": highlight_python_lines(recording.source),
        "styles": [{"css": "", "cls": ""}],
        "links": [],
        "steps": [],
        "digest": "sha256:0000000000000000",
    }
    return render_player_from_bootstrap(
        manifest=manifest,
        initial_example=recording,
        initial_payload=payload,
    )


def _compute_doc_prefix_for_doc(builder: t.Any, docname: str) -> str:
    """Compute relative URI prefix from *docname* back to documentation root."""
    if builder is None or not hasattr(builder, "get_target_uri"):
        return ""
    target_uri = str(builder.get_target_uri(docname))
    depth = target_uri.count("/")
    return "../" * depth


def _compute_store_base(env: t.Any) -> str:
    """Compute relative URI from the active Sphinx page to ``_vt_examples``."""
    app = getattr(env, "app", None)
    docname = getattr(env, "docname", "")
    builder = getattr(app, "builder", None) if app is not None else None
    prefix = _compute_doc_prefix_for_doc(builder, docname)
    return f"{prefix}_vt_examples"


_INTERSPHINX_ROLES: tuple[str, ...] = (
    "py:class",
    "py:exception",
    "py:function",
    "py:method",
    "py:property",
    "py:attribute",
    "py:data",
    "py:module",
    "py:obj",
    "py:fixture",
)
_TYPE_OBJTYPES: frozenset[str] = frozenset(
    {"class", "type", "exception", "data", "module"}
)
_CALLABLE_OBJTYPES: frozenset[str] = frozenset(
    {"class", "function", "exception", "method", "fixture"}
)


def _format_local_ref(
    qualname: str,
    entry: t.Any,
    target_uri_fn: Callable[[str], str],
) -> tuple[str, str]:
    docname = getattr(entry, "docname", "")
    node_id = getattr(entry, "node_id", "") or qualname
    uri = str(target_uri_fn(docname))
    href = f"{uri}#{node_id}" if node_id else uri
    return (href, qualname)


def _rank_local_key(
    key: str,
    entry: t.Any,
    *,
    preferred_modules: tuple[str, ...],
    allowed_objtypes: frozenset[str] | None,
) -> tuple[int, int, int, str]:
    objtype = getattr(entry, "objtype", "")
    type_rank = 0 if (allowed_objtypes is None or objtype in allowed_objtypes) else 1
    mod_rank = (
        0 if any(key == m or key.startswith(f"{m}.") for m in preferred_modules) else 1
    )
    return (type_rank, mod_rank, key.count("."), key)


def _resolve_intersphinx(
    name: str,
    intersphinx_inv: Mapping[str, Mapping[str, t.Any]],
) -> tuple[str, str] | None:
    for role in _INTERSPHINX_ROLES:
        bucket = intersphinx_inv.get(role)
        if not bucket:
            continue
        item = bucket.get(name)
        if item is not None:
            uri = getattr(item, "uri", None)
            if isinstance(uri, str) and uri:
                proj = getattr(item, "project_name", "")
                title = f"{name} ({proj})" if proj else name
                return (uri, title)
    return None


def _resolve_py_target(
    candidates: t.Sequence[str],
    *,
    py_objects: Mapping[str, t.Any],
    intersphinx_inv: Mapping[str, Mapping[str, t.Any]],
    target_uri_fn: Callable[[str], str],
    preferred_modules: tuple[str, ...] = (),
    allowed_objtypes: frozenset[str] | None = None,
    allow_module_reexport: bool = False,
) -> tuple[str, str] | None:
    """Resolve candidate Python targets against local autodoc and intersphinx."""
    for cand in candidates:
        if not cand:
            continue
        if "." in cand:
            entry = py_objects.get(cand)
            if entry is not None:
                return _format_local_ref(cand, entry, target_uri_fn)
            inter = _resolve_intersphinx(cand, intersphinx_inv)
            if inter is not None:
                return inter
            if allow_module_reexport:
                mod_prefix, _, attr = cand.rpartition(".")
                prefix_dot = f"{mod_prefix}."
                suffix_dot = f".{attr}"
                matches = [
                    (key, obj)
                    for key, obj in py_objects.items()
                    if key.startswith(prefix_dot) and key.endswith(suffix_dot)
                ]
                if matches:
                    matches.sort(
                        key=lambda kv: _rank_local_key(
                            kv[0],
                            kv[1],
                            preferred_modules=preferred_modules,
                            allowed_objtypes=allowed_objtypes,
                        )
                    )
                    best_k, best_obj = matches[0]
                    return _format_local_ref(best_k, best_obj, target_uri_fn)
            continue

        # Unqualified name lookup
        for mod in preferred_modules:
            qualified = f"{mod}.{cand}"
            entry = py_objects.get(qualified)
            if entry is not None:
                return _format_local_ref(qualified, entry, target_uri_fn)

        suffix = f".{cand}"
        suffix_matches = [
            (key, obj)
            for key, obj in py_objects.items()
            if key.endswith(suffix)
            and (
                allowed_objtypes is None
                or getattr(obj, "objtype", "") in allowed_objtypes
            )
        ]
        if suffix_matches:
            suffix_matches.sort(
                key=lambda kv: _rank_local_key(
                    kv[0],
                    kv[1],
                    preferred_modules=preferred_modules,
                    allowed_objtypes=allowed_objtypes,
                )
            )
            best_k, best_obj = suffix_matches[0]
            return _format_local_ref(best_k, best_obj, target_uri_fn)

        exact = py_objects.get(cand)
        if exact is not None:
            return _format_local_ref(cand, exact, target_uri_fn)

        for probe in (cand, f"collections.abc.{cand}", f"typing.{cand}"):
            inter = _resolve_intersphinx(probe, intersphinx_inv)
            if inter is not None:
                return inter
    return None


def _slice_runs_from_byte_spans(
    text: str,
    spans: list[tuple[int, int, str, str]],
) -> list[SigRefRun]:
    """Slice *text* at sorted UTF-8 byte *spans* into ``SigRefRun`` entries."""
    if not spans:
        return []
    spans.sort(key=lambda sp: (sp[0], sp[1]))
    raw = text.encode("utf-8")
    out: list[SigRefRun] = []
    pos = 0
    for start, end, href, title in spans:
        if start < pos or end <= start or end > len(raw):
            continue
        if start > pos:
            out.append(raw[pos:start].decode("utf-8"))
        out.append((raw[start:end].decode("utf-8"), href, title))
        pos = end
    if pos < len(raw):
        out.append(raw[pos:].decode("utf-8"))
    return out


def _link_return_type(
    ret_type: str,
    *,
    py_objects: Mapping[str, t.Any],
    intersphinx_inv: Mapping[str, Mapping[str, t.Any]],
    target_uri_fn: Callable[[str], str],
    preferred_modules: tuple[str, ...] = (),
) -> list[SigRefRun]:
    """Resolve class/type references inside a ``returnType`` annotation string."""
    stripped = ret_type.strip()
    if not stripped:
        return []
    try:
        tree = ast.parse(stripped, mode="eval")
    except SyntaxError:
        return []

    raw = stripped.encode("utf-8")
    spans: list[tuple[int, int, str, str]] = []

    def _visit(node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            start = node.col_offset
            end = node.end_col_offset
            if end is not None and raw[start:end].decode("utf-8", "ignore") == node.id:
                res = _resolve_py_target(
                    [node.id],
                    py_objects=py_objects,
                    intersphinx_inv=intersphinx_inv,
                    target_uri_fn=target_uri_fn,
                    preferred_modules=preferred_modules,
                    allowed_objtypes=_TYPE_OBJTYPES,
                )
                if res is not None:
                    spans.append((start, end, res[0], res[1]))
            return
        if isinstance(node, ast.Constant) and node.value is None:
            start = node.col_offset
            end = node.end_col_offset
            if end is not None and raw[start:end] == b"None":
                res = _resolve_py_target(
                    ["None"],
                    py_objects=py_objects,
                    intersphinx_inv=intersphinx_inv,
                    target_uri_fn=target_uri_fn,
                    preferred_modules=preferred_modules,
                    allowed_objtypes=_TYPE_OBJTYPES,
                )
                if res is not None:
                    spans.append((start, end, res[0], res[1]))
            return
        if isinstance(node, ast.Attribute):
            # Resolve dotted type path if available, otherwise resolve children
            parts: list[str] = []
            cur: ast.AST = node
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                parts.append(cur.id)
                dotted = ".".join(reversed(parts))
                start = node.col_offset
                end = node.end_col_offset
                if end is not None:
                    res = _resolve_py_target(
                        [dotted],
                        py_objects=py_objects,
                        intersphinx_inv=intersphinx_inv,
                        target_uri_fn=target_uri_fn,
                        preferred_modules=preferred_modules,
                        allowed_objtypes=_TYPE_OBJTYPES,
                        allow_module_reexport=True,
                    )
                    if res is not None:
                        spans.append((start, end, res[0], res[1]))
                        return
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(tree.body)
    if not spans:
        return []
    # Preserve leading/trailing whitespace if input had any
    leading = ret_type[: len(ret_type) - len(ret_type.lstrip())]
    trailing = ret_type[len(ret_type.rstrip()) :]
    runs = _slice_runs_from_byte_spans(stripped, spans)
    if leading:
        runs = (
            [leading, *runs]
            if isinstance(runs[0], tuple)
            else [leading + runs[0], *runs[1:]]
        )
    if trailing:
        runs = (
            [*runs, trailing]
            if isinstance(runs[-1], tuple)
            else [*runs[:-1], runs[-1] + trailing]
        )
    return runs


def _receiver_candidates_for_expr(
    node: ast.AST,
    hints: Mapping[str, Mapping[str, list[str]]],
) -> tuple[list[str], bool]:
    """Return candidate class/module qualnames for *node* and module-flag."""
    symbols = hints.get("symbols", {})
    var_types = hints.get("var_types", {})
    expr_types = hints.get("expr_types", {})
    if isinstance(node, ast.Name):
        if node.id in symbols:
            return (list(symbols[node.id]), True)
        if node.id in var_types:
            return (list(var_types[node.id]), False)
        return ([node.id], False)
    key = ast.unparse(node)
    if key in expr_types:
        return (list(expr_types[key]), False)
    return ([], False)


def _link_call_signature(
    call_sig: str,
    hints: Mapping[str, Mapping[str, list[str]]],
    *,
    py_objects: Mapping[str, t.Any],
    intersphinx_inv: Mapping[str, Mapping[str, t.Any]],
    target_uri_fn: Callable[[str], str],
    preferred_modules: tuple[str, ...] = (),
) -> list[SigRefRun]:
    """Resolve class, method, property, and function links inside ``call``."""
    stripped = call_sig.strip()
    if not stripped:
        return []
    parse_src = stripped
    suffix = ""
    try:
        tree = ast.parse(parse_src, mode="eval")
    except SyntaxError:
        if " (" in stripped:
            head, tail = stripped.split(" (", 1)
            try:
                tree = ast.parse(head, mode="eval")
                parse_src = head
                suffix = " (" + tail
            except SyntaxError:
                return []
        else:
            return []

    raw = parse_src.encode("utf-8")
    spans: list[tuple[int, int, str, str]] = []
    symbols = hints.get("symbols", {})
    var_types = hints.get("var_types", {})

    def _visit(node: ast.AST, *, callee: bool = False) -> None:
        if isinstance(node, ast.Call):
            _visit(node.func, callee=True)
            for argument in [*node.args, *node.keywords]:
                _visit(argument)
            return
        if isinstance(node, ast.Attribute):
            _visit(node.value)
            attr_bytes = node.attr.encode("utf-8")
            end = node.end_col_offset
            start = (end - len(attr_bytes)) if end is not None else -1
            if start >= 0 and end is not None and raw[start:end] == attr_bytes:
                recv_cands, is_mod_like = _receiver_candidates_for_expr(
                    node.value, hints
                )
                cands = [f"{rc}.{node.attr}" for rc in recv_cands]
                res = _resolve_py_target(
                    cands,
                    py_objects=py_objects,
                    intersphinx_inv=intersphinx_inv,
                    target_uri_fn=target_uri_fn,
                    preferred_modules=preferred_modules,
                    allow_module_reexport=is_mod_like,
                )
                if res is not None:
                    spans.append((start, end, res[0], res[1]))
            return
        if isinstance(node, ast.Name):
            start = node.col_offset
            end = node.end_col_offset
            if end is not None and raw[start:end].decode("utf-8", "ignore") == node.id:
                known = node.id in symbols or node.id in var_types
                if not known and not callee:
                    return
                cands = symbols.get(node.id) or var_types.get(node.id) or [node.id]
                res = _resolve_py_target(
                    cands,
                    py_objects=py_objects,
                    intersphinx_inv=intersphinx_inv if known else {},
                    target_uri_fn=target_uri_fn,
                    preferred_modules=preferred_modules,
                    allowed_objtypes=None if known else _CALLABLE_OBJTYPES,
                )
                if res is not None:
                    spans.append((start, end, res[0], res[1]))
            return
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(tree.body)
    if not spans:
        return []
    runs = _slice_runs_from_byte_spans(parse_src, spans)
    if suffix:
        if isinstance(runs[-1], str):
            runs[-1] = runs[-1] + suffix
        else:
            runs.append(suffix)
    return runs


def _filter_manifest_for_module(
    manifest: dict[str, object],
    *,
    module: str | None,
    scope: str,
    default_id: str,
) -> dict[str, object]:
    """Optionally scope *manifest* to examples matching *module*."""
    if not module or scope != "module":
        return manifest
    entries = t.cast("list[dict[str, object]]", manifest["examples"])
    filtered = [
        e
        for e in entries
        if module in t.cast("list[str]", e["modules"])
        or str(e["primaryModule"]) == module
    ]
    if not filtered:
        return manifest
    used_icons = {
        str(e["icon"]): t.cast("dict[str, str]", manifest["icons"])[str(e["icon"])]
        for e in filtered
    }
    return {
        **manifest,
        "defaultId": default_id,
        "icons": used_icons,
        "examples": filtered,
    }


def _enrich_store_for_sphinx(
    app: t.Any,
) -> tuple[dict[str, object], tuple[CompiledStoreItem, ...]]:
    """Attach Sphinx autodoc/intersphinx links to compiled store payloads."""
    cached = getattr(app, "_vt_player_enriched_store", None)
    if cached is not None:
        return cached

    base_manifest, base_items = compile_all()
    env = getattr(app, "env", None)
    builder = getattr(app, "builder", None)
    if (
        env is None
        or builder is None
        or getattr(builder, "format", "") != "html"
        or not hasattr(builder, "get_target_uri")
    ):
        return (base_manifest, base_items)

    py_domain = env.domains.get("py") if hasattr(env, "domains") else None
    py_objects = getattr(py_domain, "objects", None)
    if not isinstance(py_objects, Mapping):
        py_objects = {}
    intersphinx_inv = getattr(env, "intersphinx_inventory", None)
    if not isinstance(intersphinx_inv, Mapping):
        intersphinx_inv = {}

    has_link_inventories = bool(py_objects or intersphinx_inv)

    def _target_uri(docname: str) -> str:
        return str(builder.get_target_uri(docname))

    from docs._ext.vt_examples import resolve_recipe_meta

    manifest = copy.deepcopy(base_manifest)
    enriched_items: list[CompiledStoreItem] = []
    manifest_by_id = {
        str(entry["id"]): entry
        for entry in t.cast("list[dict[str, object]]", manifest["examples"])
    }

    for item in base_items:
        payload = copy.deepcopy(item.payload)
        meta = resolve_recipe_meta(item.spec)
        page_url = _target_uri(meta.docname)
        payload["topic"] = meta.topic.nav_title
        payload["navTitle"] = meta.nav_title
        payload["recipeTitle"] = meta.recipe_title
        payload["pageUrl"] = page_url

        pref_mods = tuple(t.cast("list[str]", payload.get("modules", [])))
        steps = t.cast("list[dict[str, object]]", payload.get("steps", []))
        empty_hints: dict[str, dict[str, list[str]]] = {
            "symbols": {},
            "var_types": {},
            "expr_types": {},
        }
        for idx, step in enumerate(steps):
            if idx == 0 or not has_link_inventories:
                continue
            hints = item.step_hints[idx] if idx < len(item.step_hints) else empty_hints
            call_runs = _link_call_signature(
                str(step.get("call", "")),
                hints,
                py_objects=py_objects,
                intersphinx_inv=intersphinx_inv,
                target_uri_fn=_target_uri,
                preferred_modules=pref_mods,
            )
            ret_runs = _link_return_type(
                str(step.get("returnType", "")),
                py_objects=py_objects,
                intersphinx_inv=intersphinx_inv,
                target_uri_fn=_target_uri,
                preferred_modules=pref_mods,
            )
            if call_runs:
                step["callRefs"] = [
                    list(r) if isinstance(r, tuple) else r for r in call_runs
                ]
            if ret_runs:
                step["returnTypeRefs"] = [
                    list(r) if isinstance(r, tuple) else r for r in ret_runs
                ]

        body_for_digest = {k: v for k, v in payload.items() if k != "digest"}
        digest_hex = hashlib.sha256(
            json.dumps(body_for_digest, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        digest8 = digest_hex[:8]
        digest_str = f"sha256:{digest_hex[:16]}"
        payload["digest"] = digest_str
        item_stem = (
            item.spec.id
            if item.variant.id == "default"
            else f"{item.spec.id}--{item.variant.id}"
        )
        rel_url = f"items/{item_stem}.{digest8}.json"
        validate_example_payload_dict(payload)
        enriched_items.append(
            CompiledStoreItem(
                spec=item.spec,
                variant=item.variant,
                payload=payload,
                digest8=digest8,
                rel_url=rel_url,
                step_hints=item.step_hints,
            )
        )
        m_entry = manifest_by_id.get(item.spec.id)
        if m_entry is not None:
            m_entry["topic"] = meta.topic.nav_title
            m_entry["navTitle"] = meta.nav_title
            m_entry["recipeTitle"] = meta.recipe_title
            m_entry["pageUrl"] = page_url
            for m_var in t.cast("list[dict[str, object]]", m_entry["variants"]):
                if str(m_var["id"]) == item.variant.id:
                    m_var["url"] = rel_url
                    m_var["digest"] = digest_str
                    break

    validate_manifest_dict(manifest)
    res = (manifest, tuple(enriched_items))
    app._vt_player_enriched_store = res
    return res


def _clear_enriched_store(app: t.Any, *_args: object) -> None:
    """Drop cached enriched store on builder init or env update."""
    if hasattr(app, "_vt_player_enriched_store"):
        delattr(app, "_vt_player_enriched_store")


def _runs_from_json(raw: object) -> tuple[SigRefRun, ...]:
    """Convert JSON ``callRefs`` / ``returnTypeRefs`` entries back to tuples."""
    if not isinstance(raw, list):
        return ()
    out: list[SigRefRun] = []
    for item in raw:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, list) and len(item) == 3:
            out.append((str(item[0]), str(item[1]), str(item[2])))
    return tuple(out)


class VtPlayerDirective(SphinxDirective):
    """Docutils/MyST directive emitting the async ``libvt`` example player."""

    has_content = False
    optional_arguments = 1
    final_argument_whitespace = False
    option_spec = types.MappingProxyType(
        {
            "module": directives.unchanged,
            "variant": directives.unchanged,
            "scope": directives.unchanged,
            "compact": directives.flag,
            "recipe": directives.flag,
        }
    )

    def run(self) -> list[nodes.Node]:
        """Emit a deferred mount node resolved after autodoc indexes populate."""
        mount = nodes.container(classes=["vt-player-mount"])
        mount["vt_target_id"] = self.arguments[0].strip() if self.arguments else ""
        mount["vt_module"] = str(self.options.get("module", "")).strip()
        mount["vt_variant"] = str(self.options.get("variant", "")).strip()
        mount["vt_scope"] = str(self.options.get("scope", "all")).strip() or "all"
        mount["vt_compact"] = "compact" in self.options or bool(mount["vt_module"])
        mount["vt_recipe"] = "recipe" in self.options
        return [mount]


def _resolve_player_nodes(
    app: Sphinx,
    doctree: nodes.document,
    docname: str,
) -> None:
    """Replace deferred ``vt-player-mount`` nodes with linked player HTML."""
    mounts = [
        node
        for node in doctree.findall(nodes.container)
        if "vt-player-mount" in node.get("classes", [])
    ]
    if not mounts:
        return

    builder = getattr(app, "builder", None)
    if getattr(builder, "format", "") != "html":
        for mount in mounts:
            mount.replace_self([])
        return

    manifest, items = _enrich_store_for_sphinx(app)
    specs = discover_example_specs()
    runnable_specs = [s for s in specs if variant_requirements_met(s)[0]]
    item_map = {(it.spec.id, it.variant.id): it for it in items}
    store_base = f"{_compute_doc_prefix_for_doc(builder, docname)}_vt_examples"

    for mount in mounts:
        target_id = str(mount.get("vt_target_id", "")).strip() or None
        module_opt = str(mount.get("vt_module", "")).strip() or None
        variant_opt = str(mount.get("vt_variant", "")).strip() or None
        scope_opt = str(mount.get("vt_scope", "all")).strip() or "all"
        compact = bool(mount.get("vt_compact", False))
        recipe = bool(mount.get("vt_recipe", False))

        chosen_spec = None
        if target_id:
            chosen_spec = next((s for s in runnable_specs if s.id == target_id), None)
        if chosen_spec is None and module_opt:
            chosen_spec = next(
                (s for s in runnable_specs if s.primary_module == module_opt), None
            )
            if chosen_spec is None:
                chosen_spec = next(
                    (s for s in runnable_specs if module_opt in s.modules), None
                )
        if chosen_spec is None:
            chosen_spec = runnable_specs[0]

        chosen_var = (
            next(
                (v for v in chosen_spec.variants if v.id == variant_opt),
                chosen_spec.variants[0],
            )
            if variant_opt
            else chosen_spec.variants[0]
        )
        compiled = compile_variant(chosen_spec, chosen_var)
        enriched_item = item_map.get((chosen_spec.id, chosen_var.id))
        initial_payload = (
            enriched_item.payload if enriched_item is not None else compiled.payload
        )
        raw_steps = t.cast("list[dict[str, object]]", initial_payload.get("steps", []))
        enriched_steps = tuple(
            dataclasses.replace(
                st,
                call_refs=_runs_from_json(raw_steps[st.index].get("callRefs"))
                if st.index < len(raw_steps)
                else (),
                return_type_refs=_runs_from_json(
                    raw_steps[st.index].get("returnTypeRefs")
                )
                if st.index < len(raw_steps)
                else (),
            )
            for st in compiled.example.steps
        )
        initial_example = dataclasses.replace(compiled.example, steps=enriched_steps)
        if recipe:
            entry_list = [
                e
                for e in t.cast("list[dict[str, object]]", manifest["examples"])
                if e["id"] == chosen_spec.id
            ]
            icons_dict = t.cast("dict[str, str]", manifest["icons"])
            scoped_manifest = {
                **manifest,
                "defaultId": chosen_spec.id,
                "icons": {chosen_spec.icon_name: icons_dict[chosen_spec.icon_name]}
                if chosen_spec.icon_name in icons_dict
                else {},
                "examples": entry_list,
            }
        else:
            scoped_manifest = _filter_manifest_for_module(
                manifest,
                module=module_opt,
                scope=scope_opt,
                default_id=chosen_spec.id,
            )
        markup = render_player_from_bootstrap(
            manifest=scoped_manifest,
            initial_example=initial_example,
            initial_payload=initial_payload,
            store_base=store_base,
            compact=compact,
            recipe=recipe,
        )
        mount.replace_self([nodes.raw("", markup, format="html")])


def _emit_static_store(app: Sphinx, exception: Exception | None) -> None:
    """Emit ``_vt_examples/`` static JSON store after HTML build completes."""
    if exception is not None:
        return
    if getattr(app.builder, "format", "") != "html":
        return
    out_dir = pathlib.Path(app.outdir) / "_vt_examples"
    write_static_store(out_dir, precompiled=_enrich_store_for_sphinx(app))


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
    """Prevent layout shift, wide-page reflow, and deep-link flash on player pages.

    Injects a synchronous ``<style>``, ``<link rel="preload" as="script">``, and
    ``<script data-cfasync="false">`` trio into ``metatags`` when the current page
    embeds ``:::{vt-player}:::`` so:

    - ``data-vt-player-page`` and optional ``data-vt-player-wide`` set wide
      ``.content`` width only when a non-compact player is present;
    - ``data-vt-preview-hidden`` mirrors stored preview preferences before first
      paint so ``.vt-player__side`` does not flash open and collapse;
    - ``data-vt-example-pending`` hides ``.vt-player`` (preserving reserved box
      dimensions without showing an empty border) while preloading a
      non-default ``?example=<id>`` item JSON;
    - ``vt-player.js`` is preloaded in ``<head>`` and executed immediately after
      the player sentinel closes so deep links hydrate before waiting for trailing
      ``defer`` scripts at the end of ``<body>``.
    """
    if doctree is None or not isinstance(doctree, nodes.Node):
        return
    raw_texts = [
        node.astext()
        for node in doctree.findall(nodes.raw)
        if "data-vt-player" in node.astext()
    ]
    if not raw_texts:
        return

    vt_js_url = _vt_player_js_url(app, context)
    vt_js_attr = html.escape(vt_js_url, quote=True)
    combined = "\n".join(raw_texts)
    has_wide = any("data-vt-compact" not in txt for txt in raw_texts)
    recipe_only = all(
        re.search(r"\bdata-vt-recipe(?![\w-])", txt) is not None for txt in raw_texts
    )

    # Extract {id: default_url} and {id::var | ::var: url} for deep-link preload
    manifest, _ = _enrich_store_for_sphinx(app)
    default_id = "walkthrough"
    if 'data-vt-default-id="' in combined:
        default_id = combined.split('data-vt-default-id="', 1)[1].split('"', 1)[0]

    url_map: dict[str, str] = {}
    for ex in t.cast("list[dict[str, object]]", manifest["examples"]):
        ex_id = str(ex["id"])
        if recipe_only and ex_id != default_id:
            continue
        variants = t.cast("list[dict[str, object]]", ex["variants"])
        if ex_id != default_id:
            url_map[ex_id] = str(variants[0]["url"])
        for var in variants:
            var_id = str(var["id"])
            if var_id != str(ex.get("defaultVariant", "")):
                key = f"::{var_id}" if ex_id == default_id else f"{ex_id}::{var_id}"
                url_map[key] = str(var["url"])

    store_base = "_vt_examples"
    if 'data-vt-store-base="' in combined:
        store_base = combined.split('data-vt-store-base="', 1)[1].split('"', 1)[0]

    wide_attr_js = 'd.setAttribute("data-vt-player-wide","");' if has_wide else ""
    map_json = json.dumps(url_map, separators=(",", ":"))
    base_json = json.dumps(store_base)
    snippet = (
        f'<link rel="preload" as="script" href="{vt_js_attr}" fetchpriority="high">'
        "<style>"
        "html[data-vt-player-wide] .content{max-width:68rem;flex:1 1 68rem}"
        "@media (max-width:42rem){html[data-vt-player-wide] .content"
        "{padding-inline:.75rem}}"
        "@container vt-player (min-width:46rem){"
        "html[data-vt-preview-hidden] "
        ".vt-player:not([data-vt-live]):not([data-vt-recipe]) "
        ".vt-player__side{display:none}}"
        "html[data-vt-example-pending] .vt-player:not([data-vt-live])"
        "{visibility:hidden}"
        "html[data-vt-example-pending] .vt-player[data-vt-loading]"
        "{visibility:hidden}"
        ".vt-player:not(:has(.vt-player__end)){visibility:hidden}"
        "</style>"
        '<script data-cfasync="false">(function(){'
        "var d=document.documentElement;"
        'd.setAttribute("data-vt-player-page","");'
        f"{wide_attr_js}"
        "try{"
        'if(localStorage.getItem("libvt-docs.player-preview-hidden")==="1"){'
        'd.setAttribute("data-vt-preview-hidden","");}'
        "}catch(_e){}"
        "try{"
        f"var urls={map_json};"
        f"var base={base_json};"
        "var sp=new URLSearchParams(location.search);"
        'var q=sp.get("example");'
        'var v=sp.get("variant");'
        "var key=null;"
        'if(q&&v&&Object.prototype.hasOwnProperty.call(urls,q+"::"+v)){key=q+"::"+v;}'
        "else if(q&&Object.prototype.hasOwnProperty.call(urls,q)){key=q;}"
        'else if(!q&&v&&Object.prototype.hasOwnProperty.call(urls,"::"+v)){key="::"+v;}'
        "if(key){"
        'd.setAttribute("data-vt-example-pending","");'
        'var l=document.createElement("link");'
        'l.rel="preload";l.as="fetch";l.crossOrigin="anonymous";'
        'l.href=base+"/"+urls[key];document.head.appendChild(l);'
        "window.__vtPendingTimer=setTimeout(function(){"
        'd.removeAttribute("data-vt-example-pending");'
        "},3500);}"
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
    """Register the ``vt-player`` directive and static store emitter with Sphinx."""
    app.add_directive("vt-player", VtPlayerDirective)
    app.connect("builder-inited", _clear_enriched_store)
    app.connect("env-updated", _clear_enriched_store)
    app.connect("doctree-resolved", _resolve_player_nodes)
    app.connect("html-page-context", _inject_player_no_flicker)
    app.connect("build-finished", _emit_static_store)
    return {
        "version": "0.3.0",
        "parallel_read_safe": True,
        "parallel_write_safe": True,
    }
