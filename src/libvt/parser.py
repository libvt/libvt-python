"""Incremental ECMA-48 grammar with bounded strings and wire offsets."""

from __future__ import annotations

import codecs
import enum
import typing as t
from collections import abc
from dataclasses import dataclass, field

from ._buffers import wire_bytes
from .config import _DEFAULT_CONFIG, Limits

_C1_SCALARS = dict.fromkeys(range(0x80, 0xA0))


type ParserEncoding = t.Literal["utf-8", "latin-1"]


class ParserState(enum.IntEnum):
    """Current DEC control grammar phase, independent of the text decoder."""

    GROUND = 0
    ESCAPE = 1
    ESCAPE_INTERMEDIATE = 2
    CSI_ENTRY = 3
    CSI_PARAM = 4
    CSI_INTERMEDIATE = 5
    CSI_IGNORE = 6
    DCS_ENTRY = 7
    DCS_PARAM = 8
    DCS_INTERMEDIATE = 9
    DCS_PASSTHROUGH = 10
    DCS_IGNORE = 11
    OSC_STRING = 12
    SOS_PM_APC_STRING = 13
    STRING_ESC = 14


_PHASES = {
    "ground": ParserState.GROUND,
    "esc": ParserState.ESCAPE,
    "csi": ParserState.CSI_ENTRY,
    "dcs_header": ParserState.DCS_ENTRY,
    "csi_ignore": ParserState.CSI_IGNORE,
    "dcs_ignore": ParserState.DCS_IGNORE,
    "dcs": ParserState.DCS_PASSTHROUGH,
    "osc": ParserState.OSC_STRING,
    "apc": ParserState.SOS_PM_APC_STRING,
    "ignored": ParserState.SOS_PM_APC_STRING,
    "rename": ParserState.SOS_PM_APC_STRING,
}


def _encoding(name: str) -> ParserEncoding:
    if name == "utf-8":
        return "utf-8"
    if name == "latin-1":
        return "latin-1"
    msg = f"unsupported parser encoding: {name}"
    raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Params:
    """CSI parameter groups retaining omissions and colon subparameters."""

    groups: tuple[tuple[int | None, ...], ...] = ((None,),)
    _discarded_colons: int = field(default=0, kw_only=True, repr=False, compare=False)

    def get(self, index: int = 0, default: int = 1) -> int:
        """Read the first scalar in a group using the command's zero default."""
        if index >= len(self.groups):
            return default
        return self.groups[index][0] or default


@dataclass(frozen=True, slots=True)
class WireParams:
    """Flat 16-bit parameters with bit masks for omitted slots and colon separators."""

    values: tuple[int, ...] = ()
    colon_mask: int = 0
    omitted_mask: int = 0

    @classmethod
    def _from_params(cls, params: Params) -> WireParams:
        values: list[int] = []
        colons = omitted = 0
        if params.groups != ((None,),):
            for group in params.groups:
                for within, value in enumerate(group):
                    bit = 1 << len(values)
                    if within:
                        colons |= bit
                    if value is None:
                        omitted |= bit
                    values.append(min(value or 0, 65535))
        return cls(
            tuple(values), colons | (params._discarded_colons << len(values)), omitted
        )

    def get(self, index: int, default: int = 1) -> int:
        """Read a scalar, substituting the default for zero or an absent slot."""
        return (self.values[index] or default) if index < len(self.values) else default

    def raw_or_default(self, index: int, default: int = 0) -> int:
        """Read an explicit zero and substitute the default only for a missing value."""
        if index >= len(self.values) or self.omitted_mask & (1 << index):
            return default
        return self.values[index]

    def is_subparam(self, index: int) -> bool:
        """Return whether a colon introduced the slot at this zero-based index.

        When ``Limits.max_params`` clips the header, two extra bits in
        ``colon_mask`` record separators beyond ``values``. For
        ``n = len(values)``, bit ``n`` describes the first discarded slot.
        Bit ``n + 1`` records whether any later slot began with a colon.
        """
        return bool(self.colon_mask & (1 << index))

    def groups(self) -> list[tuple[int, ...]]:
        """Return scalar groups separated by semicolons, using zero for omissions."""
        groups: list[tuple[int, ...]] = []
        start = 0
        for i in range(1, len(self.values)):
            if not self.is_subparam(i):
                groups.append(self.values[start:i])
                start = i
        if self.values:
            groups.append(self.values[start:])
        return groups


@dataclass(frozen=True, slots=True)
class Print:
    """A decoded run of printable Unicode text."""

    text: str


@dataclass(frozen=True, slots=True)
class Execute:
    """A single executable control byte."""

    byte: int


@dataclass(frozen=True, slots=True)
class Esc:
    """An ESC sequence with its intermediate and final bytes."""

    intermediates: str
    final: str


@dataclass(frozen=True, slots=True)
class Csi:
    """A complete control sequence with grouped parameters."""

    prefix: str
    params: Params
    intermediates: str
    final: str


@dataclass(frozen=True, slots=True)
class Osc:
    """An operating-system command with its payload and original terminator."""

    code: int
    data: bytes
    terminator: bytes


class _AbortedOsc(Osc):
    """An implicit OSC dispatch at the ESC preceding its lookahead byte."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Dcs(Csi):
    """A device-control string with the parsed introducer and payload."""

    data: bytes


@dataclass(frozen=True, slots=True)
class Apc:
    """An application-program command payload."""

    data: bytes


@dataclass(frozen=True, slots=True)
class ParseDiagnostic:
    """A parser diagnostic with its absolute wire offset."""

    kind: str
    offset: int
    detail: str


type Action = Print | Execute | Esc | Csi | Osc | Dcs | Apc | ParseDiagnostic


@dataclass(frozen=True, slots=True)
class _WindowRename:
    data: bytes


type _Token = Action | _WindowRename


class _PayloadSink(t.Protocol):
    def on_print(self, text: str) -> None:
        """Receive decoded printable text."""
        ...

    def on_execute(self, byte: int) -> None:
        """Receive an executable control byte."""
        ...

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        """Receive an operating-system command and its terminator."""
        ...

    def on_apc(self, data: bytes) -> None:
        """Receive an application command payload."""
        ...


class ActionSink(_PayloadSink, t.Protocol):
    """Typed callbacks for streaming parser actions."""

    def on_esc(self, intermediates: str, final: str) -> None:
        """Receive a completed escape sequence."""
        ...

    def on_csi(
        self, prefix: str, params: Params, intermediates: str, final: str
    ) -> None:
        """Receive a grouped control sequence."""
        ...

    def on_dcs(
        self, prefix: str, params: Params, intermediates: str, final: str, data: bytes
    ) -> None:
        """Receive a device-control string with its introducer and data."""
        ...

    def on_diagnostic(self, kind: str, offset: int, detail: str) -> None:
        """Receive an error category, wire offset and explanation."""
        ...


class WireActionSink(_PayloadSink, t.Protocol):
    """Callbacks for byte-valued headers and bounded, flattened CSI parameters."""

    def on_esc(self, intermediates: bytes, final: int) -> None:
        """Receive the original ESC intermediate and final bytes."""
        ...

    def on_csi(
        self, prefix: int, params: WireParams, intermediates: bytes, final: int
    ) -> None:
        """Receive a numeric prefix (zero if absent), parameters and wire selectors."""
        ...

    def on_dcs(
        self,
        prefix: int,
        params: WireParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        """Receive a DCS header and its decoded body."""
        ...


def _send_payload(
    action: Print | Execute | Osc | Apc | _WindowRename,
    sink: _PayloadSink,
) -> None:
    if isinstance(action, Print):
        sink.on_print(action.text)
    elif isinstance(action, Execute):
        sink.on_execute(action.byte)
    elif isinstance(action, Osc):
        sink.on_osc(action.code, action.data, action.terminator)
    elif isinstance(action, Apc):
        sink.on_apc(action.data)
    else:
        rename = getattr(sink, "on_window_rename", None)
        if rename is not None:
            rename(action.data)


# State machine overview (DEC VT500 / ECMA-48):
# - Text runs stay in "ground", decoding bytes through UTF-8 or Latin-1.
# - 7-bit controls enter "esc" then dispatch C0/ESC or pivot into "csi",
#   "dcs_header", "osc", "apc", "ignored" (SOS/PM), or tmux "rename".
# - Under Latin-1, C1 bytes (0x80..0x9F) trigger the same control transitions.
# - String bodies collect up to Config.limits per-family budgets, mark overflow
#   rather than reallocating unboundedly, and end on ST (ESC \, 0x9C in Latin-1)
#   or BEL (OSC only); tmux DCS passthrough unescapes doubled ESC bytes.
# - Malformed CSI/DCS headers drop bytes in "csi_ignore"/"dcs_ignore" until ST
#   or a valid final byte returns to "ground".


class Parser:
    """An incremental decoder for one ordered stream of VT bytes."""

    _native_scan: abc.Callable[[bytes, int, bool], int] | None = None
    _extra_slots: int = 0
    _extra_colons: int = 0

    def __init__(
        self,
        *,
        encoding: str = "utf-8",
        limits: Limits = _DEFAULT_CONFIG.limits,
        allow_encoding_switch: bool = False,
        tmux_passthrough: bool = True,
        tmux_window_rename: bool = False,
        abort_dispatch_osc: bool = False,
    ) -> None:
        self.tmux_passthrough = tmux_passthrough
        self.tmux_window_rename = tmux_window_rename
        self.abort_dispatch_osc = abort_dispatch_osc
        self.initial_encoding = _encoding(encoding)
        self.allow_encoding_switch = allow_encoding_switch
        self.limits = limits
        self.reset()

    def reset(self) -> None:
        """Return to byte zero in the initial encoding and clear all partial input."""
        self.encoding = self.initial_encoding
        self.decoder = codecs.getincrementaldecoder(self.encoding)("replace")
        self.state = "ground"
        self.header = ""
        self.payload = bytearray()
        self.dcs: Csi | None = None
        self.start = 0
        self.offset = 0
        self.overflow = False
        self._extra_slots = self._extra_colons = 0
        self._tmux_prefix = -1
        self.string_escape = False
        self.ended = False

    def set_encoding(self, encoding: str) -> None:
        """Select a wire decoder without interrupting an open control sequence.

        Changing the encoding drops a partial UTF-8 character. Selecting
        the active encoding again preserves it. An unsupported encoding
        raises :exc:`ValueError`.
        """
        selected = _encoding(encoding)
        if self.encoding != selected:
            self.encoding = selected
            self.decoder = codecs.getincrementaldecoder(selected)("replace")

    @property
    def utf8_pending(self) -> bool:
        """Whether the decoder retains a leading part of a UTF-8 scalar."""
        return bool(self.decoder.getstate()[0])

    @property
    def phase(self) -> ParserState:
        """Read the control grammar phase, including invalid and partial headers."""
        if self.string_escape:
            return ParserState.STRING_ESC
        if self.header:
            if self.state == "esc":
                return ParserState.ESCAPE_INTERMEDIATE
            if self.state == "csi":
                return (
                    ParserState.CSI_INTERMEDIATE
                    if self.header[-1] < "0"
                    else ParserState.CSI_PARAM
                )
            if self.state == "dcs_header":
                return (
                    ParserState.DCS_INTERMEDIATE
                    if self.header[-1] < "0"
                    else ParserState.DCS_PARAM
                )
        return _PHASES[self.state]

    @property
    def at_ground_state(self) -> bool:
        """Whether text and control parsing can both start a fresh sequence."""
        return self.ground

    @property
    def ground(self) -> bool:
        """Whether both the control parser and text decoder are at a boundary."""
        return self.state == "ground" and not self.utf8_pending

    @property
    def continuation_bytes(self) -> int:
        """Count wire bytes needed to describe the in-progress prefix."""
        return (
            len(self.decoder.getstate()[0])
            if self.state == "ground"
            else self.offset - self.start
        )

    def _open(self, family: str) -> None:
        self.state = family
        self.header = ""
        self.payload.clear()
        self.dcs = None
        self.overflow = False
        self._extra_slots = self._extra_colons = 0
        self._tmux_prefix = -1
        self.string_escape = False

    def _header(self, final: str) -> Csi:
        chars = self.header
        p = 0
        while p < len(chars) and chars[p] in "<=>?":
            p += 1
        i = p
        while i < len(chars) and "0" <= chars[i] <= "?":
            i += 1
        groups = tuple(
            tuple(
                min(2**31 - 1, int(v[:10])) if v and v.isdecimal() else None
                for v in g.split(":")
            )
            for g in chars[p:i].split(";")
        )
        return Csi(
            chars[:p],
            Params(groups, _discarded_colons=self._extra_colons),
            chars[i:],
            final,
        )

    def _payload_field(self) -> str:
        return {"dcs": "max_dcs_bytes", "apc": "max_apc_bytes"}.get(
            self.state, "max_osc_bytes"
        )

    def _header_slots(self) -> int:
        if any(ch.isdecimal() or ch in ":;" for ch in self.header):
            return 1 + self.header.count(";") + self.header.count(":")
        return 0

    def _header_byte(self, byte: int) -> None:
        """Retain bounded numeric slots and the colon flags of discarded parameters."""
        digit = 48 <= byte <= 57
        separator = byte in (58, 59)
        if (
            digit
            and self.limits.max_params == 0
            and not self.limits._within("max_params", 1)
        ):
            self._extra_slots = max(self._extra_slots, 1)
        if separator and (
            self._extra_slots
            or not self.limits._within(
                "max_params", self.header.count(";") + self.header.count(":") + 2
            )
        ):
            if byte == 58:
                self._extra_colons |= 1 if self._extra_slots == 0 else 2
            self._extra_slots = min(2, self._extra_slots + 1)
        elif digit and self._extra_slots:
            return
        elif (
            digit
            and self.header.endswith("0")
            and (len(self.header) == 1 or not self.header[-2].isdecimal())
        ):
            self.header = self.header[:-1] + chr(byte)
        elif digit and len(self.header) >= 10 and self.header[-10:].isdecimal():
            self.header = self.header[:-10] + "2147483647"
        elif len(self.header) >= max(16, self.limits.max_params * 12):
            self.limits._within("max_params", len(self.header) // 12 + 1)
            self.overflow = True
        elif not self.overflow:
            self.header += chr(byte)

    def _done_string(
        self, terminator: bytes, *, aborted: bool = False, wire_params: bool = False
    ) -> _Token | None:
        family, data, header = self.state, bytes(self.payload), self.dcs
        clipped_header = family == "dcs" and self._extra_slots and not wire_params
        bad = self.overflow
        self._open("ground")
        if bad:
            return ParseDiagnostic(
                "limit", self.start, f"{family} payload exceeded budget"
            )
        if clipped_header:
            return ParseDiagnostic(
                "limit", self.start, "DCS parameters exceeded budget"
            )
        if family == "osc":
            code, _, value = data.partition(b";")
            digits = code.lstrip(b"0") or b"0"
            selector = int(digits) if code.isdigit() and len(digits) <= 5 else -1
            command = _AbortedOsc if aborted else Osc
            return command(selector if selector <= 65535 else -1, value, terminator)
        if family == "rename":
            return _WindowRename(data)
        if family == "apc":
            return Apc(data)
        if family == "dcs" and header is not None:
            return Dcs(
                header.prefix, header.params, header.intermediates, header.final, data
            )
        return None

    def _put(self, b: int, wire_sink: WireActionSink | None) -> None:
        if 0 <= self._tmux_prefix < 4:
            self._tmux_prefix = (
                self._tmux_prefix + 1 if b == b"mux;"[self._tmux_prefix] else -1
            )
        if self.overflow:
            return
        if self.state == "dcs":
            budget = self.limits.max_dcs_bytes
        elif self.state == "apc":
            budget = self.limits.max_apc_bytes
        else:
            budget = self.limits.max_osc_bytes
        if len(self.payload) < budget:
            self.payload.append(b)
            return
        self.limits._within(self._payload_field(), len(self.payload) + 1)
        self.overflow = True
        callback = getattr(wire_sink, "on_overflow", None)
        if callback is not None:
            callback("esc" if self.state == "rename" else self.state, budget)

    def _tokens(
        self, data: abc.Buffer, *, wire_sink: WireActionSink | None = None
    ) -> abc.Generator[_Token, None, None]:
        if self.ended:
            msg = "parser has finished"
            raise ValueError(msg)
        raw = wire_bytes(data)
        wire_params = wire_sink is not None
        i = 0
        while i < len(raw):
            b = raw[i]
            i += 1
            self.offset += 1
            c1 = self.encoding == "latin-1" and 128 <= b <= 159
            # Inside string payloads (OSC/DCS/APC/ignored/rename), consume bytes until
            # ST (ESC \, BEL for OSC, or Latin-1 0x9C) while unescaping tmux ESC ESC.
            if self.state in ("osc", "dcs", "apc", "ignored", "rename") and (
                not c1
                or b == 156
                or (self.overflow and wire_sink is None)
                or self.string_escape
            ):
                out = None
                if self.string_escape:
                    if b == 92:
                        out = self._done_string(b"\x1b\\", wire_params=wire_params)
                    elif (
                        b == 27
                        and self._tmux_prefix == 4
                        and (wire_sink is None or self.limits.max_dcs_bytes >= 4)
                    ):
                        self.string_escape = False
                        self._put(27, wire_sink)
                    elif self.overflow and wire_sink is None:
                        self.string_escape = b == 27
                    else:
                        i -= 1
                        self.offset -= 1
                        if (
                            self.state == "osc"
                            and self.abort_dispatch_osc
                            and not self.overflow
                            and b not in (24, 26)
                        ):
                            committed = self._done_string(b"\x1b\\", aborted=True)
                            if committed is not None:
                                yield committed
                        self._open("esc")
                        self.start = self.offset - 1
                    if out is not None:
                        yield out
                    continue
                if b == 27:
                    self.string_escape = True
                elif b in (24, 26):
                    self._open("ground")
                elif b == 7 and self.state == "osc":
                    out = self._done_string(b"\a")
                elif b == 156 and self.encoding == "latin-1":
                    out = self._done_string(b"\x9c", wire_params=wire_params)
                elif self.state != "ignored" and (b != 127 or self.state != "dcs"):
                    self._put(b, wire_sink)
                if out is not None:
                    yield out
                continue
            # Flush any buffered multibyte text before processing ESC, C0, DEL, or C1.
            if b == 27 or c1 or b < 32 or b == 127:
                pending = self.decoder.decode(b"", final=True)
                self.decoder.reset()
                if pending:
                    yield Print(pending)
                if b == 27:
                    self._open("esc")
                    self.start = self.offset - 1
                elif c1 and b in (144, 152, 155, 157, 158, 159):
                    self._open(
                        {
                            144: "dcs_header",
                            152: "ignored",
                            155: "csi",
                            157: "osc",
                            158: "ignored",
                            159: "apc",
                        }[b]
                    )
                    self.start = self.offset - 1
                elif c1:
                    self._open("ground")
                    if b != 156:
                        yield Esc("", chr(b - 64))
                elif b in (24, 26) and self.state != "ground":
                    self._open("ground")
                elif b != 127 and self.state != "dcs_ignore":
                    yield Execute(b)
                continue
            # Scan printable ground runs in bulk; _native_scan mirrors this in C.
            if self.state == "ground":
                j = i
                native = getattr(self, "_native_scan", None)
                if native is not None:
                    j = native(raw, i, self.encoding == "latin-1")
                else:
                    while (
                        j < len(raw)
                        and raw[j] >= 32
                        and raw[j] != 127
                        and not (self.encoding == "latin-1" and 128 <= raw[j] <= 159)
                    ):
                        j += 1
                chunk = raw[i - 1 : j]
                self.offset += j - i
                i = j
                text = self.decoder.decode(chunk)
                if not text.isascii():
                    text = text.translate(_C1_SCALARS)
                if text:
                    yield Print(text)
                continue
            if self.state == "esc":
                if b > 126:
                    self._open("ground")
                elif not self.header and b == 107 and self.tmux_window_rename:
                    self._open("rename")
                elif not self.header and b in (80, 88, 91, 93, 94, 95):
                    self._open(
                        {
                            80: "dcs_header",
                            88: "ignored",
                            91: "csi",
                            93: "osc",
                            94: "ignored",
                            95: "apc",
                        }[b]
                    )
                elif 32 <= b <= 47:
                    if len(self.header) < 16:
                        self.header += chr(b)
                    else:
                        self.overflow = True
                else:
                    head = self.header
                    self._open("ground")
                    if self.allow_encoding_switch and head == "%" and b in (64, 71):
                        self.set_encoding("latin-1" if b == 64 else "utf-8")
                    yield Esc(head, chr(b))
                continue
            # Skip ignored CSI/DCS bodies, collect parameters, or dispatch final.
            if self.state in ("csi_ignore", "dcs_ignore"):
                if self.state == "csi_ignore" and 64 <= b <= 126:
                    self._open("ground")
                continue
            if b > 126 or (
                self.header and 48 <= b < 64 and (b >= 60 or self.header[-1] < "0")
            ):
                self._open("csi_ignore" if self.state == "csi" else "dcs_ignore")
                continue
            if 64 <= b <= 126:
                family = self.state
                if self.overflow or (
                    family == "csi" and self._extra_slots and not wire_params
                ):
                    if family == "dcs_header":
                        self.state = "dcs"
                        self.overflow = True
                    else:
                        self._open("ground")
                        yield ParseDiagnostic(
                            "limit", self.start, "CSI parameters exceeded budget"
                        )
                else:
                    seq = self._header(chr(b))
                    if family == "dcs_header":
                        self.state = "dcs"
                        self.dcs = seq
                        if (
                            self.tmux_passthrough
                            and seq.final == "t"
                            and not self.header
                        ):
                            self._tmux_prefix = 0
                    else:
                        self._open("ground")
                        yield seq
            elif 32 <= b < 64:
                self._header_byte(b)

    def scan(self, data: abc.Buffer) -> abc.Iterator[Action]:
        """Yield standard parser actions in wire order."""
        for token in self._tokens(data):
            if isinstance(token, _AbortedOsc):
                yield Osc(token.code, token.data, token.terminator)
            elif not isinstance(token, _WindowRename):
                yield token

    def feed(self, data: abc.Buffer) -> list[Action]:
        """Decode a chunk into parser actions without flushing a partial sequence."""
        return list(self.scan(data))

    def feed_to(self, data: abc.Buffer, sink: ActionSink) -> None:
        """Dispatch the typed fields of each action from :meth:`feed`.

        An overlong parameter list or string produces a limit diagnostic
        for sinks with ``on_diagnostic``. The parser discards an oversized
        string through its terminator. Use :meth:`feed_wire_to` to inspect
        clipped parameters or receive a string overflow as it happens.
        """
        for action in self._tokens(data):
            if isinstance(action, Dcs):
                sink.on_dcs(
                    action.prefix,
                    action.params,
                    action.intermediates,
                    action.final,
                    action.data,
                )
            elif isinstance(action, Csi):
                sink.on_csi(
                    action.prefix, action.params, action.intermediates, action.final
                )
            elif isinstance(action, Esc):
                sink.on_esc(action.intermediates, action.final)
            elif isinstance(action, ParseDiagnostic):
                diagnostic = getattr(sink, "on_diagnostic", None)
                if diagnostic is not None:
                    diagnostic(action.kind, action.offset, action.detail)
            else:
                _send_payload(action, sink)

    def feed_wire_to(self, data: abc.Buffer, sink: WireActionSink) -> None:
        """Dispatch wire selectors and clipped 16-bit parameters to a primitive sink.

        ESC, CSI and DCS finals and private prefixes are byte values.
        A missing prefix is zero. Intermediates remain bytes.

        An optional ``on_overflow(kind, limit)`` callback runs once when
        a string first exceeds its byte budget. The kind is ``"osc"``,
        ``"dcs"``, ``"apc"`` or ``"esc"`` for a tmux window rename. The
        parser drops the payload. An interrupting ESC or a Latin-1 C1
        introducer can start the next command.
        """
        for action in self._tokens(data, wire_sink=sink):
            if isinstance(action, Csi):
                prefix = ord(action.prefix) if action.prefix else 0
                params = WireParams._from_params(action.params)
                mids = action.intermediates.encode("ascii")
                final = ord(action.final)
                if isinstance(action, Dcs):
                    sink.on_dcs(prefix, params, mids, final, action.data)
                else:
                    sink.on_csi(prefix, params, mids, final)
            elif isinstance(action, Esc):
                sink.on_esc(action.intermediates.encode("ascii"), ord(action.final))
            elif not isinstance(action, ParseDiagnostic):
                _send_payload(action, sink)

    def finish(self) -> list[Action]:
        """Flush pending text and report an unfinished control at end of stream."""
        if self.ended:
            return []
        out: list[Action] = []
        tail = self.decoder.decode(b"", final=True)
        if tail:
            out.append(Print(tail))
        if self.state != "ground":
            out.append(ParseDiagnostic("incomplete", self.start, self.state))
        self._open("ground")
        self.ended = True
        return out


__all__ = [
    "Action",
    "ActionSink",
    "Apc",
    "Csi",
    "Dcs",
    "Esc",
    "Execute",
    "Osc",
    "Params",
    "ParseDiagnostic",
    "Parser",
    "ParserEncoding",
    "ParserState",
    "Print",
    "WireActionSink",
    "WireParams",
]
