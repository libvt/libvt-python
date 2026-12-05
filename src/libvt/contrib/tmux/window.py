"""Multi-pane ``tmux`` window layout, scene compositing, and capture bundles."""

from __future__ import annotations

import collections.abc
import dataclasses
import enum
import json
import math
import re
import secrets
import types
import typing as t
from dataclasses import dataclass, field

from libvt._ucd import display_width
from libvt._util import _parse_ascii_uint
from libvt.config import DEFAULT_LIMITS, Limits, Policy, Profile
from libvt.contrib.tmux.capture import (
    _TMUX_MAX_DIM,
    _TMUX_UINT_MAX,
    CaptureInput,
    TmuxCaptureCommand,
    TmuxCaptureResult,
    _escape_tmux_arg,
    _opt_bool,
    _opt_int,
    _split_capture_lines,
    _validate_history_lines,
    build_tmux_capture_command,
)
from libvt.contrib.tmux.profile import (
    TMUX_CAPTURE_POLICY,
    TMUX_PROFILE,
    parse_tmux_version,
    tmux_profile,
)
from libvt.modes import Mode
from libvt.screen import Screen
from libvt.snapshot import Snapshot
from libvt.style import (
    DEFAULT_STYLE,
    AnsiColor,
    Color,
    Hyperlink,
    IndexedColor,
    RgbColor,
    Style,
    UnderlineStyle,
)
from libvt.terminal import _DEC_SPECIAL_GRAPHICS, Terminal
from libvt.views import Cursor

_THEME_SLOTS: tuple[tuple[str, str, AnsiColor], ...] = (
    ("themeblack", "black", AnsiColor.BLACK),
    ("themewhite", "white", AnsiColor.WHITE),
    ("themelightgrey", "light-grey", AnsiColor.WHITE),
    ("themedarkgrey", "dark-grey", AnsiColor.BLACK),
    ("themegreen", "green", AnsiColor.GREEN),
    ("themeyellow", "yellow", AnsiColor.YELLOW),
    ("themered", "red", AnsiColor.RED),
    ("themeblue", "blue", AnsiColor.BLUE),
    ("themecyan", "cyan", AnsiColor.CYAN),
    ("thememagenta", "magenta", AnsiColor.MAGENTA),
)

_DEFAULT_THEME_COLORS: collections.abc.Mapping[str, Color] = types.MappingProxyType(
    {name: term_col for name, _, term_col in _THEME_SLOTS},
)

#: Format string passed to ``tmux display-message -p`` for window layout state.
TMUX_WINDOW_METADATA_FORMAT: str = (
    "#{window_id}\t#{window_width}\t#{window_height}\t#{window_zoomed_flag}\t"
    "#{pane-border-lines}\t#{pane-border-status}\t#{pane-border-indicators}\t"
    "#{E:pane-border-style}\t#{window_layout}\t"
    "#{theme}\t#{client_theme}\t#{client_colours}\t#{client_termname}\t"
    + "\t".join(f"#{{E:dark-theme-{opt}}}" for _, opt, _ in _THEME_SLOTS)
    + "\t"
    + "\t".join(f"#{{E:light-theme-{opt}}}" for _, opt, _ in _THEME_SLOTS)
)

#: Format string passed to ``tmux list-panes -F`` for per-pane geometry & styles.
TMUX_WINDOW_PANE_FORMAT: str = (
    "#{pane_id}\t#{pane_index}\t#{pane_left}\t#{pane_top}\t"
    "#{pane_width}\t#{pane_height}\t#{pane_active}\t#{?pane_marked,1,0}\t"
    "#{?pane_floating_flag,1,0}\t#{pane-border-lines}\t#{pane-border-status}\t"
    "#{E:pane-border-style}\t#{E:pane-active-border-style}\t"
    "#{E:pane-border-format}"
)

_WINDOW_NONCE_RE = re.compile(r"^[0-9A-Za-z_-]{8,96}\Z", re.ASCII)
_HEX6_RE = re.compile(r"^#[0-9A-Fa-f]{6}\Z", re.ASCII)
_STYLE_DELIM_RE = re.compile(r"[ ,\n]+")
_V1_ROOT_RE = re.compile(
    r"^(?:[0-9a-fA-F]{4},)?(?P<w>\d+)x(?P<h>\d+),\d+,\d+",
    re.ASCII,
)
_V1_LEAF_RE = re.compile(
    r"(?P<w>\d+)x(?P<h>\d+),(?P<x>-?\d+),(?P<y>-?\d+),(?P<id>\d+)(?:(?=[,}\]])|\Z)",
    re.ASCII,
)

_ANSI_COLOR_NAMES: dict[str, AnsiColor] = {
    "0": AnsiColor.BLACK,
    "1": AnsiColor.RED,
    "2": AnsiColor.GREEN,
    "3": AnsiColor.YELLOW,
    "4": AnsiColor.BLUE,
    "5": AnsiColor.MAGENTA,
    "6": AnsiColor.CYAN,
    "7": AnsiColor.WHITE,
    "90": AnsiColor.BRIGHT_BLACK,
    "91": AnsiColor.BRIGHT_RED,
    "92": AnsiColor.BRIGHT_GREEN,
    "93": AnsiColor.BRIGHT_YELLOW,
    "94": AnsiColor.BRIGHT_BLUE,
    "95": AnsiColor.BRIGHT_MAGENTA,
    "96": AnsiColor.BRIGHT_CYAN,
    "97": AnsiColor.BRIGHT_WHITE,
    "black": AnsiColor.BLACK,
    "red": AnsiColor.RED,
    "green": AnsiColor.GREEN,
    "yellow": AnsiColor.YELLOW,
    "blue": AnsiColor.BLUE,
    "magenta": AnsiColor.MAGENTA,
    "cyan": AnsiColor.CYAN,
    "white": AnsiColor.WHITE,
    "brightblack": AnsiColor.BRIGHT_BLACK,
    "brightred": AnsiColor.BRIGHT_RED,
    "brightgreen": AnsiColor.BRIGHT_GREEN,
    "brightyellow": AnsiColor.BRIGHT_YELLOW,
    "brightblue": AnsiColor.BRIGHT_BLUE,
    "brightmagenta": AnsiColor.BRIGHT_MAGENTA,
    "brightcyan": AnsiColor.BRIGHT_CYAN,
    "brightwhite": AnsiColor.BRIGHT_WHITE,
}

# 256-to-16 ANSI palette quantization table from ISC-licensed tmux colour.c.
_COLOUR_256_TO_16: bytes = bytes(
    (
        0,
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        0,
        4,
        4,
        4,
        12,
        12,
        2,
        6,
        4,
        4,
        12,
        12,
        2,
        2,
        6,
        4,
        12,
        12,
        2,
        2,
        2,
        6,
        12,
        12,
        10,
        10,
        10,
        10,
        14,
        12,
        10,
        10,
        10,
        10,
        10,
        14,
        1,
        5,
        4,
        4,
        12,
        12,
        3,
        8,
        4,
        4,
        12,
        12,
        2,
        2,
        6,
        4,
        12,
        12,
        2,
        2,
        2,
        6,
        12,
        12,
        10,
        10,
        10,
        10,
        14,
        12,
        10,
        10,
        10,
        10,
        10,
        14,
        1,
        1,
        5,
        4,
        12,
        12,
        1,
        1,
        5,
        4,
        12,
        12,
        3,
        3,
        8,
        4,
        12,
        12,
        2,
        2,
        2,
        6,
        12,
        12,
        10,
        10,
        10,
        10,
        14,
        12,
        10,
        10,
        10,
        10,
        10,
        14,
        1,
        1,
        1,
        5,
        12,
        12,
        1,
        1,
        1,
        5,
        12,
        12,
        1,
        1,
        1,
        5,
        12,
        12,
        3,
        3,
        3,
        7,
        12,
        12,
        10,
        10,
        10,
        10,
        14,
        12,
        10,
        10,
        10,
        10,
        10,
        14,
        9,
        9,
        9,
        9,
        13,
        12,
        9,
        9,
        9,
        9,
        13,
        12,
        9,
        9,
        9,
        9,
        13,
        12,
        9,
        9,
        9,
        9,
        13,
        12,
        11,
        11,
        11,
        11,
        7,
        12,
        10,
        10,
        10,
        10,
        10,
        14,
        9,
        9,
        9,
        9,
        9,
        13,
        9,
        9,
        9,
        9,
        9,
        13,
        9,
        9,
        9,
        9,
        9,
        13,
        9,
        9,
        9,
        9,
        9,
        13,
        9,
        9,
        9,
        9,
        9,
        13,
        11,
        11,
        11,
        11,
        11,
        15,
        0,
        0,
        0,
        0,
        0,
        0,
        8,
        8,
        8,
        8,
        8,
        8,
        7,
        7,
        7,
        7,
        7,
        7,
        15,
        15,
        15,
        15,
        15,
        15,
    )
)

# Named X11 RGB table from ISC-licensed tmux colour.c colour_byname.
_X11_COLOR_SPEC: str = (
    "alice blue:f0f8ff|aliceblue:f0f8ff|antique white:faebd7|"
    "antiquewhite:faebd7|antiquewhite1:ffefdb|antiquewhite2:eedfcc|"
    "antiquewhite3:cdc0b0|antiquewhite4:8b8378|aqua:00ffff|aquamarine:7fffd4|"
    "aquamarine1:7fffd4|aquamarine2:76eec6|aquamarine3:66cdaa|"
    "aquamarine4:458b74|azure:f0ffff|azure1:f0ffff|azure2:e0eeee|"
    "azure3:c1cdcd|azure4:838b8b|beige:f5f5dc|bisque:ffe4c4|bisque1:ffe4c4|"
    "bisque2:eed5b7|bisque3:cdb79e|bisque4:8b7d6b|black:000000|"
    "blanched almond:ffebcd|blanchedalmond:ffebcd|blue:0000ff|"
    "blue violet:8a2be2|blue1:0000ff|blue2:0000ee|blue3:0000cd|blue4:00008b|"
    "blueviolet:8a2be2|brown:a52a2a|brown1:ff4040|brown2:ee3b3b|brown3:cd3333|"
    "brown4:8b2323|burlywood:deb887|burlywood1:ffd39b|burlywood2:eec591|"
    "burlywood3:cdaa7d|burlywood4:8b7355|cadet blue:5f9ea0|cadetblue:5f9ea0|"
    "cadetblue1:98f5ff|cadetblue2:8ee5ee|cadetblue3:7ac5cd|cadetblue4:53868b|"
    "chartreuse:7fff00|chartreuse1:7fff00|chartreuse2:76ee00|"
    "chartreuse3:66cd00|chartreuse4:458b00|chocolate:d2691e|chocolate1:ff7f24|"
    "chocolate2:ee7621|chocolate3:cd661d|chocolate4:8b4513|coral:ff7f50|"
    "coral1:ff7256|coral2:ee6a50|coral3:cd5b45|coral4:8b3e2f|"
    "cornflower blue:6495ed|cornflowerblue:6495ed|cornsilk:fff8dc|"
    "cornsilk1:fff8dc|cornsilk2:eee8cd|cornsilk3:cdc8b1|cornsilk4:8b8878|"
    "crimson:dc143c|cyan:00ffff|cyan1:00ffff|cyan2:00eeee|cyan3:00cdcd|"
    "cyan4:008b8b|dark blue:00008b|dark cyan:008b8b|dark goldenrod:b8860b|"
    "dark gray:a9a9a9|dark green:006400|dark grey:a9a9a9|dark khaki:bdb76b|"
    "dark magenta:8b008b|dark olive green:556b2f|dark orange:ff8c00|"
    "dark orchid:9932cc|dark red:8b0000|dark salmon:e9967a|"
    "dark sea green:8fbc8f|dark slate blue:483d8b|dark slate gray:2f4f4f|"
    "dark slate grey:2f4f4f|dark turquoise:00ced1|dark violet:9400d3|"
    "darkblue:00008b|darkcyan:008b8b|darkgoldenrod:b8860b|"
    "darkgoldenrod1:ffb90f|darkgoldenrod2:eead0e|darkgoldenrod3:cd950c|"
    "darkgoldenrod4:8b6508|darkgray:a9a9a9|darkgreen:006400|darkgrey:a9a9a9|"
    "darkkhaki:bdb76b|darkmagenta:8b008b|darkolivegreen:556b2f|"
    "darkolivegreen1:caff70|darkolivegreen2:bcee68|darkolivegreen3:a2cd5a|"
    "darkolivegreen4:6e8b3d|darkorange:ff8c00|darkorange1:ff7f00|"
    "darkorange2:ee7600|darkorange3:cd6600|darkorange4:8b4500|"
    "darkorchid:9932cc|darkorchid1:bf3eff|darkorchid2:b23aee|"
    "darkorchid3:9a32cd|darkorchid4:68228b|darkred:8b0000|darksalmon:e9967a|"
    "darkseagreen:8fbc8f|darkseagreen1:c1ffc1|darkseagreen2:b4eeb4|"
    "darkseagreen3:9bcd9b|darkseagreen4:698b69|darkslateblue:483d8b|"
    "darkslategray:2f4f4f|darkslategray1:97ffff|darkslategray2:8deeee|"
    "darkslategray3:79cdcd|darkslategray4:528b8b|darkslategrey:2f4f4f|"
    "darkturquoise:00ced1|darkviolet:9400d3|deep pink:ff1493|"
    "deep sky blue:00bfff|deeppink:ff1493|deeppink1:ff1493|deeppink2:ee1289|"
    "deeppink3:cd1076|deeppink4:8b0a50|deepskyblue:00bfff|deepskyblue1:00bfff|"
    "deepskyblue2:00b2ee|deepskyblue3:009acd|deepskyblue4:00688b|"
    "dim gray:696969|dim grey:696969|dimgray:696969|dimgrey:696969|"
    "dodger blue:1e90ff|dodgerblue:1e90ff|dodgerblue1:1e90ff|dodgerblue2:1c86ee|"
    "dodgerblue3:1874cd|dodgerblue4:104e8b|firebrick:b22222|firebrick1:ff3030|"
    "firebrick2:ee2c2c|firebrick3:cd2626|firebrick4:8b1a1a|floral white:fffaf0|"
    "floralwhite:fffaf0|forest green:228b22|forestgreen:228b22|fuchsia:ff00ff|"
    "gainsboro:dcdcdc|ghost white:f8f8ff|ghostwhite:f8f8ff|gold:ffd700|"
    "gold1:ffd700|gold2:eec900|gold3:cdad00|gold4:8b7500|goldenrod:daa520|"
    "goldenrod1:ffc125|goldenrod2:eeb422|goldenrod3:cd9b1d|goldenrod4:8b6914|"
    "green:00ff00|green yellow:adff2f|green1:00ff00|green2:00ee00|green3:00cd00|"
    "green4:008b00|greenyellow:adff2f|honeydew:f0fff0|honeydew1:f0fff0|"
    "honeydew2:e0eee0|honeydew3:c1cdc1|honeydew4:838b83|hot pink:ff69b4|"
    "hotpink:ff69b4|hotpink1:ff6eb4|hotpink2:ee6aa7|hotpink3:cd6090|"
    "hotpink4:8b3a62|indian red:cd5c5c|indianred:cd5c5c|indianred1:ff6a6a|"
    "indianred2:ee6363|indianred3:cd5555|indianred4:8b3a3a|indigo:4b0082|"
    "ivory:fffff0|ivory1:fffff0|ivory2:eeeee0|ivory3:cdcdc1|ivory4:8b8b83|"
    "khaki:f0e68c|khaki1:fff68f|khaki2:eee685|khaki3:cdc673|khaki4:8b864e|"
    "lavender:e6e6fa|lavender blush:fff0f5|lavenderblush:fff0f5|"
    "lavenderblush1:fff0f5|lavenderblush2:eee0e5|lavenderblush3:cdc1c5|"
    "lavenderblush4:8b8386|lawn green:7cfc00|lawngreen:7cfc00|"
    "lemon chiffon:fffacd|lemonchiffon:fffacd|lemonchiffon1:fffacd|"
    "lemonchiffon2:eee9bf|lemonchiffon3:cdc9a5|lemonchiffon4:8b8970|"
    "light blue:add8e6|light coral:f08080|light cyan:e0ffff|"
    "light goldenrod:eedd82|light goldenrod yellow:fafad2|light gray:d3d3d3|"
    "light green:90ee90|light grey:d3d3d3|light pink:ffb6c1|light salmon:ffa07a|"
    "light sea green:20b2aa|light sky blue:87cefa|light slate blue:8470ff|"
    "light slate gray:778899|light slate grey:778899|light steel blue:b0c4de|"
    "light yellow:ffffe0|lightblue:add8e6|lightblue1:bfefff|lightblue2:b2dfee|"
    "lightblue3:9ac0cd|lightblue4:68838b|lightcoral:f08080|lightcyan:e0ffff|"
    "lightcyan1:e0ffff|lightcyan2:d1eeee|lightcyan3:b4cdcd|lightcyan4:7a8b8b|"
    "lightgoldenrod:eedd82|lightgoldenrod1:ffec8b|lightgoldenrod2:eedc82|"
    "lightgoldenrod3:cdbe70|lightgoldenrod4:8b814c|lightgoldenrodyellow:fafad2|"
    "lightgray:d3d3d3|lightgreen:90ee90|lightgrey:d3d3d3|lightpink:ffb6c1|"
    "lightpink1:ffaeb9|lightpink2:eea2ad|lightpink3:cd8c95|lightpink4:8b5f65|"
    "lightsalmon:ffa07a|lightsalmon1:ffa07a|lightsalmon2:ee9572|"
    "lightsalmon3:cd8162|lightsalmon4:8b5742|lightseagreen:20b2aa|"
    "lightskyblue:87cefa|lightskyblue1:b0e2ff|lightskyblue2:a4d3ee|"
    "lightskyblue3:8db6cd|lightskyblue4:607b8b|lightslateblue:8470ff|"
    "lightslategray:778899|lightslategrey:778899|lightsteelblue:b0c4de|"
    "lightsteelblue1:cae1ff|lightsteelblue2:bcd2ee|lightsteelblue3:a2b5cd|"
    "lightsteelblue4:6e7b8b|lightyellow:ffffe0|lightyellow1:ffffe0|"
    "lightyellow2:eeeed1|lightyellow3:cdcdb4|lightyellow4:8b8b7a|lime:00ff00|"
    "lime green:32cd32|limegreen:32cd32|linen:faf0e6|magenta:ff00ff|"
    "magenta1:ff00ff|magenta2:ee00ee|magenta3:cd00cd|magenta4:8b008b|"
    "maroon:b03060|maroon1:ff34b3|maroon2:ee30a7|maroon3:cd2990|maroon4:8b1c62|"
    "medium aquamarine:66cdaa|medium blue:0000cd|medium orchid:ba55d3|"
    "medium purple:9370db|medium sea green:3cb371|medium slate blue:7b68ee|"
    "medium spring green:00fa9a|medium turquoise:48d1cc|"
    "medium violet red:c71585|mediumaquamarine:66cdaa|mediumblue:0000cd|"
    "mediumorchid:ba55d3|mediumorchid1:e066ff|mediumorchid2:d15fee|"
    "mediumorchid3:b452cd|mediumorchid4:7a378b|mediumpurple:9370db|"
    "mediumpurple1:ab82ff|mediumpurple2:9f79ee|mediumpurple3:8968cd|"
    "mediumpurple4:5d478b|mediumseagreen:3cb371|mediumslateblue:7b68ee|"
    "mediumspringgreen:00fa9a|mediumturquoise:48d1cc|mediumvioletred:c71585|"
    "midnight blue:191970|midnightblue:191970|mint cream:f5fffa|"
    "mintcream:f5fffa|misty rose:ffe4e1|mistyrose:ffe4e1|mistyrose1:ffe4e1|"
    "mistyrose2:eed5d2|mistyrose3:cdb7b5|mistyrose4:8b7d7b|moccasin:ffe4b5|"
    "navajo white:ffdead|navajowhite:ffdead|navajowhite1:ffdead|"
    "navajowhite2:eecfa1|navajowhite3:cdb38b|navajowhite4:8b795e|navy:000080|"
    "navy blue:000080|navyblue:000080|old lace:fdf5e6|oldlace:fdf5e6|"
    "olive:808000|olive drab:6b8e23|olivedrab:6b8e23|olivedrab1:c0ff3e|"
    "olivedrab2:b3ee3a|olivedrab3:9acd32|olivedrab4:698b22|orange:ffa500|"
    "orange red:ff4500|orange1:ffa500|orange2:ee9a00|orange3:cd8500|"
    "orange4:8b5a00|orangered:ff4500|orangered1:ff4500|orangered2:ee4000|"
    "orangered3:cd3700|orangered4:8b2500|orchid:da70d6|orchid1:ff83fa|"
    "orchid2:ee7ae9|orchid3:cd69c9|orchid4:8b4789|pale goldenrod:eee8aa|"
    "pale green:98fb98|pale turquoise:afeeee|pale violet red:db7093|"
    "palegoldenrod:eee8aa|palegreen:98fb98|palegreen1:9aff9a|palegreen2:90ee90|"
    "palegreen3:7ccd7c|palegreen4:548b54|paleturquoise:afeeee|"
    "paleturquoise1:bbffff|paleturquoise2:aeeeee|paleturquoise3:96cdcd|"
    "paleturquoise4:668b8b|palevioletred:db7093|palevioletred1:ff82ab|"
    "palevioletred2:ee799f|palevioletred3:cd6889|palevioletred4:8b475d|"
    "papaya whip:ffefd5|papayawhip:ffefd5|peach puff:ffdab9|peachpuff:ffdab9|"
    "peachpuff1:ffdab9|peachpuff2:eecbad|peachpuff3:cdaf95|peachpuff4:8b7765|"
    "peru:cd853f|pink:ffc0cb|pink1:ffb5c5|pink2:eea9b8|pink3:cd919e|"
    "pink4:8b636c|plum:dda0dd|plum1:ffbbff|plum2:eeaeee|plum3:cd96cd|"
    "plum4:8b668b|powder blue:b0e0e6|powderblue:b0e0e6|purple:a020f0|"
    "purple1:9b30ff|purple2:912cee|purple3:7d26cd|purple4:551a8b|"
    "rebecca purple:663399|rebeccapurple:663399|red:ff0000|red1:ff0000|"
    "red2:ee0000|red3:cd0000|red4:8b0000|rosy brown:bc8f8f|rosybrown:bc8f8f|"
    "rosybrown1:ffc1c1|rosybrown2:eeb4b4|rosybrown3:cd9b9b|rosybrown4:8b6969|"
    "royal blue:4169e1|royalblue:4169e1|royalblue1:4876ff|royalblue2:436eee|"
    "royalblue3:3a5fcd|royalblue4:27408b|saddle brown:8b4513|saddlebrown:8b4513|"
    "salmon:fa8072|salmon1:ff8c69|salmon2:ee8262|salmon3:cd7054|salmon4:8b4c39|"
    "sandy brown:f4a460|sandybrown:f4a460|sea green:2e8b57|seagreen:2e8b57|"
    "seagreen1:54ff9f|seagreen2:4eee94|seagreen3:43cd80|seagreen4:2e8b57|"
    "seashell:fff5ee|seashell1:fff5ee|seashell2:eee5de|seashell3:cdc5bf|"
    "seashell4:8b8682|sienna:a0522d|sienna1:ff8247|sienna2:ee7942|"
    "sienna3:cd6839|sienna4:8b4726|silver:c0c0c0|sky blue:87ceeb|skyblue:87ceeb|"
    "skyblue1:87ceff|skyblue2:7ec0ee|skyblue3:6ca6cd|skyblue4:4a708b|"
    "slate blue:6a5acd|slate gray:708090|slate grey:708090|slateblue:6a5acd|"
    "slateblue1:836fff|slateblue2:7a67ee|slateblue3:6959cd|slateblue4:473c8b|"
    "slategray:708090|slategray1:c6e2ff|slategray2:b9d3ee|slategray3:9fb6cd|"
    "slategray4:6c7b8b|slategrey:708090|snow:fffafa|snow1:fffafa|snow2:eee9e9|"
    "snow3:cdc9c9|snow4:8b8989|spring green:00ff7f|springgreen:00ff7f|"
    "springgreen1:00ff7f|springgreen2:00ee76|springgreen3:00cd66|"
    "springgreen4:008b45|steel blue:4682b4|steelblue:4682b4|steelblue1:63b8ff|"
    "steelblue2:5cacee|steelblue3:4f94cd|steelblue4:36648b|tan:d2b48c|"
    "tan1:ffa54f|tan2:ee9a49|tan3:cd853f|tan4:8b5a2b|teal:008080|"
    "thistle:d8bfd8|thistle1:ffe1ff|thistle2:eed2ee|thistle3:cdb5cd|"
    "thistle4:8b7b8b|tomato:ff6347|tomato1:ff6347|tomato2:ee5c42|"
    "tomato3:cd4f39|tomato4:8b3626|turquoise:40e0d0|turquoise1:00f5ff|"
    "turquoise2:00e5ee|turquoise3:00c5cd|turquoise4:00868b|violet:ee82ee|"
    "violet red:d02090|violetred:d02090|violetred1:ff3e96|violetred2:ee3a8c|"
    "violetred3:cd3278|violetred4:8b2252|web gray:808080|web green:008000|"
    "web grey:808080|web maroon:800000|web purple:800080|webgray:808080|"
    "webgreen:008000|webgrey:808080|webmaroon:800000|webpurple:800080|"
    "wheat:f5deb3|wheat1:ffe7ba|wheat2:eed8ae|wheat3:cdba96|wheat4:8b7e66|"
    "white:ffffff|white smoke:f5f5f5|whitesmoke:f5f5f5|x11 gray:bebebe|"
    "x11 green:00ff00|x11 grey:bebebe|x11 maroon:b03060|x11 purple:a020f0|"
    "x11gray:bebebe|x11green:00ff00|x11grey:bebebe|x11maroon:b03060|"
    "x11purple:a020f0|yellow:ffff00|yellow green:9acd32|yellow1:ffff00|"
    "yellow2:eeee00|yellow3:cdcd00|yellow4:8b8b00|yellowgreen:9acd32"
)


def _load_x11_colors() -> dict[str, int]:
    out: dict[str, int] = {}
    for entry in _X11_COLOR_SPEC.split("|"):
        name, _, hex_str = entry.partition(":")
        out[name] = int(hex_str, 16)
    return out


_X11_NAMED_RGB: dict[str, int] = _load_x11_colors()

_BORDER_L = 0x1
_BORDER_R = 0x2
_BORDER_U = 0x4
_BORDER_D = 0x8

_CELL_UD = 1
_CELL_LR = 2
_CELL_RD = 3
_CELL_LD = 4
_CELL_RU = 5
_CELL_LU = 6
_CELL_LRD = 7
_CELL_LRU = 8
_CELL_URD = 9
_CELL_ULD = 10
_CELL_LRUD = 11
_CELL_NONE = 12

_SINGLE_BORDERS: tuple[str, ...] = (
    " ",
    "│",
    "─",
    "┌",
    "┐",
    "└",
    "┘",
    "┬",
    "┴",
    "├",
    "┤",
    "┼",
    "·",
)
_DOUBLE_BORDERS: tuple[str, ...] = (
    " ",
    "║",
    "═",
    "╔",
    "╗",
    "╚",
    "╝",
    "╦",
    "╩",
    "╠",
    "╣",
    "╬",
    "·",
)
_HEAVY_BORDERS: tuple[str, ...] = (
    " ",
    "┃",
    "━",
    "┏",
    "┓",
    "┗",
    "┛",
    "┳",
    "┻",
    "┣",
    "┫",
    "╋",
    "·",
)
_SIMPLE_BORDERS: tuple[str, ...] = (
    " ",
    "|",
    "-",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    ".",
)

_DEFAULT_BASELINE_MODES: frozenset[Mode] = frozenset(
    {
        Mode.DECAWM,
        Mode.AUTO_REPEAT,
        Mode.DECTCEM,
        Mode.ALTERNATE_SCROLL,
        Mode.GRAPHEME_CLUSTERING,
    }
)


class _ColorKind(enum.Enum):
    DEFAULT = 8
    TERMINAL = 9
    INVALID = -1


@dataclass(frozen=True, slots=True)
class _TmuxThemeContext:
    theme_colors: collections.abc.Mapping[str, Color] = field(
        default_factory=lambda: _DEFAULT_THEME_COLORS
    )
    rgb_capable: bool = True
    tty_colours: int = 256


_DEFAULT_THEME_CTX = _TmuxThemeContext()


def _tmux_rgb_to_256(r: int, g: int, b: int) -> IndexedColor:
    """Quantize 24-bit RGB to xterm-256 index matching ``colour_find_rgb``."""
    q2c = (0x00, 0x5F, 0x87, 0xAF, 0xD7, 0xFF)
    qr = 0 if r < 48 else (1 if r < 114 else (r - 35) // 40)
    qg = 0 if g < 48 else (1 if g < 114 else (g - 35) // 40)
    qb = 0 if b < 48 else (1 if b < 114 else (b - 35) // 40)
    cr, cg, cb = q2c[qr], q2c[qg], q2c[qb]
    if cr == r and cg == g and cb == b:
        return IndexedColor(16 + 36 * qr + 6 * qg + qb)
    grey_avg = (r + g + b) // 3
    grey_idx = 23 if grey_avg > 238 else int((grey_avg - 3) / 10)
    grey = 8 + 10 * grey_idx
    cube_d = (cr - r) ** 2 + (cg - g) ** 2 + (cb - b) ** 2
    grey_d = (grey - r) ** 2 + (grey - g) ** 2 + (grey - b) ** 2
    if grey_d < cube_d:
        return IndexedColor(232 + grey_idx)
    return IndexedColor(16 + 36 * qr + 6 * qg + qb)


def _parse_tmux_color(
    raw: str,
    *,
    theme_colors: collections.abc.Mapping[str, Color] = _DEFAULT_THEME_COLORS,
) -> Color | _ColorKind:
    """Parse one ``tmux`` colour token matching ``colour_fromstring``."""
    s = raw.strip()
    if not s:
        return _ColorKind.INVALID
    if _HEX6_RE.match(s) is not None:
        return RgbColor(
            int(s[1:3], 16),
            int(s[3:5], 16),
            int(s[5:7], 16),
        )
    low = s.lower()
    if low == "default":
        return _ColorKind.DEFAULT
    if low == "terminal":
        return _ColorKind.TERMINAL
    if low.startswith("colour"):
        idx = _parse_ascii_uint(low[6:], max_val=255)
        return _ColorKind.INVALID if idx is None else IndexedColor(idx)
    if low.startswith("color"):
        idx = _parse_ascii_uint(low[5:], max_val=255)
        return _ColorKind.INVALID if idx is None else IndexedColor(idx)
    if low in _DEFAULT_THEME_COLORS:
        mapped = theme_colors.get(low, _DEFAULT_THEME_COLORS[low])
        return _ColorKind.DEFAULT if mapped is None else mapped
    if s in _ANSI_COLOR_NAMES:
        return _ANSI_COLOR_NAMES[s]
    if low in _ANSI_COLOR_NAMES and not low.isdigit():
        return _ANSI_COLOR_NAMES[low]
    if low.startswith(("grey", "gray")):
        suffix = low[4:]
        if not suffix:
            return RgbColor(0xBE, 0xBE, 0xBE)
        pct = _parse_ascii_uint(suffix, max_val=100)
        if pct is None:
            return _ColorKind.INVALID
        # Match C integer truncation of (2.55 * pct + 0.5) (gray70 -> 179).
        level = min(255, math.floor(2.55 * pct + 0.5))
        return RgbColor(level, level, level)
    rgb_int = _X11_NAMED_RGB.get(low)
    if rgb_int is not None:
        return RgbColor(
            (rgb_int >> 16) & 0xFF,
            (rgb_int >> 8) & 0xFF,
            rgb_int & 0xFF,
        )
    return _ColorKind.INVALID


def _quantize_tty_color(
    col: Color,
    *,
    is_fg: bool,
    bg: Color,
    bold: bool,
    ctx: _TmuxThemeContext,
) -> tuple[Color, bool]:
    """Quantize *col* to client TTY capabilities matching ``tty_check_fg/bg``."""
    if col is None:
        return None, bold
    if isinstance(col, RgbColor) and not ctx.rgb_capable:
        col = _tmux_rgb_to_256(col.r, col.g, col.b)
    if isinstance(col, IndexedColor) and ctx.tty_colours < 256:
        c16 = _COLOUR_256_TO_16[col.index]
        if c16 < 8:
            return AnsiColor(c16), bold
        base7 = c16 & 7
        if ctx.tty_colours >= 16:
            return AnsiColor(base7 + 8), bold
        if is_fg:
            if base7 == 0 and bg == AnsiColor.BLACK:
                base7 = 7
            elif base7 == 7 and bg == AnsiColor.WHITE:
                base7 = 0
        return AnsiColor(base7), bold
    if isinstance(col, AnsiColor) and 8 <= int(col) <= 15 and ctx.tty_colours < 16:
        return AnsiColor(int(col) - 8), (True if is_fg else bold)
    return col, bold


def _quantize_tty_style(style: Style, ctx: _TmuxThemeContext) -> Style:
    if ctx.rgb_capable and ctx.tty_colours >= 256:
        return style
    bg_q, _ = _quantize_tty_color(
        style.bg,
        is_fg=False,
        bg=None,
        bold=style.bold,
        ctx=ctx,
    )
    fg_q, bold_q = _quantize_tty_color(
        style.fg,
        is_fg=True,
        bg=bg_q,
        bold=style.bold,
        ctx=ctx,
    )
    if fg_q == style.fg and bg_q == style.bg and bold_q == style.bold:
        return style
    return dataclasses.replace(style, fg=fg_q, bg=bg_q, bold=bold_q)


def _resolve_theme_context(
    theme_mode: str,
    client_theme: str,
    client_colours_raw: str,
    client_termname: str,
    dark_values: collections.abc.Sequence[str],
    light_values: collections.abc.Sequence[str],
) -> _TmuxThemeContext:
    """Resolve ``tmux 3.8+`` theme slots and client TTY color depth."""
    c_str = client_colours_raw.strip()
    if not c_str:
        return _DEFAULT_THEME_CTX
    c_colours = _parse_ascii_uint(c_str, max_val=_TMUX_UINT_MAX)
    if c_colours is None:
        return _DEFAULT_THEME_CTX

    rgb_capable = c_colours >= 16_777_216
    term_low = client_termname.strip().lower()
    if c_colours >= 256 or "256color" in term_low or "direct" in term_low:
        tty_colours = 256
    else:
        tty_colours = c_colours

    mode = theme_mode.strip().lower()
    if not mode or mode == "terminal":
        return _TmuxThemeContext(
            theme_colors=_DEFAULT_THEME_COLORS,
            rgb_capable=rgb_capable,
            tty_colours=tty_colours,
        )

    use_light = mode == "light" or (
        mode == "detect" and client_theme.strip().lower() == "light"
    )
    raw_slots = light_values if use_light else dark_values
    resolved: dict[str, Color] = dict(_DEFAULT_THEME_COLORS)
    for idx, (slot_name, _, fallback_ansi) in enumerate(_THEME_SLOTS):
        if idx >= len(raw_slots):
            break
        val = raw_slots[idx].strip()
        if not val:
            resolved[slot_name] = fallback_ansi
            continue
        parsed = _parse_tmux_color(val)
        if parsed in (_ColorKind.DEFAULT, _ColorKind.TERMINAL):
            resolved[slot_name] = None
        elif isinstance(parsed, _ColorKind):
            resolved[slot_name] = fallback_ansi
        else:
            resolved[slot_name] = parsed

    return _TmuxThemeContext(
        theme_colors=types.MappingProxyType(resolved),
        rgb_capable=rgb_capable,
        tty_colours=tty_colours,
    )


@dataclass(slots=True)
class _FormatStyleState:
    style: Style = DEFAULT_STYLE
    hyperlink: Hyperlink | None = None
    acs: bool = False
    noattr: bool = False
    ignore: bool = False
    align: str = "default"
    default_action: str = ""
    has_fill: bool = False
    fill: Color = None


def _apply_attr_name(
    st: _FormatStyleState,
    name: str,
    *,
    enable: bool,
) -> bool:
    low = name.lower()
    if low == "acs":
        st.acs = enable
        return True
    if low in ("bright", "bold"):
        st.style = dataclasses.replace(st.style, bold=enable)
        return True
    if low == "dim":
        st.style = dataclasses.replace(st.style, dim=enable)
        return True
    if low in ("italics", "italic"):
        st.style = dataclasses.replace(st.style, italic=enable)
        return True
    if low == "blink":
        st.style = dataclasses.replace(st.style, blink=enable)
        return True
    if low == "reverse":
        st.style = dataclasses.replace(st.style, reverse=enable)
        return True
    if low == "hidden":
        st.style = dataclasses.replace(st.style, hidden=enable)
        return True
    if low == "strikethrough":
        st.style = dataclasses.replace(st.style, strikethrough=enable)
        return True
    if low == "overline":
        st.style = dataclasses.replace(st.style, overline=enable)
        return True
    ul_map = {
        "underscore": UnderlineStyle.SINGLE,
        "double-underscore": UnderlineStyle.DOUBLE,
        "curly-underscore": UnderlineStyle.CURLY,
        "dotted-underscore": UnderlineStyle.DOTTED,
        "dashed-underscore": UnderlineStyle.DASHED,
    }
    target_ul = ul_map.get(low)
    if target_ul is not None:
        if enable:
            st.style = dataclasses.replace(st.style, underline=target_ul)
        elif st.style.underline == target_ul:
            st.style = dataclasses.replace(st.style, underline=UnderlineStyle.NONE)
        return True
    return False


def _validate_range_spec(spec: str) -> bool:
    head, sep, arg = spec.partition("|")
    kind = head.lower()
    if kind in ("left", "right"):
        return not sep
    if kind == "control":
        return bool(sep) and _parse_ascii_uint(arg, max_val=9) is not None
    if kind == "pane":
        return (
            bool(sep)
            and arg.startswith("%")
            and _parse_ascii_uint(arg[1:], max_val=_TMUX_UINT_MAX) is not None
        )
    if kind == "window":
        return bool(sep) and _parse_ascii_uint(arg, max_val=_TMUX_UINT_MAX) is not None
    if kind == "session":
        return (
            bool(sep)
            and arg.startswith("$")
            and _parse_ascii_uint(arg[1:], max_val=_TMUX_UINT_MAX) is not None
        )
    if kind == "user":
        return bool(sep) and bool(arg)
    return False


def _restore_format_state(dst: _FormatStyleState, saved: _FormatStyleState) -> None:
    dst.style = saved.style
    dst.hyperlink = saved.hyperlink
    dst.acs = saved.acs
    dst.noattr = saved.noattr
    dst.ignore = saved.ignore
    dst.align = saved.align
    dst.default_action = saved.default_action
    dst.has_fill = saved.has_fill
    dst.fill = saved.fill


def _parse_style_into(
    st: _FormatStyleState,
    base: Style,
    spec: str,
    *,
    ctx: _TmuxThemeContext = _DEFAULT_THEME_CTX,
) -> bool:
    """Apply ``tmux`` ``style_parse`` (*spec*) transactionally onto *st*."""
    trimmed = spec.strip(" ,\n")
    if not trimmed:
        return True
    saved = dataclasses.replace(st)
    for tok in _STYLE_DELIM_RE.split(trimmed):
        if not tok:
            continue
        low = tok.lower()
        if low == "default":
            st.style = base
            st.hyperlink = None
            st.acs = False
            st.noattr = False
        elif low == "none":
            st.style = Style(
                fg=st.style.fg,
                bg=st.style.bg,
                underline_color=st.style.underline_color,
            )
            st.acs = False
            st.noattr = False
        elif low == "ignore":
            st.ignore = True
        elif low == "noignore":
            st.ignore = False
        elif low in ("push-default", "pop-default", "set-default"):
            st.default_action = low
        elif low in ("nolist", "norange"):
            continue
        elif low.startswith("list="):
            if low[5:] not in ("on", "focus", "left-marker", "right-marker"):
                _restore_format_state(st, saved)
                return False
        elif len(tok) > 6 and low.startswith("range="):
            if not _validate_range_spec(tok[6:]):
                _restore_format_state(st, saved)
                return False
        elif low == "noalign":
            st.align = "default"
        elif len(tok) > 6 and low.startswith("align="):
            al_val = low[6:]
            if al_val == "center":
                al_val = "centre"
            if al_val not in ("left", "centre", "right", "absolute-centre"):
                _restore_format_state(st, saved)
                return False
            st.align = al_val
        elif len(tok) > 5 and low.startswith("fill="):
            col_res = _parse_tmux_color(tok[5:], theme_colors=ctx.theme_colors)
            if col_res is _ColorKind.INVALID:
                _restore_format_state(st, saved)
                return False
            # style.c + format-draw.c: fill=default (8) is a no-op; fill=terminal
            # (9) clears the status line background to None.
            if col_res is _ColorKind.TERMINAL:
                st.has_fill = True
                st.fill = None
            elif not isinstance(col_res, _ColorKind):
                fill_q, _ = _quantize_tty_color(
                    col_res,
                    is_fg=False,
                    bg=None,
                    bold=False,
                    ctx=ctx,
                )
                st.has_fill = True
                st.fill = fill_q
        elif len(tok) > 4 and low.startswith("dim="):
            if _parse_ascii_uint(tok[4:].removesuffix("%"), max_val=100) is None:
                _restore_format_state(st, saved)
                return False
        elif len(tok) > 6 and low.startswith("width="):
            wval = tok[6:]
            ok_w = (
                _parse_ascii_uint(wval[:-1], max_val=100) is not None
                if wval.endswith("%")
                else _parse_ascii_uint(wval, max_val=_TMUX_UINT_MAX) is not None
            )
            if not ok_w:
                _restore_format_state(st, saved)
                return False
        elif len(tok) > 4 and low.startswith("pad="):
            if _parse_ascii_uint(tok[4:], max_val=_TMUX_UINT_MAX) is None:
                _restore_format_state(st, saved)
                return False
        elif len(tok) > 3 and low.startswith(("fg=", "bg=", "us=")):
            col_res = _parse_tmux_color(tok[3:], theme_colors=ctx.theme_colors)
            if col_res is _ColorKind.INVALID:
                _restore_format_state(st, saved)
                return False
            prefix = low[:2]
            if prefix == "fg":
                eff_c = (
                    base.fg
                    if col_res is _ColorKind.DEFAULT
                    else (None if col_res is _ColorKind.TERMINAL else col_res)
                )
                st.style = dataclasses.replace(st.style, fg=eff_c)
            elif prefix == "bg":
                eff_c = (
                    base.bg
                    if col_res is _ColorKind.DEFAULT
                    else (None if col_res is _ColorKind.TERMINAL else col_res)
                )
                st.style = dataclasses.replace(st.style, bg=eff_c)
            else:
                eff_c = (
                    base.underline_color
                    if col_res is _ColorKind.DEFAULT
                    else (None if col_res is _ColorKind.TERMINAL else col_res)
                )
                st.style = dataclasses.replace(st.style, underline_color=eff_c)
        elif low == "nolink":
            st.hyperlink = None
        elif low == "noattr":
            st.noattr = True
        elif low.startswith("link="):
            uri = tok[5:]
            st.hyperlink = Hyperlink(uri=uri, id=uri) if uri else None
        elif low.startswith("no") and len(low) > 2 and "|" not in low:
            if not _apply_attr_name(st, low[2:], enable=False):
                _restore_format_state(st, saved)
                return False
        else:
            sub_parts = tok.split("|")
            if any(not p for p in sub_parts):
                _restore_format_state(st, saved)
                return False
            ok = True
            for sub in sub_parts:
                if sub.lower() in ("default", "none"):
                    continue
                if not _apply_attr_name(st, sub, enable=True):
                    ok = False
                    break
            if not ok:
                _restore_format_state(st, saved)
                return False
    st.style = _quantize_tty_style(st.style, ctx)
    return True


def _parse_tmux_style(
    spec: str,
    *,
    base: Style = DEFAULT_STYLE,
    ctx: _TmuxThemeContext = _DEFAULT_THEME_CTX,
) -> Style:
    """Parse a ``tmux`` style string into a :class:`~libvt.style.Style`."""
    st = _FormatStyleState(style=base)
    _parse_style_into(st, base, spec, ctx=ctx)
    return st.style


def _skip_format_bracket(text: str, start: int) -> int:
    """Locate closing ``]`` from *start* matching ``tmux`` ``format_skip1``."""
    depth = 0
    idx = start
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch == "#" and idx + 1 < n:
            nxt = text[idx + 1]
            if nxt == "{":
                depth += 1
            if nxt in ",#{}:":
                idx += 2
                continue
        if ch == "}" and depth > 0:
            depth -= 1
        if ch == "]" and depth == 0:
            return idx
        idx += 1
    return -1


def _draw_tmux_format_line(
    dst: Screen,
    available: int,
    base_style: Style,
    expanded: str,
    *,
    ctx: _TmuxThemeContext = _DEFAULT_THEME_CTX,
    profile: Profile = TMUX_PROFILE,
) -> None:
    """Render expanded ``pane-border-format`` onto 1-row *dst* (``format-draw.c``)."""
    if available <= 0 or not expanded:
        return

    cap = max(available, display_width(expanded, profile=profile) + 8, 1)
    sections: dict[str, Screen] = {}
    widths: dict[str, int] = {
        "left": 0,
        "centre": 0,
        "right": 0,
        "absolute-centre": 0,
    }
    base_default = base_style
    cur_default = base_style
    st = _FormatStyleState(style=cur_default)
    current = "left"
    has_fill = False
    fill_color: Color = None

    def _emit_chunk(raw_txt: str) -> None:
        if not raw_txt:
            return
        cleaned = "".join(ch for ch in raw_txt if ord(ch) >= 0x20 and ord(ch) != 0x7F)
        if not cleaned:
            return
        mapped = cleaned.translate(_DEC_SPECIAL_GRAPHICS) if st.acs else cleaned
        scr = sections.get(current)
        if scr is None:
            scr = Screen(rows=1, cols=cap, scrollback=0, profile=profile)
            sections[current] = scr
        w = scr.put_text(
            0,
            widths[current],
            mapped,
            style=st.style,
            hyperlink=st.hyperlink,
            profile=profile,
        )
        widths[current] += w

    idx = 0
    n = len(expanded)
    while idx < n:
        if expanded[idx] == "#":
            h_end = idx
            while h_end < n and expanded[h_end] == "#":
                h_end += 1
            h_count = h_end - idx
            if h_count == 1:
                if h_end < n and expanded[h_end] == "[" and not st.ignore:
                    close_idx = _skip_format_bracket(expanded, h_end + 1)
                    if close_idx < 0:
                        break
                    prev_style = st.style
                    st.default_action = ""
                    st.has_fill = False
                    if _parse_style_into(
                        st,
                        cur_default,
                        expanded[h_end + 1 : close_idx],
                        ctx=ctx,
                    ):
                        if st.has_fill:
                            has_fill = True
                            fill_color = st.fill
                        if st.default_action == "push-default":
                            cur_default = prev_style
                            st.default_action = ""
                        elif st.default_action == "pop-default":
                            cur_default = base_default
                            st.default_action = ""
                        elif st.default_action == "set-default":
                            base_default = prev_style
                            cur_default = prev_style
                            st.default_action = ""
                        current = "left" if st.align == "default" else st.align
                    idx = close_idx + 1
                    continue
                _emit_chunk("#")
                idx += 1
                continue

            even = (h_count % 2) == 0
            if h_end == n or expanded[h_end] != "[":
                cnt = (h_count // 2) if even else (h_count // 2 + 1)
                _emit_chunk("#" * cnt)
                idx = h_end
                continue
            if even:
                idx = h_end + 1
                if not st.ignore:
                    _emit_chunk(("#" * (h_count // 2)) + "[")
                continue
            idx = h_end - 1
            if not st.ignore:
                _emit_chunk("#" * (h_count // 2))
            continue

        nxt_hash = expanded.find("#", idx)
        if nxt_hash < 0:
            _emit_chunk(expanded[idx:])
            break
        _emit_chunk(expanded[idx:nxt_hash])
        idx = nxt_hash

    if has_fill:
        dst.put_text(
            0,
            0,
            " " * available,
            style=Style(bg=fill_color),
            profile=profile,
        )

    orig_centre = widths["centre"]
    orig_right = widths["right"]
    w_left = widths["left"]
    w_centre = orig_centre
    w_right = orig_right
    w_abs = min(widths["absolute-centre"], available)

    while w_left + w_centre + w_right > available:
        if w_centre > 0:
            w_centre -= 1
        elif w_right > 0:
            w_right -= 1
        else:
            w_left -= 1

    if w_left > 0 and "left" in sections:
        dst.blit(
            sections["left"],
            top=0,
            left=0,
            src_top=0,
            src_left=0,
            rows=1,
            cols=w_left,
        )
    if w_right > 0 and "right" in sections:
        dst.blit(
            sections["right"],
            top=0,
            left=available - w_right,
            src_top=0,
            src_left=orig_right - w_right,
            rows=1,
            cols=w_right,
        )
    if w_centre > 0 and "centre" in sections:
        centre_dst = w_left + ((available - w_right) - w_left) // 2 - w_centre // 2
        centre_src = orig_centre // 2 - w_centre // 2
        dst.blit(
            sections["centre"],
            top=0,
            left=centre_dst,
            src_top=0,
            src_left=centre_src,
            rows=1,
            cols=w_centre,
        )
    if w_abs > 0 and "absolute-centre" in sections:
        dst.blit(
            sections["absolute-centre"],
            top=0,
            left=(available - w_abs) // 2,
            src_top=0,
            src_left=0,
            rows=1,
            cols=w_abs,
        )


def _mask_to_cell_type(mask: int) -> int:
    if mask == (_BORDER_L | _BORDER_R | _BORDER_U | _BORDER_D):
        return _CELL_LRUD
    if mask == (_BORDER_L | _BORDER_R | _BORDER_U):
        return _CELL_LRU
    if mask == (_BORDER_L | _BORDER_R | _BORDER_D):
        return _CELL_LRD
    if mask in (_BORDER_L | _BORDER_R, _BORDER_L, _BORDER_R):
        return _CELL_LR
    if mask == (_BORDER_L | _BORDER_U | _BORDER_D):
        return _CELL_ULD
    if mask == (_BORDER_L | _BORDER_U):
        return _CELL_LU
    if mask == (_BORDER_L | _BORDER_D):
        return _CELL_LD
    if mask == (_BORDER_R | _BORDER_U | _BORDER_D):
        return _CELL_URD
    if mask == (_BORDER_R | _BORDER_U):
        return _CELL_RU
    if mask == (_BORDER_R | _BORDER_D):
        return _CELL_RD
    if mask in (_BORDER_U | _BORDER_D, _BORDER_U, _BORDER_D):
        return _CELL_UD
    return _CELL_NONE


def _border_glyph(
    border_lines: str,
    cell_type: int,
    owner: TmuxWindowPane | None,
) -> str:
    mode = border_lines.strip().lower()
    if mode == "number":
        if cell_type == _CELL_NONE:
            return _SINGLE_BORDERS[_CELL_NONE]
        if owner is not None:
            return str(owner.index % 10)
        return "*"
    if mode == "double":
        return _DOUBLE_BORDERS[cell_type]
    if mode == "heavy":
        return _HEAVY_BORDERS[cell_type]
    if mode == "simple":
        return _SIMPLE_BORDERS[cell_type]
    if mode in ("spaces", "none"):
        return " "
    return _SINGLE_BORDERS[cell_type]


@dataclass(frozen=True, slots=True)
class TmuxWindowPane:
    """Geometry and border styling metadata for one pane inside a ``tmux`` window.

    Attributes
    ----------
    pane_id : str
        ``tmux`` pane identifier (e.g. ``"%0"``).
    left : int
        Zero-based left column offset inside the window (``#{pane_left}``).
    top : int
        Zero-based top row offset inside the window (``#{pane_top}``).
    width : int
        Pane width in columns (``#{pane_width}``).
    height : int
        Pane height in rows (``#{pane_height}``).
    active : bool
        ``True`` when this pane is the window's active pane (``#{pane_active}``).
    index : int
        Pane index inside the window (``#{pane_index}``).
    marked : bool
        ``True`` when this pane carries the ``tmux`` marked flag.
    floating : bool
        ``True`` when this pane floats above tiled panes (``tmux >= 3.8``).
    border_lines : str | None
        Optional per-pane ``pane-border-lines`` override for floating panes;
        ``None`` inherits :attr:`TmuxWindowLayout.border_lines`.
    border_status : str | None
        Optional per-pane ``pane-border-status`` override for floating panes;
        ``None`` inherits :attr:`TmuxWindowLayout.border_status`.
    border_style : str
        Expanded ``#{E:pane-border-style}`` string for inactive borders.
    active_border_style : str
        Expanded ``#{E:pane-active-border-style}`` string for active borders.
    border_format : str | None
        Expanded ``#{E:pane-border-format}`` string; ``None`` synthesizes the
        default ``tmux`` index + title format when ``pane-border-status`` is on.
    """

    pane_id: str
    left: int = 0
    top: int = 0
    width: int = 80
    height: int = 24
    active: bool = False
    index: int = 0
    marked: bool = False
    floating: bool = False
    border_lines: str | None = None
    border_status: str | None = None
    border_style: str = "fg=themelightgrey"
    active_border_style: str = "fg=themegreen"
    border_format: str | None = None

    @classmethod
    def from_format_line(cls, line: str) -> TmuxWindowPane:
        r"""Parse one line emitted by ``list-panes -F TMUX_WINDOW_PANE_FORMAT``.

        Parameters
        ----------
        line : str
            Single tab-separated line emitted by :data:`TMUX_WINDOW_PANE_FORMAT`.

        Returns
        -------
        TmuxWindowPane
            Parsed pane geometry and border style record.

        Raises
        ------
        ValueError
            If the leading ``pane_id`` field does not start with ``"%"``.

        Examples
        --------
        >>> from libvt.contrib.tmux.window import TmuxWindowPane
        >>> p = TmuxWindowPane.from_format_line(
        ...     "%1\t1\t11\t0\t9\t6\t1\t0\t0\tsingle\toff\tfg=white\tfg=green\t1"
        ... )
        >>> (p.pane_id, p.left, p.width, p.active, p.border_format)
        ('%1', 11, 9, True, '1')
        """
        parts = line.rstrip("\r\n").split("\t", 13)
        if len(parts) < 14:
            parts.extend([""] * (14 - len(parts)))
        pane_id = parts[0].strip()
        if not pane_id.startswith("%"):
            msg = f"invalid tmux pane_id {pane_id[:32]!r}"
            raise ValueError(msg)
        return cls(
            pane_id=pane_id,
            index=max(0, _opt_int(parts[1], 0)),
            left=_opt_int(parts[2], 0),
            top=_opt_int(parts[3], 0),
            width=min(_TMUX_MAX_DIM, max(1, _opt_int(parts[4], 80))),
            height=min(_TMUX_MAX_DIM, max(1, _opt_int(parts[5], 24))),
            active=_opt_bool(parts[6]),
            marked=_opt_bool(parts[7]),
            floating=_opt_bool(parts[8]),
            border_lines=parts[9].strip() or None,
            border_status=parts[10].strip() or None,
            border_style=parts[11].strip() or "default",
            active_border_style=parts[12].strip() or "default",
            border_format=parts[13],
        )


@dataclass(frozen=True, slots=True)
class TmuxWindowLayout:
    """Window geometry, border options, and pane descriptors for a ``tmux`` window.

    Attributes
    ----------
    window_id : str
        ``tmux`` window identifier (e.g. ``"@0"``).
    width : int
        Window width in columns (``#{window_width}``).
    height : int
        Window height in rows (``#{window_height}``).
    zoomed : bool
        ``True`` when ``#{window_zoomed_flag}`` is active.
    window_layout : str
        Raw ``#{window_layout}`` descriptor (V1 checksum string or V2 JSON).
    border_lines : str
        Window ``pane-border-lines`` setting (``"single"``, ``"double"``,
        ``"heavy"``, ``"simple"``, ``"number"``, ``"spaces"``, or ``"none"``).
    border_status : str
        Window ``pane-border-status`` setting (``"off"``, ``"top"``, or
        ``"bottom"``).
    border_indicators : str
        Window ``pane-border-indicators`` setting (``"off"``, ``"colour"``,
        ``"arrows"``, or ``"both"``).
    border_style : str
        Window fallback ``#{E:pane-border-style}`` string.
    panes : tuple[TmuxWindowPane, ...]
        Ordered panes belonging to this window.
    """

    window_id: str = "@0"
    width: int = 80
    height: int = 24
    zoomed: bool = False
    window_layout: str = ""
    border_lines: str = "single"
    border_status: str = "off"
    border_indicators: str = "colour"
    border_style: str = "fg=themelightgrey"
    panes: tuple[TmuxWindowPane, ...] = ()
    _theme_ctx: _TmuxThemeContext = field(
        default=_DEFAULT_THEME_CTX,
        repr=False,
        compare=False,
    )

    @property
    def cols(self) -> int:
        """Return window width in columns."""
        return self.width

    @property
    def rows(self) -> int:
        """Return window height in rows."""
        return self.height

    @property
    def active_pane(self) -> TmuxWindowPane | None:
        """Return the active :class:`TmuxWindowPane`, or the first pane if none."""
        for p in self.panes:
            if p.active:
                return p
        return self.panes[0] if self.panes else None

    @classmethod
    def from_format_lines(
        cls,
        window_line: str,
        pane_lines: collections.abc.Sequence[str],
    ) -> TmuxWindowLayout:
        r"""Parse ``TMUX_WINDOW_METADATA_FORMAT`` and ``TMUX_WINDOW_PANE_FORMAT`` lines.

        Parameters
        ----------
        window_line : str
            Tab-separated window metadata line emitted by
            :data:`TMUX_WINDOW_METADATA_FORMAT`.
        pane_lines : Sequence[str]
            Per-pane lines emitted by :data:`TMUX_WINDOW_PANE_FORMAT`.

        Returns
        -------
        TmuxWindowLayout
            Parsed window geometry, border options, theme state, and panes.

        Examples
        --------
        >>> from libvt.contrib.tmux.window import TmuxWindowLayout
        >>> win = TmuxWindowLayout.from_format_lines(
        ...     "@0\t20\t6\t0\tsingle\toff\tcolour\tfg=white\t",
        ...     ["%0\t0\t0\t0\t20\t6\t1\t0\t0\tsingle\toff\tfg=white\tfg=green\t0"],
        ... )
        >>> (win.window_id, win.width, win.height, len(win.panes))
        ('@0', 20, 6, 1)
        """
        n_slots = len(_THEME_SLOTS)
        expected = 13 + 2 * n_slots
        parts = window_line.rstrip("\r\n").split("\t", expected - 1)
        if len(parts) < expected:
            parts.extend([""] * (expected - len(parts)))

        theme_ctx = _resolve_theme_context(
            parts[9],
            parts[10],
            parts[11],
            parts[12],
            parts[13 : 13 + n_slots],
            parts[13 + n_slots : 13 + 2 * n_slots],
        )
        return cls(
            window_id=parts[0].strip() or "@0",
            width=min(_TMUX_MAX_DIM, max(1, _opt_int(parts[1], 80))),
            height=min(_TMUX_MAX_DIM, max(1, _opt_int(parts[2], 24))),
            zoomed=_opt_bool(parts[3]),
            border_lines=parts[4].strip() or "single",
            border_status=parts[5].strip() or "off",
            border_indicators=parts[6].strip() or "colour",
            border_style=parts[7].strip() or "default",
            window_layout=parts[8].strip(),
            panes=tuple(
                TmuxWindowPane.from_format_line(ln) for ln in pane_lines if ln.strip()
            ),
            _theme_ctx=theme_ctx,
        )


def parse_tmux_window_layout(
    window_layout: str,
    *,
    window_id: str = "@0",
    width: int | None = None,
    height: int | None = None,
    zoomed: bool = False,
    border_lines: str = "single",
    border_status: str = "off",
    border_indicators: str = "colour",
    border_style: str = "fg=themelightgrey",
    active_pane_id: str | None = None,
) -> TmuxWindowLayout:
    r"""Parse a ``tmux`` ``#{window_layout}`` descriptor into :class:`TmuxWindowLayout`.

    Accepts both ``tmux >= 3.8`` V2 JSON layouts (``{"V":2,"L":{...}}``) and
    legacy V1 checksum tree strings (``"b25f,20x6,0,0{10x6,0,0,0,9x6,11,0,1}"``),
    allowing callers such as ``libtmux`` that already hold ``window_layout`` to
    build a single-invocation :func:`build_tmux_window_capture_command` with
    ``include_layout=True`` or composite pane handles directly.

    Parameters
    ----------
    window_layout : str
        Raw ``#{window_layout}`` or ``#{window_visible_layout}`` string.
    window_id : str, default "@0"
        ``tmux`` window identifier stored on the returned layout.
    width : int | None, optional
        Explicit window width override; inferred from root cell when ``None``.
    height : int | None, optional
        Explicit window height override; inferred from root cell when ``None``.
    zoomed : bool, default False
        Whether the window is currently zoomed.
    border_lines : str, default "single"
        Window ``pane-border-lines`` setting.
    border_status : str, default "off"
        Window ``pane-border-status`` setting.
    border_indicators : str, default "colour"
        Window ``pane-border-indicators`` setting.
    border_style : str, default "fg=themelightgrey"
        Window fallback ``pane-border-style``.
    active_pane_id : str | None, optional
        Explicit active ``pane_id`` (used for V1 strings which omit active flags).

    Returns
    -------
    TmuxWindowLayout
        Parsed window dimensions and :class:`TmuxWindowPane` geometries.

    Raises
    ------
    ValueError
        If *window_layout* is empty or malformed.

    References
    ----------
    - `tmux/tmux layout-custom.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/layout-custom.c#L31-L58>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.window import parse_tmux_window_layout
    >>> v1 = parse_tmux_window_layout(
    ...     "b25f,20x6,0,0{10x6,0,0,0,9x6,11,0,1}", active_pane_id="%1"
    ... )
    >>> (v1.width, v1.height, [p.pane_id for p in v1.panes], v1.active_pane.pane_id)
    (20, 6, ['%0', '%1'], '%1')
    >>> v2 = parse_tmux_window_layout(
    ...     '{"V":2,"L":{"t":"h","w":20,"h":6,"x":0,"y":0,"c":['
    ...     '{"t":"p","w":10,"h":6,"x":0,"y":0,"i":0,"I":"%0"},'
    ...     '{"t":"p","w":9,"h":6,"x":11,"y":0,"a":true,"i":1,"I":"%1"}]}}'
    ... )
    >>> (v2.width, v2.height, v2.panes[1].left, v2.panes[1].active)
    (20, 6, 11, True)
    """
    raw = window_layout.strip()
    if not raw:
        msg = "empty tmux window_layout"
        raise ValueError(msg)

    if raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            msg = f"invalid JSON tmux window_layout: {raw[:64]!r}"
            raise ValueError(msg) from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("L"), dict):
            msg = f"invalid V2 tmux window_layout root: {raw[:64]!r}"
            raise ValueError(msg)
        root = doc["L"]
        root_w = int(root.get("w", 80))
        root_h = int(root.get("h", 24))
        tiled_items: list[tuple[int, TmuxWindowPane]] = []
        float_items: list[tuple[int, TmuxWindowPane]] = []

        def _walk_v2(node: dict[str, object]) -> None:
            ntype = node.get("t")
            if ntype == "p":
                pid_raw = node.get("I")
                idx_raw = node.get("i", len(tiled_items) + len(float_items))
                idx_val = int(idx_raw) if isinstance(idx_raw, int) else 0
                pid = (
                    pid_raw
                    if isinstance(pid_raw, str) and pid_raw.startswith("%")
                    else f"%{idx_val}"
                )
                raw_w = node.get("w")
                raw_h = node.get("h")
                raw_x = node.get("x")
                raw_y = node.get("y")
                w_val = raw_w if isinstance(raw_w, int) else 80
                h_val = raw_h if isinstance(raw_h, int) else 24
                x_val = raw_x if isinstance(raw_x, int) else 0
                y_val = raw_y if isinstance(raw_y, int) else 0
                z_raw = node.get("z")
                is_float = isinstance(z_raw, int)
                is_act = (
                    (pid == active_pane_id)
                    if active_pane_id is not None
                    else bool(node.get("a", False))
                )
                wp = TmuxWindowPane(
                    pane_id=pid,
                    left=x_val,
                    top=y_val,
                    width=min(_TMUX_MAX_DIM, max(1, w_val)),
                    height=min(_TMUX_MAX_DIM, max(1, h_val)),
                    active=is_act,
                    index=max(0, idx_val),
                    floating=is_float,
                    border_style=border_style,
                )
                if is_float and isinstance(z_raw, int):
                    float_items.append((z_raw, wp))
                else:
                    tiled_items.append((idx_val, wp))
                return
            children = node.get("c")
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        _walk_v2(child)

        _walk_v2(root)
        if not tiled_items and not float_items:
            msg = f"tmux V2 window_layout contains no panes: {raw[:64]!r}"
            raise ValueError(msg)
        tiled_items.sort(key=lambda item: item[0])
        # z=0 is topmost in tmux; place z=0 first so reversed(floating_panes)
        # composites higher z (backmost) first and z=0 last (frontmost).
        float_items.sort(key=lambda item: item[0])
        panes_out = (*(wp for _, wp in tiled_items), *(wp for _, wp in float_items))
        eff_h_default = (
            root_h + 1 if border_status.strip().lower() in ("top", "bottom") else root_h
        )
        return TmuxWindowLayout(
            window_id=window_id,
            width=min(_TMUX_MAX_DIM, max(1, root_w if width is None else width)),
            height=min(
                _TMUX_MAX_DIM, max(1, eff_h_default if height is None else height)
            ),
            zoomed=zoomed,
            window_layout=raw,
            border_lines=border_lines,
            border_status=border_status,
            border_indicators=border_indicators,
            border_style=border_style,
            panes=panes_out,
        )

    m_root = _V1_ROOT_RE.match(raw)
    leaves = list(_V1_LEAF_RE.finditer(raw))
    if m_root is None or not leaves:
        msg = f"invalid V1 tmux window_layout: {raw[:64]!r}"
        raise ValueError(msg)
    root_w = int(m_root.group("w"))
    root_h = int(m_root.group("h"))
    v1_panes: list[TmuxWindowPane] = []
    for idx, m in enumerate(leaves):
        pid = f"%{m.group('id')}"
        is_act = (pid == active_pane_id) if active_pane_id is not None else (idx == 0)
        v1_panes.append(
            TmuxWindowPane(
                pane_id=pid,
                left=int(m.group("x")),
                top=int(m.group("y")),
                width=min(_TMUX_MAX_DIM, max(1, int(m.group("w")))),
                height=min(_TMUX_MAX_DIM, max(1, int(m.group("h")))),
                active=is_act,
                index=idx,
                border_style=border_style,
            )
        )
    eff_h_default = (
        root_h + 1 if border_status.strip().lower() in ("top", "bottom") else root_h
    )
    return TmuxWindowLayout(
        window_id=window_id,
        width=min(_TMUX_MAX_DIM, max(1, root_w if width is None else width)),
        height=min(_TMUX_MAX_DIM, max(1, eff_h_default if height is None else height)),
        zoomed=zoomed,
        window_layout=raw,
        border_lines=border_lines,
        border_status=border_status,
        border_indicators=border_indicators,
        border_style=border_style,
        panes=tuple(v1_panes),
    )


class _SupportsPaneTerminal(t.Protocol):
    @property
    def terminal(self) -> Terminal | None: ...


class _SupportsPaneSnapshotProperty(t.Protocol):
    @property
    def snapshot(self) -> Snapshot: ...


class _SupportsPaneSnapshotMethod(t.Protocol):
    def snapshot(self) -> Snapshot: ...


#: Pane state handles accepted by :func:`composite_tmux_window`.
type TmuxPaneSource = (
    Snapshot
    | Screen
    | Terminal
    | TmuxCaptureResult
    | _SupportsPaneTerminal
    | _SupportsPaneSnapshotProperty
    | _SupportsPaneSnapshotMethod
)


def _resolve_pane_snapshot(source: TmuxPaneSource) -> Snapshot | None:
    if isinstance(source, Snapshot):
        return source
    if isinstance(source, Terminal):
        return source.committed
    if isinstance(source, TmuxCaptureResult):
        return source.snapshot
    if isinstance(source, Screen):
        return source.snapshot(modes=_DEFAULT_BASELINE_MODES)
    term_attr = getattr(source, "terminal", None)
    if isinstance(term_attr, Terminal):
        return term_attr.committed
    if (
        term_attr is None
        and hasattr(source, "terminal")
        and not hasattr(source, "snapshot")
    ):
        return None
    snap_attr = getattr(source, "snapshot", None)
    if isinstance(snap_attr, Snapshot):
        return snap_attr
    if callable(snap_attr):
        res = snap_attr()
        if isinstance(res, Snapshot):
            return res
    msg = (
        "pane source must be Snapshot, Screen, Terminal, TmuxCaptureResult, or "
        f"handle exposing .terminal / .snapshot, got {type(source).__name__}"
    )
    raise TypeError(msg)


@dataclass(slots=True)
class _PaneCell:
    wp: TmuxWindowPane
    py: int


@dataclass(slots=True)
class _BorderCell:
    mask: int = 0
    top_wp: TmuxWindowPane | None = None
    bottom_wp: TmuxWindowPane | None = None
    left_wp: TmuxWindowPane | None = None
    right_wp: TmuxWindowPane | None = None
    style_wp: TmuxWindowPane | None = None
    is_arrow: bool = False

    def has_pane(self, wp: TmuxWindowPane) -> bool:
        return wp in (self.top_wp, self.bottom_wp, self.left_wp, self.right_wp)


@dataclass(slots=True)
class _StatusCell:
    wp: TmuxWindowPane
    offset: int
    cell_type: int


def _detect_two_pane_split_type(layout: TmuxWindowLayout) -> str | None:
    """Return ``'leftright'`` or ``'topbottom'`` for 2-pane tiled windows."""
    tiled = [p for p in layout.panes if not p.floating]
    if len(tiled) != 2:
        return None
    raw = layout.window_layout.strip()
    if raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            root = doc.get("L")
            if isinstance(root, dict):
                children = root.get("c")
                if not isinstance(children, list):
                    return None
                tiled_children = [
                    ch for ch in children if isinstance(ch, dict) and "z" not in ch
                ]
                if len(tiled_children) != 2 or not all(
                    ch.get("t") == "p" for ch in tiled_children
                ):
                    return None
                node_type = root.get("t")
                if node_type == "h":
                    return "leftright"
                if node_type == "v":
                    return "topbottom"
            return None
    elif raw:
        b_idx = raw.find("{")
        s_idx = raw.find("[")
        if b_idx >= 0 and (s_idx < 0 or b_idx < s_idx):
            return "leftright"
        if s_idx >= 0 and (b_idx < 0 or s_idx < b_idx):
            return "topbottom"
        return None

    p0, p1 = tiled
    if p0.left != p1.left and p0.top == p1.top:
        return "leftright"
    if p0.top != p1.top and p0.left == p1.left:
        return "topbottom"
    return None


def _effective_pane_lines(layout: TmuxWindowLayout, wp: TmuxWindowPane) -> str:
    if wp.floating and wp.border_lines is not None:
        return wp.border_lines.strip().lower()
    return layout.border_lines.strip().lower()


def _effective_pane_status(layout: TmuxWindowLayout, wp: TmuxWindowPane) -> str:
    if not wp.floating:
        st = layout.border_status.strip().lower()
        return st if st in ("top", "bottom") else "off"
    if _effective_pane_lines(layout, wp) == "none":
        return "off"
    raw = (wp.border_status or layout.border_status).strip().lower()
    if raw in ("top", "top-floating"):
        return "top"
    if raw in ("bottom", "bottom-floating"):
        return "bottom"
    return "off"


def composite_tmux_window(
    layout: TmuxWindowLayout,
    panes: collections.abc.Mapping[str, TmuxPaneSource],
    *,
    tmux_version: tuple[int, int] | str = "3.8a",
    profile: Profile | None = None,
) -> Snapshot:
    r"""Composite a multi-pane ``tmux`` window into one immutable :class:`Snapshot`.

    Pure sans-I/O compositor built on :meth:`~libvt.screen.Screen.blit`,
    :meth:`~libvt.screen.Screen.put_text`, and
    :meth:`~libvt.screen.Screen.snapshot`, matching ``tmux``'s
    ``screen-redraw.c`` scene builder across perimeter ``L|R|U|D`` junctions,
    ``pane-border-lines``, two-pane half-colored active borders,
    ``pane-border-status`` format lines, ``theme`` color tables, full-width
    soft-wrap flags, zoomed windows, and active-pane cursor positioning.

    Parameters
    ----------
    layout : TmuxWindowLayout
        Window dimensions, border options, and pane geometry descriptors.
    panes : Mapping[str, TmuxPaneSource]
        Mapping from ``pane_id`` (e.g. ``"%0"``) to each pane's
        :class:`~libvt.snapshot.Snapshot`, :class:`~libvt.screen.Screen`,
        :class:`~libvt.terminal.Terminal`, :class:`TmuxCaptureResult`, or live
        :class:`~libvt.contrib.tmux.control.TmuxPaneSync` handle.
    tmux_version : tuple[int, int] | str, default "3.8a"
        Target ``tmux`` version governing right-edge ``pending_wrap`` cursor
        visibility (``tmux >= 3.7`` hides a ``pending_wrap`` cursor at the
        window right margin via ``screen_redraw_get_visible_ranges``, whereas
        ``tmux <= 3.6`` keeps it visible at ``cols - 1``).
    profile : Profile | None, default None
        Terminal compatibility profile for width calculations and the returned
        :class:`~libvt.snapshot.Snapshot`.

    Returns
    -------
    Snapshot
        Composited window snapshot with active-pane cursor and metadata.

    References
    ----------
    - `tmux/tmux screen-redraw.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/screen-redraw.c>`__
    - `tmux/tmux window-border.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/window-border.c>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.window import (
    ...     TmuxWindowLayout,
    ...     TmuxWindowPane,
    ...     composite_tmux_window,
    ... )
    >>> from libvt.terminal import Terminal
    >>> from libvt.testing import format_screen_box
    >>> left, right = Terminal(rows=2, cols=4), Terminal(rows=2, cols=4)
    >>> left.feed(b"LEFT")
    >>> right.feed(b"RGHT")
    >>> win_layout = TmuxWindowLayout(
    ...     width=9,
    ...     height=2,
    ...     panes=(
    ...         TmuxWindowPane("%0", left=0, top=0, width=4, height=2, index=0),
    ...         TmuxWindowPane(
    ...             "%1", left=5, top=0, width=4, height=2, active=True, index=1
    ...         ),
    ...     ),
    ... )
    >>> snap = composite_tmux_window(win_layout, {"%0": left, "%1": right})
    >>> print(format_screen_box(snap))
    ┌─────────┐
    │LEFT│RGHT│
    │    │    │
    └─────────┘
    """
    w_cols = min(_TMUX_MAX_DIM, max(1, layout.width))
    w_rows = min(_TMUX_MAX_DIM, max(1, layout.height))
    ver = parse_tmux_version(tmux_version)
    if profile is None:
        profile = tmux_profile(tmux_version)
    canvas = Screen(rows=w_rows, cols=w_cols, scrollback=0, profile=profile)
    theme_ctx = layout._theme_ctx

    resolved: dict[str, Snapshot] = {}
    for pid, src in panes.items():
        snap = _resolve_pane_snapshot(src)
        if snap is not None:
            resolved[pid] = snap

    total_gen = sum(s.generation for s in resolved.values())
    active_pane = layout.active_pane
    marked_pane = next((p for p in layout.panes if p.marked), None)

    if layout.zoomed:
        if active_pane is None:
            return canvas.snapshot(
                cursor=Cursor(row=0, col=0, visible=False),
                modes=_DEFAULT_BASELINE_MODES,
                generation=total_gen,
                profile=profile,
            )
        win_st = layout.border_status.strip().lower()
        if win_st == "top" and w_rows >= 2:
            z_pane = dataclasses.replace(
                active_pane,
                left=0,
                top=1,
                width=w_cols,
                height=w_rows - 1,
                active=True,
                floating=False,
            )
        elif win_st == "bottom" and w_rows >= 2:
            z_pane = dataclasses.replace(
                active_pane,
                left=0,
                top=0,
                width=w_cols,
                height=w_rows - 1,
                active=True,
                floating=False,
            )
        else:
            z_pane = dataclasses.replace(
                active_pane,
                left=0,
                top=0,
                width=w_cols,
                height=w_rows,
                active=True,
                floating=False,
            )
        eff_layout = dataclasses.replace(layout, zoomed=False, panes=(z_pane,))
        active_pane = z_pane
    else:
        eff_layout = layout

    # Match screen-redraw.c TAILQ_FOREACH_REVERSE(&w->z_index): tiled panes in
    # reverse order, then floating panes from back to front.
    tiled_panes = [p for p in eff_layout.panes if not p.floating]
    floating_panes = [p for p in eff_layout.panes if p.floating]
    scene_order = [*reversed(tiled_panes), *reversed(floating_panes)]

    scene: list[list[str | _PaneCell | _BorderCell | _StatusCell]] = [
        ["empty"] * w_cols for _ in range(w_rows)
    ]
    ind = eff_layout.border_indicators.strip().lower()

    def _mark_border_cell(
        wx: int,
        wy: int,
        wp: TmuxWindowPane,
        *,
        top_owner: bool,
        bottom_owner: bool,
        mask: int,
        floating: bool,
    ) -> None:
        if wx < 0 or wy < 0 or wx >= w_cols or wy >= w_rows:
            return
        cur_slot = scene[wy][wx]
        if not floating:
            if cur_slot == "empty":
                bcell = _BorderCell()
                scene[wy][wx] = bcell
            elif isinstance(cur_slot, _BorderCell):
                bcell = cur_slot
            else:
                return
        elif isinstance(cur_slot, _BorderCell) and cur_slot.has_pane(wp):
            bcell = cur_slot
        else:
            bcell = _BorderCell()
            scene[wy][wx] = bcell

        if top_owner:
            bcell.top_wp = wp
        if bottom_owner:
            bcell.bottom_wp = wp
        if mask & (_BORDER_U | _BORDER_D):
            if wx < wp.left:
                bcell.right_wp = wp
            elif wx >= wp.left + wp.width:
                bcell.left_wp = wp
        bcell.mask |= mask

    for wp in scene_order:
        py0 = max(0, -wp.top)
        py1 = min(wp.height, w_rows - wp.top)
        px0 = max(0, -wp.left)
        px1 = min(wp.width, w_cols - wp.left)
        for py in range(py0, py1):
            pcell = _PaneCell(wp=wp, py=py)
            row_slots = scene[wp.top + py]
            for px in range(px0, px1):
                row_slots[wp.left + px] = pcell

        p_lines = _effective_pane_lines(eff_layout, wp)
        if wp.floating and p_lines == "none":
            continue
        p_status = _effective_pane_status(eff_layout, wp)

        left = wp.left - 1
        right = wp.left + wp.width
        top = wp.top - 1
        bottom = wp.top + wp.height
        mark_left = left >= 0
        mark_top = top >= 0
        if wp.floating:
            mark_right = right < w_cols
            mark_bottom = bottom < w_rows
            left = max(0, left)
            right = min(w_cols - 1, right)
            top = max(0, top)
            bottom = min(w_rows - 1, bottom)
        else:
            mark_right = right <= w_cols
            mark_bottom = bottom <= w_rows
            if p_status == "top" and bottom < w_rows:
                mark_bottom = False
            elif p_status == "bottom":
                mark_top = False

        if mark_top:
            for wx in range(left, right + 1):
                mask = (_BORDER_L if wx > left else 0) | (
                    _BORDER_R if wx < right else 0
                )
                _mark_border_cell(
                    wx,
                    top,
                    wp,
                    top_owner=False,
                    bottom_owner=True,
                    mask=mask,
                    floating=wp.floating,
                )
        if mark_bottom:
            for wx in range(left, right + 1):
                mask = (_BORDER_L if wx > left else 0) | (
                    _BORDER_R if wx < right else 0
                )
                _mark_border_cell(
                    wx,
                    bottom,
                    wp,
                    top_owner=True,
                    bottom_owner=False,
                    mask=mask,
                    floating=wp.floating,
                )
        if mark_left:
            for wy in range(top, bottom + 1):
                mask = (_BORDER_U if wy > top else 0) | (
                    _BORDER_D if wy < bottom else 0
                )
                _mark_border_cell(
                    left,
                    wy,
                    wp,
                    top_owner=False,
                    bottom_owner=False,
                    mask=mask,
                    floating=wp.floating,
                )
        if mark_right:
            for wy in range(top, bottom + 1):
                mask = (_BORDER_U if wy > top else 0) | (
                    _BORDER_D if wy < bottom else 0
                )
                _mark_border_cell(
                    right,
                    wy,
                    wp,
                    top_owner=False,
                    bottom_owner=False,
                    mask=mask,
                    floating=wp.floating,
                )

        if p_status != "off":
            st_wy = top if p_status == "top" else bottom
            sx = wp.left + 2
            status_w = (
                0 if wp.width < 4 else (wp.width - 4 if ver < (3, 6) else wp.width - 2)
            )
            ex = min(w_cols - 1, sx + status_w - 1)
            if 0 <= st_wy < w_rows and sx <= ex:
                for off, wx in enumerate(range(sx, ex + 1)):
                    if 0 <= wx < w_cols:
                        cur_b = scene[st_wy][wx]
                        if isinstance(cur_b, _BorderCell):
                            scene[st_wy][wx] = _StatusCell(
                                wp=wp,
                                offset=off,
                                cell_type=_mask_to_cell_type(cur_b.mask),
                            )

        if ind in ("arrows", "both"):
            ax = wp.left + 1
            if left <= ax <= right:
                for ay in (top, bottom):
                    if 0 <= ax < w_cols and 0 <= ay < w_rows:
                        b_slot = scene[ay][ax]
                        if isinstance(b_slot, _BorderCell):
                            b_slot.is_arrow = True
            ay = wp.top + 1
            if top <= ay <= bottom:
                for ax_e in (left, right):
                    if 0 <= ax_e < w_cols and 0 <= ay < w_rows:
                        b_slot = scene[ay][ax_e]
                        if isinstance(b_slot, _BorderCell):
                            b_slot.is_arrow = True

    if ind in ("colour", "both"):
        split_type = _detect_two_pane_split_type(eff_layout)
        if split_type == "leftright":
            half_y = w_rows // 2
            for wy in range(w_rows):
                row_s = scene[wy]
                for wx in range(w_cols):
                    slot = row_s[wx]
                    if (
                        isinstance(slot, _BorderCell)
                        and slot.left_wp is not None
                        and slot.right_wp is not None
                    ):
                        slot.style_wp = slot.left_wp if wy <= half_y else slot.right_wp
        elif split_type == "topbottom":
            half_x = w_cols // 2
            for wy in range(w_rows):
                row_s = scene[wy]
                for wx in range(w_cols):
                    slot = row_s[wx]
                    if (
                        isinstance(slot, _BorderCell)
                        and slot.top_wp is not None
                        and slot.bottom_wp is not None
                    ):
                        slot.style_wp = slot.top_wp if wx <= half_x else slot.bottom_wp

    for wp in scene_order:
        p_snap = resolved.get(wp.pane_id)
        if p_snap is not None:
            full_w = (
                not wp.floating
                and wp.left == 0
                and wp.width == w_cols
                and p_snap.cols == w_cols
            )
            canvas.blit(
                p_snap,
                top=wp.top,
                left=wp.left,
                src_top=0,
                src_left=0,
                rows=wp.height,
                cols=wp.width,
                preserve_wrap=full_w,
            )

    style_cache: dict[str, Style] = {}

    def _cached_style(raw_style: str) -> Style:
        cached = style_cache.get(raw_style)
        if cached is None:
            cached = _parse_tmux_style(raw_style, ctx=theme_ctx)
            style_cache[raw_style] = cached
        return cached

    def _pane_border_style(wp: TmuxWindowPane | None) -> Style:
        if wp is None:
            return _cached_style(eff_layout.border_style)
        return _cached_style(wp.active_border_style if wp.active else wp.border_style)

    # window-border.c + options-table.c: REDRAW_SPAN_EMPTY merges default
    # inside fill-character `#[bg=themedarkgrey] ` over default border style.
    empty_fill_style = _parse_tmux_style(
        "bg=themedarkgrey",
        base=_cached_style(eff_layout.border_style),
        ctx=theme_ctx,
    )

    def _z_border_owner_37(wx: int, wy: int) -> TmuxWindowPane | None:
        if not tiled_panes:
            return None
        start_idx = -1
        for idx, p in enumerate(tiled_panes):
            if (
                p.left - 1 <= wx <= p.left + p.width
                and p.top - 1 <= wy <= p.top + p.height
            ):
                start_idx = idx
                break
        if start_idx < 0:
            start_idx = (
                tiled_panes.index(active_pane) if active_pane in tiled_panes else 0
            )
        n_tiled = len(tiled_panes)
        for k in range(n_tiled):
            p = tiled_panes[(start_idx + k) % n_tiled]
            ex_p = p.left + p.width
            ey_p = p.top + p.height
            if (
                (p.top == 0 or wy >= p.top - 1)
                and wy <= ey_p
                and wx in (p.left - 1, ex_p)
            ):
                return p
            p_st = _effective_pane_status(eff_layout, p)
            if (p.left == 0 or wx >= p.left) and wx <= ex_p:
                if p_st != "bottom" and p.top != 0 and wy == p.top - 1:
                    return p
                if p_st != "top" and wy == ey_p:
                    return p
        return None

    status_spans: dict[str, tuple[TmuxWindowPane, int, list[tuple[int, int, int]]]] = {}
    for wy in range(w_rows):
        row_s = scene[wy]
        run_start = -1
        run_style = DEFAULT_STYLE
        run_chars: list[str] = []
        for wx in range(w_cols):
            slot = row_s[wx]
            if isinstance(slot, _BorderCell):
                if slot.style_wp is not None:
                    owner = slot.style_wp
                elif active_pane is not None and slot.has_pane(active_pane):
                    owner = active_pane
                else:
                    owner = (
                        slot.top_wp or slot.bottom_wp or slot.left_wp or slot.right_wp
                    )
                glyph_owner = (
                    (_z_border_owner_37(wx, wy) or owner)
                    if (
                        ver == (3, 7)
                        and slot.style_wp is None
                        and (owner is None or not owner.floating)
                    )
                    else owner
                )
                st = _pane_border_style(owner)
                if marked_pane is not None and slot.has_pane(marked_pane):
                    st = dataclasses.replace(st, reverse=not st.reverse)
                eff_lines = (
                    _effective_pane_lines(eff_layout, glyph_owner)
                    if glyph_owner is not None
                    else eff_layout.border_lines
                )
                ch = _border_glyph(
                    eff_lines, _mask_to_cell_type(slot.mask), glyph_owner
                )
                if slot.is_arrow and active_pane is not None:
                    if slot.left_wp is active_pane:
                        ch = "←"
                    elif slot.right_wp is active_pane:
                        ch = "→"
                    elif slot.top_wp is active_pane:
                        ch = "↑"
                    elif slot.bottom_wp is active_pane:
                        ch = "↓"
                if run_start >= 0 and st == run_style:
                    run_chars.append(ch)
                else:
                    if run_start >= 0:
                        canvas.put_text(
                            wy,
                            run_start,
                            "".join(run_chars),
                            style=run_style,
                            profile=profile,
                        )
                    run_start = wx
                    run_style = st
                    run_chars = [ch]
            elif slot == "empty":
                if run_start >= 0 and empty_fill_style == run_style:
                    run_chars.append(" ")
                else:
                    if run_start >= 0:
                        canvas.put_text(
                            wy,
                            run_start,
                            "".join(run_chars),
                            style=run_style,
                            profile=profile,
                        )
                    run_start = wx
                    run_style = empty_fill_style
                    run_chars = [" "]
            else:
                if run_start >= 0:
                    canvas.put_text(
                        wy,
                        run_start,
                        "".join(run_chars),
                        style=run_style,
                        profile=profile,
                    )
                    run_start = -1
                if isinstance(slot, _StatusCell):
                    entry = status_spans.get(slot.wp.pane_id)
                    if entry is None:
                        entry = (slot.wp, wy, [])
                        status_spans[slot.wp.pane_id] = entry
                    entry[2].append((wx, slot.offset, slot.cell_type))
        if run_start >= 0:
            canvas.put_text(
                wy,
                run_start,
                "".join(run_chars),
                style=run_style,
                profile=profile,
            )

    for wp, st_wy, cells_info in status_spans.values():
        if not cells_info:
            continue
        st_width = max(off for _, off, _ in cells_info) + 1
        st_scr = Screen(rows=1, cols=st_width, scrollback=0, profile=profile)
        base_st = _pane_border_style(wp)
        eff_lines = _effective_pane_lines(eff_layout, wp)
        cell_types_by_off = {off: ct for _, off, ct in cells_info}
        bg_chars = [
            _border_glyph(eff_lines, cell_types_by_off.get(off, _CELL_LR), wp)
            for off in range(st_width)
        ]
        st_scr.put_text(0, 0, "".join(bg_chars), style=base_st, profile=profile)

        if wp.border_format is not None:
            fmt_text = wp.border_format
        else:
            p_snap = resolved.get(wp.pane_id)
            p_title = p_snap.title if p_snap is not None else ""
            rev_prefix = "#[reverse]" if wp.active else ""
            fmt_text = f'{rev_prefix}{wp.index}#[default] "{p_title}"'

        _draw_tmux_format_line(
            st_scr,
            st_width,
            base_st,
            fmt_text,
            ctx=theme_ctx,
            profile=profile,
        )

        span_wx = cells_info[0][0]
        span_off = cells_info[0][1]
        span_len = 1
        for wx, off, _ in cells_info[1:]:
            if wx == span_wx + span_len and off == span_off + span_len:
                span_len += 1
            else:
                canvas.blit(
                    st_scr,
                    top=st_wy,
                    left=span_wx,
                    src_top=0,
                    src_left=span_off,
                    rows=1,
                    cols=span_len,
                )
                span_wx = wx
                span_off = off
                span_len = 1
        canvas.blit(
            st_scr,
            top=st_wy,
            left=span_wx,
            src_top=0,
            src_left=span_off,
            rows=1,
            cols=span_len,
        )

    # tty-draw.c:222-231 & 55-64: full-width soft-wrap survives onto the client
    # terminal only when wy+1 is the next row of the same full-width pane and
    # wy did not end with >= 10 trailing default-bg spaces (cleared via CSI K).
    for wy in range(w_rows):
        dst_r = canvas._rows[wy]
        if not dst_r.wrapped:
            continue
        c0 = scene[wy][0]
        keep_wrap = (
            wy + 1 < w_rows
            and isinstance(c0, _PaneCell)
            and all(
                isinstance(slot, _PaneCell) and slot.wp is c0.wp and slot.py == c0.py
                for slot in scene[wy]
            )
            and all(
                isinstance(slot, _PaneCell)
                and slot.wp is c0.wp
                and slot.py == c0.py + 1
                for slot in scene[wy + 1]
            )
        )
        if keep_wrap:
            trailing_empty = 0
            for cx in range(w_cols - 1, -1, -1):
                if (
                    dst_r.char_at(cx) == " "
                    and dst_r.attr_at(cx) == 0
                    and dst_r.ext_at(cx) is None
                ):
                    trailing_empty += 1
                else:
                    break
            if trailing_empty >= 10 and not (
                trailing_empty == w_cols and wy > 0 and canvas._rows[wy - 1].wrapped
            ):
                keep_wrap = False
        if not keep_wrap:
            dst_r.wrapped = False
            dst_r.trim_trailing_blanks()

    if active_pane is not None and active_pane.pane_id in resolved:
        act_snap = resolved[active_pane.pane_id]
        cur = act_snap.cursor
        # server-client.c: pending_wrap places s->cx at pane_width; when a right
        # divider column exists inside the window, the cursor lands visibly on
        # that divider. At raw_cx == w_cols, tmux >= 3.7 hides the cursor via
        # screen_redraw_get_visible_ranges while tmux <= 3.6 keeps cursor=1.
        s_cx = (
            active_pane.width
            if cur.pending_wrap
            else min(max(0, cur.col), max(0, active_pane.width - 1))
        )
        pane_row_ok = 0 <= cur.row < active_pane.height
        raw_cx = active_pane.left + s_cx
        raw_cy = active_pane.top + min(max(0, cur.row), max(0, active_pane.height - 1))
        x_ok = (0 <= raw_cx < w_cols) if ver >= (3, 7) else (0 <= raw_cx <= w_cols)
        in_bounds = pane_row_ok and x_ok and (0 <= raw_cy < w_rows)
        out_cur = Cursor(
            row=min(w_rows - 1, max(0, raw_cy)),
            col=min(w_cols - 1, max(0, raw_cx)),
            visible=cur.visible and in_bounds,
            shape=cur.shape,
            blinking=cur.blinking,
            pending_wrap=False,
        )
        return canvas.snapshot(
            cursor=out_cur,
            title=act_snap.title,
            cwd=act_snap.cwd,
            cwd_uri=act_snap.cwd_uri,
            modes=act_snap.modes,
            active_is_alt=act_snap.active_is_alt,
            appearance=act_snap.appearance,
            program_status=act_snap.program_status,
            program_statuses=act_snap.program_statuses,
            generation=total_gen,
            profile=profile,
        )

    return canvas.snapshot(
        cursor=Cursor(row=0, col=0, visible=False),
        modes=_DEFAULT_BASELINE_MODES,
        generation=total_gen,
        profile=profile,
    )


def _parse_window_list_section(
    lines: collections.abc.Sequence[str],
    nonce: str,
) -> TmuxWindowLayout:
    win_prefix = f"{nonce}:WIN:"
    pane_prefix = f"{nonce}:PANE:"
    end_marker = f"{nonce}:END"

    if not lines or not lines[0].startswith(win_prefix):
        msg = "missing tmux window list WIN header"
        raise ValueError(msg)
    if lines[-1] != end_marker:
        msg = "missing tmux window list END footer"
        raise ValueError(msg)

    win_raw = lines[0][len(win_prefix) :]
    pane_raws: list[str] = []
    for ln in lines[1:-1]:
        if ln.startswith(pane_prefix):
            pane_raws.append(ln[len(pane_prefix) :])
        elif pane_raws:
            pane_raws[-1] = f"{pane_raws[-1]}\n{ln}"
        else:
            msg = f"unexpected line in tmux window list output: {ln[:32]!r}"
            raise ValueError(msg)
    return TmuxWindowLayout.from_format_lines(win_raw, pane_raws)


@dataclass(frozen=True, slots=True)
class TmuxWindowListCommand:
    """Stateless Step 1 ``tmux`` command querying window geometry and panes.

    Attributes
    ----------
    argv : tuple[str, ...]
        Chained ``tmux`` ``display-message`` + ``list-panes`` arguments.
    nonce : str
        Boundary sentinel token prefixing output lines.
    """

    argv: tuple[str, ...]
    nonce: str

    def parse(self, output: CaptureInput) -> TmuxWindowLayout:
        r"""Parse ``tmux`` stdout from :attr:`argv` into a :class:`TmuxWindowLayout`.

        Parameters
        ----------
        output : CaptureInput
            Raw stdout ``str``/``bytes`` or line sequence produced by :attr:`argv`.

        Returns
        -------
        TmuxWindowLayout
            Parsed window geometry, border options, theme state, and panes.

        Raises
        ------
        ValueError
            If expected ``WIN`` or ``END`` boundary markers are missing.

        Examples
        --------
        >>> from libvt.contrib.tmux.window import build_tmux_window_list_command
        >>> cmd = build_tmux_window_list_command("@0", nonce="WIN_NONCE_1")
        >>> pane_row = (
        ...     "WIN_NONCE_1:PANE:%0\t0\t0\t0\t20\t6\t1\t0\t0"
        ...     "\tsingle\toff\tfg=white\tfg=green\t0"
        ... )
        >>> layout = cmd.parse(
        ...     [
        ...         "WIN_NONCE_1:WIN:@0\t20\t6\t0\tsingle\toff\tcolour\tfg=white\t",
        ...         pane_row,
        ...         "WIN_NONCE_1:END",
        ...     ]
        ... )
        >>> (layout.window_id, layout.width, len(layout.panes))
        ('@0', 20, 1)
        """
        return _parse_window_list_section(_split_capture_lines(output), self.nonce)


def build_tmux_window_list_command(
    target: str | None = None,
    *,
    nonce: str | None = None,
) -> TmuxWindowListCommand:
    r"""Build Step 1 ``tmux`` command querying window layout and pane descriptors.

    Chains ``display-message`` and ``list-panes`` in one atomic ``tmux``
    command-queue batch so window dimensions, zoom state, client theme colors,
    border styles, and expanded ``pane-border-format`` strings come from a
    single server tick.

    Parameters
    ----------
    target : str | None, optional
        Optional ``tmux`` target window (e.g. ``"@0"`` or ``"mysess:0"``);
        ``None`` targets the current window.
    nonce : str | None, optional
        Explicit ASCII boundary token matching ``[0-9A-Za-z_-]{8,96}``;
        generated via :func:`secrets.token_hex` when ``None``.

    Returns
    -------
    TmuxWindowListCommand
        Command specification with :attr:`~TmuxWindowListCommand.argv` and
        :meth:`~TmuxWindowListCommand.parse`.

    Raises
    ------
    ValueError
        If *target* or *nonce* is invalid.

    Examples
    --------
    >>> from libvt.contrib.tmux.window import build_tmux_window_list_command
    >>> cmd = build_tmux_window_list_command("@0", nonce="WIN_LIST_1")
    >>> "list-panes" in cmd.argv
    True
    """
    if target is not None and (
        not target or any(ch in target for ch in ("\x00", "\r", "\n"))
    ):
        msg = f"invalid tmux target {target[:64]!r}"
        raise ValueError(msg)
    eff_nonce = f"__LIBVT_WIN_{secrets.token_hex(12)}__" if nonce is None else nonce
    if _WINDOW_NONCE_RE.match(eff_nonce) is None:
        msg = (
            f"invalid tmux window nonce {eff_nonce[:64]!r}; expected 8..96 "
            "[0-9A-Za-z_-] characters"
        )
        raise ValueError(msg)

    t_args: tuple[str, ...] = (
        ("-t", _escape_tmux_arg(target)) if target is not None else ()
    )
    argv = (
        "display-message",
        "-p",
        *t_args,
        f"{eff_nonce}:WIN:{TMUX_WINDOW_METADATA_FORMAT}",
        ";",
        "list-panes",
        *t_args,
        "-F",
        f"{eff_nonce}:PANE:{TMUX_WINDOW_PANE_FORMAT}",
        ";",
        "display-message",
        "-p",
        *t_args,
        f"{eff_nonce}:END",
    )
    return TmuxWindowListCommand(argv=argv, nonce=eff_nonce)


@dataclass(frozen=True, slots=True)
class TmuxWindowCaptureResult:
    """Decoded ``tmux`` window capture of pane application screens.

    Attributes
    ----------
    snapshot : Snapshot
        Composited application-screen :class:`~libvt.snapshot.Snapshot`,
        excluding copy-mode overlays (use :func:`~libvt.aio.open_pty` for client
        views) and inheriting ``capture-pane`` erased-bg and emoji-width limits.
    panes : collections.abc.Mapping[str, TmuxCaptureResult]
        Read-only ``pane_id`` to :class:`TmuxCaptureResult` mapping.
    layout : TmuxWindowLayout
        Window geometry and border options used during compositing.
    zoomed : bool
        ``True`` when captured zoomed.
    layout_stable : bool
        ``True`` when post-capture size, zoom, active pane, and layout matched.
    """

    snapshot: Snapshot
    panes: collections.abc.Mapping[str, TmuxCaptureResult]
    layout: TmuxWindowLayout
    zoomed: bool
    layout_stable: bool = True


@dataclass(frozen=True, slots=True)
class TmuxWindowCaptureCommand:
    """Stateless ``tmux`` command capturing all panes in a window.

    Attributes
    ----------
    argv : tuple[str, ...]
        Chained ``tmux`` ``display-message`` + ``capture-pane`` arguments across
        every pane in :attr:`layout` (optionally prefixed with an inline
        :class:`TmuxWindowListCommand` when ``include_layout=True``).
    layout : TmuxWindowLayout
        Window layout from Step 1 or :func:`parse_tmux_window_layout`.
    nonce : str
        Outer boundary sentinel token bracketing per-pane sections.
    pane_commands : tuple[tuple[str, TmuxCaptureCommand], ...]
        Ordered ``(pane_id, capture_command)`` pairs chained inside :attr:`argv`.
    include_layout : bool
        ``True`` when :attr:`argv` embeds a fresh ``WIN`` + ``list-panes``
        header ahead of the per-pane captures for 1-round-trip capture.
    tmux_version : tuple[int, int] | str
        Target ``tmux`` version forwarded to :func:`composite_tmux_window`.
    """

    argv: tuple[str, ...]
    layout: TmuxWindowLayout
    nonce: str
    pane_commands: tuple[tuple[str, TmuxCaptureCommand], ...]
    include_layout: bool = False
    tmux_version: tuple[int, int] | str = "3.8a"

    def parse(
        self,
        output: CaptureInput,
        *,
        scrollback: int | None = None,
        profile: Profile | None = None,
        policy: Policy = TMUX_CAPTURE_POLICY,
        limits: Limits = DEFAULT_LIMITS,
    ) -> TmuxWindowCaptureResult:
        r"""Decode chained multi-pane ``tmux`` stdout and composite the window.

        Parameters
        ----------
        output : CaptureInput
            Raw stdout ``str``/``bytes`` or line sequence produced by :attr:`argv`.
        scrollback : int | None, optional
            Explicit per-pane scrollback ceiling override.
        profile : Profile | None, optional
            Compatibility profile override; defaults to
            ``tmux_profile(self.tmux_version)``.
        policy : Policy, default TMUX_CAPTURE_POLICY
            Security policy for reconstructed pane terminals.
        limits : Limits, default DEFAULT_LIMITS
            Resource ceilings for reconstructed pane terminals.

        Returns
        -------
        TmuxWindowCaptureResult
            Composited window snapshot, per-pane capture results, and layout.

        Raises
        ------
        ValueError
            If *output* is missing expected per-pane or ``WIN_POST`` markers.

        Examples
        --------
        >>> from libvt.contrib.tmux.window import (
        ...     TmuxWindowLayout,
        ...     TmuxWindowPane,
        ...     build_tmux_window_capture_command,
        ... )
        >>> layout = TmuxWindowLayout(
        ...     window_id="@0",
        ...     width=8,
        ...     height=2,
        ...     panes=(TmuxWindowPane("%0", width=8, height=2, active=True),),
        ... )
        >>> cmd = build_tmux_window_capture_command(layout, nonce="WCAP_NONCE")
        >>> res = cmd.parse(
        ...     [
        ...         "WCAP_NONCE:PANE_START:0",
        ...         "WCAP_NONCE_P0:PRE:8\t2\t2\t0",
        ...         "WCAP_NONCE_P0:CAPTURE",
        ...         "- ok",
        ...         "- ",
        ...         "WCAP_NONCE_P0:UNTRIMMED",
        ...         "- ok      ",
        ...         "- ",
        ...         "WCAP_NONCE_P0:POST:8\t2\t2\t0",
        ...         "WCAP_NONCE:WIN_POST:@0\t8\t2\t0\t",
        ...     ]
        ... )
        >>> res.snapshot.lines, res.panes["%0"].snapshot.lines, res.layout_stable
        (('ok', ''), ('ok', ''), True)
        """
        lines = _split_capture_lines(output)
        win_post_prefix = f"{self.nonce}:WIN_POST:"
        win_post_idx = -1
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].startswith(win_post_prefix):
                win_post_idx = idx
                break
        if win_post_idx < 0:
            msg = "missing tmux window capture WIN_POST footer"
            raise ValueError(msg)

        search_from = 0
        eff_layout = self.layout
        if self.include_layout:
            list_nonce = f"{self.nonce}_L"
            list_end = f"{list_nonce}:END"
            list_end_idx = -1
            for idx in range(win_post_idx):
                if lines[idx] == list_end:
                    list_end_idx = idx
                    break
            if list_end_idx < 0:
                msg = f"missing inline tmux window list END marker: {list_end}"
                raise ValueError(msg)
            eff_layout = _parse_window_list_section(
                lines[: list_end_idx + 1], list_nonce
            )
            search_from = list_end_idx + 1

        eff_profile = tmux_profile(self.tmux_version) if profile is None else profile
        pane_results: dict[str, TmuxCaptureResult] = {}
        if self.pane_commands:
            start_indices: list[int] = []
            for idx in range(len(self.pane_commands)):
                marker = f"{self.nonce}:PANE_START:{idx}"
                found = -1
                for pos in range(search_from, win_post_idx):
                    if lines[pos] == marker:
                        found = pos
                        break
                if found < 0:
                    msg = f"missing tmux window capture marker: {marker}"
                    raise ValueError(msg)
                start_indices.append(found)
                search_from = found + 1

            stops = [*start_indices[1:], win_post_idx]
            for idx, (pane_id, p_cmd) in enumerate(self.pane_commands):
                chunk = lines[start_indices[idx] + 1 : stops[idx]]
                pane_results[pane_id] = p_cmd.parse(
                    chunk,
                    scrollback=scrollback,
                    profile=eff_profile,
                    policy=policy,
                    limits=limits,
                )

        post_raw = lines[win_post_idx][len(win_post_prefix) :]
        post_parts = post_raw.split("\t", 5)
        if len(post_parts) < 6:
            post_parts.extend([""] * (6 - len(post_parts)))
        post_w = _opt_int(post_parts[1], eff_layout.width)
        post_h = _opt_int(post_parts[2], eff_layout.height)
        post_zoomed = _opt_bool(post_parts[3], default=eff_layout.zoomed)
        post_layout = post_parts[4].strip()
        post_active_id = post_parts[5].strip()
        cursor_pane = eff_layout.active_pane
        cursor_pane_id = cursor_pane.pane_id if cursor_pane is not None else ""
        panes_complete = all(wp.pane_id in pane_results for wp in eff_layout.panes)
        stable = (
            panes_complete
            and post_w == eff_layout.width
            and post_h == eff_layout.height
            and post_zoomed == eff_layout.zoomed
            and (
                not eff_layout.window_layout or post_layout == eff_layout.window_layout
            )
            and (not post_active_id or post_active_id == cursor_pane_id)
        )

        win_snap = composite_tmux_window(
            eff_layout,
            pane_results,
            tmux_version=self.tmux_version,
            profile=eff_profile,
        )
        return TmuxWindowCaptureResult(
            snapshot=win_snap,
            panes=types.MappingProxyType(pane_results),
            layout=eff_layout,
            zoomed=eff_layout.zoomed,
            layout_stable=stable,
        )


def build_tmux_window_capture_command(
    layout: TmuxWindowLayout,
    *,
    tmux_version: tuple[int, int] | str = "3.8a",
    include_saved_primary: bool = False,
    history_lines: int | None = 0,
    include_layout: bool = False,
    nonce: str | None = None,
) -> TmuxWindowCaptureCommand:
    r"""Build an atomic ``tmux`` command capturing every pane in *layout*.

    Chains per-pane :func:`build_tmux_capture_command` invocations separated by
    ``";"`` inside a single ``tmux`` command batch, optionally prepending an
    inline :func:`build_tmux_window_list_command` header when
    ``include_layout=True`` (for 1-round-trip capture from
    :func:`parse_tmux_window_layout`), and appends a ``WIN_POST`` layout
    stability check.

    Parameters
    ----------
    layout : TmuxWindowLayout
        Window descriptor from :func:`build_tmux_window_list_command` or
        :func:`parse_tmux_window_layout`.
    tmux_version : tuple[int, int] | str, default "3.8a"
        Target ``tmux`` version string or ``(major, minor)`` tuple.
    include_saved_primary : bool, default False
        Whether each per-pane capture includes ``capture-pane -a -q`` primary
        history when ``alternate_on`` is active.
    history_lines : int | None, default 0
        Scrollback lines captured per pane (``0`` for viewport-only, ``None``
        for full history, or ``N > 0`` for ``-S -N``).
    include_layout : bool, default False
        When ``True``, query live window metadata, client theme colors, border
        styles, and ``pane-border-format`` inline in the same ``tmux`` batch.
    nonce : str | None, optional
        Explicit ASCII boundary token matching ``[0-9A-Za-z_-]{8,80}``;
        generated via :func:`secrets.token_hex` when ``None``.

    Returns
    -------
    TmuxWindowCaptureCommand
        Chained multi-pane capture command with
        :attr:`~TmuxWindowCaptureCommand.argv` and
        :meth:`~TmuxWindowCaptureCommand.parse`.

    Raises
    ------
    TypeError
        If *history_lines* is not an ``int`` or ``None``.
    ValueError
        If *tmux_version*, *history_lines*, or *nonce* is invalid.

    Examples
    --------
    >>> from libvt.contrib.tmux.window import (
    ...     TmuxWindowLayout,
    ...     TmuxWindowPane,
    ...     build_tmux_window_capture_command,
    ... )
    >>> layout = TmuxWindowLayout(
    ...     panes=(TmuxWindowPane("%0"), TmuxWindowPane("%1", active=True)),
    ... )
    >>> cmd = build_tmux_window_capture_command(layout, nonce="WCAP_1234")
    >>> len(cmd.pane_commands)
    2
    """
    eff_hist = _validate_history_lines(history_lines)
    eff_nonce = f"__LIBVT_WCAP_{secrets.token_hex(12)}__" if nonce is None else nonce
    if len(eff_nonce) > 80 or _WINDOW_NONCE_RE.match(eff_nonce) is None:
        msg = (
            f"invalid tmux window nonce {eff_nonce[:64]!r}; expected 8..80 "
            "[0-9A-Za-z_-] characters"
        )
        raise ValueError(msg)
    if layout.window_id and any(ch in layout.window_id for ch in ("\x00", "\r", "\n")):
        msg = f"invalid tmux window_id {layout.window_id[:64]!r}"
        raise ValueError(msg)

    parse_tmux_version(tmux_version)
    argv: list[str] = []
    if include_layout:
        list_cmd = build_tmux_window_list_command(
            layout.window_id or None,
            nonce=f"{eff_nonce}_L",
        )
        argv.extend(list_cmd.argv)

    pane_cmds: list[tuple[str, TmuxCaptureCommand]] = []
    for idx, wp in enumerate(layout.panes):
        p_cmd = build_tmux_capture_command(
            wp.pane_id,
            tmux_version=tmux_version,
            include_saved_primary=include_saved_primary,
            history_lines=eff_hist,
            nonce=f"{eff_nonce}_P{idx}",
        )
        pane_cmds.append((wp.pane_id, p_cmd))
        if argv:
            argv.append(";")
        argv.extend(
            [
                "display-message",
                "-p",
                f"{eff_nonce}:PANE_START:{idx}",
                ";",
                *p_cmd.argv,
            ]
        )

    win_t_args: tuple[str, ...] = (
        ("-t", _escape_tmux_arg(layout.window_id)) if layout.window_id else ()
    )
    if argv:
        argv.append(";")
    argv.extend(
        [
            "display-message",
            "-p",
            *win_t_args,
            (
                f"{eff_nonce}:WIN_POST:"
                "#{window_id}\t#{window_width}\t#{window_height}\t"
                "#{window_zoomed_flag}\t#{window_layout}\t#{pane_id}"
            ),
        ]
    )
    return TmuxWindowCaptureCommand(
        argv=tuple(argv),
        layout=layout,
        nonce=eff_nonce,
        pane_commands=tuple(pane_cmds),
        include_layout=include_layout,
        tmux_version=tmux_version,
    )


__all__ = [
    "TMUX_WINDOW_METADATA_FORMAT",
    "TMUX_WINDOW_PANE_FORMAT",
    "TmuxPaneSource",
    "TmuxWindowCaptureCommand",
    "TmuxWindowCaptureResult",
    "TmuxWindowLayout",
    "TmuxWindowListCommand",
    "TmuxWindowPane",
    "build_tmux_window_capture_command",
    "build_tmux_window_list_command",
    "composite_tmux_window",
    "parse_tmux_window_layout",
]
