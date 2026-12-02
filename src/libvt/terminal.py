"""Virtual terminal emulator, immutable snapshots, and output formatters."""

from __future__ import annotations

import base64
import binascii
import collections
import collections.abc
import dataclasses
import encodings.cp437
import enum
import functools
import html
import itertools
import os
import re
import types
import typing as t
import urllib.parse
from dataclasses import dataclass

from libvt._grid import (
    _EMPTY_FROZEN_HISTORY,
    _PEN_BASE_MASK,
    _PEN_BG_MASK,
    FrozenRow,
    _CellExt,
    _FrozenHistory,
    _Row,
    make_cell_ext,
    pack_pen_base,
    raw_width_bits,
    unpack_style,
)
from libvt._ucd import (
    CLUSTER_NONE,
    GCB_PREPEND,
    SAFE_NARROW_BMP_RE,
    WidthRole,
    char_width,
    display_width,
    init_cluster_state,
    sanitize_terminal_text,
    step_cluster,
    ucd_lookup,
)
from libvt.config import (
    DEFAULT_LIMITS,
    DEFAULT_OSC7_HOSTS,
    DEFAULT_POLICY,
    DEFAULT_PROFILE,
    Charset,
    ClipboardReadPolicy,
    ColorScheme,
    DeccolmBehavior,
    Limits,
    Policy,
    Profile,
    RisAltScreenBehavior,
)
from libvt.events import (
    Bell,
    ClipboardReadRequested,
    ClipboardWrite,
    ColorSchemeQueried,
    CwdSource,
    EraseCause,
    Event,
    InBandResize,
    KittyCommand,
    KittyGraphic,
    KnownEvent,
    Notification,
    NotificationSource,
    NotificationUrgency,
    Passthrough,
    ProgramStatusChanged,
    PromptKind,
    PromptMark,
    PromptZone,
    Rect,
    RenderHoldChanged,
    ScreenErased,
    ShellCommandReported,
    ShellPropertyChanged,
    SixelData,
    SixelGraphic,
    TitleChanged,
    TitleTarget,
    UnhandledSequence,
    WorkingDirectoryChanged,
)
from libvt.exc import ProtocolError
from libvt.graphics import ImageMeta, ImagePlacement
from libvt.input import InputEvent, KittyKeyboardFlags, encode_input
from libvt.modes import (
    ALT_SCREEN_MODES,
    DEC_PRIVATE_MASK,
    TRANSIENT_SNAPSHOT_MODES,
    DecrpmValue,
    Mode,
    ModeState,
)
from libvt.parser import (
    CsiParams,
    Parser,
    ParserEncoding,
    ParserState,
    _byte_view,
    _parse_ascii_int,
    _parse_ascii_uint,
    parse_sgr,
)
from libvt.screen import (
    Cell,
    Cursor,
    CursorShape,
    RegionView,
    RowView,
    Screen,
    ScreenSet,
    ScrollRegion,
    _format_display_row,
    _HistoryView,
    format_rows_text,
    slice_grid,
)
from libvt.status import ProgramStatus, ProgramStatusStore
from libvt.style import (
    DEFAULT_APPEARANCE,
    DEFAULT_STYLE,
    AnsiColor,
    Appearance,
    Color,
    Hyperlink,
    IndexedColor,
    Style,
    UnderlineStyle,
    _resolve_color_rgb,
)

# DEC Special Graphics ('0') mapping for 0x5F..0x7E (VT100 / xterm / tmux tty-acs.c).
_DEC_SPECIAL_GRAPHICS = str.maketrans(
    {
        "_": " ",
        "`": "◆",
        "a": "▒",
        "b": "␉",
        "c": "␌",
        "d": "␍",
        "e": "␊",
        "f": "°",
        "g": "±",
        "h": "␤",
        "i": "␋",
        "j": "┘",
        "k": "┐",
        "l": "┌",
        "m": "└",
        "n": "┼",
        "o": "⎺",
        "p": "⎻",
        "q": "─",
        "r": "⎼",
        "s": "⎽",
        "t": "├",
        "u": "┤",
        "v": "┴",
        "w": "┬",
        "x": "│",
        "y": "≤",
        "z": "≥",
        "{": "π",
        "|": "≠",
        "}": "£",
        "~": "·",
    },
)

_UK_CHARSET = str.maketrans({"#": "£"})
# IBM PC / CP437 ('U') graphic glyphs in GR 0xA0..0xFF (console_codes(4) / CP437).
_CP437_HIGH_CHARSET = str.maketrans(
    {chr(i): encodings.cp437.decoding_table[i] for i in range(0xA0, 0x100)},
)

_SAFE_URI_PREFIXES = ("https://", "http://", "mailto:")
_PRINT_ASCII_RE = re.compile(rb"[\x20-\x7e]+")
_STR_BODY_UTF8_RE = re.compile(rb"[^\x07\x18\x1a\x1b\x7f]+")
_STR_BODY_LATIN1_RE = re.compile(rb"[^\x07\x18\x1a\x1b\x7f\x80-\x9f]+")


class _TerminalIdAllocator:
    """Fork-safe lazy per-PID random nonce paired with monotonic counter."""

    __slots__ = ("_counter", "_nonce", "_pid")

    def __init__(self) -> None:
        self._pid: int = -1
        self._nonce: int = 0
        self._counter = itertools.count(1).__next__

    def alloc(self) -> int:
        pid = os.getpid()
        if pid != self._pid:
            self._nonce = int.from_bytes(os.urandom(8), "big")
            self._pid = pid
        return (self._nonce << 32) | self._counter()


_TERMINAL_IDS = _TerminalIdAllocator()


def _alloc_terminal_id() -> int:
    return _TERMINAL_IDS.alloc()


#: Buffer view selector for :meth:`Terminal.sync_token` and incremental deltas.
type SyncView = t.Literal["working", "committed"]


class ResyncReason(enum.StrEnum):
    """Reason :meth:`Terminal.changes_since` emitted a full resynchronization."""

    #: Incremental delta; cached consumer state remains valid.
    NONE = "none"
    #: No prior :class:`SyncToken` was supplied (`token=None`).
    INITIAL = "initial"
    #: Token belonged to another :class:`Terminal` or different ``view``.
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
    r"""Opaque per-:class:`Terminal` watermark passed to :meth:`Terminal.changes_since`.

    Compare tokens with ``==`` and store them in sets or dictionaries via
    :func:`hash`; obtain instances from :meth:`Terminal.sync_token` or
    :attr:`ScreenDelta.token`.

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
        """Disallow direct construction; call :meth:`Terminal.sync_token`."""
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
    """Multi-consumer incremental screen update from :meth:`Terminal.changes_since`.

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
            Cached scrollback :class:`~libvt.screen.RowView` entries.
        viewport : list[RowView]
            Cached visible :class:`~libvt.screen.RowView` entries.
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


class StopOn(enum.IntFlag):
    """Boundary conditions for :meth:`Terminal.feed_until`."""

    #: No boundary condition matched yet.
    NONE = 0
    #: Reached the end of the supplied input buffer.
    EOF = 1
    #: Parser returned to ``GROUND`` state after an escape/control sequence.
    GROUND = 2
    #: Entered DEC ``?2026`` synchronized output (``CSI ? 2026 h``).
    SYNC_START = 4
    #: Completed DEC ``?2026`` synchronized output (``CSI ? 2026 l``).
    SYNC_END = 8
    #: Recorded an ``OSC 133`` semantic shell prompt mark.
    PROMPT_MARK = 16
    #: A program status record changed during input processing.
    PROGRAM_STATUS = 32


@dataclass(frozen=True, slots=True)
class StepResult:
    """Return value from :meth:`Terminal.feed_until`.

    Attributes
    ----------
    offset : int
        Next unconsumed byte index inside the input buffer.
    stopped_on : StopOn
        Flag(s) that triggered termination of the step.
    """

    offset: int
    stopped_on: StopOn


class OutputFormat(enum.StrEnum):
    """Export target formats supported by :class:`Formatter`."""

    #: Right-trimmed plain text without escape sequences.
    PLAIN = "plain"
    #: ANSI/DEC VT stream with the active viewport, pen, and modes.
    VT = "vt"
    #: Self-contained ``<pre>`` HTML fragment with ``<span>`` SGR styling.
    HTML = "html"


class FlightRecorder:
    r"""Bounded raw-byte ring buffer capturing recent VT traffic for diagnostics.

    Set ``max_bytes`` to the number of input bytes to retain. Zero counts
    input in :attr:`total_bytes` without retaining the payload.

    Examples
    --------
    >>> from libvt.terminal import FlightRecorder, Terminal
    >>> rec = FlightRecorder(max_bytes=128)
    >>> term = Terminal(rows=2, cols=10, recorder=rec)
    >>> term.feed(b"\x1b[1;32mREADY\x1b[0m")
    >>> rec.total_bytes, rec.tail()
    (16, b'\x1b[1;32mREADY\x1b[0m')
    """

    __slots__ = ("_buf", "_max_bytes", "_total_bytes")

    def __init__(self, *, max_bytes: int = 4_096) -> None:
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 0
        ):
            msg = f"max_bytes must be a nonnegative integer, got {max_bytes!r}"
            raise ValueError(msg)
        self._max_bytes = max_bytes
        self._buf = bytearray()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        """Return total byte count observed since initialization or ``clear()``."""
        return self._total_bytes

    def record(self, data: collections.abc.Buffer) -> None:
        """Append *data*, retaining at most ``max_bytes`` trailing bytes."""
        mv = _byte_view(data)
        n = len(mv)
        if n == 0:
            return
        self._total_bytes += n
        if n >= self._max_bytes:
            self._buf[:] = mv[n - self._max_bytes :]
            return
        overflow = len(self._buf) + n - self._max_bytes
        if overflow > 0:
            del self._buf[:overflow]
        self._buf.extend(mv)

    def tail(self, max_bytes: int = 256) -> bytes:
        """Return up to *max_bytes* of the most recently recorded input bytes."""
        if max_bytes <= 0 or not self._buf:
            return b""
        return bytes(self._buf[-max_bytes:])

    def clear(self) -> None:
        """Clear recorded bytes and reset ``total_bytes``."""
        self._buf.clear()
        self._total_bytes = 0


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


@dataclass(frozen=True, slots=True)
class _VtPen:
    style: Style = DEFAULT_STYLE
    hyperlink: Hyperlink | None = None
    protected: bool = False


_DEFAULT_VT_PEN = _VtPen()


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
    object.__setattr__(snap, "_frozen", False)
    snap._rows = rows
    hist_obj = _FrozenHistory.from_sequence(history)
    snap._history = hist_obj
    snap._cols = cols
    snap._profile = profile
    snap._scroll_region = scroll_region
    snap._vt_pen = pen
    eff_scrolled = (
        (0 if active_is_alt else len(hist_obj))
        if scrolled_total is None
        else scrolled_total
    )
    snap._scrolled_total = eff_scrolled
    snap._evicted_total = (
        (0 if active_is_alt else max(0, eff_scrolled - len(hist_obj)))
        if evicted_total is None
        else evicted_total
    )
    snap._text_cache = None
    snap._unwrapped_text_cache = None
    snap.cursor = cursor
    snap.title = title
    snap.cwd = cwd
    snap.cwd_uri = cwd_uri
    snap.modes = modes
    snap.active_is_alt = active_is_alt
    snap.prompt_zones = prompt_zones
    snap.program_status = program_status
    snap.program_statuses = types.MappingProxyType(dict(program_statuses))
    snap.generation = generation
    snap.appearance = appearance
    snap.images = types.MappingProxyType(dict(images) if images is not None else {})
    snap.placements = placements
    object.__setattr__(snap, "_frozen", True)
    return snap


class Snapshot:
    r"""Immutable point-in-time capture of terminal screen, history, and metadata.

    Obtain instances via :attr:`Terminal.committed` (tear-free across ``?2026``
    synchronized frames) or :meth:`Terminal.snapshot` (immediate working
    buffer). Once captured, a ``Snapshot`` never mutates when later bytes
    arrive on the :class:`Terminal` and can be shared across threads without
    locking.

    Index ``snap[row]`` for a :class:`~libvt.screen.RowView`, ``snap[row, col]``
    for an immutable :class:`~libvt.screen.Cell`, or ``snap[r0:r1, c0:c1]`` for
    a rectangular :class:`~libvt.screen.RegionView`. Render a visual grid box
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
        Read-only mapping of stored ``SIXEL`` / Kitty :class:`ImageMeta` items.
    placements : tuple[ImagePlacement, ...]
        Immutable active + scrollback :class:`ImagePlacement` records.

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
        "_frozen",
        "_history",
        "_profile",
        "_rows",
        "_scroll_region",
        "_scrolled_total",
        "_text_cache",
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
    _frozen: bool
    _history: _FrozenHistory
    _profile: Profile
    _rows: tuple[_Row, ...]
    _scroll_region: ScrollRegion
    _scrolled_total: int
    _text_cache: str | None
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
        """Disallow direct construction; call :meth:`Terminal.snapshot`."""
        msg = "Snapshot cannot be instantiated directly; call Terminal.snapshot()"
        raise TypeError(msg)

    def __setattr__(self, name: str, value: object) -> None:
        """Reject attribute mutation once snapshot initialization completes."""
        if getattr(self, "_frozen", False):
            msg = f"Snapshot is immutable; cannot assign {name!r}"
            raise AttributeError(msg)
        object.__setattr__(self, name, value)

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
        r"""Return :class:`~libvt.screen.RowView` at *abs_row* in history or viewport.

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
        r"""Return a ``(rows, cols)`` :class:`~libvt.screen.RegionView` at *offset*.

        Parameters
        ----------
        offset : int
            Zero-based upward scroll offset in terminal rows. ``0`` returns the
            captured active viewport; positive values scroll into retained
            primary history (clamped to ``len(history)``). Alternate-screen
            snapshots (:attr:`~libvt.terminal.Snapshot.active_is_alt` is
            ``True``) always return their alternate viewport without blending
            primary scrollback.

        Returns
        -------
        RegionView
            Immutable rectangular view with height
            :attr:`~libvt.terminal.Snapshot.rows` and width
            :attr:`~libvt.terminal.Snapshot.cols`.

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
        cached = self._text_cache
        if cached is None:
            cached = format_rows_text(self._rows)
            object.__setattr__(self, "_text_cache", cached)
        return cached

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
        profile: Profile = DEFAULT_PROFILE,
        unwrap: bool = False,
    ) -> str:
        r"""Render this snapshot using :class:`Formatter`.

        Replay ``VT`` into a fresh :class:`Terminal` of the same size and
        profile.
        The stream restores cell protection, scroll margins, and the active
        SGR, OSC 8, and DECSCA pen. Pending wrap is restored when the stream
        can redraw the captured edge glyph in place.

        Parameters
        ----------
        output_format : OutputFormat, default OutputFormat.PLAIN
            Target export representation (``PLAIN``, ``VT``, or ``HTML``).
        policy : Policy, optional
            URI and sequence policy applied when exporting hyperlinks or VT.
        profile : Profile, optional
            Terminal profile governing width rules during export.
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
            profile=profile,
            unwrap=unwrap,
        ).format_snapshot(self)

    def to_dict(self) -> dict[str, t.Any]:
        r"""Serialize snapshot state into a deterministic JSON-compatible dict.

        Returns
        -------
        dict[str, Any]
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


class Formatter:
    r"""Serialize a :class:`Snapshot` to plain text, VT sequences, or HTML.

    Replay VT output into a fresh :class:`Terminal` of the same size and
    profile.
    See :meth:`Snapshot.format` for the VT export contract.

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
        n_rows = len(snapshot._rows)
        r_idx = 0
        while r_idx < n_rows:
            chain_start = r_idx
            if self.unwrap:
                while snapshot._rows[r_idx].wrapped and r_idx + 1 < n_rows:
                    r_idx += 1
            chain_end = r_idx
            r_idx += 1

            last_content_idx = -1
            if chain_end > chain_start:
                for k in range(chain_end, chain_start - 1, -1):
                    rk = snapshot._rows[k]
                    if rk.text_used > 0 or rk.used > 0:
                        last_content_idx = k
                        break

            merged_runs: list[tuple[str, Style, Hyperlink | None]] = []
            for k in range(chain_start, chain_end + 1):
                row = snapshot._rows[k]
                for run in RowView(row).runs:
                    if not run.text:
                        continue
                    if (
                        merged_runs
                        and merged_runs[-1][1] == run.style
                        and merged_runs[-1][2] == run.hyperlink
                    ):
                        prev_txt, _, _ = merged_runs[-1]
                        merged_runs[-1] = (
                            prev_txt + run.text,
                            run.style,
                            run.hyperlink,
                        )
                    else:
                        merged_runs.append((run.text, run.style, run.hyperlink))
                if k < last_content_idx:
                    eff_cols = (
                        row.cols - 1
                        if (
                            row.cols > 0
                            and raw_width_bits(row.attr_at(row.cols - 1))
                            == int(WidthRole.SPACER_HEAD)
                        )
                        else row.cols
                    )
                    prev_used = min(eff_cols, row.used)
                    if prev_used < eff_cols:
                        gap_txt = " " * (eff_cols - prev_used)
                        if (
                            merged_runs
                            and merged_runs[-1][1] == DEFAULT_STYLE
                            and merged_runs[-1][2] is None
                        ):
                            prev_txt, _, _ = merged_runs[-1]
                            merged_runs[-1] = (
                                prev_txt + gap_txt,
                                DEFAULT_STYLE,
                                None,
                            )
                        else:
                            merged_runs.append((gap_txt, DEFAULT_STYLE, None))

            chunks: list[str] = []
            for run_text, style, hyperlink in merged_runs:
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


class _TerminalSink:
    """Private ``ActionSink`` forwarding parser actions into :class:`Terminal`."""

    __slots__ = ("_term",)

    def __init__(self, term: Terminal) -> None:
        self._term = term

    def on_print(self, text: str) -> None:
        self._term._handle_print(text)

    def on_execute(self, byte: int) -> None:
        self._term._handle_execute(byte)

    def on_esc(self, intermediates: bytes, final: int) -> None:
        self._term._handle_esc(intermediates, final)

    def on_csi(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
    ) -> None:
        self._term._handle_csi(prefix, params, intermediates, final)

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        self._term._handle_osc(code, data, terminator)

    def on_dcs(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        self._term._handle_dcs(prefix, params, intermediates, final, data)

    def on_apc(self, data: bytes) -> None:
        self._term._handle_apc(data)

    def on_overflow(self, kind: str, limit: int) -> None:
        self._term._unhandled(kind, f"{kind.upper()} overflow (>{limit} bytes)")

    def on_window_rename(self, data: bytes) -> None:
        self._term._handle_window_rename(data)


def _utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


_KNOWN_EVENT_TYPES: frozenset[type[Event]] = frozenset(
    {
        Bell,
        ClipboardReadRequested,
        ClipboardWrite,
        ColorSchemeQueried,
        InBandResize,
        KittyGraphic,
        Notification,
        Passthrough,
        ProgramStatusChanged,
        PromptMark,
        RenderHoldChanged,
        ScreenErased,
        ShellCommandReported,
        ShellPropertyChanged,
        SixelGraphic,
        TitleChanged,
        UnhandledSequence,
        WorkingDirectoryChanged,
    }
)


def _value_byte_cost(val: object, *, depth: int = 0) -> int:
    """Estimate UTF-8 and buffer byte cost of an arbitrary event attribute value.

    Parameters
    ----------
    val : object
        Attribute value or nested container element from a custom
        :class:`~libvt.events.Event` subclass.
    depth : int
        Current recursion depth (bounded at ``4``).

    Returns
    -------
    int
        Estimated byte footprint contributed by *val*.

    References
    ----------
    - `PEP 557 — Data Classes
      <https://peps.python.org/pep-0557/>`__

    Examples
    --------
    >>> from libvt.terminal import _value_byte_cost
    >>> _value_byte_cost((b"abc", "日本")) > 9
    True
    """
    if isinstance(val, str):
        return _utf8_len(val)
    if isinstance(val, (bytes, bytearray, memoryview)):
        return len(val)
    if depth >= 4 or val is None or isinstance(val, (int, float, bool, enum.Enum)):
        return 0
    if isinstance(val, collections.abc.Mapping):
        return 32 + sum(
            16
            + _value_byte_cost(k, depth=depth + 1)
            + _value_byte_cost(v, depth=depth + 1)
            for k, v in val.items()
        )
    if isinstance(val, (tuple, list, set, frozenset)):
        return 16 + sum(8 + _value_byte_cost(item, depth=depth + 1) for item in val)
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return 32 + sum(
            _value_byte_cost(getattr(val, fld.name), depth=depth + 1)
            for fld in dataclasses.fields(val)
        )
    return 0


def _known_event_byte_cost(event: KnownEvent) -> int:
    """Compute byte cost for a built-in :type:`~libvt.events.KnownEvent`.

    Parameters
    ----------
    event : KnownEvent
        Concrete built-in core event instance.

    Returns
    -------
    int
        Estimated byte footprint charged against
        :attr:`~libvt.config.Limits.max_event_bytes`.

    References
    ----------
    - `PEP 695 — Type Parameter Syntax (type aliases)
      <https://peps.python.org/pep-0695/>`__

    Examples
    --------
    >>> from libvt.events import Bell, TitleChanged
    >>> from libvt.terminal import _known_event_byte_cost
    >>> _known_event_byte_cost(Bell()), _known_event_byte_cost(TitleChanged(title="hi"))
    (64, 66)
    """
    if isinstance(event, Passthrough):
        return 64 + len(event.data)
    if isinstance(event, SixelGraphic):
        return 64 + len(event.data.payload) + len(event.data.params) * 8
    if isinstance(event, KittyGraphic):
        ctrl_cost = sum(
            32 + _utf8_len(k) + _utf8_len(v) for k, v in event.command.control.items()
        )
        return 64 + len(event.command.payload) + ctrl_cost
    if isinstance(event, ClipboardWrite):
        return 64 + _utf8_len(event.selection) + _utf8_len(event.text)
    if isinstance(event, ClipboardReadRequested):
        return 64 + _utf8_len(event.selection)
    if isinstance(event, Notification):
        return (
            64
            + _utf8_len(event.notification_id)
            + _utf8_len(event.title)
            + _utf8_len(event.body)
        )
    if isinstance(event, TitleChanged):
        return 64 + _utf8_len(event.title)
    if isinstance(event, WorkingDirectoryChanged):
        return 64 + _utf8_len(event.uri) + _utf8_len(event.path)
    if isinstance(event, ShellCommandReported):
        nonce_cost = _utf8_len(event.nonce) if event.nonce is not None else 0
        return 64 + _utf8_len(event.command) + nonce_cost
    if isinstance(event, ShellPropertyChanged):
        return 64 + _utf8_len(event.name) + _utf8_len(event.value)
    if isinstance(event, ProgramStatusChanged):
        cost = 64 + _utf8_len(event.task_id)
        st = event.status
        if st is not None:
            cost += 64 + _utf8_len(st.id)
            if st.app is not None:
                cost += _utf8_len(st.app)
            if st.effective_app is not None:
                cost += _utf8_len(st.effective_app)
            if st.title is not None:
                cost += _utf8_len(st.title)
            if st.msg is not None:
                cost += _utf8_len(st.msg)
        return cost
    if isinstance(event, UnhandledSequence):
        return 64 + _utf8_len(event.kind) + _utf8_len(event.summary)
    if isinstance(
        event,
        (
            Bell,
            PromptMark,
            RenderHoldChanged,
            ColorSchemeQueried,
            InBandResize,
            ScreenErased,
        ),
    ):
        return 64
    t.assert_never(event)


def _event_byte_cost(event: Event) -> int:
    """Estimate retention byte cost for any :class:`~libvt.events.Event`.

    Parameters
    ----------
    event : Event
        Built-in or third-party :class:`~libvt.events.Event` instance.

    Returns
    -------
    int
        Estimated byte footprint charged against
        :attr:`~libvt.config.Limits.max_event_bytes`.

    References
    ----------
    - `PEP 557 — Data Classes
      <https://peps.python.org/pep-0557/>`__

    Examples
    --------
    >>> from libvt.events import Bell
    >>> from libvt.terminal import _event_byte_cost
    >>> _event_byte_cost(Bell())
    64
    """
    if type(event) in _KNOWN_EVENT_TYPES:
        return _known_event_byte_cost(t.cast("KnownEvent", event))
    return 32 + _value_byte_cost(event)


def _parse_ascii_uint_bytes(raw: bytes, *, max_val: int) -> int | None:
    if not raw:
        return None
    acc = 0
    for b in raw:
        if not (0x30 <= b <= 0x39):
            return None
        acc = acc * 10 + (b - 0x30)
        if acc > max_val:
            return None
    return acc


def _format_osc_rgb(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"rgb:{r:02x}{r:02x}/{g:02x}{g:02x}/{b:02x}{b:02x}"


def _parse_ascii_hex(raw: str) -> int | None:
    if not raw:
        return None
    acc = 0
    for ch in raw:
        code = ord(ch)
        if 0x30 <= code <= 0x39:
            digit = code - 0x30
        elif 0x41 <= code <= 0x46:
            digit = code - 0x41 + 10
        elif 0x61 <= code <= 0x66:
            digit = code - 0x61 + 10
        else:
            return None
        acc = (acc << 4) | digit
    return acc


def _parse_osc_rgb(spec: bytes) -> tuple[int, int, int] | None:
    try:
        text = spec.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if text.startswith("#") and len(text) == 7:
        r = _parse_ascii_hex(text[1:3])
        g = _parse_ascii_hex(text[3:5])
        b = _parse_ascii_hex(text[5:7])
        if r is None or g is None or b is None:
            return None
        return (r, g, b)
    if text.lower().startswith("rgb:"):
        parts = text[4:].split("/")
        if len(parts) != 3:
            return None
        vals: list[int] = []
        for comp in parts:
            if not (1 <= len(comp) <= 4):
                return None
            raw = _parse_ascii_hex(comp)
            if raw is None:
                return None
            scale = (1 << (4 * len(comp))) - 1
            vals.append((raw * 255) // scale)
        return (vals[0], vals[1], vals[2])
    return None


_OSC52_SELECTION_BYTES: frozenset[int] = frozenset(b"cpqs01234567")


def _parse_osc52_selection(raw: bytes) -> str | None:
    r"""Validate an ``OSC 52`` selection designator token against ``[cpqs0-7]*``.

    Parameters
    ----------
    raw : bytes
        Bytes preceding the first ``;`` inside an ``OSC 52`` payload.

    Returns
    -------
    str | None
        Validated ASCII selection string (``"c"`` when *raw* is empty), or
        ``None`` if *raw* exceeds ``16`` bytes or contains any byte outside
        ``cpqs01234567``.

    References
    ----------
    - `xterm Control Sequences — Manipulate Selection Data (OSC 52)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
    - `tmux/tmux input.c — input_osc_52 (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L3376-L3392>`__

    Examples
    --------
    >>> from libvt.terminal import _parse_osc52_selection
    >>> _parse_osc52_selection(b""), _parse_osc52_selection(b"pc")
    ('c', 'pc')
    >>> _parse_osc52_selection(b"\x00evil"), _parse_osc52_selection(b"\xff")
    (None, None)
    """
    if not raw:
        return "c"
    if len(raw) > 16 or any(b not in _OSC52_SELECTION_BYTES for b in raw):
        return None
    return raw.decode("ascii")


def _hex_encode(text: str) -> str:
    return text.encode("utf-8").hex()


def _unescape_osc_633(raw: str) -> str:
    r"""Decode ``OSC 633`` backslash and ``\xAB`` hex-byte escape sequences.

    VS Code shell-integration scripts serialize ``\`` as ``\\`` and ``;`` plus
    control bytes ``0x00..0x20`` as ``\xAB`` so semicolons inside command text
    or paths never collide with ``OSC 633`` field delimiters. Split ``OSC 633``
    fields on ``;`` first, then pass each field through :func:`_unescape_osc_633`.
    Consecutive ``\xAB`` escapes are buffered and decoded together as UTF-8.

    Parameters
    ----------
    raw : str
        Single semicolon-delimited ``OSC 633`` field before unescaping.

    Returns
    -------
    str
        Unescaped field string.

    References
    ----------
    - `VS Code Terminal Shell Integration — Escaping values
      <https://code.visualstudio.com/docs/terminal/shell-integration>`__
    - `microsoft/vscode osc633Parser.ts (1.148.0)
      <https://github.com/microsoft/vscode/blob/1.148.0/src/vs/platform/agentHost/node/osc633Parser.ts#L86-L97>`__
    - `microsoft/vscode shellIntegrationAddon.ts (1.148.0)
      <https://github.com/microsoft/vscode/blob/1.148.0/src/vs/platform/terminal/common/xterm/shellIntegrationAddon.ts#L812-L835>`__

    Examples
    --------
    >>> from libvt.terminal import _unescape_osc_633
    >>> _unescape_osc_633(r"printf \\x3b\x3becho\x0aok")
    'printf \\x3b;echo\nok'
    >>> _unescape_osc_633(r"/tmp/\xe6\x97\xa5\xe6\x9c\xac")
    '/tmp/日本'
    """
    if "\\" not in raw:
        return raw
    out: list[str] = []
    hex_buf = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in ("x", "X") and i + 3 < n:
                hv = _parse_ascii_hex(raw[i + 2 : i + 4])
                if hv is not None:
                    hex_buf.append(hv)
                    i += 4
                    continue
            if hex_buf:
                out.append(hex_buf.decode("utf-8", errors="replace"))
                hex_buf.clear()
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        if hex_buf:
            out.append(hex_buf.decode("utf-8", errors="replace"))
            hex_buf.clear()
        out.append(raw[i])
        i += 1
    if hex_buf:
        out.append(hex_buf.decode("utf-8", errors="replace"))
    return "".join(out)


_TERMINFO_CAPS: dict[str, str] = {
    "TN": "xterm-256color",
    "Co": "256",
    "colors": "256",
    "RGB": "8/8/8",
    "Tc": "",
    "Smulx": "\x1b[4:%p1%dm",
    "Setulc": "\x1b[58:2::%p1%{65536}%/%d:%p1%{256}%/%{255}%&%d:%p1%{255}%&%dm",
    "Sync": "\x1b[?2026%?%p1%{1}%-%tl%eh%;",
}


def _validate_rgb_triplet(
    val: tuple[int, int, int],
    label: str,
) -> tuple[int, int, int]:
    """Validate that *val* is a 3-tuple of 8-bit integers in ``0..255``.

    Examples
    --------
    >>> from libvt.terminal import _validate_rgb_triplet
    >>> _validate_rgb_triplet((16, 32, 64), "bg_rgb")
    (16, 32, 64)
    """
    if len(val) != 3 or any(
        isinstance(c, bool) or not isinstance(c, int) or not (0 <= c <= 255)
        for c in val
    ):
        msg = f"{label} must be 3 ints in 0..255, got {val!r}"
        raise ValueError(msg)
    return (val[0], val[1], val[2])


class Terminal:
    r"""Headless terminal emulator over a streaming VT500 parser.

    Every method call and attribute read on a :class:`Terminal` instance
    (including capturing state via :meth:`snapshot` or :attr:`committed`)
    belongs to a single owning thread or ``asyncio`` event loop unless
    externally synchronized. Returned :class:`Snapshot` values are immutable
    and safe to pass across threads without locking.

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> from libvt.testing import serialize_vt_snapshot
    >>> term = Terminal(rows=2, cols=16)
    >>> term.feed(b"\x1b[1;32mBUILD\x1b[0m ok\r\n2 passed")
    >>> print(serialize_vt_snapshot(term.committed))
    size=16x2 cursor=(1,8,vis=True) alt=False modes=[]
    ┌────────────────┐
    │BUILD ok        │
    │2 passed        │
    └────────────────┘
    styles:
      r0[0..5]: bold fg=green
    """

    def __init__(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        profile: Profile = DEFAULT_PROFILE,
        policy: Policy = DEFAULT_POLICY,
        limits: Limits = DEFAULT_LIMITS,
        on_event: collections.abc.Callable[[Event], None] | None = None,
        on_pty_write: collections.abc.Callable[[bytes], None] | None = None,
        record_events: bool = False,
        recorder: FlightRecorder | None = None,
        encoding: ParserEncoding = "utf-8",
        newline_mode: bool = False,
    ) -> None:
        self._profile = profile
        self._policy = policy
        self._limits = limits
        self._encoding: ParserEncoding = encoding
        self._newline_mode: bool = newline_mode
        self._on_event = on_event
        self._on_pty_write = on_pty_write
        self._on_reply_queued: collections.abc.Callable[[], None] | None = None
        self._record_events = record_events
        self._recorder = recorder
        self._events: collections.deque[Event] = collections.deque()
        self._event_bytes: int = 0
        self._terminal_id: int = _alloc_terminal_id()
        self._generation: int = 0
        self._committed_generation: int = 0
        self._epoch: int = 0
        self._aux_revision: int = 0
        self._appearance_revision: int = 0
        self._cached_appearance: Appearance | None = None
        self._sync_generation: int = 0
        self._sync_hold_pending: bool = False
        self._cached_snapshot: Snapshot | None = None
        self._cached_row_gen: int = -1
        self._held_snapshot: Snapshot | None = None
        self._held_sync_token: SyncToken | None = None
        self._step_event: StopOn = StopOn.NONE
        self._passthrough_depth: int = 0
        self._screens = ScreenSet(
            rows=rows,
            cols=cols,
            scrollback=scrollback,
            keyboard_stack_depth=limits.max_keyboard_stack,
            cell_height_px=profile.screen.cell_height_px,
            max_images=limits.max_images,
            max_placements=limits.max_placements,
            max_image_dimension=limits.max_image_dimension,
            top_margin_scrolls_to_history=profile.screen.top_margin_scrolls_to_history,
            profile=profile,
            on_mutate=self._on_screen_mutate,
        )
        self._screens.primary._on_mutate = functools.partial(
            self._on_screen_mutate, screen=self._screens.primary
        )
        self._screens.alternate._on_mutate = functools.partial(
            self._on_screen_mutate, screen=self._screens.alternate
        )
        self._modes = ModeState(
            reset_any_mouse_encoding=profile.input.reset_any_mouse_encoding,
            on_mutate=self._before_mutate,
            on_set_mode=self._intercept_mode_set,
        )
        if newline_mode:
            self._modes._enabled.add(Mode.LNM)
        self._parser = Parser(
            encoding=encoding,
            allow_encoding_switch=profile.screen.allow_encoding_switch,
            tmux_window_rename=profile.screen.allow_esc_k_title,
            abort_dispatch_osc=policy.abort_dispatch_osc,
            limits=limits,
        )
        self._docs_utf8_active: bool = encoding == "utf-8"
        self._saved_docs_charset: (
            tuple[tuple[Charset, Charset, Charset, Charset], int, int | None] | None
        ) = None
        self._passthrough_parser: Parser | None = None
        self._sink = _TerminalSink(self)
        self._sgr_memo: dict[tuple[Style, CsiParams], Style] = {}
        self._style: Style = DEFAULT_STYLE
        self._protected: bool = False
        self._pen_word: int = 0
        self._hyperlink: Hyperlink | None = None
        self._cell_ext: _CellExt | None = None
        def_g: tuple[Charset, Charset, Charset, Charset] = (
            "B",
            profile.screen.default_g1_charset,
            "B",
            "B",
        )
        self._g_sets: list[Charset] = list(def_g)
        self._gl: int = 0
        self._single_shift: int | None = None
        self._saved_primary = _SavedCursor(g_sets=def_g)
        self._saved_alt = _SavedCursor(g_sets=def_g)
        self._saved_decsc = _SavedCursor(g_sets=def_g)
        self._saved_private_modes: dict[Mode, bool] = {}
        self._has_alt_saved: bool = False
        self._last_printed: str = ""
        self._last_printed_pos: tuple[int, int] | None = None
        self._cluster_state: int = CLUSTER_NONE
        self._cluster_len: int = 0
        self._pending_prepend: str = ""
        self._title: str = ""
        self._icon_title: str = ""
        self._window_name: str = ""
        self._host_scheme: ColorScheme = profile.queries.color_scheme
        self._host_fg_rgb: tuple[int, int, int] = profile.queries.fg_rgb
        self._host_bg_rgb: tuple[int, int, int] = profile.queries.bg_rgb
        self._host_cursor_rgb: tuple[int, int, int] = profile.queries.cursor_rgb
        self._host_palette: dict[int, tuple[int, int, int]] = {}
        self._sixel_color_registers: int = min(
            profile.queries.sixel_color_registers,
            profile.queries.max_sixel_color_registers,
        )
        self._sixel_geometry_px: tuple[int, int] | None = None
        self._guest_fg_rgb: tuple[int, int, int] | None = None
        self._guest_bg_rgb: tuple[int, int, int] | None = None
        self._guest_cursor_rgb: tuple[int, int, int] | None = None
        self._guest_palette: dict[int, tuple[int, int, int]] = {}
        self._title_stack: list[str] = []
        self._icon_title_stack: list[str] = []
        self._cwd: str = ""
        self._cwd_uri: str = ""
        self._prompt_zones: collections.deque[PromptZone] = collections.deque(
            maxlen=limits.max_prompt_zones,
        )
        self._last_prompt_osc_code: int = 0
        self._last_prompt_zone: PromptZone | None = None
        self._status_store = ProgramStatusStore(
            max_records=limits.max_status_records,
        )
        self._pending_osc99: dict[
            str,
            tuple[bytearray, bytearray, NotificationUrgency, int],
        ] = {}
        self._replies = bytearray()

    @classmethod
    def from_size(
        cls,
        size: os.terminal_size,
        *,
        scrollback: int = 2_000,
        profile: Profile = DEFAULT_PROFILE,
        policy: Policy = DEFAULT_POLICY,
        limits: Limits = DEFAULT_LIMITS,
        encoding: ParserEncoding = "utf-8",
        record_events: bool = False,
    ) -> Terminal:
        """Construct a :class:`Terminal` from :class:`os.terminal_size`."""
        return cls(
            rows=size.lines,
            cols=size.columns,
            scrollback=scrollback,
            profile=profile,
            policy=policy,
            limits=limits,
            encoding=encoding,
            record_events=record_events,
        )

    @property
    def rows(self) -> int:
        """Return active screen height in rows."""
        return self._screens.active.rows

    @property
    def cols(self) -> int:
        """Return active screen width in columns."""
        return self._screens.active.cols

    @property
    def profile(self) -> Profile:
        """Return active :class:`~libvt.config.Profile`."""
        return self._profile

    @property
    def policy(self) -> Policy:
        """Return active :class:`~libvt.config.Policy`."""
        return self._policy

    @property
    def limits(self) -> Limits:
        """Return active :class:`~libvt.config.Limits`."""
        return self._limits

    @property
    def parser_state(self) -> ParserState:
        """Return current :class:`~libvt.parser.ParserState`."""
        return self._parser.state

    @property
    def encoding(self) -> ParserEncoding:
        """Return active wire character encoding (``"utf-8"`` or ``"latin-1"``)."""
        return self._parser.encoding

    @property
    def at_ground_state(self) -> bool:
        r"""Return ``True`` when the parser is in ``GROUND`` with no pending UTF-8.

        References
        ----------
        - `Paul Flo Williams — A parser for DEC's ANSI-compatible video terminals
          <https://vt100.net/emu/dec_ansi_parser>`__
        - `ghostty-org/ghostty src/terminal/Parser.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/Parser.zig#L15-L23>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=10)
        >>> term.feed(b"\xe6\x97")
        >>> term.at_ground_state
        False
        >>> term.feed(b"\xa5")
        >>> term.at_ground_state
        True
        """
        return self._parser.at_ground_state and (
            self._passthrough_parser is None or self._passthrough_parser.at_ground_state
        )

    @property
    def recorder(self) -> FlightRecorder | None:
        """Return attached :class:`FlightRecorder`, if any."""
        return self._recorder

    @property
    def screen(self) -> Screen:
        """Return the currently active :class:`~libvt.screen.Screen`."""
        return self._screens.active

    @property
    def screens(self) -> ScreenSet:
        """Return the dual primary/alternate :class:`~libvt.screen.ScreenSet`."""
        return self._screens

    @property
    def history(self) -> collections.abc.Sequence[RowView]:
        """Return sealed scrollback :class:`~libvt.screen.RowView` lines."""
        return self._screens.primary.history

    @property
    def cursor(self) -> Cursor:
        """Return current zero-based :class:`~libvt.screen.Cursor`."""
        return self._screens.active.cursor

    @property
    def title(self) -> str:
        """Return window title set by ``OSC 0`` / ``OSC 2``."""
        return self._title

    @property
    def icon_title(self) -> str:
        r"""Return icon title set by ``OSC 0`` / ``OSC 1`` or ``CSI 23 ; 1 t``.

        Returns
        -------
        str
            Current icon/tab title string (``""`` initially and after ``RIS``).

        References
        ----------
        - `xterm Control Sequences — Operating System Controls (OSC 0 / 1)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=20)
        >>> term.feed(b"\x1b]1;my-icon\x07\x1b]2;my-win\x07")
        >>> (term.icon_title, term.title)
        ('my-icon', 'my-win')
        """
        return self._icon_title

    @property
    def window_name(self) -> str:
        r"""Return ``tmux`` window name set by ``ESC k <name> ESC \``."""
        return self._window_name

    @property
    def cwd(self) -> str:
        """Return local working directory path accepted under ``Policy.osc7_hosts``."""
        return self._cwd

    @property
    def cwd_uri(self) -> str:
        """Return raw ``OSC 7`` / ``OSC 9;9`` working directory URI."""
        return self._cwd_uri

    @property
    def modes(self) -> ModeState:
        """Return current :class:`~libvt.modes.ModeState`."""
        return self._modes

    @property
    def appearance(self) -> Appearance:
        r"""Return live :class:`~libvt.style.Appearance` of the working buffer.

        While DEC mode ``?2026`` synchronized output is active, live dynamic
        color mutations appear on ``term.appearance`` immediately while
        ``term.committed.appearance`` retains the pre-hold frame until ``?2026l``.

        References
        ----------
        - `ghostty-org/ghostty src/terminal/modes.zig — ?2026 (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L402>`__
        - `tmux/tmux input.c — OSC 10-12 / 104 / 110-112 (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L2748-L2770>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=10)
        >>> term.feed(b"\x1b[?2026h\x1b]11;#112233\x07")
        >>> term.appearance.bg_rgb, term.committed.appearance.bg_rgb
        ((17, 34, 51), (30, 30, 30))
        """
        return self._current_appearance()

    def _effective_fg_rgb(self) -> tuple[int, int, int]:
        r"""Return active guest ``OSC 10`` foreground RGB, else host ``fg_rgb``.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal()
        >>> term.feed(b"\x1b]10;#abcdef\x07")
        >>> term._effective_fg_rgb()
        (171, 205, 239)
        """
        return (
            self._guest_fg_rgb if self._guest_fg_rgb is not None else self._host_fg_rgb
        )

    def _effective_bg_rgb(self) -> tuple[int, int, int]:
        r"""Return active guest ``OSC 11`` background RGB, else host ``bg_rgb``.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal()
        >>> term.feed(b"\x1b]11;#010203\x07")
        >>> term._effective_bg_rgb()
        (1, 2, 3)
        """
        return (
            self._guest_bg_rgb if self._guest_bg_rgb is not None else self._host_bg_rgb
        )

    def _effective_cursor_rgb(self) -> tuple[int, int, int]:
        r"""Return active guest ``OSC 12`` cursor RGB, else host ``cursor_rgb``.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal()
        >>> term.feed(b"\x1b]12;#ff00aa\x07")
        >>> term._effective_cursor_rgb()
        (255, 0, 170)
        """
        return (
            self._guest_cursor_rgb
            if self._guest_cursor_rgb is not None
            else self._host_cursor_rgb
        )

    def _effective_palette_entry(self, idx: int) -> tuple[int, int, int]:
        r"""Resolve 256-color *idx* prioritizing guest ``OSC 4``, then host, then base.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal()
        >>> term.feed(b"\x1b]4;1;#cc0000\x07")
        >>> term._effective_palette_entry(1)
        (204, 0, 0)
        """
        guest = self._guest_palette.get(idx)
        if guest is not None:
            return guest
        host = self._host_palette.get(idx)
        if host is not None:
            return host
        return _resolve_color_rgb(IndexedColor(idx), (0, 0, 0))

    def _bump_appearance(self) -> None:
        """Invalidate cached :class:`~libvt.style.Appearance` and advance revision.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal()
        >>> rev0 = term._appearance_revision
        >>> term._bump_appearance()
        >>> term._appearance_revision == rev0 + 1
        True
        """
        self._cached_appearance = None
        self._appearance_revision += 1

    def _current_appearance(self, *, reverse_video: bool | None = None) -> Appearance:
        """Compose a frozen :class:`~libvt.style.Appearance` from host + guest layers.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal()
        >>> term._current_appearance(reverse_video=True).reverse_video
        True
        """
        eff_rev = (
            self._modes.is_set(Mode.DECSCNM) if reverse_video is None else reverse_video
        )
        cached = self._cached_appearance
        if cached is not None and cached.reverse_video == eff_rev:
            return cached
        merged: dict[int, tuple[int, int, int]] = {
            idx: rgb
            for idx, rgb in self._host_palette.items()
            if rgb != _resolve_color_rgb(IndexedColor(idx), (0, 0, 0))
        }
        for idx, rgb in self._guest_palette.items():
            if rgb != _resolve_color_rgb(IndexedColor(idx), (0, 0, 0)):
                merged[idx] = rgb
            else:
                merged.pop(idx, None)
        app = Appearance(
            scheme=self._host_scheme,
            fg_rgb=self._effective_fg_rgb(),
            bg_rgb=self._effective_bg_rgb(),
            cursor_rgb=self._effective_cursor_rgb(),
            palette_overrides=tuple(sorted(merged.items())),
            reverse_video=eff_rev,
        )
        if reverse_video is None:
            self._cached_appearance = app
        return app

    def set_theme(
        self,
        *,
        scheme: ColorScheme | None = None,
        fg_rgb: tuple[int, int, int] | None = None,
        bg_rgb: tuple[int, int, int] | None = None,
        cursor_rgb: tuple[int, int, int] | None = None,
        palette: collections.abc.Mapping[int, tuple[int, int, int]] | None = None,
    ) -> None:
        r"""Update host theme defaults without clobbering active guest overrides.

        When DEC mode ``?2031`` (:attr:`~libvt.modes.Mode.COLOR_SCHEME_UPDATES`)
        is enabled and any host theme attribute changes, queues an unsolicited
        ``CSI ? 997 ; Ps n`` notification (subject to
        :attr:`~libvt.config.Policy.emit_replies`). Subsequent guest resets
        (``OSC 104``, ``OSC 110``-``112``, ``RIS``) fall back to the updated
        host values.

        Parameters
        ----------
        scheme : ColorScheme | None
            Updated host color scheme (``DARK`` or ``LIGHT``).
        fg_rgb : tuple[int, int, int] | None
            Updated 8-bit host default foreground ``(r, g, b)``.
        bg_rgb : tuple[int, int, int] | None
            Updated 8-bit host default background ``(r, g, b)``.
        cursor_rgb : tuple[int, int, int] | None
            Updated 8-bit host cursor ``(r, g, b)``.
        palette : collections.abc.Mapping[int, tuple[int, int, int]] | None
            Replacement host 256-color palette overrides keyed by ``0..255``.

        Raises
        ------
        TypeError
            If *scheme* is a ``bool`` rather than a :class:`~libvt.config.ColorScheme`.
        ValueError
            If any RGB channel or palette index falls outside ``0..255``.

        References
        ----------
        - `Contour VT Extensions — Color-Palette Update Notifications (?2031)
          <https://contour-terminal.org/vt-extensions/color-palette-update-notifications/>`__
        - `ghostty-org/ghostty src/terminal/c/color_scheme.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/c/color_scheme.zig#L26-L40>`__
        - `tmux/tmux input.c — ?2031 MODE_THEME_UPDATES (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L1984-L1988>`__

        Examples
        --------
        >>> from libvt.config import ColorScheme
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=10)
        >>> term.feed(b"\x1b[?2031h")
        >>> term.set_theme(scheme=ColorScheme.LIGHT, bg_rgb=(250, 250, 250))
        >>> term.drain_replies()
        b'\x1b[?997;2n'
        """
        if isinstance(scheme, bool):
            msg = f"scheme must be ColorScheme, got {scheme!r}"
            raise TypeError(msg)
        new_scheme = self._host_scheme if scheme is None else ColorScheme(scheme)
        new_fg = (
            self._host_fg_rgb
            if fg_rgb is None
            else _validate_rgb_triplet(fg_rgb, "fg_rgb")
        )
        new_bg = (
            self._host_bg_rgb
            if bg_rgb is None
            else _validate_rgb_triplet(bg_rgb, "bg_rgb")
        )
        new_cur = (
            self._host_cursor_rgb
            if cursor_rgb is None
            else _validate_rgb_triplet(cursor_rgb, "cursor_rgb")
        )
        new_pal: dict[int, tuple[int, int, int]]
        if palette is None:
            new_pal = self._host_palette
        else:
            new_pal = {}
            for k, v in palette.items():
                if isinstance(k, bool) or not isinstance(k, int) or not (0 <= k <= 255):
                    msg = f"palette index must be an int in 0..255, got {k!r}"
                    raise ValueError(msg)
                rgb = _validate_rgb_triplet(v, f"palette[{k}]")
                if rgb != _resolve_color_rgb(IndexedColor(k), (0, 0, 0)):
                    new_pal[k] = rgb

        if (
            new_scheme == self._host_scheme
            and new_fg == self._host_fg_rgb
            and new_bg == self._host_bg_rgb
            and new_cur == self._host_cursor_rgb
            and new_pal == self._host_palette
        ):
            return

        self._before_mutate()
        self._host_scheme = new_scheme
        self._host_fg_rgb = new_fg
        self._host_bg_rgb = new_bg
        self._host_cursor_rgb = new_cur
        if palette is not None:
            self._host_palette = new_pal
        self._bump_appearance()
        self._generation += 1
        if self._modes.is_set(Mode.COLOR_SCHEME_UPDATES):
            before_len = len(self._replies)
            self._emit_reply(f"\x1b[?997;{int(self._host_scheme)}n".encode("ascii"))
            if len(self._replies) > before_len and self._on_reply_queued is not None:
                self._on_reply_queued()

    @property
    def kitty_keyboard_flags(self) -> KittyKeyboardFlags:
        """Return active screen's :class:`~libvt.input.KittyKeyboardFlags`."""
        return self._screens.active.keyboard_stack.flags

    @property
    def modify_other_keys(self) -> int:
        """Return active screen's ``XTMODKEYS`` ``modifyOtherKeys`` level."""
        return self._screens.active.modify_other_keys

    @property
    def synchronized(self) -> bool:
        """Return ``True`` while DEC mode ``?2026`` synchronized output is active."""
        return self._modes.is_set(Mode.SYNCHRONIZED_OUTPUT)

    @property
    def sync_generation(self) -> int:
        """Return monotonic ``?2026`` synchronized-update batch counter."""
        return self._sync_generation

    @property
    def committed_generation(self) -> int:
        """Return monotonic counter incremented whenever :attr:`committed` advances."""
        return self._committed_generation

    @property
    def prompt_zones(self) -> tuple[PromptZone, ...]:
        """Return recorded primary-screen ``OSC 133`` semantic prompt zones."""
        return tuple(self._prompt_zones)

    @property
    def program_status(self) -> ProgramStatus | None:
        """Return highest-urgency active ``OSC 7501`` / ``OSC 9;4`` status."""
        return self._status_store.most_urgent

    @property
    def program_statuses(self) -> dict[str, ProgramStatus]:
        """Return all active ``OSC 7501`` task records keyed by ``id``."""
        return self._status_store.records

    @property
    def images(self) -> dict[int, ImageMeta]:
        """Return active screen's stored :class:`~libvt.graphics.ImageMeta` map."""
        return self._screens.active.images

    @property
    def placements(self) -> tuple[ImagePlacement, ...]:
        """Return active screen's :class:`~libvt.graphics.ImagePlacement` records."""
        return self._screens.active.placements

    def _tabstops_from_list(self, scr: Screen, stops: tuple[int, ...]) -> None:
        scr._tabstops = {c for c in stops if 0 <= c < scr.cols}
        scr._tabstops_sorted = sorted(scr._tabstops)

    @property
    def lines(self) -> tuple[str, ...]:
        """Return right-trimmed visible lines of the active screen."""
        return self._screens.active.lines

    @property
    def display_lines(self) -> tuple[str, ...]:
        """Return space-padded visible lines of width ``cols`` on the active screen."""
        return self._screens.active.display_lines

    @property
    def text(self) -> str:
        """Return visible active-screen text with trailing blank rows omitted."""
        return self._screens.active.text

    @property
    def unwrapped_text(self) -> str:
        r"""Return visible active-screen text with soft-wrapped rows joined.

        Examples
        --------
        >>> term = Terminal(rows=3, cols=8)
        >>> term.feed(b"hello world\r\nok")
        >>> term.unwrapped_text
        'hello world\nok'
        """
        return self._screens.active.unwrapped_text

    @property
    def committed(self) -> Snapshot:
        r"""Return tear-free committed :class:`Snapshot` respecting ``?2026`` hold.

        While DEC mode ``?2026`` synchronized output is active
        (``CSI ? 2026 h`` … ``CSI ? 2026 l``), ``committed`` retains the frame
        captured when ``?2026`` opened so observers and renderers never see
        half-erased screens. Outside ``?2026`` blocks, ``committed`` returns
        the same immutable :class:`Snapshot` as :meth:`snapshot`.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> from libvt.testing import format_screen_box
        >>> term = Terminal(rows=2, cols=14)
        >>> term.feed(b"frame 1\r\nready")
        >>> term.feed(b"\x1b[?2026h\x1b[2J\x1b[Hredrawing...")
        >>> print(format_screen_box(term.committed))
        ┌──────────────┐
        │frame 1       │
        │ready         │
        └──────────────┘
        >>> term.feed(b"\r\x1b[2Kframe 2\r\ndone\x1b[?2026l")
        >>> print(format_screen_box(term.committed))
        ┌──────────────┐
        │frame 2       │
        │done          │
        └──────────────┘
        """
        if self._sync_hold_pending:
            self._ensure_sync_snapshot()
        if self._held_snapshot is not None:
            return self._held_snapshot
        return self.snapshot()

    def _invalidate_cache(self) -> None:
        if self._cached_snapshot is not None:
            self._cached_snapshot = None
            self._generation += 1

    def _build_snapshot(
        self,
        *,
        exclude_modes: frozenset[Mode] = frozenset(),
    ) -> Snapshot:
        scr = self._screens.active
        modes = self._modes.enabled_modes()
        if exclude_modes:
            modes = modes - exclude_modes
        active_alt = self._screens.active_is_alt
        return _make_snapshot(
            rows=tuple(r.clone() for r in scr._rows),
            history=self._screens.primary._history.freeze(),
            cols=scr.cols,
            cursor=scr.cursor,
            scroll_region=scr.scroll_region,
            title=self._title,
            cwd=self._cwd,
            cwd_uri=self._cwd_uri,
            modes=modes,
            active_is_alt=active_alt,
            prompt_zones=() if active_alt else tuple(self._prompt_zones),
            program_status=self._status_store.most_urgent,
            program_statuses=self._status_store.records,
            generation=self._generation,
            appearance=self._current_appearance(
                reverse_video=(Mode.DECSCNM in modes),
            ),
            images=scr.images,
            placements=scr.placements,
            scrolled_total=scr._scrolled_total,
            evicted_total=scr._evicted_total,
            profile=self._profile,
            pen=_VtPen(self._style, self._hyperlink, self._protected),
        )

    def _live_sync_token(
        self,
        *,
        view: SyncView,
        exclude_modes: frozenset[Mode] = frozenset(),
    ) -> SyncToken:
        scr = self._screens.active
        prim = self._screens.primary
        modes = self._modes.enabled_modes()
        if exclude_modes:
            modes = modes - exclude_modes
        gfx_rev = scr._gfx.revision if scr._gfx is not None else 0
        return _make_sync_token(
            _SyncState(
                terminal_id=self._terminal_id,
                view=view,
                epoch=self._epoch + prim._history_sever_seq,
                revision=self._screens._row_gen,
                scrolled_total=prim._scrolled_total,
                evicted_total=prim._evicted_total,
                history_clear_at=prim._history_clear_at,
                history_clear_seq=prim._history_clear_seq,
                cursor=scr.cursor,
                modes=modes,
                title=self._title,
                cwd=self._cwd,
                cwd_uri=self._cwd_uri,
                aux_revision=self._aux_revision,
                graphics_revision=gfx_rev,
                appearance_revision=self._appearance_revision,
            )
        )

    def _ensure_sync_snapshot(self) -> None:
        if self._sync_hold_pending and self._held_snapshot is None:
            self._held_snapshot = self._build_snapshot(
                exclude_modes=TRANSIENT_SNAPSHOT_MODES,
            )
            self._held_sync_token = self._live_sync_token(
                view="committed",
                exclude_modes=TRANSIENT_SNAPSHOT_MODES,
            )
            self._sync_hold_pending = False

    def sync_token(self, *, view: SyncView = "committed") -> SyncToken:
        r"""Return an immutable watermark token for :meth:`changes_since`.

        Parameters
        ----------
        view : SyncView
            ``"committed"`` (default, respecting ``?2026`` frame holds) or
            ``"working"`` (live in-progress buffer).

        Returns
        -------
        SyncToken
            Opaque watermark capturing current state without mutating the
            terminal.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=10)
        >>> tok = term.sync_token()
        >>> term.changes_since(tok).has_changes
        False
        """
        if view == "committed":
            if self._sync_hold_pending:
                self._ensure_sync_snapshot()
            if self._held_sync_token is not None:
                return self._held_sync_token
        return self._live_sync_token(view=view)

    def changes_since(
        self,
        token: SyncToken | None = None,
        *,
        view: SyncView = "committed",
    ) -> ScreenDelta:
        r"""Compute incremental changes relative to *token* without mutating state.

        Parameters
        ----------
        token : SyncToken | None
            Previous watermark from :meth:`sync_token` or
            :attr:`ScreenDelta.token`; ``None`` requests an initial full sync.
        view : SyncView
            ``"committed"`` (default) or ``"working"``.

        Returns
        -------
        ScreenDelta
            Incremental row/scrollback delta or full resynchronization record.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=12)
        >>> term.feed(b"row 0\r\nrow 1")
        >>> tok = term.sync_token()
        >>> term.feed(b"\x1b[2;1Hupdated")
        >>> delta = term.changes_since(tok)
        >>> delta.dirty_rows, delta.snapshot.lines
        ((1,), ('row 0', 'updated'))
        """
        cur_snap = self.committed if view == "committed" else self.snapshot()
        cur_tok = self.sync_token(view=view)

        def _full(reason: ResyncReason) -> ScreenDelta:
            return ScreenDelta(
                token=cur_tok,
                from_token=token,
                resync_reason=reason,
                viewport_scroll_up=0,
                dirty_rows=tuple(range(cur_snap.rows)),
                new_history=cur_snap.history,
                history_evicted=0,
                history_cleared=False,
                cursor_changed=True,
                modes_changed=True,
                metadata_changed=True,
                graphics_changed=bool(cur_snap.placements),
                appearance_changed=True,
                snapshot=cur_snap,
            )

        if token is None:
            return _full(ResyncReason.INITIAL)
        if not isinstance(token, SyncToken):
            msg = f"token must be SyncToken or None, got {type(token).__name__}"
            raise TypeError(msg)
        cur_st = cur_tok._state
        tok_st = token._state
        if tok_st.terminal_id != self._terminal_id or tok_st.view != view:
            return _full(ResyncReason.TERMINAL_MISMATCH)
        if tok_st.epoch != cur_st.epoch:
            return _full(ResyncReason.EPOCH_CHANGED)

        if tok_st == cur_st:
            return ScreenDelta(
                token=cur_tok,
                from_token=token,
                resync_reason=ResyncReason.NONE,
                viewport_scroll_up=0,
                dirty_rows=(),
                new_history=(),
                history_evicted=0,
                history_cleared=False,
                cursor_changed=False,
                modes_changed=False,
                metadata_changed=False,
                graphics_changed=False,
                snapshot=cur_snap,
            )

        hist_cleared = cur_st.history_clear_seq != tok_st.history_clear_seq
        hist_len = len(cur_snap._history)
        zero_hist_cap = self._screens.primary._history.maxlen == 0 and hist_len == 0
        new_hist: collections.abc.Sequence[RowView]
        if hist_cleared:
            if zero_hist_cap:
                new_hist = ()
                evicted_cnt = 0
            else:
                post_clear = max(0, cur_st.scrolled_total - cur_st.history_clear_at)
                if post_clear > hist_len:
                    return _full(ResyncReason.HISTORY_EVICTED)
                new_hist = (
                    cur_snap.history[hist_len - post_clear :] if post_clear > 0 else ()
                )
                evicted_cnt = 0
        else:
            added = max(0, cur_st.scrolled_total - tok_st.scrolled_total)
            if zero_hist_cap:
                new_hist = ()
                evicted_cnt = 0
            else:
                if added > hist_len:
                    return _full(ResyncReason.HISTORY_EVICTED)
                new_hist = cur_snap.history[hist_len - added :] if added > 0 else ()
                evicted_cnt = max(0, cur_st.evicted_total - tok_st.evicted_total)

        v_scroll = (
            0
            if cur_snap.active_is_alt
            else max(0, cur_st.scrolled_total - tok_st.scrolled_total)
        )
        dirty = tuple(
            idx
            for idx, r in enumerate(cur_snap._rows)
            if r.content_gen > tok_st.revision
        )
        return ScreenDelta(
            token=cur_tok,
            from_token=token,
            resync_reason=ResyncReason.NONE,
            viewport_scroll_up=v_scroll,
            dirty_rows=dirty,
            new_history=new_hist,
            history_evicted=evicted_cnt,
            history_cleared=hist_cleared,
            cursor_changed=cur_st.cursor != tok_st.cursor,
            modes_changed=cur_st.modes != tok_st.modes,
            metadata_changed=(
                cur_st.title != tok_st.title
                or cur_st.cwd != tok_st.cwd
                or cur_st.cwd_uri != tok_st.cwd_uri
                or cur_st.aux_revision != tok_st.aux_revision
            ),
            graphics_changed=cur_st.graphics_revision != tok_st.graphics_revision,
            appearance_changed=(
                cur_st.appearance_revision != tok_st.appearance_revision
            ),
            snapshot=cur_snap,
        )

    def snapshot(self) -> Snapshot:
        r"""Capture an immutable :class:`Snapshot` of the live working buffer.

        Freezes active viewport rows, RLE scrollback history, cursor state,
        enabled ANSI/DEC modes, ``OSC 133`` prompt zones, ``OSC 7501`` program
        status, and graphics placements. Repeated calls without intervening
        mutations return the cached ``Snapshot`` in ``O(1)``.

        Unlike :attr:`committed`, ``snapshot()`` reads the live buffer even
        while DEC mode ``?2026`` synchronized output is open; prefer
        :attr:`committed` when observing completed frames.

        Returns
        -------
        Snapshot
            Immutable snapshot unaffected by subsequent
            :meth:`~libvt.terminal.Terminal.feed` calls.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> from libvt.testing import format_screen_box, serialize_vt_snapshot
        >>> term = Terminal(rows=2, cols=14)
        >>> term.feed(b"\x1b[1;36mINFO\x1b[0m listening\r\nport=8000")
        >>> snap = term.snapshot()
        >>> term.feed(b"\x1b[2J\x1b[Hshutdown")
        >>> print(serialize_vt_snapshot(snap))
        size=14x2 cursor=(1,9,vis=True) alt=False modes=[]
        ┌──────────────┐
        │INFO listening│
        │port=8000     │
        └──────────────┘
        styles:
          r0[0..4]: bold fg=cyan
        >>> print(format_screen_box(term.snapshot()))
        ┌──────────────┐
        │shutdown      │
        │              │
        └──────────────┘
        """
        cur_row_gen = self._screens._row_gen
        if (
            self._cached_snapshot is not None
            and self._cached_snapshot.generation == self._generation
            and self._cached_row_gen == cur_row_gen
        ):
            return self._cached_snapshot
        snap = self._build_snapshot()
        self._cached_snapshot = snap
        self._cached_row_gen = cur_row_gen
        return snap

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
        """Index a row, single ``(row, col)`` cell, or 2D region view."""
        return self._screens.active[key]

    def _emit_event(self, event: Event) -> None:
        if isinstance(event, ProgramStatusChanged):
            self._step_event |= StopOn.PROGRAM_STATUS
        if self._record_events:
            max_ev = self._limits.max_events
            max_bytes = self._limits.max_event_bytes
            cost = _event_byte_cost(event)
            if max_ev > 0 and max_bytes > 0 and cost <= max_bytes:
                while self._events and (
                    len(self._events) >= max_ev or self._event_bytes + cost > max_bytes
                ):
                    dropped = self._events.popleft()
                    self._event_bytes -= _event_byte_cost(dropped)
                self._events.append(event)
                self._event_bytes += cost
        if self._on_event is not None:
            self._on_event(event)

    def _unhandled(self, kind: str, summary: str) -> None:
        if self._policy.strict:
            msg = f"unhandled {kind} sequence: {summary}"
            raise ProtocolError(msg)
        if self._record_events or self._on_event is not None:
            self._emit_event(UnhandledSequence(kind=kind, summary=summary))

    def drain_events(self) -> tuple[Event, ...]:
        r"""Return and clear buffered ``Event`` records from :mod:`libvt.events`.

        Buffers events only when the terminal was constructed with
        ``record_events=True``.

        Returns
        -------
        tuple[Event, ...]
            Buffered events in emission order.

        Examples
        --------
        >>> term = Terminal(rows=2, cols=10, record_events=True)
        >>> term.feed(b"\x1b]2;editor\x07\x07")
        >>> [type(ev).__name__ for ev in term.drain_events()]
        ['TitleChanged', 'Bell']
        >>> term.drain_events()
        ()
        """
        if not self._events:
            return ()
        out = tuple(self._events)
        self._events.clear()
        self._event_bytes = 0
        return out

    def drain_replies(self) -> bytes:
        r"""Return and clear buffered terminal reply bytes.

        Automatic query responses (such as ``DSR`` cursor position reports)
        populate this buffer only when ``Policy(emit_replies=True)`` is set;
        explicit :meth:`enqueue_reply` payloads buffer unconditionally when
        ``on_pty_write`` is unset.

        Returns
        -------
        bytes
            Concatenated outbound PTY response bytes.

        Examples
        --------
        >>> from libvt.config import Policy
        >>> term = Terminal(rows=2, cols=10, policy=Policy(emit_replies=True))
        >>> term.feed(b"abc\x1b[6n")
        >>> term.drain_replies()
        b'\x1b[1;4R'
        >>> term.drain_replies()
        b''
        """
        if not self._replies:
            return b""
        out = bytes(self._replies)
        self._replies.clear()
        return out

    def enqueue_reply(self, data: collections.abc.Buffer, /) -> None:
        r"""Queue explicit host reply *data* onto :meth:`drain_replies`.

        When ``on_pty_write`` was passed at construction, *data* forwards
        synchronously to ``on_pty_write(bytes(data))`` instead of buffering.
        Otherwise *data* appends to :meth:`drain_replies` (waking an attached
        :mod:`libvt.aio` session writer if present), or is dropped in full if
        buffering it would exceed :attr:`~libvt.config.Limits.max_reply_bytes`.
        Works regardless of :attr:`~libvt.config.Policy.emit_replies`.

        Parameters
        ----------
        data : collections.abc.Buffer
            Wire-formatted response bytes supplied by the host driver (such as
            an ``OSC 52`` clipboard payload answering
            :class:`~libvt.events.ClipboardReadRequested`).

        References
        ----------
        - `xterm Control Sequences — Manipulate Selection Data (OSC 52)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
        - `tmux/tmux input.c — input_osc_52_reply (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L3341-L3412>`__

        Examples
        --------
        >>> from libvt.config import Policy
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(policy=Policy(emit_replies=False))
        >>> term.enqueue_reply(b"\x1b]52;c;aGVsbG8=\x1b\\")
        >>> term.drain_replies()
        b'\x1b]52;c;aGVsbG8=\x1b\\'
        """
        payload = bytes(data)
        if not payload:
            return
        if self._on_pty_write is not None:
            self._on_pty_write(payload)
            return
        if len(self._replies) + len(payload) <= self._limits.max_reply_bytes:
            self._replies.extend(payload)
            if self._on_reply_queued is not None:
                self._on_reply_queued()

    def encode(self, event: InputEvent, /) -> bytes:
        r"""Encode *event* into outbound PTY bytes using active terminal modes.

        Examples
        --------
        >>> from libvt.input import KeyEvent
        >>> term = Terminal(rows=2, cols=10)
        >>> term.feed(b"\x1b[?1h")
        >>> term.encode(KeyEvent("up"))
        b'\x1bOA'
        """
        return encode_input(
            event,
            modes=self._modes,
            kitty_flags=self.kitty_keyboard_flags,
            modify_other_keys=self.modify_other_keys,
            active_is_alt=self._screens.active_is_alt,
            cell_width_px=self._profile.screen.cell_width_px,
            cell_height_px=self._profile.screen.cell_height_px,
        )

    def expire_synchronized_output(
        self,
        sync_generation: int | None = None,
    ) -> bool:
        r"""Release a stalled ``?2026`` hold when *sync_generation* matches.

        Returns ``True`` if an active ``?2026`` batch was expired, or ``False``
        when ``?2026`` was already inactive or belonged to a newer batch.

        Examples
        --------
        >>> term = Terminal(rows=1, cols=12)
        >>> term.feed(b"old\x1b[?2026h\rnew")
        >>> term.committed.lines
        ('old',)
        >>> term.expire_synchronized_output(), term.committed.lines
        (True, ('new',))
        """
        if not self.synchronized:
            return False
        if sync_generation is not None and sync_generation != self._sync_generation:
            return False
        self._modes._enabled.discard(Mode.SYNCHRONIZED_OUTPUT)
        self._sync_hold_pending = False
        self._held_snapshot = None
        self._held_sync_token = None
        self._cached_snapshot = None
        self._generation += 1
        self._committed_generation += 1
        self._emit_event(
            RenderHoldChanged(
                active=False,
                sync_generation=self._sync_generation,
                expired=True,
            ),
        )
        return True

    def notify_process_exit(self) -> None:
        """Prune transient ``working`` / ``blocked`` ``OSC 7501`` status records."""
        self._before_mutate()
        if self._status_store.on_process_exit():
            self._aux_revision += 1
            self._generation += 1
            self._emit_event(
                ProgramStatusChanged(status=self._status_store.most_urgent),
            )

    def _emit_reply(self, payload: bytes) -> None:
        r"""Append automatic terminal reply *payload* when ``Policy.emit_replies``.

        Examples
        --------
        >>> from libvt.config import Policy
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(policy=Policy(emit_replies=False))
        >>> term.feed(b"\x1b[5n")
        >>> term.drain_replies()
        b''
        """
        if not self._policy.emit_replies or not payload:
            return
        if self._on_pty_write is not None:
            self._on_pty_write(payload)
            return
        if len(self._replies) + len(payload) <= self._limits.max_reply_bytes:
            self._replies.extend(payload)

    def _interrupt_rep(self) -> None:
        if not self._profile.screen.rep_uses_last_graphic:
            self._last_printed = ""

    def _clear_cluster_anchor(self) -> None:
        self._last_printed_pos = None
        self._cluster_state = CLUSTER_NONE
        self._cluster_len = 0
        self._pending_prepend = ""

    def _sync_pen_cache(self) -> None:
        self._pen_word = pack_pen_base(self._style)
        self._cell_ext = make_cell_ext(
            self._style,
            self._hyperlink,
            protected=self._protected,
        )

    def _bce_pair(self) -> tuple[int, _CellExt | None]:
        if self._style.bg is None:
            return 0, None
        return pack_pen_base(Style(bg=self._style.bg)), None

    def _notify_erase(self, rect: Rect, cause: EraseCause) -> None:
        if (
            (self._record_events or self._on_event is not None)
            and rect.rows > 0
            and rect.cols > 0
        ):
            self._emit_event(
                ScreenErased(
                    rect=rect,
                    cause=cause,
                    active_is_alt=self._screens.active_is_alt,
                ),
            )

    def resize(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool | None = None,
    ) -> None:
        r"""Resize terminal screens to ``(rows, cols)``.

        A resize to the active screen's current dimensions preserves the
        grapheme in progress.

        Examples
        --------
        >>> from libvt.testing import format_screen_box
        >>> term = Terminal(rows=2, cols=6)
        >>> term.feed(b"hello world")
        >>> term.resize(rows=2, cols=12)
        >>> print(format_screen_box(term.committed))
        ┌────────────┐
        │hello world │
        │            │
        └────────────┘
        """
        if isinstance(rows, bool) or isinstance(cols, bool) or rows < 1 or cols < 1:
            msg = f"rows and cols must be >= 1, got ({rows!r}, {cols!r})"
            raise ValueError(msg)
        eff_reflow = self._profile.screen.reflow_on_resize if reflow is None else reflow
        self._before_mutate()
        old_zones = tuple(self._prompt_zones)
        zone_pins = tuple((z.abs_row, z.col) for z in old_zones)
        remapped_pins = self._screens._resize_with_pins(
            rows=rows,
            cols=cols,
            reflow=eff_reflow,
            primary_pins=zone_pins,
        )
        if old_zones and len(remapped_pins) == len(old_zones):
            prim = self._screens.primary
            min_z_abs = prim._evicted_total
            max_z_abs = prim._scrolled_total + rows
            changed_z = False
            updated_z: list[PromptZone] = []
            for z, (new_abs, new_col) in zip(old_zones, remapped_pins, strict=True):
                if new_abs < min_z_abs or new_abs >= max_z_abs:
                    changed_z = True
                    continue
                if new_abs != z.abs_row or new_col != z.col:
                    updated_z.append(
                        PromptZone(
                            kind=z.kind,
                            abs_row=new_abs,
                            col=new_col,
                            exit_code=z.exit_code,
                        )
                    )
                    changed_z = True
                else:
                    updated_z.append(z)
            if changed_z:
                self._prompt_zones.clear()
                self._last_prompt_osc_code = 0
                self._last_prompt_zone = None
                self._prompt_zones.extend(updated_z)
                self._aux_revision += 1
        if not self._modes.is_set(Mode.DECAWM):
            self._screens.primary._pending_wrap = False
            self._screens.alternate._pending_wrap = False
        if self._screens.active_is_alt:
            prim = self._screens.primary
            self._saved_primary = _SavedCursor(
                row=prim._cur_row,
                col=prim._cur_col,
                pending_wrap=prim._pending_wrap,
                style=self._saved_primary.style,
                decom=self._saved_primary.decom,
                g_sets=self._saved_primary.g_sets,
                gl=self._saved_primary.gl,
                single_shift=self._saved_primary.single_shift,
                protected=self._saved_primary.protected,
            )
        self._generation += 1
        self._epoch += 1
        if self._modes.is_set(Mode.IN_BAND_RESIZE):
            px_h = rows * max(0, self._profile.screen.cell_height_px)
            px_w = cols * max(0, self._profile.screen.cell_width_px)
            self._emit_reply(f"\x1b[48;{rows};{cols};{px_h};{px_w}t".encode("ascii"))
            self._emit_event(InBandResize(rows=rows, cols=cols))

    def reset(self, *, soft: bool = False) -> None:
        """Reset terminal state (``DECSTR`` when *soft* is ``True``, else ``RIS``)."""
        self._before_mutate()
        self._style = DEFAULT_STYLE
        self._protected = False
        self._hyperlink = None
        self._sync_pen_cache()
        if not soft or not self._profile.screen.rep_uses_last_graphic:
            self._last_printed = ""
        self._clear_cluster_anchor()
        def_g: tuple[Charset, Charset, Charset, Charset] = (
            "B",
            self._profile.screen.default_g1_charset,
            "B",
            "B",
        )
        self._g_sets = list(def_g)
        self._gl = 0
        self._single_shift = None
        was_sync = self.synchronized
        if soft:
            self._saved_docs_charset = None
            for mode_off in (
                Mode.IRM,
                Mode.DECOM,
                Mode.REVERSE_WRAP,
                Mode.DECCKM,
                Mode.APPLICATION_KEYPAD,
                Mode.DECLRMM,
            ):
                self._modes.set_mode(mode_off, enabled=False)
            for mode_on in (
                Mode.DECAWM,
                Mode.AUTO_REPEAT,
                Mode.DECTCEM,
            ):
                self._modes.set_mode(mode_on, enabled=True)
            scr = self._screens.active
            scr.scroll_region = ScrollRegion(
                top=0,
                bottom=scr.rows - 1,
                left=0,
                right=scr.cols - 1,
            )
            self._screens.primary._cur_visible = True
            self._screens.alternate._cur_visible = True
            scr._cur_shape = CursorShape.BLOCK
            scr._cur_blinking = True
            scr._pending_wrap = False
            scr._modify_other_keys = 0
            if self._guest_palette:
                self._guest_palette.clear()
                self._bump_appearance()
            if self._profile.screen.separate_alt_save_cursor:
                self._saved_decsc = _SavedCursor(g_sets=def_g)
            elif self._screens.active_is_alt:
                self._saved_alt = _SavedCursor(g_sets=def_g)
            else:
                self._saved_primary = _SavedCursor(g_sets=def_g)
        else:
            was_deccolm = self._modes.is_set(Mode.DECCOLM)
            keep_alt = (
                self._screens.active_is_alt
                and self._profile.screen.ris_alt_screen
                == RisAltScreenBehavior.KEEP_ACTIVE_SCREEN
            )
            prev_alt_mode = next(
                iter(self._modes.enabled_modes() & ALT_SCREEN_MODES),
                Mode.ALT_SCREEN,
            )
            self._modes = ModeState(
                reset_any_mouse_encoding=self._profile.input.reset_any_mouse_encoding,
                on_mutate=self._before_mutate,
                on_set_mode=self._intercept_mode_set,
            )
            if self._newline_mode:
                self._modes._enabled.add(Mode.LNM)
            self._sync_hold_pending = False
            self._held_snapshot = None
            self._held_sync_token = None
            self._epoch += 1
            self._parser.reset()
            self._docs_utf8_active = self._encoding == "utf-8"
            self._saved_docs_charset = None
            self._passthrough_parser = None
            if keep_alt:
                self._screens.alternate.reset()
                self._saved_alt = _SavedCursor(g_sets=def_g)
                self._saved_decsc = _SavedCursor(g_sets=def_g)
                self._modes.sync_alt_screen(
                    active_is_alt=True,
                    entered_via=prev_alt_mode,
                )
            else:
                self._screens.active_is_alt = False
                self._screens.primary.reset()
                self._screens.alternate.reset()
                self._saved_primary = _SavedCursor(g_sets=def_g)
                self._saved_alt = _SavedCursor(g_sets=def_g)
                self._saved_decsc = _SavedCursor(g_sets=def_g)
                self._has_alt_saved = False
                self._prompt_zones.clear()
                self._last_prompt_osc_code = 0
                self._last_prompt_zone = None
            if (
                was_deccolm
                and self._profile.screen.deccolm
                in (DeccolmBehavior.GATED_BY_MODE_40, DeccolmBehavior.ALWAYS)
                and self.cols != 80
            ):
                self._screens._resize_with_pins(
                    rows=self.rows,
                    cols=80,
                    reflow=False,
                )
            self._title = ""
            self._icon_title = ""
            self._window_name = ""
            self._guest_fg_rgb = None
            self._guest_bg_rgb = None
            self._guest_cursor_rgb = None
            self._guest_palette.clear()
            self._saved_private_modes.clear()
            self._sixel_color_registers = min(
                self._profile.queries.sixel_color_registers,
                self._profile.queries.max_sixel_color_registers,
            )
            self._sixel_geometry_px = None
            self._bump_appearance()
            self._title_stack.clear()
            self._icon_title_stack.clear()
            self._cwd = ""
            self._cwd_uri = ""
            if self.program_status is not None:
                self._step_event |= StopOn.PROGRAM_STATUS
            self._status_store.reset()
            self._pending_osc99.clear()
            self._aux_revision += 1
            self._notify_erase(
                Rect(0, 0, self.rows, self.cols),
                EraseCause.RESET,
            )
        self._cached_snapshot = None
        self._generation += 1
        if (not soft and was_sync) or not self.synchronized:
            self._committed_generation += 1
        if not soft and was_sync:
            self._emit_event(
                RenderHoldChanged(
                    active=False,
                    sync_generation=self._sync_generation,
                ),
            )

    def _on_screen_mutate(
        self, structural: bool, *, screen: Screen | None = None
    ) -> None:
        self._before_mutate()
        if screen is None or screen is self._screens.active:
            self._interrupt_rep()
            self._clear_cluster_anchor()
        if structural:
            self._epoch += 1

    def _set_synchronized_output(self, enabled: bool) -> None:
        was_set = self._modes.is_set(Mode.SYNCHRONIZED_OUTPUT)
        if enabled == was_set:
            return
        self._invalidate_cache()
        if enabled:
            self._modes._enabled.add(Mode.SYNCHRONIZED_OUTPUT)
            self._sync_generation += 1
            self._sync_hold_pending = True
            self._held_snapshot = None
            self._held_sync_token = None
            self._step_event |= StopOn.SYNC_START
        else:
            self._modes._enabled.discard(Mode.SYNCHRONIZED_OUTPUT)
            self._sync_hold_pending = False
            self._held_snapshot = None
            self._held_sync_token = None
            self._committed_generation += 1
            self._step_event |= StopOn.SYNC_END
        self._emit_event(
            RenderHoldChanged(
                active=enabled,
                sync_generation=self._sync_generation,
            ),
        )

    def _intercept_mode_set(self, mode: Mode, enabled: bool) -> bool:
        if mode == Mode.SYNCHRONIZED_OUTPUT:
            self._set_synchronized_output(enabled)
            return True
        if mode == Mode.DECSCNM:
            if self._modes.is_set(Mode.DECSCNM) != enabled:
                self._before_mutate()
                if enabled:
                    self._modes._enabled.add(Mode.DECSCNM)
                else:
                    self._modes._enabled.discard(Mode.DECSCNM)
                self._bump_appearance()
            return True
        if (
            mode == Mode.DECLRMM
            and not self._profile.screen.declrmm_enabled
            and enabled
        ):
            return True
        if mode == Mode.DECSC_1048 and self._profile.screen.separate_alt_save_cursor:
            return True
        if (
            mode in (Mode.DECCOLM, Mode.ALLOW_80_132, Mode.DECNCSM)
            and enabled
            and not self._is_private_mode_supported(mode)
        ):
            return True
        if mode == Mode.MOUSE_SGR_PIXELS and (
            self._profile.screen.cell_width_px <= 0
            or self._profile.screen.cell_height_px <= 0
        ):
            return True
        if mode == Mode.DECTCEM:
            self._screens.primary._cur_visible = enabled
            self._screens.alternate._cur_visible = enabled
        return False

    def _before_mutate(self) -> None:
        if self._sync_hold_pending:
            self._ensure_sync_snapshot()
        elif not self.synchronized:
            self._committed_generation += 1
        self._invalidate_cache()

    def feed_str(self, text: str, /) -> None:
        """Encode *text* as UTF-8 and feed into the terminal.

        Raises
        ------
        ValueError
            When the parser wire encoding is ``"latin-1"`` (either on entry or
            after an in-stream ``ESC % @`` switch with trailing characters).
        """
        if self._parser.encoding != "utf-8":
            msg = (
                "feed_str() requires 'utf-8' parser encoding; "
                "encode bytes explicitly and call feed() in 'latin-1' mode"
            )
            raise ValueError(msg)
        if not text:
            return
        if self._profile.screen.allow_encoding_switch and "@" in text:
            pos = 0
            n = len(text)
            while pos < n:
                if self._parser.encoding != "utf-8":
                    msg = (
                        "feed_str() cannot feed text after switching parser "
                        "encoding to 'latin-1'; call feed() with encoded bytes"
                    )
                    raise ValueError(msg)
                at_idx = text.find("@", pos)
                if at_idx == -1:
                    self.feed(text[pos:].encode("utf-8"))
                    break
                self.feed(text[pos : at_idx + 1].encode("utf-8"))
                pos = at_idx + 1
            return
        self.feed(text.encode("utf-8"))

    def feed(self, data: collections.abc.Buffer, /) -> None:
        r"""Consume all bytes in *data*, updating terminal state in place.

        Examples
        --------
        >>> from libvt.testing import format_screen_box
        >>> term = Terminal(rows=2, cols=10)
        >>> term.feed(b"line 1\r\nline 2")
        >>> print(format_screen_box(term.committed))
        ┌──────────┐
        │line 1    │
        │line 2    │
        └──────────┘
        """
        mv = _byte_view(data)
        if not mv:
            return
        if self._recorder is not None:
            self._recorder.record(mv)
        self._parser.feed_to(mv, self._sink)
        self._generation += 1

    def feed_until(
        self,
        data: collections.abc.Buffer,
        *,
        offset: int = 0,
        stop: StopOn = StopOn.EOF | StopOn.SYNC_END,
    ) -> StepResult:
        r"""Feed bytes starting at *offset* until a *stop* boundary occurs.

        Examples
        --------
        >>> from libvt.terminal import StopOn, Terminal
        >>> term = Terminal(rows=1, cols=12)
        >>> buf = b"\x1b[?2026hframe 1\x1b[?2026ltrailing"
        >>> step = term.feed_until(buf, stop=StopOn.SYNC_END)
        >>> step.stopped_on == StopOn.SYNC_END, term.committed.lines, buf[step.offset:]
        (True, ('frame 1',), b'trailing')
        """
        mv = _byte_view(data)
        n = len(mv)
        if offset < 0 or offset > n:
            msg = f"offset {offset} out of range for buffer of length {n}"
            raise ValueError(msg)
        idx = offset
        while idx < n:
            self._step_event = StopOn.NONE
            state = self._parser.state

            # Bulk-advance GROUND printable ASCII when StopOn.GROUND is not requested.
            if (
                state == ParserState.GROUND
                and not self._parser.utf8_pending
                and not (stop & StopOn.GROUND)
            ):
                ascii_m = _PRINT_ASCII_RE.match(mv, idx)
                if ascii_m is not None:
                    end = ascii_m.end()
                    span = mv[idx:end]
                    if self._recorder is not None:
                        self._recorder.record(span)
                    self._parser.feed_to(span, self._sink)
                    idx = end
                    self._generation += 1
                    continue

            # Bulk-advance interior payload bytes inside OSC / DCS / APC strings.
            if state in (
                ParserState.OSC_STRING,
                ParserState.DCS_PASSTHROUGH,
                ParserState.SOS_PM_APC_STRING,
            ):
                body_re = (
                    _STR_BODY_LATIN1_RE
                    if self._parser.encoding == "latin-1"
                    else _STR_BODY_UTF8_RE
                )
                body_m = body_re.match(mv, idx)
                if body_m is not None:
                    end = body_m.end()
                    span = mv[idx:end]
                    if self._recorder is not None:
                        self._recorder.record(span)
                    self._parser.feed_to(span, self._sink)
                    idx = end
                    self._generation += 1
                    continue

            one = mv[idx : idx + 1]
            if self._recorder is not None:
                self._recorder.record(one)
            self._parser.feed_to(one, self._sink)
            idx += 1
            self._generation += 1
            matched = self._step_event & stop
            if (
                (stop & StopOn.GROUND)
                and self._parser.state == ParserState.GROUND
                and not self._parser.utf8_pending
            ):
                matched |= StopOn.GROUND
            if matched:
                return StepResult(offset=idx, stopped_on=matched)
        return StepResult(
            offset=n,
            stopped_on=StopOn.EOF,
        )

    # --- Internal sink handlers ---

    def _effective_margins(self, scr: Screen) -> tuple[int, int, int, int]:
        sr = scr.scroll_region
        if self._modes.is_set(Mode.DECLRMM):
            return sr.top, sr.bottom, sr.left, sr.right
        return sr.top, sr.bottom, 0, scr.cols - 1

    def _set_cursor(
        self,
        scr: Screen,
        row: int,
        col: int,
        *,
        pending_wrap: bool = False,
        clear_cluster: bool = True,
    ) -> None:
        self._before_mutate()
        scr._cur_row = max(0, min(scr.rows - 1, row))
        scr._cur_col = max(0, min(scr.cols - 1, col))
        scr._pending_wrap = pending_wrap
        if clear_cluster:
            self._clear_cluster_anchor()

    def _remap_prompt_zones_on_scroll(
        self,
        prev_scrolled: int,
        *,
        top: int,
        bottom: int,
        rows: int,
        hist_delta: int,
    ) -> None:
        if not self._prompt_zones or hist_delta <= 0:
            return
        if top == 0 and bottom >= rows - 1:
            return
        abs_top = prev_scrolled + top
        abs_bot = prev_scrolled + bottom
        changed = False
        updated: list[PromptZone] = []
        for z in self._prompt_zones:
            old_abs = z.abs_row
            if top == 0:
                new_abs = old_abs + hist_delta if old_abs > abs_bot else old_abs
            elif old_abs < prev_scrolled:
                new_abs = old_abs
            elif old_abs < abs_top:
                new_abs = old_abs + hist_delta
            elif old_abs < abs_top + hist_delta:
                new_abs = old_abs - top
            elif old_abs <= abs_bot:
                new_abs = old_abs
            else:
                new_abs = old_abs + hist_delta
            if new_abs != old_abs:
                updated.append(
                    PromptZone(
                        kind=z.kind,
                        abs_row=new_abs,
                        col=z.col,
                        exit_code=z.exit_code,
                    ),
                )
                changed = True
            else:
                updated.append(z)
        if changed:
            self._prompt_zones.clear()
            self._prompt_zones.extend(updated)
            self._last_prompt_osc_code = 0
            self._last_prompt_zone = None
            self._aux_revision += 1

    def _linefeed(self, scr: Screen, *, carriage_return: bool = False) -> None:
        self._before_mutate()
        top, bottom, left, right = self._effective_margins(scr)
        col = left if carriage_return else scr._cur_col
        keep_wrap = (
            (not carriage_return)
            and self._profile.screen.pending_wrap_phantom_col
            and scr._pending_wrap
        )
        if scr._cur_row == bottom and left <= scr._cur_col <= right:
            prev_scrolled = scr._scrolled_total
            bce_word, _ = self._bce_pair()
            save_hist = not self._screens.active_is_alt
            scr.scroll_up(
                1,
                top=top,
                bottom=bottom,
                left=left,
                right=right,
                save_history=save_hist,
                bce_word=bce_word,
            )
            hist_delta = scr._scrolled_total - prev_scrolled
            if hist_delta > 0 and left == 0 and right == scr.cols - 1:
                self._remap_prompt_zones_on_scroll(
                    prev_scrolled,
                    top=top,
                    bottom=bottom,
                    rows=scr.rows,
                    hist_delta=hist_delta,
                )
            self._notify_erase(
                Rect(bottom, left, 1, right - left + 1),
                EraseCause.SCROLL,
            )
            self._set_cursor(scr, bottom, col, pending_wrap=keep_wrap)
        elif scr._cur_row < scr.rows - 1:
            self._set_cursor(scr, scr._cur_row + 1, col, pending_wrap=keep_wrap)
        else:
            self._set_cursor(scr, scr._cur_row, col, pending_wrap=keep_wrap)

    def _advance_rows(
        self,
        scr: Screen,
        steps: int,
        *,
        final_col: int,
    ) -> int:
        self._before_mutate()
        orig_row = scr._cur_row
        orig_col = scr._cur_col
        if steps <= 0:
            self._set_cursor(scr, orig_row, final_col, pending_wrap=False)
            return orig_row
        top, bottom, left, right = self._effective_margins(scr)
        if orig_col < left or orig_col > right or orig_row > bottom:
            new_r = min(scr.rows - 1, orig_row + steps)
            self._set_cursor(scr, new_r, final_col, pending_wrap=False)
            return orig_row
        to_bottom = min(steps, bottom - orig_row)
        scroll_cnt = steps - to_bottom
        if scroll_cnt <= 0:
            self._set_cursor(scr, orig_row + to_bottom, final_col, pending_wrap=False)
            return orig_row
        prev_scrolled = scr._scrolled_total
        bce_word, _ = self._bce_pair()
        save_hist = not self._screens.active_is_alt
        scr.scroll_up(
            scroll_cnt,
            top=top,
            bottom=bottom,
            left=left,
            right=right,
            save_history=save_hist,
            bce_word=bce_word,
        )
        hist_delta = scr._scrolled_total - prev_scrolled
        if hist_delta > 0 and left == 0 and right == scr.cols - 1:
            self._remap_prompt_zones_on_scroll(
                prev_scrolled,
                top=top,
                bottom=bottom,
                rows=scr.rows,
                hist_delta=hist_delta,
            )
        erase_h = min(scroll_cnt, bottom - top + 1)
        self._notify_erase(
            Rect(bottom - erase_h + 1, left, erase_h, right - left + 1),
            EraseCause.SCROLL,
        )
        self._set_cursor(scr, bottom, final_col, pending_wrap=False)
        if orig_row < top:
            return orig_row
        return orig_row - scroll_cnt

    def _translate_charset_char(self, ch: str, cs: Charset) -> str:
        if cs == "0":
            return ch.translate(_DEC_SPECIAL_GRAPHICS)
        if cs == "A":
            return ch.translate(_UK_CHARSET)
        if cs == "U" and self._parser.encoding == "latin-1":
            return ch.translate(_CP437_HIGH_CHARSET)
        return ch

    def _map_charset(self, text: str) -> str:
        if self._single_shift is not None:
            ch0_cs = self._g_sets[self._single_shift]
            self._single_shift = None
            first = self._translate_charset_char(text[0], ch0_cs)
            if len(text) == 1:
                return first
            return first + self._map_charset(text[1:])

        active_cs = self._g_sets[self._gl]
        if active_cs == "B":
            return text
        if active_cs == "0":
            return text.translate(_DEC_SPECIAL_GRAPHICS)
        if active_cs == "A":
            return text.translate(_UK_CHARSET)
        if active_cs == "U" and self._parser.encoding == "latin-1":
            return text.translate(_CP437_HIGH_CHARSET)
        return text

    def _write_slice_run(
        self,
        scr: Screen,
        text: str,
        start: int,
        end: int,
        *,
        autowrap: bool,
        bottom: int,
        left: int,
        right: int,
        mode_2027: bool,
    ) -> None:
        pos = start
        sixel_pol = self._profile.screen.sixel_erase_policy
        gfx = scr._gfx
        has_sixels = gfx is not None and gfx.has_sixels
        while pos < end:
            c_col = scr._cur_col
            max_col = right if c_col <= right else scr.cols - 1
            min_col = left if c_col >= left else 0
            if scr._pending_wrap and autowrap:
                prev_row = scr._cur_row
                can_advance = prev_row < scr.rows - 1 or (
                    prev_row == bottom and left <= c_col <= right
                )
                set_wrap = can_advance and min_col == 0 and c_col == scr.cols - 1
                if set_wrap and prev_row == 0 and bottom == 0:
                    scr._rows[0].wrapped = True
                self._linefeed(scr)
                if set_wrap and not (prev_row == 0 and bottom == 0):
                    wrap_idx = prev_row - 1 if prev_row == bottom else prev_row
                    if 0 <= wrap_idx < scr.rows:
                        scr._rows[wrap_idx].wrapped = True
                self._set_cursor(scr, scr._cur_row, min_col, pending_wrap=False)
                c_col = scr._cur_col
            avail = max_col - c_col + 1
            rem = end - pos
            if not autowrap and rem > avail:
                seg = (
                    text[pos : pos + avail - 1] + text[end - 1]
                    if avail > 1
                    else text[end - 1]
                )
                consumed = rem
            else:
                seg = text[pos : min(end, pos + avail)]
                consumed = len(seg)
            seg_len = len(seg)
            scr.heal_before_edit(scr._cur_row, c_col, c_col + seg_len)
            scr._rows[scr._cur_row].write_ascii_slice(
                c_col,
                seg,
                self._pen_word,
                self._cell_ext,
            )
            if has_sixels and gfx is not None:
                gfx.erase_sixel_rect(
                    row=scr._cur_row,
                    col=c_col,
                    rows=1,
                    cols=seg_len,
                    scrolled_total=scr._scrolled_total,
                    policy=sixel_pol,
                )
            pos += consumed
            end_col = c_col + seg_len - 1
            if c_col + seg_len > max_col:
                self._set_cursor(
                    scr,
                    scr._cur_row,
                    max_col,
                    pending_wrap=autowrap,
                    clear_cluster=False,
                )
            else:
                self._set_cursor(
                    scr,
                    scr._cur_row,
                    c_col + seg_len,
                    pending_wrap=False,
                    clear_cluster=False,
                )
            self._last_printed = seg[-1]
            self._last_printed_pos = (scr._cur_row, end_col)
            self._cluster_state = init_cluster_state(
                ord(seg[-1]),
                mode_2027=mode_2027,
            )
            self._cluster_len = 1

    def _handle_print(self, text: str) -> None:
        self._before_mutate()
        if self._single_shift is not None or self._g_sets[self._gl] != "B":
            text = self._map_charset(text)

        scr = self._screens.active
        autowrap = self._modes.is_set(Mode.DECAWM)
        insert_mode = self._modes.is_set(Mode.IRM)
        _, bottom, left, right = self._effective_margins(scr)

        mode_2027 = self._modes.is_set(Mode.GRAPHEME_CLUSTERING)
        total = len(text)
        if (
            not insert_mode
            and not self._pending_prepend
            and (not mode_2027 or ((self._cluster_state >> 1) & 0x0F) != GCB_PREPEND)
            and text.isascii()
        ):
            self._write_slice_run(
                scr,
                text,
                0,
                total,
                autowrap=autowrap,
                bottom=bottom,
                left=left,
                right=right,
                mode_2027=mode_2027,
            )
            return

        ambig_w = self._profile.unicode.ambiguous_width
        vs15_narrows = self._profile.unicode.vs15_narrows_wide_emoji
        vs16_wide = self._profile.unicode.vs16_always_wide
        max_cluster = self._limits.max_grapheme_codepoints
        sixel_pol = self._profile.screen.sixel_erase_policy

        t_idx = 0
        while t_idx < total:
            if (
                ambig_w == 1
                and not insert_mode
                and not self._pending_prepend
                and (
                    not mode_2027 or ((self._cluster_state >> 1) & 0x0F) != GCB_PREPEND
                )
            ):
                safe_m = SAFE_NARROW_BMP_RE.match(text, t_idx)
                if safe_m is not None and safe_m.end() > t_idx:
                    self._write_slice_run(
                        scr,
                        text,
                        t_idx,
                        safe_m.end(),
                        autowrap=autowrap,
                        bottom=bottom,
                        left=left,
                        right=right,
                        mode_2027=mode_2027,
                    )
                    t_idx = safe_m.end()
                    if t_idx >= total:
                        return

            ch = text[t_idx]
            t_idx += 1
            cp = ord(ch)
            if self._pending_prepend:
                extends, next_state, _ = step_cluster(
                    self._cluster_state,
                    cp,
                    mode_2027=mode_2027,
                    vs15_narrows=vs15_narrows,
                    vs16_always_wide=vs16_wide,
                    ambiguous_width=ambig_w,
                )
                if extends:
                    w_prep = char_width(ch, ambiguous_width=ambig_w)
                    if w_prep == 0:
                        if len(self._pending_prepend) < max_cluster - 1:
                            self._pending_prepend += ch
                        self._cluster_state = next_state
                        continue
                    ch_full = self._pending_prepend + ch
                    self._pending_prepend = ""
                else:
                    self._pending_prepend = ""
                    ch_full = ch
            else:
                ch_full = ch

            if len(ch_full) == 1 and self._last_printed_pos is not None:
                extends, next_state, w_override = step_cluster(
                    self._cluster_state,
                    cp,
                    mode_2027=mode_2027,
                    vs15_narrows=vs15_narrows,
                    vs16_always_wide=vs16_wide,
                    ambiguous_width=ambig_w,
                )
                if extends:
                    self._cluster_state = next_state
                    if self._cluster_len >= max_cluster:
                        continue
                    pr, pc = self._last_printed_pos
                    if 0 <= pr < scr.rows and 0 <= pc < scr.cols:
                        row_obj = scr._rows[pr]
                        cur_role = raw_width_bits(row_obj.attr_at(pc))
                        # Right-margin VS16 / Regional Indicator widening wrap!
                        eff_right = right if pc <= right else scr.cols - 1
                        eff_left = left if pc >= left else 0
                        can_wrap_row = pr < scr.rows - 1 or (
                            pr == bottom and left <= pc <= right
                        )
                        if (
                            w_override == 2
                            and cur_role == int(WidthRole.NARROW)
                            and pc == eff_right
                            and autowrap
                            and can_wrap_row
                            and eff_right - eff_left >= 1
                        ):
                            prev_cluster_len = self._cluster_len
                            combined = row_obj.char_at(pc) + ch
                            base_pen = row_obj.attr_at(pc) & _PEN_BASE_MASK
                            base_ext = row_obj.ext_at(pc)
                            bce_w, bce_e = self._bce_pair()
                            full_row_wrap = eff_left == 0 and eff_right == scr.cols - 1
                            if full_row_wrap and pr == 0 and bottom == 0:
                                row_obj.write_spacer_head(pc, bce_w, bce_e)
                                row_obj.wrapped = True
                            else:
                                row_obj.write_narrow(pc, " ", bce_w, bce_e)
                            self._linefeed(scr)
                            if full_row_wrap and not (pr == 0 and bottom == 0):
                                wrap_idx = pr - 1 if pr == bottom else pr
                                if 0 <= wrap_idx < scr.rows:
                                    scr._rows[wrap_idx].write_spacer_head(
                                        pc, bce_w, bce_e
                                    )
                                    scr._rows[wrap_idx].wrapped = True
                            nr = scr._cur_row
                            if not full_row_wrap:
                                scr.heal_before_edit(nr, eff_left, eff_left + 2)
                            if insert_mode:
                                scr._rows[nr].insert_blanks(
                                    eff_left,
                                    2,
                                    left=eff_left,
                                    right=eff_right,
                                    bce_word=bce_w,
                                    bce_ext=bce_e,
                                )
                            scr._rows[nr].write_wide(
                                eff_left,
                                combined,
                                base_pen,
                                base_ext,
                            )
                            if scr._gfx is not None and scr._gfx.has_sixels:
                                scr._gfx.erase_sixel_rect(
                                    row=nr,
                                    col=eff_left,
                                    rows=1,
                                    cols=(
                                        (eff_right - eff_left + 1) if insert_mode else 2
                                    ),
                                    scrolled_total=scr._scrolled_total,
                                    policy=sixel_pol,
                                )
                            self._cluster_state = next_state
                            self._cluster_len = prev_cluster_len + 1
                            if not self._profile.screen.rep_uses_last_graphic:
                                self._last_printed = combined
                            self._last_printed_pos = (nr, eff_left)
                            if eff_left + 1 >= eff_right:
                                self._set_cursor(
                                    scr,
                                    nr,
                                    eff_right,
                                    pending_wrap=autowrap,
                                    clear_cluster=False,
                                )
                            else:
                                self._set_cursor(
                                    scr,
                                    nr,
                                    eff_left + 2,
                                    pending_wrap=False,
                                    clear_cluster=False,
                                )
                            continue

                        if (
                            w_override == 2
                            and cur_role == int(WidthRole.NARROW)
                            and pc >= eff_right
                        ):
                            # Cannot wrap (e.g. ?7l or bottom margin): keep cell narrow
                            # without appending a selector that inflates display_width.
                            continue

                        if (
                            w_override == 2
                            and cur_role == int(WidthRole.NARROW)
                            and pc + 1 < scr.cols
                        ):
                            scr.heal_before_edit(pr, pc, pc + 2)
                            if insert_mode and pc + 1 <= eff_right:
                                bce_w, bce_e = self._bce_pair()
                                row_obj.insert_blanks(
                                    pc + 1,
                                    1,
                                    left=eff_left,
                                    right=eff_right,
                                    bce_word=bce_w,
                                    bce_ext=bce_e,
                                )
                            if scr._gfx is not None and scr._gfx.has_sixels:
                                scr._gfx.erase_sixel_rect(
                                    row=pr,
                                    col=pc,
                                    rows=1,
                                    cols=(eff_right - pc + 1) if insert_mode else 2,
                                    scrolled_total=scr._scrolled_total,
                                    policy=sixel_pol,
                                )
                        vacated_bce = (
                            (self._pen_word & _PEN_BG_MASK) if w_override == 1 else 0
                        )
                        row_obj.append_grapheme(
                            pc,
                            ch,
                            width_override=w_override,
                            bce_word=vacated_bce,
                        )
                        if pc == 0 and w_override == 1:
                            scr.heal_wrapped_spacer_head(pr)
                        self._cluster_len += 1
                        if not self._profile.screen.rep_uses_last_graphic:
                            self._last_printed = row_obj.char_at(pc)
                        if (
                            w_override == 2
                            and cur_role == int(WidthRole.NARROW)
                            and scr._cur_row == pr
                            and scr._cur_col == pc + 1
                        ):
                            if pc + 1 >= eff_right:
                                self._set_cursor(
                                    scr,
                                    pr,
                                    eff_right,
                                    pending_wrap=autowrap,
                                    clear_cluster=False,
                                )
                            else:
                                self._set_cursor(
                                    scr,
                                    pr,
                                    pc + 2,
                                    pending_wrap=False,
                                    clear_cluster=False,
                                )
                        elif (
                            w_override == 1
                            and cur_role == int(WidthRole.WIDE)
                            and scr._cur_row == pr
                        ):
                            self._set_cursor(
                                scr,
                                pr,
                                min(eff_right, pc + 1),
                                pending_wrap=False,
                                clear_cluster=False,
                            )
                        continue
            elif len(ch_full) == 1:
                _, next_state, _ = step_cluster(
                    CLUSTER_NONE,
                    cp,
                    mode_2027=mode_2027,
                    vs15_narrows=vs15_narrows,
                    vs16_always_wide=vs16_wide,
                    ambiguous_width=ambig_w,
                )

            width = char_width(ch, ambiguous_width=ambig_w)
            if width == 0:
                if mode_2027 and ((ucd_lookup(cp) >> 2) & 0x0F) == GCB_PREPEND:
                    self._last_printed_pos = None
                    self._pending_prepend = ch
                    self._cluster_state = next_state
                else:
                    self._clear_cluster_anchor()
                continue

            c_row = scr._cur_row
            c_col = scr._cur_col
            max_col = right if c_col <= right else scr.cols - 1
            min_col = left if c_col >= left else 0
            just_wrapped_wide = False

            if scr._pending_wrap and autowrap:
                can_advance = c_row < scr.rows - 1 or (
                    c_row == bottom and left <= c_col <= right
                )
                set_wrap = can_advance and min_col == 0 and c_col == scr.cols - 1
                if set_wrap and c_row == 0 and bottom == 0:
                    scr._rows[0].wrapped = True
                self._linefeed(scr)
                if set_wrap and not (c_row == 0 and bottom == 0):
                    wrap_idx = c_row - 1 if c_row == bottom else c_row
                    if 0 <= wrap_idx < scr.rows:
                        scr._rows[wrap_idx].wrapped = True
                self._set_cursor(scr, scr._cur_row, min_col, pending_wrap=False)
                c_row = scr._cur_row
                c_col = scr._cur_col

            if width == 2 and c_col == max_col:
                can_advance = c_row < scr.rows - 1 or (
                    c_row == bottom and left <= c_col <= right
                )
                if autowrap and can_advance and max_col - min_col >= 1:
                    bce_w, bce_e = self._bce_pair()
                    full_row_wrap = min_col == 0 and max_col == scr.cols - 1
                    if full_row_wrap and c_row == 0 and bottom == 0:
                        scr._rows[0].write_spacer_head(c_col, bce_w, bce_e)
                        scr._rows[0].wrapped = True
                        just_wrapped_wide = True
                    else:
                        scr._rows[c_row].write_narrow(c_col, " ", bce_w, bce_e)
                    self._linefeed(scr)
                    if full_row_wrap and not (c_row == 0 and bottom == 0):
                        wrap_idx = c_row - 1 if c_row == bottom else c_row
                        if 0 <= wrap_idx < scr.rows:
                            scr._rows[wrap_idx].write_spacer_head(c_col, bce_w, bce_e)
                            scr._rows[wrap_idx].wrapped = True
                        just_wrapped_wide = True
                    self._set_cursor(scr, scr._cur_row, min_col, pending_wrap=False)
                    c_row = scr._cur_row
                    c_col = scr._cur_col
                else:
                    ch_full = "\ufffd"
                    width = 1

            if not just_wrapped_wide:
                scr.heal_before_edit(c_row, c_col, c_col + width)

            row_obj = scr._rows[c_row]
            if insert_mode:
                bce_w, bce_e = self._bce_pair()
                row_obj.insert_blanks(
                    c_col,
                    width,
                    left=min_col,
                    right=max_col,
                    bce_word=bce_w,
                    bce_ext=bce_e,
                )

            if width == 2 and c_col + 1 <= max_col:
                row_obj.write_wide(
                    c_col,
                    ch_full,
                    self._pen_word,
                    self._cell_ext,
                )
                written_cols = 2
                placed_col = c_col
                if c_col + 1 >= max_col:
                    self._set_cursor(
                        scr,
                        c_row,
                        max_col,
                        pending_wrap=autowrap,
                        clear_cluster=False,
                    )
                else:
                    self._set_cursor(
                        scr,
                        c_row,
                        c_col + 2,
                        pending_wrap=False,
                        clear_cluster=False,
                    )
            else:
                row_obj.write_narrow(
                    c_col,
                    ch_full,
                    self._pen_word,
                    self._cell_ext,
                )
                written_cols = 1
                placed_col = c_col
                if c_col >= max_col:
                    self._set_cursor(
                        scr,
                        c_row,
                        max_col,
                        pending_wrap=autowrap,
                        clear_cluster=False,
                    )
                else:
                    self._set_cursor(
                        scr,
                        c_row,
                        c_col + 1,
                        pending_wrap=False,
                        clear_cluster=False,
                    )

            if scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=placed_col,
                    rows=1,
                    cols=(max_col - placed_col + 1) if insert_mode else written_cols,
                    scrolled_total=scr._scrolled_total,
                    policy=sixel_pol,
                )

            self._last_printed = (
                ch if self._profile.screen.rep_uses_last_graphic else ch_full
            )
            self._last_printed_pos = (c_row, placed_col)
            self._cluster_state = next_state
            self._cluster_len = len(ch_full)

    def _forward_tab(self, scr: Screen, count: int, right: int) -> None:
        """Move to a tab stop, retaining a pending wrap at the right margin."""
        start = scr._cur_col
        limit = right if start <= right else scr.cols - 1
        col = start
        for _ in range(count):
            if col >= limit:
                break
            col = next(
                (stop for stop in scr._tabstops_sorted if col < stop <= limit), limit
            )
        if col != start:
            self._set_cursor(scr, scr._cur_row, col)

    def _cursor_left(self, scr: Screen, count: int, *, is_backspace: bool) -> None:
        _, top, left, right = (
            scr.scroll_region.bottom,
            scr.scroll_region.top,
            *self._effective_margins(scr)[2:],
        )
        rev_wrap = self._modes.is_set(Mode.DECAWM) and (
            self._modes.is_set(Mode.REVERSE_WRAP)
            or self._profile.screen.pending_wrap_phantom_col
        )
        n = max(1, count)
        if scr._pending_wrap and rev_wrap:
            self._before_mutate()
            scr._pending_wrap = False
            self._clear_cluster_anchor()
            n -= 1
            if n == 0:
                return

        floor = left if scr._cur_col >= left else 0
        if (
            is_backspace
            and rev_wrap
            and scr._cur_col == floor
            and scr._cur_row > top
            and scr._rows[scr._cur_row - 1].wrapped
        ):
            self._set_cursor(scr, scr._cur_row - 1, right, pending_wrap=False)
            return

        self._set_cursor(
            scr,
            scr._cur_row,
            max(floor, scr._cur_col - n),
            pending_wrap=False,
        )

    def _handle_execute(self, byte: int) -> None:
        self._interrupt_rep()
        scr = self._screens.active
        _, _, left, right = self._effective_margins(scr)
        if byte == 0x07:  # BEL
            self._emit_event(Bell())
        elif byte == 0x08:  # BS
            self._cursor_left(scr, 1, is_backspace=True)
        elif byte == 0x09:  # HT
            self._forward_tab(scr, 1, right)
        elif byte in (0x0A, 0x0B, 0x0C):  # LF, VT, FF
            self._linefeed(scr, carriage_return=self._modes.is_set(Mode.LNM))
        elif byte == 0x0D:  # CR
            floor = left if scr._cur_col >= left else 0
            self._set_cursor(scr, scr._cur_row, floor, pending_wrap=False)
        elif byte == 0x0E:  # SO -> G1
            self._gl = 1
        elif byte == 0x0F:  # SI -> G0
            self._gl = 0

    def _capture_saved_cursor(self) -> _SavedCursor:
        scr = self._screens.active
        return _SavedCursor(
            row=scr._cur_row,
            col=scr._cur_col,
            pending_wrap=scr._pending_wrap,
            style=self._style,
            decom=self._modes.is_set(Mode.DECOM),
            g_sets=(
                self._g_sets[0],
                self._g_sets[1],
                self._g_sets[2],
                self._g_sets[3],
            ),
            gl=self._gl,
            single_shift=self._single_shift,
            protected=self._protected,
        )

    def _apply_saved_cursor(
        self,
        saved: _SavedCursor,
        *,
        restore_decom: bool = True,
    ) -> None:
        self._before_mutate()
        scr = self._screens.active
        self._style = saved.style
        self._protected = saved.protected
        self._sync_pen_cache()
        self._g_sets = list(saved.g_sets)
        self._gl = saved.gl
        self._single_shift = saved.single_shift
        if restore_decom:
            self._modes.set_mode(Mode.DECOM, enabled=saved.decom)
        restored_wrap = (
            False
            if self._profile.screen.pending_wrap_phantom_col
            else saved.pending_wrap
        )
        self._set_cursor(
            scr,
            saved.row,
            saved.col,
            pending_wrap=restored_wrap,
        )

    def _save_cursor(self) -> None:
        saved = self._capture_saved_cursor()
        if self._profile.screen.separate_alt_save_cursor:
            self._saved_decsc = saved
        elif self._screens.active_is_alt:
            self._saved_alt = saved
        else:
            self._saved_primary = saved

    def _restore_cursor(self) -> None:
        if self._profile.screen.separate_alt_save_cursor:
            saved = self._saved_decsc
        else:
            saved = (
                self._saved_alt if self._screens.active_is_alt else self._saved_primary
            )
        self._apply_saved_cursor(saved)

    def _handle_esc(self, intermediates: bytes, final: int) -> None:
        self._interrupt_rep()
        scr = self._screens.active
        if not intermediates:
            if final == 0x37:  # ESC 7 DECSC
                self._save_cursor()
            elif final == 0x38:  # ESC 8 DECRC
                self._restore_cursor()
            elif final == 0x44:  # ESC D IND
                self._linefeed(scr)
            elif final == 0x45:  # ESC E NEL
                self._linefeed(scr, carriage_return=True)
            elif final == 0x48:  # ESC H HTS
                scr.add_tabstop(scr._cur_col)
            elif final == 0x4D:  # ESC M RI
                self._before_mutate()
                top, bottom, left, right = self._effective_margins(scr)
                keep_wrap = (
                    self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap
                )
                if scr._cur_row == top and left <= scr._cur_col <= right:
                    bce_w, _ = self._bce_pair()
                    scr.scroll_down(
                        1,
                        top=top,
                        bottom=bottom,
                        left=left,
                        right=right,
                        bce_word=bce_w,
                    )
                    self._notify_erase(
                        Rect(top, left, 1, right - left + 1),
                        EraseCause.SCROLL,
                    )
                    self._clear_cluster_anchor()
                elif scr._cur_row > 0:
                    self._set_cursor(
                        scr,
                        scr._cur_row - 1,
                        scr._cur_col,
                        pending_wrap=keep_wrap,
                    )
            elif final == 0x4E:  # ESC N SS2 -> G2
                self._single_shift = 2
            elif final == 0x4F:  # ESC O SS3 -> G3
                self._single_shift = 3
            elif final == 0x6E:  # ESC n LS2 -> G2
                self._gl = 2
            elif final == 0x6F:  # ESC o LS3 -> G3
                self._gl = 3
            elif final == 0x63:  # ESC c RIS
                self.reset(soft=False)
            elif final == 0x3D:  # ESC = DECKPAM
                self._apply_mode(66, private=True, enabled=True)
            elif final == 0x3E:  # ESC > DECKPNM
                self._apply_mode(66, private=True, enabled=False)
            else:
                self._unhandled("esc", f"ESC {chr(final)}")
        elif intermediates in (b"(", b")", b"*", b"+"):
            slot = {b"(": 0, b")": 1, b"*": 2, b"+": 3}[intermediates]
            desig = chr(final)
            if desig in ("0", "A", "B", "U"):
                self._g_sets[slot] = desig
            else:
                self._g_sets[slot] = "B"
        elif intermediates == b"%" and final in (0x40, 0x47):  # ISO-2022 DOCS
            if self._profile.screen.allow_encoding_switch:
                if final == 0x47:  # ESC % G -> UTF-8
                    if not self._docs_utf8_active:
                        self._before_mutate()
                        self._saved_docs_charset = (
                            (
                                self._g_sets[0],
                                self._g_sets[1],
                                self._g_sets[2],
                                self._g_sets[3],
                            ),
                            self._gl,
                            self._single_shift,
                        )
                        self._g_sets = [
                            "B",
                            self._profile.screen.default_g1_charset,
                            "B",
                            "B",
                        ]
                        self._gl = 0
                        self._single_shift = None
                        self._docs_utf8_active = True
                elif self._docs_utf8_active:  # ESC % @ -> legacy 8-bit
                    self._before_mutate()
                    if self._saved_docs_charset is not None:
                        saved_g, saved_gl, saved_ss = self._saved_docs_charset
                        self._g_sets = list(saved_g)
                        self._gl = saved_gl
                        self._single_shift = saved_ss
                        self._saved_docs_charset = None
                    self._docs_utf8_active = False
        elif intermediates == b"#" and final == 0x38:  # DECALN
            self._before_mutate()
            scr._sever_incoming_wrap(0)
            fill = "E" * scr.cols
            for r in scr._rows:
                r.reset_blank(scr.cols)
                r.write_ascii_slice(0, fill, 0, None)
            scr.scroll_region = ScrollRegion(
                top=0,
                bottom=scr.rows - 1,
                left=0,
                right=scr.cols - 1,
            )
            self._set_cursor(scr, 0, 0, pending_wrap=False)
        else:
            inter_s = intermediates.decode("ascii", errors="replace")
            self._unhandled("esc", f"ESC {inter_s}{chr(final)}")

    def _is_private_mode_supported(self, mode: Mode) -> bool:
        """Return ``True`` when DEC private *mode* is supported by the active profile.

        Parameters
        ----------
        mode : Mode
            DEC private mode candidate.

        Returns
        -------
        bool
            ``False`` when the active :class:`~libvt.config.Profile` disables
            ``?69`` (``DECLRMM``), ``?1048`` (under separate alt cursor save),
            or ``?1016`` (when cell pixel dimensions are non-positive).

        References
        ----------
        - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L81-L95>`__
        - `tmux/tmux input.c (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L1945-L1993>`__

        Examples
        --------
        >>> from libvt.contrib.tmux.profile import tmux_profile
        >>> from libvt.modes import Mode
        >>> from libvt.terminal import Terminal
        >>> Terminal()._is_private_mode_supported(Mode.DECLRMM)
        True
        >>> Terminal(profile=tmux_profile())._is_private_mode_supported(Mode.DECLRMM)
        False
        """
        deccolm_cfg = self._profile.screen.deccolm
        if mode in (Mode.DECCOLM, Mode.ALLOW_80_132, Mode.DECNCSM) and deccolm_cfg in (
            DeccolmBehavior.IGNORE,
            DeccolmBehavior.CLEAR_ONLY,
        ):
            return False
        if mode == Mode.DECLRMM and not self._profile.screen.declrmm_enabled:
            return False
        if mode == Mode.DECSC_1048 and self._profile.screen.separate_alt_save_cursor:
            return False
        return not (
            mode == Mode.MOUSE_SGR_PIXELS
            and (
                self._profile.screen.cell_width_px <= 0
                or self._profile.screen.cell_height_px <= 0
            )
        )

    def _handle_xtsmgraphics(self, params: CsiParams) -> None:
        r"""Handle ``XTSMGRAPHICS`` (``CSI ? Pi ; Pa ; Pv S``) register queries.

        Supports color-register count (``Pi = 1``) and ``SIXEL`` pixel geometry
        (``Pi = 2``) across read (``Pa = 1``), reset (``Pa = 2``), set
        (``Pa = 3``), and read-maximum (``Pa = 4``), clamped by
        :attr:`~libvt.config.Limits.max_image_dimension` and
        :attr:`~libvt.config.QueryBehavior.max_sixel_color_registers`. Replies
        ``CSI ? Pi ; 3 S`` when disabled or unsupported so ``SIXEL`` clients
        never stall.

        References
        ----------
        - `xterm Control Sequences — XTSMGRAPHICS (CSI ? Pi ; Pa ; Pv S)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
        - `tmux/tmux input.c — input_csi_dispatch_sm_graphics (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L2103-L2120>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=10, cols=20)
        >>> term.feed(b"\x1b[?1;1;0S\x1b[?2;1;0S")
        >>> term.drain_replies()
        b'\x1b[?1;0;256S\x1b[?2;0;160;160S'
        """
        q_cfg = self._profile.queries
        if not q_cfg.xtsmgraphics_enabled:
            return
        pi = params.raw_or_default(0, 0)
        pa = params.raw_or_default(1, 0)
        if not self._policy.track_graphics or params.colon_mask != 0:
            self._emit_reply(f"\x1b[?{pi};3S".encode("ascii"))
            return
        if pi not in (1, 2, 3):
            self._emit_reply(f"\x1b[?{pi};1S".encode("ascii"))
            return
        if pa not in (1, 2, 3, 4):
            self._emit_reply(f"\x1b[?{pi};2S".encode("ascii"))
            return

        if pi == 1:
            max_regs = q_cfg.max_sixel_color_registers
            def_regs = min(q_cfg.sixel_color_registers, max_regs)
            if pa == 1:
                self._emit_reply(
                    f"\x1b[?1;0;{self._sixel_color_registers}S".encode("ascii"),
                )
            elif pa == 2:
                if self._sixel_color_registers != def_regs:
                    self._before_mutate()
                    self._sixel_color_registers = def_regs
                self._emit_reply(f"\x1b[?1;0;{def_regs}S".encode("ascii"))
            elif (
                pa == 3
                and q_cfg.xtsmgraphics_set_enabled
                and len(params.values) == 3
                and ((params.omitted_mask >> 2) & 1) == 0
                and params.values[2] >= 2
            ):
                clamped_regs = min(params.values[2], max_regs)
                if self._sixel_color_registers != clamped_regs:
                    self._before_mutate()
                    self._sixel_color_registers = clamped_regs
                self._emit_reply(f"\x1b[?1;0;{clamped_regs}S".encode("ascii"))
            elif pa == 4:
                self._emit_reply(f"\x1b[?1;0;{max_regs}S".encode("ascii"))
            else:
                self._emit_reply(b"\x1b[?1;3S")
            return

        if pi == 2 and q_cfg.xtsmgraphics_geometry_enabled:
            cw = self._profile.screen.cell_width_px
            ch = self._profile.screen.cell_height_px
            max_dim = self._limits.max_image_dimension
            if cw <= 0 or ch <= 0 or max_dim <= 0:
                self._emit_reply(b"\x1b[?2;3S")
                return
            def_w = min(max_dim, self.cols * cw)
            def_h = min(max_dim, self.rows * ch)
            if pa == 1:
                cur_w, cur_h = (
                    self._sixel_geometry_px
                    if self._sixel_geometry_px is not None
                    else (def_w, def_h)
                )
                self._emit_reply(
                    f"\x1b[?2;0;{min(max_dim, cur_w)};{min(max_dim, cur_h)}S".encode(
                        "ascii",
                    ),
                )
            elif pa == 2:
                if self._sixel_geometry_px is not None:
                    self._before_mutate()
                    self._sixel_geometry_px = None
                self._emit_reply(f"\x1b[?2;0;{def_w};{def_h}S".encode("ascii"))
            elif (
                pa == 3
                and q_cfg.xtsmgraphics_set_enabled
                and len(params.values) == 4
                and (params.omitted_mask & 0b1100) == 0
                and params.values[2] >= 1
                and params.values[3] >= 1
            ):
                clamped_geo = (
                    min(params.values[2], max_dim),
                    min(params.values[3], max_dim),
                )
                if self._sixel_geometry_px != clamped_geo:
                    self._before_mutate()
                    self._sixel_geometry_px = clamped_geo
                self._emit_reply(
                    f"\x1b[?2;0;{clamped_geo[0]};{clamped_geo[1]}S".encode("ascii"),
                )
            elif pa == 4:
                self._emit_reply(f"\x1b[?2;0;{max_dim};{max_dim}S".encode("ascii"))
            else:
                self._emit_reply(b"\x1b[?2;3S")
            return

        self._emit_reply(f"\x1b[?{pi};3S".encode("ascii"))

    def _xtsave_modes(self, params: CsiParams) -> None:
        r"""Save DEC private mode flags for ``XTSAVE`` (``CSI ? Pm s``).

        When *params* carries no arguments (``CSI ? s``), snapshots every
        profile-supported DEC private mode except ``?1048``; otherwise saves
        each explicit ``Pm`` code while ignoring omitted parameters.

        Parameters
        ----------
        params : CsiParams
            Parsed ``CSI ? ... s`` parameter list.

        References
        ----------
        - `xterm Control Sequences — XTSAVE (CSI ? Pm s)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
        - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L57-L68>`__
        - `tmux/tmux input.c (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L1945-L1993>`__

        Examples
        --------
        >>> from libvt.modes import Mode
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=4, cols=10)
        >>> term.feed(b"\x1b[?2004h\x1b[?2004s\x1b[?2004l")
        >>> term.modes.is_set(Mode.BRACKETED_PASTE)
        False
        >>> term._saved_private_modes[Mode.BRACKETED_PASTE]
        True
        """
        if not self._profile.screen.xtsave_enabled:
            return
        if not params.values:
            entered_alt = next(
                iter(self._modes.enabled_modes() & ALT_SCREEN_MODES),
                Mode.ALT_SCREEN,
            )
            for alt_m in ALT_SCREEN_MODES:
                if alt_m != entered_alt:
                    self._saved_private_modes.pop(alt_m, None)
            targets = [
                m
                for m in Mode
                if (int(m) & DEC_PRIVATE_MASK)
                and m not in (Mode.DECSC_1048, Mode.SYNCHRONIZED_OUTPUT)
                and (m not in ALT_SCREEN_MODES or m == entered_alt)
                and self._is_private_mode_supported(m)
            ]
        else:
            targets = []
            for idx, code in enumerate(params.values):
                if (params.omitted_mask >> idx) & 1:
                    continue
                if not (0 <= code < DEC_PRIVATE_MASK):
                    continue
                try:
                    m = Mode(DEC_PRIVATE_MASK | code)
                except ValueError:
                    continue
                if m != Mode.DECSC_1048 and self._is_private_mode_supported(m):
                    targets.append(m)
        for m in targets:
            if m in ALT_SCREEN_MODES:
                for alt_m in ALT_SCREEN_MODES:
                    if alt_m != m:
                        self._saved_private_modes.pop(alt_m, None)
                self._saved_private_modes[m] = self._screens.active_is_alt
            else:
                self._saved_private_modes[m] = self._modes.is_set(m)

    def _xtrestore_modes(self, params: CsiParams) -> None:
        r"""Restore saved DEC private modes for ``XTRESTORE`` (``CSI ? Pm r``).

        Applies each previously saved mode whose effective state differs from
        the saved value through :meth:`_apply_mode` so screen-switching
        (``?1049``), synchronized-output (``?2026``), and margin (``?69``)
        transitions execute identically to ``DECSET`` / ``DECRST`` without
        disturbing unchanged modes.

        Parameters
        ----------
        params : CsiParams
            Parsed ``CSI ? ... r`` parameter list.

        References
        ----------
        - `xterm Control Sequences — XTRESTORE (CSI ? Pm r)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
        - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L70-L79>`__

        Examples
        --------
        >>> from libvt.modes import Mode
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=4, cols=10)
        >>> term.feed(b"\x1b[?2004h\x1b[?2004s\x1b[?2004l\x1b[?2004r")
        >>> term.modes.is_set(Mode.BRACKETED_PASTE)
        True
        """
        if not self._profile.screen.xtsave_enabled or not self._saved_private_modes:
            return
        if not params.values:
            items = [
                (m, v)
                for m, v in self._saved_private_modes.items()
                if m != Mode.SYNCHRONIZED_OUTPUT
            ]
        else:
            items = []
            for idx, code in enumerate(params.values):
                if (params.omitted_mask >> idx) & 1:
                    continue
                if not (0 <= code < DEC_PRIVATE_MASK):
                    continue
                try:
                    m = Mode(DEC_PRIVATE_MASK | code)
                except ValueError:
                    continue
                if m in ALT_SCREEN_MODES:
                    saved_alt = next(
                        (
                            self._saved_private_modes[alt_m]
                            for alt_m in ALT_SCREEN_MODES
                            if alt_m in self._saved_private_modes
                        ),
                        None,
                    )
                    if saved_alt is not None:
                        items.append((m, saved_alt))
                elif m in self._saved_private_modes:
                    items.append((m, self._saved_private_modes[m]))
        items.sort(
            key=lambda item: (
                0
                if item[0] == Mode.DECNCSM
                else (
                    1
                    if (
                        item[0] != Mode.DECCOLM
                        and not (item[0] == Mode.ALLOW_80_132 and not item[1])
                    )
                    else (2 if item[0] == Mode.DECCOLM else 3)
                )
            ),
        )
        for m, saved_enabled in items:
            cur_enabled = (
                self._screens.active_is_alt
                if m in ALT_SCREEN_MODES
                else self._modes.is_set(m)
            )
            if cur_enabled == saved_enabled:
                continue
            self._apply_mode(
                int(m) & ~DEC_PRIVATE_MASK,
                private=True,
                enabled=saved_enabled,
            )

    def _apply_deccolm(self, *, enabled: bool) -> None:
        deccolm_cfg = self._profile.screen.deccolm
        if deccolm_cfg == DeccolmBehavior.IGNORE:
            return
        if deccolm_cfg == DeccolmBehavior.CLEAR_ONLY:
            scr = self._screens.active
            top, _, left, _ = self._effective_margins(scr)
            decom = self._modes.is_set(Mode.DECOM)
            self._set_cursor(
                scr,
                top if decom else 0,
                left if decom else 0,
                pending_wrap=False,
            )
            self._erase_display(scr, 2, selective=False)
            return
        if deccolm_cfg == DeccolmBehavior.GATED_BY_MODE_40 and not self._modes.is_set(
            Mode.ALLOW_80_132
        ):
            return

        self._before_mutate()
        self._clear_cluster_anchor()
        self._modes.set_mode(Mode.DECCOLM, enabled=enabled)
        target_cols = 132 if enabled else 80
        if self.cols != target_cols:
            self.resize(rows=self.rows, cols=target_cols, reflow=False)
        scr = self._screens.active
        scr.scroll_region = ScrollRegion(
            top=0,
            bottom=scr.rows - 1,
            left=0,
            right=scr.cols - 1,
        )
        if not self._modes.is_set(Mode.DECNCSM):
            bce_w, bce_e = self._bce_pair()
            for r in range(scr.rows):
                scr._rows[r].clear_range(0, scr.cols, bce_w, bce_e)
                scr._rows[r].wrapped = False
            if scr._gfx is not None:
                scr._gfx.clear_active_screen(scr._scrolled_total, scr.rows)
            self._notify_erase(Rect(0, 0, scr.rows, scr.cols), EraseCause.ED)
        self._set_cursor(scr, 0, 0, pending_wrap=False)

    def _apply_mode(self, code: int, *, private: bool, enabled: bool) -> None:
        if not (0 <= code < DEC_PRIVATE_MASK):
            return
        raw = (DEC_PRIVATE_MASK | code) if private else code
        try:
            mode = Mode(raw)
        except ValueError:
            return

        if mode == Mode.SYNCHRONIZED_OUTPUT:
            self._set_synchronized_output(enabled)
            return

        if mode == Mode.DECCOLM:
            self._apply_deccolm(enabled=enabled)
            return

        if mode in (
            Mode.ALLOW_80_132,
            Mode.DECNCSM,
        ) and not self._is_private_mode_supported(mode):
            return

        if mode == Mode.DECLRMM and not self._profile.screen.declrmm_enabled:
            return

        if mode == Mode.DECSC_1048 and self._profile.screen.separate_alt_save_cursor:
            return

        if mode == Mode.MOUSE_SGR_PIXELS and (
            self._profile.screen.cell_width_px <= 0
            or self._profile.screen.cell_height_px <= 0
        ):
            return

        if mode in ALT_SCREEN_MODES:
            self._before_mutate()
            self._clear_cluster_anchor()
            def_g: tuple[Charset, Charset, Charset, Charset] = (
                "B",
                self._profile.screen.default_g1_charset,
                "B",
                "B",
            )
            cur_vis = self._modes.is_set(Mode.DECTCEM)
            if enabled and not self._screens.active_is_alt:
                if mode == Mode.ALT_SCREEN:
                    self._saved_primary = self._capture_saved_cursor()
                    self._has_alt_saved = True
                self._single_shift = None
                alternate = self._screens.alternate
                alternate.reset()
                if self._profile.screen.alternate_entry_preserves_cursor:
                    primary = self._screens.primary
                    self._set_cursor(
                        alternate,
                        primary._cur_row,
                        primary._cur_col,
                        pending_wrap=primary._pending_wrap,
                        clear_cluster=False,
                    )
                alternate._cur_visible = cur_vis
                self._saved_alt = _SavedCursor(g_sets=def_g)
                self._screens.active_is_alt = True
                self._epoch += 1
                self._modes.sync_alt_screen(active_is_alt=True, entered_via=mode)
            elif enabled and self._screens.active_is_alt:
                if (
                    mode == Mode.ALT_SCREEN
                    and not self._profile.screen.separate_alt_save_cursor
                ):
                    self._saved_alt = self._capture_saved_cursor()
            elif not enabled and self._screens.active_is_alt:
                if mode in (Mode.ALT_SCREEN_1047, Mode.ALT_SCREEN):
                    self._screens.alternate.reset()
                    self._screens.alternate._cur_visible = cur_vis
                    self._saved_alt = _SavedCursor(g_sets=def_g)
                self._single_shift = None
                self._screens.primary._cur_visible = cur_vis
                self._screens.active_is_alt = False
                self._epoch += 1
                self._modes.sync_alt_screen(active_is_alt=False)
                if mode == Mode.ALT_SCREEN and (
                    not self._profile.screen.separate_alt_save_cursor
                    or self._has_alt_saved
                ):
                    self._apply_saved_cursor(
                        self._saved_primary,
                        restore_decom=not self._profile.screen.separate_alt_save_cursor,
                    )
            elif not enabled:
                self._modes.sync_alt_screen(active_is_alt=False)
                if mode == Mode.ALT_SCREEN and (
                    not self._profile.screen.separate_alt_save_cursor
                    or self._has_alt_saved
                ):
                    self._apply_saved_cursor(
                        self._saved_primary,
                        restore_decom=not self._profile.screen.separate_alt_save_cursor,
                    )
            return

        self._before_mutate()
        self._modes.set_mode(mode, enabled=enabled)
        scr = self._screens.active

        if mode == Mode.DECTCEM:
            self._screens.primary._cur_visible = enabled
            self._screens.alternate._cur_visible = enabled
        elif mode == Mode.DECOM:
            top, _, left, _ = self._effective_margins(scr)
            self._set_cursor(
                scr,
                top if enabled else 0,
                left if enabled else 0,
                pending_wrap=False,
            )
        elif mode == Mode.DECLRMM and not enabled:
            sr = scr.scroll_region
            scr.scroll_region = ScrollRegion(
                top=sr.top,
                bottom=sr.bottom,
                left=0,
                right=scr.cols - 1,
            )
        elif mode == Mode.DECSC_1048:
            if enabled:
                self._save_cursor()
            else:
                self._restore_cursor()

    def _erase_display(
        self,
        scr: Screen,
        mode: int,
        *,
        selective: bool,
    ) -> None:
        if mode == 3 and not selective:
            self._before_mutate()
            if (
                not self._screens.active_is_alt
                or self._profile.screen.ed3_clears_scrollback_on_alt
            ):
                self._screens.primary.clear_history()
            else:
                scr.clear_history()
            return

        if mode not in (0, 1, 2) and not (mode == 22 and not selective):
            return

        self._before_mutate()
        bce_w, bce_e = self._bce_pair()
        cause = EraseCause.DECSED if selective else EraseCause.ED
        c_row = scr._cur_row
        c_col = scr._cur_col
        phantom = self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap
        sixel_pol = self._profile.screen.sixel_erase_policy
        scroll_clear = (
            not selective
            and self._profile.screen.ed2_scrolls_primary_to_history
            and not self._screens.active_is_alt
            and (mode == 2 or (mode == 0 and c_row == 0 and c_col == 0 and not phantom))
        )
        if scroll_clear:
            scr.push_scrollback_and_clear(
                bce_w,
                include_cursor_row=False,
            )
            self._notify_erase(Rect(0, 0, scr.rows, scr.cols), cause)
            self._set_cursor(scr, c_row, c_col, pending_wrap=phantom)
            return

        if mode == 0:
            if not phantom:
                scr._sever_incoming_wrap(c_row, start=c_col, selective=selective)
                scr._heal_before_erase(c_row, c_col, scr.cols, selective=selective)
                scr._rows[c_row].clear_range(
                    c_col,
                    scr.cols,
                    bce_w,
                    bce_e,
                    selective=selective,
                )
                if not selective:
                    scr._rows[c_row].wrapped = False
                if not selective and scr._gfx is not None and scr._gfx.has_sixels:
                    scr._gfx.erase_sixel_rect(
                        row=c_row,
                        col=c_col,
                        rows=1,
                        cols=scr.cols - c_col,
                        scrolled_total=scr._scrolled_total,
                        policy=sixel_pol,
                    )
                self._notify_erase(Rect(c_row, c_col, 1, scr.cols - c_col), cause)
            for r in range(c_row + 1, scr.rows):
                scr._sever_incoming_wrap(r, selective=selective)
                scr._rows[r].clear_range(0, scr.cols, bce_w, bce_e, selective=selective)
            if c_row + 1 < scr.rows:
                if not selective and scr._gfx is not None and scr._gfx.has_sixels:
                    scr._gfx.erase_sixel_rect(
                        row=c_row + 1,
                        col=0,
                        rows=scr.rows - c_row - 1,
                        cols=scr.cols,
                        scrolled_total=scr._scrolled_total,
                        policy=sixel_pol,
                    )
                self._notify_erase(
                    Rect(c_row + 1, 0, scr.rows - c_row - 1, scr.cols),
                    cause,
                )
        elif mode == 1:
            end_c = scr.cols if phantom else c_col + 1
            for r in range(c_row):
                scr._sever_incoming_wrap(r, selective=selective)
                scr._rows[r].clear_range(0, scr.cols, bce_w, bce_e, selective=selective)
            if c_row == 0 or end_c >= scr.cols:
                scr._sever_incoming_wrap(c_row, selective=selective)
            scr._heal_before_erase(c_row, 0, end_c, selective=selective)
            scr._rows[c_row].clear_range(
                0,
                end_c,
                bce_w,
                bce_e,
                selective=selective,
            )
            if not selective and end_c >= scr.cols:
                scr._rows[c_row].wrapped = False
            if not selective and scr._gfx is not None and scr._gfx.has_sixels:
                if c_row > 0:
                    scr._gfx.erase_sixel_rect(
                        row=0,
                        col=0,
                        rows=c_row,
                        cols=scr.cols,
                        scrolled_total=scr._scrolled_total,
                        policy=sixel_pol,
                    )
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=0,
                    rows=1,
                    cols=end_c,
                    scrolled_total=scr._scrolled_total,
                    policy=sixel_pol,
                )
            if c_row > 0:
                self._notify_erase(Rect(0, 0, c_row, scr.cols), cause)
            self._notify_erase(Rect(c_row, 0, 1, end_c), cause)
        elif mode == 2:
            for r in range(scr.rows):
                scr._sever_incoming_wrap(r, selective=selective)
                scr._rows[r].clear_range(0, scr.cols, bce_w, bce_e, selective=selective)
            if not selective and scr._gfx is not None:
                scr._gfx.clear_active_screen(scr._scrolled_total, scr.rows)
            self._notify_erase(Rect(0, 0, scr.rows, scr.cols), cause)
        elif mode == 22 and not selective:
            if not self._screens.active_is_alt:
                scr.push_scrollback_and_clear(bce_w)
            else:
                for r in range(scr.rows):
                    scr._sever_incoming_wrap(r)
                    scr._rows[r].clear_range(0, scr.cols, bce_w, bce_e)
                if scr._gfx is not None:
                    scr._gfx.clear_active_screen(scr._scrolled_total, scr.rows)
            self._notify_erase(Rect(0, 0, scr.rows, scr.cols), cause)
        self._set_cursor(scr, c_row, c_col, pending_wrap=phantom)

    def _erase_line(
        self,
        scr: Screen,
        mode: int,
        *,
        selective: bool,
    ) -> None:
        if mode not in (0, 1, 2):
            return
        phantom = self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap
        if mode == 0 and phantom:
            return
        self._before_mutate()
        bce_w, bce_e = self._bce_pair()
        cause = EraseCause.DECSEL if selective else EraseCause.EL
        c_row = scr._cur_row
        c_col = scr._cur_col
        sixel_pol = self._profile.screen.sixel_erase_policy
        if mode == 0:
            scr._sever_incoming_wrap(c_row, start=c_col, selective=selective)
            scr._heal_before_erase(c_row, c_col, scr.cols, selective=selective)
            scr._rows[c_row].clear_range(
                c_col,
                scr.cols,
                bce_w,
                bce_e,
                selective=selective,
            )
            if not selective:
                scr._rows[c_row].wrapped = False
            if not selective and scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=c_col,
                    rows=1,
                    cols=scr.cols - c_col,
                    scrolled_total=scr._scrolled_total,
                    policy=sixel_pol,
                )
            self._notify_erase(Rect(c_row, c_col, 1, scr.cols - c_col), cause)
        elif mode == 1:
            end_c = scr.cols if phantom else c_col + 1
            if end_c >= scr.cols:
                scr._sever_incoming_wrap(c_row, selective=selective)
            scr._heal_before_erase(c_row, 0, end_c, selective=selective)
            scr._rows[c_row].clear_range(
                0,
                end_c,
                bce_w,
                bce_e,
                selective=selective,
            )
            if not selective and end_c >= scr.cols:
                scr._rows[c_row].wrapped = False
            if not selective and scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=0,
                    rows=1,
                    cols=end_c,
                    scrolled_total=scr._scrolled_total,
                    policy=sixel_pol,
                )
            self._notify_erase(Rect(c_row, 0, 1, end_c), cause)
        elif mode == 2:
            scr._sever_incoming_wrap(c_row, selective=selective)
            scr._heal_before_erase(c_row, 0, scr.cols, selective=selective)
            scr._rows[c_row].clear_range(
                0,
                scr.cols,
                bce_w,
                bce_e,
                selective=selective,
            )
            if not selective:
                scr._rows[c_row].wrapped = False
            if not selective and scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=0,
                    rows=1,
                    cols=scr.cols,
                    scrolled_total=scr._scrolled_total,
                    policy=sixel_pol,
                )
            self._notify_erase(Rect(c_row, 0, 1, scr.cols), cause)
        self._set_cursor(scr, c_row, c_col, pending_wrap=phantom)

    def _handle_csi(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
    ) -> None:
        prev_printed = self._last_printed
        self._interrupt_rep()
        if params.colon_mask != 0 and not (
            prefix == 0 and not intermediates and final == ord("m")
        ):
            return
        scr = self._screens.active
        top, bottom, left, right = self._effective_margins(scr)

        # DA2: CSI > Ps c
        if prefix == ord(">") and not intermediates and final == ord("c"):
            if params.raw_or_default(0, 0) == 0 and self._profile.identity.da2:
                self._emit_reply(self._profile.identity.da2)
            return

        # XTVERSION: CSI > q
        if prefix == ord(">") and not intermediates and final == ord("q"):
            if self._profile.identity.xtversion:
                self._emit_reply(
                    f"\x1bP>|{self._profile.identity.xtversion}\x1b\\".encode("ascii")
                )
            return

        # Kitty keyboard protocol: CSI > flags u | CSI < n u | CSI = flags;m u | CSI ? u
        if (
            not intermediates
            and final == ord("u")
            and prefix
            in (
                ord(">"),
                ord("<"),
                ord("="),
                ord("?"),
            )
        ):
            kbd = scr.keyboard_stack
            if prefix == ord("?"):
                if self._profile.queries.kitty_keyboard_query_enabled:
                    self._emit_reply(f"\x1b[?{int(kbd.flags)}u".encode("ascii"))
            elif self._profile.input.kitty_keyboard_enabled:
                if prefix == ord(">"):
                    kbd.push(params.raw_or_default(0, 0))
                elif prefix == ord("<"):
                    kbd.pop(params.get(0, 1))
                elif prefix == ord("="):
                    kbd.set_flags(params.raw_or_default(0, 0), params.get(1, 1))
            return

        # DECRQM: CSI ? Ps $ p or CSI Ps $ p
        if intermediates == b"$" and final == ord("p"):
            if prefix not in (0, ord("?")) or len(params.values) > 1:
                return
            private = prefix == ord("?")
            code = params.raw_or_default(0, 0)
            if (
                private
                and code == 3
                and self._profile.screen.deccolm == DeccolmBehavior.CLEAR_ONLY
            ):
                pm = int(DecrpmValue.PERMANENTLY_RESET)
            elif private and (
                (
                    code in (3, 40, 95)
                    and self._profile.screen.deccolm
                    in (DeccolmBehavior.IGNORE, DeccolmBehavior.CLEAR_ONLY)
                )
                or (code == 69 and not self._profile.screen.declrmm_enabled)
                or (code == 1048 and self._profile.screen.separate_alt_save_cursor)
                or (
                    code == 1016
                    and (
                        self._profile.screen.cell_width_px <= 0
                        or self._profile.screen.cell_height_px <= 0
                    )
                )
            ):
                pm = int(DecrpmValue.NOT_RECOGNIZED)
            else:
                pm = int(
                    self._modes.decrpm(
                        code,
                        private=private,
                        active_is_alt=self._screens.active_is_alt,
                    ),
                )
            q = "?" if private else ""
            self._emit_reply(f"\x1b[{q}{code};{pm}$y".encode("ascii"))
            return

        # DECSTR: CSI ! p
        if prefix == 0 and intermediates == b"!" and final == ord("p"):
            if self._profile.screen.decstr_enabled:
                self.reset(soft=True)
            return

        # DECSCUSR: CSI Ps SP q
        if prefix == 0 and intermediates == b" " and final == ord("q"):
            self._before_mutate()
            ps = params.raw_or_default(0, 0)
            shape = CursorShape.BLOCK
            blinking = True
            if ps == 2:
                shape, blinking = CursorShape.BLOCK, False
            elif ps == 3:
                shape, blinking = CursorShape.UNDERLINE, True
            elif ps == 4:
                shape, blinking = CursorShape.UNDERLINE, False
            elif ps == 5:
                shape, blinking = CursorShape.BAR, True
            elif ps == 6:
                shape, blinking = CursorShape.BAR, False
            scr._cur_shape = shape
            scr._cur_blinking = blinking
            return

        # DECSCA: CSI Ps " q (character protection attribute)
        if prefix == 0 and intermediates == b'"' and final == ord("q"):
            ps = params.raw_or_default(0, 0)
            self._before_mutate()
            self._protected = ps == 1
            self._sync_pen_cache()
            return

        # DECRQCRA: CSI Pid ; Pp ; Pt ; Pl ; Pb ; Pr * y (dispatched no-op)
        if prefix == 0 and intermediates == b"*" and final == ord("y"):
            return

        if intermediates:
            inter_s = intermediates.decode("ascii", errors="replace")
            pfx_s = chr(prefix) if prefix else ""
            self._unhandled("csi", f"CSI {pfx_s}{inter_s}{chr(final)}")
            return

        if prefix == ord("?"):
            if final in (ord("h"), ord("l")):
                enable = final == ord("h")
                for val in params.values:
                    self._apply_mode(val, private=True, enabled=enable)
            elif final == ord("J"):  # DECSED
                self._erase_display(scr, params.raw_or_default(0, 0), selective=True)
            elif final == ord("K"):  # DECSEL
                self._erase_line(scr, params.raw_or_default(0, 0), selective=True)
            elif final == ord("n"):  # Private DSR (?6n DECXCPR, ?996n color scheme)
                ps = params.raw_or_default(0, 0)
                if ps == 6:
                    phantom_extra = (
                        1
                        if (
                            self._profile.screen.pending_wrap_phantom_col
                            and scr._pending_wrap
                        )
                        else 0
                    )
                    r_out = (
                        (scr._cur_row - top + 1)
                        if self._modes.is_set(Mode.DECOM)
                        else (scr._cur_row + 1)
                    )
                    c_out = (
                        (scr._cur_col - left + 1 + phantom_extra)
                        if self._modes.is_set(Mode.DECOM)
                        else (scr._cur_col + 1 + phantom_extra)
                    )
                    self._emit_reply(f"\x1b[?{r_out};{c_out}R".encode("ascii"))
                elif ps == 996 and self._policy.allow_color_queries:
                    scheme = self._host_scheme
                    self._emit_reply(f"\x1b[?997;{int(scheme)}n".encode("ascii"))
                    self._emit_event(ColorSchemeQueried(scheme=scheme))
            elif final == ord("m"):  # XTQMODKEYS: CSI ? Pp m
                if (
                    self._profile.input.modify_other_keys_enabled
                    and len(params.values) == 1
                    and params.raw_or_default(0, -1) == 4
                ):
                    self._emit_reply(
                        f"\x1b[>4;{scr._modify_other_keys}m".encode("ascii"),
                    )
            elif final == ord("S") and 1 <= len(params.values) <= 4:  # XTSMGRAPHICS
                self._handle_xtsmgraphics(params)
            elif final == ord("s"):  # XTSAVE: CSI ? Pm s
                self._xtsave_modes(params)
            elif final == ord("r"):  # XTRESTORE: CSI ? Pm r
                self._xtrestore_modes(params)
            return

        if prefix != 0:
            if prefix == ord(">") and final == ord("m"):
                if not self._profile.input.modify_other_keys_enabled:
                    return
                if not params.values:
                    if scr._modify_other_keys != 0:
                        self._before_mutate()
                        scr._modify_other_keys = 0
                elif len(params.values) <= 2:
                    pp = params.raw_or_default(0, 0)
                    if pp == 0 and len(params.values) == 1:
                        if scr._modify_other_keys != 0:
                            self._before_mutate()
                            scr._modify_other_keys = 0
                    elif pp == 4:
                        pv = (
                            params.raw_or_default(1, 0)
                            if len(params.values) == 2
                            else 0
                        )
                        if pv in (0, 1, 2) and scr._modify_other_keys != pv:
                            self._before_mutate()
                            scr._modify_other_keys = pv
                return
            if prefix == ord(">") and final == ord("n"):
                if (
                    self._profile.input.modify_other_keys_enabled
                    and (
                        not params.values
                        or (
                            len(params.values) == 1
                            and params.raw_or_default(0, -1) in (0, 4)
                        )
                    )
                    and scr._modify_other_keys != 0
                ):
                    self._before_mutate()
                    scr._modify_other_keys = 0
                return
            self._unhandled("csi", f"CSI {chr(prefix)}{chr(final)}")
            return

        ch_final = chr(final)
        c_row = scr._cur_row
        c_col = scr._cur_col

        if ch_final == "m":
            self._before_mutate()
            self._style = parse_sgr(params, self._style, memo=self._sgr_memo)
            self._sync_pen_cache()
        elif ch_final in ("h", "l"):
            enable = ch_final == "h"
            for val in params.values:
                self._apply_mode(val, private=False, enabled=enable)
        elif ch_final == "A":  # CUU
            n = params.get(0, 1)
            floor = top if c_row >= top else 0
            self._set_cursor(scr, max(floor, c_row - n), c_col)
        elif ch_final == "B":  # CUD
            n = params.get(0, 1)
            ceil = bottom if c_row <= bottom else scr.rows - 1
            self._set_cursor(scr, min(ceil, c_row + n), c_col)
        elif ch_final == "C":  # CUF
            n = params.get(0, 1)
            ceil = right if c_col <= right else scr.cols - 1
            self._set_cursor(scr, c_row, min(ceil, c_col + n))
        elif ch_final == "D":  # CUB
            self._cursor_left(scr, params.get(0, 1), is_backspace=False)
        elif ch_final == "E":  # CNL
            n = params.get(0, 1)
            ceil = bottom if c_row <= bottom else scr.rows - 1
            self._set_cursor(scr, min(ceil, c_row + n), left)
        elif ch_final == "F":  # CPL
            n = params.get(0, 1)
            floor = top if c_row >= top else 0
            self._set_cursor(scr, max(floor, c_row - n), left)
        elif ch_final in ("G", "`"):  # CHA / HPA
            col_1 = params.get(0, 1)
            if self._modes.is_set(Mode.DECOM):
                target_c = min(right, left + col_1 - 1)
            else:
                target_c = min(scr.cols - 1, col_1 - 1)
            self._set_cursor(scr, c_row, max(0, target_c))
        elif ch_final == "I":  # CHT (Cursor Forward Tabulation)
            self._forward_tab(scr, params.get(0, 1), right)
        elif ch_final == "Z":  # CBT (Cursor Backward Tabulation)
            count = params.get(0, 1)
            floor = left if c_col >= left else 0
            col_iter = c_col
            for _ in range(count):
                prev_tabs = [
                    t_c for t_c in scr._tabstops_sorted if floor <= t_c < col_iter
                ]
                col_iter = prev_tabs[-1] if prev_tabs else floor
                if col_iter <= floor:
                    break
            pending = (
                scr._pending_wrap and self._profile.screen.cbt_preserves_pending_wrap
            )
            self._set_cursor(scr, c_row, col_iter, pending_wrap=pending)
        elif ch_final == "a":  # HPR
            if not self._profile.screen.hpr_vpr_enabled:
                return
            n = params.get(0, 1)
            ceil = right if self._modes.is_set(Mode.DECOM) else scr.cols - 1
            self._set_cursor(scr, c_row, min(ceil, c_col + n), pending_wrap=False)
        elif ch_final == "d":  # VPA
            row_1 = params.get(0, 1)
            if self._modes.is_set(Mode.DECOM):
                target_r = min(bottom, top + row_1 - 1)
            else:
                target_r = min(scr.rows - 1, row_1 - 1)
            keep_wrap = (
                self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap
            )
            self._set_cursor(scr, max(0, target_r), c_col, pending_wrap=keep_wrap)
        elif ch_final == "e":  # VPR
            if not self._profile.screen.hpr_vpr_enabled:
                return
            n = params.get(0, 1)
            ceil = bottom if self._modes.is_set(Mode.DECOM) else scr.rows - 1
            self._set_cursor(scr, min(ceil, c_row + n), c_col, pending_wrap=False)
        elif ch_final in ("H", "f"):  # CUP / HVP
            row_1 = params.get(0, 1)
            col_1 = params.get(1, 1)
            if self._modes.is_set(Mode.DECOM):
                r = min(bottom, max(top, top + row_1 - 1))
                c = min(right, max(left, left + col_1 - 1))
            else:
                r = min(scr.rows - 1, max(0, row_1 - 1))
                c = min(scr.cols - 1, max(0, col_1 - 1))
            self._set_cursor(scr, r, c)
        elif ch_final == "J":  # ED
            self._erase_display(scr, params.raw_or_default(0, 0), selective=False)
        elif ch_final == "K":  # EL
            self._erase_line(scr, params.raw_or_default(0, 0), selective=False)
        elif ch_final == "X":  # ECH
            if self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap:
                return
            self._before_mutate()
            n = min(scr.cols - c_col, params.get(0, 1))
            bce_w, bce_e = self._bce_pair()
            scr.heal_before_edit(c_row, c_col, c_col + n)
            scr._rows[c_row].clear_range(c_col, c_col + n, bce_w, bce_e)
            if c_col + n >= scr.cols:
                scr._rows[c_row].wrapped = False
            if scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=c_col,
                    rows=1,
                    cols=n,
                    scrolled_total=scr._scrolled_total,
                    policy=self._profile.screen.sixel_erase_policy,
                )
            self._notify_erase(Rect(c_row, c_col, 1, n), EraseCause.ECH)
            self._set_cursor(scr, c_row, c_col, pending_wrap=False)
        elif ch_final == "@":  # ICH
            if self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap:
                return
            self._before_mutate()
            if left <= c_col <= right:
                n = params.get(0, 1)
                bce_w, bce_e = self._bce_pair()
                scr.heal_before_edit(c_row, c_col, right + 1)
                scr._rows[c_row].insert_blanks(
                    c_col,
                    n,
                    left=left,
                    right=right,
                    bce_word=bce_w,
                    bce_ext=bce_e,
                )
                if scr._gfx is not None and scr._gfx.has_sixels:
                    scr._gfx.erase_sixel_rect(
                        row=c_row,
                        col=c_col,
                        rows=1,
                        cols=right - c_col + 1,
                        scrolled_total=scr._scrolled_total,
                        policy=self._profile.screen.sixel_erase_policy,
                    )
            self._set_cursor(scr, c_row, c_col, pending_wrap=False)
        elif ch_final == "P":  # DCH
            if self._profile.screen.pending_wrap_phantom_col and scr._pending_wrap:
                return
            self._before_mutate()
            if left <= c_col <= right:
                n = params.get(0, 1)
                bce_w, bce_e = self._bce_pair()
                scr.heal_before_edit(c_row, c_col, right + 1)
                if (
                    c_col == 0
                    and left == 0
                    and c_row > 0
                    and scr._rows[c_row - 1].wrapped
                ):
                    scr._rows[c_row - 1].wrapped = False
                scr._rows[c_row].delete_cells(
                    c_col,
                    n,
                    left=left,
                    right=right,
                    bce_word=bce_w,
                    bce_ext=bce_e,
                )
                if right == scr.cols - 1:
                    scr._rows[c_row].wrapped = False
                if scr._gfx is not None and scr._gfx.has_sixels:
                    scr._gfx.erase_sixel_rect(
                        row=c_row,
                        col=c_col,
                        rows=1,
                        cols=right - c_col + 1,
                        scrolled_total=scr._scrolled_total,
                        policy=self._profile.screen.sixel_erase_policy,
                    )
            self._set_cursor(scr, c_row, c_col, pending_wrap=False)
        elif ch_final == "L":  # IL
            if top <= c_row <= bottom and left <= c_col <= right:
                self._before_mutate()
                n = params.get(0, 1)
                bce_w, _ = self._bce_pair()
                keep_wrap = (
                    not self._profile.screen.il_dl_resets_col
                    and self._profile.screen.pending_wrap_phantom_col
                    and scr._pending_wrap
                )
                scr.scroll_down(
                    n,
                    top=c_row,
                    bottom=bottom,
                    left=left,
                    right=right,
                    bce_word=bce_w,
                    is_line_op=True,
                )
                self._notify_erase(
                    Rect(c_row, left, min(n, bottom - c_row + 1), right - left + 1),
                    EraseCause.SCROLL,
                )
                target_col = left if self._profile.screen.il_dl_resets_col else c_col
                self._set_cursor(scr, c_row, target_col, pending_wrap=keep_wrap)
        elif ch_final == "M":  # DL
            if top <= c_row <= bottom and left <= c_col <= right:
                self._before_mutate()
                n = params.get(0, 1)
                bce_w, _ = self._bce_pair()
                keep_wrap = (
                    not self._profile.screen.il_dl_resets_col
                    and self._profile.screen.pending_wrap_phantom_col
                    and scr._pending_wrap
                )
                scr.scroll_up(
                    n,
                    top=c_row,
                    bottom=bottom,
                    left=left,
                    right=right,
                    save_history=False,
                    bce_word=bce_w,
                    is_line_op=True,
                )
                self._notify_erase(
                    Rect(
                        max(c_row, bottom - n + 1),
                        left,
                        min(n, bottom - c_row + 1),
                        right - left + 1,
                    ),
                    EraseCause.SCROLL,
                )
                target_col = left if self._profile.screen.il_dl_resets_col else c_col
                self._set_cursor(scr, c_row, target_col, pending_wrap=keep_wrap)
        elif ch_final == "S":  # SU
            self._before_mutate()
            region_h = bottom - top + 1
            n = min(params.get(0, 1), region_h)
            prev_scrolled = scr._scrolled_total
            bce_w, _ = self._bce_pair()
            scr.scroll_up(
                n,
                top=top,
                bottom=bottom,
                left=left,
                right=right,
                save_history=not self._screens.active_is_alt,
                bce_word=bce_w,
            )
            hist_delta = scr._scrolled_total - prev_scrolled
            if hist_delta > 0 and left == 0 and right == scr.cols - 1:
                self._remap_prompt_zones_on_scroll(
                    prev_scrolled,
                    top=top,
                    bottom=bottom,
                    rows=scr.rows,
                    hist_delta=hist_delta,
                )
            self._notify_erase(
                Rect(
                    max(top, bottom - n + 1),
                    left,
                    min(n, region_h),
                    right - left + 1,
                ),
                EraseCause.SCROLL,
            )
            self._clear_cluster_anchor()
        elif ch_final == "T":  # SD
            self._before_mutate()
            n = params.get(0, 1)
            bce_w, _ = self._bce_pair()
            scr.scroll_down(
                n,
                top=top,
                bottom=bottom,
                left=left,
                right=right,
                bce_word=bce_w,
            )
            self._notify_erase(
                Rect(top, left, min(n, bottom - top + 1), right - left + 1),
                EraseCause.SCROLL,
            )
            self._clear_cluster_anchor()
        elif ch_final == "b":  # REP
            if prev_printed:
                count = min(self._limits.max_rep_count, params.get(0, 1))
                if not self._profile.screen.rep_wraps and self._modes.is_set(
                    Mode.DECAWM
                ):
                    if (
                        scr._pending_wrap
                        and self._profile.screen.pending_wrap_phantom_col
                    ):
                        self._last_printed = prev_printed
                    else:
                        w = max(
                            1,
                            display_width(
                                prev_printed,
                                mode_2027=self._modes.is_set(Mode.GRAPHEME_CLUSTERING),
                                profile=self._profile,
                            ),
                        )
                        max_c = right if c_col <= right else scr.cols - 1
                        avail_cols = max_c - c_col + 1
                        fit = max(0, avail_cols // w)
                        if fit > 0:
                            self._handle_print(prev_printed * min(count, fit))
                        self._last_printed = prev_printed
                else:
                    self._handle_print(prev_printed * count)
        elif ch_final == "r":  # DECSTBM
            t_arg = params.get(0, 1) - 1
            b_arg = params.get(1, scr.rows) - 1
            t_clamped = max(0, min(scr.rows - 1, t_arg))
            b_clamped = max(0, min(scr.rows - 1, b_arg))
            if t_clamped < b_clamped:
                sr = scr.scroll_region
                scr.scroll_region = ScrollRegion(
                    top=t_clamped,
                    bottom=b_clamped,
                    left=sr.left,
                    right=sr.right,
                )
                decom = self._modes.is_set(Mode.DECOM)
                _, _, eff_left, _ = self._effective_margins(scr)
                self._set_cursor(
                    scr,
                    t_clamped if decom else 0,
                    eff_left if decom else 0,
                )
        elif ch_final == "s":  # DECSLRM (when ?69 set) or SCOSC
            if self._modes.is_set(Mode.DECLRMM):
                if len(params.values) <= 2:
                    l_arg = params.get(0, 1) - 1
                    r_arg = params.get(1, scr.cols) - 1
                    l_clamped = max(0, min(scr.cols - 1, l_arg))
                    r_clamped = max(0, min(scr.cols - 1, r_arg))
                    if l_clamped < r_clamped:
                        sr = scr.scroll_region
                        scr.scroll_region = ScrollRegion(
                            top=sr.top,
                            bottom=sr.bottom,
                            left=l_clamped,
                            right=r_clamped,
                        )
                        decom = self._modes.is_set(Mode.DECOM)
                        self._set_cursor(
                            scr,
                            sr.top if decom else 0,
                            l_clamped if decom else 0,
                        )
            elif not self._profile.screen.declrmm_enabled or not params.values:
                self._save_cursor()
        elif ch_final == "u":  # SCORC
            self._restore_cursor()
        elif ch_final == "g":  # TBC
            mode = params.raw_or_default(0, 0)
            if mode == 0:
                scr.clear_tabstop(c_col)
            elif mode == 3:
                scr.clear_all_tabstops()
        elif ch_final == "c":  # DA1
            if params.raw_or_default(0, 0) == 0 and self._profile.identity.da1:
                self._emit_reply(self._profile.identity.da1)
        elif ch_final == "n":  # DSR
            ps = params.raw_or_default(0, 0)
            if ps == 5:
                self._emit_reply(b"\x1b[0n")
            elif ps == 6:
                phantom_extra = (
                    1
                    if (
                        self._profile.screen.pending_wrap_phantom_col
                        and scr._pending_wrap
                    )
                    else 0
                )
                r_out = (
                    (c_row - top + 1) if self._modes.is_set(Mode.DECOM) else (c_row + 1)
                )
                c_out = (
                    (c_col - left + 1 + phantom_extra)
                    if self._modes.is_set(Mode.DECOM)
                    else (c_col + 1 + phantom_extra)
                )
                self._emit_reply(f"\x1b[{r_out};{c_out}R".encode("ascii"))
        elif ch_final == "t":  # XTWINOPS
            op = params.raw_or_default(0, 0)
            if op == 18:  # report text area size in chars
                self._emit_reply(f"\x1b[8;{scr.rows};{scr.cols}t".encode("ascii"))
            elif op == 14:  # report text area size in pixels
                px_h = scr.rows * max(0, self._profile.screen.cell_height_px)
                px_w = scr.cols * max(0, self._profile.screen.cell_width_px)
                self._emit_reply(f"\x1b[4;{px_h};{px_w}t".encode("ascii"))
            elif op == 16:  # report cell size in pixels
                ch_px = max(0, self._profile.screen.cell_height_px)
                cw_px = max(0, self._profile.screen.cell_width_px)
                self._emit_reply(f"\x1b[6;{ch_px};{cw_px}t".encode("ascii"))
            elif op == 21 and self._policy.allow_title_report:
                safe_title = "".join(
                    ch for ch in self._title if " " <= ch <= "~" and ch != "\\"
                )
                self._emit_reply(f"\x1b]l{safe_title}\x1b\\".encode("ascii"))
            elif op == 22:  # push icon/window title onto stack
                sub_op = params.raw_or_default(1, 0)
                if sub_op in (0, 1) and len(self._icon_title_stack) < 16:
                    self._icon_title_stack.append(self._icon_title)
                if sub_op in (0, 2) and len(self._title_stack) < 16:
                    self._title_stack.append(self._title)
            elif op == 23:  # pop icon/window title from stack
                sub_op = params.raw_or_default(1, 0)
                if sub_op == 0:
                    pop_icon = bool(self._icon_title_stack)
                    pop_win = bool(self._title_stack)
                    if pop_icon or pop_win:
                        self._before_mutate()
                        if pop_icon:
                            self._icon_title = self._icon_title_stack.pop()
                        if pop_win:
                            self._title = self._title_stack.pop()
                        self._aux_revision += 1
                        if pop_icon and pop_win and self._icon_title == self._title:
                            self._emit_event(
                                TitleChanged(
                                    title=self._title,
                                    target=TitleTarget.BOTH,
                                )
                            )
                        else:
                            if pop_icon:
                                self._emit_event(
                                    TitleChanged(
                                        title=self._icon_title,
                                        target=TitleTarget.ICON,
                                    )
                                )
                            if pop_win:
                                self._emit_event(
                                    TitleChanged(
                                        title=self._title,
                                        target=TitleTarget.WINDOW,
                                    )
                                )
                elif sub_op == 1 and self._icon_title_stack:
                    self._before_mutate()
                    self._icon_title = self._icon_title_stack.pop()
                    self._aux_revision += 1
                    self._emit_event(
                        TitleChanged(title=self._icon_title, target=TitleTarget.ICON)
                    )
                elif sub_op == 2 and self._title_stack:
                    self._before_mutate()
                    self._title = self._title_stack.pop()
                    self._aux_revision += 1
                    self._emit_event(
                        TitleChanged(title=self._title, target=TitleTarget.WINDOW)
                    )
        else:
            self._unhandled("csi", f"CSI {ch_final}")

    def _handle_window_rename(self, raw: bytes) -> None:
        self._interrupt_rep()
        try:
            name = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return
        self._before_mutate()
        self._window_name = name
        self._aux_revision += 1
        self._emit_event(TitleChanged(title=name, target=TitleTarget.TMUX_WINDOW_NAME))

    def _update_cwd(
        self,
        raw_uri: str,
        *,
        source: CwdSource = CwdSource.OSC_7,
    ) -> None:
        r"""Validate and apply a working-directory update for ``OSC 7``/``9;9``/``633``.

        Enforces :attr:`~libvt.config.Policy.osc7_hosts` on ``file://`` URIs
        while accepting raw directory paths reported by ConEmu ``OSC 9;9`` and
        VS Code ``OSC 633 ; P ; Cwd=``, sanitizing BiDi/control bytes before
        storing :attr:`cwd` and emitting
        :class:`~libvt.events.WorkingDirectoryChanged`.

        Parameters
        ----------
        raw_uri : str
            Raw ``file://`` URI or unescaped filesystem path.
        source : CwdSource
            Reporting OSC sequence family.

        References
        ----------
        - `ghostty-org/ghostty src/terminal/osc/parsers/report_pwd.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/osc/parsers/report_pwd.zig#L1-L35>`__
        - `tmux/tmux input.c (3.8)
          <https://github.com/tmux/tmux/blob/3.8/input.c#L2736-L2741>`__
        - `microsoft/vscode shellIntegrationAddon.ts (1.148.0)
          <https://github.com/microsoft/vscode/blob/1.148.0/src/vs/platform/terminal/common/xterm/shellIntegrationAddon.ts#L583-L595>`__

        Examples
        --------
        >>> from libvt.events import CwdSource
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=20, record_events=True)
        >>> term._update_cwd("file://localhost/tmp/work", source=CwdSource.OSC_7)
        >>> term.cwd
        '/tmp/work'
        """
        self._before_mutate()
        cleaned = raw_uri if source == CwdSource.OSC_633_P else raw_uri.strip()
        if not cleaned or "\x00" in cleaned:
            self._cwd = ""
            self._cwd_uri = ""
            self._emit_event(WorkingDirectoryChanged(uri="", path="", source=source))
            return
        safe_uri = sanitize_terminal_text(cleaned)
        self._cwd_uri = safe_uri
        if source != CwdSource.OSC_7 and not cleaned.startswith("file://"):
            self._cwd = safe_uri
            self._emit_event(
                WorkingDirectoryChanged(
                    uri=safe_uri,
                    path=safe_uri,
                    source=source,
                )
            )
            return
        try:
            parsed = urllib.parse.urlsplit(cleaned)
            raw_host = urllib.parse.unquote(parsed.hostname or "").lower()
        except ValueError:
            self._cwd = ""
            self._emit_event(
                WorkingDirectoryChanged(uri=safe_uri, path="", source=source)
            )
            return
        if parsed.scheme.lower() != "file" or not parsed.path.startswith("/"):
            self._cwd = ""
            self._emit_event(
                WorkingDirectoryChanged(uri=safe_uri, path="", source=source)
            )
            return
        allowed_hosts = (
            self._policy.osc7_hosts
            if self._policy.osc7_hosts is not None
            else DEFAULT_OSC7_HOSTS
        )
        raw_path = urllib.parse.unquote_to_bytes(parsed.path)
        if b"\x00" in raw_path:
            self._cwd = ""
            self._emit_event(
                WorkingDirectoryChanged(uri=safe_uri, path="", source=source)
            )
            return
        try:
            decoded_path = os.fsdecode(raw_path)
        except UnicodeDecodeError:
            decoded_path = raw_path.decode("utf-8", errors="surrogateescape")
        safe_path = sanitize_terminal_text(decoded_path)
        if raw_host in allowed_hosts:
            self._cwd = safe_path
        else:
            self._cwd = ""
        self._emit_event(
            WorkingDirectoryChanged(
                uri=safe_uri,
                path=safe_path,
                source=source,
            ),
        )

    def _record_prompt_mark(
        self,
        kind: PromptKind,
        *,
        osc_code: int,
        exit_code: int | None,
        is_continuation: bool,
    ) -> None:
        r"""Record an ``OSC 133`` or ``OSC 633`` semantic prompt boundary.

        Deduplicates cross-protocol ``OSC 133`` + ``OSC 633`` pairs emitted at
        identical ``(kind, abs_row, col)`` coordinates by dual-instrumented
        shells (backfilling ``exit_code`` if the second marker supplies it)
        while keeping consecutive single-protocol markers distinct.

        Parameters
        ----------
        kind : PromptKind
            Semantic boundary marker (``A``, ``B``, ``C``, or ``D``).
        osc_code : int
            Originating OSC numeric code (``133`` or ``633``).
        exit_code : int | None
            Parsed command exit status on ``D`` markers, else ``None``.
        is_continuation : bool
            ``True`` when ``k=c`` / secondary continuation prompt is signaled.

        References
        ----------
        - `iTerm2 Proprietary Escape Codes — Shell Integration (OSC 133)
          <https://iterm2.com/documentation-escape-codes.html>`__
        - `ghostty-org/ghostty src/terminal/Terminal.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/Terminal.zig#L2169-L2210>`__
        - `microsoft/vscode osc633Parser.ts (1.148.0)
          <https://github.com/microsoft/vscode/blob/1.148.0/src/vs/platform/agentHost/node/osc633Parser.ts#L16-L29>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(rows=2, cols=20)
        >>> term.feed(b"\x1b]133;A\x07\x1b]633;A\x07$ ")
        >>> len(term.prompt_zones)
        1
        """
        self._before_mutate()
        scr = self._screens.active
        if not self._screens.active_is_alt:
            abs_r = self._screens.primary.scrolled_total + scr._cur_row
            cur_c = scr._cur_col
            last = self._last_prompt_zone
            if (
                last is not None
                and self._last_prompt_osc_code != 0
                and self._last_prompt_osc_code != osc_code
                and last.kind == kind
                and last.abs_row == abs_r
                and last.col == cur_c
            ):
                self._last_prompt_osc_code = 0
                if last.exit_code is None and exit_code is not None:
                    updated_zone = PromptZone(
                        kind=kind,
                        abs_row=abs_r,
                        col=cur_c,
                        exit_code=exit_code,
                    )
                    self._last_prompt_zone = updated_zone
                    if self._prompt_zones and self._prompt_zones[-1] == last:
                        self._prompt_zones[-1] = updated_zone
                    replaced_queued = False
                    for ev_idx in range(len(self._events) - 1, -1, -1):
                        ev_item = self._events[ev_idx]
                        if isinstance(ev_item, PromptMark) and ev_item.zone == last:
                            self._events[ev_idx] = PromptMark(zone=updated_zone)
                            replaced_queued = True
                            break
                    if not replaced_queued:
                        self._emit_event(PromptMark(zone=updated_zone))
                    elif self._on_event is not None:
                        self._on_event(PromptMark(zone=updated_zone))
                    self._aux_revision += 1
                if (
                    kind == PromptKind.PROMPT_START
                    and not is_continuation
                    and self._status_store.on_prompt_start()
                ):
                    self._aux_revision += 1
                    self._emit_event(
                        ProgramStatusChanged(status=self._status_store.most_urgent),
                    )
                return
            zone = PromptZone(
                kind=kind,
                abs_row=abs_r,
                col=cur_c,
                exit_code=exit_code,
            )
            self._prompt_zones.append(zone)
            self._last_prompt_zone = zone
            self._last_prompt_osc_code = osc_code
            self._aux_revision += 1
            self._step_event |= StopOn.PROMPT_MARK
            self._emit_event(PromptMark(zone=zone))
        if (
            kind == PromptKind.PROMPT_START
            and not is_continuation
            and self._status_store.on_prompt_start()
        ):
            self._aux_revision += 1
            self._emit_event(
                ProgramStatusChanged(status=self._status_store.most_urgent),
            )

    @staticmethod
    def _cap_sanitized_bytes(
        raw: bytes | bytearray,
        max_bytes: int,
    ) -> tuple[str, int]:
        r"""Decode, sanitize, and cap *raw* UTF-8 bytes to at most *max_bytes*.

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> Terminal._cap_sanitized_bytes(b"ok\x01", 6)
        ('ok\\x01', 6)
        >>> Terminal._cap_sanitized_bytes(b"ok\x01", 5)
        ('ok', 2)
        """
        if max_bytes <= 0 or not raw:
            return ("", 0)
        decoded = bytes(raw[:max_bytes]).decode("utf-8", errors="ignore")
        sanitized = sanitize_terminal_text(decoded)
        enc = sanitized.encode("utf-8")
        if len(enc) <= max_bytes:
            return (sanitized, len(enc))
        out: list[str] = []
        used = 0
        for ch in decoded:
            frag = sanitize_terminal_text(ch)
            cost = len(frag.encode("utf-8"))
            if used + cost > max_bytes:
                break
            out.append(frag)
            used += cost
        return ("".join(out), used)

    def _handle_osc_777(self, data: bytes) -> None:
        r"""Parse ``OSC 777 ; notify ; <title> ; <body>`` desktop notifications.

        References
        ----------
        - `ghostty-org/ghostty rxvt_extension.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/osc/parsers/rxvt_extension.zig#L8-L45>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(record_events=True)
        >>> term.feed(b"\x1b]777;notify;Alert;Done\x07")
        >>> term.drain_events()[0].title
        'Alert'
        """
        if not self._policy.allow_notifications:
            return
        k = data.find(b";")
        if k == -1 or data[:k] != b"notify":
            return
        t_sep = data.find(b";", k + 1)
        if t_sep == -1:
            return
        max_nb = max(0, self._limits.max_notification_bytes)
        title_s, title_used = self._cap_sanitized_bytes(data[k + 1 : t_sep], max_nb)
        body_s, _ = self._cap_sanitized_bytes(
            data[t_sep + 1 :],
            max(0, max_nb - title_used),
        )
        if not title_s and not body_s:
            return
        self._emit_event(
            Notification(
                source=NotificationSource.OSC_777,
                title=title_s,
                body=body_s,
            ),
        )

    def _handle_osc_99(self, data: bytes, out_term: bytes) -> None:
        r"""Parse Kitty ``OSC 99 ; <metadata> ; <payload>`` desktop notifications.

        Supports ``i=`` identifiers, ``d=0``/``1`` multi-chunk reassembly
        bounded by :attr:`~libvt.config.Limits.max_pending_notifications` and
        :attr:`~libvt.config.Limits.max_notification_bytes`, ``e=1`` Base64
        decoding, ``p=title``/``body``/``?``/``close``/``alive``, and
        ``u=0``/``1``/``2`` urgency levels.

        References
        ----------
        - `Kitty Desktop Notification Protocol (OSC 99)
          <https://sw.kovidgoyal.net/kitty/desktop-notifications/>`__
        - `ghostty-org/ghostty kitty_desktop_notification.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/osc/parsers/kitty_desktop_notification.zig#L287-L335>`__

        Examples
        --------
        >>> from libvt.terminal import Terminal
        >>> term = Terminal(record_events=True)
        >>> term.feed(b"\x1b]99;i=n1:d=0:p=title;Hi\x1b\\")
        >>> term.feed(b"\x1b]99;i=n1:d=1:p=body;Ok\x1b\\")
        >>> ev = term.drain_events()[0]
        >>> (ev.notification_id, ev.title, ev.body)
        ('n1', 'Hi', 'Ok')
        """
        if not self._policy.allow_notifications:
            return
        sep = data.find(b";")
        if sep == -1 or not data[:sep].isascii():
            return
        meta_s = data[:sep].decode("ascii")
        payload_b = data[sep + 1 :]

        notif_id = ""
        done = True
        b64 = False
        ptype = "title"
        urgency: NotificationUrgency | None = None
        if meta_s:
            for item in meta_s.split(":"):
                eq = item.find("=")
                if eq == -1:
                    continue
                key = item[:eq]
                val = item[eq + 1 :]
                if key == "i":
                    if val and all(
                        "a" <= ch <= "z"
                        or "A" <= ch <= "Z"
                        or "0" <= ch <= "9"
                        or ch in "-_+."
                        for ch in val
                    ):
                        notif_id = val[:128]
                elif key == "d":
                    done = val != "0"
                elif key == "e":
                    b64 = val == "1"
                elif key == "p":
                    ptype = val or "unknown"
                elif key == "u":
                    if val == "0":
                        urgency = NotificationUrgency.LOW
                    elif val == "1":
                        urgency = NotificationUrgency.NORMAL
                    elif val == "2":
                        urgency = NotificationUrgency.HIGH

        if ptype == "?":
            if self._policy.allow_notification_queries:
                qid = notif_id or "0"
                reply = (
                    f"\x1b]99;i={qid}:p=?;p=title,body:a=focus:u=0,1,2".encode("ascii")
                    + out_term
                )
                self._emit_reply(reply)
            return

        if ptype in ("close", "alive"):
            self._pending_osc99.pop(notif_id, None)
            return

        max_nb = max(0, self._limits.max_notification_bytes)
        max_pend = max(0, self._limits.max_pending_notifications)
        entry = self._pending_osc99.get(notif_id)
        if entry is None:
            title_buf = bytearray()
            body_buf = bytearray()
            cur_urg = urgency if urgency is not None else NotificationUrgency.NORMAL
            used = 0
        else:
            title_buf, body_buf, prev_urg, used = entry
            cur_urg = urgency if urgency is not None else prev_urg

        rem = max(0, max_nb - used)
        if ptype in ("title", "body"):
            if b64:
                cleaned = payload_b.strip(b" \t\r\n")
                if len(cleaned) % 4 == 1:
                    return
                padded = cleaned + (b"=" * ((-len(cleaned)) % 4))
                try:
                    decoded_b = (
                        base64.b64decode(padded, validate=True) if rem > 0 else b""
                    )
                except binascii.Error:
                    return
            else:
                decoded_b = payload_b
            chunk_b = decoded_b[:rem]
            used += len(chunk_b)
            if ptype == "body":
                body_buf.extend(chunk_b)
            else:
                title_buf.extend(chunk_b)

        if not done:
            if max_pend > 0:
                if (
                    notif_id not in self._pending_osc99
                    and len(self._pending_osc99) >= max_pend
                ):
                    oldest_key = next(iter(self._pending_osc99))
                    self._pending_osc99.pop(oldest_key, None)
                self._pending_osc99[notif_id] = (title_buf, body_buf, cur_urg, used)
            return

        self._pending_osc99.pop(notif_id, None)
        title_s, title_used = self._cap_sanitized_bytes(title_buf, max_nb)
        body_s, _ = self._cap_sanitized_bytes(body_buf, max(0, max_nb - title_used))
        if not title_s and not body_s:
            return
        self._emit_event(
            Notification(
                source=NotificationSource.OSC_99,
                notification_id=sanitize_terminal_text(notif_id),
                title=title_s,
                body=body_s,
                urgency=cur_urg,
            ),
        )

    def _handle_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        self._interrupt_rep()
        out_term = b"\x07" if terminator == b"\x07" else b"\x1b\\"

        if code == 0:
            self._before_mutate()
            text = data.decode("utf-8", errors="replace")
            self._title = text
            self._icon_title = text
            self._emit_event(TitleChanged(title=text, target=TitleTarget.BOTH))
        elif code == 1:
            self._before_mutate()
            text = data.decode("utf-8", errors="replace")
            self._icon_title = text
            self._aux_revision += 1
            self._emit_event(TitleChanged(title=text, target=TitleTarget.ICON))
        elif code == 2:
            self._before_mutate()
            text = data.decode("utf-8", errors="replace")
            self._title = text
            self._emit_event(TitleChanged(title=text, target=TitleTarget.WINDOW))
        elif code == 4:
            if not data:
                return
            pos = 0
            n_data = len(data)
            while pos <= n_data:
                semi1 = data.find(b";", pos)
                if semi1 == -1:
                    break
                pal_idx = _parse_ascii_uint_bytes(data[pos:semi1], max_val=255)
                if pal_idx is None:
                    break
                semi2 = data.find(b";", semi1 + 1)
                if semi2 == -1:
                    spec_b = data[semi1 + 1 :]
                    pos = n_data + 1
                else:
                    spec_b = data[semi1 + 1 : semi2]
                    pos = semi2 + 1
                if spec_b == b"?":
                    if (
                        self._policy.emit_replies
                        and self._policy.allow_color_queries
                        and (
                            self._on_pty_write is not None
                            or len(self._replies) + 24 <= self._limits.max_reply_bytes
                        )
                    ):
                        rgb_val = self._effective_palette_entry(pal_idx)
                        reply = (f"\x1b]4;{pal_idx};{_format_osc_rgb(rgb_val)}").encode(
                            "ascii"
                        )
                        self._emit_reply(reply + out_term)
                    continue
                parsed_pal = _parse_osc_rgb(spec_b)
                if parsed_pal is None:
                    break
                if self._guest_palette.get(pal_idx) != parsed_pal:
                    self._before_mutate()
                    self._guest_palette[pal_idx] = parsed_pal
                    self._bump_appearance()
        elif code == 7:
            self._update_cwd(
                data.decode("utf-8", errors="replace"),
                source=CwdSource.OSC_7,
            )
        elif code == 8:
            text = data.decode("utf-8", errors="replace")
            sep = text.find(";")
            if sep == -1:
                return
            params_part = text[:sep]
            uri = text[sep + 1 :]
            self._before_mutate()
            if not uri:
                self._hyperlink = None
            else:
                link_id = ""
                for kv in params_part.split(":"):
                    if kv.startswith("id="):
                        link_id = kv[3:]
                        break
                self._hyperlink = Hyperlink(uri=uri, id=link_id)
            self._sync_pen_cache()
        elif code == 9:
            text = data.decode("utf-8", errors="replace")
            parts = text.split(";")
            if (
                len(parts) >= 2
                and parts[0] == "4"
                and parts[1]
                in (
                    "0",
                    "1",
                    "2",
                    "3",
                    "4",
                )
            ):
                sub = int(parts[1])
                self._before_mutate()
                prog = (
                    _parse_ascii_uint(parts[2], max_val=1_000)
                    if len(parts) >= 3
                    else None
                )
                changed, status = self._status_store.apply_osc_9_4(sub, prog)
                if changed:
                    self._aux_revision += 1
                    self._emit_event(ProgramStatusChanged(status=status, task_id=""))
            elif len(parts) >= 2 and parts[0] == "9":
                self._update_cwd(";".join(parts[1:]), source=CwdSource.OSC_9_9)
            elif (
                (len(parts) == 1 and parts[0] in ("5", "10", "12"))
                or (
                    len(parts) == 2
                    and parts[0] == "10"
                    and parts[1] in ("0", "1", "2", "3")
                )
                or (
                    len(parts) >= 2 and parts[0] in ("1", "2", "3", "6", "7", "8", "11")
                )
            ):
                return
            elif data and self._policy.allow_notifications:
                max_nb = max(0, self._limits.max_notification_bytes)
                body_s, _ = self._cap_sanitized_bytes(data, max_nb)
                if body_s:
                    self._emit_event(
                        Notification(
                            source=NotificationSource.OSC_9,
                            body=body_s,
                        ),
                    )
        elif code in (10, 11, 12):
            if not data:
                return
            cur_code = code
            pos = 0
            n_data = len(data)
            while cur_code <= 12 and pos <= n_data:
                semi = data.find(b";", pos)
                if semi == -1:
                    spec_b = data[pos:]
                    pos = n_data + 1
                else:
                    spec_b = data[pos:semi]
                    pos = semi + 1
                if spec_b == b"?":
                    if (
                        self._policy.emit_replies
                        and self._policy.allow_color_queries
                        and (
                            self._on_pty_write is not None
                            or len(self._replies) + 23 <= self._limits.max_reply_bytes
                        )
                    ):
                        cur_rgb = (
                            self._effective_fg_rgb()
                            if cur_code == 10
                            else (
                                self._effective_bg_rgb()
                                if cur_code == 11
                                else self._effective_cursor_rgb()
                            )
                        )
                        reply = (f"\x1b]{cur_code};{_format_osc_rgb(cur_rgb)}").encode(
                            "ascii"
                        )
                        self._emit_reply(reply + out_term)
                else:
                    parsed_rgb = _parse_osc_rgb(spec_b)
                    if parsed_rgb is None:
                        break
                    if cur_code == 10 and self._guest_fg_rgb != parsed_rgb:
                        self._before_mutate()
                        self._guest_fg_rgb = parsed_rgb
                        self._bump_appearance()
                    elif cur_code == 11 and self._guest_bg_rgb != parsed_rgb:
                        self._before_mutate()
                        self._guest_bg_rgb = parsed_rgb
                        self._bump_appearance()
                    elif cur_code == 12 and self._guest_cursor_rgb != parsed_rgb:
                        self._before_mutate()
                        self._guest_cursor_rgb = parsed_rgb
                        self._bump_appearance()
                cur_code += 1
        elif code == 99:
            self._handle_osc_99(data, out_term)
        elif code == 777:
            self._handle_osc_777(data)
        elif code == 104:
            if not self._guest_palette:
                return
            if not data:
                self._before_mutate()
                self._guest_palette.clear()
                self._bump_appearance()
                return
            saw_nonempty = False
            mutated_pal = False
            pos = 0
            n_data = len(data)
            while pos <= n_data:
                semi = data.find(b";", pos)
                if semi == -1:
                    tok = data[pos:]
                    pos = n_data + 1
                else:
                    tok = data[pos:semi]
                    pos = semi + 1
                if not tok:
                    continue
                saw_nonempty = True
                pal_idx = _parse_ascii_uint_bytes(tok, max_val=255)
                if pal_idx is not None and pal_idx in self._guest_palette:
                    if not mutated_pal:
                        self._before_mutate()
                        mutated_pal = True
                    self._guest_palette.pop(pal_idx, None)
            if not saw_nonempty and self._guest_palette:
                self._before_mutate()
                self._guest_palette.clear()
                mutated_pal = True
            if mutated_pal:
                self._bump_appearance()
        elif code == 110:
            if not data and self._guest_fg_rgb is not None:
                self._before_mutate()
                self._guest_fg_rgb = None
                self._bump_appearance()
        elif code == 111:
            if not data and self._guest_bg_rgb is not None:
                self._before_mutate()
                self._guest_bg_rgb = None
                self._bump_appearance()
        elif code == 112:
            if not data and self._guest_cursor_rgb is not None:
                self._before_mutate()
                self._guest_cursor_rgb = None
                self._bump_appearance()
        elif code == 52:
            semi = data.find(b";")
            if semi == -1:
                return
            sel = _parse_osc52_selection(data[:semi])
            if sel is None:
                return
            body = data[semi + 1 :]
            if body == b"?":
                if self._policy.clipboard_read == ClipboardReadPolicy.EMIT_EVENT:
                    self._emit_event(ClipboardReadRequested(selection=sel))
                return
            if self._policy.allow_clipboard_write:
                try:
                    raw_clip = base64.b64decode(body, validate=False)
                    clip_text = raw_clip.decode("utf-8", errors="replace")
                except (binascii.Error, ValueError):
                    return
                self._emit_event(ClipboardWrite(selection=sel, text=clip_text))
        elif code == 133:
            text = data.decode("utf-8", errors="replace")
            parts = text.split(";")
            raw_kind = parts[0][:1] if parts and parts[0] else ""
            if raw_kind in ("A", "B", "C", "D"):
                kind = PromptKind(raw_kind)
                exit_code: int | None = None
                is_continuation = any(
                    p.strip() in ("k=c", "k=s", "k=r") for p in parts[1:]
                )
                if kind == PromptKind.COMMAND_FINISHED and len(parts) >= 2:
                    exit_code = _parse_ascii_int(
                        parts[1],
                        min_val=-2_147_483_648,
                        max_val=2_147_483_647,
                    )
                self._record_prompt_mark(
                    kind,
                    osc_code=133,
                    exit_code=exit_code,
                    is_continuation=is_continuation,
                )
        elif code == 633:
            text = data.decode("utf-8", errors="replace")
            subcmd, sep0, rest = text.partition(";")
            if subcmd in ("A", "B", "C", "D"):
                parts = text.split(";")
                kind = PromptKind(subcmd)
                exit_code_633: int | None = None
                is_cont_633 = any(p.strip() in ("k=c", "k=s", "k=r") for p in parts[1:])
                if kind == PromptKind.COMMAND_FINISHED and len(parts) >= 2:
                    exit_code_633 = _parse_ascii_int(
                        parts[1],
                        min_val=-2_147_483_648,
                        max_val=2_147_483_647,
                    )
                self._record_prompt_mark(
                    kind,
                    osc_code=633,
                    exit_code=exit_code_633,
                    is_continuation=is_cont_633,
                )
            elif subcmd == "E" and sep0:
                cmd_raw, sep_n, nonce_raw = rest.partition(";")
                command = _unescape_osc_633(cmd_raw)
                nonce = _unescape_osc_633(nonce_raw) if sep_n and nonce_raw else None
                self._emit_event(ShellCommandReported(command=command, nonce=nonce))
            elif subcmd == "P" and sep0:
                prop_field, _, _ = rest.partition(";")
                prop_k_raw, sep_eq, prop_v_raw = prop_field.partition("=")
                prop_k = _unescape_osc_633(prop_k_raw)
                if sep_eq and prop_k:
                    prop_v = _unescape_osc_633(prop_v_raw)
                    if prop_k == "Cwd":
                        self._update_cwd(prop_v, source=CwdSource.OSC_633_P)
                    else:
                        self._emit_event(
                            ShellPropertyChanged(name=prop_k, value=prop_v)
                        )
        elif code == 7501:
            if data == b"?":
                cap = self._profile.identity.osc_7501_capabilities
                if self._policy.allow_program_status_query and cap:
                    self._emit_reply(f"\x1b]7501;{cap}".encode("ascii") + out_term)
                return
            self._before_mutate()
            changed, rec = self._status_store.apply_osc_7501(data)
            if changed:
                self._aux_revision += 1
                tid = rec.id if rec is not None else ""
                self._emit_event(ProgramStatusChanged(status=rec, task_id=tid))
        else:
            self._unhandled("osc", f"OSC {code}")

    def _handle_decrqss(self, req: bytes) -> None:
        scr = self._screens.active
        if req == b"m":
            sgr_body = _style_to_sgr(self._style)[2:]  # strip leading ESC [
            self._emit_reply(f"\x1bP1$r{sgr_body}\x1b\\".encode("ascii"))
        elif req == b"r":
            sr = scr.scroll_region
            self._emit_reply(
                f"\x1bP1$r{sr.top + 1};{sr.bottom + 1}r\x1b\\".encode("ascii"),
            )
        elif req == b"s" and self._modes.is_set(Mode.DECLRMM):
            sr = scr.scroll_region
            self._emit_reply(
                f"\x1bP1$r{sr.left + 1};{sr.right + 1}s\x1b\\".encode("ascii"),
            )
        elif req == b" q":
            shape_map = {
                (CursorShape.BLOCK, True): 1,
                (CursorShape.BLOCK, False): 2,
                (CursorShape.UNDERLINE, True): 3,
                (CursorShape.UNDERLINE, False): 4,
                (CursorShape.BAR, True): 5,
                (CursorShape.BAR, False): 6,
            }
            code = shape_map[(scr._cur_shape, scr._cur_blinking)]
            self._emit_reply(f"\x1bP1$r{code} q\x1b\\".encode("ascii"))
        elif req == b'"q':
            code = 1 if self._protected else 0
            self._emit_reply(f'\x1bP1$r{code}"q\x1b\\'.encode("ascii"))
        else:
            self._emit_reply(b"\x1bP0$r\x1b\\")

    def _handle_xtgettcap(self, data: bytes) -> None:
        for hex_name in data.split(b";"):
            if not hex_name:
                continue
            try:
                cap_name = bytes.fromhex(hex_name.decode("ascii")).decode("ascii")
            except ValueError:
                self._emit_reply(b"\x1bP0+r\x1b\\")
                continue
            if cap_name in _TERMINFO_CAPS:
                val = _TERMINFO_CAPS[cap_name]
                enc_k = _hex_encode(cap_name)
                if val:
                    enc_v = _hex_encode(val)
                    self._emit_reply(f"\x1bP1+r{enc_k}={enc_v}\x1b\\".encode("ascii"))
                else:
                    self._emit_reply(f"\x1bP1+r{enc_k}\x1b\\".encode("ascii"))
            else:
                self._emit_reply(b"\x1bP0+r\x1b\\")

    def _handle_dcs(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        self._interrupt_rep()
        # DECRQSS: DCS $ q <req> ST
        if prefix == 0 and intermediates == b"$" and final == ord("q"):
            if self._profile.queries.decrqss_enabled:
                self._handle_decrqss(data)
            return

        # XTGETTCAP: DCS + q <hex-names> ST
        if prefix == 0 and intermediates == b"+" and final == ord("q"):
            if self._profile.queries.xtgettcap_enabled:
                self._handle_xtgettcap(data)
            return

        # tmux passthrough: DCS tmux; ESC ESC ... ST (final='t', data=b"mux;...")
        if (
            prefix == 0
            and not intermediates
            and not params.values
            and final == ord("t")
            and data.startswith(b"mux;")
        ):
            unwrapped = bytes(memoryview(data)[4:])
            if self._record_events or self._on_event is not None:
                self._emit_event(Passthrough(data=unwrapped))
            if self._policy.allow_passthrough and self._passthrough_depth < 2:
                if self._passthrough_depth == 0:
                    if self._passthrough_parser is None:
                        self._passthrough_parser = Parser(
                            encoding=self._parser.encoding,
                            allow_encoding_switch=self._profile.screen.allow_encoding_switch,
                            tmux_window_rename=self._profile.screen.allow_esc_k_title,
                            abort_dispatch_osc=self._policy.abort_dispatch_osc,
                            limits=self._limits,
                        )
                    inner_parser = self._passthrough_parser
                else:
                    inner_parser = Parser(
                        encoding=self._parser.encoding,
                        allow_encoding_switch=self._profile.screen.allow_encoding_switch,
                        tmux_window_rename=self._profile.screen.allow_esc_k_title,
                        abort_dispatch_osc=self._policy.abort_dispatch_osc,
                        limits=self._limits,
                    )
                self._passthrough_depth += 1
                try:
                    inner_parser.feed_to(unwrapped, self._sink)
                finally:
                    self._passthrough_depth -= 1
            return

        # SIXEL: DCS Ps... q <sixel> ST
        if prefix == 0 and not intermediates and final == ord("q"):
            scr = self._screens.active
            orig_row, orig_col = scr._cur_row, scr._cur_col
            if self._policy.track_graphics:
                self._before_mutate()
                decsdm = self._modes.is_set(Mode.DECSDM)
                anchor_r = 0 if decsdm else orig_row
                anchor_c = 0 if decsdm else orig_col
                gfx = scr.ensure_graphics()
                prepared = gfx.prepare_sixel(
                    data,
                    col=anchor_c,
                    screen_cols=scr.cols,
                    cell_width_px=self._profile.screen.cell_width_px,
                    cell_height_px=self._profile.screen.cell_height_px,
                )
                if prepared is not None:
                    w_px, h_px, s_rows, s_cols = prepared
                    pre_scrolled = scr._scrolled_total
                    top, bottom, left, right = self._effective_margins(scr)
                    in_margins = top <= orig_row <= bottom and left <= orig_col <= right
                    if decsdm:
                        post_r = anchor_r
                        eff_rows = max(1, min(s_rows, scr.rows - anchor_r))
                        min_sixel_abs = 0
                    else:
                        post_r = self._advance_rows(scr, s_rows, final_col=0)
                        eff_rows = min(s_rows, max(1, scr.rows - post_r))
                        if in_margins and top > 0:
                            min_sixel_abs = scr._scrolled_total + top
                        elif scr._scrolled_total == pre_scrolled:
                            min_sixel_abs = scr._scrolled_total + (
                                top if in_margins else 0
                            )
                        else:
                            min_sixel_abs = scr._scrolled_total - len(scr._history)
                    gfx.commit_sixel(
                        payload_len=len(data),
                        width_px=w_px,
                        height_px=h_px,
                        row=post_r,
                        col=anchor_c,
                        rows=eff_rows,
                        cols=s_cols,
                        scrolled_total=scr._scrolled_total,
                        min_abs=min_sixel_abs,
                    )
            if self._record_events or self._on_event is not None:
                self._emit_event(
                    SixelGraphic(
                        data=SixelData(
                            row=orig_row,
                            col=orig_col,
                            params=params.values,
                            payload=data,
                        ),
                    ),
                )
            return

        inter_s = intermediates.decode("ascii", errors="replace")
        self._unhandled("dcs", f"DCS {inter_s}{chr(final)}")

    def _handle_apc(self, data: bytes) -> None:
        self._interrupt_rep()
        if data.startswith(b"G"):
            scr = self._screens.active
            orig_row, orig_col = scr._cur_row, scr._cur_col
            need_parse = (
                self._policy.track_graphics
                or self._record_events
                or self._on_event is not None
            )
            if need_parse:
                body = data[1:]
                sep = body.find(b";")
                ctrl_bytes = body if sep == -1 else body[:sep]
                payload = b"" if sep == -1 else body[sep + 1 :]
                control: dict[str, str] = {}
                for pair in ctrl_bytes.decode("ascii", errors="ignore").split(","):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        control[k] = v
                if self._policy.track_graphics:
                    self._before_mutate()
                    top, bottom, left, right = self._effective_margins(scr)
                    in_margins = top <= orig_row <= bottom and left <= orig_col <= right

                    def _advance_kitty(p_rows: int, p_cols: int) -> int:
                        target_x = orig_col + p_cols
                        wraps = target_x >= scr.cols
                        lf_count = max(0, p_rows - 1) + (1 if wraps else 0)
                        final_c = 0 if wraps else target_x
                        return self._advance_rows(scr, lf_count, final_col=final_c)

                    reply = scr.ensure_graphics().handle_kitty(
                        control,
                        payload,
                        cursor_row=orig_row,
                        cursor_col=orig_col,
                        screen_rows=scr.rows,
                        screen_cols=scr.cols,
                        scrolled_total_getter=lambda: scr._scrolled_total,
                        scrolled_total=scr._scrolled_total,
                        cell_width_px=self._profile.screen.cell_width_px,
                        cell_height_px=self._profile.screen.cell_height_px,
                        min_row=(top if in_margins else 0),
                        advance_cursor=_advance_kitty,
                    )
                    if reply is not None:
                        self._emit_reply(reply)
                if self._record_events or self._on_event is not None:
                    self._emit_event(
                        KittyGraphic(
                            command=KittyCommand(
                                row=orig_row,
                                col=orig_col,
                                control=control,
                                payload=payload,
                            ),
                        ),
                    )
            return
        self._unhandled("apc", f"APC len={len(data)}")


def render(
    data: collections.abc.Buffer | str,
    /,
    *,
    rows: int = 24,
    cols: int = 80,
    profile: Profile = DEFAULT_PROFILE,
    newline_mode: bool = False,
    unwrap: bool = False,
) -> str:
    r"""Emulate *data* on a fresh ``(rows, cols)`` terminal and return screen text.

    Parameters
    ----------
    data : collections.abc.Buffer | str
        Raw VT byte stream or UTF-8 string to feed.
    rows : int
        Screen height in rows.
    cols : int
        Screen width in columns.
    profile : Profile
        Compatibility profile governing emulation quirks.
    newline_mode : bool
        When ``True``, enable ANSI ``LNM`` (``LF`` implies ``CR``).
    unwrap : bool
        When ``True``, return :attr:`Terminal.unwrapped_text` with soft-wrapped
        rows joined instead of :attr:`Terminal.text`.

    Returns
    -------
    str
        Rendered visible text with trailing blank rows omitted.

    Examples
    --------
    >>> import libvt
    >>> libvt.render(b"loading 10%\r\x1b[2Kloading 100%", rows=1, cols=20)
    'loading 100%'
    >>> libvt.render(b"hello world", rows=2, cols=8, unwrap=True)
    'hello world'
    """
    term = Terminal(
        rows=rows,
        cols=cols,
        scrollback=0,
        profile=profile,
        newline_mode=newline_mode,
    )
    if isinstance(data, str):
        term.feed_str(data)
    else:
        term.feed(data)
    return term.unwrapped_text if unwrap else term.text


class _StripSink:
    __slots__ = ("parts",)

    def __init__(self) -> None:
        self.parts: list[str] = []

    def on_print(self, text: str) -> None:
        self.parts.append(text)

    def on_execute(self, byte: int) -> None:
        if byte == 0x0A:
            self.parts.append("\n")
        elif byte == 0x09:
            self.parts.append("\t")

    def on_esc(self, intermediates: bytes, final: int) -> None:
        pass

    def on_csi(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
    ) -> None:
        pass

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        pass

    def on_dcs(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        pass

    def on_apc(self, data: bytes) -> None:
        pass


def strip(data: collections.abc.Buffer | str, /) -> str:
    r"""Strip VT escape, CSI, OSC, DCS, and APC sequences, keeping plain text.

    Unlike :func:`render`, ``strip()`` removes control sequences without
    applying cursor movements or line erasures.

    Examples
    --------
    >>> import libvt
    >>> libvt.strip("\x1b[1;32mPASS\x1b[0m\n")
    'PASS\n'
    """
    raw = data.encode("utf-8") if isinstance(data, str) else data
    sink = _StripSink()
    Parser().feed_to(raw, sink)
    return "".join(sink.parts)


__all__ = [
    "FlightRecorder",
    "Formatter",
    "OutputFormat",
    "ResyncReason",
    "ScreenDelta",
    "Snapshot",
    "StepResult",
    "StopOn",
    "SyncToken",
    "SyncView",
    "Terminal",
    "render",
    "strip",
]
