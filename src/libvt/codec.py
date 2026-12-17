"""Display-safe explanations with half-open VT wire offsets."""

from __future__ import annotations

from collections import abc
from dataclasses import dataclass

from . import parser
from ._buffers import wire_bytes
from .modes import AnsiMode, DecMode


@dataclass(frozen=True, slots=True)
class ExplainedSpan:
    """A display-safe interpretation of a half-open interval of wire bytes."""

    start: int
    stop: int
    family: str
    mnemonic: str
    description: str


_CONTROLS = {
    0: "NUL",
    5: "ENQ",
    7: "BEL",
    8: "BS",
    9: "HT",
    10: "LF",
    11: "VT",
    12: "FF",
    13: "CR",
    14: "SO",
    15: "SI",
    17: "DC1",
    19: "DC3",
}
_CSI = {
    "@": "ICH",
    "A": "CUU",
    "B": "CUD",
    "C": "CUF",
    "D": "CUB",
    "E": "CNL",
    "F": "CPL",
    "G": "CHA",
    "H": "CUP",
    "I": "CHT",
    "J": "ED",
    "K": "EL",
    "L": "IL",
    "M": "DL",
    "P": "DCH",
    "S": "SU",
    "T": "SD",
    "X": "ECH",
    "Z": "CBT",
    "`": "HPA",
    "a": "HPR",
    "b": "REP",
    "c": "DA",
    "d": "VPA",
    "e": "VPR",
    "f": "HVP",
    "g": "TBC",
    "h": "SM",
    "l": "RM",
    "m": "SGR",
    "n": "DSR",
    "q": "DECSCUSR",
    "r": "DECSTBM",
    "s": "SCOSC",
    "t": "XTWINOPS",
    "u": "SCORC",
}


_CSI_FORMS = {
    ("?", "", "h"): "DECSET",
    ("?", "", "l"): "DECRST",
    ("?", "", "J"): "DECSED",
    ("?", "", "K"): "DECSEL",
    ("?", "", "s"): "XTSAVE",
    ("?", "", "r"): "XTRESTORE",
    ("?", "", "S"): "XTSMGRAPHICS",
    (">", "", "q"): "XTVERSION",
    ("", " ", "q"): "DECSCUSR",
    ("", '"', "q"): "DECSCA",
    ("", "$", "p"): "DECRQM",
    ("?", "$", "p"): "DECRQM",
    ("", "!", "p"): "DECSTR",
    (">", "", "c"): "DA2",
    ("=", "", "c"): "DA3",
    ("?", "", "n"): "DECDSR",
    (">", "", "m"): "XTMODKEYS",
    ("?", "", "u"): "KITTY_KBD",
    ("<", "", "u"): "KITTY_KBD",
    (">", "", "u"): "KITTY_KBD",
    ("=", "", "u"): "KITTY_KBD",
}

_OSC_NAMES = {
    0: "icon+title",
    1: "icon",
    2: "title",
    4: "palette",
    7: "cwd",
    8: "hyperlink",
    9: "notification/progress",
    10: "fg color",
    11: "bg color",
    12: "cursor color",
    22: "pointer shape",
    52: "clipboard",
    66: "text sizing",
    99: "kitty notification",
    104: "reset palette",
    110: "reset fg color",
    111: "reset bg color",
    112: "reset cursor color",
    133: "semantic prompt",
    633: "shell integration",
    777: "notification",
    3008: "context",
    5522: "mime clipboard",
    7501: "program status",
}

_ANSI_MNEMONICS = {4: "IRM", 20: "LNM"}
_PRIVATE_MNEMONICS = {
    1: "DECCKM",
    3: "DECCOLM",
    5: "DECSCNM",
    6: "DECOM",
    7: "DECAWM",
    9: "MOUSE_X10",
    25: "DECTCEM",
    47: "ALT_SCREEN_47",
    67: "BACKARROW_IS_BS",
    69: "DECLRMM",
    80: "DECSDM",
    95: "DECNCSM",
    1000: "MOUSE_VT200",
    1002: "MOUSE_BUTTON_EVENT",
    1003: "MOUSE_ANY_EVENT",
    1004: "FOCUS_EVENT",
    1006: "MOUSE_SGR",
    1016: "MOUSE_SGR_PIXELS",
    1047: "ALT_SCREEN_1047",
    1048: "DECSC_1048",
    1049: "ALT_SCREEN",
    2026: "SYNCHRONIZED_OUTPUT",
    2048: "IN_BAND_RESIZE",
}

_C0_DESCRIPTION = {
    0: "null",
    5: "enquiry",
    7: "bell",
    8: "backspace",
    9: "horizontal tab",
    10: "line feed",
    11: "vertical tab",
    12: "form feed",
    13: "carriage return",
    14: "select G1",
    15: "select G0",
    17: "device control 1",
    19: "device control 3",
}

_ESC_NAMES = {
    "7": "DECSC",
    "8": "DECRC",
    "D": "IND",
    "E": "NEL",
    "M": "RI",
    "c": "RIS",
    "H": "HTS",
    "N": "SS2",
    "O": "SS3",
    "=": "DECKPAM",
    ">": "DECKPNM",
}
_CHARSETS = {
    "(": "G0",
    ")": "G1",
    "*": "G2",
    "+": "G3",
    "-": "G1",
    ".": "G2",
    "/": "G3",
}


def _safe(data: bytes) -> str:
    return _safe_text(data.decode("utf-8", errors="replace"))


def _safe_text(text: str) -> str:
    return "".join(
        ch
        if ch.isprintable()
        else f"\\x{ord(ch):02x}"
        if ord(ch) < 256
        else ascii(ch)[1:-1]
        for ch in text
    )


def _payload_preview(data: bytes) -> str:
    return f"{len(data)} bytes {_safe(data[:64])}" + ("…" if len(data) > 64 else "")


def _csi_label(action: parser.Csi) -> tuple[str, str]:
    params = ";".join(
        ":".join("" if value is None else str(value) for value in group)
        for group in action.params.groups
    )
    form = action.prefix, action.intermediates, action.final
    name = _CSI_FORMS.get(form)
    if name is None:
        name = _CSI.get(action.final, "CSI") if not any(form[:2]) else "CSI"
        if name == "SCOSC" and len(action.params.groups) > 1:
            name = "DECSLRM"
    description = f"{action.prefix}{params}{action.intermediates}{action.final}"
    if name in {"SM", "RM", "DECSET", "DECRST", "DECRQM", "XTSAVE", "XTRESTORE"}:
        enum_type = DecMode if action.prefix == "?" else AnsiMode
        mnemonics = _PRIVATE_MNEMONICS if action.prefix == "?" else _ANSI_MNEMONICS
        for group in action.params.groups:
            value = group[0]
            if value is not None and (mode := enum_type._value2member_map_.get(value)):
                standard = mnemonics.get(value)
                label = f"{standard}, {mode.name}" if standard else mode.name
                description += f" ({label})"
    return name, description


def _span(action: parser.Action, start: int, stop: int) -> ExplainedSpan:
    family = type(action).__name__.upper()
    name, description = family, ""
    if isinstance(action, parser.Execute):
        family = "C0"
        name = _CONTROLS.get(action.byte, family)
        description = (
            f"{_C0_DESCRIPTION.get(action.byte, 'control')} (0x{action.byte:02x})"
        )
    elif isinstance(action, parser.Dcs):
        form = action.prefix, action.intermediates, action.final
        name = {
            ("", "", "q"): "SIXEL",
            ("", "$", "q"): "DECRQSS",
            ("", "+", "q"): "XTGETTCAP",
            (">", "", "|"): "XTVERSION",
        }.get(form, family)
        if form == ("", "", "t") and action.data.startswith(b"mux;"):
            name = "TMUX"
        description = _payload_preview(action.data)
    elif isinstance(action, parser.Csi):
        name, description = _csi_label(action)
    elif isinstance(action, parser.Osc):
        label = _OSC_NAMES.get(action.code)
        name = f"OSC {action.code}" + (f" ({label})" if label else "")
        description = _safe(action.data)
    elif isinstance(action, parser.Esc):
        parts = action.intermediates
        if target := _CHARSETS.get(parts):
            name, description = "SCS", f"{target} selects {action.final!r}"
        elif parts == "%" and action.final in "@G8":
            name = "DOCS"
            description = "legacy encoding" if action.final == "@" else "UTF-8 encoding"
        else:
            name = _ESC_NAMES.get(action.final, family) if not parts else family
            description = f"{parts}{action.final}"
    elif isinstance(action, parser.Apc):
        name = "KITTY_GFX" if action.data.startswith(b"G") else family
        description = _payload_preview(action.data)
    elif isinstance(action, parser.ParseDiagnostic):
        name, description = action.kind, ascii(action.detail)
    return ExplainedSpan(start, stop, family, name, description)


def explain(data: abc.Buffer | str, /) -> tuple[ExplainedSpan, ...]:
    """Describe controls and text at their original byte offsets."""
    p = parser.Parser()
    raw = data.encode() if isinstance(data, str) else wire_bytes(data)
    result: list[ExplainedSpan] = []
    text: list[str] = []
    text_start = text_stop = 0

    def flush() -> None:
        if text:
            result.append(
                ExplainedSpan(
                    text_start, text_stop, "PRINT", "PRINT", ascii("".join(text))
                )
            )
            text.clear()

    for offset, byte in enumerate(raw):
        pending = len(p.decoder.getstate()[0])
        for action in p.scan(bytes((byte,))):
            stop = offset + 1
            if isinstance(action, parser.Print):
                start = offset - pending
                if byte < 32 or byte == 127:
                    stop = offset
                else:
                    stop -= len(p.decoder.getstate()[0])
                if text and start != text_stop:
                    flush()
                if not text:
                    text_start = start
                text.append(action.text)
                text_stop = stop
            else:
                flush()
                start = (
                    offset
                    if isinstance(action, parser.Execute)
                    or (isinstance(action, parser.Esc) and 128 <= byte <= 159)
                    else p.start
                )
                result.append(_span(action, start, stop))
    pending_at_end = len(p.decoder.getstate()[0])
    for action in p.finish():
        if isinstance(action, parser.Print):
            if not text:
                text_start = len(raw) - pending_at_end
            text_stop = len(raw)
            text.append(action.text)
        else:
            flush()
            result.append(_span(action, p.start, len(raw)))
    flush()
    return tuple(result)


def format_explain(data: abc.Buffer | str, /) -> str:
    """Format byte ranges, families and mnemonics for a terminal or diagnostic."""
    return "\n".join(
        f"{x.start}:{x.stop} {x.family} {x.mnemonic} {x.description}"
        for x in explain(data)
    )


__all__ = ["ExplainedSpan", "explain", "format_explain"]
