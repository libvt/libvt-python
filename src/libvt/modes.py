"""ECMA and DEC mode identifiers."""

from __future__ import annotations

import enum


class DecMode(enum.IntEnum):
    """Recognized private mode numbers used by DECSET, DECRST and DECRQM."""

    APPLICATION_CURSOR = 1
    COLUMN = 3
    REVERSE_SCREEN = 5
    ORIGIN = 6
    AUTOWRAP = 7
    AUTO_REPEAT = 8
    X10_MOUSE = 9
    SHOW_CURSOR = 25
    ALLOW_80_132 = 40
    REVERSE_WRAP = 45
    ALT_SCREEN = 47
    APPLICATION_KEYPAD = 66
    BACKARROW = 67
    LEFT_RIGHT_MARGINS = 69
    SIXEL_DISPLAY = 80
    PRESERVE_ON_COLUMN_CHANGE = 95
    MOUSE_BUTTON = 1000
    BUTTON_MOTION = 1002
    ANY_MOTION = 1003
    FOCUS = 1004
    UTF8_MOUSE = 1005
    SGR_MOUSE = 1006
    ALTERNATE_SCROLL = 1007
    URXVT_MOUSE = 1015
    PIXEL_MOUSE = 1016
    ALT_CLEAR = 1047
    SAVE_CURSOR = 1048
    ALT_SAVE = 1049
    BRACKETED_PASTE = 2004
    SYNC_OUTPUT = 2026
    GRAPHEME_CLUSTERING = 2027
    COLOR_SCHEME_UPDATES = 2031
    RESIZE_UPDATES = 2048


class AnsiMode(enum.IntEnum):
    """Recognized standard modes for insertion and newline handling."""

    INSERT = 4
    NEWLINE = 20


# Frame.modes and checkpoints use 10000 + the standard mode number.
_WIRE_MODES = {
    "": {int(mode): 10000 + mode for mode in AnsiMode},
    "?": {int(mode): int(mode) for mode in DecMode},
}
