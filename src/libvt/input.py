"""Encode logical input under the terminal's live negotiated modes."""

from __future__ import annotations

import re
import typing as t
from dataclasses import dataclass, replace

from .errors import UnsafePasteError, UnsupportedFeature
from .frame import CellPixels, PixelPosition, Position

type KeyAction = t.Literal["press", "repeat", "release"]
type KeyModifier = t.Literal[
    "shift", "alt", "ctrl", "super", "hyper", "meta", "capslock", "numlock"
]
type MouseAction = t.Literal[
    "press", "release", "click", "move", "motion", "drag", "wheel"
]
type MouseButton = t.Literal["left", "middle", "right", "wheel_up", "wheel_down"]


@dataclass(frozen=True, slots=True)
class Key:
    """A logical key and optional text resolved by the frontend."""

    name: str
    modifiers: frozenset[KeyModifier] = frozenset()
    action: KeyAction = "press"
    text: str | None = None
    shifted: str | None = None
    base: str | None = None

    def __post_init__(self) -> None:
        """Validate actions, modifier names and alternate key code points."""
        if self.action not in ("press", "repeat", "release"):
            msg = f"unknown key action {self.action!r}"
            raise ValueError(msg)
        if self.modifiers.difference(_MODS):
            msg = "unknown key modifier"
            raise ValueError(msg)
        if any(key is not None and len(key) != 1 for key in (self.shifted, self.base)):
            msg = "alternate and base keys must be a single character"
            raise ValueError(msg)

    @classmethod
    def parse(cls, chord: str) -> Key:
        """Parse a plus-separated chord such as ctrl+left or ctrl++."""
        if chord == "+":
            return cls("+")
        pieces = chord.split("+")
        name = pieces[-1]
        mods = pieces[:-1]
        if chord.endswith("++"):
            name = "+"
            mods = pieces[:-2]
        if chord == "++" or not name or any(s.lower() not in _MOD_NAMES for s in mods):
            msg = f"unknown key modifier or missing key in {chord!r}"
            raise ValueError(msg)
        return cls(name, frozenset(_MOD_NAMES[s.lower()] for s in mods))


@dataclass(frozen=True, slots=True)
class Text:
    """Committed Unicode text from an IME or text input event."""

    text: str


@dataclass(frozen=True, slots=True)
class Paste:
    """Text to encode under the active bracket and newline policies.

    Without bracketed paste, line breaks can submit commands. They raise
    ``UnsafePasteError`` unless ``allow_unbracketed_newlines=True``. With
    ``sanitize=True`` the encoder removes forbidden characters instead.
    """

    text: str
    sanitize: bool = False
    newlines: NewlineMode = "preserve"
    allow_unbracketed_newlines: bool = False


@dataclass(frozen=True, slots=True)
class Mouse:
    """A pointer action at a zero-based cell and optional pixel position.

    A click combines both edges under one input state. Construct it with
    a left, middle or right button (0, 1 or 2). Any other value, including
    a boolean, raises ``ValueError`` even when tracking is off.

    Give the cell as (row, column) and optional pixels as (x, y). Pixel
    reports use the cell center when only cell dimensions are available.
    """

    action: MouseAction
    position: Position | tuple[int, int]
    button: int | MouseButton | None = None
    modifiers: frozenset[KeyModifier] = frozenset()
    pixels: PixelPosition | tuple[int, int] | None = None

    def __post_init__(self) -> None:
        """Reject invalid clicks before a tracker can forget a drag."""
        if self.action == "click" and (
            isinstance(self.button, bool) or _button(self) not in (0, 1, 2)
        ):
            msg = "click requires a left, middle or right button"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Focus:
    """Whether the frontend gained or lost keyboard focus."""

    focused: bool


type NewlineMode = t.Literal["preserve", "lf", "cr", "crlf"]


type InputEvent = Key | Mouse | Focus | Text | Paste


@dataclass(frozen=True, slots=True)
class InputState:
    """Frozen negotiated settings consumed by the stateless encoder."""

    keyboard_flags: int = 0
    modify_other_keys: int = 0
    application_cursor: bool = False
    application_keypad: bool = False
    mouse_tracking: int = 0
    mouse_encoding: int = 0
    focus_reporting: bool = False
    bracketed_paste: bool = False
    auto_repeat: bool = True
    backarrow_is_bs: bool = False
    alternate_scroll: bool = False


_MODS: dict[KeyModifier, int] = {
    "shift": 1,
    "alt": 2,
    "ctrl": 4,
    "super": 8,
    "hyper": 16,
    "meta": 32,
    "capslock": 64,
    "numlock": 128,
}
_MOD_NAMES: dict[str, KeyModifier] = {name: name for name in _MODS}
_SPECIAL = {
    "enter": 13,
    "return": 13,
    "tab": 9,
    "escape": 27,
    "esc": 27,
    "backspace": 127,
    "space": 32,
}
_ARROWS = {"up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F"}
_TILDE = {
    "insert": 2,
    "delete": 3,
    "pageup": 5,
    "pagedown": 6,
    **{f"f{n}": code for n, code in enumerate((15, 17, 18, 19, 20, 21, 23, 24), 5)},
}


_TILDE.update(
    (f"f{i}", code)
    for i, code in enumerate((25, 26, 28, 29, 31, 32, 33, 34, *range(42, 57)), 13)
)
_KEYPAD = {
    **{f"kp_{i}": (str(i), chr(ord("p") + i)) for i in range(10)},
    "kp_decimal": (".", "n"),
    "kp_divide": ("/", "o"),
    "kp_multiply": ("*", "j"),
    "kp_subtract": ("-", "m"),
    "kp_add": ("+", "k"),
    "kp_enter": ("\r", "M"),
    "kp_equal": ("=", "X"),
    "kp_separator": (",", "l"),
}
_FUNCTIONAL = {
    **{f"f{i}": 57363 + i for i in range(13, 36)},
    **{key: 57399 + i for i, key in enumerate(_KEYPAD)},
}
_MODIFIER_KEYS = {
    f"{name}_{side}": 57441 + offset + i
    for side, offset in (("left", 0), ("right", 6))
    for i, name in enumerate(("shift", "ctrl", "alt", "super", "hyper", "meta"))
}
_SHIFT = dict(
    zip("1234567890-=[]\\;',./" + chr(96), '!@#$%^&*()_+{}|:"<>?~', strict=True)
)
_BUTTONS = {"left": 0, "middle": 1, "right": 2, "wheel_up": 64, "wheel_down": 65}
_PASTE_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_BREAKS = re.compile(r"\r\n|\r|\n")


type _Drag = tuple[int, int, int, frozenset[str]]


def _button(event: Mouse) -> int:
    if isinstance(event.button, int):
        return event.button
    return _BUTTONS.get(event.button or "", 3)


class MouseTracker:
    """Coalesce repeated cell drags for one connection under DEC mode 1002."""

    def __init__(self) -> None:
        self._last: _Drag | None = None

    def reset(self) -> None:
        """Forget the last accepted drag on this connection."""
        self._last = None

    def _next(
        self, event: Mouse, state: InputState
    ) -> tuple[Mouse | None, _Drag | None]:
        if not state.mouse_tracking or event.action in ("release", "click"):
            return event, None
        row, col = event.position
        button = _button(event)
        drag = (max(0, row), max(0, col), button, event.modifiers)
        if event.action in ("press", "wheel"):
            return event, drag if button in (0, 1, 2) else self._last
        if (
            state.mouse_tracking == 1002
            and state.mouse_encoding != 1016
            and event.action in ("motion", "move", "drag")
            and button != 3
        ):
            return (None if drag == self._last else event), drag
        return event, None

    def filter_event(self, event: Mouse, *, state: InputState) -> Mouse | None:
        """Accept a pointer event or suppress a drag already reported in this cell."""
        available, self._last = self._next(event, state)
        return available


def is_safe_paste(text: str, *, bracketed: bool = True) -> bool:
    """Check for forbidden controls, allowing newlines in a bracketed paste."""
    return not (
        _PASTE_CONTROLS.search(text) or (not bracketed and _BREAKS.search(text))
    )


def _paste_content(text: str, sanitize: bool) -> str:
    match = _PASTE_CONTROLS.search(text)
    if match is None:
        return text
    if not sanitize:
        msg = f"paste contains terminal control U+{ord(match[0]):04X}"
        raise UnsafePasteError(msg)
    return _PASTE_CONTROLS.sub("", text)


def paste_text(event: Paste, bracket: bool, encoding: str) -> bytes:
    """Encode one paste, applying control and unbracketed newline policies."""
    text = _paste_content(event.text, event.sanitize)
    separators = {"cr": "\r", "lf": "\n", "crlf": "\r\n"}
    if event.newlines not in {"preserve", *separators}:
        msg = "unknown paste newline policy"
        raise ValueError(msg)
    if not bracket and _BREAKS.search(text):
        if not event.allow_unbracketed_newlines:
            if not event.sanitize:
                msg = "unbracketed paste contains a newline"
                raise UnsafePasteError(msg)
            text = _BREAKS.sub("", text)
        elif event.newlines != "preserve":
            text = _BREAKS.sub(separators[event.newlines], text)
    data = text.encode(encoding)
    return b"\x1b[200~" + data + b"\x1b[201~" if bracket else data


def _mouse(event: Mouse, state: InputState, pixels: CellPixels | None) -> bytes:
    y, x = event.position
    button = _button(event)
    press = event.action in ("press", "wheel")
    motion = event.action in ("move", "motion", "drag")
    release = event.action == "release"
    if not state.mouse_tracking:
        if press and state.alternate_scroll and button in (64, 65):
            prefix = b"\x1bO" if state.application_cursor else b"\x1b["
            return prefix + (b"A" if button == 64 else b"B")
        return b""
    if state.mouse_tracking == 9:
        if not press or button not in (0, 1, 2):
            return b""
        modifiers = 0
    else:
        if motion and (
            state.mouse_tracking == 1000
            or (state.mouse_tracking == 1002 and button == 3)
        ):
            return b""
        modifiers = sum(
            {"shift": 4, "alt": 8, "ctrl": 16}.get(m, 0) for m in event.modifiers
        )
    cb = button | modifiers | (32 if motion else 0)
    if state.mouse_encoding == 1016:
        if event.pixels is not None:
            x, y = event.pixels
        elif pixels:
            x = x * pixels.width + pixels.width // 2
            y = y * pixels.height + pixels.height // 2
        else:
            msg = "pixel mouse requires cell or event pixel geometry"
            raise UnsupportedFeature(msg)
        return f"\x1b[<{cb};{max(0, x)};{max(0, y)}{'m' if release else 'M'}".encode()
    x, y = max(0, x) + 1, max(0, y) + 1
    if state.mouse_encoding == 1006:
        return f"\x1b[<{cb};{x};{y}{'m' if release else 'M'}".encode()
    if release:
        cb = 3 | modifiers
    if state.mouse_encoding == 1015:
        return f"\x1b[{cb + 32};{x};{y}M".encode()
    if state.mouse_encoding == 1005:
        return (
            b"\x1b[M"
            + "".join(chr(v + 32) for v in (cb, min(2015, x), min(2015, y))).encode()
        )
    return b"\x1b[M" + bytes((cb + 32, 32 + min(223, x), 32 + min(223, y)))


def _shifted(key: str) -> str:
    return _SHIFT.get(key, key.upper() if "a" <= key <= "z" else key)


def _control(key: str) -> int | None:
    if key == " ":
        return 0
    if key == "/":
        return 31
    if key.isascii() and len(key) == 1 and "@" <= key.upper() <= "_":
        return ord(key.upper()) & 31
    return None


def _printable(ch: str) -> bool:
    code = ord(ch)
    return code >= 32 and not (127 <= code <= 159 or 0xD800 <= code <= 0xDFFF)


def _kitty(
    event: Key, name: str, modifiers: int, kind: int, state: InputState
) -> bytes | None:
    """Return an enhanced key packet or defer to ordinary text encoding."""
    flags = state.keyboard_flags
    uppercase = len(name) == 1 and "A" <= name <= "Z"
    if uppercase:
        modifiers = ((modifiers - 1) | 1) + 1
    report_all = bool(flags & 8)
    action = f":{kind}" if flags & 2 and kind != 1 else ""
    mod = str(modifiers) + action if modifiers != 1 or action else ""
    if name in _MODIFIER_KEYS and not report_all:
        return b""
    if kind == 3 and not report_all and name in ("tab", "enter", "return", "backspace"):
        return b""
    if name in _ARROWS or name in ("f1", "f2", "f3", "f4"):
        if name == "f3":
            return f"\x1b[13{';' + mod if mod else ''}~".encode()
        final = _ARROWS[name] if name in _ARROWS else "PQRS"[int(name[1:]) - 1]
        if not mod and (name.startswith("f") or state.application_cursor):
            return f"\x1bO{final}".encode()
        return f"\x1b[{'1;' + mod if mod else ''}{final}".encode()
    if name in _TILDE and name not in _FUNCTIONAL:
        return f"\x1b[{_TILDE[name]}{';' + mod if mod else ''}~".encode()
    if len(name) == 1:
        if not (
            report_all
            or action
            or (flags & 1 and event.modifiers.difference({"shift"}))
        ):
            return None
        code = ord(name.lower() if uppercase else name)
    else:
        code = _FUNCTIONAL.get(name, _MODIFIER_KEYS.get(name, _SPECIAL.get(name)))
        if code is None:
            return None
        if not (
            report_all
            or action
            or (
                flags & 1
                and (modifiers != 1 or name in ("esc", "escape") or name in _FUNCTIONAL)
            )
            or (flags & 2 and name in _FUNCTIONAL and name not in _KEYPAD)
        ):
            return None
    alternate = ""
    shifted = event.shifted if (modifiers - 1) & 1 else None
    if shifted is not None and not _printable(shifted):
        shifted = None
    if shifted is None and ((modifiers - 1) & 1) and len(name) == 1:
        shifted = _shifted(name)
    if flags & 4 and len(name) == 1:
        shifted_code = ord(shifted) if shifted and ord(shifted) != code else None
        base = event.base
        base_code = (
            ord(base) if base and _printable(base) and ord(base) != code else None
        )
        if shifted_code is not None or base_code is not None:
            alternate = ":" + (str(shifted_code) if shifted_code is not None else "")
            if base_code is not None:
                alternate += ":" + str(base_code)
    associated = ""
    if flags & 16 and kind != 3 and name not in _MODIFIER_KEYS:
        text = event.text
        if not text and not event.modifiers.difference({"shift"}):
            if len(name) == 1:
                text = shifted if (modifiers - 1) & 1 else name
            else:
                text = _KEYPAD.get(name, ("", ""))[0]
        associated = ":".join(str(ord(c)) for c in text or "" if _printable(c))
    suffix = ";" + mod if mod or associated else ""
    if associated:
        suffix += ";" + associated
    return f"\x1b[{code}{alternate}{suffix}u".encode()


def _key(event: Key, state: InputState, encoding: str) -> bytes:
    name = (
        event.name
        if len(event.name) == 1
        else event.name.lower().replace("page_", "page")
    )
    modifiers = 1 + sum(_MODS[m] for m in event.modifiers)
    flags = state.keyboard_flags
    kind = {"press": 1, "repeat": 2, "release": 3}[event.action]
    if (kind == 3 and not flags & 2) or (
        kind == 2 and not (state.auto_repeat or flags & 2)
    ):
        return b""
    if flags & 11:
        enhanced = _kitty(event, name, modifiers, kind, state)
        if enhanced is not None:
            return enhanced
    if kind == 3 or name in _MODIFIER_KEYS:
        return b""
    if name in _KEYPAD:
        numeric, final = _KEYPAD[name]
        if state.application_keypad:
            report = str(modifiers) if modifiers != 1 else ""
            return f"\x1bO{report}{final}".encode("ascii")
        return (("\x1b" if "alt" in event.modifiers else "") + numeric).encode(encoding)
    if name in _ARROWS or name in ("f1", "f2", "f3", "f4"):
        final = _ARROWS[name] if name in _ARROWS else "PQRS"[int(name[1:]) - 1]
        if modifiers != 1:
            return f"\x1b[1;{modifiers}{final}".encode()
        return (
            ("\x1bO" if name.startswith("f") or state.application_cursor else "\x1b[")
            + final
        ).encode()
    if name in _TILDE:
        suffix = f";{modifiers}" if modifiers != 1 else ""
        return f"\x1b[{_TILDE[name]}{suffix}~".encode()
    level = state.modify_other_keys if not flags else 0
    mods = event.modifiers
    prefix = b"\x1b" if "alt" in mods else b""
    if name in _SPECIAL:
        cp = _SPECIAL[name]
        if name == "backspace" and state.backarrow_is_bs:
            cp = 8
        ordinary = (
            (name == "tab" and mods == {"shift"})
            or mods == {"alt"}
            or (name == "backspace" and "ctrl" in mods)
        )
        if mods and (level == 2 or (level == 1 and not ordinary)):
            return f"\x1b[27;{modifiers};{cp}~".encode()
        if name == "tab" and "shift" in mods:
            return b"\x1b[Z"
        if name == "backspace" and "ctrl" in mods:
            cp = 127 if cp == 8 else 8
        return prefix + bytes((cp,))
    if len(name) != 1:
        msg = f"unsupported key identifier {name!r}"
        raise ValueError(msg)
    shifted = (
        event.shifted if event.shifted and _printable(event.shifted) else _shifted(name)
    )
    ctrl = _control(name) if "ctrl" in mods else None
    if mods and level:
        bits = (modifiers - 1) | int("A" <= name <= "Z")
        cp = ord(shifted if bits & 1 else name)
        if bits == 1:
            report = cp == 32 or (level == 2 and 64 <= cp <= 127)
        else:
            report = level == 2 or not (
                bits in (2, 3) or (bits in (4, 6) and ctrl is not None)
            )
        if report:
            return f"\x1b[27;{bits + 1};{cp}~".encode()
    if ctrl is not None:
        return prefix + bytes((ctrl,))
    if "shift" in mods and event.shifted:
        char = shifted
    elif event.text is not None:
        char = event.text
    else:
        char = shifted if "shift" in mods else name
    return prefix + char.encode(encoding)


def encode(
    event: InputEvent,
    state: InputState,
    encoding: str = "utf-8",
    cell_pixels: CellPixels | None = None,
) -> bytes:
    """Encode one logical event using the settings at its submission boundary."""
    if isinstance(event, Key):
        return _key(event, state, encoding)
    if isinstance(event, Mouse):
        if event.action == "click":
            return _mouse(replace(event, action="press"), state, cell_pixels) + _mouse(
                replace(event, action="release"), state, cell_pixels
            )
        return _mouse(event, state, cell_pixels)
    if isinstance(event, Paste):
        return paste_text(event, state.bracketed_paste, encoding)
    if isinstance(event, Text):
        if event.text and state.keyboard_flags & 24 == 24:
            if not all(_printable(char) for char in event.text):
                msg = "associated text cannot contain a control or surrogate"
                raise ValueError(msg)
            points = ":".join(str(ord(char)) for char in event.text)
            return f"\x1b[0;;{points}u".encode("ascii")
        return event.text.encode(encoding)
    if state.focus_reporting:
        return b"\x1b[I" if event.focused else b"\x1b[O"
    return b""


__all__ = [
    "Focus",
    "InputEvent",
    "InputState",
    "Key",
    "KeyAction",
    "KeyModifier",
    "Mouse",
    "MouseAction",
    "MouseButton",
    "MouseTracker",
    "NewlineMode",
    "Paste",
    "Text",
    "encode",
    "is_safe_paste",
    "paste_text",
]
