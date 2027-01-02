"""Clockless emulator with explicit working inspection and publication."""

from __future__ import annotations

import base64
import binascii
import dataclasses
import enum
import itertools
import re
import threading
import types
import typing as t
import weakref
import zlib
from collections import abc
from dataclasses import dataclass

from . import _clipboard, _implementation, _notifications, _short_repr, events, parser
from ._buffers import wire_bytes
from .config import (
    _DEFAULT_CONFIG,
    RGB,
    ColorScheme,
    Config,
    Limits,
    Theme,
    _count,
    _ReplayLimits,
)
from .errors import LimitExceeded, ProtocolError, RequestExpired
from .frame import (
    Appearance,
    Cell,
    CellPixels,
    Changes,
    Command,
    CommandOutput,
    Cursor,
    CursorShape,
    Frame,
    Position,
    Rect,
    Revision,
    Row,
    Shell,
    Size,
    StatusMap,
    _SourceScope,
    changes,
)
from .graphics import (
    _KITTY_IDENTIFIERS,
    _MAX_IDENTIFIER,
    GraphicsProtocol,
    Placement,
    _anchored,
    _crop,
    _encoded_charge,
    _identifier,
    _image,
    _ImageLimitError,
    _integer,
    _pending_charge,
    _TransferBudget,
    scan_sixel_geometry,
)
from .grid import Grid, _same_origins, _same_row_objects, geometry
from .host import ReportedDirectory, _shell_bytes, reported
from .input import InputEvent, InputState, encode
from .modes import _ANSI_INSERT, _ANSI_NEWLINE, _WIRE_MODES, DecMode, ModeSet
from .observation import Observer, Publications, View
from .recorder import _passive_recorder
from .status import ProgramStatus, StatusState, _report
from .style import Hyperlink, Style, sgr, wire
from .unicode import width as glyph_width

if t.TYPE_CHECKING:
    from .contrib._native_engine import NativeBinding, _Engine
    from .recorder import TerminalRecorder
    from .recording import Checkpoint, Recording

_IDS = itertools.count(1)
_TERMCAPS = {
    b"Co": b"256",
    b"colors": b"256",
    b"RGB": b"8/8/8",
    b"Tc": None,
    b"Smulx": b"\x1b[4:%p1%dm",
    b"Setulc": b"\x1b[58:2::%p1%{65536}%/%d:%p1%{256}%/%{255}%&%d:%p1%{255}%&%dm",
    b"Sync": b"\x1b[?2026%?%p1%{1}%-%tl%eh%;",
}
_MOUSE_TRACKING = frozenset(
    (
        DecMode.X10_MOUSE,
        DecMode.MOUSE_BUTTON,
        DecMode.BUTTON_MOTION,
        DecMode.ANY_MOTION,
    )
)
_MOUSE_ENCODING = frozenset(
    (
        DecMode.UTF8_MOUSE,
        DecMode.SGR_MOUSE,
        DecMode.URXVT_MOUSE,
        DecMode.PIXEL_MOUSE,
    )
)
_ALTERNATE_MODES = frozenset((DecMode.ALT_SCREEN, DecMode.ALT_CLEAR, DecMode.ALT_SAVE))
_SUPPORTED_MODES = frozenset(DecMode) | set(_WIRE_MODES[""].values())
_DEC = dict(
    zip(
        map(chr, range(0x5F, 0x7F)),
        " ◆▒␉␌␍␊°±␤␋┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·",
        strict=True,
    )
)


class Boundary(enum.IntFlag):
    """Conditions that can stop incremental ingestion at a semantic boundary."""

    GROUND = 1
    SYNC_START = 2
    SYNC_END = 4
    PROMPT_MARK = 8
    STATUS = 16


@dataclass(frozen=True, slots=True)
class Step:
    """Consumed byte count, matched conditions and end-of-input indicator."""

    offset: int
    matched: Boundary
    at_end: bool


@dataclass(frozen=True, slots=True)
class HoldToken:
    """Identifies one synchronized display interval on its owning source."""

    source: int
    epoch: int
    serial: int
    _scope: _SourceScope | None = dataclasses.field(
        default=None, repr=False, kw_only=True
    )


@dataclass(frozen=True, slots=True)
class _Resize:
    primary: Grid
    alternate: Grid
    pixels: CellPixels | None
    reflow: bool


@dataclass(frozen=True, slots=True)
class _ShellRun:
    text: str | None
    primary: bool
    line: int
    col: int
    begin: int
    other_begin: int


def _shell_value(raw: bytes) -> str:
    return _shell_bytes(raw).decode("utf-8", "replace")


def _hyperlink(text: str) -> Hyperlink | None:
    """Read an OSC 8 payload: parameters, then the URI; an empty URI ends the link."""
    opts, _, uri = text.partition(";")
    linkid = next((s[3:] for s in opts.split(":") if s.startswith("id=")), None)
    return Hyperlink(uri, linkid) if uri else None


def _palette_index(text: str) -> int | None:
    if not text.isascii() or not text.isdecimal() or len(text) > 3:
        return None
    index = int(text)
    return index if index < 256 else None


def _parse_rgb(spec: str) -> RGB | None:
    spec = spec.strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", spec):
        return RGB(int(spec[1:3], 16), int(spec[3:5], 16), int(spec[5:7], 16))
    match = re.fullmatch(
        r"rgb:([a-f0-9]{1,4})/([a-f0-9]{1,4})/([a-f0-9]{1,4})",
        spec,
        re.IGNORECASE | re.ASCII,
    )
    if not match:
        return None
    red, green, blue = (int(c, 16) * 255 // (16 ** len(c) - 1) for c in match.groups())
    return RGB(red, green, blue)


# State & publication overview:
# - Primary and alternate Grids track live working state; working_frame() views
#   them immediately, while self._frame freezes the latest complete publication.
# - Synchronized output (DecMode.SYNC_OUTPUT / hold()) defers publication until
#   reset or expiry so partial screen updates stay atomic to observers.
# - When a native engine attaches (_native / _eng), mutations first quiesce any
#   pending native work before reading or replacing Grid state in Python.
# - self._modes stores active wire modes as plain ints: DEC private modes use
#   DecMode values directly, and ECMA/ANSI modes add _ANSI_OFFSET (10000).


class Terminal:
    """A clockless emulator with independent working and published buffers."""

    __repr__ = _short_repr.terminal_repr
    _native_status: bool = False
    _recorded_clipboard_targets: frozenset[str] = frozenset()
    _native: NativeBinding | None = None
    _resolved: bool = False  # the implementation choice ran, at the first construction
    _nparser: parser.Parser
    _eng: _Engine | None = None
    _listeners: abc.Collection[object] | bool = ()
    _dirty: bool = False

    def __init__(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        cell_pixels: CellPixels | None = None,
        config: Config = _DEFAULT_CONFIG,
        on_event: abc.Callable[[events.Event], None] | None = None,
        recorder: TerminalRecorder | None = None,
    ) -> None:
        """Create a clockless emulator with initial viewport and configuration.

        Parameters
        ----------
        rows
            Initial viewport height in rows.
        cols
            Initial viewport width in display columns.
        cell_pixels
            Optional pixel dimensions per cell for pixel mouse/geometry queries.
        config
            Terminal profile, host security policy, resource limits, and theme.
        on_event
            Optional callback receiving structured terminal events synchronously.
        recorder
            Optional raw wire recorder attached from initialization.
        """
        if not Terminal._resolved:
            _implementation.resolve(Terminal)
        if not isinstance(config, Config):
            msg = "config must be a Config instance"
            raise TypeError(msg)
        self._config = config
        self._host_theme = config.theme
        self._pixels = self._metrics(cell_pixels)
        self._source = next(_IDS)
        self._scope = _SourceScope()
        self._epoch = 0
        self._serial = 0
        self._working_serial = 0
        self._token_serial = 0
        self._pubs = Publications()
        self._recorders: list[Recording] = []
        self._raw_recorder = recorder
        self._requests: set[events.ClipboardRead] = set()
        self._on_event = on_event
        self._request_owner = None
        self._reply_listener: abc.Callable[[], None] | None = None
        self._initialize(geometry(rows, cols, config))
        self._publish(True)

    @staticmethod
    def _metrics(value: CellPixels | None) -> CellPixels | None:
        if value is None:
            return None
        p = CellPixels(*value)
        return CellPixels(
            _count(p.width, "cell pixel width", positive=True),
            _count(p.height, "cell pixel height", positive=True),
        )

    def _initialize(self, size: Size, *, archive: Grid | None = None) -> None:
        c = self._config
        self._working_cache: dict[bool, Frame] = {}
        self._primary = Grid(size, c, True, archive=archive)
        self._alternate = Grid(size, c, False)
        self._alt = False
        self._parser = parser.Parser(
            encoding=c.encoding,
            limits=c.limits,
            allow_encoding_switch=c.profile.screen.allow_encoding_switch,
            tmux_window_rename=c.profile.screen.allow_esc_k_title,
            abort_dispatch_osc=c.policy.abort_dispatch_osc,
        )
        self._using_utf8 = c.encoding == "utf-8"
        self._saved_docs_charset: tuple[tuple[str, ...], int, int | None] | None = None
        self._modes = (
            {
                int(DecMode.AUTOWRAP),
                int(DecMode.AUTO_REPEAT),
                int(DecMode.SHOW_CURSOR),
                int(DecMode.ALTERNATE_SCROLL),
            }
            | (
                {int(DecMode.GRAPHEME_CLUSTERING)}
                if c.profile.unicode.grapheme_clustering
                else set()
            )
            | ({_ANSI_NEWLINE} if c.newline_mode else set())
        )
        self._pen = Style()
        self._link: Hyperlink | None = None
        self._protected = False
        self._theme = self._host_theme
        self._guest_colors: dict[int, RGB] = {}
        self._guest_palette: dict[int, RGB] = {}
        self._title = ""
        self._window_name: str | None = ""
        self._icon_title: str | None = ""
        self._saved_titles: dict[int, list[str]] = {1: [], 2: []}
        self._notices: dict[str, _notifications.PendingNotice] = {}
        self._cwd: ReportedDirectory | None = None
        self._statuses: dict[str, ProgramStatus] = {}
        self._native_status = False
        self._sixel_colors = c.profile.queries.sixel_registers
        self._sixel_canvas: tuple[int, int] | None = None
        self._next_image = 0
        self._numbered_images: dict[int, int] = {}
        self._images: dict[int, tuple[int, int]] = {}
        self._transfers: dict[int, tuple[dict[str, str], bytes]] = {}
        self._transfer_sizes: dict[int, int] = {}
        self._shell = Shell()
        self._runs: list[_ShellRun] = []
        self._pending_command: str | None = None
        self._last_mark: tuple[int, str, bool, int, int, int, bool] | None = None
        self._replies = bytearray()
        self._requests.clear()
        self._tracking = self._mouse_encoding = 0
        self._shape: CursorShape = "block"
        self._blinking = True
        self._hold: HoldToken | None = None
        self._finished = self._failed = False
        self._charsets = ["B", c.profile.screen.default_g1, "B", "B"]
        self._charset = 0
        self._single_shift = None
        self._saved_modes: dict[int, bool] = {}
        self._legacy_mode_resets = False
        self._dec_save = self._g.saved, self._g.saved_charset, self._g.saved_modes
        self._has_alt_save = False
        self._flags = Boundary(0)

    @property
    def _g(self) -> Grid:
        return self._alternate if self._alt else self._primary

    # While an optional engine is attached, these fields are read and written
    # through its binding, which first accounts for what the engine sealed or still
    # holds. The values stay in the instance dictionary, so a checkpoint sees them in
    # their usual order. A read costs one attribute test when no engine is attached.

    @property
    def _pubs(self) -> Publications:
        if self._eng is not None:
            self._native_catch_up()
        try:
            return self.__dict__["_pubs"]
        except KeyError as error:
            raise AttributeError(*error.args) from None

    @_pubs.setter
    def _pubs(self, value: Publications) -> None:
        if self._eng is not None:
            self._native_catch_up()
        self.__dict__["_pubs"] = value

    @property
    def _frame(self) -> Frame:
        if self._eng is not None:
            self._native_catch_up()
        try:
            return self.__dict__["_frame"]
        except KeyError as error:
            raise AttributeError(*error.args) from None

    @_frame.setter
    def _frame(self, value: Frame) -> None:
        if self._eng is not None:
            self._native_catch_up()
        self.__dict__["_frame"] = value

    @property
    def _serial(self) -> int:
        if self._eng is not None:
            self._native_catch_up()
        try:
            return self.__dict__["_serial"]
        except KeyError as error:
            raise AttributeError(*error.args) from None

    @_serial.setter
    def _serial(self, value: int) -> None:
        if self._eng is not None:
            self._native_catch_up()
        self.__dict__["_serial"] = value

    @property
    def _parser(self) -> parser.Parser:
        if self._eng is not None:
            binding = self.__dict__.get("_native_binding")
            if binding is not None:
                return binding.parser_of(self)
        try:
            return self.__dict__["_parser"]
        except KeyError as error:
            raise AttributeError(*error.args) from None

    @_parser.setter
    def _parser(self, value: parser.Parser) -> None:
        self.__dict__["_parser"] = value

    def _native_catch_up(self) -> None:
        """Account for publications an attached engine sealed since the hub looked."""
        binding = self.__dict__.get("_native_binding")
        if binding is not None:
            binding.catch_up(self)

    @property
    def frame(self) -> Frame:
        """Read the most recent immutable publication."""
        state = self.__dict__
        if state.get("_eng") is not None:
            binding = state.get("_native_binding")
            if binding is not None:
                return binding.read_frame(self)
        hub = state["_pubs"]
        with hub.condition:
            return hub.remember(state["_frame"])

    @property
    def sync_hold(self) -> HoldToken | None:
        """Identify the currently open synchronization interval, if any."""
        return self._hold

    @property
    def input_state(self) -> InputState:
        """Return negotiated modes for the next logical input event."""
        return self._input_state(self._g)

    def _input_state(self, g: Grid) -> InputState:
        return InputState(
            g.keys[-1],
            g.modify_other_keys,
            DecMode.APPLICATION_CURSOR in self._modes,
            DecMode.APPLICATION_KEYPAD in self._modes,
            self._tracking,
            self._mouse_encoding,
            DecMode.FOCUS in self._modes,
            DecMode.BRACKETED_PASTE in self._modes,
            DecMode.AUTO_REPEAT in self._modes,
            DecMode.BACKARROW in self._modes,
            not g.primary and DecMode.ALTERNATE_SCROLL in self._modes,
        )

    def working_frame(
        self, *, buffer: t.Literal["primary", "alternate"] | None = None
    ) -> Frame:
        """Capture current emulator state and the chosen buffer's retained rows."""
        if self._eng is not None:
            self._quiesce_native()
        if buffer is None:
            g = self._g
        elif buffer == "primary":
            g = self._primary
        elif buffer == "alternate":
            g = self._alternate
        else:
            msg = f"unknown terminal buffer {buffer!r}"
            raise ValueError(msg)
        view = -1 if g.primary else -2
        frame = self._capture(
            g,
            Revision(
                self._source,
                self._epoch,
                self._working_serial + 1,
                view,
                _scope=self._scope,
            ),
        )
        prior = self._working_cache.get(g.primary)
        if prior is not None and self._same_capture(prior, frame):
            return prior
        self._working_serial += 1
        self._working_cache[g.primary] = frame
        for journal in self._recorders:
            if journal._track_assertions:
                journal._publication(frame)
        return frame

    def _assertion_point(self) -> tuple[Frame, dict[int, int | None]]:
        return self.frame, {
            id(journal): len(journal._actions) if journal.complete else None
            for journal in self._recorders
            if journal._track_assertions
        }

    @staticmethod
    def _same_capture(prior: Frame, frame: Frame) -> bool:
        return (
            prior._scrolled == frame._scrolled
            and prior._last_clear == frame._last_clear
            # A repaint usually changes the first glyph's origin. Check it before
            # comparing every display cell of two equal-looking packed rows.
            and _same_origins(prior.grid, frame.grid)
            and _same_origins(prior.history, frame.history)
            and prior == frame
        )

    def _capture(self, g: Grid, revision: Revision) -> Frame:
        return Frame(
            tuple(g.lines),
            g.size.cols,
            Cursor(
                Position(g.y, g.x),
                DecMode.SHOW_CURSOR in self._modes,
                self._shape,
                self._blinking,
                g.pending,
            ),
            revision,
            Appearance(self._theme, DecMode.REVERSE_SCREEN in self._modes),
            g.history_snapshot,
            self._pixels,
            "primary" if g.primary else "alternate",
            ModeSet(self._modes),
            self._input_state(g),
            self._title,
            self._cwd,
            self._shell_index(),
            StatusMap(tuple(self._statuses.items())),
            tuple(g.placements),
            _width_model=self._config.profile.unicode,
            _phantom_column=self._config.profile.screen.pending_wrap_phantom_col,
            _scrolled=g.viewport_origin,
            _last_clear=g.history_clear,
            _archives=g.primary and bool(self._config.scrollback),
            icon_title=self._icon_title,
            window_name=self._window_name,
            prompt_zones=g.zones,
        )

    def _publish(self, force: bool = False) -> None:
        if self._hold:
            return
        self._dirty = False
        frame = self._capture(
            self._g,
            Revision(self._source, self._epoch, self._serial + 1, _scope=self._scope),
        )
        inactive = self._primary if self._alt else self._alternate
        retained = (*inactive.history, *inactive.lines)
        if (
            not force
            and self._same_capture(self._frame, frame)
            and _same_row_objects(self._inactive_rows, retained)
        ):
            return
        self._serial += 1
        with self._pubs.condition:
            self._inactive_rows = retained
            self._frame = frame
            self._pubs.publish(frame, history_bytes=self._g.hist_bytes)
        for rec in self._recorders:
            rec._publication(self._frame)

    def _journal(self, op: str, value: object = None) -> None:
        for rec in self._recorders:
            rec._append(op, value)

    def _emit(self, e: events.Event) -> None:
        if self._on_event is not None:
            publications = self._pubs
            previous = publications.callback_thread
            publications.callback_thread = threading.get_ident()
            try:
                self._on_event(e)
            except BaseException:
                self._failed = True
                self._journal("callback_failed")
                raise
            finally:
                publications.callback_thread = previous

    def _notify_erase(self, rect: Rect, cause: events.EraseCause) -> None:
        if self._on_event is not None:
            self._emit(events.Erased(rect, cause=cause, active_is_alt=self._alt))

    def _on_scroll(self, rect: Rect) -> None:
        self._notify_erase(rect, events.EraseCause.SCROLL)

    @property
    def _scroll_observer(self) -> abc.Callable[[Rect], None] | None:
        return self._on_scroll if self._on_event is not None else None

    def _diag(self, kind: str, detail: str, offset: int | None = None) -> None:
        n = self._parser.offset if offset is None else offset
        error = None
        if self._config.policy.strict:
            error = (LimitExceeded if kind == "limit" else ProtocolError)(
                kind, detail, n
            )
            if any(rec._track_assertions for rec in self._recorders):
                # Test cleanup can reset the terminal before pytest reports it.
                error._replay_frame = self.frame
            # The diagnostic callback can journal actions of its own.
            self._journal("protocol_error", (kind, detail, n, self._parser.offset))
        self._emit(events.Diagnostic(kind, n, detail))
        if error is not None:
            raise error

    def _unhandled(self, name: str) -> None:
        self._diag("unhandled", name, self._parser.start)

    @property
    def encoding(self) -> parser.ParserEncoding:
        """Read the active wire encoding used by feed_text and input encoders."""
        return self._parser.encoding

    @property
    def at_ground_state(self) -> bool:
        """Whether both this terminal's control parser and text decoder are ready."""
        return self._parser.at_ground_state

    @property
    def parser_state(self) -> str:
        """Read the current grammar state for a stream diagnostic."""
        return self._parser.state

    @property
    def recorder(self) -> TerminalRecorder | None:
        """Read the caller-owned raw input sink, if attached."""
        return self._raw_recorder

    def _native_blocker(self) -> str | None:
        """Identify terminal state that requires Python dispatch or publication."""
        if self._recorders or not _passive_recorder(self._raw_recorder):
            return "recorder attached"
        if self._on_event is not None:
            return "event handler attached"
        if self._config.policy.strict:
            return "strict protocol diagnostics"
        if self._finished or self._failed or self._parser.ended:
            return "terminal finished"
        if self._runs:
            # A command can outlive its prompt zone or run on the alternate screen.
            return "capturing command output"
        return None

    def _quiesce_native(self) -> None:
        """Hand the viewport back from an optional engine before host state changes."""
        binding = self.__dict__.get("_native_binding")
        if binding is not None:
            binding._detach(self)

    def feed_text(self, text: str, /) -> None:
        """Encode the whole string with the wire codec active at entry, then feed it.

        Parameters
        ----------
        text
            Unicode text encoded under the terminal's currently active wire encoding.
        """
        self.feed(text.encode(self._parser.encoding))

    def feed(self, data: abc.Buffer, /) -> None:
        """Consume one chunk and publish its completed output.

        After the call you can release a supplied :class:`memoryview` and resize
        its underlying buffer. Partial controls and retained frames keep
        their own data.

        Parameters
        ----------
        data
            Bytes-like buffer containing VT wire bytes.

        Raises
        ------
        TypeError
            If ``data`` is not a bytes-like buffer.
        ValueError
            If the terminal has finished or failed and requires a hard reset.
        """
        engine = self._eng
        if engine is not None:
            # A restore can adopt the viewport before apply. Once apply accepts
            # a read, the engine keeps it until we count the bytes and seal it.
            state = self.__dict__
            binding = state.get("_native_binding")
            parser = state.get("_nparser")
            if state["_on_event"] is not None:
                self._quiesce_native()
            elif (
                state["_raw_recorder"] is None
                and binding is not None
                and parser is not None
            ):
                raw = wire_bytes(data)
                try:
                    if self._listeners:
                        binding.feed(self, raw)
                        return
                    left = engine.apply(raw)
                    if not left:
                        parser.offset += len(raw)
                        engine.seal()
                        if self._listeners:  # an Observer attached while the engine fed
                            binding.deliver(self)
                    else:
                        binding.finish_feed(self, raw, left)
                except BaseException:
                    engine.leave()  # a read that raised is over: free the gate
                    raise
                return
        raw = wire_bytes(data)
        self._begin_feed(raw)
        try:
            self._ingest(raw)
            self._commit_input()
        except BaseException:
            self._abandon_input()
            raise

    def _begin_feed(self, raw: bytes) -> None:
        if self._finished or self._failed:
            msg = "terminal requires hard reset"
            raise ValueError(msg)
        if self._raw_recorder is not None and raw:
            # Exporting the input buffer can replace the callback.
            if self._eng is not None and not _passive_recorder(self._raw_recorder):
                self._quiesce_native()
            self._raw_recorder.on_feed(memoryview(raw))

    def _commit_input(self) -> None:
        engine = self._eng
        if engine is not None:
            binding = self.__dict__.get("_native_binding")
            if binding is not None:
                binding.commit(self, engine)
                return
        self._journal("publish")
        self._publish()

    def _abandon_input(self) -> None:
        """Free an attached engine's gate when a read raised before its seal."""
        engine = self._eng
        if engine is not None:
            engine.leave()

    def _journalled_actions(self, raw: bytes) -> abc.Iterator[parser._Token]:
        origin = self._parser.offset
        previous = 0
        for action in self._parser._tokens(raw):
            consumed = self._parser.offset - origin
            if self._recorders and consumed > previous:
                self._journal("bytes", raw[previous:consumed])
            previous = consumed
            if self._recorders and isinstance(action, parser._AbortedOsc):
                self._journal("implicit_osc")
            yield action
        if self._recorders and previous < len(raw):
            self._journal("bytes", raw[previous:])

    def _input_actions(
        self, raw: bytes, *, journal: bool = False, native: bool = True
    ) -> abc.Iterator[parser._Token]:
        if self._recorders:
            return self._journalled_actions(raw)
        engine = self._native  # read once: another thread may restore Python meanwhile
        if engine is not None and native:
            # A caller that yields between publications (journal) sees each synchronized
            # update boundary: the engine hands mode 2026 back instead of applying the
            # whole read before the caller can look.
            return engine.actions(self, raw, own_sync=not journal)
        if self._eng is not None:
            # A restore clears the selection before it adopts the grid.
            self._quiesce_native()
        return self._journalled_actions(raw) if journal else self._parser._tokens(raw)

    def _ingest(self, raw: bytes, *, native: bool = True) -> None:
        for action in self._input_actions(raw, native=native):
            self._dispatch(action)

    def _feed_batches(self, raw: bytes) -> abc.Iterator[None]:
        """Yield execution between existing publications from one input read."""
        self._begin_feed(raw)
        published = self._serial
        yielded = False
        try:
            for action in self._input_actions(raw, journal=True):
                self._dispatch(action)
                if self._serial != published:
                    yielded = True
                    try:
                        yield
                    finally:
                        yielded = False
                    published = self._serial
            self._commit_input()
        except GeneratorExit:
            # A caller dropped the read between publications, where Python owns the
            # grid. A late close must not free the gate of a read that began since.
            raise
        except BaseException:
            if not yielded:
                self._abandon_input()
            raise

    def feed_until(
        self,
        data: abc.Buffer,
        /,
        *,
        offset: int = 0,
        stop: Boundary = Boundary.SYNC_END,
    ) -> Step:
        """Consume up to a requested semantic boundary or the end of the chunk.

        Parameters
        ----------
        data
            Bytes-like buffer to advance through.
        offset
            Starting byte offset inside ``data``.
        stop
            Bitmask of :class:`Boundary` flags that stop stepping early.

        Returns
        -------
        Step
            Consumed byte offset and matched boundary flags.
        """
        raw = wire_bytes(data)
        if not 0 <= offset <= len(raw):
            msg = "offset outside buffer"
            raise ValueError(msg)
        if self._finished or self._failed:
            msg = "terminal requires hard reset"
            raise ValueError(msg)
        start = offset
        self._flags = Boundary(0)
        try:
            try:
                # A restore can clear the selection during the check.
                engine = self._native
                if engine is not None and not stop & Boundary.GROUND:
                    offset += engine.prefix(
                        self,
                        raw[offset:],
                        not stop & (Boundary.SYNC_START | Boundary.SYNC_END),
                    )
                if offset < len(raw) and self._eng is not None:
                    self._quiesce_native()  # Python takes the rest, a byte at a time
                while offset < len(raw):
                    offset += 1
                    self._ingest(raw[offset - 1 : offset], native=False)
                    if self._parser.ground:
                        self._flags |= Boundary.GROUND
                    if self._flags & stop:
                        break
                    self._flags = Boundary(0)
            finally:
                if self._raw_recorder is not None and start < offset:
                    self._raw_recorder.on_feed(memoryview(raw)[start:offset])
            self._commit_input()
        except BaseException:
            self._abandon_input()
            raise
        return Step(offset, self._flags & stop, offset == len(raw))

    def finish(self) -> None:
        """Finalize the decoder and publish any pending synchronized update."""
        if self._eng is not None:
            self._quiesce_native()
        if self._finished:
            return
        self._journal("finish")
        for action in self._parser.finish():
            self._dispatch(action)
        if self._hold:
            self._end_hold("eof")
        self._finished = True
        self._requests.clear()
        self._publish()
        self._pubs.finish()

    def reset(self, *, soft: bool = False) -> None:
        """Reset the guest state or start a fresh stream and discard its archive."""
        if self._eng is not None:
            self._quiesce_native()
        self._journal("reset", soft)
        self._reset(soft)
        if not soft:
            self._notify_erase(Rect(0, 0, *self._g.size), events.EraseCause.RESET)
        self._publish(True)

    def _reset(self, soft: bool, *, archive: Grid | None = None) -> None:
        if soft:
            self._guest_palette.clear()
            self._refresh_theme()
            self._pen = Style()
            self._protected = False
            self._link = None
            self._modes.difference_update(
                {
                    DecMode.APPLICATION_CURSOR,
                    DecMode.ORIGIN,
                    DecMode.REVERSE_WRAP,
                    DecMode.APPLICATION_KEYPAD,
                    DecMode.LEFT_RIGHT_MARGINS,
                    _ANSI_INSERT,
                }
            )
            self._shape, self._blinking = "block", True
            self._charsets, self._charset, self._single_shift = (
                ["B", self._config.profile.screen.default_g1, "B", "B"],
                0,
                None,
            )
            self._modes.update(
                {DecMode.AUTOWRAP, DecMode.AUTO_REPEAT, DecMode.SHOW_CURSOR}
            )
            g = self._g
            g.modify_other_keys = 0
            g.saved = (0, 0, False, Style(), None, False)
            self._saved_docs_charset = None
            g.saved_charset = (tuple(self._charsets), 0, None)
            g.saved_modes = (False, True)
            self._dec_save = g.saved, g.saved_charset, g.saved_modes
            g.top = g.left = 0
            g.bottom = g.size.rows - 1
            g.right = g.size.cols - 1
            g.pending = False
            g.anchor = None
        else:
            self._epoch += 1
            cleared = tuple(self._statuses)
            self._initialize(self._g.size, archive=archive)
            for key in cleared:
                self._status_change(key, None)
            if self._pubs.ended:
                self._pubs = Publications()

    def validate_size(
        self,
        rows: int,
        cols: int,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
    ) -> Size:
        """Check grid budgets and optional cell metrics before changing geometry."""
        if cell_pixels is not ...:
            self._metrics(cell_pixels)
        return geometry(rows, cols, self._config)

    def _prepare_resize(
        self,
        size: Size,
        reflow: bool | None,
        cell_pixels: CellPixels | types.EllipsisType | None,
    ) -> _Resize:
        if self._eng is not None:
            self._quiesce_native()  # the grids are copied from Python's own state
        pixels = self._pixels if cell_pixels is ... else self._metrics(cell_pixels)
        effective = (
            self._config.profile.screen.reflow_on_resize if reflow is None else reflow
        )
        return _Resize(
            self._primary.resized(size, effective),
            self._alternate.resized(size, False),
            pixels,
            effective,
        )

    def resize(
        self,
        *,
        rows: int,
        cols: int,
        reflow: bool | None = None,
        cell_pixels: CellPixels | types.EllipsisType | None = ...,
    ) -> None:
        """Reflow or crop both buffers and publish the accepted geometry.

        Parameters
        ----------
        rows
            New viewport row count.
        cols
            New viewport column count.
        reflow
            Override profile soft-wrap reflow behavior when not ``None``.
        cell_pixels
            Updated cell pixel dimensions, ``None`` to clear, or ``...`` to keep.
        """
        size = self.validate_size(rows, cols, cell_pixels)
        prepared = self._prepare_resize(size, reflow, cell_pixels)
        self._apply_resize(prepared, external=True)

    def _apply_resize(self, prepared: _Resize, *, external: bool) -> None:
        size = prepared.primary.size
        pixels = prepared.pixels
        if external:
            if self._raw_recorder is not None:
                self._raw_recorder.on_resize(*size, prepared.reflow)
            self._journal("resize", (size.rows, size.cols, prepared.reflow, pixels))
        self._primary, self._alternate = prepared.primary, prepared.alternate
        self._pixels = pixels
        self._emit(events.Resized(*size))
        if DecMode.RESIZE_UPDATES in self._modes:
            height = size.rows * pixels.height if pixels else 0
            width = size.cols * pixels.width if pixels else 0
            self._reply(f"\x1b[48;{size.rows};{size.cols};{height};{width}t".encode())
            self._emit(events.InBandResize(*size))

        if external:
            self._publish()

    def set_theme(self, theme: Theme, /) -> None:
        """Publish a theme update and any negotiated color-scheme report."""
        if self._eng is not None:
            self._quiesce_native()
        if theme == self._host_theme:
            return
        self._journal("theme", theme)
        self._host_theme = theme
        self._refresh_theme()
        self._publish()
        if DecMode.COLOR_SCHEME_UPDATES in self._modes:
            self._report_scheme(queried=False)

    def _report_scheme(self, *, queried: bool) -> None:
        scheme = (
            ColorScheme.DARK if self._host_theme.scheme == "dark" else ColorScheme.LIGHT
        )
        self._reply(f"\x1b[?997;{int(scheme)}n".encode("ascii"))
        if queried:
            self._emit(events.ColorSchemeQueried(scheme))

    def encode(self, event: InputEvent) -> bytes:
        """Encode a logical input event using live negotiated modes."""
        return encode(event, self.input_state, self._parser.encoding, self._pixels)

    # Reply queue: host replies respect Policy.emit_replies and Limits.max_reply_bytes.

    def _reply(self, raw: bytes) -> None:
        if not self._config.policy.emit_replies:
            return
        self._queue_reply(raw)

    def enqueue_reply(self, data: abc.Buffer, /) -> None:
        """Queue an explicit host response within the terminal's reply byte budget."""
        raw = wire_bytes(data)
        if raw:
            self._journal("host_reply", raw)
            self._queue_reply(raw)

    def _queue_reply(self, raw: bytes) -> None:
        size = len(self._replies) + len(raw)
        if not self._config.limits._within("max_reply_bytes", size):
            self._diag("limit", "reply byte budget")
            return
        self._replies.extend(raw)
        if self._reply_listener is not None:
            self._reply_listener()

    def take_replies(self) -> bytes:
        r"""Return all queued device replies in wire order and clear the queue.

        Omitted and explicit zero mode selectors both query unrecognized mode zero.

        >>> from libvt import Terminal
        >>> term = Terminal(rows=1, cols=4)
        >>> term.feed(b"\x1b[$p\x1b[?0$p\x1b[4$p")
        >>> term.take_replies()
        b'\x1b[0;0$y\x1b[?0;0$y\x1b[4;2$y'
        """
        self._journal("take_replies")
        raw = bytes(self._replies)
        self._replies.clear()
        return raw

    def _end_hold(self, reason: str) -> None:
        token = self._hold
        if token is None:
            return
        self._hold = None
        self._modes.discard(DecMode.SYNC_OUTPUT)
        self._flags |= Boundary.SYNC_END
        self._emit(events.HoldChanged(False, token, reason))
        self._publish(True)

    def expire_sync(self, token: HoldToken) -> bool:
        """Publish the held update only if this token still identifies it.

        Parameters
        ----------
        token
            Active :class:`HoldToken` previously emitted for synchronized output.

        Returns
        -------
        bool
            ``True`` if ``token`` ended an active hold, ``False`` otherwise.
        """
        if self._eng is not None:
            self._quiesce_native()
        if self._hold != token or token is None:
            return False
        self._journal("expire")
        self._end_hold("timeout")
        return True

    def changes_since(self, revision: Revision | None = None) -> Changes:
        """Compare the current publication with a retained renderer revision.

        Parameters
        ----------
        revision
            Previous frame revision token, or ``None`` for a full initial paint.

        Returns
        -------
        libvt.frame.Changes
            Published frame and damage spans since ``revision``.
        """
        hub: Publications = self.__dict__["_pubs"]
        with hub.condition:
            # The frame read settles every pending publication before baseline lookup.
            current = self._frame
            baseline = hub.baselines.get(revision) if revision else None
            hub.remember(current)
        return changes(baseline, current, revision)

    def open_view(self, *, overscan: int = 0) -> View:
        """Create an independent scroll position and renderer baseline."""
        return View(self, overscan=overscan, _buffers=self._published_buffers)

    def _published_buffers(self) -> tuple[Frame, tuple[Row, ...]]:
        hub: Publications = self.__dict__["_pubs"]
        with hub.condition:
            # The frame read catches up with the engine, which settles the rows too.
            return self._frame, self._inactive_rows

    def _observe(
        self, *, capacity: int = 64, max_bytes: int = 8_388_608, coalesce: bool = False
    ) -> Observer:
        hub: Publications = self.__dict__["_pubs"]
        with hub.condition:
            if self._eng is None:
                observer = hub.observe(
                    capacity=capacity, max_bytes=max_bytes, _coalesce=coalesce
                )
            else:
                # A quiet engine can seal several frames without the hub lock.
                # Arm delivery before reading the baseline, through registration.
                self._listeners = True
                try:
                    observer = hub.observe(
                        self, capacity=capacity, max_bytes=max_bytes, _coalesce=coalesce
                    )
                finally:
                    if self._eng is not None:
                        self._listeners = hub.listeners
        observer._source = weakref.ref(self)
        return observer

    def observe(self, *, capacity: int = 64, max_bytes: int = 8_388_608) -> Observer:
        """Subscribe to future publications with count and byte budgets.

        An observer holds at most ``capacity`` unread publications and
        ``max_bytes`` of them. When more arrive, its next read raises
        :exc:`~libvt.errors.ObservationGap`. A publication is charged for what it
        adds to the preceding frame, including its viewport, metadata and new
        scrollback rows. Shared scrollback counts once, so a full scrollback
        does not use up the budget. A publication that a failed wait gave
        back counts against neither limit.

        Parameters
        ----------
        capacity
            Maximum unread publications buffered by this observer.
        max_bytes
            Maximum incremental byte budget buffered before overflow.

        Returns
        -------
        libvt.observation.Observer
            Bounded subscription handle tracking publications from entry.
        """
        return self._observe(capacity=capacity, max_bytes=max_bytes)

    def record(self, *, max_bytes: int = 67_108_864) -> Recording:
        """Create a single-use journal that starts on entering its ``with`` block."""
        from .recording import Recording

        return Recording(self, max_bytes=max_bytes)

    def checkpoint(self) -> Checkpoint:
        """Capture portable state for exact continuation at the next wire byte."""
        from .recording import Checkpoint

        return Checkpoint.from_terminal(self)

    @classmethod
    def resume(
        cls,
        checkpoint: Checkpoint,
        *,
        on_event: abc.Callable[[events.Event], None] | None = None,
        limits: Limits | None = None,
    ) -> Terminal:
        """Open a fresh source from an exact checkpoint under recipient limits."""
        return checkpoint.restore(on_event=on_event, limits=limits)

    def fork(self) -> Terminal:
        """Clone both buffers and parser state under a fresh source identity."""
        from .recording import clone

        return clone(self)

    def _save(self, *, switching: bool = False) -> None:
        g = self._g
        cursor = (g.y, g.x, g.pending, self._pen, self._link, self._protected)
        charset = (tuple(self._charsets), self._charset, self._single_shift)
        modes = (
            DecMode.ORIGIN in self._modes,
            DecMode.AUTOWRAP in self._modes,
        )
        if self._config.profile.screen.separate_alt_save_cursor and not switching:
            self._dec_save = cursor, charset, modes
        else:
            g.saved, g.saved_charset, g.saved_modes = cursor, charset, modes

    def _restore(self, *, switching: bool = False) -> None:
        g = self._g
        separate = self._config.profile.screen.separate_alt_save_cursor
        if separate and not switching:
            cursor, charset, modes = self._dec_save
        else:
            cursor, charset, modes = g.saved, g.saved_charset, g.saved_modes
        y, x, p, self._pen, self._link, self._protected = cursor
        sets, self._charset, self._single_shift = charset
        self._charsets = list(sets)
        for mode, enabled in zip(
            (DecMode.ORIGIN, DecMode.AUTOWRAP), modes, strict=True
        ):
            if mode == DecMode.ORIGIN and separate and switching:
                continue
            if enabled:
                self._modes.add(mode)
            else:
                self._modes.discard(mode)
        g.goto(y, x)
        g.pending = p and not self._config.profile.screen.pending_wrap_phantom_col

    def _dispatch(self, a: parser._Token) -> None:
        self._dirty = True
        g = self._g
        if (
            not isinstance(a, parser.Print)
            and not (isinstance(a, parser.Csi) and a.final == "b")
            and not self._config.profile.screen.rep_uses_last_graphic
        ):
            g.last = ""
        if isinstance(a, parser.Print):
            if (
                len(a.text) > 1
                and a.text.isascii()
                and a.text.isprintable()
                and self._single_shift is None
                and self._charsets[self._charset] == "B"
                and DecMode.AUTOWRAP in self._modes
                and _ANSI_INSERT not in self._modes
                and not g.placements
            ):
                g.put_ascii(
                    a.text,
                    self._pen,
                    self._link,
                    self._protected,
                    self._modes,
                    on_scroll=self._scroll_observer,
                )
                return
            for c in a.text:
                charset = self._charsets[
                    self._charset if self._single_shift is None else self._single_shift
                ]
                self._single_shift = None
                if charset == "0":
                    c = _DEC.get(c, c)
                elif charset == "A" and c == "#":
                    c = "£"
                elif charset == "U" and self.encoding == "latin-1" and ord(c) >= 160:
                    c = bytes((ord(c),)).decode("cp437")
                g.put(
                    c,
                    self._pen,
                    self._link,
                    self._protected,
                    self._modes,
                    on_scroll=self._scroll_observer,
                )
        elif isinstance(a, parser.Execute):
            b = a.byte
            if b == 7:
                self._emit(events.Bell())
            elif b in (10, 11, 12, 132, 133):
                g.newline(
                    self._pen,
                    b == 133 or _ANSI_NEWLINE in self._modes,
                    on_scroll=self._scroll_observer,
                )
            elif b == 13:
                g.goto(g.y, g.left if g.x >= g.left else 0)
            elif b == 8:
                self._cursor_left(1, backspace=True)
            elif b == 9:
                self._tab(1)
            elif b in (14, 15):
                self._charset = 1 if b == 14 else 0
            elif b == 141:
                self._reverse_index()
        elif isinstance(a, parser.Esc):
            f = a.final
            if a.intermediates in ("(", ")", "*", "+"):
                self._charsets["()*+".index(a.intermediates)] = (
                    f if f in ("0", "A", "B", "U") else "B"
                )
            elif (
                a.intermediates == "%"
                and f in ("@", "G")
                and self._parser.allow_encoding_switch
            ):
                utf8 = f == "G"
                if utf8 != self._using_utf8:
                    if utf8:
                        self._saved_docs_charset = (
                            tuple(self._charsets),
                            self._charset,
                            self._single_shift,
                        )
                        self._charsets = [
                            "B",
                            self._config.profile.screen.default_g1,
                            "B",
                            "B",
                        ]
                        self._charset, self._single_shift = 0, None
                    elif self._saved_docs_charset is not None:
                        sets, self._charset, self._single_shift = (
                            self._saved_docs_charset
                        )
                        self._charsets = list(sets)
                        self._saved_docs_charset = None
                    self._using_utf8 = utf8
            elif a.intermediates == "#" and f == "8":
                g.top = g.left = 0
                g.bottom, g.right = g.size.rows - 1, g.size.cols - 1
                if self._config.profile.screen.erase_severs_history_wrap:
                    g._end_incoming(0)
                for y in range(g.size.rows):
                    g.goto(y, 0)
                    g.set_row(
                        y,
                        [
                            Cell("E", written=True, _origin=g.new_origin())
                            for _ in range(g.size.cols)
                        ],
                        False,
                    )
                g.goto(0, 0)
            elif not a.intermediates:
                if f in ("D", "E"):
                    g.newline(self._pen, f == "E", on_scroll=self._scroll_observer)
                elif f == "M":
                    self._reverse_index()
                elif f == "7":
                    self._save()
                elif f == "8":
                    self._restore()
                elif f == "H":
                    g.tabs.add(g.x)
                elif f == "c":
                    active_parser = self._parser
                    wire_offset = active_parser.offset
                    preserve = (
                        self._alt and self._config.profile.screen.reset_active_buffer
                    )
                    entry_mode = next(
                        iter(self._modes & _ALTERNATE_MODES), int(DecMode.ALT_SAVE)
                    )
                    prior_primary = self._primary
                    had_alt_save = self._has_alt_save
                    if DecMode.COLUMN in self._modes and self._g.size.cols != 80:
                        size = geometry(self._g.size.rows, 80, self._config)
                        self._apply_resize(
                            self._prepare_resize(size, False, self._pixels),
                            external=False,
                        )
                        prior_primary = self._primary
                    self._reset(False, archive=prior_primary)
                    if preserve:
                        self._primary = prior_primary
                        self._alt = True
                        self._modes.add(entry_mode)
                        self._has_alt_save = had_alt_save
                    active_parser.reset()
                    active_parser.offset = wire_offset
                    self._parser = active_parser
                    self._notify_erase(
                        Rect(0, 0, *self._g.size), events.EraseCause.RESET
                    )
                elif f in ("=", ">"):
                    self._mode(DecMode.APPLICATION_KEYPAD, f == "=")
                elif f in ("N", "O"):
                    self._single_shift = 2 if f == "N" else 3
                elif f in ("n", "o"):
                    self._charset = 2 if f == "n" else 3
                elif f != "\\":
                    self._unhandled(f"ESC {f}")
            elif a.intermediates != "%" or f not in ("@", "G"):
                self._unhandled(f"ESC {a.intermediates}{f}")
        elif isinstance(a, parser._WindowRename):
            try:
                name = a.data.decode("utf-8")
            except UnicodeDecodeError:
                return
            self._window_name = name
            self._emit(events.TitleChanged(name, "tmux_window_name"))
        elif isinstance(a, parser.Dcs):
            self._dcs(a)
        elif isinstance(a, parser.Csi):
            self._csi(a)
        elif isinstance(a, parser.Osc):
            self._osc(a)
        elif isinstance(a, parser.Apc):
            self._apc(a.data)
        elif isinstance(a, parser.ParseDiagnostic):
            self._diag(a.kind, a.detail, a.offset)

    def _reverse_index(self) -> None:
        g = self._g
        if g.y == g.top and g.left <= g.x <= g.right:
            g.scroll(-1, self._pen, on_scroll=self._scroll_observer)
        elif g.y:
            phantom = g._phantom
            g.goto(g.y - 1, g.x)
            g.pending = phantom

    def _tab(self, n: int) -> None:
        g = self._g
        if n < 0 and g._phantom:
            g.pending = False
        for _ in range(min(abs(n), g.size.cols)):
            g.x = next(
                (
                    c
                    for c in sorted(g.tabs, reverse=n < 0)
                    if (c > g.x if n > 0 else c < g.x)
                ),
                g.right if n > 0 else g.left,
            )
            g.x = min(g.x, g.right)
        g.anchor = None

    def _cursor_left(self, count: int, *, backspace: bool) -> None:
        g = self._g
        reverse = DecMode.AUTOWRAP in self._modes and (
            DecMode.REVERSE_WRAP in self._modes
            or self._config.profile.screen.pending_wrap_phantom_col
        )
        if g.pending and reverse:
            count -= 1
        floor = g.left if g.x >= g.left else 0
        if (
            backspace
            and count
            and reverse
            and g.x == floor
            and g.y > g.top
            and g.lines[g.y - 1].wrapped
        ):
            g.goto(g.y - 1, g.right)
        else:
            g.goto(g.y, max(floor, g.x - count))

    # Mode policy & storage: DECRQM status queries and DECSET/DECRST transitions.

    def _fixed_mode_status(self, n: int) -> int | None:
        screen = self._config.profile.screen
        behavior = self._config.profile.input
        if n == DecMode.COLUMN and screen.column_change == "clear":
            return 4
        if n in (
            DecMode.COLUMN,
            DecMode.ALLOW_80_132,
            DecMode.PRESERVE_ON_COLUMN_CHANGE,
        ) and screen.column_change in ("ignore", "clear"):
            return 0
        if n == DecMode.SAVE_CURSOR and screen.separate_alt_save_cursor:
            return 0
        if n == DecMode.LEFT_RIGHT_MARGINS and not screen.left_right_margins:
            return 0
        if n == DecMode.BRACKETED_PASTE and not behavior.bracketed_paste:
            return 0
        protocol = {
            DecMode.X10_MOUSE: "x10",
            DecMode.MOUSE_BUTTON: "normal",
            DecMode.BUTTON_MOTION: "button",
            DecMode.ANY_MOTION: "any",
            DecMode.UTF8_MOUSE: "utf8",
            DecMode.SGR_MOUSE: "sgr",
            DecMode.URXVT_MOUSE: "urxvt",
            DecMode.PIXEL_MOUSE: "pixel",
        }.get(n)
        if protocol and protocol not in behavior.mouse_protocols:
            return 0
        return None if n in _SUPPORTED_MODES else 0

    def _private_mode_store(self, params: parser.Params, *, restore: bool) -> None:
        if not self._config.profile.screen.xtsave_enabled:
            return
        bulk = params.groups == ((None,),)
        saved = self._saved_modes
        if bulk and restore:
            codes = [n for n in saved if n in DecMode and n != DecMode.SYNC_OUTPUT]
        elif bulk:
            entry = next(iter(self._modes & _ALTERNATE_MODES), DecMode.ALT_SAVE)
            codes = [
                int(n)
                for n in DecMode
                if n not in (DecMode.SAVE_CURSOR, DecMode.SYNC_OUTPUT)
                and (n not in _ALTERNATE_MODES or n == entry)
            ]
        else:
            codes = [
                n
                for (n,) in params.groups
                if n is not None and n in DecMode and n != DecMode.SAVE_CURSOR
            ]
        if not restore:
            for n in codes:
                if self._fixed_mode_status(n) is None:
                    if n in _ALTERNATE_MODES:
                        for alias in _ALTERNATE_MODES:
                            saved.pop(alias, None)
                        saved[n] = self._alt
                    else:
                        saved[n] = n in self._modes
            return
        requested = []
        for n in codes:
            key = n
            if n in _ALTERNATE_MODES:
                key = next((alias for alias in _ALTERNATE_MODES if alias in saved), n)
            if key in saved or self._legacy_mode_resets:
                requested.append((n, saved.get(key, False)))

        # Set the preserve-content and permission bits before changing column count.
        def column_order(item: tuple[int, bool]) -> int:
            code, enabled = item
            if code == DecMode.PRESERVE_ON_COLUMN_CHANGE:
                return 0
            if code == DecMode.COLUMN:
                return 2
            return 3 if code == DecMode.ALLOW_80_132 and not enabled else 1

        for n, enabled in sorted(requested, key=column_order):
            current = self._alt if n in _ALTERNATE_MODES else n in self._modes
            if current != enabled:
                self._mode(n, enabled)

    def _mode(self, n: int, enabled: bool) -> None:
        if n == DecMode.COLUMN:
            self._column_mode(enabled)
            return
        if self._fixed_mode_status(n) is not None:
            return
        if n == DecMode.GRAPHEME_CLUSTERING and enabled != (n in self._modes):
            self._g.anchor = None
            self._g.leading = ""
        if n == DecMode.SYNC_OUTPUT:
            if enabled and not self._hold:
                self._publish()
                self._token_serial += 1
                self._hold = HoldToken(
                    self._source, self._epoch, self._token_serial, _scope=self._scope
                )
                self._flags |= Boundary.SYNC_START
                self._emit(events.HoldChanged(True, self._hold, "stream"))
            if not enabled:
                self._end_hold("stream")
        if n in _ALTERNATE_MODES:
            if enabled and not self._alt:
                initial = Position(self._g.y, self._g.x)
                pending = self._g.pending
                if n == DecMode.ALT_SAVE:
                    self._save(switching=True)
                    self._has_alt_save = True
                self._single_shift = None
                self._alternate = Grid(
                    self._g.size, self._config, False, archive=self._alternate
                )
                self._alt = True
                self._modes.add(n)
                if self._config.profile.screen.preserve_alternate_cursor:
                    self._g.goto(*initial)
                    self._g.pending = pending
            elif (
                enabled
                and n == DecMode.ALT_SAVE
                and not self._config.profile.screen.separate_alt_save_cursor
            ):
                self._save(switching=True)
            elif not enabled and self._alt:
                if n in (DecMode.ALT_CLEAR, DecMode.ALT_SAVE):
                    self._alternate = Grid(
                        self._g.size, self._config, False, archive=self._alternate
                    )
                self._alt = False
            if (
                n == DecMode.ALT_SAVE
                and not enabled
                and (
                    self._has_alt_save
                    or not self._config.profile.screen.separate_alt_save_cursor
                )
            ):
                self._restore(switching=True)
            if not self._alt:
                self._modes.difference_update(_ALTERNATE_MODES)
            return
        if n == DecMode.SAVE_CURSOR:
            if enabled:
                self._save()
            else:
                self._restore()
        if n in _MOUSE_TRACKING:
            self._modes.difference_update(_MOUSE_TRACKING)
            self._tracking = n if enabled else 0
        if n in _MOUSE_ENCODING and (
            enabled
            or n == self._mouse_encoding
            or self._config.profile.input.reset_any_mouse_encoding
        ):
            self._modes.difference_update(_MOUSE_ENCODING)
            self._mouse_encoding = n if enabled else 0
        if enabled:
            self._modes.add(n)
        else:
            self._modes.discard(n)
        if n == DecMode.LEFT_RIGHT_MARGINS and not enabled:
            for buf in (self._primary, self._alternate):
                buf.left, buf.right = 0, buf.size.cols - 1
        if n == DecMode.ORIGIN:
            self._g.goto(self._g.top if enabled else 0, self._g.left if enabled else 0)

    def _column_mode(self, enabled: bool) -> None:
        screen = self._config.profile.screen
        column = screen.column_change
        if column == "ignore" or (
            column == "resize" and DecMode.ALLOW_80_132 not in self._modes
        ):
            return
        g = self._g
        if column == "clear":
            if g.primary and screen.erase_to_history:
                g.archive_display()
            g.goto(
                g.top if DecMode.ORIGIN in self._modes else 0,
                g.left if DecMode.ORIGIN in self._modes else 0,
            )
        else:
            size = geometry(g.size.rows, 132 if enabled else 80, self._config)
            if size != g.size:
                self._apply_resize(
                    self._prepare_resize(size, False, self._pixels), external=False
                )
                g = self._g
            if enabled:
                self._modes.add(DecMode.COLUMN)
            else:
                self._modes.discard(DecMode.COLUMN)
            g.top = g.left = 0
            g.bottom, g.right = size.rows - 1, size.cols - 1
            g.goto(0, 0)
            if DecMode.PRESERVE_ON_COLUMN_CHANGE in self._modes:
                return
        if screen.erase_severs_history_wrap:
            g._end_incoming(0)
        g.lines[:] = [g.blank(self._pen) for _ in range(g.size.rows)]
        g.clear_viewport_placements()
        self._notify_erase(Rect(0, 0, *g.size), events.EraseCause.ED)

    def _erase(
        self, command: t.Literal["ED", "EL"], mode: int, *, selective: bool
    ) -> None:
        g = self._g
        screen = self._config.profile.screen
        display = command == "ED"
        if display and mode == 3 and not selective:
            target = self._primary if screen.clear_primary_history_on_alt else g
            target.clear_history()
            return
        phantom = g._phantom
        if (
            display
            and not selective
            and (
                mode == 22
                or (
                    g.primary
                    and screen.erase_to_history
                    and (
                        mode == 2
                        or (mode == 0 and g.y == 0 and g.x == 0 and not phantom)
                    )
                )
            )
        ):
            g.archive_display()
            mode = 2
        if mode not in (0, 1, 2) or (not display and mode == 0 and phantom):
            return

        rows, cols = g.size
        if display:
            cause = events.EraseCause.DECSED if selective else events.EraseCause.ED
        else:
            cause = events.EraseCause.DECSEL if selective else events.EraseCause.EL
        areas: list[Rect] = []
        if mode == 0:
            if not phantom:
                areas.append(Rect(g.y, g.x, 1, cols - g.x))
            if display and g.y + 1 < rows:
                areas.append(Rect(g.y + 1, 0, rows - g.y - 1, cols))
        elif mode == 1:
            if display and g.y:
                areas.append(Rect(0, 0, g.y, cols))
            areas.append(Rect(g.y, 0, 1, cols if phantom else g.x + 1))
        elif display:
            if not selective:
                g.clear_viewport_placements()
            areas.append(Rect(0, 0, rows, cols))
        else:
            areas.append(Rect(g.y, 0, 1, cols))

        # ED1 clears the prefix before exposing the upper band to callbacks.
        defer_events = display and mode == 1
        for area in areas:
            for y in range(area.row, area.row + area.rows):
                g.erase(
                    y,
                    area.col,
                    area.col + area.cols,
                    self._pen,
                    selective,
                    command=command,
                )
            if not defer_events:
                self._notify_erase(area, cause)
        if defer_events:
            for area in areas:
                self._notify_erase(area, cause)
        g.pending = phantom
        g.anchor = None

    # CSI dispatch: route private/intermediate sequences first, then standard CSI.

    def _csi_mode_query(self, pre: str, zero: int) -> None:
        mode = _WIRE_MODES[pre].get(zero)
        status = 0 if mode is None else self._fixed_mode_status(mode)
        if status is None:
            status = 1 if mode in self._modes else 2
        self._reply(f"\x1b[{pre}{zero};{status}$y".encode())

    def _csi_modify_other_keys(
        self, g: Grid, pre: str, f: str, p: parser.Params, zero: int
    ) -> None:
        if not self._config.profile.input.modify_other_keys:
            return
        if pre == "?" and f == "m" and zero == 4:
            self._reply(f"\x1b[>4;{g.modify_other_keys}m".encode())
        elif pre == ">" and zero in (0, 4):
            g.modify_other_keys = min(2, p.get(1, 0)) if f == "m" and zero else 0

    def _csi_kitty_keyboard(
        self, g: Grid, pre: str, p: parser.Params, n: int, zero: int
    ) -> None:
        if not self._config.profile.input.kitty_keyboard:
            return
        if pre == "?":
            self._reply(f"\x1b[?{g.keys[-1]}u".encode())
        elif pre == ">":
            depth = self._config.limits.max_keyboard_depth
            fits = self._config.limits._within("max_keyboard_depth", len(g.keys))
            if depth:
                if not fits:
                    del g.keys[1]
                g.keys.append(zero & 31)
        elif pre == "<":
            del g.keys[max(1, len(g.keys) - n) :]
        elif pre == "=":
            mode = p.get(1)
            g.keys[-1] = (
                zero
                if mode == 1
                else g.keys[-1] | zero
                if mode == 2
                else g.keys[-1] & ~zero
            )

    def _csi_dsr(self, g: Grid, pre: str, zero: int) -> None:
        if zero == 6:
            relative = DecMode.ORIGIN in self._modes
            row = g.y + 1 - (g.top if relative else 0)
            col = g.x + 1 + int(g._phantom) - (g.left if relative else 0)
            self._reply(f"\x1b[{pre}{row};{col}R".encode())
        elif zero == 5 and not pre:
            self._reply(b"\x1b[0n")
        elif zero == 996 and pre == "?" and self._allow_color_queries:
            self._report_scheme(queried=True)

    def _csi_window_op(self, g: Grid, p: parser.Params, zero: int) -> None:
        if zero == 18:
            self._reply(f"\x1b[8;{g.size.rows};{g.size.cols}t".encode())
        elif zero in (14, 16):
            pix = self._pixels or CellPixels(0, 0)
            if zero == 14:
                height, width = pix.height * g.size.rows, pix.width * g.size.cols
                self._reply(f"\x1b[4;{height};{width}t".encode())
            else:
                self._reply(f"\x1b[6;{pix.height};{pix.width}t".encode())
        elif zero == 8:
            self._emit(
                events.WindowResizeRequested(
                    Size(p.get(1, g.size.rows), p.get(2, g.size.cols))
                )
            )
        elif zero in (22, 23):
            self._save_title(zero == 22, p.get(1, 0))
        elif zero == 21 and self._config.policy.allow_title_report:
            report = "".join(c for c in self._title if " " <= c <= "~" and c != "\\")
            self._reply(b"\x1b]l" + report.encode("ascii") + b"\x1b\\")

    def _csi_cursor_move(self, g: Grid, f: str, p: parser.Params, n: int) -> None:
        origin = DecMode.ORIGIN in self._modes
        if f in ("H", "f", "d", "G", "\x60"):
            keep_wrap = f == "d" and g._phantom
            y = n - 1 + (g.top if origin else 0)
            x = (p.get(1) if f in ("H", "f") else n) - 1 + (g.left if origin else 0)
            g.goto(
                g.y if f in ("G", "\x60") else min(y, g.bottom) if origin else y,
                g.x if f == "d" else min(x, g.right) if origin else x,
            )
            g.pending = keep_wrap
            return
        dy = {"A": -n, "B": n, "E": n, "F": -n, "e": n}.get(f, 0)
        dx = {"C": n, "a": n}.get(f, 0)
        y = g.y + dy
        if g.top <= g.y <= g.bottom:
            y = min(g.bottom, max(g.top, y))
        floor = g.left if g.x >= g.left else 0
        ceiling = g.right if g.x <= g.right else g.size.cols - 1
        if f in "ae" and not self._config.profile.screen.relative_horizontal_vertical:
            return
        if f in "ae" and not origin:
            g.goto(g.y + dy, g.x + dx)
        else:
            g.goto(y, floor if f in "EF" else min(ceiling, max(floor, g.x + dx)))

    def _csi_margins(self, g: Grid, f: str, p: parser.Params, n: int) -> None:
        origin = DecMode.ORIGIN in self._modes
        if f == "r":
            top = min(g.size.rows - 1, n - 1)
            bottom = min(g.size.rows - 1, p.get(1, g.size.rows) - 1)
            if 0 <= top < bottom < g.size.rows:
                g.top, g.bottom = top, bottom
                g.goto(top if origin else 0, g.left if origin else 0)
            return
        if DecMode.LEFT_RIGHT_MARGINS in self._modes and len(p.groups) <= 2:
            left = min(g.size.cols - 1, n - 1)
            right = min(g.size.cols - 1, p.get(1, g.size.cols) - 1)
            if 0 <= left < right < g.size.cols:
                g.left, g.right = left, right
                g.goto(g.top if origin else 0, g.left if origin else 0)
        elif (
            p.groups == ((None,),) or not self._config.profile.screen.left_right_margins
        ):
            self._save()

    def _csi_repeat(self, g: Grid, n: int) -> None:
        if not g.last:
            return
        s = g.last
        for repetitions in range(1, n + 1):
            if not self._config.profile.screen.rep_wraps and (
                g.pending
                or g.x + glyph_width(s, self._config.profile.unicode) > g.right + 1
            ):
                break
            if not self._config.limits._within("max_repeat", repetitions):
                break
            g.put(
                s,
                self._pen,
                self._link,
                self._protected,
                self._modes,
                on_scroll=self._scroll_observer,
            )

    def _csi(self, a: parser.Csi) -> None:
        g = self._g
        p = a.params
        f = a.final
        pre = a.prefix
        mid = a.intermediates
        n = p.get()
        zero = p.get(default=0)
        # Only plain CSI m accepts colon/semicolon SGR subparameters.
        if (f != "m" or mid or pre) and any(len(group) > 1 for group in p.groups):
            return
        if mid == "!" and f == "p":
            if self._config.profile.screen.dec_soft_reset:
                self._reset(True)
            return
        if mid == '"' and f == "q":
            self._protected = zero == 1
            return
        if mid == " " and f == "q":
            self._shape = "block" if n <= 2 else "underline" if n <= 4 else "bar"
            self._blinking = n in (0, 1, 3, 5)
            return
        if pre == "?" and f == "S" and not mid:
            self._graphics_settings(p)
            return
        if (
            mid == "$"
            and f == "p"
            and pre in ("", "?")
            and len(p.groups) == 1
            and self._config.profile.queries.mode_queries
        ):
            self._csi_mode_query(pre, zero)
            return
        if f in "hl" and not mid and pre in _WIRE_MODES:
            for group in p.groups:
                mode = _WIRE_MODES[pre].get(group[0] or 0)
                if mode is not None:
                    self._mode(mode, f == "h")
            return
        if pre in ("?", ">") and f in ("m", "n"):
            self._csi_modify_other_keys(g, pre, f, p, zero)
            if f == "m" or pre == ">":
                return
        if f == "m" and not pre:
            self._pen = sgr(self._pen, p.groups)
            return
        if f == "u" and pre:
            self._csi_kitty_keyboard(g, pre, p, n, zero)
            return
        if f == "n":
            if not mid and pre in ("", "?"):
                self._csi_dsr(g, pre, zero)
            return
        if f == "c" and zero == 0:
            self._reply(
                self._config.profile.identity.da2
                if pre == ">"
                else self._config.profile.identity.da1
            )
            return
        if f == "q" and pre == ">" and self._config.profile.identity.version_reply:
            self._reply(
                b"\x1bP>|"
                + self._config.profile.identity.version_reply.encode()
                + b"\x1b\\"
            )
            return
        if f == "t" and not pre and not mid:
            self._csi_window_op(g, p, zero)
            return
        if f in ("J", "K") and pre in ("", "?") and not mid:
            self._erase("ED" if f == "J" else "EL", zero, selective=pre == "?")
            return
        if pre == "?" and not mid and f in "sr":
            self._private_mode_store(p, restore=f == "r")
            return
        if pre or mid:
            # Disabled mode/version queries and DECRQCRA are silent no-ops.
            if (mid, f) not in (("$", "p"), ("*", "y")) and (pre, f) != (">", "q"):
                self._unhandled(f"CSI {pre}{mid}{f}")
            return
        if f in ("H", "f", "d", "G", "\x60", "A", "B", "C", "E", "F", "a", "e"):
            self._csi_cursor_move(g, f, p, n)
        elif f == "D":
            self._cursor_left(n, backspace=False)
        elif f in "IZ":
            self._tab(n if f == "I" else -n)
        elif f == "g":
            if zero == 3:
                g.tabs.clear()
            if zero == 0:
                g.tabs.discard(g.x)
        elif f in ("r", "s"):
            self._csi_margins(g, f, p, n)
        elif f == "u":
            self._restore()
        elif f in ("S", "T"):
            g.scroll(n if f == "S" else -n, self._pen, on_scroll=self._scroll_observer)
        elif f in ("L", "M"):
            if not (g.top <= g.y <= g.bottom and g.left <= g.x <= g.right):
                return
            g.scroll(
                -n if f == "L" else n,
                self._pen,
                top=g.y,
                save=False,
                on_scroll=self._scroll_observer,
            )
            if self._config.profile.screen.line_edits_home_column:
                g.goto(g.y, g.left)
        elif f in ("@", "P"):
            if not g._phantom:
                g.edit(n, f == "@", self._pen)
        elif f == "X":
            if not g._phantom:
                count = min(n, g.size.cols - g.x)
                g.erase(g.y, g.x, g.x + count, self._pen, command="ECH")
                self._notify_erase(Rect(g.y, g.x, 1, count), events.EraseCause.ECH)
                g.pending = False
        elif f == "b":
            self._csi_repeat(g, n)
        elif f != "c":
            self._unhandled(f"CSI {f}")

    def _directory(self, raw: bytes, family: str, spelling: str | None = None) -> None:
        self._cwd = reported(raw, family, spelling=spelling)
        self._emit(events.DirectoryChanged(self._cwd))

    def _command_output(self, run: _ShellRun, *, finished: bool) -> CommandOutput:
        grid, other = (
            (self._primary, self._alternate)
            if run.primary
            else (self._alternate, self._primary)
        )
        rows = [*grid.history, *grid.lines]
        first = last = None
        boundary = None
        count = 0
        for y, row in enumerate(rows):
            if row.identity == run.line:
                boundary = Position(y, run.col)
            for x, cell in enumerate(row):
                if cell.width and abs(cell._origin) > run.begin:
                    if first is None:
                        first = Position(y, x)
                    last = Position(y, x + cell.width)
                    count += 1
        complete = (
            finished
            and count == grid.glyph_sequence - run.begin
            and other.glyph_sequence == run.other_begin
        )
        if first is None or last is None:
            return CommandOutput("", complete)
        if boundary and boundary < first:
            first = boundary
        pieces = []
        for y in range(first.row, last.row + 1):
            row = rows[y]
            if y > first.row and not rows[y - 1].wrapped:
                pieces.append("\n")
            left = first.col if y == first.row else 0
            right = last.col if y == last.row else row.text_used
            pieces.append(row[left:right].text)
        return CommandOutput("".join(pieces), complete)

    def _shell_index(self) -> Shell:
        if not self._runs:
            return self._shell
        run = self._runs[-1]
        return dataclasses.replace(
            self._shell,
            current=Command(run.text, output=self._command_output(run, finished=False)),
        )

    def _shell_control(self, family: int, data: bytes) -> None:
        command, _, fields = data.partition(b";")
        value, _, nonce = fields.partition(b";")
        if family == 633 and command == b"E":
            self._pending_command = text = _shell_value(value)
            if not self._runs:
                self._shell = dataclasses.replace(self._shell, current=Command(text))
            self._emit(
                events.CommandReported(
                    text, nonce.decode("utf-8", "replace") if nonce else None
                )
            )
            return
        if family == 633 and command == b"P":
            name, sep, raw = value.partition(b"=")
            if sep:
                value_text = _shell_value(raw)
                if name == b"Cwd":
                    self._directory(raw, "OSC 633", value_text)
                else:
                    self._emit(
                        events.ShellPropertyChanged(
                            name.decode("utf-8", "replace"), value_text
                        )
                    )
            return
        if command not in (b"A", b"B", b"C", b"D"):
            return
        kind = command.decode("ascii")
        grid = self._g
        secondary = bool({b"k=s", b"k=r", b"k=c"}.intersection(fields.split(b";")))
        where = (
            kind,
            grid.primary,
            grid.lines[grid.y].identity,
            grid.x,
            grid.glyph_sequence,
            kind == "A" and secondary,
        )
        code = (
            int(value)
            if command == b"D" and re.fullmatch(rb"-?[0-9]{1,10}", value)
            else None
        )
        if (
            self._last_mark
            and self._last_mark[0] != family
            and self._last_mark[1:] == where
        ):
            self._last_mark = None
            last = self._shell.last_finished
            if code is not None and grid.zones and grid.zones[-1].exit_code is None:
                grid.zones = (
                    *grid.zones[:-1],
                    dataclasses.replace(grid.zones[-1], exit_code=code),
                )
            if (
                kind == "D"
                and code is not None
                and last is not None
                and last.exit_code is None
            ):
                updated = dataclasses.replace(last, exit_code=code)
                commands = self._shell.commands
                self._shell = dataclasses.replace(
                    self._shell,
                    last_finished=updated,
                    commands=(*commands[:-1], updated) if commands else (),
                )
            return
        self._last_mark = (family, *where)
        self._flags |= Boundary.PROMPT_MARK
        limit = self._config.limits.max_shell_marks
        mark = events.PromptMark(
            kind, Position(grid.y, grid.x), code, abs_row=grid.viewport_origin + grid.y
        )
        if grid.primary:
            self._config.limits._clamp("max_shell_marks", len(grid.zones) + 1)
            if limit:
                grid.zones = (*grid.zones, mark.zone)[-limit:]
        self._emit(mark)
        if kind == "A" and not secondary:
            self._prune_statuses()
        if kind == "C":
            self._runs.append(
                _ShellRun(
                    self._pending_command,
                    grid.primary,
                    grid.lines[grid.y].identity,
                    grid.x + int(grid.pending),
                    grid.glyph_sequence,
                    (self._alternate if grid.primary else self._primary).glyph_sequence,
                )
            )
            self._pending_command = None
            if len(self._runs) > 1:
                self._config.limits._clamp("max_shell_marks", len(self._runs), floor=1)
            del self._runs[: -max(1, limit)]
            self._shell = dataclasses.replace(self._shell, current=None)
        elif kind == "D":
            run = self._runs.pop() if self._runs else None
            done = Command(
                run.text if run is not None else self._pending_command,
                code,
                self._command_output(run, finished=True)
                if run
                else CommandOutput("", False),
            )
            self._pending_command = None
            self._config.limits._clamp("max_shell_marks", len(self._shell.commands) + 1)
            retained = (*self._shell.commands, done)[-limit:] if limit else ()
            self._shell = Shell(None, done, retained)

    def _save_title(self, push: bool, selector: int) -> None:
        changed = {}
        for target, value in ((1, self._icon_title), (2, self._title)):
            if selector not in (0, target):
                continue
            stack = self._saved_titles[target]
            if push:
                if value is not None and len(stack) < 16:
                    stack.append(value)
            elif stack:
                changed[target] = stack.pop()
        if 1 in changed:
            self._icon_title = changed[1]
        if 2 in changed:
            self._title = changed[2]
        if len(changed) == 2 and self._icon_title == self._title:
            self._emit(events.TitleChanged(self._title, "both"))
        else:
            for key, title in changed.items():
                self._emit(events.TitleChanged(title, "icon" if key == 1 else "window"))

    def _osc(self, a: parser.Osc) -> None:
        code, data = a.code, a.data
        text = data.decode(self._parser.encoding, "replace")
        policy = self._config.policy
        if code in (0, 1, 2):
            if code != 1:
                self._title = text
            if code != 2:
                self._icon_title = text
            self._emit(
                events.TitleChanged(text, {0: "both", 1: "icon", 2: "window"}[code])
            )
        elif code == 7:
            self._directory(data, "OSC 7")
        elif code == 8:
            self._link = _hyperlink(text)
        elif code == 52:
            selection, delimiter, value = data.partition(b";")
            if not delimiter:
                return
            sel = self._clipboard_target(selection, query=value == b"?")
            if sel is None:
                return
            if value == b"?":
                self._clipboard_read(sel, None)
            elif policy.clipboard_write:
                try:
                    decoded = base64.b64decode(value)
                except binascii.Error:
                    return
                if not self._config.limits._within("max_transfer_bytes", len(decoded)):
                    self._diag("limit", "clipboard transfer")
                    return
                self._emit(
                    events.ClipboardWrite(sel, decoded.decode("utf-8", "replace"))
                )
        elif code == 5522:
            query = _clipboard.mime_read(data)
            if query is not None:
                self._clipboard_read(query.selection, query)
        elif code in (10, 11, 12, 4, 104, 110, 111, 112):
            self._color(code, text, a.terminator)
        elif code in (133, 633):
            self._shell_control(code, data)
        elif code == 9 and data.startswith(b"9;"):
            self._directory(data[2:], "OSC 9;9")
        elif code == 1337 and text.startswith("CurrentDir="):
            self._directory(data[11:], "OSC 1337")
        elif code == 7501:
            if data == b"?":
                queries = self._config.profile.queries
                if queries.status_queries and queries.rex_capabilities:
                    caps = queries.rex_capabilities.encode()
                    self._reply(b"\x1b]7501;" + caps + a.terminator)
                return
            report = _report(data, self._statuses)
            if report is not None:
                self._native_status = True
                key, record = report
                if record is not None:
                    self._store_status(record)
                else:
                    victims = [
                        k
                        for k in self._statuses
                        if not key or k == key or k.startswith(key + "/")
                    ]
                    for victim in victims:
                        self._remove_status(victim)
        elif (
            code == 9
            and data.startswith(b"4;")
            and data[2:].partition(b";")[0] in (b"0", b"1", b"2", b"3", b"4")
        ):
            self._legacy_progress(data[2:])
        elif code in (9, 99, 777):
            result = _notifications.consume(
                code, data, a.terminator, self._notices, policy, self._config.limits
            )
            if isinstance(result, bytes):
                self._reply(result)
            elif result is not None:
                self._emit(result)
        elif code != 1337:
            self._unhandled(f"OSC {code}")

    def _clipboard_target(self, raw: bytes, *, query: bool) -> str | None:
        if query and self._recorded_clipboard_targets:
            # An older journal may contain an approval for the literal guest target.
            spelling = raw.decode("ascii", "replace")
            if spelling in self._recorded_clipboard_targets:
                return spelling
        if re.fullmatch(rb"[cpqs0-7]{0,16}", raw) is None:
            return None
        return (raw or b"c").decode("ascii")

    def _clipboard_read(self, selection: str, mime: _clipboard.MimeRead | None) -> None:
        ask = self._config.policy.clipboard_read == "ask" and self._on_event is not None
        if mime is None and not ask:
            return
        limits = self._config.limits
        busy = ask and not limits._within(
            "max_pending_requests", len(self._requests) + 1
        )
        if not ask or busy:
            if mime is not None and self._config.policy.emit_replies:
                status = b"EBUSY" if busy else b"EPERM"
                try:
                    reply = _clipboard.refusal(
                        mime.request_id, status, limits, len(self._replies)
                    )
                except _clipboard.ReplyLimitError as exc:
                    self._diag("limit", str(exc))
                else:
                    self._reply(reply)
            if busy:
                self._diag("limit", "outstanding clipboard decisions")
            return
        resolve = self._request_owner or self._answer
        request = events.ClipboardRead(selection, resolve)
        if mime is not None:
            request._mime = mime
            request._reply_mime = resolve
        self._requests.add(request)
        self._emit(request)

    def _answer(self, request: events.ClipboardRead, text: _clipboard.Decision) -> None:
        if self._eng is not None:
            self._quiesce_native()
        if request not in self._requests:
            msg = "clipboard decision expired"
            raise RequestExpired(msg)
        self._requests.remove(request)
        mime = request._mime
        if not self._config.policy.emit_replies:
            text = None
        elif mime and isinstance(text, _clipboard.MimeAnswer):
            if mime.mime_types == (".",) and text.name != ".":
                text = _clipboard.MimeAnswer(".", text.name)
            elif text.name not in mime.mime_types:
                text = _clipboard.MimeAnswer("", "")
        try:
            raw = (
                _clipboard.answer(
                    request.selection,
                    mime,
                    text,
                    self._config.limits,
                    len(self._replies),
                )
                if self._config.policy.emit_replies
                else b""
            )
        except _clipboard.ReplyLimitError as exc:
            self._journal(
                "clipboard_limit",
                (
                    request.protocol,
                    request.selection,
                    request.request_id,
                    request.mime_types,
                    str(exc),
                ),
            )
            self._diag("limit", str(exc))
            return
        if mime is None:
            self._journal("answer", (request.selection, text))
        elif isinstance(text, _clipboard.MimeAnswer):
            self._journal(
                "mime_answer",
                (
                    request.selection,
                    request.request_id,
                    request.mime_types,
                    text.name,
                    text.value,
                ),
            )
        else:
            self._journal(
                "mime_answer",
                (
                    request.selection,
                    request.request_id,
                    request.mime_types,
                    "text/plain",
                    text,
                ),
            )
        if raw:
            self._reply(raw)

    def _status_change(self, key: str, record: ProgramStatus | None) -> None:
        self._flags |= Boundary.STATUS
        self._emit(events.StatusChanged(key, record))

    def _remove_status(self, key: str) -> None:
        if self._statuses.pop(key, None) is not None:
            self._status_change(key, None)

    def _store_status(self, record: ProgramStatus) -> None:
        key = record.id
        if self._statuses.get(key) == record:
            return
        if key not in self._statuses and not self._config.limits._within(
            "max_status_records", len(self._statuses) + 1
        ):
            removable = next((k for k in self._statuses if k), None)
            if removable is None:
                self._diag("limit", "status records")
                return
            self._remove_status(removable)
        self._statuses[key] = record
        self._status_change(key, record)

    def _transient_status_ids(self) -> tuple[str, ...]:
        return tuple(
            key
            for key, record in self._statuses.items()
            if record.state in {"working", "blocked", "idle"}
        )

    def _prune_statuses(self) -> None:
        for key in self._transient_status_ids():
            self._remove_status(key)

    def notify_process_exit(self) -> None:
        """Clear transient foreground tasks when the host reaps its direct child."""
        if self._eng is not None:
            self._quiesce_native()
        self._journal("process_exit")
        self._prune_statuses()
        self._publish()

    def _legacy_progress(self, data: bytes) -> None:
        if self._native_status:
            return
        mode, _, value = data.partition(b";")
        if mode == b"0":
            self._remove_status("")
            return
        modes = {
            b"1": StatusState.WORKING,
            b"2": StatusState.ERROR,
            b"3": StatusState.WORKING,
            b"4": StatusState.BLOCKED,
        }
        if mode in modes:
            number = int(value) if value.isdigit() and len(value) <= 4 else None
            progress = min(100, number) if number is not None and mode != b"3" else None
            self._store_status(ProgramStatus("", modes[mode], progress))

    def _refresh_theme(self) -> None:
        host = self._host_theme
        if not self._guest_palette and not self._guest_colors:
            self._theme = host
            return
        palette = list(host.palette)
        for index, rgb in self._guest_palette.items():
            palette[index] = rgb
        self._theme = dataclasses.replace(
            host,
            palette=tuple(palette),
            foreground=self._guest_colors.get(10, host.foreground),
            background=self._guest_colors.get(11, host.background),
            cursor=self._guest_colors.get(12, host.cursor),
        )

    def _color(self, code: int, text: str, term: bytes) -> None:
        if code == 104:
            slots = [s for s in text.split(";") if s]
            if not slots:
                self._guest_palette.clear()
            for slot in slots:
                if (index := _palette_index(slot)) is not None:
                    self._guest_palette.pop(index, None)
        elif 110 <= code <= 112:
            if not text:
                self._guest_colors.pop(code - 100, None)
        elif code == 4:
            pieces = iter(text.split(";"))
            for slot, spec in zip(pieces, pieces, strict=False):
                index = _palette_index(slot)
                if index is None:
                    break
                if spec == "?":
                    color = self._guest_palette.get(
                        index, self._host_theme.palette[index]
                    )
                    self._color_reply(f"4;{index}", color, term)
                elif (rgb := _parse_rgb(spec)) is not None:
                    self._guest_palette[index] = rgb
                else:
                    break
        else:
            base = (
                self._host_theme.foreground,
                self._host_theme.background,
                self._host_theme.cursor,
            )
            for slot, spec in zip(range(code, 13), text.split(";"), strict=False):
                if spec == "?":
                    self._color_reply(
                        str(slot), self._guest_colors.get(slot, base[slot - 10]), term
                    )
                elif (rgb := _parse_rgb(spec)) is not None:
                    self._guest_colors[slot] = rgb
                else:
                    break
        self._refresh_theme()

    @property
    def _allow_color_queries(self) -> bool:
        return (
            self._config.profile.queries.color_queries
            and self._config.policy.allow_color_queries
        )

    def _color_reply(self, selector: str, rgb: RGB, terminator: bytes) -> None:
        if self._allow_color_queries:
            components = "/".join(f"{c * 257:04x}" for c in rgb)
            self._reply(
                f"\x1b]{selector};rgb:{components}".encode("ascii") + terminator
            )

    def _graphics_settings(self, p: parser.Params) -> None:
        q = self._config.profile.queries
        if q.sixel_registers is None:
            return
        item, action = p.get(0), p.get(1)
        fields: tuple[int, ...]
        if item not in (1, 2, 3):
            fields = (1,)
        elif action not in (1, 2, 3, 4):
            fields = (2,)
        elif (
            not self._config.policy.track_graphics
            or item == 3
            or (item == 2 and not q.sixel_geometry)
            or (action == 3 and not q.set_sixel_registers)
        ):
            fields = (3,)
        elif item == 1:
            if action == 2:
                self._sixel_colors = q.sixel_registers
            elif action == 3:
                self._sixel_colors = max(2, min(q.maximum_sixel_registers, p.get(2)))
            value = q.maximum_sixel_registers if action == 4 else self._sixel_colors
            fields = (0, value if value is not None else q.sixel_registers)
        else:
            limits = self._config.limits
            if action == 2:
                self._sixel_canvas = None
            elif action == 3:
                self._sixel_canvas = (
                    limits._clamp("max_image_dimension", p.get(2)),
                    limits._clamp("max_image_dimension", p.get(3)),
                )
            if not self._config.policy.emit_replies:
                return
            if action == 4:
                cap = (
                    limits._clamp(
                        "max_image_dimension", limits.sender.max_image_dimension
                    )
                    if isinstance(limits, _ReplayLimits)
                    else limits.max_image_dimension
                )
                canvas = (cap, cap)
            elif self._sixel_canvas:
                canvas = self._sixel_canvas
            else:
                pix = self._pixels or CellPixels(8, 16)
                canvas = (
                    limits._clamp("max_image_dimension", pix.width * self._g.size.cols),
                    limits._clamp(
                        "max_image_dimension", pix.height * self._g.size.rows
                    ),
                )
            fields = (0, *canvas)
        self._reply(("\x1b[?" + ";".join(map(str, (item, *fields))) + "S").encode())

    def _dcs(self, a: parser.Dcs) -> None:
        if (
            a.intermediates == "$"
            and a.final == "q"
            and self._config.profile.queries.decrqss
        ):
            shape = {"block": 1, "underline": 3, "bar": 5}[self._shape] + int(
                not self._blinking
            )
            vals = {
                b"m": wire(self._pen)[2:].encode(),
                b" q": f"{shape} q".encode(),
                b"r": f"{self._g.top + 1};{self._g.bottom + 1}r".encode(),
                b'"q': b'1"q' if self._protected else b'0"q',
            }
            if DecMode.LEFT_RIGHT_MARGINS in self._modes:
                vals[b"s"] = f"{self._g.left + 1};{self._g.right + 1}s".encode()
            self._reply(
                b"\x1bP"
                + (b"1$r" + vals[a.data] if a.data in vals else b"0$r")
                + b"\x1b\\"
            )
        elif (
            a.intermediates == "+"
            and a.final == "q"
            and self._config.profile.queries.xtgettcap
        ):
            name = (
                self._config.profile.queries.terminfo_name
                or self._config.profile.identity.term
            )
            values = {**_TERMCAPS, b"TN": name.encode()}
            for token in a.data.split(b";"):
                if not token:
                    continue
                try:
                    key = binascii.unhexlify(token)
                except binascii.Error:
                    key = b""
                reply = b"0+r"
                if key in values:
                    reply = b"1+r" + key.hex().encode()
                    value = values[key]
                    if value is not None:
                        reply += b"=" + value.hex().encode()
                self._reply(b"\x1bP" + reply + b"\x1b\\")
        elif (
            a.final == "q"
            and not a.intermediates
            and self._config.policy.track_graphics
        ):
            width, height = scan_sixel_geometry(a.data, max_dimension=65_535)
            if width and height:
                try:
                    self._place("sixel", self._next_graphic_id(), width, height, {})
                except _ImageLimitError as exc:
                    self._diag("limit", str(exc))
        elif (
            a.final == "t"
            and not a.prefix
            and not a.intermediates
            and a.params.groups == ((None,),)
            and a.data.startswith(b"mux;")
        ):
            if self._config.policy.allow_passthrough:
                self._emit(events.Passthrough(a.data[4:]))
        elif a.final != "q" or a.intermediates not in ("", "$", "+"):
            self._unhandled(f"DCS {a.prefix}{a.intermediates}{a.final}")

    def _live_placements(self) -> abc.Iterator[Placement]:
        yield from self._primary.placements
        yield from self._alternate.placements

    def _next_graphic_id(self) -> int:
        placed = {p.image_id for p in self._live_placements()}
        # One more candidate than the number of owners must include a free ID.
        owners = len(self._images) + len(self._transfers) + len(placed)
        ident = self._next_image or 1 << 31
        for _ in range(min(_MAX_IDENTIFIER, owners + 1)):
            ident = ident % _MAX_IDENTIFIER + 1
            if (
                ident not in self._images
                and ident not in self._transfers
                and ident not in placed
            ):
                self._next_image = ident
                return ident
        msg = "image ID space exhausted"
        raise _ImageLimitError(msg)

    def _drop_graphics(self, match: abc.Callable[[Placement], bool]) -> set[int]:
        grid = self._g
        before = grid.placements
        grid.placements = _anchored([p for p in before if not match(p)])
        remaining = {id(p) for p in grid.placements}
        return {p.image_id for p in before if id(p) not in remaining}

    def _place(
        self,
        proto: GraphicsProtocol,
        ident: int,
        width: int,
        height: int,
        attrs: dict[str, str],
    ) -> None:
        g = self._g
        if not self._config.limits._within("max_image_dimension", max(width, height)):
            msg = "image exceeds dimension limit"
            raise _ImageLimitError(msg)
        pid, virtual = _integer(attrs, "p"), bool(_integer(attrs, "U"))
        pixels = self._pixels or CellPixels(8, 16)
        sx, sy = max(0, _integer(attrs, "x")), max(0, _integer(attrs, "y"))
        sw = min(_integer(attrs, "w") or width, width - sx)
        sh = min(_integer(attrs, "h") or height, height - sy)
        ox = min(pixels.width - 1, max(0, _integer(attrs, "X")))
        oy = min(pixels.height - 1, max(0, _integer(attrs, "Y")))
        if min(sw, sh) <= 0:
            msg = "image source lies outside the raster"
            raise ValueError(msg)
        cols, rows = max(0, _integer(attrs, "c")), max(0, _integer(attrs, "r"))
        draw_w, draw_h = sw, sh
        if cols and not rows:
            draw_h = (max(1, cols * pixels.width - ox) * sh + sw - 1) // sw
        if rows and not cols:
            draw_w = (max(1, rows * pixels.height - oy) * sw + sh - 1) // sh
        cols = min(
            g.size.cols * 4, cols or (draw_w + ox + pixels.width - 1) // pixels.width
        )
        rows = self._config.limits._clamp(
            "max_image_dimension",
            rows or (draw_h + oy + pixels.height - 1) // pixels.height,
        )
        parent_key = (
            (_integer(attrs, "P"), _integer(attrs, "Q")) if "P" in attrs else None
        )
        offset = Position(_integer(attrs, "V"), _integer(attrs, "H"))
        parent = None
        if parent_key is not None:
            if virtual:
                msg = "virtual placement cannot be relative"
                raise ValueError(msg)
            numbered = {}
            latest = {}
            for placed in g.placements:
                if placed.protocol == "kitty" and not placed.virtual:
                    numbered[placed.image_id, placed.placement_id] = placed
                    latest[placed.image_id] = placed

            def resolve(key: tuple[int, int]) -> Placement | None:
                return numbered.get(key) if key[1] else latest.get(key[0])

            parent = resolve(parent_key)
            if parent is None:
                msg = "ENOPARENT:parent placement not found"
                raise ValueError(msg)
            if parent.image_id == ident:
                # An image-relative child cannot become its own newest parent.
                parent_key = parent.image_id, parent.placement_id
            ancestor: Placement | None = parent
            seen = {(ident, pid)}
            while ancestor is not None:
                key = ancestor.image_id, ancestor.placement_id
                if key in seen:
                    msg = "ECYCLE:cyclic parent placement"
                    raise ValueError(msg)
                seen.add(key)
                ancestor = resolve(ancestor.parent) if ancestor.parent else None
        if pid:
            if virtual:
                self._drop_graphics(
                    lambda p: p.image_id == ident and p.placement_id == pid
                )
            else:
                g.placements = [
                    p
                    for p in g.placements
                    if (p.image_id, p.placement_id) != (ident, pid)
                ]
        if not self._config.limits._within("max_placements", len(g.placements) + 1):
            msg = "graphics placement budget"
            raise _ImageLimitError(msg)
        row, col = g.y + g.viewport_origin, g.x
        clip_to_margin = False
        if parent is not None:
            row, col = parent.rect.row + offset.row, parent.rect.col + offset.col
        elif proto == "sixel" and DecMode.SIXEL_DISPLAY in self._modes:
            row, col = g.viewport_origin, 0
        elif not virtual and not _integer(attrs, "C"):
            sixel = proto == "sixel"
            clip_to_margin = 0 < g.top <= g.y <= g.bottom
            anchor = g.advance_graphic(
                rows if sixel else rows - 1,
                0 if sixel else col + cols,
                self._pen,
                on_scroll=self._scroll_observer,
            )
            row = g.viewport_origin + anchor
        p = Placement(
            proto,
            ident,
            pid,
            Rect(row, col, rows, cols),
            _integer(attrs, "z"),
            (width, height),
            virtual,
            parent_key,
            offset,
            source_x=sx,
            source_y=sy,
            source_width=sw,
            source_height=sh,
            cell_offset_x=ox,
            cell_offset_y=oy,
        )
        part = _crop(
            p,
            row,
            col,
            g.viewport_origin + g.top
            if clip_to_margin
            else g.viewport_origin - len(g.history),
            g.viewport_origin + g.size.rows,
            g.size.cols,
        )
        if part is not None:
            g.placements.append(part)
            self._emit(events.GraphicChanged(part))

    def _graphic_reply(
        self, attrs: dict[str, str], message: str, *, assigned: int = 0
    ) -> None:
        ids = {k: n for k in ("i", "I", "p") if (n := _identifier(attrs.get(k, "")))}
        if (
            not ("i" in ids or "I" in ids)
            or (attrs.get("q") in {"1", "2"} and message == "OK")
            or attrs.get("q") == "2"
        ):
            return
        if assigned:
            ids["i"] = assigned
        keys = [f"{k}={ids[k]}" for k in ("i", "I", "p") if k in ids]
        self._reply(
            ("\x1b_G" + ",".join(keys) + ";" + message + "\x1b\\").encode("ascii")
        )

    def _delete_graphics(self, attrs: dict[str, str], ident: int) -> None:
        raw = attrs.get("d", "a")
        mode = raw.lower()
        pid = _integer(attrs, "p")
        x, y = _integer(attrs, "x") - 1, _integer(attrs, "y") - 1
        g = self._g
        row = g.viewport_origin + y
        if mode == "c":
            row, x = g.viewport_origin + g.y, g.x
        z = _integer(attrs, "z")

        def matches(p: Placement) -> bool:
            if p.protocol != "kitty":
                return False
            if mode in {"i", "n"}:
                return p.image_id == ident and (not pid or pid == p.placement_id)
            if mode in {"p", "c", "q"}:
                return p.occupies(row, x) and (mode != "q" or p.z_index == z)
            if mode == "x":
                return p.rect.col <= x < p.rect.col + p.rect.cols
            if mode == "y":
                return y >= 0 and p.rect.row <= row < p.rect.row + p.rect.rows
            if mode == "z":
                return p.z_index == z
            return mode == "a"

        selected = self._drop_graphics(matches)
        if raw.isupper():
            if mode == "a":
                selected.update(self._images)
                selected.update(self._transfers)
            elif mode == "n":
                selected.add(-_integer(attrs, "I"))
                selected.add(ident)
            elif mode == "i":
                selected.add(ident)
            selected.difference_update(
                p.image_id for p in self._live_placements() if p.protocol == "kitty"
            )
            for image in selected:
                self._images.pop(image, None)
                self._numbered_images.pop(image, None)
                self._transfers.pop(image, None)
                self._transfer_sizes.pop(image, None)

    def _apc(self, data: bytes) -> None:
        if not data.startswith(b"G"):
            self._unhandled("APC")
            return
        if not self._config.policy.track_graphics:
            return
        control, _, body = data[1:].partition(b";")
        attrs = dict(
            part.split("=", 1)
            for part in control.decode("ascii", "replace").split(",")
            if "=" in part
        )
        try:
            self._kitty(attrs, body)
        except _ImageLimitError as exc:
            self._diag("limit", str(exc))
            self._graphic_reply(attrs, "ENOSPC:graphics budget exceeded")
        except (ValueError, zlib.error) as exc:
            description = str(exc)
            prefix = (
                "" if description.startswith(("ENOPARENT:", "ECYCLE:")) else "EINVAL:"
            )
            self._graphic_reply(
                attrs, prefix + description.encode("ascii", "replace").decode()
            )

    def _kitty(self, attrs: dict[str, str], body: bytes) -> None:
        ident = _identifier(attrs.get("i", ""))
        number = _identifier(attrs.get("I", ""))
        key = ident or -(number or 0)
        more = bool(_integer(attrs, "m"))
        if (
            self._transfers
            and "a" not in attrs
            and "m" in attrs
            and key not in self._transfers
        ):
            last = next(reversed(self._transfers))
            if not key or (number and last > 0 and len(self._transfers) == 1):
                key = last

        invalid = next(
            (k for k in _KITTY_IDENTIFIERS if _identifier(attrs.get(k, "")) is None),
            None,
        )
        if key in self._transfers and ("a" not in attrs or more):
            first, previous = self._transfers.pop(key)
            self._transfer_sizes.pop(key)
            quiet = max(
                (
                    q
                    for q in (first.get("q", ""), attrs.get("q", ""))
                    if q in ("1", "2")
                ),
                default="0",
            )
            # The first packet owns existing fields. A continuation may add a placement.
            attrs.update(first)
            attrs["q"] = quiet
            body = previous + body

        if invalid is not None:
            msg = f"invalid uint32 {invalid}"
            raise ValueError(msg)
        ident, number = _integer(attrs, "i"), _integer(attrs, "I")
        if ident and number:
            msg = "cannot specify both i and I"
            raise ValueError(msg)
        action = attrs.get("a", "t")
        if number and action in {"d", "p"}:
            ident = next(
                (i for i, n in reversed(self._numbered_images.items()) if n == number),
                0,
            )
        if action == "d":
            self._delete_graphics(attrs, ident)
            return
        if action not in {"t", "T", "p", "q"}:
            msg = "unsupported graphics action"
            raise ValueError(msg)
        if action == "q" and not ident:
            if number:
                self._graphic_reply(attrs, "EINVAL:image ID required for query")
            return
        if attrs.get("t", "d") != "d":
            msg = f"unsupported transmission medium {attrs['t']!r}"
            raise ValueError(msg)
        limits = self._config.limits
        budget = _TransferBudget(limits, sum(self._transfer_sizes.values()))
        charge = (
            _pending_charge(attrs, body, budget.measuring_ceiling())
            if more
            else _encoded_charge(body)
        )
        budget.require(charge)
        if more:
            if not limits._within("max_images", len(self._transfers) + 1):
                msg = "too many unfinished images"
                raise _ImageLimitError(msg)
            self._transfers[key] = attrs, body
            self._transfer_sizes[key] = charge
            return
        if action == "p":
            if ident not in self._images:
                self._graphic_reply(attrs, "ENOENT:unknown image")
                return
            self._place("kitty", ident, *self._images[ident], attrs)
            self._graphic_reply(attrs, "OK", assigned=ident)
            return
        width, height, decoded = _image(attrs, body, budget)
        if action != "q":
            if not ident:
                ident = self._next_graphic_id()
            if ident not in self._images and not limits._within(
                "max_images", len(self._images) + 1
            ):
                msg = "image count exceeded"
                raise _ImageLimitError(msg)
            self._drop_graphics(lambda p: p.image_id == ident and p.protocol == "kitty")
            if decoded:
                self._images[ident] = (width, height)
                self._numbered_images.pop(ident, None)
                if number:
                    self._numbered_images[ident] = number
            if action == "T":
                self._place("kitty", ident, width, height, attrs)
        self._graphic_reply(
            attrs,
            "OK" if decoded else "EINVAL:PNG contains dimensions only",
            assigned=ident,
        )


def render(
    data: abc.Buffer | str,
    /,
    *,
    rows: int = 24,
    cols: int = 80,
    config: Config = _DEFAULT_CONFIG,
    unwrap: bool = False,
) -> str:
    """Return the final viewport text after feeding a complete stream.

    Parameters
    ----------
    data
        Complete byte stream or string (encoded using ``config.encoding``).
    rows
        Target viewport row count.
    cols
        Target viewport column count.
    config
        Optional terminal configuration.
    unwrap
        Join soft-wrapped physical rows into logical lines in the output.

    Returns
    -------
    str
        Final viewport text after feeding ``data`` and closing the stream.
    """
    term = Terminal(rows=rows, cols=cols, config=config)
    term.feed(data.encode(config.encoding) if isinstance(data, str) else data)
    term.finish()
    return term.frame.logical_text if unwrap else term.frame.text


def strip(data: abc.Buffer | str, /) -> str:
    """Return printable text (plus tabs and newlines) in arrival order.

    Parameters
    ----------
    data
        Byte buffer or UTF-8 string containing VT sequences.

    Returns
    -------
    str
        Printable text plus horizontal tabs and newlines in arrival order.
    """
    p = parser.Parser()
    actions = p.feed(data.encode() if isinstance(data, str) else data) + p.finish()
    return "".join(
        a.text
        if isinstance(a, parser.Print)
        else chr(a.byte)
        if isinstance(a, parser.Execute) and a.byte in (9, 10)
        else ""
        for a in actions
    )


__all__ = ["Boundary", "HoldToken", "Step", "Terminal", "render", "strip"]
