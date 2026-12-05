"""Column-exact visual boxed screen formatting, serialization, and assertions."""

from __future__ import annotations

import bisect
import collections.abc
import contextlib
import difflib
import inspect
import itertools
import json
import os
import pathlib
import re
import textwrap
import threading
import typing as t
from dataclasses import dataclass, field

from libvt._ucd import (
    CLUSTER_NONE,
    WidthRole,
    display_width,
    sanitize_terminal_text,
    segment_graphemes,
    step_cluster,
)
from libvt.codec import format_explain
from libvt.config import DEFAULT_PROFILE, Profile, UnicodeBehavior
from libvt.exc import ScreenAssertionError
from libvt.modes import ALT_SCREEN_MODES, TRANSIENT_SNAPSHOT_MODES, Mode
from libvt.recorder import find_flight_recorder
from libvt.screen import Screen
from libvt.snapshot import Snapshot
from libvt.style import (
    DEFAULT_STYLE,
    AnsiColor,
    Hyperlink,
    IndexedColor,
    Style,
    UnderlineStyle,
)
from libvt.terminal import Terminal
from libvt.views import Cell, RegionView, RowView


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


def _segment_expected(text: str, *, mode_2027: bool = True) -> list[str]:
    """Segment *text* into UAX #29 clusters or legacy-mode glyphs."""
    if not text:
        return []
    if mode_2027:
        return segment_graphemes(text)
    clusters: list[str] = []
    buf: list[str] = [text[0]]
    _, state, _ = step_cluster(CLUSTER_NONE, ord(text[0]), mode_2027=False)
    for ch in text[1:]:
        extends, state, _ = step_cluster(state, ord(ch), mode_2027=False)
        if extends:
            buf.append(ch)
        else:
            clusters.append("".join(buf))
            buf = [ch]
    clusters.append("".join(buf))
    return clusters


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
    for cluster in _segment_expected(sanitized, mode_2027=mode_2027):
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

    A :class:`~libvt.terminal.Terminal` is captured from the live working
    buffer via :meth:`~libvt.terminal.Terminal.snapshot`, including uncommitted
    writes inside an open ``?2026`` synchronized update. Pass
    :attr:`~libvt.terminal.Terminal.committed` to render the last committed
    frame. Soft-wrapped rows display a ``W`` marker immediately right of the
    right border, and C0/C1/BiDi override codepoints are escaped safely.

    Parameters
    ----------
    target : Terminal | Snapshot
        Live terminal (read via :meth:`~libvt.terminal.Terminal.snapshot`) or
        an immutable :class:`~libvt.snapshot.Snapshot` such as
        ``term.committed``.
    rows : int | None, optional
        Maximum viewport rows to include. Defaults to all rows.
    cols : int | None, optional
        Maximum viewport columns to include. Defaults to all columns.

    Returns
    -------
    str
        Column-aligned box text with optional trailing ``W`` wrap markers.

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
    rec = find_flight_recorder(target.recorder)
    if rec is not None:
        tail = rec.tail(256)
        lines.append(f"  recent_bytes ({len(tail)}/{rec.total_bytes}B): {tail!r}")
        explained = format_explain(tail)
        if explained:
            lines.extend(f"    {ln}" for ln in explained.splitlines()[-12:])
    return "\n".join(lines)


type _MismatchObserver = collections.abc.Callable[
    [ScreenAssertionError, Terminal | Snapshot, Snapshot, list[str] | None, str | None],
    None,
]
_mismatch_lock = threading.Lock()
_mismatch_observers: list[_MismatchObserver] = []


@contextlib.contextmanager
def _observe_mismatches(
    observer: _MismatchObserver,
) -> collections.abc.Generator[None]:
    with _mismatch_lock:
        _mismatch_observers.append(observer)
    try:
        yield
    finally:
        with _mismatch_lock:
            _mismatch_observers.remove(observer)


def _raise_mismatch(
    target: Terminal | Snapshot,
    snap: Snapshot,
    expected_box: str,
    actual_box: str,
    cursor: tuple[int, int] | None,
    *,
    expected: list[str] | None = None,
    difference: str | None = None,
) -> None:
    details = [
        "Screen state mismatch:",
        f"cursor actual=({snap.cursor.row}, {snap.cursor.col})"
        + (f" expected={cursor}" if cursor is not None else ""),
    ]
    if difference is not None:
        details.append(difference)
    details.extend(("Expected:", expected_box, "Actual:", actual_box))
    if isinstance(target, Terminal):
        details.append(format_flight_recorder(target))
    error = ScreenAssertionError("\n".join(details))
    with _mismatch_lock:
        observers = tuple(_mismatch_observers)
    for observer in observers:
        observer(error, target, snap, expected, difference)
    raise error


def _first_screen_difference(
    snap: Snapshot,
    expected: list[str],
    actual: list[str],
    cursor: tuple[int, int] | None,
) -> str | None:
    for row, (exp, act) in enumerate(itertools.zip_longest(expected, actual)):
        if exp == act:
            continue
        if exp is None or act is None:
            boundary = " beyond the viewport" if row >= snap.rows else ""
            return (
                f"First difference at row {row}{boundary}: "
                f"expected {exp!r}, actual {act!r}"
            )

        offset = next(
            index
            for index, (left, right) in enumerate(itertools.zip_longest(exp, act))
            if left != right
        )
        expected_glyphs = _segment_expected(
            exp, mode_2027=Mode.GRAPHEME_CLUSTERING in snap.modes
        )
        row_view = snap[row]
        actual_cells = [
            (column, glyph)
            for column in range(row_view.text_used)
            if (glyph := row_view[column].text)
        ]
        expected_starts = list(
            itertools.accumulate(map(len, expected_glyphs), initial=0)
        )
        actual_starts = list(
            itertools.accumulate((len(glyph) for _, glyph in actual_cells), initial=0)
        )
        # A difference inside either glyph starts at its first character.
        # Look up both labels at that shared position in the literal prefix.
        start = min(
            expected_starts[bisect.bisect_right(expected_starts, offset) - 1],
            actual_starts[bisect.bisect_right(actual_starts, offset) - 1],
        )
        expected_index = bisect.bisect_right(expected_starts, start) - 1
        actual_index = bisect.bisect_right(actual_starts, start) - 1
        expected_cell = (
            repr(expected_glyphs[expected_index])
            if expected_index < len(expected_glyphs)
            else "padding"
        )
        if actual_index < len(actual_cells):
            column, glyph = actual_cells[actual_index]
            actual_cell = repr(glyph)
        else:
            column = row_view.text_used
            if column and row_view[column - 1].width_role == WidthRole.SPACER_HEAD:
                column -= 1
            actual_cell = "outside the viewport" if column >= snap.cols else "padding"

        return (
            f"First difference at row {row}, column {column}: "
            f"expected {expected_cell}, actual {actual_cell}"
        )

    if cursor is not None:
        return (
            f"Cursor differs: expected {cursor}, "
            f"actual ({snap.cursor.row}, {snap.cursor.col})"
        )
    return None


def assert_screen(
    target: Terminal | Snapshot,
    expected: str | collections.abc.Sequence[str],
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target*'s literal visible text (and *cursor*) matches *expected*.

    A :class:`~libvt.terminal.Terminal` is captured from the live working
    buffer via :meth:`~libvt.terminal.Terminal.snapshot`, including uncommitted
    writes inside an open ``?2026`` synchronized update. Pass
    :attr:`~libvt.terminal.Terminal.committed` to assert the last committed
    frame (matching :func:`serialize_vt_snapshot`'s default for a
    ``Terminal``). Unlike :func:`assert_screen_box`, ``assert_screen`` never
    strips ``┌──┐`` border glyphs, so applications drawing literal box-drawing
    borders match verbatim.

    Parameters
    ----------
    target : Terminal | Snapshot
        Live terminal (read via :meth:`~libvt.terminal.Terminal.snapshot`, with
        :class:`~libvt.recorder.FlightRecorder` diagnostics on mismatch) or an
        immutable :class:`~libvt.snapshot.Snapshot` such as ``term.committed``.
    expected : str | Sequence[str]
        Expected visible text (dedented when passed as a multi-line string)
        or a sequence of row strings. Include spaces written by the program.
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
    _raise_mismatch(
        target,
        snap,
        "\n".join(exp_box_lines),
        actual_box,
        cursor,
        expected=exp_lines,
        difference=_first_screen_difference(snap, exp_lines, act_lines, cursor),
    )


def assert_screen_box(
    target: Terminal | Snapshot,
    expected: str,
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target* matches a ``┌──┐`` / ``│..│`` boxed diagram.

    A :class:`~libvt.terminal.Terminal` is captured from the live working
    buffer via :meth:`~libvt.terminal.Terminal.snapshot`, including uncommitted
    writes inside an open ``?2026`` synchronized update. Pass
    :attr:`~libvt.terminal.Terminal.committed` to assert the last committed
    frame (matching :func:`serialize_vt_snapshot`'s default for a
    ``Terminal``). Validates exact display-column width across every row,
    preserves interior and trailing spaces as well as blank rows, and checks
    soft-wrap flags via trailing ``│W`` markers outside the right pipe.

    Parameters
    ----------
    target : Terminal | Snapshot
        Live terminal (read via :meth:`~libvt.terminal.Terminal.snapshot`, with
        :class:`~libvt.recorder.FlightRecorder` diagnostics on mismatch) or an
        immutable :class:`~libvt.snapshot.Snapshot` such as ``term.committed``.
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


@t.runtime_checkable
class SupportsVtTarget(t.Protocol):
    """Protocol for objects projecting a snapshot target for :mod:`libvt.testing`."""

    def __vt_target__(
        self,
    ) -> tuple[Snapshot | Screen | RegionView, frozenset[str]]:
        """Return ``(view, unexposed_fields)`` for boxed snapshot serialization."""
        ...


class _SupportsTerminal(t.Protocol):
    @property
    def terminal(self) -> Terminal: ...


class _SupportsSnapshotProperty(t.Protocol):
    @property
    def snapshot(self) -> Snapshot: ...


class _SupportsCaptureVt(t.Protocol):
    def capture_vt(self) -> SupportsVtTarget | Snapshot | Screen | RegionView: ...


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
    | SupportsVtTarget
    | _SupportsTerminal
    | _SupportsSnapshotProperty
    | _SupportsCaptureVt
)


@dataclass(frozen=True, slots=True)
class VtScreenView:
    r"""Configured VT screen wrapper for boxed snapshot serialization.

    When *target* (or *diff*) is a :class:`~libvt.terminal.Terminal`, an
    :class:`~libvt.aio.AsyncTerminalStream`, a :class:`~libvt.aio.PtySession`,
    or a wrapper exposing ``.terminal``, serialization reads
    :attr:`~libvt.terminal.Terminal.committed`. Pass
    :meth:`~libvt.terminal.Terminal.snapshot` to serialize the live working
    buffer during an open ``?2026`` synchronized update.

    Attributes
    ----------
    target : VtTarget
        :class:`~libvt.terminal.Terminal` (read via
        :attr:`~libvt.terminal.Terminal.committed`),
        :class:`~libvt.snapshot.Snapshot`, :class:`~libvt.screen.Screen`,
        :class:`~libvt.views.RegionView`, :class:`SupportsVtTarget` provider,
        or pane handle exposing ``.terminal``, ``.snapshot``, or
        ``.capture_vt()``.
    diff : VtTarget | VtScreenView | None
        Baseline frame for a contextual diff. A prepared view inherits this
        view's region and display options, with its own explicit values taking
        precedence. Its scrubbers run after this view's.
    scrubbers : tuple[ScrubberSpec, ...]
        Regex or literal path pairs applied after caller or extension scrubbers.
        The view resolves each path once. Equality uses the compiled rules.
    region : tuple[int, int, int, int] | None
        Optional ``(start_row, end_row, start_col, end_col)`` slice extracted
        from *target* and inherited by the baseline unless it supplies a region.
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

    A :class:`~libvt.terminal.Terminal` (or a wrapper exposing ``.terminal``)
    supplies its :attr:`~libvt.terminal.Terminal.committed` frame when
    serialized. Pass :meth:`~libvt.terminal.Terminal.snapshot` to capture the
    live working buffer during an open ``?2026`` synchronized update.

    Parameters
    ----------
    target : VtTarget
        Terminal (read via :attr:`~libvt.terminal.Terminal.committed`),
        snapshot, screen, region, capture result, or duck-typed pane handle.
    diff : VtTarget | VtScreenView | None, optional
        Previous frame or prepared single-frame view. Its explicit region and
        display options override the current view for the baseline. Its
        scrubbers run after the current view's scrubbers.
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
) -> tuple[str, list[str], int | None, list[int]]:
    col = pos = 0
    cursor_col: int | None = None
    text: list[str] = []
    column_lengths: list[int] = []
    leading_nonspacing = 0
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
        if width > 0:
            column_lengths.append(leading_nonspacing + len(cluster))
            column_lengths.extend([0] * (width - 1))
            leading_nonspacing = 0
        elif column_lengths:
            column_lengths[-1] += len(cluster)
        else:
            leading_nonspacing += len(cluster)
        col, pos = end, next_pos

    if cursor_idx is not None and cursor_col is None:
        cursor_col = min(cols - 1, col + cursor_extra)
    if col < cols:
        text.append(" " * (cols - col))
        column_lengths.extend([1] * (cols - col))
        column_lengths[0] += leading_nonspacing
    return (
        "".join(text),
        [
            f"[{start}..{end}]: {_format_style_token(style, link)}"
            for start, end, style, link in spans
        ],
        cursor_col,
        column_lengths,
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
    column_maps: dict[int, list[int]],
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
            text, spans, mapped, column_lengths = _render_scrubbed_row(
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
            measured = _box_row_cells(row)
            text = "".join(measured)
            column_lengths = [len(cell) for cell in measured]
            spans = [
                f"[{run.start_col - col_start}..{run.end_col - col_start}]: "
                f"{_format_style_token(run.style, run.hyperlink)}"
                for run in row.runs
                if include_styles
                and (run.style != DEFAULT_STYLE or run.hyperlink is not None)
            ]
        _record_column_map(column_maps, r, text, column_lengths)
        w_mark = "W" if not isinstance(view, RegionView) and row.wrapped else ""
        box_lines.append(f"│{text}│{w_mark}")
        if include_styles:
            style_lines.extend(f"  r{r}{span}" for span in spans)
    box_lines.append(f"└{border}┘")
    return "\n".join(box_lines), style_lines, out_col


def _accepts_no_args(fn: collections.abc.Callable[..., object]) -> bool:
    try:
        inspect.signature(fn).bind()
    except (TypeError, ValueError):
        return False
    return True


def _extract_target(
    data: object,
) -> tuple[Snapshot | Screen | RegionView, frozenset[str]] | None:
    if isinstance(data, (Snapshot, RegionView, Screen)):
        return data, frozenset()
    if isinstance(data, Terminal):
        return data.committed, frozenset()
    if not isinstance(data, type) and isinstance(data, SupportsVtTarget):
        view, unexposed = data.__vt_target__()
        if isinstance(view, (Snapshot, Screen, RegionView)):
            return view, frozenset(unexposed)
    term = getattr(data, "terminal", None)
    if isinstance(term, Terminal):
        return term.committed, frozenset()
    snap = getattr(data, "snapshot", None)
    if isinstance(snap, Snapshot):
        return snap, frozenset()
    cap_vt = getattr(data, "capture_vt", None)
    if callable(cap_vt) and not isinstance(data, type) and _accepts_no_args(cap_vt):
        res = cap_vt()
        if isinstance(res, (Snapshot, RegionView, Screen)):
            return res, frozenset()
        if not isinstance(res, type) and isinstance(res, SupportsVtTarget):
            view, unexposed = res.__vt_target__()
            if isinstance(view, (Snapshot, Screen, RegionView)):
                return view, frozenset(unexposed)
    return None


def _slice_view(
    view: Snapshot | Screen | RegionView,
    region: tuple[int, int, int, int],
) -> RegionView:
    r0, r1, c0, c1 = region
    return view[r0:r1, c0:c1]


def _serialize_target(
    target: VtTarget,
    *,
    region: tuple[int, int, int, int] | None = None,
    scrubbers: _CompiledScrubbers,
    include_cursor_shape: bool,
    include_styles: bool,
    for_diff: bool = False,
) -> str:
    extracted = _extract_target(target)
    if extracted is None:
        context = " for diff" if for_diff else ""
        msg = (
            "Expected Terminal, Snapshot, Screen, RegionView, or VT pane "
            f"wrapper{context}, got {type(target).__name__}"
        )
        raise TypeError(msg)
    return _serialize_extracted(
        extracted,
        region=region,
        scrubbers=scrubbers,
        include_cursor_shape=include_cursor_shape,
        include_styles=include_styles,
    )


def serialize_vt_snapshot(
    target: VtTarget | VtScreenView,
    *,
    scrubbers: collections.abc.Sequence[ScrubberSpec] = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    r"""Serialize one captured viewport as an escape-free box.

    A :class:`~libvt.terminal.Terminal` (or a wrapper exposing ``.terminal``)
    supplies its :attr:`~libvt.terminal.Terminal.committed` frame, holding the
    previous frame while ``?2026`` synchronized output is open. Pass
    :meth:`~libvt.terminal.Terminal.snapshot` (matching :func:`assert_screen`
    and :func:`assert_screen_box`) to serialize the live working buffer
    instead. Visible row order and soft-wrap markers come from the captured
    grid. A standalone :class:`~libvt.views.RegionView` uses the default
    profile and grapheme mode for replacement glyphs.

    Parameters
    ----------
    target : VtTarget | VtScreenView
        :class:`~libvt.terminal.Terminal` (read via
        :attr:`~libvt.terminal.Terminal.committed`),
        :class:`~libvt.snapshot.Snapshot`, :class:`~libvt.screen.Screen`,
        :class:`~libvt.views.RegionView`, :class:`SupportsVtTarget` provider,
        :class:`VtScreenView`, or pane wrapper exposing ``.terminal``,
        ``.snapshot``, or ``.capture_vt()``.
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
        spans. A ``columns:`` footer records cell boundaries when needed.

    Raises
    ------
    TypeError
        If *target* (or a :class:`VtScreenView`'s inner target) is not a supported
        terminal, snapshot, screen, region, or pane wrapper, or if a pattern has
        an invalid type.
    ValueError
        If a path provider returns an empty string, or if a prepared baseline
        view itself specifies a diff.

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
    compiled = _compile_scrubbers(scrubbers)
    if isinstance(target, VtScreenView):
        return _serialize_view(
            target,
            scrubbers=compiled,
            include_cursor_shape=include_cursor_shape,
            include_styles=include_styles,
        )
    return _serialize_target(
        target,
        scrubbers=compiled,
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
    region = target.region
    styles = include_styles if target.include_styles is None else target.include_styles
    shape = (
        include_cursor_shape
        if target.include_cursor_shape is None
        else target.include_cursor_shape
    )
    current = _serialize_target(
        target.target,
        region=region,
        scrubbers=merged_scrubbers,
        include_cursor_shape=shape,
        include_styles=styles,
    )
    baseline = target.diff
    if baseline is None:
        return current
    if isinstance(baseline, VtScreenView):
        if baseline.diff is not None:
            msg = "A diff baseline must be a single frame"
            raise ValueError(msg)
        merged_scrubbers = (*merged_scrubbers, *baseline._compiled_scrubbers)
        if baseline.region is not None:
            region = baseline.region
        if baseline.include_styles is not None:
            styles = baseline.include_styles
        if baseline.include_cursor_shape is not None:
            shape = baseline.include_cursor_shape
        baseline = baseline.target
    previous = _serialize_target(
        baseline,
        region=region,
        scrubbers=merged_scrubbers,
        include_cursor_shape=shape,
        include_styles=styles,
        for_diff=True,
    )
    if current == previous:
        return "(unchanged)"
    return "\n".join(
        format_vt_diff_lines(current, previous, color=False, context_lines=2)
    )


def _serialize_extracted(
    extracted: tuple[Snapshot | Screen | RegionView, frozenset[str]],
    *,
    region: tuple[int, int, int, int] | None = None,
    scrubbers: _CompiledScrubbers = (),
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> str:
    source, unexposed = extracted
    column_maps: dict[int, list[int]] = {}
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
            column_maps=column_maps,
        )
        header = f"size={view.cols}x{view.rows} region=True"
        return _frame_text(header, box, style_lines, column_maps)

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
        column_maps=column_maps,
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
    return _frame_text(header, box, style_lines, column_maps)


def _frame_text(
    header: str, box: str, styles: list[str], column_maps: dict[int, list[int]]
) -> str:
    sections = [header, box]
    if styles:
        sections.extend(("styles:", *styles))
    if column_maps:
        sections.append(f"columns: {json.dumps(column_maps, separators=(',', ':'))}")
    return "\n".join(sections)


_STYLE_SPAN_RE = re.compile(r"  r[0-9]+\[[0-9]+\.\.[0-9]+\]: .+")
_CJK_WIDTH_PROFILE = Profile(unicode=UnicodeBehavior(ambiguous_width=2))


@dataclass(frozen=True, slots=True)
class _BoxedFrame:
    header: str | None
    top: str
    cols: int
    rows: list[str]
    footer: list[str]
    column_maps: dict[int, list[str]]


def _read_column_maps(
    encoded: str, rows: list[str], cols: int
) -> dict[int, list[str]] | None:
    try:
        decoded: object = json.loads(encoded)
    except (ValueError, RecursionError):
        return None
    if not isinstance(decoded, dict):
        return None
    indices = {str(i): i for i in range(len(rows))}
    cells: dict[int, list[str]] = {}
    for key, lengths in decoded.items():
        if key not in indices or not isinstance(lengths, list) or len(lengths) != cols:
            return None
        row = indices[key]
        body = rows[row].removesuffix("W")[1:-1]
        if any(type(n) is not int or n < 0 for n in lengths) or sum(lengths) != len(
            body
        ):
            return None
        cuts = list(itertools.accumulate(lengths, initial=0))
        cells[row] = [body[start:end] for start, end in itertools.pairwise(cuts)]
    return cells


def _read_boxed_frame(lines: list[str]) -> _BoxedFrame | None:
    if len(lines) < 2:
        return None
    header = lines[0] if lines[0].startswith("size=") else None
    top_index = 0 if header is None else 1
    top = lines[top_index]
    border = "─" * (len(top) - 2)
    if top != f"┌{border}┐":
        return None
    try:
        bottom_index = lines.index(f"└{border}┘", top_index + 1)
    except ValueError:
        return None

    rows = lines[top_index + 1 : bottom_index]
    if any(
        not row.startswith("│")
        or not row.endswith(("│", "│W"))
        or len(row.removesuffix("W")) < 2
        for row in rows
    ):
        return None
    if header is not None and not header.startswith(f"size={len(border)}x{len(rows)} "):
        return None

    footer = lines[bottom_index:]
    column_maps: dict[int, list[str]] = {}
    if footer[-1].startswith("columns: "):
        decoded = _read_column_maps(
            footer[-1].removeprefix("columns: "), rows, len(border)
        )
        if decoded is None:
            return None
        column_maps = decoded
        footer.pop()
    if len(footer) > 1 and (
        footer[1] != "styles:"
        or any(_STYLE_SPAN_RE.fullmatch(span) is None for span in footer[2:])
    ):
        return None
    return _BoxedFrame(header, top, len(border), rows, footer, column_maps)


def _row_display_columns(body: str, cols: int) -> list[str] | None:
    if "\ufe0e" in body or "\ufe0f" in body:
        return None
    clusters = segment_graphemes(body)
    for profile in (DEFAULT_PROFILE, _CJK_WIDTH_PROFILE):
        cells: list[str] = []
        for cluster in clusters:
            width = display_width(cluster, profile=profile)
            if width > 0:
                cells.append(cluster)
                cells.extend([""] * (width - 1))
        if len(cells) == cols:
            return cells
    return None


def _record_column_map(
    maps: dict[int, list[int]], row: int, text: str, lengths: list[int]
) -> None:
    if text.isascii() and len(text) == len(lengths) and all(n == 1 for n in lengths):
        return
    ordinary = _row_display_columns(text, len(lengths))
    if lengths and (ordinary is None or [len(cell) for cell in ordinary] != lengths):
        maps[row] = lengths


def _row_change(
    before: list[str] | None, after: list[str] | None, row: int
) -> tuple[str, str] | None:
    if before is None or after is None:
        return None

    mask = "".join(
        "^" if left != right else " "
        for left, right in itertools.zip_longest(before, after, fillvalue=" ")
    )
    start = mask.find("^")
    if start == -1:
        return None
    end = mask.rfind("^") + 1
    old_text = "".join(before[start:end])
    new_text = "".join(after[start:end])
    return f"│{mask}│", f"row {row} cols {start}..{end}: {old_text!r} -> {new_text!r}"


def _styles_change(expected: list[str], received: list[str]) -> str | None:
    if expected == received:
        return None
    expected_set = set(expected)
    received_set = set(received)
    # Equal spans in a different order still describe a changed style footer.
    if expected_set == received_set:
        expected_set = received_set = set()

    def describe(spans: list[str], other: set[str]) -> str:
        changed = [span[2:] for span in spans if span not in other]
        if not changed:
            return "(none)"
        first = ", ".join(changed[:3])
        return f"{first} (+{len(changed) - 3} more)" if len(changed) > 3 else first

    old = describe(expected, received_set)
    new = describe(received, expected_set)
    return f"styles: {old} -> {new}"


def _line_diff(
    expected: list[str], received: list[str]
) -> collections.abc.Iterator[str]:
    return (
        line for line in difflib.ndiff(expected, received) if not line.startswith("? ")
    )


def _snapshot_lines(text: str) -> list[str]:
    if not text:
        return []
    # Unicode line and paragraph separators can occupy cells in a box.
    return text.replace("\r\n", "\n").removesuffix("\n").split("\n")


def _format_diff_body(
    lines: collections.abc.Iterable[str],
    *,
    context_lines: int,
    snapshot_style_fn: collections.abc.Callable[[str], str] | None,
    received_style_fn: collections.abc.Callable[[str], str] | None,
    indent: str = "",
) -> list[str]:
    body: list[str] = []
    for unchanged, section in itertools.groupby(
        lines, lambda line: line.startswith("  ")
    ):
        if unchanged:
            if context_lines > 0:
                block = [f"  {indent}{line[2:]}" for line in section]
                if len(block) <= context_lines * 2:
                    body.extend(block)
                else:
                    body.extend(
                        [
                            *block[:context_lines],
                            f"  {indent}...",
                            *block[-context_lines:],
                        ]
                    )
            continue
        for line in section:
            line = f"{line[:2]}{indent}{line[2:]}"
            if line.startswith("? "):
                if snapshot_style_fn is None or received_style_fn is None:
                    body.append(f"  {line[2:]}")
            elif line.startswith("- ") and snapshot_style_fn is not None:
                body.append(snapshot_style_fn(line))
            elif line.startswith("+ ") and received_style_fn is not None:
                body.append(received_style_fn(line))
            else:
                body.append(line)
    return body


def _format_vt_frame_diff(
    expected_lines: list[str],
    received_lines: list[str],
    *,
    context_lines: int,
    snapshot_style_fn: collections.abc.Callable[[str], str] | None,
    received_style_fn: collections.abc.Callable[[str], str] | None,
    indent: str = "",
) -> list[str] | None:
    expected = _read_boxed_frame(expected_lines)
    received = _read_boxed_frame(received_lines)
    if expected is None or received is None:
        return None

    before = (
        [expected.top] if expected.header is None else [expected.header, expected.top]
    )
    after = (
        [received.top] if received.header is None else [received.header, received.top]
    )
    summaries: list[str] = []
    if expected.header and received.header and expected.header != received.header:
        summaries.append(f"header: {expected.header} -> {received.header}")

    row_summaries: list[str] = []
    lines = list(_line_diff(before, after))
    for row, (old, new) in enumerate(
        itertools.zip_longest(expected.rows, received.rows)
    ):
        old_cells = expected.column_maps.get(row)
        new_cells = received.column_maps.get(row)
        if old == new and old_cells == new_cells:
            lines.append(f"  {old}")
            continue
        if old is not None:
            lines.append(f"- {old}")
        if new is not None:
            lines.append(f"+ {new}")
        if old is not None and new is not None:
            if old_cells is None:
                old_cells = _row_display_columns(
                    old.removesuffix("W")[1:-1], expected.cols
                )
            if new_cells is None:
                new_cells = _row_display_columns(
                    new.removesuffix("W")[1:-1], received.cols
                )
            change = _row_change(old_cells, new_cells, row)
            if change is not None:
                caret, summary = change
                # Carets belong to the changed row even with zero context.
                lines.append(f"? {caret}")
                if len(row_summaries) < 4:
                    row_summaries.append(summary)

    lines.extend(_line_diff(expected.footer, received.footer))
    body = _format_diff_body(
        lines,
        context_lines=context_lines,
        snapshot_style_fn=snapshot_style_fn,
        received_style_fn=received_style_fn,
        indent=indent,
    )
    if context_lines <= 0:
        return body
    summaries.extend(row_summaries)
    if styles := _styles_change(expected.footer[2:], received.footer[2:]):
        summaries.append(styles)
    return [*summaries, *body]


def format_vt_diff_lines(
    serialized_data: str,
    snapshot_data: str,
    *,
    color: bool = False,
    context_lines: int = 2,
    snapshot_style_fn: collections.abc.Callable[[str], str] | None = None,
    received_style_fn: collections.abc.Callable[[str], str] | None = None,
) -> list[str]:
    """Compare two boxed VT frames by viewport row.

    Other text, including a rendered step delta, receives a line diff.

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
        Frame diffs start with changed header, row and style summaries when
        *context_lines* is positive.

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
    expected = _snapshot_lines(snapshot_data)
    received = _snapshot_lines(serialized_data)
    snapshot_style = snapshot_style_fn if color else None
    received_style = received_style_fn if color else None
    frame_diff = _format_vt_frame_diff(
        expected,
        received,
        context_lines=context_lines,
        snapshot_style_fn=snapshot_style,
        received_style_fn=received_style,
    )
    if frame_diff is not None:
        return frame_diff
    return _format_diff_body(
        _line_diff(expected, received),
        context_lines=context_lines,
        snapshot_style_fn=snapshot_style,
        received_style_fn=received_style,
    )


__all__ = [
    "ScrubberSpec",
    "SupportsVtTarget",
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
