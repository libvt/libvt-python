"""Plain-text, ANSI/DEC VT, and HTML formatters for terminal snapshots."""

from __future__ import annotations

import collections.abc
import enum
import html
import itertools
import typing as t
from dataclasses import dataclass

from libvt._grid import RowLike, _Row, raw_width_bits, unpack_style
from libvt._ucd import CLUSTER_NONE, WidthRole, char_width, step_cluster
from libvt.config import DEFAULT_POLICY, DEFAULT_PROFILE, Policy, Profile
from libvt.modes import (
    ALT_SCREEN_MODES,
    DEC_PRIVATE_MASK,
    TRANSIENT_SNAPSHOT_MODES,
    Mode,
)
from libvt.style import (
    DEFAULT_APPEARANCE,
    DEFAULT_STYLE,
    AnsiColor,
    Color,
    Hyperlink,
    IndexedColor,
    Style,
    UnderlineStyle,
)
from libvt.views import CursorShape, RowView, _row_groups, _unwrapped_rows

if t.TYPE_CHECKING:
    from libvt.snapshot import Snapshot

_SAFE_URI_PREFIXES = ("https://", "http://", "mailto:")


class OutputFormat(enum.StrEnum):
    """Export target formats supported by :class:`Formatter`."""

    #: Right-trimmed plain text without escape sequences.
    PLAIN = "plain"
    #: ANSI/DEC VT stream with the active viewport, pen, and modes.
    VT = "vt"
    #: Self-contained ``<pre>`` HTML fragment with ``<span>`` SGR styling.
    HTML = "html"


@dataclass(frozen=True, slots=True)
class _VtPen:
    style: Style = DEFAULT_STYLE
    hyperlink: Hyperlink | None = None
    protected: bool = False


_DEFAULT_VT_PEN = _VtPen()


def _format_osc_rgb(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"rgb:{r:02x}{r:02x}/{g:02x}{g:02x}/{b:02x}{b:02x}"


def _color_sgr_tokens(color: Color, *, fg: bool) -> list[str]:
    if color is None:
        return ["39" if fg else "49"]
    if isinstance(color, AnsiColor):
        idx = int(color)
        if idx < 8:
            return [str((30 if fg else 40) + idx)]
        return [str((90 if fg else 100) + (idx - 8))]
    prefix = "38" if fg else "48"
    if isinstance(color, IndexedColor):
        return [f"{prefix};5;{color.index}"]
    return [f"{prefix};2;{color.r};{color.g};{color.b}"]


def _style_to_sgr(style: Style) -> str:
    if style == DEFAULT_STYLE:
        return "\x1b[0m"
    parts: list[str] = ["0"]
    if style.bold:
        parts.append("1")
    if style.dim:
        parts.append("2")
    if style.italic:
        parts.append("3")
    if style.underline == UnderlineStyle.SINGLE:
        parts.append("4")
    elif style.underline != UnderlineStyle.NONE:
        parts.append(f"4:{int(style.underline)}")
    if style.blink:
        parts.append("5")
    if style.reverse:
        parts.append("7")
    if style.hidden:
        parts.append("8")
    if style.strikethrough:
        parts.append("9")
    if style.overline:
        parts.append("53")
    if style.fg is not None:
        parts.extend(_color_sgr_tokens(style.fg, fg=True))
    if style.bg is not None:
        parts.extend(_color_sgr_tokens(style.bg, fg=False))
    if style.underline_color is not None:
        ul = style.underline_color
        if isinstance(ul, AnsiColor):
            parts.append(f"58:5:{int(ul)}")
        elif isinstance(ul, IndexedColor):
            parts.append(f"58:5:{ul.index}")
        else:
            parts.append(f"58:2::{ul.r}:{ul.g}:{ul.b}")
    return f"\x1b[{';'.join(parts)}m"


def _is_safe_uri(uri: str) -> bool:
    low = uri.lstrip().lower()
    return low.startswith(_SAFE_URI_PREFIXES)


def _vt_cell_pen(row: _Row, col: int) -> _VtPen:
    ext = row.ext_at(col)
    return _VtPen(
        style=unpack_style(row.attr_at(col), ext),
        hyperlink=ext.hyperlink if ext is not None else None,
        protected=ext is not None and ext.protected,
    )


def _vt_glyph_state(
    text: str,
    width: int,
    state: int,
    *,
    mode_2027: bool,
    profile: Profile,
) -> int | None:
    """Return the cluster state if printing *text* adds one glyph of *width*."""
    if not text:
        return None
    unicode = profile.unicode
    actual_width = char_width(text[0], ambiguous_width=unicode.ambiguous_width)
    for idx, ch in enumerate(text):
        extends, state, override = step_cluster(
            state,
            ord(ch),
            mode_2027=mode_2027,
            vs15_narrows=unicode.vs15_narrows_wide_emoji,
            vs16_always_wide=unicode.vs16_always_wide,
            ambiguous_width=unicode.ambiguous_width,
        )
        if extends != (idx > 0):
            return None
        if override >= 0:
            actual_width = override
    return state if actual_width == width else None


def _vt_wrap_position(
    snapshot: Snapshot, *, left: int, right: int
) -> tuple[int, int, int] | None:
    """Find the write position and captured glyph column for pending wrap."""
    cur = snapshot.cursor
    if not cur.pending_wrap or Mode.DECAWM not in snapshot.modes:
        return None
    edge = right if cur.col <= right else snapshot.cols - 1
    if cur.col != edge or edge < 0 or not 0 <= cur.row < snapshot.rows:
        return None
    row = snapshot._rows[cur.row]
    if edge >= row.text_used:
        return None
    role = raw_width_bits(row.attr_at(edge))
    if role == WidthRole.SPACER_HEAD:
        return None
    col = edge - 1 if role == WidthRole.SPACER_TAIL else edge
    if col < 0:
        return None
    last_col = snapshot.cols - 1
    if (
        col <= 1
        and cur.row > 0
        and raw_width_bits(snapshot._rows[cur.row - 1].attr_at(last_col))
        == WidthRole.SPACER_HEAD
    ):
        # Printing from the spacer head keeps the wide glyph paired across rows.
        margins = snapshot._scroll_region
        if (
            col == 0
            and role == WidthRole.SPACER_TAIL
            and (left, right) == (0, last_col)
            and cur.row - 1 != margins.bottom
            and (Mode.DECOM not in snapshot.modes or margins.top < cur.row)
        ):
            return cur.row - 1, last_col, col
        return None
    return cur.row, col, col


def _unwrapped_style_runs(
    rows: collections.abc.Sequence[RowLike],
) -> collections.abc.Iterator[tuple[str, Style, Hyperlink | None]]:
    def runs() -> collections.abc.Iterator[tuple[str, Style, Hyperlink | None]]:
        for row, padding in _unwrapped_rows(rows, include_styles=True):
            yield from (
                (run.text, run.style, run.hyperlink)
                for run in RowView(row).runs
                if run.text
            )
            if padding:
                yield " " * padding, DEFAULT_STYLE, None

    for (style, link), group in itertools.groupby(
        runs(), key=lambda item: (item[1], item[2])
    ):
        yield "".join(text for text, _, _ in group), style, link


class Formatter:
    r"""Serialize a :class:`~libvt.terminal.Snapshot` to plain text, VT, or HTML.

    Replay VT output into a fresh :class:`~libvt.terminal.Terminal` of the same
    size and profile.
    See :meth:`~libvt.terminal.Snapshot.format` for the VT export contract.

    Attributes
    ----------
    output_format : OutputFormat
        Target export format (``PLAIN``, ``VT``, or ``HTML``).
    policy : Policy
        URI and sequence policy applied during export.
    profile : Profile
        Terminal profile governing width and appearance rules.
    unwrap : bool
        When ``True``, join soft-wrapped continuation rows onto a single line
        in ``PLAIN`` and ``HTML`` output.

    Examples
    --------
    >>> from libvt.terminal import Formatter, OutputFormat, Terminal
    >>> term = Terminal(rows=2, cols=8)
    >>> term.feed(b"\x1b[31mhello world\x1b[0m")
    >>> Formatter(OutputFormat.PLAIN, unwrap=True).format_snapshot(term.committed)
    'hello world'
    """

    __slots__ = ("output_format", "policy", "profile", "unwrap")

    def __init__(
        self,
        output_format: OutputFormat = OutputFormat.PLAIN,
        *,
        policy: Policy = DEFAULT_POLICY,
        profile: Profile = DEFAULT_PROFILE,
        unwrap: bool = False,
    ) -> None:
        self.output_format = output_format
        self.policy = policy
        self.profile = profile
        self.unwrap = unwrap

    def format_snapshot(self, snapshot: Snapshot) -> str:
        """Render *snapshot* in :attr:`output_format`."""
        if self.output_format == OutputFormat.PLAIN:
            return snapshot.unwrapped_text if self.unwrap else snapshot.text
        if self.output_format == OutputFormat.VT:
            return self._render_vt(snapshot)
        return self._render_html(snapshot)

    def _render_vt(self, snapshot: Snapshot) -> str:
        out: list[str] = []
        export_modes = snapshot.modes - TRANSIENT_SNAPSHOT_MODES
        if Mode.DECCOLM in export_modes:
            if Mode.ALLOW_80_132 in export_modes:
                out.append("\x1b[?40h\x1b[?3h")
            else:
                out.append("\x1b[?40h\x1b[?3h\x1b[?40l")
        if not snapshot.active_is_alt:
            export_modes = export_modes - ALT_SCREEN_MODES
        else:
            for alt_mode in sorted(export_modes & ALT_SCREEN_MODES, key=int):
                code = int(alt_mode) & ~DEC_PRIVATE_MASK
                out.append(f"\x1b[?{code}h")
        mode_2027 = Mode.GRAPHEME_CLUSTERING in export_modes
        if not mode_2027:
            out.append("\x1b[?2027l")
        app = snapshot.appearance
        for ov_idx, ov_rgb in app.palette_overrides:
            out.append(f"\x1b]4;{ov_idx};{_format_osc_rgb(ov_rgb)}\x1b\\")
        if app.fg_rgb != self.profile.queries.fg_rgb:
            out.append(f"\x1b]10;{_format_osc_rgb(app.fg_rgb)}\x1b\\")
        if app.bg_rgb != self.profile.queries.bg_rgb:
            out.append(f"\x1b]11;{_format_osc_rgb(app.bg_rgb)}\x1b\\")
        if app.cursor_rgb != self.profile.queries.cursor_rgb:
            out.append(f"\x1b]12;{_format_osc_rgb(app.cursor_rgb)}\x1b\\")
        cur_pen = _DEFAULT_VT_PEN
        cluster_state = CLUSTER_NONE
        cols = snapshot.cols
        n_rows = len(snapshot._rows)

        def set_pen(pen: _VtPen) -> None:
            nonlocal cur_pen
            if pen.hyperlink != cur_pen.hyperlink:
                link = pen.hyperlink
                if link is None:
                    out.append("\x1b]8;;\x1b\\")
                else:
                    param = f"id={link.id}" if link.id else ""
                    out.append(f"\x1b]8;{param};{link.uri}\x1b\\")
            if pen.style != cur_pen.style:
                out.append(_style_to_sgr(pen.style))
            if pen.protected != cur_pen.protected:
                out.append('\x1b[1"q' if pen.protected else '\x1b[0"q')
            cur_pen = pen

        def set_grapheme_mode(enabled: bool) -> None:
            nonlocal mode_2027
            if enabled != mode_2027:
                out.append("\x1b[?2027h" if enabled else "\x1b[?2027l")
                mode_2027 = enabled

        def move_cursor(r: int, c: int) -> None:
            nonlocal cluster_state
            out.append(f"\x1b[{r + 1};{c + 1}H")
            cluster_state = CLUSTER_NONE

        def glyph_mode(text: str, width: int, anchor: int) -> tuple[bool, int] | None:
            for mode in (mode_2027, not mode_2027):
                state = _vt_glyph_state(
                    text, width, anchor, mode_2027=mode, profile=snapshot._profile
                )
                if state is not None:
                    return mode, state
            return None

        def write_glyph(r: int, c: int) -> None:
            nonlocal cluster_state
            row = snapshot._rows[r]
            text = row.char_at(c)
            width = 2 if raw_width_bits(row.attr_at(c)) == WidthRole.WIDE else 1
            variant = glyph_mode(text, width, cluster_state)
            if variant is None and cluster_state != CLUSTER_NONE:
                variant = glyph_mode(text, width, CLUSTER_NONE)
                if variant is not None:
                    if r > 0 and c == 0 and snapshot._rows[r - 1].wrapped:
                        prev = snapshot._rows[r - 1]
                        if (
                            raw_width_bits(prev.attr_at(cols - 1))
                            == WidthRole.SPACER_HEAD
                        ):
                            move_cursor(r - 1, cols - 1)
                        else:
                            # Consume pending wrap before addressing the row.
                            out.append(" ")
                            move_cursor(r, c)
                    else:
                        move_cursor(r, c)
            if variant is not None:
                mode, cluster_state = variant
                set_grapheme_mode(mode)
            out.append(text)

        for r_idx, row in enumerate(snapshot._rows):
            eff_wrapped = row.wrapped and r_idx + 1 < n_rows
            if r_idx > 0:
                prev_wrapped = snapshot._rows[r_idx - 1].wrapped
                if not prev_wrapped:
                    out.append("\r\n")
                    cluster_state = CLUSTER_NONE
                elif not eff_wrapped and row.text_used == 0 and cols > 0:
                    set_pen(_DEFAULT_VT_PEN)
                    out.append(f" \x1b[{r_idx + 1};1H\x1b[X")
                    cluster_state = CLUSTER_NONE
            if eff_wrapped:
                has_spacer_head = (
                    cols > 0
                    and raw_width_bits(row.attr_at(cols - 1))
                    == int(WidthRole.SPACER_HEAD)
                    and raw_width_bits(snapshot._rows[r_idx + 1].attr_at(0))
                    == int(WidthRole.WIDE)
                )
                limit = max(0, cols - 1) if has_spacer_head else cols
            else:
                limit = min(cols, row.text_used)
            for c in range(limit):
                rb = raw_width_bits(row.attr_at(c))
                if rb in (int(WidthRole.SPACER_TAIL), int(WidthRole.SPACER_HEAD)):
                    continue
                set_pen(_vt_cell_pen(row, c))
                write_glyph(r_idx, c)
            if not eff_wrapped and row.used > limit:
                cur_col_pos = limit
                span_c = limit
                row_used = min(cols, row.used)
                while span_c < row_used:
                    pen = _vt_cell_pen(row, span_c)
                    end_c = span_c + 1
                    while end_c < row_used and _vt_cell_pen(row, end_c) == pen:
                        end_c += 1
                    if pen != _DEFAULT_VT_PEN:
                        if cur_col_pos != span_c:
                            move_cursor(r_idx, span_c)
                            cur_col_pos = span_c
                        set_pen(pen)
                        if pen.protected or pen.hyperlink is not None:
                            out.append(" " * (end_c - span_c))
                            cur_col_pos = end_c
                        elif end_c == cols:
                            out.append("\x1b[K")
                        else:
                            out.append(f"\x1b[{end_c - span_c}X")
                    span_c = end_c
        margins = snapshot._scroll_region
        if (margins.top, margins.bottom) != (0, n_rows - 1):
            out.append(f"\x1b[{margins.top + 1};{margins.bottom + 1}r")
        left, right = 0, cols - 1
        if Mode.DECLRMM in export_modes:
            out.append("\x1b[?69h")
            left, right = margins.left, margins.right
            if (left, right) != (0, cols - 1):
                out.append(f"\x1b[{left + 1};{right + 1}s")
        positioned_modes = ALT_SCREEN_MODES | {Mode.DECLRMM, Mode.IRM}
        for mode in sorted(export_modes - positioned_modes, key=int):
            raw = int(mode)
            if raw & DEC_PRIVATE_MASK:
                code = raw & ~DEC_PRIVATE_MASK
                if mode not in (
                    Mode.DECCOLM,
                    Mode.DECAWM,
                    Mode.AUTO_REPEAT,
                    Mode.DECTCEM,
                    Mode.ALTERNATE_SCROLL,
                    Mode.GRAPHEME_CLUSTERING,
                ) and not (mode == Mode.ALLOW_80_132 and Mode.DECCOLM in export_modes):
                    out.append(f"\x1b[?{code}h")
            else:
                out.append(f"\x1b[{raw}h")
        if Mode.DECAWM not in export_modes:
            out.append("\x1b[?7l")
        if Mode.AUTO_REPEAT not in export_modes:
            out.append("\x1b[?8l")
        if Mode.DECTCEM not in export_modes:
            out.append("\x1b[?25l")
        if Mode.ALTERNATE_SCROLL not in export_modes:
            out.append("\x1b[?1007l")
        cur = snapshot.cursor
        if (cur.shape, cur.blinking) != (CursorShape.BLOCK, True):
            decscusr_map: dict[tuple[CursorShape, bool], int] = {
                (CursorShape.BLOCK, False): 2,
                (CursorShape.UNDERLINE, True): 3,
                (CursorShape.UNDERLINE, False): 4,
                (CursorShape.BAR, True): 5,
                (CursorShape.BAR, False): 6,
            }
            ps = decscusr_map.get((cur.shape, cur.blinking), 1)
            out.append(f"\x1b[{ps} q")
        origin = Mode.DECOM in export_modes
        row_offset, col_offset = (margins.top, left) if origin else (0, 0)
        wrap = _vt_wrap_position(snapshot, left=left, right=right)
        r, c, glyph_col = wrap if wrap is not None else (cur.row, cur.col, None)
        move_cursor(r - row_offset, c - col_offset)
        if glyph_col is not None:
            row = snapshot._rows[cur.row]
            set_pen(_vt_cell_pen(row, glyph_col))
            write_glyph(cur.row, glyph_col)
        set_grapheme_mode(Mode.GRAPHEME_CLUSTERING in export_modes)
        if Mode.IRM in export_modes:
            out.append("\x1b[4h")
        set_pen(snapshot._vt_pen)
        return "".join(out)

    def _render_html(self, snapshot: Snapshot) -> str:
        r"""Render *snapshot* as an HTML ``<pre class="libvt-screen">`` block.

        References
        ----------
        - `VT510 Video Terminal Programmer Information — DECSCNM
          <https://vt100.net/docs/vt510-rm/DECSCNM.html>`__

        Examples
        --------
        >>> from libvt.terminal import OutputFormat, Terminal
        >>> term = Terminal(rows=1, cols=4)
        >>> term.feed(b"\x1b[?5h\x1b[31mR")
        >>> "color:rgb(205,0,0)" in term.snapshot().format(OutputFormat.HTML)
        True
        """
        app = snapshot.appearance
        scr_fg, scr_bg = (
            (app.bg_rgb, app.fg_rgb) if app.reverse_video else (app.fg_rgb, app.bg_rgb)
        )
        if app.reverse_video or (scr_fg, scr_bg) != (
            DEFAULT_APPEARANCE.fg_rgb,
            DEFAULT_APPEARANCE.bg_rgb,
        ):
            pre_tag = (
                '<pre class="libvt-screen" '
                f'style="color:rgb({scr_fg[0]},{scr_fg[1]},{scr_fg[2]});'
                f'background-color:rgb({scr_bg[0]},{scr_bg[1]},{scr_bg[2]})">'
            )
        else:
            pre_tag = '<pre class="libvt-screen">'
        lines: list[str] = [pre_tag]
        allow_unsafe = self.policy.allow_unsafe_uris
        ul_styles = {
            UnderlineStyle.DOUBLE: "double",
            UnderlineStyle.CURLY: "wavy",
            UnderlineStyle.DOTTED: "dotted",
            UnderlineStyle.DASHED: "dashed",
        }
        for rows in _row_groups(snapshot._rows, unwrap=self.unwrap):
            runs = (
                _unwrapped_style_runs(rows)
                if self.unwrap
                else (
                    (run.text, run.style, run.hyperlink)
                    for run in RowView(rows[0]).runs
                )
            )
            chunks: list[str] = []
            for run_text, style, hyperlink in runs:
                escaped = html.escape(run_text)
                css: list[str] = []
                background: str | None = None
                if style.bold:
                    css.append("font-weight:bold")
                if style.dim:
                    css.append("opacity:0.65")
                if style.italic:
                    css.append("font-style:italic")
                if style.reverse:
                    fg_r, fg_g, fg_b = app.resolve_rgb(
                        style.bg,
                        default_rgb=scr_bg,
                    )
                    bg_r, bg_g, bg_b = app.resolve_rgb(
                        style.fg,
                        default_rgb=scr_fg,
                    )
                    css.append(f"color:rgb({fg_r},{fg_g},{fg_b})")
                    background = f"background-color:rgb({bg_r},{bg_g},{bg_b})"
                else:
                    if style.fg is not None:
                        fg_r, fg_g, fg_b = app.resolve_rgb(
                            style.fg,
                            default_rgb=scr_fg,
                        )
                        css.append(f"color:rgb({fg_r},{fg_g},{fg_b})")
                    if style.bg is not None:
                        bg_r, bg_g, bg_b = app.resolve_rgb(
                            style.bg,
                            default_rgb=scr_bg,
                        )
                        background = f"background-color:rgb({bg_r},{bg_g},{bg_b})"
                if background is not None and not style.hidden:
                    css.append(background)
                dec_lines: list[str] = []
                if style.underline != UnderlineStyle.NONE:
                    dec_lines.append("underline")
                if style.overline:
                    dec_lines.append("overline")
                if style.strikethrough:
                    dec_lines.append("line-through")
                if dec_lines:
                    css.append(f"text-decoration-line:{' '.join(dec_lines)}")
                ul_css = ul_styles.get(style.underline)
                if ul_css is not None:
                    css.append(f"text-decoration-style:{ul_css}")
                if style.underline_color is not None:
                    ur, ug, ub = app.resolve_rgb(
                        style.underline_color,
                        default_rgb=scr_fg,
                    )
                    css.append(f"text-decoration-color:rgb({ur},{ug},{ub})")
                span = (
                    f'<span style="{";".join(css)}">{escaped}</span>'
                    if css
                    else escaped
                )
                if hyperlink is not None and (
                    allow_unsafe or _is_safe_uri(hyperlink.uri)
                ):
                    href = html.escape(hyperlink.uri, quote=True)
                    span = f'<a href="{href}">{span}</a>'
                if style.hidden:
                    span = f'<span style="visibility:hidden">{span}</span>'
                    if background is not None:
                        span = f'<span style="{background}">{span}</span>'
                chunks.append(span)
            lines.append("".join(chunks))
        lines.append("</pre>")
        return "\n".join(lines)


__all__ = [
    "Formatter",
    "OutputFormat",
]
