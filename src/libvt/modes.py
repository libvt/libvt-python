"""ANSI standard and DEC private terminal mode definitions."""

from __future__ import annotations

import collections.abc
import enum

DEC_PRIVATE_MASK = 0x8000


class Mode(enum.IntEnum):
    """ANSI standard modes and DEC private modes (``0x8000 | code``)."""

    IRM = 4
    LNM = 20

    DECCKM = DEC_PRIVATE_MASK | 1
    DECCOLM = DEC_PRIVATE_MASK | 3
    DECSCNM = DEC_PRIVATE_MASK | 5
    DECOM = DEC_PRIVATE_MASK | 6
    DECAWM = DEC_PRIVATE_MASK | 7
    AUTO_REPEAT = DEC_PRIVATE_MASK | 8
    MOUSE_X10 = DEC_PRIVATE_MASK | 9
    DECTCEM = DEC_PRIVATE_MASK | 25
    ALLOW_80_132 = DEC_PRIVATE_MASK | 40
    REVERSE_WRAP = DEC_PRIVATE_MASK | 45
    ALT_SCREEN_47 = DEC_PRIVATE_MASK | 47
    APPLICATION_KEYPAD = DEC_PRIVATE_MASK | 66
    BACKARROW_IS_BS = DEC_PRIVATE_MASK | 67
    DECLRMM = DEC_PRIVATE_MASK | 69
    DECSDM = DEC_PRIVATE_MASK | 80
    DECNCSM = DEC_PRIVATE_MASK | 95
    MOUSE_VT200 = DEC_PRIVATE_MASK | 1000
    MOUSE_BUTTON_EVENT = DEC_PRIVATE_MASK | 1002
    MOUSE_ANY_EVENT = DEC_PRIVATE_MASK | 1003
    FOCUS_EVENT = DEC_PRIVATE_MASK | 1004
    MOUSE_SGR = DEC_PRIVATE_MASK | 1006
    ALTERNATE_SCROLL = DEC_PRIVATE_MASK | 1007
    MOUSE_SGR_PIXELS = DEC_PRIVATE_MASK | 1016
    ALT_SCREEN_1047 = DEC_PRIVATE_MASK | 1047
    DECSC_1048 = DEC_PRIVATE_MASK | 1048
    ALT_SCREEN = DEC_PRIVATE_MASK | 1049
    BRACKETED_PASTE = DEC_PRIVATE_MASK | 2004
    SYNCHRONIZED_OUTPUT = DEC_PRIVATE_MASK | 2026
    GRAPHEME_CLUSTERING = DEC_PRIVATE_MASK | 2027
    COLOR_SCHEME_UPDATES = DEC_PRIVATE_MASK | 2031
    IN_BAND_RESIZE = DEC_PRIVATE_MASK | 2048


ALT_SCREEN_MODES: frozenset[Mode] = frozenset(
    {
        Mode.ALT_SCREEN_47,
        Mode.ALT_SCREEN_1047,
        Mode.ALT_SCREEN,
    },
)

_MOUSE_TRACKING = (
    Mode.MOUSE_ANY_EVENT,
    Mode.MOUSE_BUTTON_EVENT,
    Mode.MOUSE_VT200,
    Mode.MOUSE_X10,
)
_MOUSE_ENCODING = (Mode.MOUSE_SGR_PIXELS, Mode.MOUSE_SGR)


class DecrpmValue(enum.IntEnum):
    """``DECRPM`` status codes returned in ``CSI ? Ps ; Pm $ y`` replies."""

    NOT_RECOGNIZED = 0
    SET = 1
    RESET = 2
    PERMANENTLY_SET = 3
    PERMANENTLY_RESET = 4


TRANSIENT_SNAPSHOT_MODES: frozenset[Mode] = frozenset(
    {
        Mode.SYNCHRONIZED_OUTPUT,
    },
)

_DEFAULT_ENABLED_MODES: frozenset[Mode] = frozenset(
    {
        Mode.DECAWM,
        Mode.AUTO_REPEAT,
        Mode.DECTCEM,
        Mode.ALTERNATE_SCROLL,
        Mode.GRAPHEME_CLUSTERING,
    },
)

_RECOGNIZED_MODES: frozenset[int] = frozenset(int(m) for m in Mode)


class ModeState:
    """Mutable set of active ANSI and DEC private modes."""

    __slots__ = ("_enabled", "_on_mutate", "_on_set_mode", "_reset_any_mouse_encoding")

    def __init__(
        self,
        enabled: set[Mode] | None = None,
        *,
        reset_any_mouse_encoding: bool = False,
        on_mutate: collections.abc.Callable[[], None] | None = None,
        on_set_mode: collections.abc.Callable[[Mode, bool], bool] | None = None,
    ) -> None:
        self._enabled: set[Mode] = (
            set(_DEFAULT_ENABLED_MODES) if enabled is None else set(enabled)
        )
        # An unordered set can contain old overlapping modes. Preserve the
        # formerly effective mode when loading one without request order.
        for group in (_MOUSE_TRACKING, _MOUSE_ENCODING):
            selected = next((mode for mode in group if mode in self._enabled), None)
            if selected is not None:
                self._enabled.difference_update(group)
                self._enabled.add(selected)
        self._reset_any_mouse_encoding = reset_any_mouse_encoding
        self._on_mutate = on_mutate
        self._on_set_mode = on_set_mode

    def is_set(self, mode: Mode) -> bool:
        """Return ``True`` when *mode* is enabled."""
        return mode in self._enabled

    def set_mode(self, mode: Mode, *, enabled: bool) -> None:
        """Enable or disable *mode*."""
        if self._on_set_mode is not None and self._on_set_mode(mode, enabled):
            return
        if mode in _MOUSE_TRACKING:
            self._select_mouse_mode(_MOUSE_TRACKING, mode if enabled else None)
            return
        if mode in _MOUSE_ENCODING:
            if enabled or mode in self._enabled or self._reset_any_mouse_encoding:
                self._select_mouse_mode(_MOUSE_ENCODING, mode if enabled else None)
            return
        present = mode in self._enabled
        if present == enabled:
            return
        if self._on_mutate is not None:
            self._on_mutate()
        if enabled:
            self._enabled.add(mode)
        else:
            self._enabled.discard(mode)

    def _select_mouse_mode(
        self, group: tuple[Mode, ...], selected: Mode | None
    ) -> None:
        target = {selected} if selected is not None else set()
        if self._enabled.intersection(group) == target:
            return
        if self._on_mutate is not None:
            self._on_mutate()
        self._enabled.difference_update(group)
        self._enabled.update(target)

    def sync_alt_screen(
        self,
        *,
        active_is_alt: bool,
        entered_via: Mode = Mode.ALT_SCREEN,
    ) -> None:
        """Reconcile ``?47`` / ``?1047`` / ``?1049`` flags to *active_is_alt*.

        Exiting alternate screen via any of ``?47l``, ``?1047l``, or ``?1049l``
        clears all three flags so ``DECRQM`` never reports a stale set bit.
        """
        target = {entered_via} if active_is_alt else set()
        if (self._enabled & ALT_SCREEN_MODES) == target:
            return
        if self._on_mutate is not None:
            self._on_mutate()
        self._enabled.difference_update(ALT_SCREEN_MODES)
        if active_is_alt:
            self._enabled.add(entered_via)

    def decrpm(
        self,
        code: int,
        *,
        private: bool,
        active_is_alt: bool | None = None,
    ) -> DecrpmValue:
        """Return the ``DECRPM`` status value for raw mode number *code*."""
        if not (0 <= code < DEC_PRIVATE_MASK):
            return DecrpmValue.NOT_RECOGNIZED
        raw = (DEC_PRIVATE_MASK | code) if private else code
        if raw not in _RECOGNIZED_MODES:
            return DecrpmValue.NOT_RECOGNIZED
        mode = Mode(raw)
        if mode in ALT_SCREEN_MODES and active_is_alt is False:
            return DecrpmValue.RESET
        return DecrpmValue.SET if mode in self._enabled else DecrpmValue.RESET

    def enabled_modes(self) -> frozenset[Mode]:
        """Return an immutable snapshot of currently enabled modes."""
        return frozenset(self._enabled)

    def clone(self) -> ModeState:
        """Return an independent copy of this mode state."""
        return ModeState(
            self._enabled, reset_any_mouse_encoding=self._reset_any_mouse_encoding
        )


__all__ = [
    "ALT_SCREEN_MODES",
    "DEC_PRIVATE_MASK",
    "TRANSIENT_SNAPSHOT_MODES",
    "DecrpmValue",
    "Mode",
    "ModeState",
]
