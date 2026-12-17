"""Cell attributes and their terminal wire representation."""

from __future__ import annotations

import dataclasses
import enum
import typing as t
from dataclasses import dataclass

from .config import RGB, Theme

if t.TYPE_CHECKING:
    from .frame import Cell


class AnsiColor(enum.IntEnum):
    """One of the sixteen named ANSI palette entries."""

    BLACK = 0
    RED = 1
    GREEN = 2
    YELLOW = 3
    BLUE = 4
    MAGENTA = 5
    CYAN = 6
    WHITE = 7
    BRIGHT_BLACK = 8
    BRIGHT_RED = 9
    BRIGHT_GREEN = 10
    BRIGHT_YELLOW = 11
    BRIGHT_BLUE = 12
    BRIGHT_MAGENTA = 13
    BRIGHT_CYAN = 14
    BRIGHT_WHITE = 15


@dataclass(frozen=True, slots=True)
class Indexed:
    """An explicit index from 0 through 255 in the captured terminal palette."""

    index: int

    def __post_init__(self) -> None:
        """Reject indices outside the terminal palette."""
        if not 0 <= self.index <= 255:
            msg = f"palette index {self.index} outside 0..255"
            raise ValueError(msg)


__all__ = [
    "RGB",
    "AnsiColor",
    "Appearance",
    "Color",
    "Hyperlink",
    "Indexed",
    "IndexedColor",
    "RgbColor",
    "Style",
    "UnderlineStyle",
    "sgr",
    "wire",
]


class UnderlineStyle(enum.IntEnum):
    """The six SGR underline kinds, from no underline to a dashed line."""

    NONE = 0
    SINGLE = 1
    DOUBLE = 2
    CURLY = 3
    DOTTED = 4
    DASHED = 5


IndexedColor = Indexed
RgbColor = RGB
type Color = AnsiColor | Indexed | RGB | None


@dataclass(frozen=True, slots=True)
class Hyperlink:
    """An OSC 8 destination with an optional link identifier."""

    uri: str
    id: str | None = None

    def __deepcopy__(self, memo: dict[int, object]) -> t.Self:
        """Share the open link with frozen rows that charge for it by identity."""
        return self


def _normalize_color(color: Color | tuple[int, int, int]) -> Color:
    if isinstance(color, tuple) and not isinstance(color, RGB):
        return RGB(*color)
    return color


@dataclass(frozen=True, slots=True, init=False)
class Style:
    """The frozen SGR attributes for a cell or style run."""

    fg: Color = None
    bg: Color = None
    underline: int = UnderlineStyle.NONE
    underline_color: Color = None
    bold: bool = False
    dim: bool = False
    italic: bool = False
    blink: bool = False
    reverse: bool = False
    conceal: bool = False
    strike: bool = False
    overline: bool = False

    def __init__(
        self,
        fg: Color | tuple[int, int, int] = None,
        bg: Color | tuple[int, int, int] = None,
        underline: int = UnderlineStyle.NONE,
        underline_color: Color | tuple[int, int, int] = None,
        bold: bool = False,
        dim: bool = False,
        italic: bool = False,
        blink: bool = False,
        reverse: bool = False,
        conceal: bool = False,
        strike: bool = False,
        overline: bool = False,
    ) -> None:
        """Retain named channels and underline kinds for tuple and integer inputs."""
        object.__setattr__(self, "fg", _normalize_color(fg))
        object.__setattr__(self, "bg", _normalize_color(bg))
        kind = (
            UnderlineStyle(underline)
            if isinstance(underline, int)
            and not isinstance(underline, UnderlineStyle)
            and 0 <= underline <= 5
            else underline
        )
        object.__setattr__(self, "underline", kind)
        object.__setattr__(self, "underline_color", _normalize_color(underline_color))
        object.__setattr__(self, "bold", bold)
        object.__setattr__(self, "dim", dim)
        object.__setattr__(self, "italic", italic)
        object.__setattr__(self, "blink", blink)
        object.__setattr__(self, "reverse", reverse)
        object.__setattr__(self, "conceal", conceal)
        object.__setattr__(self, "strike", strike)
        object.__setattr__(self, "overline", overline)


_FLAGS = {
    1: "bold",
    2: "dim",
    3: "italic",
    5: "blink",
    6: "blink",
    7: "reverse",
    8: "conceal",
    9: "strike",
    53: "overline",
    23: "italic",
    25: "blink",
    27: "reverse",
    28: "conceal",
    29: "strike",
    55: "overline",
}


def sgr(style: Style, groups: tuple[tuple[int | None, ...], ...]) -> Style:
    """Apply grouped SGR parameters to the current style.

    Semicolons separate groups. An empty component in a complete semicolon
    RGB command takes the value zero. In a colon group, a missing red, green
    or blue component leaves the current color in place.

    >>> from libvt.style import Style, sgr
    >>> sgr(Style(), ((38,), (2,), (1,), (None,), (3,))).fg
    (1, 0, 3)
    """
    i = 0
    while i < len(groups):
        group = groups[i]
        n = group[0] or 0
        i += 1
        if len(group) > 1:
            if n == 4:
                if len(group) == 2 and group[1] is not None:
                    variant = group[1]
                    style = dataclasses.replace(
                        style, underline=variant if 0 <= variant <= 5 else 1
                    )
                continue
            if n not in (38, 48, 58):
                continue
        if n == 0:
            style = Style()
        elif n in (4, 21, 24):
            kind = {4: 1, 21: 2, 24: 0}[n]
            style = dataclasses.replace(style, underline=kind)
        elif n == 22:
            style = dataclasses.replace(style, bold=False, dim=False)
        elif n in _FLAGS:
            style = dataclasses.replace(style, **{_FLAGS[n]: n < 10 or n == 53})
        elif n in (39, 49, 59):
            style = dataclasses.replace(
                style, **{{39: "fg", 49: "bg", 59: "underline_color"}[n]: None}
            )
        elif 30 <= n <= 37 or 90 <= n <= 97 or 40 <= n <= 47 or 100 <= n <= 107:
            fg = 30 <= n <= 37 or 90 <= n <= 97
            base = n - (30 if fg else 40)
            style = dataclasses.replace(
                style,
                **{"fg" if fg else "bg": AnsiColor(base if base < 8 else base - 52)},
            )
        elif n in (38, 48, 58):
            vals = list(group[1:])
            if not vals:
                if i == len(groups):
                    continue
                mode = groups[i][0]
                i += 1
                components = {2: 3, 5: 1}.get(mode or 0)
                if components is None or i + components > len(groups):
                    continue
                vals = [mode, *(g[0] or 0 for g in groups[i : i + components])]
                i += components
            color: Color = None
            if (
                len(vals) >= 2
                and vals[0] == 5
                and vals[1] is not None
                and 0 <= vals[1] <= 255
            ):
                color = Indexed(vals[1])
            if vals[0] == 2 and len(vals) >= 4:
                start = 1 if len(vals) == 4 else 2
                r, g, b = vals[start : start + 3]
                if (
                    r is not None
                    and g is not None
                    and b is not None
                    and all(0 <= c <= 255 for c in (r, g, b))
                ):
                    color = RGB(r, g, b)
            if color is not None:
                style = dataclasses.replace(
                    style, **{{38: "fg", 48: "bg", 58: "underline_color"}[n]: color}
                )
    return style


def wire(style: Style) -> str:
    """Encode a complete style beginning with a rendition reset."""
    values = ["0"]
    for n, k in _FLAGS.items():
        if n in (6, 23, 25, 27, 28, 29, 55):
            continue
        if getattr(style, k):
            values.append(str(n))
    if style.underline:
        values.append(f"4:{style.underline}")
    for code, c in ((38, style.fg), (48, style.bg), (58, style.underline_color)):
        if isinstance(c, AnsiColor) and code != 58:
            values.append(
                str((30 if code == 38 else 40) + (int(c) % 8) + (60 if c >= 8 else 0))
            )
        elif isinstance(c, (Indexed, AnsiColor)):
            values.append(f"{code};5;{c.index if isinstance(c, Indexed) else int(c)}")
        elif isinstance(c, tuple):
            values.append(";".join(map(str, (code, 2, *c))))
    return "\x1b[" + ";".join(values) + "m"


@dataclass(frozen=True, slots=True)
class Appearance:
    """The palette and reverse-video state captured with a frame."""

    theme: Theme
    reverse: bool = False

    def resolve_rgb(self, color: Color, *, default_rgb: RGB) -> RGB:
        """Resolve a symbolic color in the palette captured by this publication."""
        if isinstance(color, AnsiColor):
            return self.theme.palette[color]
        if isinstance(color, Indexed):
            return self.theme.palette[color.index]
        return default_rgb if color is None else color

    def colors(self, cell: Cell) -> tuple[RGB, RGB]:
        """Resolve default screen colors and then the cell's own rendition."""
        fg_default, bg_default = self.theme.foreground, self.theme.background
        if self.reverse:
            fg_default, bg_default = bg_default, fg_default
        fg = self.resolve_rgb(cell.style.fg, default_rgb=fg_default)
        bg = self.resolve_rgb(cell.style.bg, default_rgb=bg_default)
        if cell.style.reverse:
            fg, bg = bg, fg
        return (bg if cell.style.conceal else fg, bg)
