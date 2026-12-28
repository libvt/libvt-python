"""Native emulation of packed rows with lazy publication.

The engine owns the viewport between transfers to Python. It applies printable
ASCII, line controls, styled text (SGR), cursor movement, erasure, REP and opaque
control strings. The binding counts the bytes the engine accepted before it
seals the read. A split sequence stays in the engine until more input arrives.

When the engine stops at a sequence it cannot handle, the binding adopts the
viewport and replays any pending bytes through the Python parser. Python can
return the rest of the read to the engine. Finished OSC 0, 1, 2 and 8 tokens
let the binding update titles and links without transferring the viewport.

A terminal reads the latest sealed frame through its binding. A change that needs
the Python grid first transfers the viewport back. The terminal, its grid and
the published :class:`~libvt.Frame` keep their types throughout.
"""

from __future__ import annotations

import collections
import copy
import dataclasses
import hashlib
import importlib
import importlib.util
import os
import re
import sys
import threading
import typing as t
import warnings
import weakref
import zlib
from collections import abc
from pathlib import Path

from .. import _implementation
from .._implementation import NativeAdmissionError
from .._packed import _COLUMN, PackedRow, blank_columns, blank_metrics
from ..config import Limits
from ..frame import (
    BLANK,
    Cell,
    Frame,
    Position,
    Revision,
    Row,
    Run,
    _Snapshot,
)
from ..grid import Grid, _same_origins, _same_row_objects
from ..modes import ModeSet
from ..observation import frame_bytes
from ..parser import Print, _AbortedOsc
from ..recorder import _passive_recorder
from ..style import RGB, AnsiColor, Hyperlink, Indexed, Style, UnderlineStyle
from ..terminal import Boundary, HoldToken, Terminal, _hyperlink

if t.TYPE_CHECKING:
    from .._packed import Viewport
    from ..config import ScreenBehavior
    from ..parser import Parser, _Token

_ABI = 7008
_MAX_VIEWPORT_BYTES = 4 * 1024 * 1024
_MAX_DIMENSION = 4096
_CONTROLS = frozenset((7, 8, 9, 10, 11, 12, 13))
_LAST_OPAQUE = -2
_LAST_CLUSTER = -3
_DSR = 1_000_000  # token code of CSI 5 n and CSI 6 n: base + parameter
# Private modes whose only effect on the terminal is a flag in its mode set (for mode 7,
# also the engine's autowrap). The engine hands each to the host as a token and goes on.
_FLAG_MODES = (1, 6, 7, 8, 25, 66, 67, 1004, 2004)
_REENTRY_BYTES_PER_ROW = 64  # see NativeBinding._python
_EDIT = re.compile(rb"\x1b\[[0-9]*[@LMPST]")
_ERASE_OR_REPEAT = re.compile(rb"\x1b\[[0-9;:?]*[JKXb]")
_PRINTABLE_ASCII = bytes(range(0x20, 0x7F))
_START_MODES = frozenset((*_FLAG_MODES, 2026))
_PRIVATE = re.compile(rb"\x1b\[\?([0-9]{1,4})[hl]")
_MODE = 2_000_000  # token code of CSI ? n h and l: base + 2 n + (1 for h)
_ANSI = 3_000_000  # token code of CSI n h and l, n in (4, 20): base + 2 n + (1 for h)
_OWN_ANSI = 2048  # bit of ANSI mode n in the owned-mode bitmap: base + n
_CLAIMED = -(1 << 63)  # feed and apply return this when a restore claimed the engine


def _same_metadata(prior: Frame, template: Frame) -> bool:
    """Compare everything except the rows and cursor position the engine tracks.

    Python can finish a control before the engine resumes in the same read.
    A later token must retain that change until it is published.
    """
    cursor = prior.cursor
    assert cursor is not None
    assert template.cursor is not None
    return prior._last_clear == template._last_clear and prior == dataclasses.replace(
        template,
        grid=prior.grid,
        history=prior.history,
        cursor=dataclasses.replace(
            template.cursor, position=cursor.position, pending_wrap=cursor.pending_wrap
        ),
    )


def _set_metadata(term: Terminal, eng: _Engine, template: Frame) -> None:
    state = term.__dict__
    state["_native_template"] = template
    eng.set_meta(
        frame_bytes(template, 0) - sum(row._retained_bytes for row in template.grid),
        "_native_inactive" in state
        or not _same_metadata(state["_frame"]._template, template),
    )


def _escape_native(raw: bytes) -> bool:
    """Whether an ESC at the start of raw opens a sequence the engine owns."""
    second = raw[1:2]
    if not second:
        return True
    if second not in (b"[", b"]", b"P", b"_", b"7", b"8"):
        return False
    third = raw[2:3]
    if third in (b"<", b"=", b">"):
        return False
    if third == b"?":
        found = _PRIVATE.match(raw, 0, 12)
        return found is not None and int(found[1]) in _START_MODES
    return True


def _next_retry(raw: bytes, pos: int, at: int, worth: int) -> int:
    """Delay a retry through repeats of the control Python just handled."""
    if not 0 < at - pos <= 64:
        return at
    marker = raw[pos:at]
    # Only editing counts may vary. For a query or style the parameter
    # can decide whether the engine owns the sequence.
    edit = _EDIT.fullmatch(marker) is not None
    limit = at + worth
    while at < limit:
        if edit:
            match = _EDIT.search(raw, at, limit)
            if match is None:
                break
            start, end = match.span()
        else:
            start = raw.find(marker, at, limit)
            if start < 0:
                break
            end = start + len(marker)
        # Allow a redraw line with a few controls or a short UTF-8 label.
        # Even a short erase or repeat can update the entire viewport.
        if start - at > 192:
            break
        gap = raw[at:start]
        other = gap.translate(None, _PRINTABLE_ASCII)
        if len(other) > 16 or other.count(b"\x1b") > 8 or _ERASE_OR_REPEAT.search(gap):
            break
        at = end
    return at


type _Key = tuple[int, int, int, int]
type _Ext = tuple[int, str, int, bool, bool, int, _Key, Cell, Hyperlink | None]
type _State = tuple[int, int, bool, int, int, int, int, int, int, int, int]
type _Adopted = tuple[
    int, int, bool, int, int, int, int, int, int, int, int, int, int, int
]


class _HistoryView(t.Protocol):
    count: int
    bytes: int

    def rows(self) -> tuple[PackedRow, ...]: ...


class _Engine(t.Protocol):
    address: int
    serial: int
    digest: int
    stop: int
    pending_length: int

    def load(
        self,
        rows: list[bytes],
        wrapped: list[bool],
        identity: list[int],
        aux: list[PackedRow | None],
        state: _State,
        tabs: bytes,
        options: int,
        meta_charge: int,
        limits: (
            tuple[int, int, int, int, int, int, int, int]
            | tuple[int, int, int, int, int, int, int, int, int]
        ),
        palettes: list[tuple[_Key, ...] | None],
        pen: _Key,
        exts: list[list[_Ext] | None],
        charges: list[int],
        /,
    ) -> None: ...
    def load_history(
        self,
        rows: list[bytes],
        wrapped: list[bool],
        identity: list[int],
        aux: list[PackedRow | None],
        palettes: list[tuple[_Key, ...] | None],
        charges: list[int],
        exts: list[list[_Ext] | None],
        /,
    ) -> None: ...
    def last_text(self) -> bytes: ...
    def pending_set(self, data: abc.Buffer, /) -> None: ...
    def leading_set(self, data: abc.Buffer, /) -> None: ...
    def leading(self) -> bytes: ...
    def hist_info(self) -> tuple[int, int, int]: ...
    def hist_clear(self) -> None: ...
    def saved_load(
        self,
        restorable: bool,
        y: int,
        x: int,
        pending: bool,
        wrap: bool,
        key: _Key,
        link: Hyperlink | None = None,
        protect: bool = False,
        origin: bool = False,
        /,
    ) -> None: ...
    def saved(
        self,
    ) -> (
        tuple[int, int, bool, bool, _Key, bool, Hyperlink | None, bool, bool] | None
    ): ...
    def set_link(self, link: Hyperlink | None, /) -> None: ...
    def link(self) -> Hyperlink | None: ...
    def baseline(
        self,
        changed: list[int],
        datas: list[bytes],
        wrapped: list[bool],
        identities: list[int],
        palettes: list[tuple[_Key, ...] | None],
        charges: list[int],
        exts: list[list[_Ext] | None],
        published: tuple[int, int, bool, int],
        history_same: bool,
        meta_differs: bool,
        /,
    ) -> None: ...
    def hist_view(self) -> _HistoryView | None: ...
    def feed(self, data: abc.Buffer, /) -> int: ...
    def apply(self, data: abc.Buffer, /) -> int: ...
    def seal(self) -> bool: ...
    def seal_sync(self, force: bool, /) -> bool: ...
    def hold(self, hold: object, /) -> None: ...
    def modes(self, own: abc.Buffer, own_sync: bool, /) -> None: ...
    def leave(self) -> None: ...
    def claim(self, timeout: float = 5.0, /) -> None: ...
    def drain(self) -> tuple[int, tuple[int, ...], _Snapshot | None]: ...
    def latest(self) -> _Snapshot | None: ...
    def state(self) -> _Adopted: ...
    def pen(self) -> _Key: ...
    def rows(self) -> tuple[PackedRow, ...]: ...
    def token(self) -> tuple[int, bytes, int] | None: ...
    def pending(self) -> bytes: ...
    def set_meta(self, meta_charge: int, dirty: bool = True, /) -> None: ...
    def counters(self) -> dict[str, t.Any]: ...


class _Module(t.Protocol):
    ABI: int
    COW: int
    COPY: int
    OPT_CR_ON_LF: int
    OPT_PHANTOM_COLUMN: int
    OPT_KEEP_LAST: int
    OPT_NEGATIVE: int
    OPT_REVERSE_WRAP: int
    OPT_TRACK_GRAPHICS: int
    OPT_AUDIT: int
    OPT_SEVER_HISTORY: int
    OPT_NOWRAP: int
    OPT_ORIGIN: int
    OPT_TOP_HISTORY: int
    OPT_PROTECT: int
    OPT_ERASE_TO_HISTORY: int
    OPT_NO_HPR_VPR: int
    OPT_REP_NO_WRAP: int
    STOP_TOKEN: int
    CLAIMED: int

    def Engine(  # noqa: N802 - mirrors the extension type name
        self, rows: int, cols: int, strategy: int = 0, /
    ) -> _Engine: ...
    def abi_version(self) -> int: ...
    def set_unicode(self, index: abc.Buffer, blocks: abc.Buffer, /) -> None: ...
    def global_counters(self, reset: bool = False, /) -> dict[str, t.Any]: ...
    def handle_counters(self, reset: bool = False, /) -> dict[str, int]: ...
    def bind(
        self,
        row_type: type[PackedRow],
        run_type: type[Run],
        style_factory: abc.Callable[[int, int, int, int], Style],
        cell_factory: abc.Callable[
            [str, int, Style, bool, bool, int, Hyperlink | None], Cell
        ],
        compress: abc.Callable[[bytes, int], bytes],
        /,
    ) -> None: ...
    def make_style(
        self, fg: int, bg: int, underline_color: int, attrs: int, /
    ) -> Style: ...


# ----------------------------------------------------------------------- archived rows

_FILL = threading.Lock()


class _RingHistory(list[Row]):
    """The archive a native engine keeps, presented as ``Grid.history``.

    Adoption leaves the rows in the engine: the list reads its length from the retained
    view and builds its rows (once each, shared through the row blocks) the first time
    anything else touches it. Any change marks the list dirty, which sends the next
    attach back to loading the rows.

    This is the terminal's private working list, like ``Viewport``: nothing published
    holds it, and ``Frame.history`` is always a plain tuple of rows. It stays a ``list``
    subclass because ``Grid`` appends, slices and evicts through the list protocol,
    and a plain list would have to build every archived row on adoption.
    """

    __slots__ = (
        "_cols",
        "_dirty",
        "_filled",
        "_frozen_rows",
        "_gen",
        "_size",
        "_source",
        "_view",
    )

    def __init__(
        self,
        source: _Engine,
        view: _HistoryView | None,
        generation: int,
        cols: int,
    ) -> None:
        super().__init__()
        self._source = source
        self._cols = cols
        self._view = view
        self._gen = generation
        self._size = 0 if view is None else view.count
        self._dirty = False
        self._filled = view is None
        self._frozen_rows: tuple[Row, ...] | None = () if view is None else None

    def _frozen(self) -> tuple[Row, ...]:
        """Return the archive as the tuple every publication of it shares."""
        if self._dirty:
            return tuple(self)
        rows = self._frozen_rows
        if rows is None:
            view = self._view
            assert view is not None
            rows = self._frozen_rows = view.rows()
        return rows

    def _fill(self) -> None:
        if self._filled:
            return
        with _FILL:
            if self._filled:
                return
            list.extend(self, self._frozen())
            self._filled = True

    def __len__(self) -> int:
        return list.__len__(self) if self._filled else self._size

    def __reduce_ex__(self, protocol: t.SupportsIndex) -> tuple[t.Any, ...]:
        self._fill()
        return (list, (list(self),))

    def __copy__(self) -> list[Row]:
        self._fill()
        return list(self)

    def __deepcopy__(self, memo: dict[int, object]) -> list[Row]:
        self._fill()
        return copy.deepcopy(list(self), memo)


def _reading(name: str) -> abc.Callable[..., t.Any]:
    base = getattr(list, name)

    def method(self: _RingHistory, *args: t.Any, **kwargs: t.Any) -> t.Any:
        self._fill()
        return base(self, *args, **kwargs)

    method.__name__ = name
    return method


def _writing(name: str) -> abc.Callable[..., t.Any]:
    base = getattr(list, name)

    def method(self: _RingHistory, *args: t.Any, **kwargs: t.Any) -> t.Any:
        self._fill()
        self._dirty = True
        return base(self, *args, **kwargs)

    method.__name__ = name
    return method


for _name in (
    "__add__",
    "__contains__",
    "__eq__",
    "__ge__",
    "__getitem__",
    "__gt__",
    "__iter__",
    "__le__",
    "__lt__",
    "__mul__",
    "__ne__",
    "__repr__",
    "__reversed__",
    "__rmul__",
    "copy",
    "count",
    "index",
):
    setattr(_RingHistory, _name, _reading(_name))
for _name in (
    "__delitem__",
    "__iadd__",
    "__imul__",
    "__setitem__",
    "append",
    "clear",
    "extend",
    "insert",
    "pop",
    "remove",
    "reverse",
    "sort",
):
    setattr(_RingHistory, _name, _writing(_name))
_RingHistory.__hash__ = None  # type: ignore[assignment]


_ATTRS = (
    ("bold", 8),
    ("dim", 9),
    ("italic", 10),
    ("blink", 11),
    ("reverse", 12),
    ("conceal", 13),
    ("strike", 14),
    ("overline", 15),
)


def _color_key(color: object) -> int:
    """Pack a Style color as kind << 24 | value, or refuse it."""
    if color is None:
        return 0
    if isinstance(color, AnsiColor):
        return (1 << 24) | int(color)
    if isinstance(color, Indexed):
        return (2 << 24) | color.index
    if (
        isinstance(color, tuple)
        and len(color) == 3
        and all(type(v) is int and 0 <= v <= 255 for v in color)
    ):
        return (3 << 24) | (color[0] << 16) | (color[1] << 8) | color[2]
    msg = "style color"
    raise ValueError(msg)


def _style_key(style: Style) -> _Key:
    """Reduce a Style to the four words the engine interns."""
    underline = style.underline
    if type(underline) not in (int, UnderlineStyle) or not 0 <= underline <= 5:
        msg = "style underline"
        raise ValueError(msg)
    attrs = int(underline)
    for name, bit in _ATTRS:
        if getattr(style, name):
            attrs |= 1 << bit
    return (
        _color_key(style.fg),
        _color_key(style.bg),
        _color_key(style.underline_color),
        attrs,
    )


def _color(key: int) -> AnsiColor | Indexed | RGB | None:
    kind, value = key >> 24, key & 0xFFFFFF
    if kind == 0:
        return None
    if kind == 1:
        return AnsiColor(value)
    if kind == 2:
        return Indexed(value)
    return RGB(value >> 16, (value >> 8) & 255, value & 255)


def _style(fg: int, bg: int, underline_color: int, attrs: int) -> Style:
    """Build the Style an engine style id stands for."""
    return Style(
        _color(fg),
        _color(bg),
        UnderlineStyle(attrs & 7),
        _color(underline_color),
        *(bool(attrs & (1 << bit)) for _, bit in _ATTRS),
    )


_ROLES = ("normal", "wide", "continuation", "spacer")
_ROLE_WIDTH = (1, 2, 0, 0)


def _cell(
    text: str,
    role: int,
    style: Style,
    written: bool,
    protected: bool,
    origin: int,
    link: Hyperlink | None,
) -> Cell:
    """Build the Cell for a side-table entry: a cluster or a linked cell."""
    return Cell(
        text,
        _ROLE_WIDTH[role],
        _ROLES[role],
        style,
        link,
        written,
        protected,
        _origin=origin,
    )


def _lazy_frame(term: Terminal, snap: _Snapshot, serial: int, template: Frame) -> Frame:
    """Wrap a sealed snapshot as a Frame without touching a row."""
    return Frame._sealed(
        snap,
        template,
        Revision(term._source, term._epoch, serial, _scope=term._scope),
    )


type _Payload = tuple[
    bytes,
    list[_Ext] | None,
    tuple[_Key, ...] | None,
    int,
]


def _link_ok(link: Hyperlink | None) -> bool:
    """Whether the engine can hold a hyperlink: plain strings that encode as UTF-8."""
    if link is None:
        return True
    if (
        type(link) is not Hyperlink
        or type(link.uri) is not str
        or type(link.id) not in (str, type(None))
    ):
        return False
    try:
        link.uri.encode()
        if link.id is not None:
            link.id.encode()
    except UnicodeEncodeError:
        return False
    return True


def _payload(row: Row, cols: int) -> _Payload | str:
    """Describe one Python row for the engine, or say why the engine cannot hold it."""
    if type(row) is not PackedRow:
        return "row is not packed"
    columns = row._columns
    if row._reflow_glyph:
        return "row holds a folded glyph"
    if len(row) != cols:
        return "row has another width"
    side = None
    try:
        if columns.extras:
            side = []
            for col, cell in columns.extras.items():
                role = _ROLES.index(cell.role) if cell.role in _ROLES else 4
                link = cell.hyperlink
                # A linked wide glyph's continuation is empty; nothing else is.
                bare = link is not None and role == 2 and not cell.text
                if (
                    (role > 1 and not bare)
                    or cell.width != _ROLE_WIDTH[role]
                    or (not cell.text and not bare)
                    or len(cell.text.encode()) > 64
                    or not -(1 << 63) <= cell._origin < (1 << 63)
                    or not _link_ok(link)
                ):
                    return "row has a cell the engine cannot hold"
                side.append(
                    (
                        col,
                        cell.text,
                        role,
                        cell.written,
                        cell.protected,
                        cell._origin,
                        _style_key(cell.style),
                        cell,
                        link,
                    )
                )
        styles = columns.styles
        palette = (
            None
            if len(styles) == 1
            and (styles[0] is BLANK.style or not any(_style_key(styles[0])))
            else tuple(_style_key(style) for style in styles)
        )
    except (ValueError, UnicodeEncodeError):
        return "style or text the engine cannot hold"
    return columns.raw(), side, palette, row._retained_bytes


# ---------------------------------------------------------------------------- binding


class NativeBinding:
    """One loaded engine library, its admission result and process-wide counters."""

    def __init__(
        self,
        module: _Module,
        path: Path,
        *,
        strategy: str,
        mode: str,
        audit: bool = False,
    ) -> None:
        self.audit = audit
        self.module = module
        self.path = path
        self.strategy = module.COW if strategy == "cow" else module.COPY
        self.strategy_name = strategy
        self.mode = mode
        self.refusals: collections.Counter[str] = collections.Counter()
        self.attaches = 0
        self.detaches = 0
        self.tokens = 0
        self.disabled: str | None = None
        self._cooldown: weakref.WeakKeyDictionary[Terminal, int] = (
            weakref.WeakKeyDictionary()
        )
        self._cooldown_lock = threading.Lock()
        self._style_cap = (
            0  # styles one table may hold below its capacity; tests lower it
        )
        # The library keeps process-wide totals; this binding reports changes since now.
        self._base = module.global_counters(False)

    # -- per-read entry from Terminal._input_actions and feed_until --------------------

    def prefix(self, term: Terminal, raw: bytes, own_sync: bool = True) -> int:
        """Apply the longest native prefix of one read and return its length.

        With own_sync false the engine hands back mode 2026, so a caller that stops at
        synchronized-output boundaries sees each one.
        """
        return self._prefix(term, raw, own_sync)[0]

    def _starts_native(self, term: Terminal, window: bytes) -> bool:
        """Whether the bytes at the start of window open something the engine owns."""
        first = window[0]
        if first == 0x1B:
            return _escape_native(window)
        return (
            0x20 <= first <= 0x7E
            or first in _CONTROLS
            or 0xC2 <= first <= 0xF4
            or (0x80 <= first <= 0xBF and term._parser.utf8_pending)
        )

    def _prefix(
        self, term: Terminal, raw: bytes, own_sync: bool = True
    ) -> tuple[int, bool]:
        """Apply the native prefix of raw: (bytes applied, whether an attach ran)."""
        eng = term._eng
        tried = False
        if eng is None:
            if not raw:
                return 0, False
            if not self._starts_native(term, raw[:12]):
                self.refusals["first byte is not native"] += 1
                return 0, False
            parser = term._parser
            if parser.state != "ground" or parser.string_escape:
                # Python is inside a sequence that began in an earlier read. It ends
                # that sequence, and the engine is offered the rest from there.
                self.refusals["parser inside a sequence"] += 1
                return 0, False
            tried = True
            if self.disabled is not None or not self._attach(term):
                return 0, tried
        d = term.__dict__
        eng = d.get("_eng")
        own = d.get("_native_own")
        sync = d.get("_native_sync")
        if eng is None or own is None or sync is None:  # a restore adopted it
            return 0, tried
        if d["_on_event"] is not None or not _passive_recorder(d["_raw_recorder"]):
            # A handler or sink set on a live terminal sees every later byte.
            self._detach(term)
            return 0, tried
        want = own_sync and sync
        if d.get("_native_engine_sync") != want:
            with d["_pubs"].lock:
                if d["_eng"] is not eng:  # A restore adopted it before the mode change.
                    return 0, tried
                eng.modes(own, want)
                d["_native_engine_sync"] = want
        try:
            consumed, left = self._run(term, raw, seal=False)
        except BaseException:
            eng.leave()  # a read that raised is over: free the gate
            raise
        if left:
            self._detach(
                term
            )  # a restore on another thread claimed it, or bytes are left
            if (
                tried
                and type(term) is Terminal
                and consumed < _REENTRY_BYTES_PER_ROW * term._g.size.rows
            ):
                with self._cooldown_lock:
                    self._cooldown[term] = _REENTRY_BYTES_PER_ROW * term._g.size.rows
        elif tried and type(term) is Terminal:
            with self._cooldown_lock:
                self._cooldown.pop(term, None)
        return consumed, tried

    def actions(
        self, term: Terminal, raw: bytes, own_sync: bool = True
    ) -> abc.Iterator[_Token]:
        """Yield the actions Python parses during one read.

        Python handles sequences the engine returns to it. The engine can
        resume at a later ground state. A synchronized update can publish
        a frame before the end of the read.
        """
        attached = term._eng is not None
        if type(term) is Terminal and not attached:
            skip = False
            with self._cooldown_lock:
                cooldown = self._cooldown.get(term, 0)
                if cooldown > 0:
                    if len(raw) < cooldown:
                        self._cooldown[term] = cooldown - len(raw)
                        skip = True
                    else:
                        self._cooldown.pop(term, None)
            if skip:
                self.refusals["short read during hand-back cooldown"] += 1
                yield from term._parser._tokens(raw)
                return
        consumed, tried = self._prefix(term, raw, own_sync)
        # A read whose first sequence is Python's meets the engine as soon as that
        # sequence is done, as any read does. After the engine ran, each further
        # re-entry must repay what an attach and an adoption cost.
        yield from self._python(
            term, raw, consumed, consumed > 0 or not tried, attached or tried, own_sync
        )

    def _python(
        self,
        term: Terminal,
        raw: bytes,
        pos: int,
        retry: bool,
        ran: bool = True,
        own_sync: bool = True,
    ) -> abc.Iterator[_Token]:
        total = len(raw)
        # An attach and an adoption copy every row (about 30 us a row, measured on
        # round-8 exploratory runs: 1.2 ms at 40 rows) and Python parses about 0.5 us
        # a byte, so a hand-back is only worth leaving for when the rest of the read
        # is longer than _REENTRY_BYTES_PER_ROW bytes a row.
        worth = _REENTRY_BYTES_PER_ROW * term._g.size.rows if ran else 0
        retry_at = pos
        short_run = False
        while pos < total:
            parser = term._parser
            tokens = parser._tokens(raw[pos:])
            if not retry or total - pos <= worth:
                yield from tokens
                return
            origin = parser.offset
            reenter = False
            for action in tokens:
                yield action
                if parser.ground:
                    at = pos + parser.offset - origin
                    # Two actions are yielded while the byte that ended them is still
                    # to be acted on: a partial scalar flushed by a control byte, and a
                    # string aborted by an escape.
                    unflushed = isinstance(action, _AbortedOsc) or (
                        type(action) is Print
                        and (raw[at - 1] < 0x20 or raw[at - 1] == 0x7F)
                    )
                    if short_run and not unflushed:
                        short_run = False
                        if raw[pos] < 0x20:
                            retry_at = _next_retry(raw, pos, at, worth)
                    if (
                        not unflushed
                        and at >= retry_at
                        and at < total
                        and total - at >= worth
                        and self._starts_native(term, raw[at : at + 12])
                    ):
                        reenter = True
                        break
            if not reenter:
                return
            tokens.close()
            pos += parser.offset - origin
            consumed, _ = self._prefix(term, raw[pos:], own_sync)
            retry = consumed > 0
            if retry:
                worth = _REENTRY_BYTES_PER_ROW * term._g.size.rows
            pos += consumed
            short_run = retry and consumed < worth

    # -- publication: what Terminal asks of an attached engine -------------------------

    def commit(self, term: Terminal, engine: _Engine) -> None:
        """Seal what the engine applied, as Terminal._commit_input does."""
        d = term.__dict__
        if not d["_hold"]:
            # What Terminal._publish does. It shows after a re-entry, when Python's own
            # actions earlier in the read set the flag.
            d["_dirty"] = False
        else:
            # Under a hold _publish returns early, and every action since the hold began
            # (or since the engine attached to one) has set the flag. Bytes the engine
            # keeps as the start of an unfinished sequence have not dispatched one yet.
            with d["_pubs"].lock:
                if d["_eng"] is not engine:  # An empty step can race a restore.
                    return
                offset = d["_nparser"].offset - engine.pending_length
                if offset > d["_native_mark"]:
                    d["_dirty"] = True
                d["_native_mark"] = offset
        if term._listeners:
            # Seal and offer under the hub lock, so a reader's catch-up cannot take the
            # publication between them and leave an armed Observer without it.
            with d["_pubs"].lock:
                engine.seal()
                self._native_deliver(term)
        else:
            engine.seal()
            if term._listeners:  # an Observer attached while the engine sealed
                with d["_pubs"].lock:
                    self._native_deliver(term)

    def _native_deliver(self, term: Terminal) -> None:
        """Offer the publication just sealed to armed observers, in order."""
        engine = term._eng
        if engine is not None:  # otherwise the adoption already offered it
            self._native_offer(term, *engine.drain())

    def _native_offer(
        self,
        term: Terminal,
        count: int,
        charges: tuple[int, ...],
        snap: _Snapshot | None,
    ) -> None:
        """Publish what the engine sealed since the hub last looked."""
        if not count:
            return
        d = term.__dict__
        hub = d["_pubs"]
        if count != 1 or snap is None:
            # Several seals went unseen by an Observer that attached late: their
            # frames are not retained, so say so instead of skipping them.
            assert snap is not None
            last = d["_serial"] + count
            d["_serial"] = last
            frame = _lazy_frame(term, snap, last, d["_native_template"])
            revisions = (
                Revision(
                    term._source,
                    term._epoch,
                    last - len(charges) + 1 + i,
                    _scope=term._scope,
                )
                for i in range(len(charges))
            )
            with hub.lock:
                hub.catch_up(zip(revisions, charges, strict=True), frame)
                d["_frame"] = frame
                if "_native_inactive" in d:
                    d["_inactive_rows"] = d.pop("_native_inactive")
                hub.gap("native publications sealed before an observer attached", frame)
            return
        d["_serial"] += 1
        frame = _lazy_frame(term, snap, d["_serial"], d["_native_template"])
        with hub.lock:  # the lock under the Condition, at C speed
            d["_frame"] = frame
            if "_native_inactive" in d:
                d["_inactive_rows"] = d.pop("_native_inactive")
            hub.publish_sealed(frame, charges[0])

    def catch_up(self, term: Terminal) -> None:
        """Account for publications sealed natively since the hub last looked."""
        hub = term.__dict__["_pubs"]
        with hub.condition:
            self._catch_up_locked(term)

    def _catch_up_locked(self, term: Terminal) -> None:
        """Catch up with the hub's condition held by the caller."""
        d = term.__dict__
        hub = d["_pubs"]
        eng = d["_eng"]
        if eng is None:  # another thread adopted the engine's state meanwhile
            return
        count, charges, snap = eng.drain()
        if not count or snap is None:
            return
        if hub.listeners:
            # A reader's catch-up may take a publication an armed Observer is owed.
            self._native_offer(term, count, charges, snap)
            return
        last = d["_serial"] + count
        d["_serial"] = last
        first = last - len(charges) + 1
        frame = _lazy_frame(term, snap, last, d["_native_template"])
        revisions = (
            Revision(term._source, term._epoch, first + i, _scope=term._scope)
            for i in range(len(charges))
        )
        hub.catch_up(zip(revisions, charges, strict=True), frame)
        d["_frame"] = frame
        if "_native_inactive" in d:
            d["_inactive_rows"] = d.pop("_native_inactive")

    def read_frame(self, term: Terminal) -> Frame:
        """Terminal.frame with one catch-up and one lock for the whole read.

        Reading the hub, the frame and the serial through their own properties would
        catch up three times, each under the hub's lock.
        """
        d = term.__dict__
        hub = d["_pubs"]
        with hub.condition:
            self._catch_up_locked(term)
            return hub.remember(d["_frame"])

    def parser_of(self, term: Terminal) -> Parser:
        """Give the Python parser, first replaying any bytes the engine holds."""
        d = term.__dict__
        eng = d["_eng"]
        if eng is None:  # another thread adopted the engine's state meanwhile
            return d["_parser"]
        if eng.pending_length:
            self._detach(term)
        else:
            start = eng.state()[9]
            if start >= 0:
                with d["_pubs"].lock:
                    if d["_eng"] is eng:  # Otherwise adoption already set the offset.
                        d["_parser"].start = d["_native_base"] + start
        return d["_parser"]

    def feed(self, term: Terminal, raw: bytes) -> None:
        """Feed one read to an attached terminal and publish it."""
        # Hold the publication lock until armed observers have the read.
        # A restore may already have removed the engine's listener list.
        with term.__dict__["_pubs"].lock:
            _, left = self._run(term, raw, seal=True)
            if left == _CLAIMED:
                self._detach(term)
                term.feed(raw)
            elif left:
                self._handback(term, raw, left)
            elif term._listeners:
                self._native_deliver(term)

    def finish_feed(self, term: Terminal, raw: bytes, left: int) -> None:
        """Finish a read whose first call did not consume everything."""
        d = term.__dict__
        if left == _CLAIMED:  # No byte was accepted before the restore.
            self._detach(term)
            term.feed(raw)
            return
        eng = d["_eng"]
        parser = d["_nparser"]
        if left < 0:  # stopped at a token: continue from there
            left = ~left
            parser.offset += len(raw) - left
            self._token(term, eng)
            if not left:
                eng.seal()
                if term._listeners:
                    self.deliver(term)
                return
            raw = raw[len(raw) - left :]
            _, left = self._run(term, raw, seal=True)
            if left == _CLAIMED:  # unreachable while this read holds the gate
                msg = "native engine claimed inside a read"
                raise RuntimeError(msg)
        else:
            parser.offset += len(raw) - left
        if left:
            self._handback(term, raw, left)
        elif term._listeners:
            self.deliver(term)

    def _run(self, term: Terminal, raw: bytes, *, seal: bool) -> tuple[int, int]:
        """Apply raw natively, taking each token on the way: (consumed, left)."""
        d = term.__dict__
        eng = d["_eng"]
        parser = d.get("_nparser")
        if eng is None or parser is None:  # A restore finished before this read.
            return 0, _CLAIMED
        run = eng.apply
        total = len(raw)
        pos = 0
        view = raw
        while True:
            left = run(view)
            if left == _CLAIMED:
                return pos, left
            token = left < 0
            if token:
                left = ~left
            step = len(view) - left
            parser.offset += step
            pos += step
            if token:
                self._token(term, eng)
            if not token or not left:
                if seal and not left:
                    eng.seal()
                return pos, left
            view = memoryview(raw)[pos:total]

    def _token(self, term: Terminal, eng: _Engine) -> None:
        """Apply a finished OSC 0, 1, 2 or 8 without leaving the engine."""
        token = eng.token()
        assert token is not None
        code, payload, _ = token
        if code >= _ANSI:
            self._mode_token(
                term, eng, 10000 + ((code - _ANSI) >> 1), bool((code - _ANSI) & 1)
            )
            return
        if code >= _MODE:
            self._mode_token(term, eng, (code - _MODE) >> 1, bool((code - _MODE) & 1))
            return
        if code >= _DSR:
            # Device status answers from the cursor and leaves the picture alone.
            if code == _DSR + 6:
                state = eng.state()
                top = state[11] if 6 in term.__dict__["_modes"] else 0
                phantom = (
                    state[2] and term._config.profile.screen.pending_wrap_phantom_col
                )
                col = state[1] + 1 + int(phantom)
                term._reply(b"\x1b[%d;%dR" % (state[0] + 1 - top, col))
            else:
                term._reply(b"\x1b[0n")
            return
        d = term.__dict__
        text = payload.decode(d["_parser"].encoding, "replace")
        if code == 8:
            # Terminal._osc: each OSC 8 makes a new object, and the byte charge counts
            # one object once, so the engine's cells must share exactly that object.
            d["_link"] = link = _hyperlink(text)
            eng.set_link(link)
            self.tokens += 1
            return
        title = d["_title"] if code == 1 else text
        icon = d["_icon_title"] if code == 2 else text
        if title == d["_title"] and icon == d["_icon_title"]:
            return
        self.catch_up(term)
        d["_title"], d["_icon_title"] = title, icon
        template = dataclasses.replace(
            d["_native_template"], title=title, icon_title=icon
        )
        _set_metadata(term, eng, template)
        self.tokens += 1

    def _mode_token(self, term: Terminal, eng: _Engine, n: int, enabled: bool) -> None:
        """Apply DECSET or DECRST n as Terminal._mode would, without leaving the engine.

        Publications sealed so far keep the metadata they were sealed under; the
        template then follows the mode set. Mode 2026 holds and commits publication as
        Terminal._mode and _end_hold do: a hold first publishes what is pending, and a
        commit publishes once more even when the picture did not change.
        """
        d = term.__dict__
        modes = d["_modes"]
        committing = False
        if n == 2026:
            if enabled and not d["_hold"]:
                d["_dirty"] = False
                self._seal_sync(term, eng, force=False)
            self.catch_up(term)
            if enabled and not d["_hold"]:
                d["_token_serial"] += 1
                d["_hold"] = HoldToken(
                    d["_source"], d["_epoch"], d["_token_serial"], _scope=d["_scope"]
                )
                d["_flags"] |= Boundary.SYNC_START
                d["_native_mark"] = d["_nparser"].offset
            if not enabled and d["_hold"]:
                d["_hold"] = None
                d["_flags"] |= Boundary.SYNC_END
                d["_dirty"] = False  # Terminal._end_hold publishes, which clears it
                committing = True
        else:
            self.catch_up(term)
        if enabled:
            modes.add(n)
        else:
            modes.discard(n)
        template = d["_native_template"]
        template = dataclasses.replace(
            template,
            cursor=dataclasses.replace(template.cursor, visible=25 in modes),
            modes=ModeSet(modes),
            input_state=term._input_state(d["_native_grid"]),
        )
        _set_metadata(term, eng, template)
        if n == 2026:
            eng.hold(d["_hold"] is not None)
        if committing:
            self._seal_sync(term, eng, force=True)
        self.tokens += 1

    def _seal_sync(self, term: Terminal, eng: _Engine, *, force: bool) -> None:
        """Publish inside a read without letting a restore take its remaining bytes."""
        with term.__dict__["_pubs"].lock:
            eng.seal_sync(force)
            if term._listeners:
                self._native_deliver(term)

    def handback(self, term: Terminal, raw: bytes, left: int) -> None:
        """Adopt the engine state, then let Python parse the bytes it did not own."""
        self._handback(term, raw, left)

    def _handback(self, term: Terminal, raw: bytes, left: int) -> None:
        self._detach(term)
        for action in self._python(term, raw, len(raw) - left, True):
            term._dispatch(action)
        term._commit_input()

    def deliver(self, term: Terminal) -> None:
        """Offer the publication just sealed to armed observers, in order."""
        with term.__dict__["_pubs"].lock:
            self._native_deliver(term)

    # -- admission ---------------------------------------------------------------------

    def _refuse(self, reason: str) -> bool:
        self.refusals[reason] += 1
        return False

    def _attach(self, term: Terminal) -> bool:
        try:
            return self._attach_checked(term)
        except NativeAdmissionError:
            raise
        except Exception as error:
            # A native failure is reported once: strict raises, auto warns and stops.
            if self.mode == "strict":
                msg = f"native attach failed: {error!r}"
                raise NativeAdmissionError(msg) from error
            self.disabled = repr(error)
            warnings.warn(
                f"libvt native engine disabled, using Python: {error!r}",
                RuntimeWarning,
                stacklevel=3,
            )
            return False

    def _attach_checked(self, term: Terminal) -> bool:
        g = term._g
        cfg = term._config
        modes = term._modes
        rows, cols = g.size
        refuse = self._refuse
        if type(term) is not Terminal or type(g) is not Grid:
            # Bulk operations cannot call overridden methods on a subclass.
            return refuse("terminal or grid subclass")
        if reason := term._native_blocker():
            return refuse(reason)
        parser = term._parser
        if parser.state != "ground" or parser.string_escape:
            return refuse("parser inside a sequence")
        partial = parser.decoder.getstate()[0] if parser.utf8_pending else b""
        if len(partial) > 3:
            return refuse("parser inside a sequence")
        if parser.encoding != "utf-8" or parser.initial_encoding != "utf-8":
            return refuse("parser is not utf-8")
        if term._single_shift is not None or term._charsets[term._charset] != "B":
            return refuse("charset")
        if not _link_ok(term._link):
            return refuse("link the engine cannot hold")
        limits = cfg.limits
        if type(limits) is not Limits or limits.max_params < 32:
            return refuse("limits the engine does not apply")
        wide = (
            limits.max_osc_bytes,
            limits.max_dcs_bytes,
            limits.max_apc_bytes,
            limits.max_scrollback_bytes,
            limits.max_grapheme_codepoints,
            cfg.scrollback,
        )
        if limits.max_repeat >= 1 << 32 or any(v >= 1 << 64 for v in wide):
            return refuse("limits wider than the engine's integers")
        screen = cfg.profile.screen
        if 10004 in modes:
            return refuse("insert mode")
        hist_rows = cfg.scrollback if g.primary else 0
        if g.placements or g.zones:
            return refuse("graphics or prompt zones")
        leading = g.leading.encode("utf-8", "surrogatepass") if g.leading else b""
        if len(leading) > 64:
            return refuse("leading cluster, graphics or prompt zones")
        if g.left or g.right != cols - 1 or 69 in modes:
            return refuse("left and right margins")
        if not 0 <= g.top <= g.bottom < rows:
            return refuse("scroll margins")
        if rows > _MAX_DIMENSION or cols > _MAX_DIMENSION:
            return refuse("geometry beyond the engine's row or column limit")
        if (
            rows * cols * _COLUMN.size > _MAX_VIEWPORT_BYTES
            or g.glyph_sequence >= 1 << 60
        ):
            return refuse("geometry or glyph counter out of range")
        lines = tuple(g.lines[row] for row in range(rows))
        anchor = g.anchor
        unicode_options = cfg.profile.unicode
        if unicode_options.table_version != "17.0":
            return refuse("Unicode tables the engine does not carry")
        datas: list[bytes] = []
        palettes: list[tuple[_Key, ...] | None] = []
        exts: list[list[_Ext] | None] = []
        charges: list[int] = []
        try:
            pen_key = _style_key(term._pen)
        except ValueError:
            return refuse("style the engine cannot hold")
        blank = blank_columns(cols)
        blank_charge = blank_metrics(cols)[2]
        for row in lines:
            if (
                type(row) is PackedRow
                and row._packed is blank
                and not row._reflow_glyph
            ):
                # An untouched blank row shares its columns: nothing to read or check.
                datas.append(blank.data)
                exts.append(None)
                palettes.append(None)
                charges.append(blank_charge)
                continue
            payload = _payload(row, cols)
            if isinstance(payload, str):
                return refuse(payload)
            datas.append(payload[0])
            exts.append(payload[1])
            palettes.append(payload[2])
            charges.append(payload[3])
        last = g.last
        last_code = (
            0
            if not last
            else ord(last)
            if len(last) == 1 and not "\ud800" <= last <= "\udfff"
            else -2
        )
        uni = (
            (1 if unicode_options.ambiguous_width == 2 else 0)
            | (2 if unicode_options.vs15_narrows else 0)
            | (4 if unicode_options.vs16_widens else 0)
            | (8 if unicode_options.vs16_always_wide else 0)
            | (16 if 2027 in modes else 0)
        )
        options = self.module.OPT_AUDIT if self.audit else 0
        if cfg.policy.track_graphics:
            options |= self.module.OPT_TRACK_GRAPHICS
        if screen.erase_severs_history_wrap:
            options |= self.module.OPT_SEVER_HISTORY
        if 10020 in modes:
            options |= self.module.OPT_CR_ON_LF
        if screen.pending_wrap_phantom_col:
            options |= self.module.OPT_PHANTOM_COLUMN
        if screen.rep_uses_last_graphic:
            options |= self.module.OPT_KEEP_LAST
        if not g.primary:
            options |= self.module.OPT_NEGATIVE
        if 7 not in modes:
            options |= self.module.OPT_NOWRAP
        if 6 in modes:
            options |= self.module.OPT_ORIGIN
        if term._protected:
            options |= self.module.OPT_PROTECT
        if screen.erase_to_history:
            options |= self.module.OPT_ERASE_TO_HISTORY
        if not screen.relative_horizontal_vertical:
            options |= self.module.OPT_NO_HPR_VPR
        if not screen.rep_wraps:
            options |= self.module.OPT_REP_NO_WRAP
        if screen.top_margin_scrolls_to_history:
            options |= self.module.OPT_TOP_HISTORY
        if 45 in modes or screen.pending_wrap_phantom_col:
            options |= (
                self.module.OPT_REVERSE_WRAP
            )  # the engine applies it only with autowrap on
        # Lazy frames take their metadata from a capture of the live state, and a native
        # publication must replace exactly what Python would have published.
        template = term._capture(
            g, Revision(term._source, term._epoch, term._serial + 1, _scope=term._scope)
        )
        # A read that attaches part way has changes Python has not published yet. The
        # published frame is then the picture the engine's seals must compare against.
        frame = term.__dict__["_frame"]
        inactive = term._primary if term._alt else term._alternate
        retained = (*inactive.history, *inactive.lines)
        inactive_same = _same_row_objects(term._inactive_rows, retained)
        stale = not term._hold and (
            not inactive_same or self._differs(frame, template, lines)
        )
        meta = frame_bytes(template, 0) - sum(r._retained_bytes for r in template.grid)
        tabs = bytearray(cols)
        for col in g.tabs:
            if 0 <= col < cols:
                tabs[col] = 1
        engines: dict[bool, tuple[tuple[int, int], _Engine]] = term.__dict__.setdefault(
            "_native_engines", {}
        )
        held = engines.get(g.primary)
        if held is None or held[0] != (rows, cols):
            engine = self.module.Engine(rows, cols, self.strategy)
            engines[g.primary] = ((rows, cols), engine)
        else:
            engine = held[1]
        state = (
            g.y,
            g.x,
            g.pending,
            rows if anchor is None else anchor.row,
            0 if anchor is None else anchor.col,
            last_code,
            g.glyph_sequence,
            g.sequence,
            g.scrolled_total,
            g.top,
            g.bottom,
        )
        try:
            engine.load(
                datas,
                [r.wrapped for r in lines],
                [r.identity for r in lines],
                list(lines),
                state,
                bytes(tabs),
                options,
                meta,
                (
                    limits.max_osc_bytes,
                    limits.max_dcs_bytes,
                    limits.max_apc_bytes,
                    limits.max_repeat,
                    hist_rows,
                    limits.max_scrollback_bytes,
                    limits.max_grapheme_codepoints,
                    uni,
                    self._style_cap,
                ),
                palettes,
                pen_key,
                exts,
                charges,
            )
        except ValueError as error:
            if str(error) == "row":
                return refuse(
                    "row holds a cell the engine cannot store or charges differently"
                )
            if str(error) == "style table is full":
                return refuse("style table is full")
            raise
        own = bytearray(264)
        for mode in _FLAG_MODES:
            if term._fixed_mode_status(mode) is None:
                own[mode >> 3] |= 1 << (mode & 7)
        for ansi in (4, 20):
            if term._fixed_mode_status(10000 + ansi) is None:
                bit = _OWN_ANSI + ansi
                own[bit >> 3] |= 1 << (bit & 7)
        # Older standalone shims release the read gate at every publication.
        sync = term._fixed_mode_status(2026) is None and hasattr(engine, "seal_sync")
        engine.modes(bytes(own), sync)
        engine.hold(bool(term._hold))
        engine.set_link(term._link)
        engine.saved_load(*self._saved_cursor(term, g, screen))
        if (reason := self._sync_history(engine, g, hist_rows, cols)) is not None:
            return refuse(reason)
        if stale and (
            reason := self._baseline(
                engine, g, frame, template, lines, cols, inactive_same
            )
        ):
            return refuse(reason)
        d = term.__dict__
        # One lock spans the last checks and the swap: a reader's catch-up sees the swap
        # whole, and a restore on another thread either ran first (this attach is
        # refused and leaves nothing behind) or finds the engine attached and claims it.
        with d["_pubs"].lock:
            if getattr(term, "_native", None) is not self:
                d.pop("_native_engines", None)
                return refuse("restored while attaching")
            if leading:
                engine.leading_set(leading)
            if partial:
                # The engine finishes the scalar the Python decoder started.
                try:
                    engine.pending_set(partial)
                except ValueError:
                    return refuse("parser inside a sequence")
                parser.decoder.reset()
            d["_eng"] = engine
            d["_native_own"] = bytes(own)
            d["_native_sync"] = sync
            d["_native_engine_sync"] = sync
            d["_native_hist"] = hist_rows > 0
            if not inactive_same:
                d["_native_inactive"] = retained
            d["_native_base"] = parser.offset
            d["_native_mark"] = parser.offset
            d["_nparser"] = parser
            d["_native_grid"] = g
            d["_native_template"] = template
            d["_native_binding"] = self
            d["_listeners"] = d["_pubs"].listeners
        self.attaches += 1
        return True

    @staticmethod
    def _saved_cursor(
        term: Terminal, g: Grid, screen: ScreenBehavior
    ) -> tuple[bool, int, int, bool, bool, _Key, Hyperlink | None, bool, bool]:
        """Describe the saved cursor (DECSC) when the engine can restore it itself."""
        cursor, charset, modes = (
            term._dec_save
            if screen.separate_alt_save_cursor
            else (g.saved, g.saved_charset, g.saved_modes)
        )
        y, x, pending, pen, link, protected = cursor
        key: _Key = (0, 0, 0, 0)
        restorable = _link_ok(link) and charset == (
            tuple(term._charsets),
            term._charset,
            term._single_shift,
        )
        if restorable:
            try:
                key = _style_key(pen)
            except ValueError:
                restorable = False
        return (
            restorable,
            y,
            x,
            bool(pending),
            bool(modes[1]),
            key,
            link,
            bool(protected),
            bool(modes[0]),
        )

    @staticmethod
    def _differs(frame: Frame, template: Frame, lines: tuple[Row, ...]) -> bool:
        """Whether the live state differs from the published frame, cheaply.

        A row that is not the published object counts as different here; the engine
        compares the bytes of those rows itself, so a false alarm costs one baseline
        and never a publication Python would not make.
        """
        return (
            any(a is not b for a, b in zip(frame.grid, lines, strict=True))
            or not _same_origins(frame.history, template.history)
            or frame.cursor != template.cursor
            or frame._scrolled != template._scrolled
            or frame._last_clear != template._last_clear
            or frame != template
        )

    def _baseline(
        self,
        engine: _Engine,
        g: Grid,
        frame: Frame,
        template: Frame,
        lines: tuple[Row, ...],
        cols: int,
        inactive_same: bool,
    ) -> str | None:
        """Make the published frame the baseline of the engine's seals."""
        changed: list[int] = []
        datas: list[bytes] = []
        wrapped: list[bool] = []
        palettes: list[tuple[_Key, ...] | None] = []
        charges: list[int] = []
        exts: list[list[_Ext] | None] = []
        for y, (old, now) in enumerate(zip(frame.grid, lines, strict=True)):
            if old is now:
                continue
            payload = _payload(old, cols)
            if isinstance(payload, str):
                return f"published {payload}"
            changed.append(y)
            datas.append(payload[0])
            exts.append(
                None if payload[1] is None else [entry[:7] for entry in payload[1]]  # ty: ignore[invalid-argument-type]
            )
            palettes.append(payload[2])
            charges.append(payload[3])
            wrapped.append(old.wrapped)
        old_cursor = frame.cursor
        assert old_cursor is not None
        old_history, history = frame.history, template.history
        history_same = _same_origins(old_history, history) and old_history == history
        meta_same = inactive_same and _same_metadata(frame._template, template)
        scrolled = g.scrolled_total
        if frame._scrolled != template._scrolled:
            scrolled = (scrolled - 1) & ((1 << 64) - 1)  # only inequality matters
        position = old_cursor.position
        try:
            engine.baseline(
                changed,
                datas,
                wrapped,
                [frame.grid[y].identity for y in changed],
                palettes,
                charges,
                exts,
                (position.row, position.col, bool(old_cursor.pending_wrap), scrolled),
                history_same,
                not meta_same,
            )
        except ValueError as error:
            if str(error) in ("row", "style table is full"):
                return "published frame the engine cannot hold"
            raise
        return None

    def _sync_history(
        self, engine: _Engine, g: Grid, hist_rows: int, cols: int
    ) -> str | None:
        """Make the engine's archive equal Python's; return a refusal reason or None."""
        count, held, generation = engine.hist_info()
        h = g.history
        if not hist_rows:
            if count:
                engine.hist_clear()
            return None
        if (
            type(h) is _RingHistory
            and h._source is engine
            and h._gen == generation
            and not h._dirty
            and len(h) == count
            and g.hist_bytes == held
        ) or (not h and not count and not g.hist_bytes):
            return None
        datas: list[bytes] = []
        wrapped: list[bool] = []
        identity: list[int] = []
        aux: list[PackedRow | None] = []
        palettes: list[tuple[_Key, ...] | None] = []
        charges: list[int] = []
        exts: list[list[_Ext] | None] = []
        total = 0
        for row in h:
            payload = _payload(row, cols)
            if isinstance(payload, str):
                return f"history {payload}"
            total += payload[3]
            datas.append(payload[0])
            exts.append(payload[1])
            palettes.append(payload[2])
            charges.append(payload[3])
            wrapped.append(row.wrapped)
            identity.append(row.identity)
            aux.append(row)  # ty: ignore[invalid-argument-type]
        if total != g.hist_bytes:
            return "history bytes"
        try:
            engine.load_history(datas, wrapped, identity, aux, palettes, charges, exts)
        except ValueError as error:
            if str(error) in ("row", "style table is full"):
                return "history row the engine cannot store"
            raise
        return None

    # -- adoption ----------------------------------------------------------------------

    def _detach(self, term: Terminal) -> None:
        # One lock spans the whole adoption: a reader thread's catch-up either
        # finishes first or finds the engine gone. A restore on another thread may have
        # adopted it already.
        with term.__dict__["_pubs"].lock:
            if term.__dict__.get("_eng") is not None:
                self._detach_locked(term)

    def _detach_locked(self, term: Terminal) -> None:
        d = term.__dict__
        self._catch_up_locked(term)
        eng: _Engine = d["_eng"]
        g: Grid = d["_native_grid"]
        if d["_hold"] and d["_nparser"].offset - eng.pending_length > d["_native_mark"]:
            d["_dirty"] = (
                True  # actions the engine applied under a hold, as _dispatch sets it
            )
        held = eng.pending()
        (
            y,
            x,
            pending,
            arow,
            acol,
            last,
            glyph,
            sequence,
            scrolled,
            start,
            touched,
            top,
            bottom,
            engine_options,
        ) = eng.state()
        pen = eng.pen()
        rows = eng.rows()
        viewport: Viewport = g.lines
        viewport[:] = list(rows)
        g.y, g.x, g.pending = y, x, pending
        if g.top != top or g.bottom != bottom:
            g.top, g.bottom = top, bottom
        g.anchor = None if arow == g.size.rows else Position(arow, acol)
        if last == _LAST_CLUSTER:
            g.last = eng.last_text().decode()
        elif last != _LAST_OPAQUE:
            g.last = chr(last) if last else ""
        g.glyph_sequence = glyph
        g.sequence = sequence
        # Assign only what Python's own operations would have assigned, in their order,
        # so that a checkpoint's bytes do not show which path ran.
        if d.pop("_native_hist"):
            _, nbytes, generation = eng.hist_info()
            h = g.__dict__["history"]
            if not (
                type(h) is _RingHistory
                and h._source is eng
                and h._gen == generation
                and not h._dirty
            ):
                g.__dict__["history"] = _RingHistory(
                    eng, eng.hist_view(), generation, g.size.cols
                )
                g.__dict__.pop("_history_snapshot", None)
            g.__dict__["hist_bytes"] = nbytes
        saved = eng.saved()

        def adopt_saved() -> None:
            """Terminal._save, for the cursor the engine saved itself."""
            assert saved is not None
            sy, sx, spending, swrap, skey, _, slink, sprotect, sorigin = saved
            cursor = (sy, sx, spending, _style(*skey), slink, sprotect)
            charset = (tuple(d["_charsets"]), d["_charset"], d["_single_shift"])
            if d["_config"].profile.screen.separate_alt_save_cursor:
                d["_dec_save"] = cursor, charset, (sorigin, swrap)
            else:
                g.saved, g.saved_charset, g.saved_modes = (
                    cursor,
                    charset,
                    (sorigin, swrap),
                )

        held_prepend = eng.leading()

        def set_leading() -> None:
            if held_prepend:
                g.leading = held_prepend.decode()
            elif touched & 1 and ("leading" not in g.__dict__ or g.leading):
                g.leading = ""

        def set_scrolled() -> None:
            if g.scrolled_total != scrolled:
                g.scrolled_total = scrolled

        # Instance attributes appear in the order Python's operations first set them
        # (a checkpoint writes them in that order): Grid.leading, the saved cursor and
        # scrolled_total. The engine reports which came first of each pair.
        saved_first = 0 if saved is None else saved[5]
        order: list[tuple[int, abc.Callable[[], None]]] = []
        has_leading = bool(held_prepend) or bool(touched & 1)
        has_scroll = bool(touched & 2)
        for name, fn, present in (
            ("leading", set_leading, has_leading),
            ("saved", adopt_saved, saved is not None),
            ("scrolled", set_scrolled, has_scroll),
        ):
            if not present:
                continue
            before = 0
            if name != "leading" and has_leading:
                before += (
                    bool(saved_first & 1) if name == "saved" else bool(touched & 4)
                )
            if name != "saved" and saved is not None:
                before += (
                    not saved_first & 1 if name == "leading" else not saved_first & 2
                )
            if name != "scrolled" and has_scroll:
                before += (
                    not touched & 4 if name == "leading" else bool(saved_first & 2)
                )
            order.append((before, fn))
        for _, fn in sorted(order, key=lambda item: item[0]):
            fn()
        d["_pen"] = _style(*pen)
        d["_protected"] = bool(engine_options & self.module.OPT_PROTECT)
        d["_link"] = eng.link()
        set_scrolled()  # a no-op unless it was not set above
        if start >= 0:
            d["_parser"].start = d["_native_base"] + start
        if held:
            # The engine consumed these bytes of an unfinished sequence; the
            # Python parser takes them over as if it had read them.
            parser = d["_parser"]
            parser.offset -= len(held)
            tokens = list(parser._tokens(held))  # not inside an assert: python -O
            assert not tokens
        d["_eng"] = None
        d.pop("_native_inactive", None)
        eng.leave()  # the read, if any, is over: free the gate
        for key in (
            "_native_grid",
            "_native_base",
            "_native_mark",
            "_nparser",
            "_native_template",
            "_native_binding",
            "_native_own",
            "_native_sync",
            "_native_engine_sync",
            "_listeners",
        ):
            del d[key]
        self.detaches += 1

    # -- reporting ---------------------------------------------------------------------

    def counters(self, *, reset: bool = False) -> dict[str, t.Any]:
        """Report engine totals, handoff reasons and attach counts."""
        now = self.module.global_counters(False)
        result: dict[str, t.Any] = {}
        for key, value in now.items():
            before = self._base[key]
            if key == "stops":
                result[key] = {k: v - before[k] for k, v in value.items()}
            elif key == "csi_finals":
                result[key] = {
                    k: v - before.get(k, 0)
                    for k, v in value.items()
                    if v - before.get(k, 0)
                }
            elif key in ("live_bytes", "peak_live_bytes", "links_live"):
                result[key] = value
            else:
                result[key] = value - before
        result.update(
            attaches=self.attaches,
            detaches=self.detaches,
            tokens_applied=self.tokens,
            refusals=dict(self.refusals),
            strategy=self.strategy_name,
            mode=self.mode,
            disabled=self.disabled,
        )
        handles = self.module.handle_counters(reset)
        result.update({f"runs_handle_{k}": v for k, v in handles.items()})
        if reset:
            self._base = now
            self.refusals.clear()
            self.attaches = self.detaches = self.tokens = 0
        return result


# -------------------------------------------------------------------------- admission


_MODULES: dict[Path, _Module] = {}


def _load_module(path: Path) -> _Module:
    """Load the shim once per path; every terminal that selects it shares the module."""
    known = _MODULES.get(path)
    if known is not None:
        return known
    spec = importlib.util.spec_from_file_location("_vtengine", path)
    if spec is None or spec.loader is None:
        msg = f"cannot load native engine from {path}"
        raise NativeAdmissionError(msg)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return _MODULES.setdefault(path, t.cast("_Module", module))


_KAT_STREAM = (
    b"abcdefg\r\nx\x1b[1;31mQ\x1b[2D\x1b[2bZ\x1b[44m\x1b[K\x1b[0;38:2::9:8:7mw"
    b"\x1b]2;t\x07\x1bX"
)
_KAT_DIGEST = "d9a68cff614b4100f60050f15ccb4c55891bbfcfe5fa67a5a9f5e8999737a2ca"
_KAT_LIMITS = (131_072, 8_388_608, 4_194_304, 4096, 2, 1 << 40, 32, 22)


def _known_answer(module: _Module, strategy: int) -> None:
    """Run small fixed streams through a fresh engine and compare the exact result."""
    engine = module.Engine(3, 6, strategy)
    blank = bytes(6 * _COLUMN.size)

    def fresh() -> None:
        engine.hist_clear()
        engine.load(
            [blank] * 3,
            [False] * 3,
            [1, 2, 3],
            [None] * 3,
            (0, 0, False, 3, 0, 0, 0, 3, 0, 0, 2),
            bytes(6),
            0,
            100,
            _KAT_LIMITS,
            [None] * 3,
            (0, 0, 0, 0),
            [None] * 3,
            [16 + (_COLUMN.size + 1) * 6] * 3,
        )

    def signature() -> list[tuple[bool, int, tuple[tuple[str, bool, int, _Key], ...]]]:
        return [
            (
                r.wrapped,
                r.identity,
                tuple((c.text, c.written, c._origin, _style_key(c.style)) for c in r),
            )
            for r in engine.rows()
        ]

    fresh()
    data: abc.Buffer = _KAT_STREAM
    tokens = []
    while True:
        left = engine.feed(data)
        token = left < 0
        if token:
            left = ~left
        data = memoryview(_KAT_STREAM)[len(_KAT_STREAM) - left :]
        if not token:
            break
        tokens.append(engine.token())
    digest = hashlib.sha256(repr(signature()).encode()).hexdigest()
    if (
        left != 2
        or tokens != [(2, b"t", 1)]
        or engine.state()[:3] != (2, 2, False)
        or digest != _KAT_DIGEST
        or engine.serial != 0
    ):
        msg = "native engine failed its known-answer test"
        raise NativeAdmissionError(msg)
    fresh()
    held = engine.feed(b"\x1b[3") + engine.feed(b"1;4") + engine.feed(b"4mA")
    first = signature()[0][2][0]
    if held or first[0] != "A" or first[3] != (1 << 24 | 1, 1 << 24 | 4, 0, 0):
        msg = "native engine failed its split-sequence known-answer test"
        raise NativeAdmissionError(msg)
    fresh()
    charge = 100 + 3 * (16 + (_COLUMN.size + 1) * 6)
    if engine.feed(b"hi") != 0 or engine.drain()[1] != (charge,):
        msg = "native engine failed its publication known-answer test"
        raise NativeAdmissionError(msg)
    fresh()
    row = 16 + (_COLUMN.size + 1) * 6
    if (
        engine.feed(b"\n" * 5) != 0
        or engine.hist_info()[:2] != (2, 2 * row)
        or engine.drain()[1][-1:] != (100 + 2 * row + 3 * row,)
    ):
        msg = "native engine failed its history known-answer test"
        raise NativeAdmissionError(msg)
    fresh()
    # A joined mark, a wide glyph and a cut scalar: width, grapheme and UTF-8 state.
    if (
        engine.feed("a\u0301\u4e2d".encode() + b"\xe4\xb8") != 0
        or engine.pending_length != 2
        or engine.state()[:2] != (0, 3)
        or engine.feed(b"\xadz") != 0
        or next(iter(engine.rows())).text != "a\u0301\u4e2d\u4e2dz"
        or engine.state()[:2] != (0, 6 - 1)
    ):
        msg = "native engine failed its Unicode known-answer test"
        raise NativeAdmissionError(msg)
    # Older companion builds consumed both joins with the wrong pen or cluster.
    for prefix, tail in (("A\u0600", "\x1b[bX"), ("ABCDE♥\x1b[44m", "\ufe0f")):
        fresh()
        if engine.feed((prefix + tail).encode()) != len(tail.encode()):
            msg = "native engine failed its Unicode handoff test"
            raise NativeAdmissionError(msg)


def _style_fields(style: Style) -> tuple[object, ...]:
    """Every field of a Style with its exact type, so a lookalike value cannot pass."""
    return tuple(
        (type(value), value)
        for value in (getattr(style, f.name) for f in dataclasses.fields(Style))
    )


# Keys that reach every color kind, every underline and every attribute bit.
_STYLE_KATS = (
    (0, 0, 0, 0),
    ((1 << 24) | 15, (2 << 24) | 255, (3 << 24) | 0xFFFFFF, 5 | 0xFF00),
    ((3 << 24) | 0x010203, (1 << 24) | 0, (2 << 24) | 0, 1 | (1 << 9) | (1 << 14)),
    ((2 << 24) | 7, 0, (3 << 24) | 0x800080, 3 | (1 << 8) | (1 << 15)),
    (0, (3 << 24) | 0x7F7F7F, (1 << 24) | 9, 2 | (1 << 10) | (1 << 12)),
)


def _style_known_answer(module: _Module) -> None:
    """Require the engine's Styles to equal Python's, field and type alike."""
    for key in _STYLE_KATS:
        made, expected = module.make_style(*key), _style(*key)
        if (
            type(made) is not Style
            or made != expected
            or hash(made) != hash(expected)
            or repr(made) != repr(expected)
            or _style_fields(made) != _style_fields(expected)
        ):
            msg = "native engine failed its Style known-answer test"
            raise NativeAdmissionError(msg)


def _verify(path: Path, strategy: str) -> _Module:
    if sys.byteorder != "little":
        msg = "the native engine needs a little-endian host"
        raise NativeAdmissionError(msg)
    module = _load_module(path)
    if module.ABI != _ABI or module.abi_version() != _ABI:
        msg = (
            f"native engine ABI mismatch: shim {module.ABI}, "
            f"library {module.abi_version()}, expected {_ABI}"
        )
        raise NativeAdmissionError(msg)
    from .. import unicode as tables

    try:
        module.set_unicode(tables._INDEX, tables._BLOCKS)
    except ValueError as error:
        msg = f"native engine refused the Unicode tables: {error}"
        raise NativeAdmissionError(msg) from error
    module.bind(PackedRow, Run, _style, _cell, zlib.compress)
    _known_answer(module, module.COW if strategy == "cow" else module.COPY)
    _style_known_answer(module)
    return module


def admit(
    library: str | os.PathLike[str], strategy: str, mode: str, *, audit: bool = False
) -> NativeBinding | None:
    """Load a shared engine and verify it, without selecting it anywhere."""
    if mode not in ("strict", "auto") or strategy not in ("cow", "copy"):
        msg = "mode is strict or auto; strategy is cow or copy"
        raise ValueError(msg)
    path = Path(library).resolve()
    try:
        module = _verify(path, strategy)
    except Exception as error:
        if mode == "strict":
            if isinstance(error, NativeAdmissionError):
                raise
            msg = f"native engine admission failed: {error!r}"
            raise NativeAdmissionError(msg) from error
        warnings.warn(
            f"libvt native engine unavailable, using Python: {error!r}",
            RuntimeWarning,
            stacklevel=3,
        )
        return None
    return NativeBinding(module, path, strategy=strategy, mode=mode, audit=audit)


def install(
    library: str | os.PathLike[str],
    *,
    strategy: str = "cow",
    mode: str = "strict",
    audit: bool = False,
) -> NativeBinding | None:
    """Load a shared engine, verify it, and select it for every new input.

    ``strict`` raises :class:`NativeAdmissionError` for any admission failure.
    ``auto`` warns and leaves the pure Python path in place. Neither mode hides a
    later failure.
    """
    binding = admit(library, strategy, mode, audit=audit)
    Terminal._native = binding
    _implementation.override(Terminal, binding, str(Path(library).resolve()))
    return binding


def restore(term: Terminal) -> None:
    """Return one terminal to the pure Python path, adopting any native state first.

    Clear the selection to prevent a new attach. Claiming the engine waits for
    its part of the current read and makes the next call apply no bytes. Adopt
    the viewport under the publication lock.
    """
    d = term.__dict__
    with d["_pubs"].lock:
        selection = d.get("_native", _ABSENT)
        engines = d.pop("_native_engines", None)
        # None, not absent: a class-wide default must not attach this terminal again.
        d["_native"] = None
    engine = d.get("_eng")
    if engine is not None:
        try:
            engine.claim(_CLAIM_SECONDS)
        except BaseException:
            # The wait for a read on another thread timed out: nothing was adopted, so
            # the terminal keeps its engine, its selection and its next read.
            with d["_pubs"].lock:
                if selection is _ABSENT:
                    d.pop("_native", None)
                else:
                    d["_native"] = selection
                if engines is not None:
                    d.setdefault("_native_engines", engines)
            raise
        binding = d.get("_native_binding")
        if binding is not None:
            binding._detach(term)


_ABSENT = object()
_CLAIM_SECONDS = 5.0  # how long a restore waits for a read in flight on another thread


def uninstall() -> None:
    """Return every new input to the pure Python path."""
    Terminal._native = None
    _implementation.override(Terminal, None, None)


def select(
    term: Terminal,
    library: str | os.PathLike[str],
    *,
    strategy: str = "cow",
    mode: str = "strict",
    audit: bool = False,
) -> NativeBinding | None:
    """Attach a caller-supplied engine library to one terminal."""
    binding = admit(library, strategy, mode, audit=audit)
    restore(term)
    term._parser.__dict__.pop("_native_scan", None)
    term._native = binding
    return binding


def admit_package(
    *, strict: bool, module_name: str = "libvt_native._vtengine"
) -> tuple[NativeBinding, str]:
    """Admit the bundled or ``libvt-native`` engine, for every new terminal.

    The shim is imported through the normal import system and registered under its
    path, so a later ``select`` of the same file does not initialise it twice. Raises
    on any failure: the caller keeps pure Python and records the message.
    """
    module = importlib.import_module(module_name)
    path = Path(module.__file__ or "").resolve()
    _MODULES.setdefault(path, t.cast("_Module", module))
    verified = _verify(path, "cow")
    binding = NativeBinding(
        verified, path, strategy="cow", mode="strict" if strict else "auto"
    )
    return binding, str(path)
