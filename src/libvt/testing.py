"""Column-exact visual boxed screen formatting, serialization, and assertions."""

from __future__ import annotations

import collections.abc
import difflib
import itertools
import os
import pathlib
import re
import textwrap
import typing as t
from dataclasses import dataclass, field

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
from libvt.screen import Cell, RegionView, RowView, Screen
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


def _box_row_cells(row: RowView) -> list[str]:
    """Project the row slice as one string per captured column."""
    cells: list[str] = []
    width = len(row)
    for col in range(row.used):
        cell = row[col]
        if cell.width_role == WidthRole.SPACER_TAIL:
            cells.append(" " if col == 0 else "")
        elif cell.width_role == WidthRole.SPACER_HEAD or (
            cell.width_role == WidthRole.WIDE and col + 1 == width
        ):
            cells.append(" ")
        else:
            cells.append(sanitize_terminal_text(cell.text))
    cells.extend([" "] * (width - len(cells)))
    return cells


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
        content = "".join(_box_row_cells(snap[r][:w]))
        wrap_mark = "W" if snap[r].wrapped else ""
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
    prof = snap.profile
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
    prof = snap.profile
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


type ScrubberSpec = tuple[str | re.Pattern[str] | os.PathLike[str], str]


_URI = re.compile(
    r"(?<![A-Za-z0-9+./\\-])[A-Za-z][A-Za-z0-9+.-]*:"
    r"""[^\s\x00-\x1f\x7f<>"\\^`{|}]*"""
)


@dataclass(frozen=True, slots=True)
class _PathPattern:
    """Match a filesystem spelling in the text between URI tokens."""

    pattern: re.Pattern[str]
    drive_spelling: bool

    def outside_uris(
        self, text: str, before: str
    ) -> collections.abc.Iterator[tuple[int, int]]:
        scope = before + text
        offset = len(before)
        start = 0
        for uri in _URI.finditer(scope, offset):
            # A matching Windows drive can begin with the same bytes as a URI scheme.
            if (
                self.drive_spelling
                and self.pattern.match(scope, uri.start())
                and not scope.startswith("//", uri.start() + 2)
            ):
                continue
            yield start, uri.start() - offset
            start = uri.end() - offset
        yield start, len(text)


type _CompiledScrubbers = tuple[tuple[re.Pattern[str] | _PathPattern, str], ...]
# A URI column can carry the start column of an ambiguous drive spelling.
type _UriColumns = dict[int, int | None]


@dataclass(slots=True)
class _UriContext:
    before: str = ""
    columns: _UriColumns = field(default_factory=dict)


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
        Regex or literal path pairs applied after caller or extension scrubbers.
        The view resolves each path once. Equality uses the compiled rules.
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
    scrubbers: tuple[ScrubberSpec, ...] = field(default=(), compare=False)
    region: tuple[int, int, int, int] | None = None
    include_styles: bool | None = None
    include_cursor_shape: bool | None = None
    _compiled_scrubbers: _CompiledScrubbers = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Bind path providers for equality and for both frames of a diff."""
        object.__setattr__(
            self, "_compiled_scrubbers", _compile_scrubbers(self.scrubbers)
        )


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
        Additional :type:`ScrubberSpec` pairs applied within each visible row.
    region : tuple[int, int, int, int] | None, optional
        Half-open ``(start_row, end_row, start_col, end_col)`` viewport slice.
        Replacement glyphs use the source frame's width settings.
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
    >>> "│pid=<PID>  OK   │" in serialize_vt_snapshot(view)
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
    source: tuple[int, Cell] | None = None


def _compile_scrubber_pattern(
    pat: str | re.Pattern[str] | os.PathLike[str],
) -> re.Pattern[str] | _PathPattern:
    if isinstance(pat, str):
        return re.compile(pat)
    if isinstance(pat, re.Pattern):
        if not isinstance(pat.pattern, str):
            msg = "Expected str regex pattern for scrubber, got bytes pattern"
            raise TypeError(msg)
        return pat
    if isinstance(pat, os.PathLike):
        raw: str | bytes = os.fspath(pat)
        if not isinstance(raw, str):
            msg = f"Expected str path from PathLike scrubber, got {type(raw).__name__}"
            raise TypeError(msg)
        if not raw:
            msg = "PathLike scrubber path must not be empty"
            raise ValueError(msg)
        windows = isinstance(pat, pathlib.PureWindowsPath)
        drive_spelling = (
            raw[1:2] == ":"
            and raw[0].isascii()
            and raw[0].isalpha()
            and (windows or raw[2:3] == "\\")
        )
        if windows:
            parts = raw.replace("\\", "/").split("/")
            pattern = r"[\\/]".join(re.escape(part) for part in parts)
            if drive_spelling:
                letter = raw[0].lower()
                pattern = f"[{letter}{letter.upper()}]{pattern[1:]}"
        else:
            pattern = re.escape(raw)
        return _PathPattern(re.compile(pattern), drive_spelling=drive_spelling)
    msg = f"Expected str, re.Pattern, or os.PathLike scrubber, got {type(pat).__name__}"
    raise TypeError(msg)


def _compile_scrubbers(
    scrubbers: collections.abc.Sequence[ScrubberSpec],
) -> _CompiledScrubbers:
    return tuple((_compile_scrubber_pattern(pat), repl) for pat, repl in scrubbers)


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


def _row_to_cells(row: RowView) -> list[_CellMeta]:
    cells: list[_CellMeta] = []
    for col in range(row.used):
        cell = row[col]
        if cell.width_role == WidthRole.SPACER_TAIL and col > 0:
            continue
        if cell.width == 0 or col + cell.width > len(row):
            cells.append(_CellMeta(" ", cell.style, cell.hyperlink))
        else:
            cells.extend(
                _CellMeta(ch, cell.style, cell.hyperlink, (col, cell))
                for ch in sanitize_terminal_text(cell.text)
            )
    return cells


def _display_glyphs(
    cells: list[_CellMeta],
    *,
    mode_2027: bool,
    profile: Profile,
) -> collections.abc.Iterator[tuple[str, int, _CellMeta]]:
    start = 0
    for glyph in segment_graphemes("".join(cell.ch for cell in cells)):
        end = start + len(glyph)
        glyph_cells = cells[start:end]
        start = end
        captured: list[tuple[str, int, _CellMeta]] = []
        next_col: int | None = None
        for source, group in itertools.groupby(
            glyph_cells, key=lambda cell: cell.source
        ):
            if source is None:
                break
            col, original = source
            original_cells = list(group)
            text = "".join(cell.ch for cell in original_cells)
            if text != original.text or (next_col is not None and col != next_col):
                break
            captured.append((text, original.width, original_cells[0]))
            next_col = col + original.width
        else:
            # Source boundaries can differ from grapheme boundaries in legacy mode.
            yield from captured
            continue

        width = display_width(glyph, mode_2027=mode_2027, profile=profile)
        yield glyph, width, glyph_cells[0]


def _cursor_text_offset(
    cells: list[_CellMeta],
    target_col: int,
    *,
    mode_2027: bool,
    profile: Profile,
) -> tuple[int, int]:
    """Return the text index and column offset within or after the glyph."""
    col = pos = 0
    for cluster, width, _ in _display_glyphs(
        cells, mode_2027=mode_2027, profile=profile
    ):
        if col + width > target_col:
            break
        col += width
        pos += len(cluster)
    return pos, max(0, target_col - col)


def _captured_uri_contexts(
    source: Snapshot | Screen | RegionView, first: int, stop: int, col_start: int
) -> list[_UriContext]:
    result = [_UriContext() for _ in range(first, stop)]
    if not result:
        return result

    # Follow only recorded wraps in the source viewport.
    rows = tuple(source) if isinstance(source, RegionView) else source
    start = first
    while start > 0 and rows[start - 1].wrapped:
        start -= 1
    end = stop
    while end < source.rows and rows[end - 1].wrapped:
        end += 1

    chars: list[str] = []
    positions: list[tuple[int, int]] = []
    for r in range(start, end):
        row = rows[r].full_row
        used = row.used
        context = result[r - first] if first <= r < stop else None
        if context is not None:
            context.before = chars[-1][-1:] if chars else ""
            if col_start > used:
                context.before = " "
        for col in range(used):
            cell = row[col]
            if cell.width:
                text = sanitize_terminal_text(cell.text)
                chars.append(text)
                positions.extend([(r, col)] * len(text))
                if context is not None and col < col_start <= used and text:
                    context.before = text[-1:]
        if row.wrapped and r + 1 < end:
            if used < len(row):
                # An unwritten gap still separates tokens.
                chars.append(" ")
                positions.append((r, used))
            continue

        chain = "".join(chars)
        for uri in _URI.finditer(chain):
            origin_row, origin_col = positions[uri.start()]
            explicit_uri = chain.startswith("//", uri.start() + 2)
            for uri_row, uri_col in positions[uri.start() : uri.end()]:
                if first <= uri_row < stop:
                    columns = result[uri_row - first].columns
                    columns[uri_col] = (
                        origin_col
                        if uri_row == origin_row and not explicit_uri
                        else None
                    )
        chars.clear()
        positions.clear()
    return result


def _captured_uri_overlap(
    match: re.Match[str],
    cells: list[_CellMeta],
    uri_columns: _UriColumns,
    col_start: int,
    *,
    drive_spelling: bool,
) -> int | None:
    first = cells[match.start()].source
    drive_col = first[0] + col_start if drive_spelling and first is not None else None
    for index in range(match.start(), match.end()):
        source = cells[index].source
        if source is None:
            continue
        col = source[0] + col_start
        if col in uri_columns and (drive_col is None or uri_columns[col] != drive_col):
            return index
    return None


def _path_matches(
    pattern: _PathPattern,
    text: str,
    cells: list[_CellMeta],
    context: _UriContext,
    col_start: int,
    *,
    edited: bool,
) -> collections.abc.Iterator[re.Match[str]]:
    ranges = pattern.outside_uris(text, context.before) if edited else ((0, len(text)),)
    for start, stop in ranges:
        while (match := pattern.pattern.search(text, start, stop)) is not None:
            overlap = (
                _captured_uri_overlap(
                    match,
                    cells,
                    context.columns,
                    col_start,
                    drive_spelling=pattern.drive_spelling,
                )
                if context.columns
                else None
            )
            if overlap is None:
                yield match
                start = match.end()
            else:
                # An overlapping candidate can start past the protected cells.
                start = (match.start() if pattern.drive_spelling else overlap) + 1


def _scrub_cells(
    cells: list[_CellMeta],
    compiled: _CompiledScrubbers,
    cursor_idx: int | None,
    *,
    uri_context: _UriContext | None,
    col_start: int,
) -> tuple[list[_CellMeta], int | None]:
    original = cells
    cur = cursor_idx
    for pat, raw_repl in compiled:
        repl = sanitize_terminal_text(raw_repl)
        text = "".join(c.ch for c in cells)
        if isinstance(pat, _PathPattern):
            assert uri_context is not None
            matches = list(
                _path_matches(
                    pat,
                    text,
                    cells,
                    uri_context,
                    col_start,
                    edited=cells is not original and cells != original,
                )
            )
        else:
            matches = list(pat.finditer(text))
        if not matches:
            continue
        out: list[_CellMeta] = []
        new_cur = cur
        pos = 0
        for m in matches:
            s, e = m.span()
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
            out.extend(sl[:pre])
            out.extend(_CellMeta(ch, f_st, f_lk) for ch in repl[pre : new_n - suf])
            out.extend(sl[old_n - suf :])
            rep_end = len(out)
            if cur is not None:
                if s < cur <= e or s == e == cur:
                    new_cur = rep_end
                elif pos <= cur <= s:
                    new_cur = (rep_start - s) + cur
            pos = e
        if cur is not None and cur > pos:
            new_cur = len(out) + (cur - pos)
        out.extend(cells[pos:])
        cells, cur = out, new_cur
    return cells, cur


def _render_scrubbed_row(
    cells: list[_CellMeta],
    *,
    cols: int,
    cursor_idx: int | None,
    cursor_extra: int,
    mode_2027: bool,
    profile: Profile,
) -> tuple[str, list[str], int | None]:
    col = pos = 0
    cursor_col: int | None = None
    text: list[str] = []
    spans: list[tuple[int, int, Style, Hyperlink | None]] = []
    for cluster, width, cell in _display_glyphs(
        cells, mode_2027=mode_2027, profile=profile
    ):
        if col + width > cols:
            break
        end = col + width
        next_pos = pos + len(cluster)
        if cursor_idx is not None and pos <= cursor_idx < next_pos:
            cursor_col = col + min(cursor_extra, max(0, width - 1))
        if width > 0 and (cell.style != DEFAULT_STYLE or cell.hyperlink is not None):
            if spans and spans[-1][1:] == (col, cell.style, cell.hyperlink):
                spans[-1] = (spans[-1][0], end, cell.style, cell.hyperlink)
            else:
                spans.append((col, end, cell.style, cell.hyperlink))
        text.append(cluster)
        col, pos = end, next_pos

    if cursor_idx is not None and cursor_col is None:
        cursor_col = min(cols - 1, col + cursor_extra)
    text.append(" " * (cols - col))
    return (
        "".join(text),
        [
            f"[{start}..{end}]: {_format_style_token(style, link)}"
            for start, end, style, link in spans
        ],
        cursor_col,
    )


def _render_fixed_rows(
    view: Snapshot | Screen | RegionView,
    *,
    compiled: _CompiledScrubbers,
    uri_rows: collections.abc.Sequence[_UriContext],
    cur_row: int | None,
    cur_col: int,
    include_styles: bool,
    mode_2027: bool,
    profile: Profile,
) -> tuple[str, list[str], int]:
    width = view.cols
    border = "─" * width
    box_lines = [f"┌{border}┐"]
    style_lines: list[str] = []
    out_col = cur_col
    rows = view if isinstance(view, RegionView) else (view[r] for r in range(view.rows))
    for r, row in enumerate(rows):
        cells = _row_to_cells(row) if compiled else []
        cursor_idx: int | None = None
        extra = 0
        if compiled and r == cur_row:
            cursor_idx, extra = _cursor_text_offset(
                cells, cur_col, mode_2027=mode_2027, profile=profile
            )
        col_start = row.columns.start
        scrubbed, cursor_idx = _scrub_cells(
            cells,
            compiled,
            cursor_idx,
            uri_context=uri_rows[r] if uri_rows else None,
            col_start=col_start,
        )
        if scrubbed != cells:
            text, spans, mapped = _render_scrubbed_row(
                scrubbed,
                cols=width,
                cursor_idx=cursor_idx,
                cursor_extra=extra,
                mode_2027=mode_2027,
                profile=profile,
            )
            if mapped is not None:
                out_col = mapped
        else:
            text = sanitize_terminal_text(row.display_text)
            spans = [
                f"[{run.start_col - col_start}..{run.end_col - col_start}]: "
                f"{_format_style_token(run.style, run.hyperlink)}"
                for run in row.runs
                if include_styles
                and (run.style != DEFAULT_STYLE or run.hyperlink is not None)
            ]
        w_mark = "W" if not isinstance(view, RegionView) and row.wrapped else ""
        box_lines.append(f"│{text}│{w_mark}")
        if include_styles:
            style_lines.extend(f"  r{r}{span}" for span in spans)
    box_lines.append(f"└{border}┘")
    return "\n".join(box_lines), style_lines, out_col


def _extract_target(
    data: object,
) -> tuple[Snapshot | Screen | RegionView, set[str]] | None:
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


def _slice_view(
    view: Snapshot | Screen | RegionView,
    region: tuple[int, int, int, int],
) -> RegionView:
    r0, r1, c0, c1 = region
    return view[r0:r1, c0:c1]


def serialize_vt_snapshot(
    target: VtTarget | VtScreenView,
    *,
    scrubbers: collections.abc.Sequence[ScrubberSpec] = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    r"""Serialize one captured viewport as an escape-free box.

    A terminal supplies its committed frame. Visible row order and soft-wrap
    markers come from the captured grid. A standalone
    :class:`~libvt.screen.RegionView` uses the default profile and grapheme
    mode for replacement glyphs.

    Parameters
    ----------
    target : VtTarget | VtScreenView
        :class:`~libvt.terminal.Terminal`, :class:`~libvt.terminal.Snapshot`,
        :class:`~libvt.screen.Screen`, :class:`~libvt.screen.RegionView`,
        :class:`~libvt.contrib.tmux.capture.TmuxCaptureResult`, :class:`VtScreenView`,
        or duck-typed pane wrapper exposing ``.terminal``, ``.snapshot()``, or
        ``.capture_vt()``.
    scrubbers : Sequence[ScrubberSpec], optional
        Regex or literal path pairs applied to each visible row.
        See :type:`ScrubberSpec` for path matching rules.
        Replacements shift the rest of that row and remap its cursor column.
        Insertions shift a cursor at the insertion point with its cell.
        Text is clipped to the captured width at glyph boundaries.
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
        terminal, snapshot, screen, region, or pane wrapper, or if a pattern has
        an invalid type.
    ValueError
        If a path provider returns an empty string.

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
        return _serialize_view(
            target,
            scrubbers=_compile_scrubbers(scrubbers),
            include_cursor_shape=include_cursor_shape,
            include_styles=include_styles,
        )
    extracted = _extract_target(target)
    if extracted is None:
        msg = (
            "Expected Terminal, Snapshot, Screen, RegionView, or VT pane wrapper, "
            f"got {type(target).__name__}"
        )
        raise TypeError(msg)
    return _serialize_extracted(
        extracted,
        scrubbers=_compile_scrubbers(scrubbers),
        include_cursor_shape=include_cursor_shape,
        include_styles=include_styles,
    )


def _serialize_view(
    target: VtScreenView,
    *,
    scrubbers: _CompiledScrubbers,
    include_cursor_shape: bool,
    include_styles: bool,
) -> str:
    merged_scrubbers = (*scrubbers, *target._compiled_scrubbers)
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
        cur_ext,
        region=target.region,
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
            base_ext,
            region=target.region,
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


def _serialize_extracted(
    extracted: tuple[Snapshot | Screen | RegionView, set[str]],
    *,
    region: tuple[int, int, int, int] | None = None,
    scrubbers: _CompiledScrubbers = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    source, unexposed = extracted
    profile = DEFAULT_PROFILE if isinstance(source, RegionView) else source.profile
    mode_2027 = (
        not isinstance(source, Snapshot) or Mode.GRAPHEME_CLUSTERING in source.modes
    )
    view = source if region is None else _slice_view(source, region)
    uri_rows: collections.abc.Sequence[_UriContext] = ()
    if any(isinstance(pattern, _PathPattern) for pattern, _ in scrubbers):
        first = (
            0 if region is None else slice(region[0], region[1]).indices(source.rows)[0]
        )
        col_start = view.columns.start if isinstance(view, RegionView) else 0
        uri_rows = _captured_uri_contexts(source, first, first + view.rows, col_start)

    if isinstance(view, RegionView):
        box, style_lines, _ = _render_fixed_rows(
            view,
            compiled=scrubbers,
            uri_rows=uri_rows,
            cur_row=None,
            cur_col=0,
            include_styles=include_styles,
            mode_2027=mode_2027,
            profile=profile,
        )
        out = f"size={view.cols}x{view.rows} region=True\n{box}"
        return f"{out}\nstyles:\n" + "\n".join(style_lines) if style_lines else out

    if isinstance(view, Screen):
        alt = view.is_alt
        modes_set: frozenset[Mode] = frozenset({Mode.DECAWM, Mode.GRAPHEME_CLUSTERING})
    else:
        alt = view.active_is_alt
        modes_set = view.modes
    cursor = view.cursor
    box, style_lines, cur_col = _render_fixed_rows(
        view,
        compiled=scrubbers,
        uri_rows=uri_rows,
        cur_row=cursor.row,
        cur_col=cursor.col,
        include_styles=include_styles,
        mode_2027=mode_2027,
        profile=profile,
    )

    shape_part = (
        f",shape={cursor.shape.name}"
        if include_cursor_shape and "cursor_shape" not in unexposed
        else ""
    )
    modes_str = ",".join(_canonical_modes(modes_set))
    header = (
        f"size={view.cols}x{view.rows} "
        f"cursor=({cursor.row},{cur_col},vis={cursor.visible}{shape_part}) "
        f"alt={alt} modes=[{modes_str}]"
    )
    out = f"{header}\n{box}"
    return f"{out}\nstyles:\n" + "\n".join(style_lines) if style_lines else out


_CONTAINER_KEY_RE = re.compile(r"""^\s*(?:(['"])([^'"]+)\1|(\d+))\s*:\s*(.*)$""")
_STYLE_SPAN_RE = re.compile(r"^r\d+\[\d+\.\.\d+\]: ")
_DIFF_STYLE_LINE_RE = re.compile(r"^[-+]\s+r\d+\[\d+\.\.\d+\]: ")
_DIFF_BOX_MARKER_PREFIXES = (
    "- │",
    "+ │",
    "- ┌",
    "+ ┌",
    "- └",
    "+ └",
    "- size=",
    "+ size=",
    "- styles:",
    "+ styles:",
)
_NESTED_CONTAINER_PREFIXES = (
    "dict({",
    "list([",
    "tuple((",
    "set({",
    "frozenset({",
)


@dataclass(slots=True)
class _ParsedVtSection:
    label: str | None = None
    header: str | None = None
    box_cols: int | None = None
    rows: list[tuple[str, str]] = field(default_factory=list)
    styles: list[str] = field(default_factory=list)
    has_styles_block: bool = False
    is_diff_box: bool = False


def _top_border_cols(line: str, *, diff_prefixed: bool = False) -> int | None:
    rest = line[2:] if diff_prefixed and line[:2] in ("- ", "+ ", "  ") else line
    trimmed = rest.lstrip(" ")
    if trimmed.startswith("┌") and trimmed.endswith("┐") and len(trimmed) >= 2:
        return len(trimmed) - 2
    return None


def _is_bottom_border(line: str, *, diff_prefixed: bool = False) -> bool:
    rest = line[2:] if diff_prefixed and line[:2] in ("- ", "+ ", "  ") else line
    trimmed = rest.lstrip(" ")
    return trimmed.startswith("└") and trimmed.endswith("┘") and len(trimmed) >= 2


def _box_interior(
    line: str,
    *,
    diff_prefixed: bool = True,
) -> tuple[str, str] | None:
    rest = line[2:] if diff_prefixed and line[:2] in ("- ", "+ ", "  ") else line
    trimmed = rest.lstrip(" ")
    if trimmed.startswith("│") and ("│" in trimmed[1:]):
        end = trimmed.rfind("│")
        if end > 0 and trimmed[end + 1 :] in ("", "W"):
            indent = rest[: len(rest) - len(trimmed)]
            return indent, trimmed[1:end]
    return None


def _is_cjk_row(body: str, box_cols: int | None) -> bool:
    if box_cols is None:
        return False
    clusters = list(segment_graphemes(body))
    w1 = sum(display_width(cl) for cl in clusters)
    if w1 < box_cols:
        cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
        return sum(display_width(cl, profile=cjk) for cl in clusters) == box_cols
    return False


def _expand_row_cols(body: str, profile: Profile) -> list[str]:
    cols: list[str] = []
    for cl in segment_graphemes(body):
        w = display_width(cl, profile=profile)
        if w <= 0:
            continue
        cols.append(cl)
        cols.extend("" for _ in range(w - 1))
    return cols


def _row_col_caret_and_summary(
    old_body: str,
    new_body: str,
    row_idx: int,
    *,
    box_cols: int | None = None,
    indent: str = "",
) -> tuple[str, str]:
    prof = (
        Profile(unicode=UnicodeBehavior(ambiguous_width=2))
        if (_is_cjk_row(old_body, box_cols) or _is_cjk_row(new_body, box_cols))
        else DEFAULT_PROFILE
    )
    ec, ac = _expand_row_cols(old_body, prof), _expand_row_cols(new_body, prof)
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
    return f"  {indent}│{carets}│", summary


def _mark_section_as_diff(
    sections: list[_ParsedVtSection],
    entry_sec: _ParsedVtSection | None,
    label: str | None,
) -> _ParsedVtSection:
    if entry_sec is None:
        sec = _ParsedVtSection(label=label, is_diff_box=True)
        sections.append(sec)
        return sec
    entry_sec.is_diff_box = True
    entry_sec.header = None
    entry_sec.rows.clear()
    entry_sec.styles.clear()
    return entry_sec


def _parse_vt_sections(lines: list[str]) -> tuple[list[_ParsedVtSection], int]:
    sections: list[_ParsedVtSection] = []
    container_entries = 0
    in_triple_quote = False
    current_label: str | None = None
    in_box = False
    box_indent: str | None = None
    entry_is_diff = False
    entry_sec: _ParsedVtSection | None = None
    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        trimmed = ln.lstrip(" ")
        if in_triple_quote and trimmed.startswith("'''"):
            in_triple_quote = False
            in_box = False
            box_indent = None
            current_label = None
            entry_is_diff = False
            entry_sec = None
            idx += 1
            continue
        if not in_triple_quote and not in_box:
            if (m := _CONTAINER_KEY_RE.match(ln)) is not None:
                key_name = m.group(2) if m.group(2) is not None else m.group(3)
                rhs = m.group(4).strip()
                if rhs.startswith(_NESTED_CONTAINER_PREFIXES):
                    current_label = None
                else:
                    container_entries += 1
                    current_label = key_name
                    entry_is_diff = False
                    entry_sec = None
                    if rhs == "'''":
                        in_triple_quote = True
                idx += 1
                continue
            if trimmed == "'''":
                container_entries += 1
                in_triple_quote = True
                current_label = None
                entry_is_diff = False
                entry_sec = None
                idx += 1
                continue

        if _is_bottom_border(ln, diff_prefixed=False):
            in_box = False
            box_indent = None
            idx += 1
            continue

        if (
            trimmed.startswith(_DIFF_BOX_MARKER_PREFIXES)
            or _DIFF_STYLE_LINE_RE.match(trimmed) is not None
        ):
            entry_is_diff = True
            entry_sec = _mark_section_as_diff(sections, entry_sec, current_label)
            idx += 1
            continue

        if trimmed.startswith("size="):
            if entry_is_diff:
                entry_sec = _mark_section_as_diff(sections, entry_sec, current_label)
            else:
                entry_sec = _ParsedVtSection(label=current_label, header=trimmed)
                sections.append(entry_sec)
            idx += 1
            continue

        if (cols := _top_border_cols(ln, diff_prefixed=False)) is not None:
            in_box = True
            box_indent = ln[: len(ln) - len(trimmed)]
            if (
                entry_sec is not None
                and entry_sec.box_cols is None
                and not entry_sec.rows
                and not entry_sec.has_styles_block
            ):
                entry_sec.box_cols = cols
            elif not entry_is_diff:
                entry_sec = _ParsedVtSection(label=current_label, box_cols=cols)
                sections.append(entry_sec)
            else:
                entry_sec = _mark_section_as_diff(sections, entry_sec, current_label)
                entry_sec.box_cols = cols
            idx += 1
            continue

        if (row := _box_interior(ln, diff_prefixed=False)) is not None:
            row_indent, _ = row
            if in_box and box_indent is not None and row_indent != box_indent:
                entry_is_diff = True
                entry_sec = _mark_section_as_diff(sections, entry_sec, current_label)
            elif not entry_is_diff:
                if entry_sec is None:
                    entry_sec = _ParsedVtSection(label=current_label)
                    sections.append(entry_sec)
                entry_sec.rows.append(row)
            idx += 1
            continue

        if trimmed == "styles:":
            styles_indent = ln[: len(ln) - len(trimmed)]
            entry_prefix = f"{styles_indent}  "
            idx += 1
            matched_styles: list[str] = []
            saw_diff_style = False
            while idx < len(lines):
                st_ln = lines[idx]
                st_trimmed = st_ln.lstrip(" ")
                if _DIFF_STYLE_LINE_RE.match(st_trimmed) is not None:
                    saw_diff_style = True
                    idx += 1
                    continue
                if (
                    st_ln.startswith(entry_prefix)
                    and _STYLE_SPAN_RE.match(st_trimmed) is not None
                ):
                    matched_styles.append(st_trimmed.rstrip())
                    idx += 1
                else:
                    break
            if saw_diff_style or entry_is_diff:
                entry_is_diff = True
                entry_sec = _mark_section_as_diff(sections, entry_sec, current_label)
            elif matched_styles or entry_sec is not None:
                if entry_sec is None or entry_sec.has_styles_block:
                    entry_sec = _ParsedVtSection(label=current_label)
                    sections.append(entry_sec)
                entry_sec.has_styles_block = True
                entry_sec.styles.extend(matched_styles)
            continue

        idx += 1
    return sections, container_entries


def _pair_vt_sections(
    exp_sections: list[_ParsedVtSection],
    act_sections: list[_ParsedVtSection],
) -> list[tuple[str, _ParsedVtSection, _ParsedVtSection]]:
    exp_labels = [s.label for s in exp_sections]
    act_labels = [s.label for s in act_sections]
    if (
        exp_sections
        and act_sections
        and all(lbl is not None for lbl in exp_labels)
        and all(lbl is not None for lbl in act_labels)
        and len(set(exp_labels)) == len(exp_labels)
        and len(set(act_labels)) == len(act_labels)
    ):
        exp_by_label = {s.label: s for s in exp_sections if s.label is not None}
        return [
            (s_a.label, exp_by_label[s_a.label], s_a)
            for s_a in act_sections
            if s_a.label is not None and s_a.label in exp_by_label
        ]
    return [
        (
            s_a.label
            if s_a.label is not None and act_labels.count(s_a.label) == 1
            else f"#{idx}",
            s_e,
            s_a,
        )
        for idx, (s_e, s_a) in enumerate(zip(exp_sections, act_sections, strict=False))
    ]


def _find_diff_box_line_indices(raw: list[str]) -> set[int]:
    diff_indices: set[int] = set()
    box_start: int | None = None
    box_has_inner_diff = False
    idx = 0
    while idx < len(raw):
        inner = raw[idx][2:].lstrip(" ")
        if _top_border_cols(raw[idx], diff_prefixed=True) is not None:
            if box_start is None:
                box_start = idx
                box_has_inner_diff = False
            idx += 1
            continue
        if box_start is not None and inner.startswith(_DIFF_BOX_MARKER_PREFIXES):
            box_has_inner_diff = True
        if _is_bottom_border(raw[idx], diff_prefixed=True):
            end = idx
            while end + 1 < len(raw) and _is_bottom_border(
                raw[end + 1], diff_prefixed=True
            ):
                end += 1
            if box_start is not None and box_has_inner_diff:
                diff_indices.update(range(box_start, end + 1))
            box_start = None
            box_has_inner_diff = False
            idx = end + 1
            continue
        idx += 1

    for k, ln in enumerate(raw):
        if k in diff_indices:
            continue
        b = _box_interior(ln, diff_prefixed=True)
        if b is None:
            continue
        _, body = b
        if "^" in body and set(body) <= {" ", "^"}:
            prev = k - 1
            while prev >= 0:
                pb = _box_interior(raw[prev], diff_prefixed=True)
                if pb is not None and "^" in pb[1] and set(pb[1]) <= {" ", "^"}:
                    prev -= 1
                    continue
                break
            if prev >= 0 and raw[prev][2:].lstrip(" ").startswith(("+ │", "- │")):
                diff_indices.add(k)
    return diff_indices


def _format_styles_summary(exp_norm: list[str], act_norm: list[str]) -> str | None:
    if exp_norm == act_norm:
        return None
    exp_set = set(exp_norm)
    act_set = set(act_norm)
    exp_only = [s for s in exp_norm if s not in act_set]
    act_only = [s for s in act_norm if s not in exp_set]
    if not exp_only and not act_only:
        exp_only = [
            exp_norm[i]
            for i in range(len(exp_norm))
            if i >= len(act_norm) or exp_norm[i] != act_norm[i]
        ]
        act_only = [
            act_norm[i]
            for i in range(len(act_norm))
            if i >= len(exp_norm) or act_norm[i] != exp_norm[i]
        ]

    def _fmt_side(side: list[str]) -> str:
        if not side:
            return "(none)"
        head = ", ".join(side[:3])
        return f"{head} (+{len(side) - 3} more)" if len(side) > 3 else head

    return f"styles: {_fmt_side(exp_only)} -> {_fmt_side(act_only)}"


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
    default_box_cols = next(
        (
            cols
            for ln in (*exp_lines, *act_lines)
            if (cols := _top_border_cols(ln, diff_prefixed=False)) is not None
        ),
        None,
    )
    exp_sections, exp_entries = _parse_vt_sections(exp_lines)
    act_sections, act_entries = _parse_vt_sections(act_lines)
    paired_sections = _pair_vt_sections(exp_sections, act_sections)
    use_section_prefix = (
        len(exp_sections) > 1
        or len(act_sections) > 1
        or exp_entries > 1
        or act_entries > 1
    )

    header_summaries: list[str] = []
    if exp_sections or act_sections:
        for tag, sec_e, sec_a in paired_sections:
            if sec_e.is_diff_box or sec_a.is_diff_box:
                continue
            if (
                sec_e.header is not None
                and sec_a.header is not None
                and sec_e.header != sec_a.header
                and len(header_summaries) < 2
            ):
                prefix = f"[{tag}] " if use_section_prefix else ""
                header_summaries.append(
                    f"{prefix}header: {sec_e.header} -> {sec_a.header}"
                )
    elif (
        exp_entries == 0
        and act_entries == 0
        and exp_lines
        and act_lines
        and exp_lines[0] != act_lines[0]
    ):
        header_summaries.append(f"header: {exp_lines[0]} -> {act_lines[0]}")

    row_summaries: list[str] = []
    caret_by_pair: dict[tuple[str, str, str], str] = {}
    for tag, sec_e, sec_a in paired_sections:
        if sec_e.is_diff_box or sec_a.is_diff_box:
            continue
        sec_cols = (
            sec_a.box_cols
            if sec_a.box_cols is not None
            else (sec_e.box_cols if sec_e.box_cols is not None else default_box_cols)
        )
        prefix = f"[{tag}] " if use_section_prefix else ""
        for r_idx in range(min(len(sec_e.rows), len(sec_a.rows))):
            _, exp_body = sec_e.rows[r_idx]
            act_indent, act_body = sec_a.rows[r_idx]
            if exp_body != act_body:
                caret, summ = _row_col_caret_and_summary(
                    exp_body,
                    act_body,
                    r_idx,
                    box_cols=sec_cols,
                    indent=act_indent,
                )
                if caret:
                    caret_by_pair[(act_indent, exp_body, act_body)] = caret
                if summ and len(row_summaries) < 4:
                    row_summaries.append(f"{prefix}{summ}")

    style_summaries: list[str] = []
    for tag, sec_e, sec_a in paired_sections:
        if sec_e.is_diff_box or sec_a.is_diff_box:
            continue
        st_summ = _format_styles_summary(sec_e.styles, sec_a.styles)
        if st_summ is not None and len(style_summaries) < 2:
            prefix = f"[{tag}] " if use_section_prefix else ""
            style_summaries.append(f"{prefix}{st_summ}")

    summaries = [*header_summaries, *row_summaries, *style_summaries]
    raw = [ln for ln in difflib.ndiff(exp_lines, act_lines) if not ln.startswith("? ")]
    diff_box_indices = _find_diff_box_line_indices(raw)
    body_out: list[str] = []
    active_box_cols = default_box_cols
    idx = 0
    while idx < len(raw):
        if raw[idx].startswith("  "):
            start = idx
            while idx < len(raw) and raw[idx].startswith("  "):
                if (cols := _top_border_cols(raw[idx], diff_prefixed=True)) is not None:
                    active_box_cols = cols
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

        minus_start = idx
        while idx < len(raw) and raw[idx].startswith("- "):
            if (cols := _top_border_cols(raw[idx], diff_prefixed=True)) is not None:
                active_box_cols = cols
            idx += 1
        minus_run = raw[minus_start:idx]

        plus_start = idx
        while idx < len(raw) and raw[idx].startswith("+ "):
            if (cols := _top_border_cols(raw[idx], diff_prefixed=True)) is not None:
                active_box_cols = cols
            idx += 1
        plus_run = raw[plus_start:idx]

        if not minus_run and not plus_run:
            body_out.append(raw[idx])
            idx += 1
            continue

        minus_rows = [b for ln in minus_run if (b := _box_interior(ln)) is not None]
        plus_rows = [b for ln in plus_run if (b := _box_interior(ln)) is not None]
        if (
            minus_run
            and plus_run
            and diff_box_indices.isdisjoint(range(minus_start, idx))
            and len(minus_rows) == len(minus_run)
            and len(plus_rows) == len(plus_run)
            and len({ind for ind, _ in (*minus_rows, *plus_rows)}) == 1
        ):
            hunk_prof = (
                Profile(unicode=UnicodeBehavior(ambiguous_width=2))
                if any(
                    _is_cjk_row(body, active_box_cols)
                    for _, body in (*minus_rows, *plus_rows)
                )
                else DEFAULT_PROFILE
            )
            widths = {
                len(_expand_row_cols(body, hunk_prof))
                for _, body in (*minus_rows, *plus_rows)
            }
            if len(widths) == 1:
                color_pair = (
                    color
                    and snapshot_style_fn is not None
                    and received_style_fn is not None
                )
                paired = min(len(minus_run), len(plus_run))
                for i in range(paired):
                    m_ln, p_ln = minus_run[i], plus_run[i]
                    row_indent, b_old = minus_rows[i]
                    _, b_new = plus_rows[i]
                    if (
                        color_pair
                        and snapshot_style_fn is not None
                        and received_style_fn is not None
                    ):
                        body_out.extend(
                            [snapshot_style_fn(m_ln), received_style_fn(p_ln)]
                        )
                    else:
                        body_out.extend([m_ln, p_ln])
                        caret_ln = (
                            caret_by_pair.get((row_indent, b_old, b_new))
                            or _row_col_caret_and_summary(
                                b_old,
                                b_new,
                                0,
                                box_cols=active_box_cols,
                                indent=row_indent,
                            )[0]
                        )
                        if caret_ln:
                            body_out.append(caret_ln)
                if color_pair and snapshot_style_fn is not None:
                    body_out.extend(
                        snapshot_style_fn(m_ln) for m_ln in minus_run[paired:]
                    )
                else:
                    body_out.extend(minus_run[paired:])
                if color_pair and received_style_fn is not None:
                    body_out.extend(
                        received_style_fn(p_ln) for p_ln in plus_run[paired:]
                    )
                else:
                    body_out.extend(plus_run[paired:])
                continue

        if color and snapshot_style_fn is not None:
            body_out.extend(snapshot_style_fn(m_ln) for m_ln in minus_run)
        else:
            body_out.extend(minus_run)
        if color and received_style_fn is not None:
            body_out.extend(received_style_fn(p_ln) for p_ln in plus_run)
        else:
            body_out.extend(plus_run)

    return [*summaries, *body_out] if summaries and context_lines > 0 else body_out


def _convert_nested(
    value: object,
    *,
    scrubbers: _CompiledScrubbers,
    include_cursor_shape: bool,
    include_styles: bool,
) -> object:
    if isinstance(value, VtScreenView):
        return _serialize_view(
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
