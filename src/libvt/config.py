"""Frozen emulation personality and resource limits."""

from __future__ import annotations

import dataclasses
import enum
import itertools
import typing as t
from collections import abc
from dataclasses import dataclass

from . import __version__
from .errors import CheckpointError


def _count(value: int, name: str, *, positive: bool = False) -> int:
    """Validate a count while accepting integer subclasses used for dimensions."""
    if isinstance(value, bool) or not isinstance(value, int) or value < int(positive):
        qualifier = "positive" if positive else "nonnegative"
        msg = f"{name} must be a {qualifier} integer"
        raise ValueError(msg)
    return int(value)


@dataclass(frozen=True, kw_only=True)
class Identity:
    """The child-facing terminal identity and device-attribute replies."""

    name: str = "libvt"
    term: str = "xterm-256color"
    da1: bytes = b"\x1b[?62;22c"
    da2: bytes = b"\x1b[>1;10;0c"
    version_reply: str = f"libvt {__version__}"


@dataclass(frozen=True, kw_only=True)
class ScreenBehavior:
    """Profile choices for reflow, pending wrap and history."""

    reflow_on_resize: bool = True
    pending_wrap_phantom_col: bool = False
    erase_to_history: bool = False
    rep_uses_last_graphic: bool = False
    rep_wraps: bool = True
    dec_soft_reset: bool = True
    left_right_margins: bool = True
    reset_active_buffer: bool = False
    clear_primary_history_on_alt: bool = False
    relative_horizontal_vertical: bool = True
    line_edits_home_column: bool = True
    preserve_alternate_cursor: bool = False
    default_g1: str = "B"
    column_change: t.Literal["resize", "always", "clear", "ignore"] = "resize"
    wide_overwrite: t.Literal["preserve", "background"] = "preserve"
    sixel_erase_policy: t.Literal["cell_mask", "whole_image"] = "cell_mask"
    xtsave_enabled: bool = True
    separate_alt_save_cursor: bool = False
    top_margin_scrolls_to_history: bool = False
    allow_encoding_switch: bool = False
    allow_esc_k_title: bool = False
    erase_severs_history_wrap: bool = True


@dataclass(frozen=True, kw_only=True)
class InputBehavior:
    """Keyboard, pointer and paste protocols understood by the profile."""

    kitty_keyboard: bool = True
    modify_other_keys: bool = True
    mouse_protocols: tuple[str, ...] = (
        "x10",
        "normal",
        "button",
        "any",
        "sgr",
        "utf8",
        "urxvt",
        "pixel",
    )
    bracketed_paste: bool = True
    reset_any_mouse_encoding: bool = False


@dataclass(frozen=True, kw_only=True)
class UnicodeBehavior:
    """Terminal width model and variation-selector handling."""

    table_version: str = "17.0"
    ambiguous_width: t.Literal[1, 2] = 1
    grapheme_clustering: bool = True
    vs15_narrows: bool = True
    vs16_widens: bool = True
    vs16_always_wide: bool = False

    def __post_init__(self) -> None:
        """Use only width tables present in this distribution."""
        if self.table_version != "17.0":
            msg = f"unsupported Unicode table version {self.table_version!r}"
            raise ValueError(msg)
        if type(self.ambiguous_width) is not int or self.ambiguous_width not in (1, 2):
            msg = "ambiguous character width must be 1 or 2"
            raise ValueError(msg)


@dataclass(frozen=True, kw_only=True)
class QueryBehavior:
    """Enabled device-query families for this emulated personality."""

    color_queries: bool = True
    mode_queries: bool = True
    status_queries: bool = True
    decrqss: bool = True
    xtgettcap: bool = True
    terminfo_name: str | None = None
    rex_capabilities: str = (
        "?:states=idle,working,done,blocked,error:kinds=permission,question,auth"
    )
    sixel_registers: int | None = 256
    maximum_sixel_registers: int = 1024
    sixel_geometry: bool = True
    set_sixel_registers: bool = True

    def __post_init__(self) -> None:
        """Validate the admitted color registers before a terminal is created."""
        n = self.sixel_registers
        if n is not None and (
            type(n) is not int
            or type(self.maximum_sixel_registers) is not int
            or not 2 <= n <= self.maximum_sixel_registers
        ):
            msg = "SIXEL register counts require 2 <= initial <= maximum"
            raise ValueError(msg)


@dataclass(frozen=True, kw_only=True)
class Profile:
    """A versioned combination of terminal identity and protocol behaviors."""

    version: str = "1"
    identity: Identity = Identity()
    screen: ScreenBehavior = ScreenBehavior()
    input: InputBehavior = InputBehavior()
    unicode: UnicodeBehavior = UnicodeBehavior()
    queries: QueryBehavior = QueryBehavior()

    def replace(
        self,
        *,
        version: str | None = None,
        identity: Identity | None = None,
        screen: ScreenBehavior | None = None,
        input: InputBehavior | None = None,  # noqa: A002 - matches field name
        unicode: UnicodeBehavior | None = None,
        queries: QueryBehavior | None = None,
    ) -> Profile:
        """Return a copy of this profile with selected components replaced."""
        return dataclasses.replace(
            self,
            version=self.version if version is None else version,
            identity=self.identity if identity is None else identity,
            screen=self.screen if screen is None else screen,
            input=self.input if input is None else input,
            unicode=self.unicode if unicode is None else unicode,
            queries=self.queries if queries is None else queries,
        )


@dataclass(frozen=True, kw_only=True)
class Policy:
    """Host-side permissions for replies, clipboard, reporting and passthrough.

    Unrecognized controls produce a diagnostic with the introducer's byte
    offset. With ``strict=True`` they also raise ``ProtocolError``. A recognized
    request can be disabled without making it a protocol error.

    ``allow_color_queries`` acts as the host permission gate alongside
    :attr:`QueryBehavior.color_queries` on :attr:`Profile.queries`: both must
    be ``True`` for color and theme queries to emit replies.
    """

    emit_replies: bool = True
    clipboard_read: t.Literal["deny", "ask"] = "deny"
    clipboard_write: bool = False
    allow_title_report: bool = False
    allow_passthrough: bool = False
    strict: bool = False
    track_graphics: bool = True
    allow_color_queries: bool = True
    allow_notifications: bool = True
    allow_notification_queries: bool = False
    abort_dispatch_osc: bool = False


@dataclass(frozen=True, kw_only=True)
class Limits:
    """Resource ceilings for grids, controls, recordings, history and requests."""

    max_cells: int = 4_194_304
    max_params: int = 32
    max_grapheme_codepoints: int = 32
    max_repeat: int = 4096
    max_osc_bytes: int = 131_072
    max_dcs_bytes: int = 8_388_608
    max_apc_bytes: int = 4_194_304
    max_reply_bytes: int = 65_536
    max_pending_requests: int = 32
    max_shell_marks: int = 1024
    max_status_records: int = 256
    max_images: int = 256
    max_placements: int = 1024
    max_keyboard_depth: int = 8
    max_checkpoint_bytes: int = 67_108_864
    max_continuation_bytes: int = 4096
    max_scrollback_bytes: int = 67_108_864
    max_transfer_bytes: int = 8_388_608
    max_active_transfer_bytes: int = 16_777_216
    max_image_dimension: int = 10_000
    max_pending_notifications: int = 16
    max_notification_bytes: int = 16_384
    max_events: int = 4_096
    max_event_bytes: int = 16_777_216

    def __post_init__(self) -> None:
        """Validate integer resource ceilings before the terminal accepts input."""
        for field in dataclasses.fields(Limits):
            _count(getattr(self, field.name), field.name)

    def _within(self, name: str, required: int) -> bool:
        """Check a whole admission, preserving the recorded sender's decision."""
        if required <= getattr(self, name):
            return True
        if isinstance(self, _ReplayLimits) and required <= getattr(self.sender, name):
            self._refuse(name)
        return False

    def _clamp(self, name: str, requested: int, *, floor: int = 0) -> int:
        """Clip a prefix, rejecting any earlier truncation during exact replay."""
        count = min(requested, max(floor, getattr(self, name)))
        if isinstance(self, _ReplayLimits) and count < min(
            requested, max(floor, getattr(self.sender, name))
        ):
            self._refuse(name)
        return count

    @staticmethod
    def _refuse(name: str) -> t.Never:
        resource = name.removeprefix("max_").replace("_", " ")
        msg = f"recorded {resource} exceed the recipient ceiling"
        raise CheckpointError(msg)

    def _intersection(self, other: Limits, *, replay: bool = False) -> Limits:
        fields = {
            f.name: min(getattr(self, f.name), getattr(other, f.name))
            for f in dataclasses.fields(Limits)
        }
        if all(value == getattr(self, key) for key, value in fields.items()):
            return self
        bounded = Limits(**fields)
        return (
            _ReplayLimits(**fields, sender=self, bounded=bounded) if replay else bounded
        )


@dataclass(frozen=True, kw_only=True)
class _ReplayLimits(Limits):
    """Private admission policy during reconstruction of one recorded interval."""

    sender: Limits
    bounded: Limits


class _Channels(t.NamedTuple):
    r: int
    g: int
    b: int


class RGB(_Channels):
    """A direct color with immutable red, green and blue channels from 0 to 255."""

    __slots__ = ()
    __repr__ = tuple.__repr__

    def __new__(cls, r: int, g: int, b: int) -> t.Self:
        """Construct a color from three unsigned 8-bit channels."""
        if not all(
            isinstance(channel, int) and not isinstance(channel, bool)
            for channel in (r, g, b)
        ):
            msg = "RGB channels must be integers"
            raise TypeError(msg)
        if not all(0 <= channel <= 255 for channel in (r, g, b)):
            msg = f"RGB channels must be in 0..255, got ({r}, {g}, {b})"
            raise ValueError(msg)
        return super().__new__(cls, int(r), int(g), int(b))

    @classmethod
    def _make(cls, iterable: abc.Iterable[int]) -> t.Self:
        """Validate channels on named-tuple replacement as well as construction."""
        r, g, b = iterable
        return cls(r, g, b)


_BASE: tuple[RGB, ...] = tuple(
    RGB(r, g, b)
    for r, g, b in (
        (0, 0, 0),
        (205, 0, 0),
        (0, 205, 0),
        (205, 205, 0),
        (0, 0, 238),
        (205, 0, 205),
        (0, 205, 205),
        (229, 229, 229),
        (127, 127, 127),
        (255, 0, 0),
        (0, 255, 0),
        (255, 255, 0),
        (92, 92, 255),
        (255, 0, 255),
        (0, 255, 255),
        (255, 255, 255),
    )
)
_LEVELS = (0, 95, 135, 175, 215, 255)
_PALETTE: tuple[RGB, ...] = (
    _BASE
    + tuple(RGB(r, g, b) for r in _LEVELS for g in _LEVELS for b in _LEVELS)
    + tuple(RGB(v, v, v) for v in range(8, 239, 10))
)


class ColorScheme(enum.IntEnum):
    """Host color scheme reported by a private DSR query or theme update."""

    DARK = 1
    LIGHT = 2


_FOREGROUND = RGB(229, 229, 229)
_BACKGROUND = RGB(30, 30, 30)


def _theme_rgb(value: abc.Sequence[int], field: str) -> RGB:
    if isinstance(value, RGB):
        return value
    channels = tuple(itertools.islice(value, 4))
    if len(channels) == 3 and all(
        isinstance(c, int) and not isinstance(c, bool) for c in channels
    ):
        r, g, b = map(int, channels)
        if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
            return RGB(r, g, b)
    msg = f"{field} requires three integer RGB components in 0..255"
    raise ValueError(msg)


def _theme_palette(palette: abc.Sequence[abc.Sequence[int]]) -> tuple[RGB, ...]:
    captured = (
        _PALETTE
        if palette is _PALETTE
        else tuple(
            _theme_rgb(color, "palette entry")
            for color in itertools.islice(palette, 257)
        )
    )
    if len(captured) != 256:
        msg = "theme requires 256 palette entries"
        raise ValueError(msg)
    return captured


@dataclass(frozen=True, kw_only=True, init=False)
class Theme:
    """The captured foreground, background, cursor and indexed palette."""

    foreground: RGB = _FOREGROUND
    background: RGB = _BACKGROUND
    cursor: RGB = _FOREGROUND
    palette: tuple[RGB, ...] = _PALETTE
    scheme: t.Literal["light", "dark"] = "dark"

    def __init__(
        self,
        *,
        foreground: abc.Sequence[int] = _FOREGROUND,
        background: abc.Sequence[int] = _BACKGROUND,
        cursor: abc.Sequence[int] = _FOREGROUND,
        palette: abc.Sequence[abc.Sequence[int]] = _PALETTE,
        scheme: t.Literal["light", "dark"] | ColorScheme = "dark",
    ) -> None:
        """Capture each RGB triplet and the light or dark host preference."""
        if isinstance(scheme, ColorScheme):
            scheme = "dark" if scheme is ColorScheme.DARK else "light"
        elif not isinstance(scheme, str):
            msg = "scheme requires a ColorScheme or the string 'light' or 'dark'"
            raise TypeError(msg)
        elif scheme not in ("light", "dark"):
            msg = f"unknown theme scheme {scheme!r}"
            raise ValueError(msg)
        object.__setattr__(self, "foreground", _theme_rgb(foreground, "foreground"))
        object.__setattr__(self, "background", _theme_rgb(background, "background"))
        object.__setattr__(self, "cursor", _theme_rgb(cursor, "cursor"))
        object.__setattr__(self, "palette", _theme_palette(palette))
        object.__setattr__(self, "scheme", scheme)

    def replace(
        self,
        *,
        foreground: abc.Sequence[int] | None = None,
        background: abc.Sequence[int] | None = None,
        cursor: abc.Sequence[int] | None = None,
        palette: abc.Sequence[abc.Sequence[int]] | None = None,
        palette_overrides: abc.Mapping[int, abc.Sequence[int]] | None = None,
        scheme: t.Literal["light", "dark"] | ColorScheme | None = None,
    ) -> Theme:
        """Return a copy of this theme with selected colors or palette entries."""
        next_palette: abc.Sequence[abc.Sequence[int]] = (
            self.palette if palette is None else palette
        )
        if palette_overrides is not None:
            updated = list(self.palette if palette is None else _theme_palette(palette))
            for index, color in palette_overrides.items():
                if isinstance(index, bool) or not isinstance(index, int):
                    msg = "palette override index must be an integer in 0..255"
                    raise TypeError(msg)
                if not 0 <= index < 256:
                    msg = f"palette override index must be in 0..255, got {index}"
                    raise ValueError(msg)
                updated[index] = _theme_rgb(color, f"palette_overrides[{index}]")
            next_palette = tuple(updated)
        return Theme(
            foreground=self.foreground if foreground is None else foreground,
            background=self.background if background is None else background,
            cursor=self.cursor if cursor is None else cursor,
            palette=next_palette,
            scheme=self.scheme if scheme is None else scheme,
        )

    def __repr__(self) -> str:
        """Render non-default theme attributes concisely."""
        if self == _DEFAULT_THEME:
            return "Theme()"
        parts: list[str] = []
        if self.foreground != _DEFAULT_THEME.foreground:
            parts.append(f"foreground={self.foreground!r}")
        if self.background != _DEFAULT_THEME.background:
            parts.append(f"background={self.background!r}")
        if self.cursor != _DEFAULT_THEME.cursor:
            parts.append(f"cursor={self.cursor!r}")
        if self.palette != _DEFAULT_THEME.palette:
            changed = sum(
                a != b
                for a, b in zip(self.palette, _DEFAULT_THEME.palette, strict=True)
            )
            parts.append(f"palette=<{changed} custom>")
        if self.scheme != _DEFAULT_THEME.scheme:
            parts.append(f"scheme={self.scheme!r}")
        return f"Theme({', '.join(parts)})"


_DEFAULT_THEME = Theme()


@dataclass(frozen=True, kw_only=True)
class Config:
    """Initial wire encoding, history capacity, appearance and host controls."""

    profile: Profile = Profile()
    policy: Policy = Policy()
    limits: Limits = Limits()
    scrollback: int = 2000
    encoding: t.Literal["utf-8", "latin-1"] = "utf-8"
    newline_mode: bool = False
    theme: Theme = _DEFAULT_THEME

    def __post_init__(self) -> None:
        """Validate the requested encoding, Unicode version and history capacity."""
        _count(self.scrollback, "scrollback")
        if self.encoding not in {"utf-8", "latin-1"}:
            msg = f"unsupported parser encoding: {self.encoding!r}"
            raise ValueError(msg)

    def __repr__(self) -> str:
        """Render non-default configuration attributes concisely."""
        if self == _DEFAULT_CONFIG:
            return "Config()"
        parts = [
            f"{field.name}={value!r}"
            for field in dataclasses.fields(self)
            if (value := getattr(self, field.name))
            != getattr(_DEFAULT_CONFIG, field.name)
        ]
        return f"Config({', '.join(parts)})"


_DEFAULT_CONFIG = Config()

__all__ = [
    "RGB",
    "ColorScheme",
    "Config",
    "Identity",
    "InputBehavior",
    "Limits",
    "Policy",
    "Profile",
    "QueryBehavior",
    "ScreenBehavior",
    "Theme",
    "UnicodeBehavior",
]
