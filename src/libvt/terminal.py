"""Virtual terminal emulator, immutable snapshots, and output formatters."""

from __future__ import annotations

import collections
import collections.abc
import dataclasses
import encodings.cp437
import enum
import functools
import itertools
import os
import re
import typing as t
import urllib.parse
from dataclasses import dataclass

from libvt._grid import (
    _PEN_BASE_MASK,
    _PEN_BG_MASK,
    _CellExt,
    make_cell_ext,
    pack_pen_base,
    raw_width_bits,
)
from libvt._ucd import (
    CLUSTER_NONE,
    GCB_PREPEND,
    SAFE_NARROW_BMP_RE,
    WidthRole,
    char_width,
    init_cluster_state,
    sanitize_terminal_text,
    step_cluster,
    ucd_lookup,
)
from libvt._util import _byte_view
from libvt._vt_dispatch import (
    _cap_sanitized_bytes,
    handle_csi,
    handle_dcs,
    handle_esc,
    handle_osc,
)
from libvt.config import (
    DEFAULT_LIMITS,
    DEFAULT_OSC7_HOSTS,
    DEFAULT_POLICY,
    DEFAULT_PROFILE,
    Charset,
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
    SixelGraphic,
    TitleChanged,
    TitleTarget,
    UnhandledSequence,
    WorkingDirectoryChanged,
)
from libvt.exc import ProtocolError
from libvt.format import Formatter, OutputFormat, _VtPen
from libvt.input import InputEvent, KittyKeyboardFlags, encode_input
from libvt.modes import (
    ALT_SCREEN_MODES,
    DEC_PRIVATE_MASK,
    TRANSIENT_SNAPSHOT_MODES,
    Mode,
    ModeState,
    is_private_mode_supported,
)
from libvt.parser import (
    CsiParams,
    Parser,
    ParserEncoding,
    ParserState,
)
from libvt.recorder import CompositeRecorder, FlightRecorder, TerminalRecorder
from libvt.screen import Screen, ScreenSet, ScrollRegion
from libvt.snapshot import (
    CellSpan,
    ResyncReason,
    ScreenDelta,
    Snapshot,
    SnapshotDict,
    SyncToken,
    SyncView,
    _make_snapshot,
    _make_sync_token,
    _SavedCursor,
    _SyncState,
)
from libvt.status import ProgramStatus, ProgramStatusStore
from libvt.style import (
    DEFAULT_STYLE,
    Appearance,
    Hyperlink,
    IndexedColor,
    Style,
    _resolve_color_rgb,
)
from libvt.views import Cell, Cursor, CursorShape, RegionView, RowView

if t.TYPE_CHECKING:
    from libvt.graphics import ImageMeta, ImagePlacement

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
        handle_esc(self._term, intermediates, final)

    def on_csi(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
    ) -> None:
        handle_csi(self._term, prefix, params, intermediates, final)

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        handle_osc(self._term, code, data, terminator)

    def on_dcs(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        handle_dcs(self._term, prefix, params, intermediates, final, data)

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

    __slots__ = (
        "_active_recorder",
        "_appearance_revision",
        "_aux_revision",
        "_cached_appearance",
        "_cached_row_gen",
        "_cached_snapshot",
        "_cell_ext",
        "_cluster_len",
        "_cluster_state",
        "_committed_generation",
        "_cwd",
        "_cwd_uri",
        "_docs_utf8_active",
        "_encoding",
        "_epoch",
        "_event_bytes",
        "_events",
        "_g_sets",
        "_generation",
        "_gl",
        "_guest_bg_rgb",
        "_guest_cursor_rgb",
        "_guest_fg_rgb",
        "_guest_palette",
        "_has_alt_saved",
        "_held_snapshot",
        "_held_sync_token",
        "_host_bg_rgb",
        "_host_cursor_rgb",
        "_host_fg_rgb",
        "_host_palette",
        "_host_scheme",
        "_hyperlink",
        "_icon_title",
        "_icon_title_stack",
        "_last_printed",
        "_last_printed_pos",
        "_last_prompt_osc_code",
        "_last_prompt_zone",
        "_limits",
        "_modes",
        "_newline_mode",
        "_on_event",
        "_on_pty_write",
        "_on_reply_queued",
        "_parser",
        "_passthrough_depth",
        "_passthrough_parser",
        "_pen_word",
        "_pending_osc99",
        "_pending_prepend",
        "_policy",
        "_profile",
        "_prompt_zones",
        "_protected",
        "_record_events",
        "_recorder",
        "_replies",
        "_saved_alt",
        "_saved_decsc",
        "_saved_docs_charset",
        "_saved_primary",
        "_saved_private_modes",
        "_screens",
        "_sgr_memo",
        "_single_shift",
        "_sink",
        "_sixel_color_registers",
        "_sixel_geometry_px",
        "_status_store",
        "_step_event",
        "_style",
        "_sync_generation",
        "_sync_hold_pending",
        "_terminal_id",
        "_title",
        "_title_stack",
        "_window_name",
    )

    _REPLACE_TRANSFERRED_SLOTS: t.ClassVar[frozenset[str]] = frozenset(
        {
            "_cell_ext",
            "_cluster_len",
            "_cluster_state",
            "_cwd",
            "_cwd_uri",
            "_docs_utf8_active",
            "_g_sets",
            "_gl",
            "_guest_bg_rgb",
            "_guest_cursor_rgb",
            "_guest_fg_rgb",
            "_guest_palette",
            "_has_alt_saved",
            "_hyperlink",
            "_icon_title",
            "_icon_title_stack",
            "_last_printed",
            "_last_printed_pos",
            "_last_prompt_osc_code",
            "_last_prompt_zone",
            "_modes",
            "_parser",
            "_passthrough_parser",
            "_pen_word",
            "_pending_osc99",
            "_pending_prepend",
            "_prompt_zones",
            "_protected",
            "_saved_alt",
            "_saved_decsc",
            "_saved_docs_charset",
            "_saved_primary",
            "_saved_private_modes",
            "_screens",
            "_single_shift",
            "_sixel_color_registers",
            "_sixel_geometry_px",
            "_status_store",
            "_style",
            "_sync_hold_pending",
            "_title",
            "_title_stack",
            "_window_name",
        },
    )

    _REPLACE_PRESERVED_SLOTS: t.ClassVar[frozenset[str]] = frozenset(
        {
            "_active_recorder",
            "_encoding",
            "_event_bytes",
            "_events",
            "_host_bg_rgb",
            "_host_cursor_rgb",
            "_host_fg_rgb",
            "_host_palette",
            "_host_scheme",
            "_limits",
            "_newline_mode",
            "_on_event",
            "_on_pty_write",
            "_on_reply_queued",
            "_passthrough_depth",
            "_policy",
            "_profile",
            "_record_events",
            "_recorder",
            "_replies",
            "_sgr_memo",
            "_sink",
            "_terminal_id",
        },
    )

    _REPLACE_RESET_SLOTS: t.ClassVar[frozenset[str]] = frozenset(
        {
            "_appearance_revision",
            "_aux_revision",
            "_cached_appearance",
            "_cached_row_gen",
            "_cached_snapshot",
            "_committed_generation",
            "_epoch",
            "_generation",
            "_held_snapshot",
            "_held_sync_token",
            "_step_event",
            "_sync_generation",
        },
    )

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
        recorder: TerminalRecorder | None = None,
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
        self._active_recorder = recorder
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
    def recorder(self) -> TerminalRecorder | None:
        """Return attached :class:`~libvt.recorder.TerminalRecorder`, if any."""
        return self._recorder

    def _attach_recorder(self, recorder: TerminalRecorder) -> None:
        """Attach an auxiliary recorder without altering :attr:`recorder`."""
        if self._active_recorder is None:
            self._active_recorder = recorder
        else:
            self._active_recorder = CompositeRecorder(self._active_recorder, recorder)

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
        """Return sealed scrollback :class:`~libvt.views.RowView` lines."""
        return self._screens.primary.history

    @property
    def cursor(self) -> Cursor:
        """Return current zero-based :class:`~libvt.views.Cursor`."""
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
        with _byte_view(data) as mv:
            payload = mv.tobytes()
        if not payload:
            return
        if self._on_pty_write is not None:
            self._on_pty_write(payload)
            return
        if len(self._replies) + len(payload) <= self._limits.max_reply_bytes:
            self._replies.extend(payload)
            if self._on_reply_queued is not None:
                self._on_reply_queued()

    def _attach_reply_sink(
        self,
        callback: collections.abc.Callable[[], None],
    ) -> collections.abc.Callable[[], None]:
        """Attach *callback* if unset and return an idempotent ownership-safe detach."""
        if self._on_reply_queued is None:
            self._on_reply_queued = callback

        def _detach() -> None:
            if self._on_reply_queued == callback:
                self._on_reply_queued = None

        return _detach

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
        return self._pen_word & _PEN_BG_MASK, None

    def replace_from(self, other: Terminal) -> None:
        r"""Replace emulated screen, mode, parser, and guest state from *other*.

        Preserves host identity and wiring (``_terminal_id``, callbacks,
        ``recorder``, host theme, policy, and limits) while transferring live
        emulated state from donor *other* in place and advancing the sync epoch
        so existing :class:`SyncToken` consumers receive
        :attr:`ResyncReason.EPOCH_CHANGED`.

        Ownership of *other*'s internal screen buffers and parser transfers to
        ``self``; do not continue mutating *other* afterwards.

        Parameters
        ----------
        other : Terminal
            Donor terminal whose emulated guest state replaces ``self``.

        Raises
        ------
        TypeError
            If *other* is not a :class:`Terminal`.

        Examples
        --------
        >>> from libvt.terminal import ResyncReason, Terminal
        >>> dst = Terminal(rows=2, cols=10)
        >>> dst.feed(b"\x1b]10;#ff0000\x07old")
        >>> tok = dst.sync_token()
        >>> src = Terminal(rows=2, cols=10)
        >>> src.feed(b"fresh")
        >>> dst.replace_from(src)
        >>> dst.lines[0], dst.changes_since(tok).resync_reason
        ('fresh', <ResyncReason.EPOCH_CHANGED: 'epoch_changed'>)
        """
        if not isinstance(other, Terminal):
            msg = f"other must be Terminal, got {type(other).__name__}"
            raise TypeError(msg)
        if other is self:
            return
        self._screens = other._screens
        self._screens._on_mutate = self._on_screen_mutate
        self._screens.primary._on_mutate = functools.partial(
            self._on_screen_mutate, screen=self._screens.primary
        )
        self._screens.alternate._on_mutate = functools.partial(
            self._on_screen_mutate, screen=self._screens.alternate
        )
        self._modes._enabled = set(other._modes._enabled)
        self._parser = other._parser
        self._docs_utf8_active = other._docs_utf8_active
        self._saved_docs_charset = other._saved_docs_charset
        self._passthrough_parser = other._passthrough_parser
        self._style = other._style
        self._protected = other._protected
        self._hyperlink = other._hyperlink
        self._sync_pen_cache()
        self._g_sets = list(other._g_sets)
        self._gl = other._gl
        self._single_shift = other._single_shift
        self._saved_primary = other._saved_primary
        self._saved_alt = other._saved_alt
        self._saved_decsc = other._saved_decsc
        self._saved_private_modes = dict(other._saved_private_modes)
        self._has_alt_saved = other._has_alt_saved
        self._last_printed = other._last_printed
        self._last_printed_pos = other._last_printed_pos
        self._cluster_state = other._cluster_state
        self._cluster_len = other._cluster_len
        self._pending_prepend = other._pending_prepend
        self._title = other._title
        self._icon_title = other._icon_title
        self._window_name = other._window_name
        self._title_stack = list(other._title_stack)
        self._icon_title_stack = list(other._icon_title_stack)
        self._cwd = other._cwd
        self._cwd_uri = other._cwd_uri
        self._prompt_zones.clear()
        self._prompt_zones.extend(other._prompt_zones)
        self._last_prompt_osc_code = other._last_prompt_osc_code
        self._last_prompt_zone = other._last_prompt_zone
        self._guest_fg_rgb = other._guest_fg_rgb
        self._guest_bg_rgb = other._guest_bg_rgb
        self._guest_cursor_rgb = other._guest_cursor_rgb
        self._guest_palette = dict(other._guest_palette)
        self._sixel_color_registers = other._sixel_color_registers
        self._sixel_geometry_px = other._sixel_geometry_px
        self._status_store._records = dict(other._status_store._records)
        self._status_store._native_7501_seen = other._status_store._native_7501_seen
        self._pending_osc99 = {
            k: (bytearray(t_b), bytearray(b_b), urg, used)
            for k, (t_b, b_b, urg, used) in other._pending_osc99.items()
        }
        self._sync_hold_pending = other._sync_hold_pending or other.synchronized
        self._held_snapshot = None
        self._held_sync_token = None
        if other.synchronized:
            self._sync_generation += 1
        self._step_event = StopOn.NONE
        self._cached_appearance = None
        self._cached_snapshot = None
        self._cached_row_gen = -1
        self._appearance_revision += 1
        self._aux_revision += 1
        self._epoch += 1
        self._generation += 1
        self._committed_generation += 1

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
        if self._active_recorder is not None:
            self._active_recorder.on_resize(rows, cols, eff_reflow)
        self._resize_internal(rows=rows, cols=cols, reflow=eff_reflow)

    def _resize_internal(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool,
    ) -> None:
        self._before_mutate()
        old_zones = tuple(self._prompt_zones)
        zone_pins = tuple((z.abs_row, z.col) for z in old_zones)
        remapped_pins = self._screens._resize_with_pins(
            rows=rows,
            cols=cols,
            reflow=reflow,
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
            enabled or mode in (Mode.DECSC_1048, Mode.MOUSE_SGR_PIXELS)
        ) and not is_private_mode_supported(mode, self._profile):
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
        with _byte_view(data) as mv:
            if not mv:
                return
            if self._active_recorder is not None:
                self._active_recorder.on_feed(mv)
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
        with _byte_view(data) as mv:
            return self._feed_until_mv(mv, offset=offset, stop=stop)

    def _feed_until_mv(
        self,
        mv: memoryview,
        *,
        offset: int,
        stop: StopOn,
    ) -> StepResult:
        n = len(mv)
        if offset < 0 or offset > n:
            msg = f"offset {offset} out of range for buffer of length {n}"
            raise ValueError(msg)
        idx = offset
        consumed = offset
        try:
            while idx < n:
                self._step_event = StopOn.NONE
                state = self._parser.state

                # Bulk-advance GROUND printable ASCII when StopOn.GROUND is unset.
                if (
                    state == ParserState.GROUND
                    and not self._parser.utf8_pending
                    and not (stop & StopOn.GROUND)
                ):
                    ascii_m = _PRINT_ASCII_RE.match(mv, idx)
                    if ascii_m is not None:
                        end = ascii_m.end()
                        with mv[idx:end] as span:
                            consumed = end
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
                        with mv[idx:end] as span:
                            consumed = end
                            self._parser.feed_to(span, self._sink)
                        idx = end
                        self._generation += 1
                        continue

                with mv[idx : idx + 1] as one:
                    consumed = idx + 1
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
        finally:
            if consumed > offset and self._active_recorder is not None:
                with mv[offset:consumed] as rec_span:
                    self._active_recorder.on_feed(rec_span)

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
        handle_esc(self, intermediates, final)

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
        return is_private_mode_supported(mode, self._profile)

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
            self._resize_internal(rows=self.rows, cols=target_cols, reflow=False)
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

        if private and not is_private_mode_supported(mode, self._profile):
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
        handle_csi(self, prefix, params, intermediates, final)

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
        return _cap_sanitized_bytes(raw, max_bytes)

    def _handle_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        handle_osc(self, code, data, terminator)

    def _handle_dcs(
        self,
        prefix: int,
        params: CsiParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        handle_dcs(self, prefix, params, intermediates, final, data)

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
    "CellSpan",
    "FlightRecorder",
    "Formatter",
    "OutputFormat",
    "ResyncReason",
    "ScreenDelta",
    "Snapshot",
    "SnapshotDict",
    "StepResult",
    "StopOn",
    "SyncToken",
    "SyncView",
    "Terminal",
    "TerminalRecorder",
    "render",
    "strip",
]
