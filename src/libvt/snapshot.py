"""Immutable terminal snapshots, incremental sync watermarks, and deltas."""

from __future__ import annotations

import collections.abc
import enum
import types
import typing as t
from dataclasses import dataclass

from libvt._grid import (
    _EMPTY_FROZEN_HISTORY,
    FrozenRow,
    _FrozenHistory,
    _Row,
    raw_width_bits,
)
from libvt._ucd import WidthRole
from libvt.config import DEFAULT_POLICY, DEFAULT_PROFILE, Charset, Policy, Profile
from libvt.events import PromptZone
from libvt.format import _DEFAULT_VT_PEN, Formatter, OutputFormat, _VtPen
from libvt.modes import Mode
from libvt.status import ProgramStatus
from libvt.style import DEFAULT_APPEARANCE, DEFAULT_STYLE, Appearance, Style
from libvt.views import (
    Cell,
    Cursor,
    RegionView,
    RowView,
    ScrollRegion,
    _format_display_row,
    _HistoryView,
    format_rows_text,
    slice_grid,
)

if t.TYPE_CHECKING:
    from libvt.graphics import ImageMeta, ImagePlacement

#: Buffer view selector for :meth:`~libvt.terminal.Terminal.sync_token` and deltas.
type SyncView = t.Literal["working", "committed"]


class ResyncReason(enum.StrEnum):
    """Reason :meth:`~libvt.terminal.Terminal.changes_since` emitted a full resync."""

    #: Incremental delta; cached consumer state remains valid.
    NONE = "none"
    #: No prior :class:`SyncToken` was supplied (`token=None`).
    INITIAL = "initial"
    #: Token belonged to another terminal or a different ``view``.
    TERMINAL_MISMATCH = "terminal_mismatch"
    #: Terminal resized, reset, switched screens, or rewrote retained history.
    EPOCH_CHANGED = "epoch_changed"
    #: Scrollback evicted rows older than the caller's previous watermark.
    HISTORY_EVICTED = "history_evicted"


@dataclass(frozen=True, slots=True)
class _SyncState:
    terminal_id: int
    view: SyncView
    epoch: int
    revision: int
    scrolled_total: int
    evicted_total: int
    history_clear_at: int
    history_clear_seq: int
    cursor: Cursor
    modes: frozenset[Mode]
    title: str
    cwd: str
    cwd_uri: str = ""
    aux_revision: int = 0
    graphics_revision: int = 0
    appearance_revision: int = 0


def _make_sync_token(state: _SyncState) -> SyncToken:
    tok = object.__new__(SyncToken)
    object.__setattr__(tok, "_state", state)
    return tok


class SyncToken:
    r"""Opaque per-:class:`~libvt.terminal.Terminal` watermark for incremental sync.

    Compare tokens with ``==`` and store them in sets or dictionaries via
    :func:`hash`; obtain instances from
    :meth:`~libvt.terminal.Terminal.sync_token` or :attr:`ScreenDelta.token`.

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> term = Terminal(rows=2, cols=12)
    >>> tok0 = term.sync_token()
    >>> term.feed(b"status: ok")
    >>> delta = term.changes_since(tok0)
    >>> delta.dirty_rows, delta.snapshot.lines
    ((0,), ('status: ok', ''))
    """

    __slots__ = ("_state",)
    _state: _SyncState

    def __new__(cls, *args: object, **kwargs: object) -> t.NoReturn:
        """Disallow direct construction; use ``Terminal.sync_token()``."""
        msg = "SyncToken cannot be instantiated directly; call Terminal.sync_token()"
        raise TypeError(msg)

    def __setattr__(self, name: str, value: object) -> t.NoReturn:
        """Disallow attribute mutation on immutable tokens."""
        msg = f"cannot assign to attribute {name!r} on immutable SyncToken"
        raise AttributeError(msg)

    def __delattr__(self, name: str) -> t.NoReturn:
        """Disallow attribute deletion on immutable tokens."""
        msg = f"cannot delete attribute {name!r} on immutable SyncToken"
        raise AttributeError(msg)

    def __eq__(self, other: object) -> bool:
        """Return ``True`` when *other* captures the identical watermark state."""
        if self is other:
            return True
        if not isinstance(other, SyncToken):
            return NotImplemented
        return self._state == other._state

    def __hash__(self) -> int:
        """Return hash of the captured watermark state."""
        return hash(self._state)

    def __repr__(self) -> str:
        """Return compact opaque representation."""
        st = self._state
        return f"SyncToken(view={st.view!r}, epoch={st.epoch}, revision={st.revision})"

    def __copy__(self) -> SyncToken:
        """Return ``self`` (immutable value)."""
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> SyncToken:
        """Return ``self`` (immutable value)."""
        return self

    def __reduce__(
        self,
    ) -> tuple[collections.abc.Callable[[_SyncState], SyncToken], tuple[_SyncState]]:
        """Serialize token state for :mod:`pickle`."""
        return (_make_sync_token, (self._state,))


@dataclass(frozen=True, slots=True)
class ScreenDelta:
    """Multi-consumer incremental update from ``Terminal.changes_since``.

    Attributes
    ----------
    token : SyncToken
        New watermark representing *snapshot*.
    from_token : SyncToken | None
        Previous watermark supplied by the caller.
    resync_reason : ResyncReason
        ``ResyncReason.NONE`` for an incremental delta, or the reason a full
        resynchronization was required.
    viewport_scroll_up : int
        Count of rows the primary viewport scrolled up into history since
        *from_token* (``0`` on full resync or non-history scroll).
    dirty_rows : tuple[int, ...]
        Sorted zero-based viewport row indices modified after shifting the
        previous viewport upward by :attr:`viewport_scroll_up`.
    new_history : collections.abc.Sequence[RowView]
        Newly sealed scrollback rows appended since *from_token*, ordered
        oldest to newest.
    history_evicted : int
        Count of oldest scrollback rows evicted by scrollback capacity since
        *from_token* when :attr:`history_cleared` is ``False``.
    history_cleared : bool
        ``True`` when ``ED 3`` cleared scrollback since *from_token*.
    cursor_changed : bool
        ``True`` when cursor position, visibility, shape, or ``pending_wrap``
        changed.
    modes_changed : bool
        ``True`` when enabled ANSI/DEC modes changed.
    metadata_changed : bool
        ``True`` when ``title`` or ``cwd`` changed.
    graphics_changed : bool
        ``True`` when ``SIXEL`` or Kitty placements mutated.
    appearance_changed : bool
        ``True`` when :attr:`Snapshot.appearance` (theme scheme, default RGBs,
        ``OSC 4`` palette overrides, or ``?5`` reverse video) changed.
    snapshot : Snapshot
        Immutable target :class:`Snapshot` corresponding to :attr:`token`.
    """

    token: SyncToken
    from_token: SyncToken | None
    resync_reason: ResyncReason
    viewport_scroll_up: int
    dirty_rows: tuple[int, ...]
    new_history: collections.abc.Sequence[RowView]
    history_evicted: int
    history_cleared: bool
    cursor_changed: bool
    modes_changed: bool
    metadata_changed: bool
    graphics_changed: bool
    snapshot: Snapshot
    appearance_changed: bool = False

    @property
    def full_resync(self) -> bool:
        """Return ``True`` when the consumer must replace cached state."""
        return self.resync_reason is not ResyncReason.NONE

    @property
    def has_changes(self) -> bool:
        """Return ``True`` when any grid, history, cursor, mode, or metadata changed."""
        return (
            self.full_resync
            or self.viewport_scroll_up > 0
            or bool(self.dirty_rows)
            or bool(self.new_history)
            or self.history_evicted > 0
            or self.history_cleared
            or self.cursor_changed
            or self.modes_changed
            or self.metadata_changed
            or self.graphics_changed
            or self.appearance_changed
        )

    def apply_lines(self, history: list[str], viewport: list[str]) -> None:
        r"""Apply this delta in place to mutable *history* and *viewport* line lists.

        Parameters
        ----------
        history : list[str]
            Cached scrollback text lines maintained by the consumer.
        viewport : list[str]
            Cached visible-viewport text lines maintained by the consumer.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=10)
        >>> hist, view = [], []
        >>> d0 = term.changes_since(None)
        >>> d0.apply_lines(hist, view)
        >>> term.feed(b"row 1\r\nrow 2\r\nrow 3")
        >>> term.changes_since(d0.token).apply_lines(hist, view)
        >>> hist, view
        (['row 1'], ['row 2', 'row 3'])
        """
        if self.full_resync or len(viewport) != self.snapshot.rows:
            history[:] = [r.text for r in self.snapshot.history]
            viewport[:] = list(self.snapshot.lines)
            return
        if self.history_cleared:
            history.clear()
        elif self.history_evicted > 0:
            del history[: self.history_evicted]
        if self.new_history:
            history.extend(r.text for r in self.new_history)
        if self.viewport_scroll_up > 0:
            shift = min(len(viewport), self.viewport_scroll_up)
            del viewport[:shift]
            viewport.extend([""] * shift)
        for r_idx in self.dirty_rows:
            viewport[r_idx] = self.snapshot[r_idx].text

    def apply_rows(self, history: list[RowView], viewport: list[RowView]) -> None:
        """Apply this delta in place to mutable *history* and *viewport* row views.

        Parameters
        ----------
        history : list[RowView]
            Cached scrollback :class:`~libvt.views.RowView` entries.
        viewport : list[RowView]
            Cached visible :class:`~libvt.views.RowView` entries.
        """
        if self.full_resync or len(viewport) != self.snapshot.rows:
            history[:] = list(self.snapshot.history)
            viewport[:] = [self.snapshot[r] for r in range(self.snapshot.rows)]
            return
        if self.history_cleared:
            history.clear()
        elif self.history_evicted > 0:
            del history[: self.history_evicted]
        if self.new_history:
            history.extend(self.new_history)
        if self.viewport_scroll_up > 0:
            shift = min(len(viewport), self.viewport_scroll_up)
            del viewport[:shift]
            base = len(viewport)
            viewport.extend([self.snapshot[base + i] for i in range(shift)])
        for r_idx in self.dirty_rows:
            viewport[r_idx] = self.snapshot[r_idx]


@dataclass(frozen=True, slots=True)
class _SavedCursor:
    """Internal ``DECSC`` per-screen saved cursor and charset state.

    Attributes
    ----------
    row : int
        Saved zero-based row.
    col : int
        Saved zero-based column.
    pending_wrap : bool
        Saved pending-wrap state.
    style : Style
        Saved SGR pen.
    decom : bool
        Saved ``DECOM`` origin-mode flag.
    g_sets : tuple[Charset, Charset, Charset, Charset]
        Saved ``G0``..``G3`` character-set designations.
    gl : int
        Saved active locking-shift slot index (``0..3``).
    single_shift : int | None
        Saved pending single-shift slot (``2`` for ``SS2``, ``3`` for ``SS3``).
    protected : bool
        Saved ``DECSCA`` character-protection pen attribute.
    """

    row: int = 0
    col: int = 0
    pending_wrap: bool = False
    style: Style = DEFAULT_STYLE
    decom: bool = False
    g_sets: tuple[Charset, Charset, Charset, Charset] = ("B", "B", "B", "B")
    gl: int = 0
    single_shift: int | None = None
    protected: bool = False


class _CursorDict(t.TypedDict):
    row: int
    col: int
    visible: bool
    shape: str
    blinking: bool
    pending_wrap: bool


class _AppearanceDict(t.TypedDict):
    scheme: str
    fg_rgb: list[int]
    bg_rgb: list[int]
    cursor_rgb: list[int]
    palette_overrides: dict[str, list[int]]
    reverse_video: bool


class _ProgramStatusDict(t.TypedDict):
    state: str
    id: str
    progress: int | None
    kind: str | None
    app: str | None
    effective_app: str | None
    title: str | None
    msg: str | None


class _PlacementDict(t.TypedDict):
    protocol: str
    image_id: int
    placement_id: int
    abs_row: int
    viewport_row: int | None
    col: int
    rows: int
    cols: int
    z_index: int
    virtual: bool


class SnapshotDict(t.TypedDict):
    """Typed JSON-compatible dictionary returned by :meth:`Snapshot.to_dict`."""

    rows: int
    cols: int
    scrolled_total: int
    evicted_total: int
    lines: list[str]
    history_lines: list[str]
    cursor: _CursorDict
    title: str
    cwd: str
    cwd_uri: str
    active_is_alt: bool
    appearance: _AppearanceDict
    modes: list[str]
    program_status: _ProgramStatusDict | None
    placements: list[_PlacementDict]


def _make_snapshot(
    *,
    rows: tuple[_Row, ...],
    history: _FrozenHistory | collections.abc.Sequence[FrozenRow] = (
        _EMPTY_FROZEN_HISTORY
    ),
    cols: int,
    cursor: Cursor,
    scroll_region: ScrollRegion,
    title: str,
    cwd: str,
    cwd_uri: str = "",
    modes: frozenset[Mode],
    active_is_alt: bool,
    prompt_zones: tuple[PromptZone, ...],
    program_status: ProgramStatus | None,
    program_statuses: collections.abc.Mapping[str, ProgramStatus],
    generation: int,
    appearance: Appearance = DEFAULT_APPEARANCE,
    images: collections.abc.Mapping[int, ImageMeta] | None = None,
    placements: tuple[ImagePlacement, ...] = (),
    scrolled_total: int | None = None,
    evicted_total: int | None = None,
    profile: Profile = DEFAULT_PROFILE,
    pen: _VtPen = _DEFAULT_VT_PEN,
) -> Snapshot:
    snap = object.__new__(Snapshot)
    set_attr = object.__setattr__
    hist_obj = _FrozenHistory.from_sequence(history)
    eff_scrolled = (
        (0 if active_is_alt else len(hist_obj))
        if scrolled_total is None
        else scrolled_total
    )
    eff_evicted = (
        (0 if active_is_alt else max(0, eff_scrolled - len(hist_obj)))
        if evicted_total is None
        else evicted_total
    )
    set_attr(snap, "_rows", rows)
    set_attr(snap, "_history", hist_obj)
    set_attr(snap, "_cols", cols)
    set_attr(snap, "_profile", profile)
    set_attr(snap, "_scroll_region", scroll_region)
    set_attr(snap, "_vt_pen", pen)
    set_attr(snap, "_scrolled_total", eff_scrolled)
    set_attr(snap, "_evicted_total", eff_evicted)
    set_attr(snap, "_unwrapped_text_cache", None)
    set_attr(snap, "cursor", cursor)
    set_attr(snap, "title", title)
    set_attr(snap, "cwd", cwd)
    set_attr(snap, "cwd_uri", cwd_uri)
    set_attr(snap, "modes", modes)
    set_attr(snap, "active_is_alt", active_is_alt)
    set_attr(snap, "prompt_zones", prompt_zones)
    set_attr(snap, "program_status", program_status)
    set_attr(snap, "program_statuses", types.MappingProxyType(dict(program_statuses)))
    set_attr(snap, "generation", generation)
    set_attr(snap, "appearance", appearance)
    set_attr(
        snap,
        "images",
        types.MappingProxyType(dict(images) if images is not None else {}),
    )
    set_attr(snap, "placements", placements)
    return snap


@dataclass(frozen=True, slots=True)
class CellSpan:
    """Half-open cell range on one snapshot row.

    Attributes
    ----------
    row : int
        Zero-based viewport row.
    start : int
        Inclusive zero-based column.
    stop : int
        Exclusive zero-based column.

    Examples
    --------
    >>> term = Terminal(rows=1, cols=16)
    >>> term.feed("界界·Go".encode())
    >>> snap = term.committed
    >>> (hit,) = snap.find_cells("Go")
    >>> (hit.row, hit.start, hit.stop)
    (0, 5, 7)
    >>> snap[hit.row, hit.start:hit.stop].text
    'Go'
    """

    row: int
    start: int
    stop: int


class Snapshot:
    r"""Immutable point-in-time capture of terminal screen, history, and metadata.

    Obtain instances via :attr:`~libvt.terminal.Terminal.committed` (tear-free
    across ``?2026`` synchronized frames) or
    :meth:`~libvt.terminal.Terminal.snapshot` (immediate working buffer). Once
    captured, a ``Snapshot`` never mutates when later bytes arrive on the
    :class:`~libvt.terminal.Terminal` and can be shared across threads without
    locking.

    Index ``snap[row]`` for a :class:`~libvt.views.RowView`, ``snap[row, col]``
    for an immutable :class:`~libvt.views.Cell`, or ``snap[r0:r1, c0:c1]`` for
    a rectangular :class:`~libvt.views.RegionView`. Render a visual grid box
    with :func:`~libvt.testing.format_screen_box` or include header metadata and
    ``SGR`` spans with :func:`~libvt.testing.serialize_vt_snapshot`.

    Attributes
    ----------
    cursor : Cursor
        Zero-based cursor position, shape, visibility, and ``pending_wrap``.
    title : str
        Window title set via ``OSC 0`` / ``OSC 2``.
    cwd : str
        Local working directory accepted under ``Policy.osc7_hosts``.
    cwd_uri : str
        Raw ``OSC 7`` / ``OSC 9;9`` working directory URI.
    modes : frozenset[Mode]
        Enabled ANSI and DEC private modes.
    active_is_alt : bool
        ``True`` when the alternate screen buffer is active.
    prompt_zones : tuple[PromptZone, ...]
        Recorded primary-screen ``OSC 133`` semantic prompt zones (empty when
        :attr:`active_is_alt` is ``True``).
    program_status : ProgramStatus | None
        Highest-urgency active ``OSC 7501`` / ``OSC 9;4`` status record.
    program_statuses : collections.abc.Mapping[str, ProgramStatus]
        Read-only mapping of active ``OSC 7501`` task records keyed by ``id``.
    generation : int
        Terminal mutation generation when this snapshot was captured.
    appearance : Appearance
        Committed theme scheme, default RGBs, palette overrides, and ``?5``
        reverse-video state.
    images : collections.abc.Mapping[int, ImageMeta]
        Read-only mapping of stored ``SIXEL`` / Kitty
        :class:`~libvt.graphics.ImageMeta` items.
    placements : tuple[ImagePlacement, ...]
        Immutable active + scrollback :class:`~libvt.graphics.ImagePlacement`
        records.

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> from libvt.testing import serialize_vt_snapshot
    >>> term = Terminal(rows=2, cols=14)
    >>> term.feed(b"\x1b[1;32mREADY\x1b[0m  api\r\n\x1b[7m> worker\x1b[0m")
    >>> snap = term.committed
    >>> print(serialize_vt_snapshot(snap))
    size=14x2 cursor=(1,8,vis=True) alt=False modes=[]
    ┌──────────────┐
    │READY  api    │
    │> worker      │
    └──────────────┘
    styles:
      r0[0..5]: bold fg=green
      r1[0..8]: reverse
    >>> snap[0, 0].text, snap[0, 0].style.bold, snap[1, 0].style.reverse
    ('R', True, True)
    """

    __slots__ = (
        "_cols",
        "_evicted_total",
        "_history",
        "_profile",
        "_rows",
        "_scroll_region",
        "_scrolled_total",
        "_unwrapped_text_cache",
        "_vt_pen",
        "active_is_alt",
        "appearance",
        "cursor",
        "cwd",
        "cwd_uri",
        "generation",
        "images",
        "modes",
        "placements",
        "program_status",
        "program_statuses",
        "prompt_zones",
        "title",
    )

    _cols: int
    _evicted_total: int
    _history: _FrozenHistory
    _profile: Profile
    _rows: tuple[_Row, ...]
    _scroll_region: ScrollRegion
    _scrolled_total: int
    _unwrapped_text_cache: str | None
    _vt_pen: _VtPen
    active_is_alt: bool
    appearance: Appearance
    cursor: Cursor
    cwd: str
    cwd_uri: str
    generation: int
    images: collections.abc.Mapping[int, ImageMeta]
    modes: frozenset[Mode]
    placements: tuple[ImagePlacement, ...]
    program_status: ProgramStatus | None
    program_statuses: collections.abc.Mapping[str, ProgramStatus]
    prompt_zones: tuple[PromptZone, ...]
    title: str

    def __new__(cls, *args: object, **kwargs: object) -> t.NoReturn:
        """Disallow direct construction; use ``Terminal.snapshot()``."""
        msg = "Snapshot cannot be instantiated directly; call Terminal.snapshot()"
        raise TypeError(msg)

    def __setattr__(self, name: str, value: object) -> t.NoReturn:
        """Disallow attribute mutation on immutable snapshots."""
        msg = f"Snapshot is immutable; cannot assign {name!r}"
        raise AttributeError(msg)

    def __delattr__(self, name: str) -> t.NoReturn:
        """Disallow attribute deletion on immutable snapshots."""
        msg = f"Snapshot is immutable; cannot delete {name!r}"
        raise AttributeError(msg)

    @property
    def profile(self) -> Profile:
        """Return the profile captured with this frame."""
        return self._profile

    @property
    def rows(self) -> int:
        """Return snapshot height in rows.

        Examples
        --------
        >>> Terminal(rows=3, cols=10).committed.rows
        3
        """
        return len(self._rows)

    @property
    def cols(self) -> int:
        """Return snapshot width in columns.

        Examples
        --------
        >>> Terminal(rows=3, cols=10).committed.cols
        10
        """
        return self._cols

    @property
    def scrolled_total(self) -> int:
        r"""Return monotonic count of rows scrolled off the active screen's top.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"a\r\nb\r\nc")
        >>> term.committed.scrolled_total
        1
        """
        return self._scrolled_total

    @property
    def evicted_total(self) -> int:
        r"""Return count of scrollback rows evicted from the active screen.

        Examples
        --------
        >>> term = Terminal(rows=1, cols=8, scrollback=1)
        >>> term.feed(b"a\r\nb\r\nc")
        >>> term.committed.evicted_total
        1
        """
        return self._evicted_total

    def viewport_row(self, abs_row: int) -> int | None:
        r"""Return zero-based viewport row for *abs_row*, or ``None``.

        Parameters
        ----------
        abs_row : int
            Monotonic absolute row coordinate (e.g.
            :attr:`~libvt.events.PromptZone.abs_row` or
            :attr:`~libvt.graphics.ImagePlacement.abs_row`).

        Returns
        -------
        int | None
            ``0 <= row < rows`` when *abs_row* is visible in this snapshot's
            active viewport, else ``None``.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"r0\r\nr1\r\nr2")
        >>> snap = term.committed
        >>> snap.viewport_row(0), snap.viewport_row(1), snap.viewport_row(2)
        (None, 0, 1)
        """
        if isinstance(abs_row, bool) or not isinstance(abs_row, int):
            msg = f"abs_row must be int, got {type(abs_row).__name__}"
            raise TypeError(msg)
        rel = abs_row - self._scrolled_total
        if 0 <= rel < len(self._rows):
            return rel
        return None

    def at_abs(self, abs_row: int) -> RowView:
        r"""Return :class:`~libvt.views.RowView` at *abs_row* in history or viewport.

        Parameters
        ----------
        abs_row : int
            Monotonic absolute row coordinate.

        Returns
        -------
        RowView
            Immutable view of the row from scrollback or the active viewport.

        Raises
        ------
        IndexError
            When *abs_row* has been evicted from history or is out of range.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"hist\r\nvis1\r\nvis2")
        >>> snap = term.committed
        >>> snap.at_abs(0).text, snap.at_abs(2).text
        ('hist', 'vis2')
        """
        if isinstance(abs_row, bool) or not isinstance(abs_row, int):
            msg = f"abs_row must be int, got {type(abs_row).__name__}"
            raise TypeError(msg)
        if self.active_is_alt:
            if 0 <= abs_row < len(self._rows):
                return RowView(self._rows[abs_row])
            msg = f"abs_row {abs_row} out of range for alternate screen"
            raise IndexError(msg)
        first_abs = self._scrolled_total - len(self._history)
        if abs_row < first_abs:
            msg = f"abs_row {abs_row} was evicted (earliest retained is {first_abs})"
            raise IndexError(msg)
        if abs_row < self._scrolled_total:
            fr = self._history.at(abs_row - first_abs)
            return RowView(fr, range(max(self._cols, fr.used)))
        rel = abs_row - self._scrolled_total
        if rel < len(self._rows):
            return RowView(self._rows[rel])
        msg = f"abs_row {abs_row} out of range"
        raise IndexError(msg)

    @property
    def history(self) -> collections.abc.Sequence[RowView]:
        r"""Return ``O(1)`` immutable :class:`RowView` sequence over scrollback rows.

        Examples
        --------
        >>> term = Terminal(rows=1, cols=10)
        >>> term.feed(b"first\r\nsecond")
        >>> [row.text for row in term.committed.history]
        ['first']
        """
        return _HistoryView(self._history, cols=self._cols)

    def viewport(self, offset: int = 0) -> RegionView:
        r"""Return a ``(rows, cols)`` :class:`~libvt.views.RegionView` at *offset*.

        Parameters
        ----------
        offset : int
            Zero-based upward scroll offset in terminal rows. ``0`` returns the
            captured active viewport; positive values scroll into retained
            primary history (clamped to ``len(history)``). Alternate-screen
            snapshots (:attr:`~libvt.snapshot.Snapshot.active_is_alt` is
            ``True``) always return their alternate viewport without blending
            primary scrollback.

        Returns
        -------
        RegionView
            Immutable rectangular view with height
            :attr:`~libvt.snapshot.Snapshot.rows` and width
            :attr:`~libvt.snapshot.Snapshot.cols`.

        Raises
        ------
        TypeError
            If *offset* is not an ``int`` (or is a ``bool``).
        ValueError
            If *offset* is negative.

        Examples
        --------
        >>> from libvt.testing import serialize_vt_snapshot
        >>> term = Terminal(rows=2, cols=10)
        >>> term.feed(b"line 1\r\nline 2\r\nline 3")
        >>> snap = term.committed
        >>> print(serialize_vt_snapshot(snap.viewport(offset=1)))
        size=10x2 region=True
        ┌──────────┐
        │line 1    │
        │line 2    │
        └──────────┘
        """
        if isinstance(offset, bool) or not isinstance(offset, int):
            msg = f"offset must be int, got {type(offset).__name__}"
            raise TypeError(msg)
        if offset < 0:
            msg = f"offset must be >= 0, got {offset}"
            raise ValueError(msg)
        cols = self._cols
        if self.active_is_alt or offset == 0 or not self._history:
            return RegionView(self._rows, range(cols), parent_cols=cols, live=False)
        h_len = len(self._history)
        v_rows = len(self._rows)
        eff_offset = min(offset, h_len)
        win_start = h_len - eff_offset
        win_stop = win_start + v_rows
        out_rows: list[_Row | FrozenRow] = []
        for idx in range(win_start, min(win_stop, h_len)):
            fr = self._history.at(idx)
            if fr.used > cols or (
                0 < fr.cols < cols
                and fr.runs
                and raw_width_bits(fr.attr_at(fr.cols - 1))
                == int(WidthRole.SPACER_HEAD)
            ):
                out_rows.append(fr.thaw(cols))
            else:
                out_rows.append(fr)
        if win_stop > h_len:
            out_rows.extend(self._rows[: win_stop - h_len])
        return RegionView(out_rows, range(cols), parent_cols=cols, live=False)

    def find_cells(self, text: str, /) -> tuple[CellSpan, ...]:
        r"""Find exact text matches by cell in the active viewport.

        Return zero-based, half-open spans in row and column order, including
        overlaps. An empty tuple means no match. Search each row separately,
        including soft-wrapped rows. Matches span complete stored graphemes
        without normalization. Wide glyphs occupy two columns. Search skips
        wrap spacers and unwritten trailing padding. Explicit trailing spaces
        and blanks before later text can match.

        Parameters
        ----------
        text : str
            Literal text to match within a single row.

        Returns
        -------
        tuple[CellSpan, ...]
            Matching row and column spans in the active viewport.

        Raises
        ------
        TypeError
            If *text* is not a :class:`str`.
        ValueError
            If *text* is empty or contains a carriage return or newline.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=16)
        >>> term.feed("界界界·Go Go".encode())
        >>> snap = term.committed
        >>> snap.find_cells("Go")
        (CellSpan(row=0, start=7, stop=9), CellSpan(row=0, start=10, stop=12))
        >>> hit = snap.find_cells("Go")[0]
        >>> snap[hit.row, hit.start:hit.stop].text
        'Go'
        """
        if not isinstance(text, str):
            msg = f"text must be str, got {type(text).__name__}"
            raise TypeError(msg)
        if not text or "\r" in text or "\n" in text:
            msg = "text must be nonempty and contain no carriage returns or newlines"
            raise ValueError(msg)

        matches: list[CellSpan] = []
        for row_idx, row in enumerate(self._rows):
            line = row.rstrip_text()
            at = line.find(text)
            if at < 0:
                continue

            columns = {0: 0}
            col = offset = 0
            limit = row.text_used
            while col < limit:
                grapheme = row.char_at(col)
                if not grapheme:
                    # Wide continuations are skipped. A wrap spacer ends the row.
                    break
                role = raw_width_bits(row.attr_at(col))
                col += 2 if role == WidthRole.WIDE else 1
                offset += len(grapheme)
                columns[offset] = col

            while at >= 0:
                end = at + len(text)
                if at in columns and end in columns:
                    matches.append(CellSpan(row_idx, columns[at], columns[end]))
                at = line.find(text, at + 1)

        return tuple(matches)

    @property
    def lines(self) -> tuple[str, ...]:
        r"""Return visible row text with unwritten trailing blank cells omitted.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"ok")
        >>> term.committed.lines
        ('ok', '')
        """
        return tuple(r.rstrip_text() for r in self._rows)

    @property
    def display_lines(self) -> tuple[str, ...]:
        r"""Return space-padded text of width ``cols`` for every visible row.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=6)
        >>> term.feed(b"ok")
        >>> term.committed.display_lines
        ('ok    ', '      ')
        """
        cols = self._cols
        return tuple(_format_display_row(r, 0, cols) for r in self._rows)

    @property
    def text(self) -> str:
        r"""Return visible snapshot text with trailing blank rows omitted.

        Examples
        --------
        >>> term = Terminal(rows=3, cols=8)
        >>> term.feed(b"top\r\nnext")
        >>> term.committed.text
        'top\nnext'
        """
        return format_rows_text(self._rows)

    @property
    def unwrapped_text(self) -> str:
        r"""Return visible snapshot text with soft-wrapped rows joined.

        Contiguous ``row.wrapped`` rows join without ``"\n"`` while hard
        linebreaks stay ``"\n"`` and trailing blank rows are omitted.

        Examples
        --------
        >>> term = Terminal(rows=3, cols=8)
        >>> term.feed(b"hello world\r\nok")
        >>> term.committed.unwrapped_text
        'hello world\nok'
        """
        cached = self._unwrapped_text_cache
        if cached is None:
            cached = format_rows_text(self._rows, unwrap=True)
            object.__setattr__(self, "_unwrapped_text_cache", cached)
        return cached

    @t.overload
    def __getitem__(self, key: int) -> RowView: ...

    @t.overload
    def __getitem__(self, key: tuple[int, int]) -> Cell: ...

    @t.overload
    def __getitem__(
        self,
        key: slice | tuple[int, slice] | tuple[slice, int] | tuple[slice, slice],
    ) -> RegionView: ...

    @t.overload
    def __getitem__(
        self,
        key: tuple[slice | int, slice | int],
    ) -> Cell | RegionView: ...

    def __getitem__(
        self,
        key: int | slice | tuple[slice | int, slice | int],
    ) -> RowView | Cell | RegionView:
        r"""Index a row, single ``(row, col)`` cell, or 2D region view.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"\x1b[1mAB\x1b[0mCD\r\nEFGH")
        >>> snap = term.committed
        >>> snap[0, 1].text, snap[0, 1].style.bold
        ('B', True)
        >>> snap[0:2, 1:3].lines
        ('BC', 'FG')
        """
        return slice_grid(self._rows, self._cols, key)

    def format(
        self,
        output_format: OutputFormat = OutputFormat.PLAIN,
        *,
        policy: Policy = DEFAULT_POLICY,
        profile: Profile | None = None,
        unwrap: bool = False,
    ) -> str:
        r"""Render this snapshot using :class:`~libvt.format.Formatter`.

        Replay ``VT`` into a fresh :class:`~libvt.terminal.Terminal` of the same
        size and profile.
        The stream restores cell protection, scroll margins, and the active
        SGR, OSC 8, and DECSCA pen. Pending wrap is restored when the stream
        can redraw the captured edge glyph in place.

        Parameters
        ----------
        output_format : OutputFormat, default OutputFormat.PLAIN
            Target export representation (``PLAIN``, ``VT``, or ``HTML``).
        policy : Policy, optional
            URI and sequence policy applied when exporting hyperlinks or VT.
        profile : Profile | None, optional
            Terminal profile governing export defaults; defaults to the
            profile captured on this snapshot.
        unwrap : bool
            When ``True``, join soft-wrapped continuation rows onto a single
            line in ``PLAIN`` and ``HTML`` output.

        Returns
        -------
        str
            Formatted plain text, ANSI/DEC VT stream, or ``<pre>`` HTML block.

        Examples
        --------
        >>> from libvt.terminal import OutputFormat, Terminal
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"\x1b[1;32mhello world\x1b[0m")
        >>> snap = term.committed
        >>> snap.format(OutputFormat.PLAIN, unwrap=True)
        'hello world'
        >>> "<span" in snap.format(OutputFormat.HTML)
        True
        """
        return Formatter(
            output_format,
            policy=policy,
            profile=self._profile if profile is None else profile,
            unwrap=unwrap,
        ).format_snapshot(self)

    def to_dict(self) -> SnapshotDict:
        r"""Serialize snapshot state into a deterministic JSON-compatible dict.

        Returns
        -------
        SnapshotDict
            JSON-serializable dictionary of dimensions, ``lines``,
            ``history_lines``, ``cursor``, ``modes``, ``appearance``,
            ``program_status``, and ``placements``.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=8)
        >>> term.feed(b"\x1b]2;ci\x07pass")
        >>> data = term.committed.to_dict()
        >>> data["title"], data["lines"], data["cursor"]["col"]
        ('ci', ['pass', ''], 4)
        """
        return {
            "rows": self.rows,
            "cols": self.cols,
            "scrolled_total": self.scrolled_total,
            "evicted_total": self.evicted_total,
            "lines": list(self.lines),
            "history_lines": [fr.text for fr in self._history],
            "cursor": {
                "row": self.cursor.row,
                "col": self.cursor.col,
                "visible": self.cursor.visible,
                "shape": self.cursor.shape.value,
                "blinking": self.cursor.blinking,
                "pending_wrap": self.cursor.pending_wrap,
            },
            "title": self.title,
            "cwd": self.cwd,
            "cwd_uri": self.cwd_uri,
            "active_is_alt": self.active_is_alt,
            "appearance": {
                "scheme": self.appearance.scheme.name.lower(),
                "fg_rgb": list(self.appearance.fg_rgb),
                "bg_rgb": list(self.appearance.bg_rgb),
                "cursor_rgb": list(self.appearance.cursor_rgb),
                "palette_overrides": {
                    str(idx): list(rgb)
                    for idx, rgb in self.appearance.palette_overrides
                },
                "reverse_video": self.appearance.reverse_video,
            },
            "modes": sorted(m.name for m in self.modes if m.name is not None),
            "program_status": (
                {
                    "state": self.program_status.state.value,
                    "id": self.program_status.id,
                    "progress": self.program_status.progress,
                    "kind": (
                        self.program_status.kind.value
                        if self.program_status.kind is not None
                        else None
                    ),
                    "app": self.program_status.app,
                    "effective_app": self.program_status.effective_app,
                    "title": self.program_status.title,
                    "msg": self.program_status.msg,
                }
                if self.program_status is not None
                else None
            ),
            "placements": [
                {
                    "protocol": p.protocol.value,
                    "image_id": p.image_id,
                    "placement_id": p.placement_id,
                    "abs_row": p.abs_row,
                    "viewport_row": self.viewport_row(p.abs_row),
                    "col": p.col,
                    "rows": p.rows,
                    "cols": p.cols,
                    "z_index": p.z_index,
                    "virtual": p.virtual,
                }
                for p in self.placements
            ],
        }


__all__ = [
    "CellSpan",
    "ResyncReason",
    "ScreenDelta",
    "Snapshot",
    "SnapshotDict",
    "SyncToken",
    "SyncView",
]
