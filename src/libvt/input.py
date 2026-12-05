"""Mode-aware input event types, Kitty keyboard flag stacks, and paste guards."""

from __future__ import annotations

import enum
from dataclasses import dataclass

from libvt.exc import UnsafePasteError
from libvt.modes import Mode, ModeState


class KeyMod(enum.IntFlag):
    """Keyboard and mouse modifier bitmask matching Kitty ``CSI u`` bits."""

    NONE = 0
    SHIFT = 1
    ALT = 2
    CTRL = 4
    SUPER = 8
    HYPER = 16
    META = 32


class KeyAction(enum.IntEnum):
    """Key press lifecycle event type for Kitty ``CSI u``."""

    PRESS = 1
    REPEAT = 2
    RELEASE = 3


class KittyKeyboardFlags(enum.IntFlag):
    """Progressive-enhancement flags for the Kitty Keyboard Protocol (``CSI u``)."""

    NONE = 0
    DISAMBIGUATE = 1
    REPORT_EVENT_TYPES = 2
    REPORT_ALTERNATE_KEYS = 4
    REPORT_ALL_KEYS = 8
    REPORT_ASSOCIATED_TEXT = 16


class KittyKeyboardStack:
    """Bounded per-screen stack of :class:`KittyKeyboardFlags`."""

    __slots__ = ("_max_depth", "_stack")

    def __init__(self, *, max_depth: int = 8) -> None:
        self._max_depth = max_depth
        self._stack: list[int] = [0]

    @property
    def flags(self) -> KittyKeyboardFlags:
        """Return currently active :class:`KittyKeyboardFlags`."""
        return KittyKeyboardFlags(self._stack[-1] if self._stack else 0)

    def push(self, flags: int) -> None:
        """Push *flags* onto the stack (``CSI > flags u``), evicting oldest on full."""
        masked = flags & 0x1F
        if len(self._stack) >= self._max_depth:
            self._stack.pop(0)
        self._stack.append(masked)

    def pop(self, count: int = 1) -> None:
        """Pop *count* entries (``CSI < count u``), keeping ``0`` when emptied."""
        n = max(1, count)
        if n >= len(self._stack):
            self._stack = [0]
        else:
            del self._stack[-n:]

    def set_flags(self, flags: int, mode: int = 1) -> None:
        """Update top-of-stack flags via ``CSI = flags ; mode u``."""
        masked = flags & 0x1F
        cur = self._stack[-1] if self._stack else 0
        if mode == 1:
            self._stack[-1] = masked
        elif mode == 2:
            self._stack[-1] = cur | masked
        elif mode == 3:
            self._stack[-1] = cur & ~masked

    def reset(self) -> None:
        """Reset keyboard flags to legacy mode ``0``."""
        self._stack = [0]


_MOD_NAMES: dict[str, KeyMod] = {
    "shift": KeyMod.SHIFT,
    "alt": KeyMod.ALT,
    "opt": KeyMod.ALT,
    "option": KeyMod.ALT,
    "ctrl": KeyMod.CTRL,
    "control": KeyMod.CTRL,
    "super": KeyMod.SUPER,
    "cmd": KeyMod.SUPER,
    "win": KeyMod.SUPER,
    "hyper": KeyMod.HYPER,
    "meta": KeyMod.META,
}


_US_ASCII_SHIFT: dict[str, str] = {
    "`": "~",
    "1": "!",
    "2": "@",
    "3": "#",
    "4": "$",
    "5": "%",
    "6": "^",
    "7": "&",
    "8": "*",
    "9": "(",
    "0": ")",
    "-": "_",
    "=": "+",
    "[": "{",
    "]": "}",
    "\\": "|",
    ";": ":",
    "'": '"',
    ",": "<",
    ".": ">",
    "/": "?",
    **{chr(c): chr(c - 32) for c in range(ord("a"), ord("z") + 1)},
}


@dataclass(frozen=True, slots=True)
class KeyEvent:
    """Structured keyboard event for outbound PTY encoding.

    Attributes
    ----------
    key : str
        Single Unicode character (e.g. ``"a"``, ``"A"``) or canonical key name
        (``"enter"``, ``"tab"``, ``"escape"``, ``"backspace"``, ``"up"``,
        ``"down"``, ``"right"``, ``"left"``, ``"home"``, ``"end"``,
        ``"page_up"``, ``"page_down"``, ``"insert"``, ``"delete"``,
        ``"f1"`` through ``"f35"``, modifier-only keys (``"shift_left"``,
        ``"ctrl_left"``, ``"alt_left"``, ``"super_left"``, ``"hyper_left"``,
        ``"meta_left"``, ``"shift_right"``, ``"ctrl_right"``, ``"alt_right"``,
        ``"super_right"``, ``"hyper_right"``, ``"meta_right"``), and keypad
        ``"kp_0"`` through ``"kp_9"``, ``"kp_decimal"``, ``"kp_divide"``,
        ``"kp_multiply"``, ``"kp_subtract"``, ``"kp_add"``, ``"kp_enter"``,
        ``"kp_equal"``, ``"kp_separator"``).
    modifiers : KeyMod
        Active modifier bitmask.
    action : KeyAction
        Key action (``PRESS``, ``REPEAT``, or ``RELEASE``).
    text : str
        Optional associated text for Kitty flag ``REPORT_ASSOCIATED_TEXT``.
    shifted_key : str
        Optional single-character shifted alternate key for Kitty flag
        ``REPORT_ALTERNATE_KEYS`` (``4``).
    base_key : str
        Optional single-character PC-101 base-layout key for Kitty flag
        ``REPORT_ALTERNATE_KEYS`` (``4``).

    Raises
    ------
    ValueError
        If ``shifted_key`` or ``base_key`` exceeds one character.

    References
    ----------
    - `Kitty Keyboard Protocol — Alternate Keys
      <https://sw.kovidgoyal.net/kitty/keyboard-protocol/#alternate-keys>`__
    - `ghostty-org/ghostty src/input/key_encode.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/input/key_encode.zig#L1036-L1093>`__

    Examples
    --------
    >>> from libvt.input import KeyEvent
    >>> KeyEvent("a", shifted_key="A").shifted_key
    'A'
    """

    key: str
    modifiers: KeyMod = KeyMod.NONE
    action: KeyAction = KeyAction.PRESS
    text: str = ""
    shifted_key: str = ""
    base_key: str = ""

    def __post_init__(self) -> None:
        """Validate optional alternate-key fields."""
        if len(self.shifted_key) > 1:
            msg = (
                "shifted_key must be '' or a single character, "
                f"got {self.shifted_key!r}"
            )
            raise ValueError(msg)
        if len(self.base_key) > 1:
            msg = f"base_key must be '' or a single character, got {self.base_key!r}"
            raise ValueError(msg)

    @classmethod
    def parse(cls, chord: str, *, action: KeyAction = KeyAction.PRESS) -> KeyEvent:
        """Parse a human-readable chord such as ``"ctrl+shift+p"`` or ``"up"``.

        Parameters
        ----------
        chord : str
            ``+``-separated modifier and key specification (e.g. ``"ctrl+c"``,
            ``"ctrl+shift+1"``, ``"up"``). Use ``"+"`` for the plus key and
            ``"ctrl++"`` for a modified plus.
        action : KeyAction, default KeyAction.PRESS
            Key press, repeat, or release action.

        Returns
        -------
        KeyEvent
            Parsed key event with US-ASCII ``shifted_key`` populated when
            ``shift`` is present on a single-character key.

        Raises
        ------
        ValueError
            If *chord* contains an unrecognized modifier token.

        References
        ----------
        - `Kitty Keyboard Protocol — Progressive Enhancement
          <https://sw.kovidgoyal.net/kitty/keyboard-protocol/#progressive-enhancement>`__

        Examples
        --------
        >>> from libvt.input import KeyEvent
        >>> ev = KeyEvent.parse("ctrl+shift+1")
        >>> (ev.key, ev.shifted_key)
        ('1', '!')
        >>> KeyEvent.parse("alt+ctrl++").key
        '+'
        """
        if chord == "+":
            return cls(key="+", action=action)
        parts = (
            [*chord[:-2].split("+"), "+"] if chord.endswith("++") else chord.split("+")
        )
        mods = KeyMod.NONE
        for raw_mod in parts[:-1]:
            m = _MOD_NAMES.get(raw_mod.strip().lower())
            if m is None:
                msg = f"unknown key modifier {raw_mod!r} in chord {chord!r}"
                raise ValueError(msg)
            mods |= m
        raw_key = parts[-1]
        key = raw_key if len(raw_key) == 1 else raw_key.strip().lower()
        shifted = (
            _US_ASCII_SHIFT.get(key, "")
            if (mods & KeyMod.SHIFT) and len(key) == 1
            else ""
        )
        return cls(key=key, modifiers=mods, action=action, shifted_key=shifted)


class MouseButton(enum.IntEnum):
    """Mouse buttons and scroll wheel directions."""

    LEFT = 0
    MIDDLE = 1
    RIGHT = 2
    NONE = 3
    WHEEL_UP = 64
    WHEEL_DOWN = 65


class MouseAction(enum.StrEnum):
    """Mouse pointer action."""

    PRESS = "press"
    RELEASE = "release"
    MOVE = "move"


@dataclass(frozen=True, slots=True)
class MouseEvent:
    """Zero-based ``(row, col)`` mouse event for outbound SGR / X10 encoding.

    Attributes
    ----------
    button : MouseButton
        Mouse button or scroll wheel.
    action : MouseAction
        Pointer action (``press``, ``release``, or ``move``).
    row : int
        Zero-based terminal row.
    col : int
        Zero-based terminal column.
    modifiers : KeyMod
        Active keyboard modifiers during the mouse event.
    pixel_x : int | None
        Explicit horizontal pixel coordinate for ``?1016`` SGR-Pixel mode
        (clamped to ``>= 0``); ``None`` derives cell-center pixels from
        ``col`` and ``cell_width_px``.
    pixel_y : int | None
        Explicit vertical pixel coordinate for ``?1016`` SGR-Pixel mode
        (clamped to ``>= 0``); ``None`` derives cell-center pixels from
        ``row`` and ``cell_height_px``.
    """

    button: MouseButton
    action: MouseAction
    row: int
    col: int
    modifiers: KeyMod = KeyMod.NONE
    pixel_x: int | None = None
    pixel_y: int | None = None


@dataclass(frozen=True, slots=True)
class FocusEvent:
    """Terminal window focus-in / focus-out event (``?1004``).

    Attributes
    ----------
    focused : bool
        ``True`` on focus gain (``ESC [ I``); ``False`` on focus loss (``ESC [ O``).
    """

    focused: bool


@dataclass(frozen=True, slots=True)
class PasteEvent:
    r"""Clipboard paste payload encoded with ``?2004`` bracketing and safety checks.

    Attributes
    ----------
    text : str
        Text to paste into the terminal.
    sanitize : bool
        When ``False`` (default), raise :exc:`~libvt.exc.UnsafePasteError` on
        disallowed control characters. When ``True``, remove disallowed
        characters.
    allow_unbracketed_newlines : bool
        Permit ``\r`` and ``\n`` when ``?2004`` bracketed paste is disabled.
    """

    text: str
    sanitize: bool = False
    allow_unbracketed_newlines: bool = False


#: Outbound input event union accepted by :func:`encode_input` and
#: :meth:`~libvt.terminal.Terminal.encode`.
type InputEvent = KeyEvent | MouseEvent | FocusEvent | PasteEvent

_ARROW_CSI: dict[str, str] = {
    "up": "A",
    "down": "B",
    "right": "C",
    "left": "D",
    "home": "H",
    "end": "F",
}

_TILDE_CSI: dict[str, int] = {
    "insert": 2,
    "delete": 3,
    "page_up": 5,
    "page_down": 6,
    "f5": 15,
    "f6": 17,
    "f7": 18,
    "f8": 19,
    "f9": 20,
    "f10": 21,
    "f11": 23,
    "f12": 24,
}

# (legacy_tilde_num, kitty_functional_cp)
_EXT_FKEYS: dict[str, tuple[int, int]] = {
    "f13": (25, 57376),
    "f14": (26, 57377),
    "f15": (28, 57378),
    "f16": (29, 57379),
    "f17": (31, 57380),
    "f18": (32, 57381),
    "f19": (33, 57382),
    "f20": (34, 57383),
    **{f"f{n}": (42 + (n - 21), 57376 + (n - 13)) for n in range(21, 36)},
}

_MODIFIER_KEY_CP: dict[str, int] = {
    "shift_left": 57441,
    "ctrl_left": 57442,
    "alt_left": 57443,
    "super_left": 57444,
    "hyper_left": 57445,
    "meta_left": 57446,
    "shift_right": 57447,
    "ctrl_right": 57448,
    "alt_right": 57449,
    "super_right": 57450,
    "hyper_right": 57451,
    "meta_right": 57452,
}

_SS3_FKEYS: dict[str, str] = {
    "f1": "P",
    "f2": "Q",
    "f3": "R",
    "f4": "S",
}

_KITTY_SPECIAL_CP: dict[str, int] = {
    "escape": 27,
    "esc": 27,
    "enter": 13,
    "return": 13,
    "tab": 9,
    "backspace": 127,
}

# (numeric_text, ss3_final, kitty_functional_cp)
_KEYPAD_MAP: dict[str, tuple[str, str, int]] = {
    "kp_0": ("0", "p", 57399),
    "kp_1": ("1", "q", 57400),
    "kp_2": ("2", "r", 57401),
    "kp_3": ("3", "s", 57402),
    "kp_4": ("4", "t", 57403),
    "kp_5": ("5", "u", 57404),
    "kp_6": ("6", "v", 57405),
    "kp_7": ("7", "w", 57406),
    "kp_8": ("8", "x", 57407),
    "kp_9": ("9", "y", 57408),
    "kp_decimal": (".", "n", 57409),
    "kp_divide": ("/", "o", 57410),
    "kp_multiply": ("*", "j", 57411),
    "kp_subtract": ("-", "m", 57412),
    "kp_add": ("+", "k", 57413),
    "kp_enter": ("\r", "M", 57414),
    "kp_equal": ("=", "X", 57415),
    "kp_separator": (",", "l", 57416),
}


class MouseTracker:
    """Session-scoped mouse drag cell filter for DEC mode ``?1002``.

    Tracks the most recently reported button-drag ``(row, col)`` cell on an
    interactive session so repeated ``MOVE`` events within the same character
    cell are suppressed while keeping :meth:`~libvt.terminal.Terminal.encode`
    stateless.

    References
    ----------
    - `xterm Control Sequences — Button-Event Tracking (?1002)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
    - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L385-L393>`__
    - `tmux/tmux input.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L1956-L1970>`__

    Examples
    --------
    >>> from libvt.input import MouseAction, MouseButton, MouseEvent, MouseTracker
    >>> from libvt.modes import Mode, ModeState
    >>> modes = ModeState()
    >>> modes.set_mode(Mode.MOUSE_BUTTON_EVENT, enabled=True)
    >>> tracker = MouseTracker()
    >>> tracker.filter_event(
    ...     MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 1, 2),
    ...     modes=modes,
    ... ) is not None
    True
    >>> tracker.filter_event(
    ...     MouseEvent(MouseButton.LEFT, MouseAction.MOVE, 1, 2),
    ...     modes=modes,
    ... ) is None
    True
    """

    __slots__ = ("_last_motion_state",)

    def __init__(self) -> None:
        """Initialize an empty drag-motion tracker with no prior cell recorded.

        Examples
        --------
        >>> from libvt.input import MouseTracker
        >>> MouseTracker() is not None
        True
        """
        self._last_motion_state: tuple[tuple[int, int], MouseButton, KeyMod] | None = (
            None
        )

    def reset(self) -> None:
        """Clear remembered drag-motion cell coordinates.

        Examples
        --------
        >>> from libvt.input import MouseAction, MouseButton, MouseEvent, MouseTracker
        >>> from libvt.modes import Mode, ModeState
        >>> modes = ModeState()
        >>> modes.set_mode(Mode.MOUSE_BUTTON_EVENT, enabled=True)
        >>> tracker = MouseTracker()
        >>> _ = tracker.filter_event(
        ...     MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 3, 4),
        ...     modes=modes,
        ... )
        >>> tracker.reset()
        >>> tracker.filter_event(
        ...     MouseEvent(MouseButton.LEFT, MouseAction.MOVE, 3, 4),
        ...     modes=modes,
        ... ) is not None
        True
        """
        self._last_motion_state = None

    def filter_event(
        self,
        event: MouseEvent,
        *,
        modes: ModeState,
    ) -> MouseEvent | None:
        """Return *event* to encode, or ``None`` when ``?1002`` deduplicates it.

        Under ``?1002`` (:attr:`~libvt.modes.Mode.MOUSE_BUTTON_EVENT`) without
        ``?1003`` (:attr:`~libvt.modes.Mode.MOUSE_ANY_EVENT`) or ``?1016``
        pixel motion, repeated ``MOVE`` events inside the last reported
        ``((row, col), button, modifiers)`` tuple are suppressed; ``PRESS`` and
        ``RELEASE`` always pass through.

        Parameters
        ----------
        event : MouseEvent
            Candidate mouse pointer event with zero-based ``(row, col)``.
        modes : ModeState
            Active terminal mode flags consulted for ``?1002`` / ``?1003`` /
            ``?1016``.

        Returns
        -------
        MouseEvent | None
            *event* when outbound reporting should proceed, or ``None`` when
            suppressed as a duplicate same-cell drag motion.

        References
        ----------
        - `xterm Control Sequences — Button-Event Tracking (?1002)
          <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
        - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
          <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L385-L393>`__

        Examples
        --------
        >>> from libvt.input import MouseAction, MouseButton, MouseEvent, MouseTracker
        >>> from libvt.modes import Mode, ModeState
        >>> modes = ModeState()
        >>> modes.set_mode(Mode.MOUSE_BUTTON_EVENT, enabled=True)
        >>> tracker = MouseTracker()
        >>> _ = tracker.filter_event(
        ...     MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 0, 0),
        ...     modes=modes,
        ... )
        >>> tracker.filter_event(
        ...     MouseEvent(MouseButton.LEFT, MouseAction.MOVE, 0, 0),
        ...     modes=modes,
        ... ) is None
        True
        >>> tracker.filter_event(
        ...     MouseEvent(MouseButton.LEFT, MouseAction.MOVE, 0, 1),
        ...     modes=modes,
        ... ).col
        1
        """
        if not any(
            modes.is_set(m)
            for m in (
                Mode.MOUSE_X10,
                Mode.MOUSE_VT200,
                Mode.MOUSE_BUTTON_EVENT,
                Mode.MOUSE_ANY_EVENT,
            )
        ):
            self._last_motion_state = None
            return event
        if event.action == MouseAction.RELEASE:
            self._last_motion_state = None
            return event
        cell = (max(0, event.row), max(0, event.col))
        if event.action == MouseAction.PRESS:
            if event.button not in (
                MouseButton.NONE,
                MouseButton.WHEEL_UP,
                MouseButton.WHEEL_DOWN,
            ):
                self._last_motion_state = (cell, event.button, event.modifiers)
            return event
        if (
            modes.is_set(Mode.MOUSE_BUTTON_EVENT)
            and not modes.is_set(Mode.MOUSE_ANY_EVENT)
            and not modes.is_set(Mode.MOUSE_SGR_PIXELS)
            and event.button != MouseButton.NONE
        ):
            state = (cell, event.button, event.modifiers)
            if self._last_motion_state == state:
                return None
            self._last_motion_state = state
        else:
            self._last_motion_state = None
        return event


def _is_disallowed_paste_cp(cp: int, *, allow_newlines: bool) -> bool:
    if cp == 0x1B or cp == 0x7F or 0x80 <= cp <= 0x9F or cp == 0:
        return True
    if cp < 0x20:
        if cp == 0x09:
            return False
        return not (allow_newlines and cp in (0x0A, 0x0D))
    return False


def is_safe_paste(text: str, *, bracketed: bool = True) -> bool:
    """Return ``True`` when *text* contains no escape or injection control bytes."""
    return not any(
        _is_disallowed_paste_cp(ord(ch), allow_newlines=bracketed) for ch in text
    )


def encode_paste(
    text: str,
    *,
    bracketed: bool,
    sanitize: bool = False,
    allow_unbracketed_newlines: bool = False,
) -> bytes:
    r"""Encode *text* for terminal paste, wrapping with ``?2004`` when *bracketed*.

    By default, rejects ``ESC``, ``NUL``, ``DEL``, 8-bit ``C1`` controls, and
    ``C0`` controls other than ``\t`` (and ``\n`` / ``\r`` when *bracketed* or
    *allow_unbracketed_newlines* is ``True``) with
    :exc:`~libvt.exc.UnsafePasteError`. Pass ``sanitize=True`` to remove
    disallowed characters instead.
    """
    allow_newlines = bracketed or allow_unbracketed_newlines
    if sanitize:
        payload = "".join(
            ch
            for ch in text
            if not _is_disallowed_paste_cp(ord(ch), allow_newlines=allow_newlines)
        ).encode("utf-8")
    else:
        for ch in text:
            cp = ord(ch)
            if not _is_disallowed_paste_cp(cp, allow_newlines=allow_newlines):
                continue
            if cp == 0x1B or cp == 0x7F or 0x80 <= cp <= 0x9F or cp == 0:
                msg = f"paste contains unsafe control/escape codepoint U+{cp:04X}"
                raise UnsafePasteError(msg)
            msg = (
                f"paste contains newline/control U+{cp:04X} while bracketed "
                f"paste (?2004) is {'enabled' if bracketed else 'disabled'}"
            )
            raise UnsafePasteError(msg)
        payload = text.encode("utf-8")

    if bracketed:
        return b"\x1b[200~" + payload + b"\x1b[201~"
    return payload


def _encode_line_payload(
    text: str,
    *,
    bracketed: bool,
    sanitize: bool = False,
) -> bytes:
    """Encode single-line text without embedded line breaks for ``send_line()``."""
    if sanitize:
        payload = "".join(
            ch
            for ch in text
            if not _is_disallowed_paste_cp(ord(ch), allow_newlines=False)
        ).encode("utf-8")
    else:
        for ch in text:
            cp = ord(ch)
            if not _is_disallowed_paste_cp(cp, allow_newlines=False):
                continue
            if cp in (0x0A, 0x0D):
                msg = (
                    f"line contains embedded line break U+{cp:04X}; "
                    "strip line breaks or pass sanitize=True"
                )
                raise UnsafePasteError(msg)
            if cp == 0x1B or cp == 0x7F or 0x80 <= cp <= 0x9F or cp == 0:
                msg = f"line contains unsafe control/escape codepoint U+{cp:04X}"
                raise UnsafePasteError(msg)
            msg = f"line contains disallowed control codepoint U+{cp:04X}"
            raise UnsafePasteError(msg)
        payload = text.encode("utf-8")

    if not payload:
        return b""
    if bracketed:
        return b"\x1b[200~" + payload + b"\x1b[201~"
    return payload


def _is_ascii_alpha(k: str) -> bool:
    return "a" <= k <= "z" or "A" <= k <= "Z"


def _has_legacy_c0_mapping(k: str) -> bool:
    return _is_ascii_alpha(k) or k in (" ", "@", "[", "\\", "]", "^", "_", "/")


def _is_printable_cp(cp: int) -> bool:
    """Return ``True`` when *cp* is a printable scalar (no ``C0``/``C1``/surrogates).

    Examples
    --------
    >>> from libvt.input import _is_printable_cp
    >>> (_is_printable_cp(97), _is_printable_cp(127), _is_printable_cp(0xD800))
    (True, False, False)
    """
    return cp >= 0x20 and not (0x7F <= cp <= 0x9F) and not (0xD800 <= cp <= 0xDFFF)


def _format_kitty_csi(
    key_cp: int,
    *,
    shifted_cp: int | None = None,
    base_layout_cp: int | None = None,
    mod_param: int = 1,
    ev_suffix: str = "",
    assoc_text: str = "",
    final: str = "u",
) -> bytes:
    r"""Serialize a Kitty progressive-enhancement ``CSI ... u`` / ``~`` sequence.

    References
    ----------
    - `Kitty Keyboard Protocol Specification
      <https://sw.kovidgoyal.net/kitty/keyboard-protocol/>`__
    - `ghostty-org/ghostty src/input/key_encode.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/input/key_encode.zig#L1036-L1093>`__

    Examples
    --------
    >>> from libvt.input import _format_kitty_csi
    >>> _format_kitty_csi(106, shifted_cp=74, mod_param=2, assoc_text="J")
    b'\x1b[106:74;2;74u'
    """
    parts: list[str] = [f"\x1b[{key_cp}"]
    if shifted_cp is not None:
        parts.append(f":{shifted_cp}")
    if base_layout_cp is not None:
        parts.append(
            f"::{base_layout_cp}" if shifted_cp is None else f":{base_layout_cp}"
        )
    emit_prior = False
    if ev_suffix:
        parts.append(f";{mod_param}{ev_suffix}")
        emit_prior = True
    elif mod_param > 1:
        parts.append(f";{mod_param}")
        emit_prior = True
    if assoc_text:
        cps = [str(ord(ch)) for ch in assoc_text if _is_printable_cp(ord(ch))]
        if cps:
            parts.append(";" if emit_prior else ";;")
            parts.append(":".join(cps))
    parts.append(final)
    return "".join(parts).encode("ascii")


def _encode_key(
    event: KeyEvent,
    *,
    modes: ModeState,
    kitty_flags: KittyKeyboardFlags,
    modify_other_keys: int = 0,
) -> bytes:
    r"""Encode a keyboard *event* respecting DEC modes, ``XTMODKEYS``, and ``CSI u``.

    Honors ``?8`` (``DECARM`` auto-repeat suppression outside Kitty
    ``REPORT_EVENT_TYPES``), ``?66`` (``DECNKM`` application keypad ``SS3``
    encoding), and ``?67`` (``DECBKM`` backarrow ``0x08`` vs ``0x7F``).

    References
    ----------
    - `DEC VT330/VT340 Programmer Reference Manual — DECBKM (?67)
      <https://vt100.net/dec/ek-vt3xx-tp-002.pdf>`__
    - `Kitty Keyboard Protocol Specification
      <https://sw.kovidgoyal.net/kitty/keyboard-protocol/>`__
    - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L371-L383>`__

    Examples
    --------
    >>> from libvt.input import KeyAction, KeyEvent, KittyKeyboardFlags, _encode_key
    >>> from libvt.modes import Mode, ModeState
    >>> modes = ModeState()
    >>> modes.set_mode(Mode.AUTO_REPEAT, enabled=False)
    >>> _encode_key(
    ...     KeyEvent("a", action=KeyAction.REPEAT),
    ...     modes=modes,
    ...     kitty_flags=KittyKeyboardFlags.NONE,
    ... )
    b''
    >>> modes.set_mode(Mode.APPLICATION_KEYPAD, enabled=True)
    >>> _encode_key(
    ...     KeyEvent("kp_enter"),
    ...     modes=modes,
    ...     kitty_flags=KittyKeyboardFlags.NONE,
    ... )
    b'\x1bOM'
    """
    report_events = bool(kitty_flags & KittyKeyboardFlags.REPORT_EVENT_TYPES)
    report_all = bool(kitty_flags & KittyKeyboardFlags.REPORT_ALL_KEYS)
    disambig = report_all or bool(kitty_flags & KittyKeyboardFlags.DISAMBIGUATE)
    if event.action == KeyAction.RELEASE and not report_events:
        return b""
    if (
        event.action == KeyAction.REPEAT
        and not report_events
        and not modes.is_set(Mode.AUTO_REPEAT)
    ):
        return b""

    mod_param = int(event.modifiers) + 1
    ev_suffix = (
        f":{int(event.action)}"
        if report_events and event.action != KeyAction.PRESS
        else ""
    )

    k = event.key
    k_low = k if len(k) == 1 else k.lower()

    # Functional arrows / Home / End
    if k_low in _ARROW_CSI:
        final = _ARROW_CSI[k_low]
        if mod_param == 1 and not ev_suffix:
            if modes.is_set(Mode.DECCKM):
                return f"\x1bO{final}".encode("ascii")
            return f"\x1b[{final}".encode("ascii")
        return f"\x1b[1;{mod_param}{ev_suffix}{final}".encode("ascii")

    # Kitty F3 uses a tilde so its reports cannot be mistaken for CPR.
    if k_low == "f3" and (disambig or report_events):
        return _format_kitty_csi(
            13, mod_param=mod_param, ev_suffix=ev_suffix, final="~"
        )

    # SS3 F1-F4
    if k_low in _SS3_FKEYS:
        final = _SS3_FKEYS[k_low]
        if mod_param == 1 and not ev_suffix:
            return f"\x1bO{final}".encode("ascii")
        return f"\x1b[1;{mod_param}{ev_suffix}{final}".encode("ascii")

    # Tilde functional keys
    report_alt = bool(kitty_flags & KittyKeyboardFlags.REPORT_ALTERNATE_KEYS)
    report_assoc = bool(kitty_flags & KittyKeyboardFlags.REPORT_ASSOCIATED_TEXT)
    if k_low in _TILDE_CSI:
        num = _TILDE_CSI[k_low]
        assoc = (
            event.text if (report_assoc and event.action != KeyAction.RELEASE) else ""
        )
        return _format_kitty_csi(
            num,
            mod_param=mod_param,
            ev_suffix=ev_suffix,
            assoc_text=assoc,
            final="~",
        )

    # Extended function keys (F13-F35): Kitty CSI u when enhanced, xterm CSI ~ legacy.
    if k_low in _EXT_FKEYS:
        legacy_num, kitty_cp = _EXT_FKEYS[k_low]
        if disambig or report_events:
            assoc = (
                event.text
                if (report_assoc and event.action != KeyAction.RELEASE)
                else ""
            )
            return _format_kitty_csi(
                kitty_cp,
                mod_param=mod_param,
                ev_suffix=ev_suffix,
                assoc_text=assoc,
            )
        return _format_kitty_csi(legacy_num, mod_param=mod_param, final="~")

    # Modifier-only keys emit CSI u only under Kitty REPORT_ALL_KEYS.
    if k_low in _MODIFIER_KEY_CP:
        if not report_all:
            return b""
        return _format_kitty_csi(
            _MODIFIER_KEY_CP[k_low],
            mod_param=mod_param,
            ev_suffix=ev_suffix,
        )

    use_xtmod = kitty_flags == KittyKeyboardFlags.NONE and modify_other_keys in (1, 2)

    # Keypad keys (DECNKM ?66 / ESC = / ESC >)
    if k_low in _KEYPAD_MAP:
        num_txt, ss3_fin, kp_cp = _KEYPAD_MAP[k_low]
        if report_all or disambig or bool(ev_suffix):
            assoc = ""
            if report_assoc and event.action != KeyAction.RELEASE:
                if event.text:
                    assoc = event.text
                elif (
                    event.modifiers & ~KeyMod.SHIFT
                ) == KeyMod.NONE and num_txt != "\r":
                    assoc = num_txt
            return _format_kitty_csi(
                kp_cp,
                mod_param=mod_param,
                ev_suffix=ev_suffix,
                assoc_text=assoc,
            )
        if modes.is_set(Mode.APPLICATION_KEYPAD):
            if mod_param == 1:
                return f"\x1bO{ss3_fin}".encode("ascii")
            return f"\x1bO{mod_param}{ss3_fin}".encode("ascii")
        raw_kp = num_txt.encode("ascii")
        return (b"\x1b" + raw_kp) if (event.modifiers & KeyMod.ALT) else raw_kp

    # Named C0 keys (escape, enter, tab, backspace)
    if k_low in _KITTY_SPECIAL_CP:
        cp = _KITTY_SPECIAL_CP[k_low]
        if (
            event.action == KeyAction.RELEASE
            and not report_all
            and k_low in ("enter", "tab", "backspace")
        ):
            return b""
        if (
            report_all
            or bool(ev_suffix)
            or (
                disambig
                and (k_low in ("escape", "esc") or event.modifiers != KeyMod.NONE)
            )
        ):
            assoc = (
                event.text
                if (report_assoc and event.action != KeyAction.RELEASE)
                else ""
            )
            return _format_kitty_csi(
                cp,
                mod_param=mod_param,
                ev_suffix=ev_suffix,
                assoc_text=assoc,
            )
        decbkm = modes.is_set(Mode.BACKARROW_IS_BS)
        legacy_cp = (0x08 if decbkm else 0x7F) if k_low == "backspace" else cp
        if (
            use_xtmod
            and event.modifiers != KeyMod.NONE
            and (
                modify_other_keys == 2
                or not (
                    (k_low == "tab" and event.modifiers == KeyMod.SHIFT)
                    or event.modifiers == KeyMod.ALT
                    or (k_low == "backspace" and bool(event.modifiers & KeyMod.CTRL))
                )
            )
        ):
            return f"\x1b[27;{mod_param};{legacy_cp}~".encode("ascii")
        if k_low == "tab" and (event.modifiers & KeyMod.SHIFT):
            return b"\x1b[Z"
        if k_low == "backspace" and (event.modifiers & KeyMod.CTRL):
            legacy_cp = 0x7F if decbkm else 0x08
        raw = bytes([legacy_cp])
        return (b"\x1b" + raw) if (event.modifiers & KeyMod.ALT) else raw

    if len(k) != 1:
        msg = f"unsupported key identifier {k!r}"
        raise ValueError(msg)

    cp = ord(k)
    if (
        report_all
        or bool(ev_suffix)
        or (disambig and (event.modifiers & ~KeyMod.SHIFT) != KeyMod.NONE)
    ):
        is_upper_ascii = "A" <= k <= "Z"
        base_cp = ord(k.lower()) if is_upper_ascii else cp
        mods = event.modifiers | (KeyMod.SHIFT if is_upper_ascii else KeyMod.NONE)
        mp = int(mods) + 1
        shifted_cp: int | None = None
        base_layout_cp: int | None = None
        if report_alt and _is_printable_cp(base_cp):
            if event.shifted_key and _is_printable_cp(ord(event.shifted_key)):
                cand_s = ord(event.shifted_key)
                if cand_s != base_cp and (mods & KeyMod.SHIFT):
                    shifted_cp = cand_s
            elif not event.shifted_key and (mods & KeyMod.SHIFT):
                sh_ch = k if is_upper_ascii else _US_ASCII_SHIFT.get(k, "")
                if sh_ch and ord(sh_ch) != base_cp:
                    shifted_cp = ord(sh_ch)
            if event.base_key and _is_printable_cp(ord(event.base_key)):
                cand_b = ord(event.base_key)
                if cand_b != base_cp and cand_b != shifted_cp:
                    base_layout_cp = cand_b
        assoc = ""
        if report_assoc and event.action != KeyAction.RELEASE:
            if event.text:
                assoc = event.text
            elif (mods & ~KeyMod.SHIFT) == KeyMod.NONE and _is_printable_cp(base_cp):
                assoc = (
                    event.shifted_key
                    or (k if is_upper_ascii else _US_ASCII_SHIFT.get(k, k))
                    if (mods & KeyMod.SHIFT)
                    else chr(base_cp)
                )
        return _format_kitty_csi(
            base_cp,
            shifted_cp=shifted_cp,
            base_layout_cp=base_layout_cp,
            mod_param=mp,
            ev_suffix=ev_suffix,
            assoc_text=assoc,
        )

    shifted_plain = (
        event.shifted_key
        if (event.shifted_key and _is_printable_cp(ord(event.shifted_key)))
        else (k.upper() if "a" <= k <= "z" else _US_ASCII_SHIFT.get(k, k))
    )
    if use_xtmod and event.modifiers != KeyMod.NONE:
        mods = event.modifiers | (KeyMod.SHIFT if "A" <= k <= "Z" else KeyMod.NONE)
        cp_out = ord(shifted_plain) if (mods & KeyMod.SHIFT) else cp
        if mods == KeyMod.SHIFT:
            if cp_out == 0x20:
                return b"\x1b[27;2;32~"
            if modify_other_keys == 2 and 0x40 <= cp_out <= 0x7F:
                return f"\x1b[27;2;{cp_out}~".encode("ascii")
        else:
            if modify_other_keys == 2:
                return f"\x1b[27;{int(mods) + 1};{cp_out}~".encode("ascii")
            legacy_ctrl = mods in (KeyMod.CTRL, KeyMod.CTRL | KeyMod.ALT) and (
                _has_legacy_c0_mapping(k)
            )
            legacy_alt = (mods & ~(KeyMod.ALT | KeyMod.SHIFT)) == KeyMod.NONE and bool(
                mods & KeyMod.ALT
            )
            if not (legacy_ctrl or legacy_alt):
                return f"\x1b[27;{int(mods) + 1};{cp_out}~".encode("ascii")

    # Legacy xterm key encoding
    out_char = shifted_plain if (event.modifiers & KeyMod.SHIFT) else k
    if event.modifiers & KeyMod.CTRL:
        if _is_ascii_alpha(k):
            raw = bytes([(ord(k) | 0x20) - 0x60])
        elif k in (" ", "@"):
            raw = b"\x00"
        elif k == "[":
            raw = b"\x1b"
        elif k == "\\":
            raw = b"\x1c"
        elif k == "]":
            raw = b"\x1d"
        elif k == "^":
            raw = b"\x1e"
        elif k in ("_", "/"):
            raw = b"\x1f"
        else:
            raw = out_char.encode("utf-8")
    else:
        raw = out_char.encode("utf-8")

    if event.modifiers & KeyMod.ALT:
        return b"\x1b" + raw
    return raw


def _encode_mouse(
    event: MouseEvent,
    *,
    modes: ModeState,
    active_is_alt: bool | None = None,
    cell_width_px: int = 8,
    cell_height_px: int = 16,
) -> bytes:
    any_event = modes.is_set(Mode.MOUSE_ANY_EVENT)
    btn_event = modes.is_set(Mode.MOUSE_BUTTON_EVENT)
    vt200 = modes.is_set(Mode.MOUSE_VT200)
    x10 = modes.is_set(Mode.MOUSE_X10)

    if not (any_event or btn_event or vt200 or x10):
        eff_alt = (
            bool(
                modes.is_set(Mode.ALT_SCREEN)
                or modes.is_set(Mode.ALT_SCREEN_1047)
                or modes.is_set(Mode.ALT_SCREEN_47)
            )
            if active_is_alt is None
            else active_is_alt
        )
        if (
            eff_alt
            and modes.is_set(Mode.ALTERNATE_SCROLL)
            and event.action == MouseAction.PRESS
        ):
            if event.button == MouseButton.WHEEL_UP:
                return b"\x1bOA" if modes.is_set(Mode.DECCKM) else b"\x1b[A"
            if event.button == MouseButton.WHEEL_DOWN:
                return b"\x1bOB" if modes.is_set(Mode.DECCKM) else b"\x1b[B"
        return b""
    if x10 and (
        event.action != MouseAction.PRESS
        or event.button not in (MouseButton.LEFT, MouseButton.MIDDLE, MouseButton.RIGHT)
    ):
        return b""
    if (
        event.action == MouseAction.MOVE
        and not any_event
        and not (btn_event and event.button != MouseButton.NONE)
    ):
        return b""
    modifier_bits = 0
    if not x10:
        if event.modifiers & KeyMod.SHIFT:
            modifier_bits |= 4
        if event.modifiers & KeyMod.ALT:
            modifier_bits |= 8
        if event.modifiers & KeyMod.CTRL:
            modifier_bits |= 16
    code = int(event.button) | modifier_bits
    if event.action == MouseAction.MOVE:
        code |= 32

    if modes.is_set(Mode.MOUSE_SGR_PIXELS):
        can_encode_px = (event.pixel_x is not None or cell_width_px > 0) and (
            event.pixel_y is not None or cell_height_px > 0
        )
        if can_encode_px:
            cw = max(0, cell_width_px)
            ch = max(0, cell_height_px)
            px = (
                max(0, event.pixel_x)
                if event.pixel_x is not None
                else (max(0, event.col) * cw + cw // 2)
            )
            py = (
                max(0, event.pixel_y)
                if event.pixel_y is not None
                else (max(0, event.row) * ch + ch // 2)
            )
            final = "m" if event.action == MouseAction.RELEASE else "M"
            return f"\x1b[<{code};{px};{py}{final}".encode("ascii")

    if modes.is_set(Mode.MOUSE_SGR):
        final = "m" if event.action == MouseAction.RELEASE else "M"
        cx_sgr = max(0, event.col) + 1
        cy_sgr = max(0, event.row) + 1
        return f"\x1b[<{code};{cx_sgr};{cy_sgr}{final}".encode("ascii")

    # Classic X10 / VT200 byte-encoded coordinates (clamped to 223).
    wire_btn = (3 | modifier_bits) if event.action == MouseAction.RELEASE else code
    cx = min(255, 32 + max(0, event.col) + 1)
    cy = min(255, 32 + max(0, event.row) + 1)
    return bytes([0x1B, ord("["), ord("M"), min(255, 32 + wire_btn), cx, cy])


def encode_input(
    event: InputEvent,
    *,
    modes: ModeState,
    kitty_flags: KittyKeyboardFlags = KittyKeyboardFlags.NONE,
    modify_other_keys: int = 0,
    active_is_alt: bool | None = None,
    cell_width_px: int = 8,
    cell_height_px: int = 16,
) -> bytes:
    """Encode *event* into outbound PTY bytes respecting active terminal *modes*.

    Parameters
    ----------
    event : InputEvent
        Keyboard, mouse, focus, or paste event to encode.
    modes : ModeState
        Active ANSI and DEC private modes.
    kitty_flags : KittyKeyboardFlags
        Active Kitty ``CSI u`` progressive-enhancement flags; when non-zero,
        takes precedence over *modify_other_keys*.
    modify_other_keys : int
        ``xterm`` ``XTMODKEYS`` ``modifyOtherKeys`` level (``0``, ``1``, or
        ``2``).
    active_is_alt : bool | None
        Whether the alternate screen buffer is active for ``?1007``
        (:attr:`~libvt.modes.Mode.ALTERNATE_SCROLL`). When ``None``, inferred
        from ``?47`` / ``?1047`` / ``?1049`` in *modes*.
    cell_width_px : int
        Cell width in pixels used to derive default ``?1016`` horizontal pixel
        coordinates (falls back to ``?1006`` / X10 when ``<= 0`` and
        :attr:`MouseEvent.pixel_x` is ``None``).
    cell_height_px : int
        Cell height in pixels used to derive default ``?1016`` vertical pixel
        coordinates (falls back to ``?1006`` / X10 when ``<= 0`` and
        :attr:`MouseEvent.pixel_y` is ``None``).

    Returns
    -------
    bytes
        Encoded VT input sequence (``b""`` when suppressed by active modes).
    """
    if isinstance(event, KeyEvent):
        return _encode_key(
            event,
            modes=modes,
            kitty_flags=kitty_flags,
            modify_other_keys=modify_other_keys,
        )
    if isinstance(event, MouseEvent):
        return _encode_mouse(
            event,
            modes=modes,
            active_is_alt=active_is_alt,
            cell_width_px=cell_width_px,
            cell_height_px=cell_height_px,
        )
    if isinstance(event, FocusEvent):
        if not modes.is_set(Mode.FOCUS_EVENT):
            return b""
        return b"\x1b[I" if event.focused else b"\x1b[O"
    return encode_paste(
        event.text,
        bracketed=modes.is_set(Mode.BRACKETED_PASTE),
        sanitize=event.sanitize,
        allow_unbracketed_newlines=event.allow_unbracketed_newlines,
    )


__all__ = [
    "FocusEvent",
    "InputEvent",
    "KeyAction",
    "KeyEvent",
    "KeyMod",
    "KittyKeyboardFlags",
    "KittyKeyboardStack",
    "MouseAction",
    "MouseButton",
    "MouseEvent",
    "MouseTracker",
    "PasteEvent",
    "encode_input",
    "encode_paste",
    "is_safe_paste",
]
