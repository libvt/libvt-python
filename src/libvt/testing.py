"""Column-exact visual boxed screen formatting, serialization, and assertions."""

from __future__ import annotations

import collections.abc
import difflib
import re
import textwrap
import typing as t
from dataclasses import dataclass

from libvt._grid import raw_width_bits
from libvt._ucd import (
    WidthRole,
    display_width,
    sanitize_terminal_text,
    segment_graphemes,
)
from libvt.codec import format_explain
from libvt.config import DEFAULT_PROFILE, Profile, UnicodeBehavior
from libvt.exc import ScreenAssertionError
from libvt.modes import ALT_SCREEN_MODES, TRANSIENT_SNAPSHOT_MODES, Mode
from libvt.screen import RegionView, RowRun, RowView, Screen
from libvt.style import (
    DEFAULT_STYLE,
    AnsiColor,
    Hyperlink,
    IndexedColor,
    Style,
    UnderlineStyle,
)
from libvt.terminal import Snapshot, Terminal

if t.TYPE_CHECKING:
    from libvt.contrib.tmux.capture import TmuxCaptureResult


def _format_row_cells(snap: Snapshot, row_idx: int, width: int) -> str:
    row = snap._rows[row_idx]
    parts: list[str] = []
    cols_used = 0
    c = 0
    limit = min(width, snap.cols)
    while c < limit and cols_used < width:
        word = row.attr_at(c)
        rb = raw_width_bits(word)
        if rb == int(WidthRole.SPACER_TAIL):
            c += 1
            continue
        if rb == int(WidthRole.SPACER_HEAD):
            parts.append(" ")
            cols_used += 1
            c += 1
            continue
        cell_w = 2 if rb == int(WidthRole.WIDE) else 1
        if cols_used + cell_w > width:
            parts.append(" ")
            cols_used += 1
            break
        parts.append(sanitize_terminal_text(row.char_at(c)))
        cols_used += cell_w
        c += 1
    if cols_used < width:
        parts.append(" " * (width - cols_used))
    return "".join(parts)


def _pad_expected_line(
    line: str,
    width: int,
    *,
    mode_2027: bool = True,
    profile: Profile | None = None,
) -> str:
    """Pad or clip *line* to *width* display columns under *profile* rules.

    Parameters
    ----------
    line : str
        Expected visible line text prior to box framing.
    width : int
        Target display-column width inside the ``│..│`` frame.
    mode_2027 : bool
        Whether DEC mode ``?2027`` grapheme clustering is active.
    profile : Profile | None
        Optional terminal profile consulted for ``ambiguous_width`` and
        variation-selector rules.

    Returns
    -------
    str
        Sanitized text padded with spaces (or clipped cleanly on grapheme
        boundaries) to *width* columns.

    References
    ----------
    - `Unicode Standard Annex #11 — East Asian Width
      <https://www.unicode.org/reports/tr11/>`__

    Examples
    --------
    >>> from libvt.config import Profile, UnicodeBehavior
    >>> from libvt.testing import _pad_expected_line
    >>> cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    >>> _pad_expected_line("AΩX", 4, profile=cjk)
    'AΩX'
    >>> _pad_expected_line("AΩX", 4)
    'AΩX '
    """
    sanitized = sanitize_terminal_text(line)
    out: list[str] = []
    cols_used = 0
    for cluster in segment_graphemes(sanitized):
        cw = display_width(cluster, mode_2027=mode_2027, profile=profile)
        if cols_used + cw > width:
            break
        out.append(cluster)
        cols_used += cw
    if cols_used < width:
        out.append(" " * (width - cols_used))
    return "".join(out)


def format_screen_box(
    target: Terminal | Snapshot,
    *,
    rows: int | None = None,
    cols: int | None = None,
) -> str:
    """Render *target* inside a column-aligned Unicode ``┌──┐`` / ``│..│`` frame.

    Soft-wrapped rows display a ``W`` marker immediately right of the right
    border, and C0/C1/BiDi override codepoints are escaped safely.

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> from libvt.testing import format_screen_box
    >>> term = Terminal(rows=2, cols=8)
    >>> term.feed(b"wrapped_line")
    >>> print(format_screen_box(term.committed))
    ┌────────┐
    │wrapped_│W
    │line    │
    └────────┘
    """
    snap = target.snapshot() if isinstance(target, Terminal) else target
    h = snap.rows if rows is None else min(rows, snap.rows)
    w = snap.cols if cols is None else min(cols, snap.cols)
    border_h = "─" * w
    out = [f"┌{border_h}┐"]
    for r in range(h):
        content = _format_row_cells(snap, r, w)
        wrap_mark = "W" if snap._rows[r].wrapped else ""
        out.append(f"│{content}│{wrap_mark}")
    out.append(f"└{border_h}┘")
    return "\n".join(out)


def format_flight_recorder(target: Terminal) -> str:
    r"""Render compact flight-recorder state and recent disassembled VT bytes.

    Examples
    --------
    >>> from libvt.terminal import FlightRecorder, Terminal
    >>> from libvt.testing import format_flight_recorder
    >>> term = Terminal(rows=2, cols=8, recorder=FlightRecorder())
    >>> term.feed(b"\x1b[1;32mOK\x1b[0m")
    >>> "recent_bytes" in format_flight_recorder(term)
    True
    """
    modes_str = ", ".join(m.name for m in sorted(target.modes.enabled_modes(), key=int))
    lines = [
        "Flight Recorder:",
        (
            f"  cursor=({target.cursor.row}, {target.cursor.col}) "
            f"pending_wrap={target.cursor.pending_wrap} "
            f"alt={target.screens.active_is_alt} "
            f"parser={target.parser_state.name}"
        ),
        f"  modes=[{modes_str}]",
    ]
    if target.program_status is not None:
        ps = target.program_status
        lines.append(
            f"  program_status={ps.state.value} id={ps.id!r} progress={ps.progress}",
        )
    rec = target.recorder
    if rec is not None:
        tail = rec.tail(256)
        lines.append(f"  recent_bytes ({len(tail)}/{rec.total_bytes}B): {tail!r}")
        explained = format_explain(tail)
        if explained:
            lines.extend(f"    {ln}" for ln in explained.splitlines()[-12:])
    return "\n".join(lines)


def _raise_mismatch(
    target: Terminal | Snapshot,
    snap: Snapshot,
    expected_box: str,
    actual_box: str,
    cursor: tuple[int, int] | None,
) -> None:
    details = [
        "Screen state mismatch:",
        f"cursor actual=({snap.cursor.row}, {snap.cursor.col})"
        + (f" expected={cursor}" if cursor is not None else ""),
        "Expected:",
        expected_box,
        "Actual:",
        actual_box,
    ]
    if isinstance(target, Terminal):
        details.append(format_flight_recorder(target))
    raise ScreenAssertionError("\n".join(details))


def assert_screen(
    target: Terminal | Snapshot,
    expected: str | collections.abc.Sequence[str],
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target*'s literal visible text (and *cursor*) matches *expected*.

    Unlike :func:`assert_screen_box`, ``assert_screen`` never strips ``┌──┐``
    border glyphs, so applications drawing literal box-drawing borders match
    verbatim.

    Parameters
    ----------
    target : Terminal | Snapshot
        Live terminal or immutable snapshot under test.
    expected : str | Sequence[str]
        Expected visible text (dedented when passed as a multi-line string)
        or explicit sequence of right-trimmed row strings.
    cursor : tuple[int, int] | None, optional
        Expected zero-based ``(row, col)`` cursor coordinates, if checked.

    Raises
    ------
    ScreenAssertionError
        When visible lines or cursor coordinates differ from *expected*.

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> from libvt.testing import assert_screen
    >>> term = Terminal(rows=2, cols=10)
    >>> term.feed(b"ready\r\ndone")
    >>> assert_screen(term.committed, "ready\ndone", cursor=(1, 4))
    """
    snap = target.snapshot() if isinstance(target, Terminal) else target
    if isinstance(expected, str):
        cleaned = textwrap.dedent(expected).removeprefix("\n").removesuffix("\n")
        exp_lines = cleaned.split("\n") if cleaned else []
    else:
        exp_lines = list(expected)

    actual_text = snap.text
    act_lines = actual_text.split("\n") if actual_text else []

    cursor_ok = cursor is None or (snap.cursor.row, snap.cursor.col) == cursor
    if act_lines == exp_lines and cursor_ok:
        return

    preview_rows = min(snap.rows, max(len(exp_lines), len(act_lines), 1))
    prof = target.profile if isinstance(target, Terminal) else snap._profile
    mode_2027 = Mode.GRAPHEME_CLUSTERING in snap.modes
    max_exp_w = max(
        (display_width(x, mode_2027=mode_2027, profile=prof) for x in exp_lines),
        default=0,
    )
    max_act_w = max(
        (display_width(x, mode_2027=mode_2027, profile=prof) for x in act_lines),
        default=0,
    )
    preview_cols = min(snap.cols, max(max_exp_w, max_act_w, 12))

    actual_box = format_screen_box(snap, rows=preview_rows, cols=preview_cols)
    exp_border = "─" * preview_cols
    exp_box_lines = [f"┌{exp_border}┐"]
    for idx in range(preview_rows):
        line = exp_lines[idx] if idx < len(exp_lines) else ""
        padded = _pad_expected_line(
            line,
            preview_cols,
            mode_2027=mode_2027,
            profile=prof,
        )
        exp_box_lines.append(f"│{padded}│")
    exp_box_lines.append(f"└{exp_border}┘")
    _raise_mismatch(target, snap, "\n".join(exp_box_lines), actual_box, cursor)


def assert_screen_box(
    target: Terminal | Snapshot,
    expected: str,
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target* matches a ``┌──┐`` / ``│..│`` boxed diagram.

    Validates exact display-column width across every row, preserves interior
    and trailing spaces as well as blank rows, and checks soft-wrap flags via
    trailing ``│W`` markers outside the right pipe.

    Parameters
    ----------
    target : Terminal | Snapshot
        Live terminal or immutable snapshot under test.
    expected : str
        Boxed diagram matching :func:`format_screen_box` layout.
    cursor : tuple[int, int] | None, optional
        Expected zero-based ``(row, col)`` cursor coordinates, if checked.

    Raises
    ------
    ValueError
        When *expected* does not form a rectangular ``┌──┐`` / ``└──┘`` frame.
    ScreenAssertionError
        When screen dimensions, cell contents, soft-wrap flags, or cursor
        coordinates differ from *expected*.

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> from libvt.testing import assert_screen_box
    >>> term = Terminal(rows=2, cols=8)
    >>> term.feed("日本ok\r\ndone".encode())
    >>> assert_screen_box(
    ...     term.committed,
    ...     '''
    ...     ┌────────┐
    ...     │日本ok  │
    ...     │done    │
    ...     └────────┘
    ...     ''',
    ...     cursor=(1, 4),
    ... )
    """
    cleaned = textwrap.dedent(expected).removeprefix("\n").removesuffix("\n")
    raw_lines = cleaned.split("\n") if cleaned else []
    if len(raw_lines) < 3:
        msg = "expected box must contain top border, >=1 row, and bottom border"
        raise ValueError(msg)

    top = raw_lines[0]
    bottom = raw_lines[-1]
    if not (top.startswith("┌") and top.endswith("┐")):
        msg = f"expected box top border must match '┌─...─┐', got {top!r}"
        raise ValueError(msg)
    top_bars = top[1:-1]
    if not top_bars or any(ch != "─" for ch in top_bars):
        msg = f"expected box top border must contain only '─', got {top!r}"
        raise ValueError(msg)
    box_cols = len(top_bars)
    expected_bottom = f"└{'─' * box_cols}┘"
    if bottom != expected_bottom:
        msg = f"expected box bottom border {expected_bottom!r}, got {bottom!r}"
        raise ValueError(msg)

    snap = target.snapshot() if isinstance(target, Terminal) else target
    prof = target.profile if isinstance(target, Terminal) else snap._profile
    mode_2027 = Mode.GRAPHEME_CLUSTERING in snap.modes

    norm_lines = [top]
    for r_idx, raw_row in enumerate(raw_lines[1:-1]):
        if not raw_row.startswith("│"):
            msg = f"box row {r_idx} missing leading '│': {raw_row!r}"
            raise ValueError(msg)
        if raw_row.endswith("│W"):
            body = raw_row[1:-2]
            wrap_suffix = "W"
        elif raw_row.endswith("│"):
            body = raw_row[1:-1]
            wrap_suffix = ""
        else:
            msg = f"box row {r_idx} must end with '│' or '│W': {raw_row!r}"
            raise ValueError(msg)
        row_w = display_width(body, mode_2027=mode_2027, profile=prof)
        if row_w != box_cols:
            msg = (
                f"box row {r_idx} display width {row_w} != border width "
                f"{box_cols}: {raw_row!r}"
            )
            raise ValueError(msg)
        norm_lines.append(f"│{sanitize_terminal_text(body)}│{wrap_suffix}")
    norm_lines.append(bottom)
    expected_box = "\n".join(norm_lines)

    actual_box = format_screen_box(snap)
    cursor_ok = cursor is None or (snap.cursor.row, snap.cursor.col) == cursor
    if actual_box == expected_box and cursor_ok:
        return
    _raise_mismatch(target, snap, expected_box, actual_box, cursor)


class _SupportsTerminal(t.Protocol):
    @property
    def terminal(self) -> Terminal: ...


class _SupportsSnapshotProperty(t.Protocol):
    @property
    def snapshot(self) -> Snapshot: ...


class _SupportsSnapshotMethod(t.Protocol):
    def snapshot(self) -> Snapshot: ...


class _SupportsCaptureVt(t.Protocol):
    def capture_vt(self) -> TmuxCaptureResult: ...


type ScrubberSpec = tuple[str | re.Pattern[str], str]
type VtTarget = (
    Terminal
    | Snapshot
    | Screen
    | RegionView
    | TmuxCaptureResult
    | _SupportsTerminal
    | _SupportsSnapshotProperty
    | _SupportsSnapshotMethod
    | _SupportsCaptureVt
)


@dataclass(frozen=True, slots=True)
class VtScreenView:
    r"""Configured VT screen wrapper for boxed snapshot serialization.

    Attributes
    ----------
    target : VtTarget
        :class:`~libvt.terminal.Terminal`, :class:`~libvt.terminal.Snapshot`,
        :class:`~libvt.screen.Screen`, :class:`~libvt.screen.RegionView`,
        :class:`~libvt.contrib.tmux.capture.TmuxCaptureResult`, or duck-typed
        pane handle exposing ``.terminal``, ``.snapshot()``, or ``.capture_vt()``.
    diff : VtTarget | VtScreenView | None
        Optional baseline terminal or snapshot target; when set, serialization
        emits only the compact contextual delta from *diff* to *target*.
    scrubbers : tuple[ScrubberSpec, ...]
        Regex ``(pattern, replacement)`` pairs applied on top of any caller or
        extension scrubbers using regime-aware width normalization.
    region : tuple[int, int, int, int] | None
        Optional ``(start_row, end_row, start_col, end_col)`` slice extracted
        from *target* (and *diff* when given) prior to serialization.
    include_styles : bool | None
        Override for the ``styles:`` run-length ``SGR`` and hyperlink footer;
        ``None`` inherits the caller's or active extension's setting.
    include_cursor_shape : bool | None
        Override for ``shape=<CursorShape>`` in the cursor header tuple;
        ``None`` inherits the caller's or active extension's setting.

    Examples
    --------
    >>> from libvt import Terminal
    >>> from libvt.testing import VtScreenView, serialize_vt_snapshot, vt_screen
    >>> term = Terminal(rows=2, cols=14)
    >>> term.feed(b"job=9482  OK")
    >>> view = vt_screen(
    ...     term, scrubbers=[(r"job=\d+", "job=<ID>")], include_styles=False
    ... )
    >>> isinstance(view, VtScreenView) and view.include_styles is False
    True
    >>> "│job=<ID>  OK  │" in serialize_vt_snapshot(view)
    True
    """

    target: VtTarget
    diff: VtTarget | VtScreenView | None = None
    scrubbers: tuple[ScrubberSpec, ...] = ()
    region: tuple[int, int, int, int] | None = None
    include_styles: bool | None = None
    include_cursor_shape: bool | None = None


def vt_screen(
    target: VtTarget,
    *,
    diff: VtTarget | VtScreenView | None = None,
    scrubbers: collections.abc.Sequence[ScrubberSpec] = (),
    region: tuple[int, int, int, int] | None = None,
    include_styles: bool | None = None,
    include_cursor_shape: bool | None = None,
) -> VtScreenView:
    r"""Wrap *target* with scrubbing, slicing, or step-diff options.

    Parameters
    ----------
    target : VtTarget
        Terminal, screen, snapshot, capture result, or duck-typed pane handle.
    diff : VtTarget | VtScreenView | None, optional
        Previous terminal or snapshot state; when provided, serializes only the
        contextual diff between *diff* and *target* (``"(unchanged)"`` when equal).
    scrubbers : Sequence[ScrubberSpec], optional
        Additional ``(pattern, replacement)`` scrubbers applied for this view.
    region : tuple[int, int, int, int] | None, optional
        Half-open ``(start_row, end_row, start_col, end_col)`` viewport slice.
    include_styles : bool | None, optional
        Override whether the ``styles:`` footer is emitted.
    include_cursor_shape : bool | None, optional
        Override whether cursor shape is included in the header.

    Returns
    -------
    VtScreenView
        Immutable wrapper recognized by :func:`serialize_vt_snapshot`.

    Examples
    --------
    >>> from libvt import Terminal
    >>> from libvt.testing import serialize_vt_snapshot, vt_screen
    >>> term = Terminal(rows=2, cols=16)
    >>> term.feed(b"pid=4821  OK")
    >>> view = vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")])
    >>> "│pid=<PID> OK    │" in serialize_vt_snapshot(view)
    True
    """
    return VtScreenView(
        target=target,
        diff=diff,
        scrubbers=tuple(scrubbers),
        region=region,
        include_styles=include_styles,
        include_cursor_shape=include_cursor_shape,
    )


@dataclass(frozen=True, slots=True)
class _CellMeta:
    ch: str
    style: Style
    hyperlink: Hyperlink | None


def _compile_scrubbers(
    scrubbers: collections.abc.Sequence[ScrubberSpec],
) -> tuple[tuple[re.Pattern[str], str], ...]:
    return tuple(
        (re.compile(pat) if isinstance(pat, str) else pat, repl)
        for pat, repl in scrubbers
    )


def _format_style_token(style: Style, hyperlink: Hyperlink | None) -> str:
    parts: list[str] = []
    for attr_name, label in (
        ("bold", "bold"),
        ("dim", "dim"),
        ("italic", "italic"),
        ("blink", "blink"),
        ("reverse", "reverse"),
        ("hidden", "hidden"),
        ("strikethrough", "strike"),
        ("overline", "overline"),
    ):
        if getattr(style, attr_name):
            parts.append(label)
    if style.underline != UnderlineStyle.NONE:
        parts.append(
            "underline"
            if style.underline == UnderlineStyle.SINGLE
            else f"underline={style.underline.name.lower()}"
        )
    for prefix, color in (
        ("fg", style.fg),
        ("bg", style.bg),
        ("ul", style.underline_color),
    ):
        if color is None:
            continue
        if isinstance(color, AnsiColor):
            parts.append(f"{prefix}={color.name.lower()}")
        elif isinstance(color, IndexedColor):
            parts.append(f"{prefix}=idx({color.index})")
        else:
            parts.append(f"{prefix}=#{color.r:02x}{color.g:02x}{color.b:02x}")
    if hyperlink is not None:
        parts.append(f"link={sanitize_terminal_text(hyperlink.uri)}")
    return " ".join(parts)


def _canonical_modes(enabled: collections.abc.Set[Mode]) -> list[str]:
    baseline = (
        {
            Mode.DECAWM,
            Mode.AUTO_REPEAT,
            Mode.DECTCEM,
            Mode.ALTERNATE_SCROLL,
            Mode.GRAPHEME_CLUSTERING,
        }
        | ALT_SCREEN_MODES
        | TRANSIENT_SNAPSHOT_MODES
    )
    tokens = [m.name for m in sorted(enabled - baseline, key=int)]
    if Mode.DECAWM not in enabled:
        tokens.insert(0, "!DECAWM")
    return tokens


def _row_to_cells(row: RowView, *, trim_trailing_unstyled: bool) -> list[_CellMeta]:
    cells: list[_CellMeta] = []
    runs: tuple[RowRun, ...] = row.runs
    for idx, run in enumerate(runs):
        txt = sanitize_terminal_text(run.text)
        if (
            trim_trailing_unstyled
            and idx == len(runs) - 1
            and run.style == DEFAULT_STYLE
            and run.hyperlink is None
        ):
            txt = txt.rstrip(" ")
        cells.extend(_CellMeta(ch, run.style, run.hyperlink) for ch in txt)
    return cells


def _cells_width(
    cells: collections.abc.Sequence[_CellMeta],
    *,
    mode_2027: bool,
    profile: Profile,
) -> int:
    text = "".join(c.ch for c in cells)
    return sum(
        display_width(cluster, mode_2027=mode_2027, profile=profile)
        for cluster in segment_graphemes(text)
    )


def _display_col_to_char_idx(
    cells: list[_CellMeta],
    target_col: int,
    *,
    pad_spaces: bool,
    mode_2027: bool,
    profile: Profile,
) -> int:
    """Convert zero-based display *target_col* into a ``cells`` index."""
    col = 0
    pos = 0
    for cl in segment_graphemes("".join(c.ch for c in cells)):
        cw = display_width(cl, mode_2027=mode_2027, profile=profile)
        if col + cw > target_col and cw > 0:
            return pos
        col += cw
        pos += len(cl)
    if target_col > col and pad_spaces:
        extra = target_col - col
        cells.extend([_CellMeta(" ", DEFAULT_STYLE, None)] * extra)
        pos += extra
    return pos


def _scrub_cells(
    cells: list[_CellMeta],
    compiled: tuple[tuple[re.Pattern[str], str], ...],
    cursor_idx: int | None,
    *,
    mode_2027: bool = True,
    profile: Profile = DEFAULT_PROFILE,
) -> tuple[list[_CellMeta], int | None, list[tuple[int, int, int]]]:
    cur = cursor_idx
    edits: list[tuple[int, int, int]] = []
    for pat, raw_repl in compiled:
        repl = sanitize_terminal_text(raw_repl)
        matches = list(pat.finditer("".join(c.ch for c in cells)))
        if not matches:
            continue
        out: list[_CellMeta] = []
        new_edits: list[tuple[int, int, int]] = []
        new_cur = cur
        pos = 0
        p_idx, n_prev = 0, len(edits)
        for m_i, m in enumerate(matches):
            s, e = m.span()
            next_s = matches[m_i + 1].start() if m_i + 1 < len(matches) else len(cells)
            shift = len(out) - pos
            while p_idx < n_prev and edits[p_idx][1] <= s:
                ps, pe, pw = edits[p_idx]
                new_edits.append((ps + shift, pe + shift, pw))
                p_idx += 1
            out.extend(cells[pos:s])
            rep_start = len(out)
            sl = cells[s:e]
            old_n, new_n = e - s, len(repl)
            pre = 0
            while pre < old_n and pre < new_n and sl[pre].ch == repl[pre]:
                pre += 1
            suf = 0
            while (
                suf < (old_n - pre)
                and suf < (new_n - pre)
                and sl[old_n - 1 - suf].ch == repl[new_n - 1 - suf]
            ):
                suf += 1
            mid = sl[pre : old_n - suf]
            fill = next(
                (c for c in mid if c.style != DEFAULT_STYLE or c.hyperlink is not None),
                mid[0] if mid else (sl[0] if sl else None),
            )
            f_st = fill.style if fill is not None else DEFAULT_STYLE
            f_lk = fill.hyperlink if fill is not None else None
            for r_i, r_ch in enumerate(repl):
                if r_i < pre:
                    out.append(_CellMeta(r_ch, sl[r_i].style, sl[r_i].hyperlink))
                elif r_i >= new_n - suf:
                    src = sl[old_n - (new_n - r_i)]
                    out.append(_CellMeta(r_ch, src.style, src.hyperlink))
                else:
                    out.append(_CellMeta(r_ch, f_st, f_lk))
            rep_end = len(out)
            w_delta = _cells_width(
                out[rep_start:rep_end],
                mode_2027=mode_2027,
                profile=profile,
            ) - _cells_width(sl, mode_2027=mode_2027, profile=profile)
            eff_start, eff_end = rep_start, rep_end
            while p_idx < n_prev and edits[p_idx][0] < e:
                ps, pe, pw = edits[p_idx]
                w_delta += pw
                eff_start = min(eff_start, rep_start - max(0, s - ps))
                eff_end = max(eff_end, rep_end + min(max(0, pe - e), next_s - e))
                p_idx += 1
            new_edits.append((eff_start, eff_end, w_delta))
            if cur is not None:
                if pos <= cur <= s:
                    new_cur = (rep_start - s) + cur
                elif s < cur <= e:
                    new_cur = rep_end
            pos = e
        tail_shift = len(out) - pos
        if cur is not None and cur > pos:
            new_cur = len(out) + (cur - pos)
        out.extend(cells[pos:])
        while p_idx < n_prev:
            ps, pe, pw = edits[p_idx]
            new_edits.append((ps + tail_shift, pe + tail_shift, pw))
            p_idx += 1
        cells, cur, edits = out, new_cur, new_edits
    return cells, cur, edits


_BOX_DIVIDERS: t.Final[frozenset[str]] = frozenset("│┃║╎╏┆┇┊┋├┤╞╡╟╢╠╣┠┨┝┥▏▕▌▐")
_GAP_STOP_CHARS: t.Final[frozenset[str]] = _BOX_DIVIDERS | {"|"}


def _absorb_2d_slack(
    cells: list[_CellMeta],
    edits: list[tuple[int, int, int]],
    *,
    fixed_row: bool,
    cursor_idx: int | None,
) -> tuple[list[_CellMeta], int | None]:
    # Compensate per-edit display-width deltas inside box-bordered 2D cells (or
    # immediately adjacent padding columns) without mutating unbordered prose gaps.
    cur = cursor_idx
    if not edits:
        return cells, cur
    work_edits = [[s, e, d] for s, e, d in edits]

    def _is_space(i: int) -> bool:
        c = cells[i]
        return c.ch == " " and c.style == DEFAULT_STYLE and c.hyperlink is None

    def _scan_gap(start: int, step: int) -> tuple[int, int] | None:
        i, n = start, len(cells)
        while 0 <= i < n and cells[i].ch not in _GAP_STOP_CHARS:
            if _is_space(i):
                j = i
                while 0 <= j < n and _is_space(j):
                    j += step
                lo, hi = (i, j) if step > 0 else (j + 1, i + 1)
                if hi - lo >= 2:
                    return (lo, hi)
                i = j
            else:
                i += step
        return None

    def _delete_spaces(hi: int, count: int) -> None:
        nonlocal cur
        del_lo = hi - count
        del cells[del_lo:hi]
        if cur is not None and cur > del_lo:
            cur = max(del_lo, cur - count)
        for we in work_edits:
            if we[0] >= hi:
                we[0] -= count
            elif we[0] > del_lo:
                we[0] = del_lo
            if we[1] >= hi:
                we[1] -= count
            elif we[1] > del_lo:
                we[1] = del_lo

    def _insert_spaces(at: int, count: int) -> None:
        nonlocal cur
        cells[at:at] = [_CellMeta(" ", DEFAULT_STYLE, None)] * count
        if cur is not None and cur >= at:
            cur += count
        for we in work_edits:
            if we[0] >= at:
                we[0] += count
            if we[1] > at:
                we[1] += count

    for idx_e in range(len(work_edits) - 1, -1, -1):
        rep_start, rep_end, rem = work_edits[idx_e]
        if rem == 0:
            continue
        div_idx = next(
            (k for k in range(rep_end, len(cells)) if cells[k].ch in _BOX_DIVIDERS),
            None,
        )
        if div_idx is not None:
            has_left_div = any(
                cells[k].ch in _BOX_DIVIDERS for k in range(rep_start - 1, -1, -1)
            )
            if rem > 0:
                while rem > 0 and (gap := _scan_gap(rep_end, 1)) is not None:
                    eat = min(rem, (gap[1] - gap[0]) - 1)
                    _delete_spaces(gap[1], eat)
                    div_idx -= eat
                    rem -= eat
                if rem > 0 and has_left_div:
                    while rem > 0 and (gap := _scan_gap(rep_start - 1, -1)) is not None:
                        eat = min(rem, (gap[1] - gap[0]) - 1)
                        _delete_spaces(gap[1], eat)
                        rep_start, rep_end = work_edits[idx_e][0], work_edits[idx_e][1]
                        div_idx -= eat
                        rem -= eat
                if rem > 0 and div_idx > rep_end and _is_space(div_idx - 1):
                    _delete_spaces(div_idx, 1)
                    rem -= 1
            else:
                add = -rem
                if (gap := _scan_gap(rep_end, 1)) is not None:
                    _insert_spaces(gap[1], add)
                elif rep_end < div_idx and _is_space(rep_end):
                    _insert_spaces(rep_end + 1, add)
                elif has_left_div and (gap := _scan_gap(rep_start - 1, -1)) is not None:
                    _insert_spaces(gap[1], add)
                else:
                    _insert_spaces(div_idx, add)
            continue

        j = rep_end
        while j < len(cells) and _is_space(j):
            j += 1
        adj_gap = (rep_end, j) if j - rep_end >= 2 else None
        if not fixed_row:
            if rem > 0 and adj_gap is not None:
                eat = min(rem, (adj_gap[1] - adj_gap[0]) - 1)
                _delete_spaces(adj_gap[1], eat)
            continue

        eol_k = len(cells)
        while eol_k > rep_end and _is_space(eol_k - 1):
            eol_k -= 1
        eol_gap = (eol_k, len(cells)) if len(cells) - eol_k >= 2 else None
        gap = adj_gap or eol_gap
        if rem > 0:
            if gap is not None:
                keep = 0 if gap[1] == len(cells) else 1
                eat = min(rem, max(0, (gap[1] - gap[0]) - keep))
                if eat > 0:
                    _delete_spaces(gap[1], eat)
            elif len(cells) > rep_end and _is_space(len(cells) - 1):
                _delete_spaces(len(cells), 1)
        elif adj_gap is not None and adj_gap[1] < len(cells):
            _insert_spaces(adj_gap[1], -rem)
    return cells, cur


def _wrap_or_pad_cells(
    cells: list[_CellMeta],
    *,
    cols: int,
    allow_wrap: bool,
    cursor_idx: int | None,
    mode_2027: bool,
    profile: Profile,
) -> tuple[list[tuple[str, bool, list[str]]], tuple[int, int] | None]:
    clusters: list[tuple[str, int, Style, Hyperlink | None, int, int]] = []
    pos = 0
    for cl in segment_graphemes("".join(c.ch for c in cells)):
        cw = display_width(cl, mode_2027=mode_2027, profile=profile)
        m = cells[pos]
        clusters.append((cl, cw, m.style, m.hyperlink, pos, pos + len(cl)))
        pos += len(cl)

    rows_out: list[tuple[str, bool, list[str]]] = []
    cur_rc: tuple[int, int] | None = None
    c_idx, n_cl = 0, len(clusters)
    while True:
        col_used = 0
        txt: list[str] = []
        spans: list[tuple[int, int, Style, Hyperlink | None]] = []
        while c_idx < n_cl:
            cl, cw, st, lk, s_p, e_p = clusters[c_idx]
            if cw > cols:
                if (
                    cursor_idx is not None
                    and cur_rc is None
                    and s_p <= cursor_idx < e_p
                ):
                    cur_rc = (len(rows_out), col_used)
                c_idx += 1
                break
            if col_used + cw > cols:
                break
            if cursor_idx is not None and cur_rc is None and s_p <= cursor_idx < e_p:
                cur_rc = (len(rows_out), col_used)
            txt.append(cl)
            if cw > 0 and (st != DEFAULT_STYLE or lk is not None):
                if spans and spans[-1][1] == col_used and spans[-1][2:] == (st, lk):
                    spans[-1] = (spans[-1][0], col_used + cw, st, lk)
                else:
                    spans.append((col_used, col_used + cw, st, lk))
            col_used += cw
            c_idx += 1

        wrapped = allow_wrap and c_idx < n_cl
        if col_used < cols:
            txt.append(" " * (cols - col_used))
        span_strs = [
            f"[{sc}..{ec}]: {_format_style_token(st, lk)}" for sc, ec, st, lk in spans
        ]
        rows_out.append(("".join(txt), wrapped, span_strs))
        if not wrapped:
            if cursor_idx is not None and cur_rc is None:
                cur_rc = (len(rows_out) - 1, min(cols, col_used))
            break
    return rows_out, cur_rc


def _render_fixed_rows(
    vp_rows: collections.abc.Sequence[RowView],
    *,
    cols_n: int,
    compiled: tuple[tuple[re.Pattern[str], str], ...],
    cur_row: int | None,
    cur_col: int,
    include_styles: bool,
    keep_wrap_mark: bool,
    mode_2027: bool,
    profile: Profile,
) -> tuple[str, list[str], int]:
    border = "─" * cols_n
    box_lines = [f"┌{border}┐"]
    style_lines: list[str] = []
    out_col = cur_col
    for r, rv in enumerate(vp_rows):
        cells = _row_to_cells(rv, trim_trailing_unstyled=False)
        rem = cols_n - _cells_width(cells, mode_2027=mode_2027, profile=profile)
        if rem > 0:
            cells.extend([_CellMeta(" ", DEFAULT_STYLE, None)] * rem)
        c_in = (
            _display_col_to_char_idx(
                cells,
                cur_col,
                pad_spaces=False,
                mode_2027=mode_2027,
                profile=profile,
            )
            if cur_row is not None and r == cur_row
            else None
        )
        if compiled:
            cells, c_in, edits = _scrub_cells(
                cells,
                compiled,
                c_in,
                mode_2027=mode_2027,
                profile=profile,
            )
            cells, c_in = _absorb_2d_slack(
                cells,
                edits,
                fixed_row=True,
                cursor_idx=c_in,
            )
        packed, mapped = _wrap_or_pad_cells(
            cells,
            cols=cols_n,
            allow_wrap=False,
            cursor_idx=c_in,
            mode_2027=mode_2027,
            profile=profile,
        )
        if mapped is not None and cur_row is not None and r == cur_row:
            out_col = mapped[1]
        txt, _, sp = packed[0]
        w_mark = "W" if keep_wrap_mark and rv.wrapped else ""
        box_lines.append(f"│{txt}│{w_mark}")
        if include_styles:
            style_lines.extend(f"  r{r}{s}" for s in sp)
    box_lines.append(f"└{border}┘")
    return "\n".join(box_lines), style_lines, out_col


def _extract_target(data: object) -> tuple[object, set[str]] | None:
    from libvt.contrib.tmux.capture import TmuxCaptureResult

    if isinstance(data, TmuxCaptureResult):
        return data.snapshot, set(data.completeness.unexposed_fields)
    if isinstance(data, (Snapshot, RegionView, Screen)):
        return data, set()
    if isinstance(data, Terminal):
        return data.committed, set()
    term = getattr(data, "terminal", None)
    if isinstance(term, Terminal):
        return term.committed, set()
    snap = getattr(data, "snapshot", None)
    if isinstance(snap, Snapshot):
        return snap, set()
    if callable(snap):
        res = snap()
        if isinstance(res, Snapshot):
            return res, set()
    cap_vt = getattr(data, "capture_vt", None)
    if callable(cap_vt):
        res = cap_vt()
        if isinstance(res, TmuxCaptureResult):
            return res.snapshot, set(res.completeness.unexposed_fields)
    return None


def _slice_extracted(
    extracted: tuple[object, set[str]],
    region: tuple[int, int, int, int] | None,
) -> tuple[object, set[str]]:
    if region is None:
        return extracted
    view, unexposed = extracted
    r0, r1, c0, c1 = region
    if isinstance(view, (Snapshot, Screen)):
        return view[r0:r1, c0:c1], unexposed
    if isinstance(view, RegionView):
        return RegionView(view._rows[r0:r1], view._col_range[c0:c1]), unexposed
    return extracted


def serialize_vt_snapshot(
    target: VtTarget | VtScreenView,
    *,
    scrubbers: collections.abc.Sequence[ScrubberSpec] = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    r"""Serialize *target* into a canonical, escape-free boxed VT snapshot string.

    Parameters
    ----------
    target : VtTarget | VtScreenView
        :class:`~libvt.terminal.Terminal`, :class:`~libvt.terminal.Snapshot`,
        :class:`~libvt.screen.Screen`, :class:`~libvt.screen.RegionView`,
        :class:`~libvt.contrib.tmux.capture.TmuxCaptureResult`, :class:`VtScreenView`,
        or duck-typed pane wrapper exposing ``.terminal``, ``.snapshot()``, or
        ``.capture_vt()``.
    scrubbers : Sequence[ScrubberSpec], optional
        Regex ``(pattern, replacement)`` pairs applied during serialization.
    include_cursor_shape : bool, optional
        When ``True``, include ``shape=<CursorShape>`` in the cursor header tuple
        unless marked unexposed by ``tmux`` capture completeness metadata.
    include_styles : bool, optional
        When ``True``, append run-length ``styles:`` spans below the viewport box.

    Returns
    -------
    str
        Escape-free boxed snapshot text with metadata header and ``styles:``
        spans.

    Raises
    ------
    TypeError
        If *target* (or a :class:`VtScreenView`'s inner target) is not a supported
        terminal, snapshot, screen, region, or pane wrapper.

    Examples
    --------
    >>> from libvt import Terminal
    >>> from libvt.testing import serialize_vt_snapshot
    >>> term = Terminal(rows=2, cols=12)
    >>> term.feed(b"\x1b[1;32mREADY\x1b[0m")
    >>> print(serialize_vt_snapshot(term))
    size=12x2 cursor=(0,5,vis=True) alt=False modes=[]
    ┌────────────┐
    │READY       │
    │            │
    └────────────┘
    styles:
      r0[0..5]: bold fg=green
    """
    if isinstance(target, VtScreenView):
        merged_scrubbers = (*scrubbers, *target.scrubbers)
        eff_styles = (
            include_styles if target.include_styles is None else target.include_styles
        )
        eff_shape = (
            include_cursor_shape
            if target.include_cursor_shape is None
            else target.include_cursor_shape
        )
        cur_ext = _extract_target(target.target)
        if cur_ext is None:
            msg = (
                "Expected Terminal, Snapshot, Screen, RegionView, or VT pane wrapper, "
                f"got {type(target.target).__name__}"
            )
            raise TypeError(msg)
        cur_str = _serialize_extracted(
            _slice_extracted(cur_ext, target.region),
            scrubbers=merged_scrubbers,
            include_cursor_shape=eff_shape,
            include_styles=eff_styles,
        )
        if target.diff is not None:
            base_ext = _extract_target(target.diff)
            if base_ext is None:
                msg = (
                    "Expected Terminal, Snapshot, Screen, RegionView, or VT pane "
                    f"wrapper for diff, got {type(target.diff).__name__}"
                )
                raise TypeError(msg)
            base_str = _serialize_extracted(
                _slice_extracted(base_ext, target.region),
                scrubbers=merged_scrubbers,
                include_cursor_shape=eff_shape,
                include_styles=eff_styles,
            )
            if cur_str == base_str:
                return "(unchanged)"
            return "\n".join(
                format_vt_diff_lines(
                    cur_str,
                    base_str,
                    color=False,
                    context_lines=2,
                )
            )
        return cur_str

    extracted = _extract_target(target)
    if extracted is None:
        msg = (
            "Expected Terminal, Snapshot, Screen, RegionView, or VT pane wrapper, "
            f"got {type(target).__name__}"
        )
        raise TypeError(msg)
    return _serialize_extracted(
        extracted,
        scrubbers=scrubbers,
        include_cursor_shape=include_cursor_shape,
        include_styles=include_styles,
    )


def _serialize_extracted(
    extracted: tuple[object, set[str]],
    *,
    scrubbers: collections.abc.Sequence[ScrubberSpec] = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    view, unexposed = extracted
    compiled = _compile_scrubbers(scrubbers)

    if isinstance(view, RegionView):
        box, style_lines, _ = _render_fixed_rows(
            [view[r] for r in range(view.rows)],
            cols_n=view.cols,
            compiled=compiled,
            cur_row=None,
            cur_col=0,
            include_styles=include_styles,
            keep_wrap_mark=False,
            mode_2027=True,
            profile=DEFAULT_PROFILE,
        )
        out = f"size={view.cols}x{view.rows} region=True\n{box}"
        return f"{out}\nstyles:\n" + "\n".join(style_lines) if style_lines else out

    if isinstance(view, Screen):
        rows_n, cols_n, alt = view.rows, view.cols, view._is_alt
        cur_row, cur_col = view.cursor.row, view.cursor.col
        cur_vis, cur_shape = view.cursor.visible, view.cursor.shape
        modes_set: frozenset[Mode] = frozenset({Mode.DECAWM, Mode.GRAPHEME_CLUSTERING})
        profile = DEFAULT_PROFILE
    else:
        assert isinstance(view, Snapshot)
        rows_n, cols_n, alt = view.rows, view.cols, view.active_is_alt
        cur_row, cur_col = view.cursor.row, view.cursor.col
        cur_vis, cur_shape = view.cursor.visible, view.cursor.shape
        modes_set = view.modes
        profile = view._profile

    vp_rows = [view[r] for r in range(rows_n)]
    hist_rows = list(view.history) if not alt else []
    mode_2027 = Mode.GRAPHEME_CLUSTERING in modes_set
    autowrap = Mode.DECAWM in modes_set

    if not compiled and isinstance(view, Snapshot):
        box = format_screen_box(view)
        style_lines = [
            f"  r{r}[{run.start_col}..{run.end_col}]: "
            f"{_format_style_token(run.style, run.hyperlink)}"
            for r in range(rows_n)
            for run in vp_rows[r].runs
            if include_styles
            and (run.style != DEFAULT_STYLE or run.hyperlink is not None)
        ]
    elif not compiled or alt or not autowrap:
        box, style_lines, cur_col = _render_fixed_rows(
            vp_rows,
            cols_n=cols_n,
            compiled=compiled,
            cur_row=cur_row,
            cur_col=cur_col,
            include_styles=include_styles,
            keep_wrap_mark=True,
            mode_2027=mode_2027,
            profile=profile,
        )
    else:
        # Coalesce only contiguous soft-wrapped chains so OS path-length wraps match
        # without resurrecting scrollback rows cleared by ED 2 (Ctrl-L).
        prefix_hist: list[RowView] = []
        h_idx = len(hist_rows) - 1
        while h_idx >= 0 and hist_rows[h_idx].wrapped:
            prefix_hist.append(hist_rows[h_idx])
            h_idx -= 1
        prefix_hist.reverse()
        combined = prefix_hist + vp_rows
        cur_combined_row = len(prefix_hist) + cur_row
        last_active = max(
            cur_combined_row,
            max(
                (
                    i
                    for i, rv in enumerate(combined)
                    if rv.text
                    or rv.wrapped
                    or any(
                        r.style != DEFAULT_STYLE or r.hyperlink is not None
                        for r in rv.runs
                    )
                ),
                default=0,
            ),
        )
        active_rows = combined[: last_active + 1]
        repacked: list[tuple[str, bool, list[str]]] = []
        idx = 0
        while idx < len(active_rows):
            c_start = idx
            while idx < len(active_rows) - 1 and active_rows[idx].wrapped:
                idx += 1
            c_end = idx
            idx += 1
            logical: list[_CellMeta] = []
            cur_idx: int | None = None
            for r_i in range(c_start, c_end + 1):
                seg = _row_to_cells(
                    active_rows[r_i],
                    trim_trailing_unstyled=not active_rows[r_i].wrapped
                    and r_i == c_end,
                )
                if r_i == cur_combined_row:
                    rel_idx = _display_col_to_char_idx(
                        seg,
                        cur_col,
                        pad_spaces=True,
                        mode_2027=mode_2027,
                        profile=profile,
                    )
                    cur_idx = len(logical) + rel_idx
                logical.extend(seg)
            if compiled:
                logical, cur_idx, edits = _scrub_cells(
                    logical,
                    compiled,
                    cur_idx,
                    mode_2027=mode_2027,
                    profile=profile,
                )
                logical, cur_idx = _absorb_2d_slack(
                    logical,
                    edits,
                    fixed_row=False,
                    cursor_idx=cur_idx,
                )
            packed, mapped = _wrap_or_pad_cells(
                logical,
                cols=cols_n,
                allow_wrap=True,
                cursor_idx=cur_idx,
                mode_2027=mode_2027,
                profile=profile,
            )
            if mapped is not None:
                cur_row, cur_col = len(repacked) + mapped[0], mapped[1]
            repacked.extend(packed)

        if len(repacked) > rows_n:
            drop = len(repacked) - rows_n
            repacked = repacked[drop:]
            cur_row = max(0, cur_row - drop)
        while len(repacked) < rows_n:
            repacked.append((" " * cols_n, False, []))

        border = "─" * cols_n
        box_parts = [f"┌{border}┐"]
        style_lines = []
        for r, (txt, w_flag, sp) in enumerate(repacked):
            box_parts.append(f"│{txt}│{'W' if w_flag else ''}")
            if include_styles:
                style_lines.extend(f"  r{r}{s}" for s in sp)
        box_parts.append(f"└{border}┘")
        box = "\n".join(box_parts)

    shape_part = (
        f",shape={cur_shape.name}"
        if include_cursor_shape and "cursor_shape" not in unexposed
        else ""
    )
    modes_str = ",".join(_canonical_modes(modes_set))
    header = (
        f"size={cols_n}x{rows_n} "
        f"cursor=({cur_row},{cur_col},vis={cur_vis}{shape_part}) "
        f"alt={alt} modes=[{modes_str}]"
    )
    out = f"{header}\n{box}"
    return f"{out}\nstyles:\n" + "\n".join(style_lines) if style_lines else out


def _box_interior(line: str) -> str | None:
    stripped = line[2:] if line[:2] in ("- ", "+ ", "  ") else line
    if stripped.startswith("│") and ("│" in stripped[1:]):
        end = stripped.rfind("│")
        if end > 0:
            return stripped[1:end]
    return None


def _row_col_caret_and_summary(
    old_body: str,
    new_body: str,
    row_idx: int,
    *,
    box_cols: int | None = None,
) -> tuple[str, str]:
    def _is_cjk_profile(s: str) -> bool:
        if box_cols is None:
            return False
        clusters = list(segment_graphemes(s))
        w1 = sum(display_width(cl) for cl in clusters)
        if w1 < box_cols:
            cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
            return sum(display_width(cl, profile=cjk) for cl in clusters) == box_cols
        return False

    prof = (
        Profile(unicode=UnicodeBehavior(ambiguous_width=2))
        if (_is_cjk_profile(old_body) or _is_cjk_profile(new_body))
        else DEFAULT_PROFILE
    )

    def _expand(s: str) -> list[str]:
        cols: list[str] = []
        for cl in segment_graphemes(s):
            w = display_width(cl, profile=prof)
            if w <= 0:
                continue
            cols.append(cl)
            cols.extend("" for _ in range(w - 1))
        return cols

    ec, ac = _expand(old_body), _expand(new_body)
    max_len = max(len(ec), len(ac))
    diff_cols = [
        i
        for i in range(max_len)
        if (ec[i] if i < len(ec) else " ") != (ac[i] if i < len(ac) else " ")
    ]
    if not diff_cols:
        return "", ""
    c0, c1 = diff_cols[0], diff_cols[-1] + 1
    carets = "".join("^" if i in diff_cols else " " for i in range(max_len))
    old_seg = "".join(ec[c0:c1])
    new_seg = "".join(ac[c0:c1])
    summary = f"row {row_idx} cols {c0}..{c1}: {old_seg!r} -> {new_seg!r}"
    return f"  │{carets}│", summary


def format_vt_diff_lines(
    serialized_data: str,
    snapshot_data: str,
    *,
    color: bool = False,
    context_lines: int = 2,
    snapshot_style_fn: collections.abc.Callable[[str], str] | None = None,
    received_style_fn: collections.abc.Callable[[str], str] | None = None,
) -> list[str]:
    """Render diff-first summary lines followed by a contextual boxed diff.

    Parameters
    ----------
    serialized_data : str
        Received snapshot text from the current test run.
    snapshot_data : str
        Stored expected snapshot text.
    color : bool, optional
        When ``True`` and style callbacks are provided, emit ANSI-styled ``"- "``
        and ``"+ "`` lines instead of ASCII ``^`` caret lines.
    context_lines : int, optional
        Unchanged context lines retained around each changed hunk.
    snapshot_style_fn : Callable[[str], str] | None, optional
        Line styling callback for expected ``"- "`` lines.
    received_style_fn : Callable[[str], str] | None, optional
        Line styling callback for received ``"+ "`` lines.

    Returns
    -------
    list[str]
        Diff lines starting with ``header:``, ``row R cols C0..C1:``, and
        ``styles:`` summaries when *context_lines* > ``0``.

    Examples
    --------
    >>> from libvt import Terminal
    >>> from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot
    >>> old = Terminal(rows=1, cols=8)
    >>> old.feed(b"PASS")
    >>> new = Terminal(rows=1, cols=8)
    >>> new.feed(b"FAIL")
    >>> lines = format_vt_diff_lines(
    ...     serialize_vt_snapshot(new),
    ...     serialize_vt_snapshot(old),
    ... )
    >>> lines[0]
    "row 0 cols 0..4: 'PASS' -> 'FAIL'"
    """
    exp_lines = snapshot_data.splitlines()
    act_lines = serialized_data.splitlines()
    box_cols = next(
        (
            len(ln) - 2
            for ln in (*exp_lines, *act_lines)
            if ln.startswith("┌") and ln.endswith("┐")
        ),
        None,
    )

    summaries: list[str] = []
    if exp_lines and act_lines and exp_lines[0] != act_lines[0]:
        summaries.append(f"header: {exp_lines[0]} -> {act_lines[0]}")

    exp_boxes = [b for ln in exp_lines if (b := _box_interior(ln)) is not None]
    act_boxes = [b for ln in act_lines if (b := _box_interior(ln)) is not None]
    caret_by_pair: dict[tuple[str, str], str] = {}
    for r_idx in range(min(len(exp_boxes), len(act_boxes))):
        if exp_boxes[r_idx] != act_boxes[r_idx]:
            caret, summ = _row_col_caret_and_summary(
                exp_boxes[r_idx],
                act_boxes[r_idx],
                r_idx,
                box_cols=box_cols,
            )
            if caret:
                caret_by_pair[(exp_boxes[r_idx], act_boxes[r_idx])] = caret
            if summ and len(summaries) < 4:
                summaries.append(summ)

    if "styles:" in exp_lines or "styles:" in act_lines:
        exp_st = (
            exp_lines[exp_lines.index("styles:") + 1 :]
            if "styles:" in exp_lines
            else []
        )
        act_st = (
            act_lines[act_lines.index("styles:") + 1 :]
            if "styles:" in act_lines
            else []
        )
        if exp_st != act_st and len(summaries) < 5:
            summaries.append(f"styles: {exp_st!r} -> {act_st!r}")

    raw = [ln for ln in difflib.ndiff(exp_lines, act_lines) if not ln.startswith("? ")]
    body_out: list[str] = []
    idx = 0
    while idx < len(raw):
        if raw[idx].startswith("  "):
            start = idx
            while idx < len(raw) and raw[idx].startswith("  "):
                idx += 1
            block = raw[start:idx]
            if context_lines > 0:
                if len(block) <= context_lines * 2:
                    body_out.extend(block)
                else:
                    body_out.extend(
                        [*block[:context_lines], "  ...", *block[-context_lines:]]
                    )
            continue

        ln = raw[idx]
        if ln.startswith("- ") and idx + 1 < len(raw) and raw[idx + 1].startswith("+ "):
            nxt = raw[idx + 1]
            if (
                color
                and snapshot_style_fn is not None
                and received_style_fn is not None
            ):
                body_out.extend([snapshot_style_fn(ln), received_style_fn(nxt)])
            else:
                body_out.extend([ln, nxt])
                b_old, b_new = _box_interior(ln), _box_interior(nxt)
                if b_old is not None and b_new is not None:
                    caret_ln = (
                        caret_by_pair.get((b_old, b_new))
                        or _row_col_caret_and_summary(
                            b_old, b_new, 0, box_cols=box_cols
                        )[0]
                    )
                    if caret_ln:
                        body_out.append(caret_ln)
            idx += 2
            continue

        if color and snapshot_style_fn is not None and ln.startswith("- "):
            body_out.append(snapshot_style_fn(ln))
        elif color and received_style_fn is not None and ln.startswith("+ "):
            body_out.append(received_style_fn(ln))
        else:
            body_out.append(ln)
        idx += 1

    return [*summaries, *body_out] if summaries and context_lines > 0 else body_out


def _convert_nested(
    value: object,
    *,
    scrubbers: tuple[ScrubberSpec, ...],
    include_cursor_shape: bool,
    include_styles: bool,
) -> object:
    if isinstance(value, VtScreenView):
        return serialize_vt_snapshot(
            value,
            scrubbers=scrubbers,
            include_cursor_shape=include_cursor_shape,
            include_styles=include_styles,
        )
    extracted = _extract_target(value)
    if extracted is not None:
        return _serialize_extracted(
            extracted,
            scrubbers=scrubbers,
            include_cursor_shape=include_cursor_shape,
            include_styles=include_styles,
        )
    if isinstance(value, dict):
        return {
            k: _convert_nested(
                v,
                scrubbers=scrubbers,
                include_cursor_shape=include_cursor_shape,
                include_styles=include_styles,
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        items = [
            _convert_nested(
                v,
                scrubbers=scrubbers,
                include_cursor_shape=include_cursor_shape,
                include_styles=include_styles,
            )
            for v in value
        ]
        return tuple(items) if isinstance(value, tuple) else items
    return value


__all__ = [
    "ScrubberSpec",
    "VtScreenView",
    "VtTarget",
    "assert_screen",
    "assert_screen_box",
    "format_flight_recorder",
    "format_screen_box",
    "format_vt_diff_lines",
    "serialize_vt_snapshot",
    "vt_screen",
]
