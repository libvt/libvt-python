"""Schema v1 models, validators, and run-encoded serializers for ``vt-player``.

Provides:

- Compatibility dataclasses (:class:`RenderedCell`, :class:`TerminalFrame`,
  :class:`DemoStep`, :class:`DemoExample`) consumed by tests and SSR rendering.
- Run-encoded compact frame serialization (:func:`encode_terminal_view`) paired
  with shared per-example style and hyperlink tables.
- Discriminated polymorphic step views (``terminal``, ``diff``, ``bytes``, and
  ``events``) plus graphics placement overlays.
- Pure-stdlib validation (usable under PyPy / ``--group testing`` without
  ``pydantic``) alongside strict Pydantic v2 validation and Draft 2020-12 JSON
  Schema export when ``pydantic`` is installed.
"""

from __future__ import annotations

import dataclasses
import typing as t
from dataclasses import dataclass

from libvt.frame import Frame, Region
from libvt.modes import DecMode
from libvt.style import AnsiColor, Color, Style

SCHEMA_VERSION: t.Final[int] = 1
_JSON_SCHEMA_DRAFT: t.Final[str] = "https://json-schema.org/draft/2020-12/schema"

type SigRefRun = str | tuple[str, str, str]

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
_DEFAULT_FG = "#e6e8ec"
_DEFAULT_BG = "#111317"


def _svg(paths: str) -> str:
    return (
        '<svg viewBox="0 0 18 18" width="18" height="18" fill="none" '
        'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true">{paths}</svg>'
    )


ICONS: dict[str, str] = {
    "terminal": _svg(
        '<rect x="2" y="3" width="14" height="12" rx="2"/>'
        '<path d="m5.5 7 2.5 2-2.5 2M9.5 11h3"/>'
    ),
    "snapshot": _svg(
        '<rect x="3" y="4" width="10" height="10" rx="1.5"/>'
        '<path d="M6 2.5h8a1.5 1.5 0 0 1 1.5 1.5v8"/>'
    ),
    "subprocess": _svg(
        '<rect x="2" y="3" width="14" height="12" rx="2"/>'
        '<path d="M7.5 6.5 12 9l-4.5 2.5z"/>'
    ),
    "box": _svg(
        '<rect x="2.5" y="3.5" width="13" height="11" rx="1.5"/>'
        '<path d="m6 9.5 2 2 4-4.5"/>'
    ),
    "diff": _svg('<path d="M5 4v5M2.5 6.5h5M10.5 11.5h5M3.5 14h4M10.5 6.5h5"/>'),
    "explain": _svg('<path d="M6.5 5 3 9l3.5 4M11.5 5 15 9l-3.5 4M10 4l-2 10"/>'),
    "tmux": _svg(
        '<rect x="2" y="3" width="14" height="12" rx="1.8"/>'
        '<path d="M9 3v12M2 12.5h14"/>'
    ),
    "layers": _svg(
        '<path d="m9 3 6 3.2L9 9.5 3 6.2z"/>'
        '<path d="m3 9.5 6 3.3 6-3.3M3 12.5 9 15.5l6-3"/>'
    ),
    "search": _svg('<circle cx="8" cy="8" r="4.5"/><path d="m11.5 11.5 3.5 3.5"/>'),
    "delta": _svg('<path d="M3 12h4l2-7 3 9 2-4h1"/>'),
    "keyboard": _svg(
        '<rect x="2" y="4.5" width="14" height="9" rx="1.5"/>'
        '<path d="M5 8h1M8 8h2M12 8h1M5.5 11h7"/>'
    ),
    "events": _svg('<path d="M10 2.5 4.5 10H9l-1 5.5L13.5 8H9z"/>'),
    "parser": _svg(
        '<circle cx="5" cy="9" r="2"/><circle cx="13" cy="5" r="2"/>'
        '<circle cx="13" cy="13" r="2"/><path d="M7 8.2 11 5.8M7 9.8 11 12.2"/>'
    ),
    "palette": _svg(
        '<circle cx="9" cy="9" r="6"/>'
        '<circle cx="7" cy="7.5" r=".8"/><circle cx="11" cy="7.5" r=".8"/>'
        '<circle cx="11" cy="11" r=".8"/>'
    ),
    "shield": _svg(
        '<path d="M9 2.5 14 4.5v4c0 3.3-2.1 5.6-5 6.8-2.9-1.2-5-3.5-5-6.8v-4z"/>'
    ),
    "graphics": _svg(
        '<rect x="2.5" y="3" width="13" height="12" rx="1.5"/>'
        '<circle cx="6.2" cy="6.8" r="1.1"/>'
        '<path d="m4 13 3.5-3.5 2.5 2.3 2-2 2.5 3.2"/>'
    ),
    "format": _svg('<path d="M3.5 5h11M3.5 9h8M3.5 13h10"/>'),
    "toggle": _svg(
        '<rect x="2.5" y="5.5" width="13" height="7" rx="3.5"/>'
        '<circle cx="11.5" cy="9" r="1.8"/>'
    ),
    "asyncio": _svg(
        '<path d="M4.5 6.5a5 5 0 0 1 8.4-1.2M13.5 11.5a5 5 0 0 1-8.4 1.2"/>'
        '<path d="M13 3.5v2.3h-2.3M5 14.5v-2.3h2.3"/>'
    ),
    "plug": _svg(
        '<path d="M6.5 3v3.5M11.5 3v3.5M5 6.5h8v2.5a4 4 0 0 1-8 0zM9 13v2.5"/>'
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
class GraphicsBox:
    """Placed inline image region from :class:`~libvt.graphics.GraphicsTracker`."""

    placement_id: int
    protocol: t.Literal["sixel", "kitty"]
    row: int
    col: int
    rows: int
    cols: int
    label: str = ""
    z_index: int = 0
    width_px: int = 0
    height_px: int = 0
    offset_x_pct: float = 0.0
    offset_y_pct: float = 0.0
    image_data_uri: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize as a Schema v1 ``GraphicsBox`` dictionary."""
        out: dict[str, object] = {
            "id": self.placement_id,
            "protocol": self.protocol,
            "row": self.row,
            "col": self.col,
            "rows": self.rows,
            "cols": self.cols,
            "label": self.label,
        }
        if self.z_index:
            out["zIndex"] = self.z_index
        if self.width_px:
            out["widthPx"] = self.width_px
        if self.height_px:
            out["heightPx"] = self.height_px
        if self.offset_x_pct:
            out["offsetXPct"] = self.offset_x_pct
        if self.offset_y_pct:
            out["offsetYPct"] = self.offset_y_pct
        if self.image_data_uri:
            out["imageDataUri"] = self.image_data_uri
        return out


@dataclass(frozen=True, slots=True)
class TerminalFrame:
    """Captured terminal grid, cursor, graphics placements, and mode state."""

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
    graphics: tuple[GraphicsBox, ...] = ()


@dataclass(frozen=True, slots=True)
class DemoStep:
    """One interactive step of a compiled ``libvt`` example."""

    index: int
    lines: tuple[int, int]
    call: str
    return_type: str
    short_tip: str
    caption: str
    result_json: str
    vt_trace: tuple[tuple[str, str, str], ...]
    frame: TerminalFrame
    view_dict: dict[str, object] | None = None
    result_value: object = None
    call_refs: tuple[SigRefRun, ...] = ()
    return_type_refs: tuple[SigRefRun, ...] = ()

    @property
    def sync_active(self) -> bool:
        """Report the hold for the view displayed at this step."""
        if self.view_dict is not None and "sync" in self.view_dict:
            return self.view_dict["sync"] is True
        return self.frame.sync_active


@dataclass(frozen=True, slots=True)
class DemoVariant:
    """One parameterized variant of an authored example."""

    id: str
    label: str
    params: dict[str, object]
    default: bool = False


@dataclass(frozen=True, slots=True)
class DemoExample:
    """Complete verified recording for one selectable example variant."""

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
    modules: tuple[str, ...] = ("libvt",)
    primary_module: str = "libvt"
    api_refs: tuple[str, ...] = ()
    variant: str = "default"
    variant_label: str = "Default"
    params: dict[str, object] = dataclasses.field(default_factory=dict)
    variants: tuple[DemoVariant, ...] = ()
    requires: tuple[str, ...] = ()
    deterministic: bool = True
    order: int = 100
    icon_name: str = "terminal"
    topic: str = ""
    nav_title: str = ""
    recipe_title: str = ""
    page_url: str = ""


def color_to_css(color: Color) -> str | None:
    """Resolve a ``libvt`` color to a CSS hex/rgb string."""
    if color is None:
        return None
    if isinstance(color, tuple):
        return f"rgb({color[0]}, {color[1]}, {color[2]})"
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


def cell_style_css(style: Style) -> tuple[str, tuple[str, ...]]:
    """Convert a ``libvt`` :class:`~libvt.style.Style` into inline CSS and classes."""
    decls: list[str] = []
    classes: list[str] = []
    fg = color_to_css(style.fg)
    bg = color_to_css(style.bg)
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
    if style.strike:
        classes.append("is-strike")
    if style.underline in range(1, 6):
        variant = ("single", "double", "curly", "dotted", "dashed")[style.underline - 1]
        classes.append(f"is-ul-{variant}")
        ul_color = color_to_css(style.underline_color)
        if ul_color is not None:
            decls.append(f"text-decoration-color:{ul_color}")
            decls.append(f"--vt-ul-color:{ul_color}")
    return ";".join(decls), tuple(classes)


def capture_terminal_frame(
    target: Region | None,
    *,
    step: int,
    rows: int,
    cols: int,
    inspect_cells: tuple[tuple[int, int], ...] = (),
    graphics: tuple[GraphicsBox, ...] = (),
) -> TerminalFrame:
    """Capture the live cell grid, cursor, graphics boxes, and sync mode."""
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
            graphics=graphics,
        )

    cursor_row, cursor_col = target.cursor.position if target.cursor else (0, 0)
    cursor_visible = bool(target.cursor and target.cursor.visible)
    sync_active = isinstance(target, Frame) and DecMode.SYNC_OUTPUT in target.modes
    grid: list[tuple[RenderedCell, ...]] = []
    for r in range(target.rows):
        row_cells: list[RenderedCell] = []
        for c in range(target.cols):
            cell = target[r, c]
            if cell.role == "continuation":
                continue
            style_css, classes = cell_style_css(cell.style)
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
        graphics=graphics,
    )


def cells_to_inspect_spans(
    inspect_cells: tuple[tuple[int, int], ...],
) -> list[list[int]]:
    """Collapse ``(row, col)`` pairs into sorted ``[row, start, end]`` spans."""
    if not inspect_cells:
        return []
    ordered = sorted(set(inspect_cells))
    spans: list[list[int]] = []
    cur_r, cur_s = ordered[0]
    cur_e = cur_s + 1
    for r, c in ordered[1:]:
        if r == cur_r and c == cur_e:
            cur_e += 1
        else:
            spans.append([cur_r, cur_s, cur_e])
            cur_r, cur_s, cur_e = r, c, c + 1
    spans.append([cur_r, cur_s, cur_e])
    return spans


def encode_terminal_view(
    frame: TerminalFrame,
    *,
    styles: list[dict[str, str]],
    style_index: dict[tuple[str, str], int],
    links: list[str],
    link_index: dict[str, int],
) -> dict[str, object]:
    """Encode *frame* into a compact run-encoded ``TerminalView`` dict."""
    if not styles:
        styles.append({"css": "", "cls": ""})
        style_index[("", "")] = 0

    def _intern_style(css: str, cls: str) -> int:
        key = (css, cls)
        idx = style_index.get(key)
        if idx is None:
            idx = len(styles)
            styles.append({"css": css, "cls": cls})
            style_index[key] = idx
        return idx

    def _intern_link(uri: str | None) -> int:
        if not uri:
            return -1
        idx = link_index.get(uri)
        if idx is None:
            idx = len(links)
            links.append(uri)
            link_index[uri] = idx
        return idx

    encoded_rows: list[list[str | list[object]]] = []
    for row in frame.grid:
        runs: list[tuple[str, int, int, int, bool]] = []
        for cell in row:
            cls_tokens = [c for c in cell.classes if c != "is-wide"]
            if cell.span == 2:
                cls_tokens.append("is-wide")
            sid = _intern_style(cell.style_css, " ".join(cls_tokens))
            lid = _intern_link(cell.hyperlink)
            text = cell.text or " "
            single_cp = len(text) == 1 and cell.span == 1
            if (
                single_cp
                and runs
                and runs[-1][1] == sid
                and runs[-1][2] == lid
                and runs[-1][3] == 1
                and runs[-1][4]
            ):
                prev_text, _, _, _, _ = runs[-1]
                runs[-1] = (prev_text + text, sid, lid, 1, True)
            else:
                runs.append((text, sid, lid, cell.span, single_cp))

        # Trim trailing default empty space run ([..., sid=0, lid=-1, span=1])
        if (
            runs
            and runs[-1][1] == 0
            and runs[-1][2] == -1
            and runs[-1][3] == 1
            and runs[-1][4]
        ):
            trimmed = runs[-1][0].rstrip(" ")
            if trimmed:
                runs[-1] = (trimmed, 0, -1, 1, True)
            else:
                runs.pop()

        out_row: list[str | list[object]] = []
        for text, sid, lid, span, single_cp in runs:
            if not single_cp or span != 1:
                out_row.append([text, sid, lid, span])
            elif lid != -1:
                out_row.append([text, sid, lid])
            elif sid == 0:
                out_row.append(text)
            else:
                out_row.append([text, sid])
        encoded_rows.append(out_row)

    aria_text = " | ".join(line for line in frame.lines if line) or "Empty terminal"
    return {
        "kind": "terminal",
        "rows": frame.rows,
        "cols": frame.cols,
        "cursor": [frame.cursor_row, frame.cursor_col],
        "cursorVisible": frame.cursor_visible,
        "sync": frame.sync_active,
        "aria": aria_text,
        "inspect": cells_to_inspect_spans(frame.inspect_cells),
        "graphics": [g.to_dict() for g in frame.graphics],
        "grid": encoded_rows,
    }


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _check_view_dict(
    view: object,
    *,
    num_styles: int,
    num_links: int,
    prefix: str,
) -> None:
    _require(isinstance(view, dict), f"{prefix}.view must be an object")
    assert isinstance(view, dict)
    kind = view.get("kind")
    if kind == "terminal":
        rows = view.get("rows")
        cols = view.get("cols")
        _require(isinstance(rows, int) and rows > 0, f"{prefix}.view.rows > 0 required")
        _require(isinstance(cols, int) and cols > 0, f"{prefix}.view.cols > 0 required")
        assert isinstance(rows, int) and isinstance(cols, int)
        cursor = view.get("cursor")
        _require(
            isinstance(cursor, list)
            and len(cursor) == 2
            and all(isinstance(v, int) for v in cursor),
            f"{prefix}.view.cursor must be [row, col]",
        )
        grid = view.get("grid")
        _require(
            isinstance(grid, list) and len(grid) == rows,
            f"{prefix}.view.grid row count mismatch",
        )
        assert isinstance(grid, list)
        for r_idx, row in enumerate(grid):
            _require(isinstance(row, list), f"{prefix}.view.grid[{r_idx}] must be list")
            assert isinstance(row, list)
            total_cols = 0
            for item in row:
                if isinstance(item, str):
                    total_cols += len(item)
                elif isinstance(item, list):
                    _require(
                        len(item) in (2, 3, 4),
                        f"{prefix}.view.grid[{r_idx}] run len must be 2, 3, or 4",
                    )
                    text = item[0]
                    sid = item[1]
                    _require(isinstance(text, str) and len(text) >= 1, "bad run text")
                    _require(
                        isinstance(sid, int) and 0 <= sid < num_styles,
                        f"{prefix}: style index {sid!r} out of range 0..{num_styles}",
                    )
                    if len(item) == 2:
                        total_cols += len(text)
                    elif len(item) == 3:
                        lid = item[2]
                        _require(
                            isinstance(lid, int) and 0 <= lid < num_links,
                            f"{prefix}: link index {lid!r} out of range",
                        )
                        total_cols += len(text)
                    else:
                        lid = item[2]
                        span = item[3]
                        _require(
                            isinstance(lid, int) and -1 <= lid < num_links,
                            f"{prefix}: link index {lid!r} out of range",
                        )
                        _require(
                            span in (1, 2), f"{prefix}: invalid cell span {span!r}"
                        )
                        assert isinstance(text, str) and isinstance(span, int)
                        # A 4-tuple represents 1 grapheme cell of width `span`
                        total_cols += span
                else:
                    msg = f"{prefix}.view.grid[{r_idx}] unsupported run {item!r}"
                    raise TypeError(msg)
            _require(
                total_cols <= cols,
                f"{prefix}.view.grid[{r_idx}] exceeds {cols} cols ({total_cols})",
            )
        inspect = view.get("inspect", [])
        _require(isinstance(inspect, list), f"{prefix}.view.inspect must be list")
        assert isinstance(inspect, list)
        for sp in inspect:
            _require(
                isinstance(sp, list)
                and len(sp) == 3
                and all(isinstance(v, int) for v in sp)
                and 0 <= sp[0] < rows
                and 0 <= sp[1] < sp[2] <= cols,
                f"{prefix}.view.inspect invalid span {sp!r}",
            )
        graphics = view.get("graphics", [])
        _require(isinstance(graphics, list), f"{prefix}.view.graphics must be list")
        assert isinstance(graphics, list)
        for gfx in graphics:
            _require(isinstance(gfx, dict), f"{prefix}.view.graphics item must be dict")
            assert isinstance(gfx, dict)
            _require(
                gfx.get("protocol") in ("sixel", "kitty"),
                f"{prefix}.view.graphics invalid protocol",
            )
            if "imageDataUri" in gfx:
                _require(
                    isinstance(gfx["imageDataUri"], str),
                    f"{prefix}.view.graphics imageDataUri must be str",
                )
            for int_key in ("zIndex", "widthPx", "heightPx"):
                if int_key in gfx:
                    val = gfx[int_key]
                    _require(
                        isinstance(val, int) and not isinstance(val, bool),
                        f"{prefix}.view.graphics {int_key} must be int",
                    )
            for num_key in ("offsetXPct", "offsetYPct"):
                if num_key in gfx:
                    val = gfx[num_key]
                    _require(
                        isinstance(val, (int, float)) and not isinstance(val, bool),
                        f"{prefix}.view.graphics {num_key} must be number",
                    )
    elif kind == "diff":
        _require(isinstance(view.get("sync", False), bool), f"{prefix} diff sync")
        _require(isinstance(view.get("beforeLabel"), str), f"{prefix} diff beforeLabel")
        _require(isinstance(view.get("afterLabel"), str), f"{prefix} diff afterLabel")
        lines = view.get("lines")
        _require(isinstance(lines, list), f"{prefix} diff lines must be list")
        for sub_name in ("before", "after"):
            sub = view.get(sub_name)
            if sub is not None:
                _check_view_dict(
                    sub,
                    num_styles=num_styles,
                    num_links=num_links,
                    prefix=f"{prefix}.{sub_name}",
                )
    elif kind == "bytes":
        _require(isinstance(view.get("title"), str), f"{prefix} bytes title")
        _require(isinstance(view.get("chunks"), list), f"{prefix} bytes chunks")
        _require(isinstance(view.get("tokens"), list), f"{prefix} bytes tokens")
    elif kind == "events":
        _require(isinstance(view.get("title"), str), f"{prefix} events title")
        _require(isinstance(view.get("items"), list), f"{prefix} events items")
    else:
        msg = f"{prefix}.view.kind invalid: {kind!r}"
        raise ValueError(msg)


def _check_sig_ref_runs(runs: object, *, prefix: str) -> None:
    """Validate optional ``callRefs`` / ``returnTypeRefs`` run arrays."""
    _require(isinstance(runs, list), f"{prefix} must be list")
    assert isinstance(runs, list)
    for item in runs:
        if isinstance(item, str):
            continue
        _require(
            isinstance(item, (list, tuple))
            and len(item) == 3
            and all(isinstance(part, str) for part in item),
            f"{prefix} items must be str or [text, href, title]",
        )


def validate_example_payload_dict(payload: dict[str, object]) -> None:
    """Validate an ``ExamplePayload`` dictionary using stdlib checks only."""
    _require(payload.get("schemaVersion") == SCHEMA_VERSION, "schemaVersion must be 1")
    for key in ("id", "variant", "variantLabel", "title", "category", "primaryModule"):
        val = payload.get(key)
        _require(isinstance(val, str) and bool(val), f"{key} must be non-empty str")
    modules = payload.get("modules")
    _require(
        isinstance(modules, list)
        and len(modules) >= 1
        and all(isinstance(m, str) and bool(m) for m in modules),
        "modules must be non-empty list[str]",
    )
    styles = payload.get("styles")
    _require(
        isinstance(styles, list) and len(styles) >= 1,
        "styles must contain default style 0",
    )
    assert isinstance(styles, list)
    links = payload.get("links")
    _require(isinstance(links, list), "links must be list[str]")
    assert isinstance(links, list)
    source = payload.get("source")
    code_lines = payload.get("codeLines")
    _require(isinstance(source, str), "source must be str")
    assert isinstance(source, str)
    _require(
        isinstance(code_lines, list) and len(code_lines) == len(source.splitlines()),
        "codeLines length must equal source line count",
    )
    steps = payload.get("steps")
    _require(isinstance(steps, list) and len(steps) >= 2, "steps >= 2 required")
    assert isinstance(steps, list)
    n_lines = len(source.splitlines())
    ex_id = payload.get("id")
    for expected_idx, step in enumerate(steps):
        _require(isinstance(step, dict), f"{ex_id}: step must be dict")
        assert isinstance(step, dict)
        _require(
            step.get("index") == expected_idx,
            f"{ex_id}: step index expected {expected_idx}, got {step.get('index')}",
        )
        lines = step.get("lines")
        _require(
            isinstance(lines, list) and len(lines) == 2,
            f"{ex_id}[{expected_idx}]: lines must be [start, end]",
        )
        assert isinstance(lines, list)
        s_line, e_line = lines
        _require(isinstance(s_line, int) and isinstance(e_line, int), "int lines")
        assert isinstance(s_line, int) and isinstance(e_line, int)
        if expected_idx == 0:
            _require((s_line, e_line) == (0, 0), f"{ex_id}[0]: lines must be [0, 0]")
        else:
            _require(
                1 <= s_line <= e_line <= n_lines,
                (
                    f"{ex_id}[{expected_idx}]: line range {(s_line, e_line)}"
                    f" outside 1..{n_lines}"
                ),
            )
        _check_view_dict(
            step.get("view"),
            num_styles=len(styles),
            num_links=len(links),
            prefix=f"{ex_id}[{expected_idx}]",
        )
        for ref_key in ("callRefs", "returnTypeRefs"):
            if ref_key in step and step[ref_key] is not None:
                _check_sig_ref_runs(
                    step[ref_key],
                    prefix=f"{ex_id}[{expected_idx}].{ref_key}",
                )


def validate_manifest_dict(manifest: dict[str, object]) -> None:
    """Validate a ``Manifest`` dictionary using stdlib checks only."""
    _require(
        manifest.get("schemaVersion") == SCHEMA_VERSION, "manifest schemaVersion != 1"
    )
    default_id = manifest.get("defaultId")
    _require(isinstance(default_id, str) and bool(default_id), "manifest defaultId")
    icons = manifest.get("icons")
    _require(isinstance(icons, dict), "manifest icons must be object")
    assert isinstance(icons, dict)
    examples = manifest.get("examples")
    _require(
        isinstance(examples, list) and len(examples) >= 1,
        "manifest examples must be non-empty",
    )
    assert isinstance(examples, list)
    ids: list[str] = []
    for entry in examples:
        _require(isinstance(entry, dict), "manifest entry must be object")
        assert isinstance(entry, dict)
        ex_id = entry.get("id")
        _require(isinstance(ex_id, str) and bool(ex_id), "manifest entry id")
        assert isinstance(ex_id, str)
        ids.append(ex_id)
        icon_name = entry.get("icon")
        _require(
            isinstance(icon_name, str) and icon_name in icons,
            f"manifest entry {ex_id}: unknown icon {icon_name!r}",
        )
        variants = entry.get("variants")
        _require(
            isinstance(variants, list) and len(variants) >= 1,
            f"manifest entry {ex_id}: variants required",
        )
    _require(default_id in ids, f"manifest defaultId {default_id!r} missing")


def _fallback_json_schema() -> dict[str, object]:
    """Return a clean Draft 2020-12 JSON Schema when pydantic is unavailable."""
    return {
        "$schema": _JSON_SCHEMA_DRAFT,
        "$id": "https://libvt.git-pull.com/_vt_examples/schema.v1.json",
        "title": "libvt-player-examples-v1",
        "type": "object",
        "$defs": {
            "Manifest": {
                "type": "object",
                "required": [
                    "schemaVersion",
                    "defaultId",
                    "icons",
                    "examples",
                ],
                "properties": {
                    "schemaVersion": {"const": SCHEMA_VERSION},
                    "defaultId": {"type": "string"},
                    "icons": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "examples": {"type": "array"},
                },
            },
            "ExamplePayload": {
                "type": "object",
                "required": [
                    "schemaVersion",
                    "id",
                    "variant",
                    "title",
                    "category",
                    "modules",
                    "primaryModule",
                    "source",
                    "codeLines",
                    "styles",
                    "links",
                    "steps",
                    "digest",
                ],
                "properties": {
                    "schemaVersion": {"const": SCHEMA_VERSION},
                    "id": {"type": "string"},
                    "variant": {"type": "string"},
                    "steps": {"type": "array"},
                },
            },
        },
    }


def _build_pydantic_models() -> tuple[t.Any, t.Any, t.Any] | None:
    """Construct strict Pydantic v2 models if ``pydantic`` is importable."""
    try:
        import pydantic
    except ImportError:
        return None

    cfg = pydantic.ConfigDict(extra="forbid", populate_by_name=True)

    class StyleModel(pydantic.BaseModel):
        model_config = cfg
        css: str
        cls: str

    class GraphicsBoxModel(pydantic.BaseModel):
        model_config = cfg
        id: int
        protocol: t.Literal["sixel", "kitty"]
        row: int
        col: int
        rows: int
        cols: int
        label: str = ""
        zIndex: int = 0  # noqa: N815
        widthPx: int = 0  # noqa: N815
        heightPx: int = 0  # noqa: N815
        offsetXPct: float = 0.0  # noqa: N815
        offsetYPct: float = 0.0  # noqa: N815
        imageDataUri: str = ""  # noqa: N815

    class TerminalViewModel(pydantic.BaseModel):
        model_config = cfg
        kind: t.Literal["terminal"]
        rows: int = pydantic.Field(gt=0)
        cols: int = pydantic.Field(gt=0)
        cursor: tuple[int, int]
        cursorVisible: bool  # noqa: N815
        sync: bool
        aria: str
        inspect: list[tuple[int, int, int]] = []
        graphics: list[GraphicsBoxModel] = []
        grid: list[list[str | list[object]]]

    class DiffLineModel(pydantic.BaseModel):
        model_config = cfg
        kind: t.Literal["hdr", "ctx", "add", "del"]
        text: str

    class DiffViewModel(pydantic.BaseModel):
        model_config = cfg
        kind: t.Literal["diff"]
        beforeLabel: str  # noqa: N815
        afterLabel: str  # noqa: N815
        before: TerminalViewModel | None = None
        after: TerminalViewModel | None = None
        sync: bool = False
        lines: list[DiffLineModel]

    class BytesChunkModel(pydantic.BaseModel):
        model_config = cfg
        label: str
        hex: str
        repr: str
        size: int = pydantic.Field(ge=0)

    class BytesViewModel(pydantic.BaseModel):
        model_config = cfg
        kind: t.Literal["bytes"]
        title: str
        chunks: list[BytesChunkModel]
        tokens: list[tuple[str, str, str]] = []

    class EventItemModel(pydantic.BaseModel):
        model_config = cfg
        kind: str
        badge: str
        detail: str
        fields: dict[str, object] = {}

    class EventsViewModel(pydantic.BaseModel):
        model_config = cfg
        kind: t.Literal["events"]
        title: str
        items: list[EventItemModel]

    step_view_type = t.Annotated[
        TerminalViewModel | DiffViewModel | BytesViewModel | EventsViewModel,
        pydantic.Field(discriminator="kind"),
    ]

    class StepPayloadModel(pydantic.BaseModel):
        model_config = cfg
        index: int = pydantic.Field(ge=0)
        lines: tuple[int, int]
        call: str
        returnType: str  # noqa: N815
        callRefs: list[SigRefRun] = []  # noqa: N815
        returnTypeRefs: list[SigRefRun] = []  # noqa: N815
        tip: str
        caption: str
        result: object = None
        resultHtml: str  # noqa: N815
        trace: list[tuple[str, str, str]] = []
        view: step_view_type

    class ExamplePayloadModel(pydantic.BaseModel):
        model_config = cfg
        schema_ref: str = pydantic.Field(
            default="../schema.v1.json#/$defs/ExamplePayload", alias="$schema"
        )
        schemaVersion: t.Literal[1]  # noqa: N815
        id: str = pydantic.Field(min_length=1)
        variant: str = pydantic.Field(min_length=1)
        variantLabel: str = pydantic.Field(min_length=1)  # noqa: N815
        params: dict[str, object] = {}
        title: str = pydantic.Field(min_length=1)
        category: str = pydantic.Field(min_length=1)
        topic: str = ""
        navTitle: str = ""  # noqa: N815
        recipeTitle: str = ""  # noqa: N815
        pageUrl: str = ""  # noqa: N815
        modules: list[str] = pydantic.Field(min_length=1)
        primaryModule: str = pydantic.Field(min_length=1)  # noqa: N815
        apiRefs: list[str] = []  # noqa: N815
        summary: str
        icon: str
        source: str
        codeLines: list[str]  # noqa: N815
        styles: list[StyleModel] = pydantic.Field(min_length=1)
        links: list[str] = []
        steps: list[StepPayloadModel] = pydantic.Field(min_length=2)
        digest: str = pydantic.Field(min_length=8)

    class ManifestVariantModel(pydantic.BaseModel):
        model_config = cfg
        id: str = pydantic.Field(min_length=1)
        label: str = pydantic.Field(min_length=1)
        url: str = pydantic.Field(min_length=1)
        digest: str = pydantic.Field(min_length=8)
        default: bool = False

    class ManifestExampleModel(pydantic.BaseModel):
        model_config = cfg
        id: str = pydantic.Field(min_length=1)
        title: str = pydantic.Field(min_length=1)
        category: str = pydantic.Field(min_length=1)
        topic: str = ""
        navTitle: str = ""  # noqa: N815
        recipeTitle: str = ""  # noqa: N815
        pageUrl: str = ""  # noqa: N815
        modules: list[str] = pydantic.Field(min_length=1)
        primaryModule: str = pydantic.Field(min_length=1)  # noqa: N815
        apiRefs: list[str] = []  # noqa: N815
        summary: str
        keywords: list[str] = []
        icon: str
        defaultVariant: str = pydantic.Field(min_length=1)  # noqa: N815
        variants: list[ManifestVariantModel] = pydantic.Field(min_length=1)

    class ManifestModel(pydantic.BaseModel):
        model_config = cfg
        schema_ref: str = pydantic.Field(
            default="./schema.v1.json#/$defs/Manifest", alias="$schema"
        )
        schemaVersion: t.Literal[1]  # noqa: N815
        defaultId: str = pydantic.Field(min_length=1)  # noqa: N815
        icons: dict[str, str]
        examples: list[ManifestExampleModel] = pydantic.Field(min_length=1)

    class ContainerSchemaModel(pydantic.BaseModel):
        model_config = cfg
        manifest: ManifestModel
        example: ExamplePayloadModel

    return (ManifestModel, ExamplePayloadModel, ContainerSchemaModel)


def has_pydantic() -> bool:
    """Return ``True`` when Pydantic v2 is available in the active environment."""
    return _build_pydantic_models() is not None


def validate_with_pydantic(
    manifest_dict: dict[str, object],
    payload_dicts: t.Iterable[dict[str, object]],
) -> None:
    """Validate manifest and all payload items using strict Pydantic v2 models."""
    models = _build_pydantic_models()
    if models is None:
        validate_manifest_dict(manifest_dict)
        for item in payload_dicts:
            validate_example_payload_dict(item)
        return
    manifest_model, example_model, _ = models
    manifest_model.model_validate(manifest_dict)
    for item in payload_dicts:
        example_model.model_validate(item)


def export_json_schema() -> dict[str, object]:
    """Generate a Draft 2020-12 JSON Schema for ``Manifest`` and ``ExamplePayload``."""
    models = _build_pydantic_models()
    if models is None:
        return _fallback_json_schema()

    import pydantic.json_schema

    _, _, container_model = models
    raw = container_model.model_json_schema(
        ref_template="#/$defs/{model}",
        schema_generator=pydantic.json_schema.GenerateJsonSchema,
    )
    defs = dict(raw.get("$defs", {}))
    if "ManifestModel" in defs:
        defs["Manifest"] = defs.pop("ManifestModel")
    if "ExamplePayloadModel" in defs:
        defs["ExamplePayload"] = defs.pop("ExamplePayloadModel")
    return {
        "$schema": _JSON_SCHEMA_DRAFT,
        "$id": "https://libvt.git-pull.com/_vt_examples/schema.v1.json",
        "title": "libvt-player-examples-v1",
        "type": "object",
        "$defs": defs,
    }
