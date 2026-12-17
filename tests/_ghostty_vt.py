"""Clean-room ``ctypes`` wrapper for ``libghostty-vt`` 1.0+ and determinism checks.

Derived strictly from MIT-licensed ``ghostty/vt.h`` 1.0 public C ABI headers.
"""

from __future__ import annotations

import ctypes
import json
import os
import pathlib
import typing as t
from dataclasses import dataclass

import libvt
from libvt.config import Config, Profile
from libvt.frame import Cell, Cursor, Frame
from libvt.modes import DecMode
from libvt.profiles import DEFAULT, GHOSTTY
from libvt.style import RGB, AnsiColor, Color, Indexed, Style, UnderlineStyle

GHOSTTY_SUCCESS = 0
GHOSTTY_POINT_TAG_ACTIVE = 0
GHOSTTY_POINT_TAG_HISTORY = 3

_WRITE_PTY_FN = ctypes.CFUNCTYPE(
    None,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_size_t,
)


class _GhosttyColorRgb(ctypes.Structure):
    _fields_ = (
        ("r", ctypes.c_uint8),
        ("g", ctypes.c_uint8),
        ("b", ctypes.c_uint8),
    )


class _GhosttyModeConfig(ctypes.Structure):
    _fields_ = (
        ("mode", ctypes.c_uint16),
        ("value", ctypes.c_bool),
    )


class _GhosttyPointCoordinate(ctypes.Structure):
    _fields_ = (
        ("x", ctypes.c_uint16),
        ("y", ctypes.c_uint32),
    )


class _GhosttyPointValue(ctypes.Union):
    _fields_ = (
        ("coordinate", _GhosttyPointCoordinate),
        ("_padding", ctypes.c_uint64 * 2),
    )


class _GhosttyPoint(ctypes.Structure):
    _fields_ = (
        ("tag", ctypes.c_int),
        ("value", _GhosttyPointValue),
    )


class _GhosttyGridRef(ctypes.Structure):
    _fields_ = (
        ("node", ctypes.c_void_p),
        ("x", ctypes.c_uint16),
        ("y", ctypes.c_uint16),
    )


class _GhosttySelection(ctypes.Structure):
    _fields_ = (
        ("start", _GhosttyGridRef),
        ("end", _GhosttyGridRef),
        ("rectangle", ctypes.c_bool),
    )


class _GhosttyStyleColorValue(ctypes.Union):
    _fields_ = (
        ("palette", ctypes.c_uint8),
        ("rgb", _GhosttyColorRgb),
    )


class _GhosttyStyleColor(ctypes.Structure):
    _fields_ = (
        ("tag", ctypes.c_uint8),
        ("value", _GhosttyStyleColorValue),
    )


class _GhosttyStyle(ctypes.Structure):
    _fields_ = (
        ("fg_color", _GhosttyStyleColor),
        ("bg_color", _GhosttyStyleColor),
        ("underline_color", _GhosttyStyleColor),
        ("flags", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
    )


type _NormalizedColor = tuple[str, int] | tuple[str, int, int, int] | None
type _CellShape = tuple[int, str]
type _NormalizedStyle = tuple[
    _NormalizedColor,
    _NormalizedColor,
    _NormalizedColor,
    bool,
    bool,
    bool,
    int,
    bool,
    bool,
    bool,
    bool,
    bool,
]


def _normalize_ghostty_color(color: _GhosttyStyleColor) -> _NormalizedColor:
    if color.tag == 0:
        return None
    if color.tag == 1:
        return ("palette", int(color.value.palette))
    if color.tag == 2:
        rgb = color.value.rgb
        return ("rgb", int(rgb.r), int(rgb.g), int(rgb.b))
    msg = f"unsupported GhosttyStyleColor tag: {color.tag}"
    raise ValueError(msg)


def _normalize_ghostty_style(style: _GhosttyStyle) -> _NormalizedStyle:
    flags = int(style.flags)
    return (
        _normalize_ghostty_color(style.fg_color),
        _normalize_ghostty_color(style.bg_color),
        _normalize_ghostty_color(style.underline_color),
        bool(flags & (1 << 0)),
        bool(flags & (1 << 2)),
        bool(flags & (1 << 1)),
        (flags >> 8) & 0x7,
        bool(flags & (1 << 3)),
        bool(flags & (1 << 4)),
        bool(flags & (1 << 5)),
        bool(flags & (1 << 6)),
        bool(flags & (1 << 7)),
    )


def _normalize_libvt_color(color: Color) -> _NormalizedColor:
    if color is None:
        return None
    if isinstance(color, AnsiColor):
        return ("palette", int(color))
    if isinstance(color, Indexed):
        return ("palette", color.index)
    if isinstance(color, RGB):
        return ("rgb", color.r, color.g, color.b)
    msg = f"unsupported libvt color: {color!r}"
    raise ValueError(msg)


def _normalize_libvt_style(style: Style) -> _NormalizedStyle:
    return (
        _normalize_libvt_color(style.fg),
        _normalize_libvt_color(style.bg),
        _normalize_libvt_color(style.underline_color),
        style.bold,
        style.dim,
        style.italic,
        int(UnderlineStyle(style.underline)),
        style.blink,
        style.reverse,
        style.conceal,
        style.strike,
        style.overline,
    )


def _normalize_ghostty_wide(
    wide: int,
    *,
    narrow_val: int,
    wide_val: int,
    tail_val: int,
    head_val: int,
) -> _CellShape:
    if wide == narrow_val:
        return (1, "normal")
    if wide == wide_val:
        return (2, "wide")
    if wide == tail_val:
        return (0, "continuation")
    if wide == head_val:
        return (0, "spacer")
    msg = f"unsupported GhosttyCellWide value: {wide!r}"
    raise ValueError(msg)


def _normalize_libvt_cell_shape(cell: Cell) -> _CellShape:
    return (cell.width, cell.role)


def _libvt_config(profile: Profile, scrollback: int) -> Config:
    """Build the one ``libvt`` configuration shared by both sides of a comparison."""
    return Config(profile=profile, scrollback=scrollback)


def _cursor(frame: Frame) -> Cursor:
    """Read the cursor that every published or working frame carries."""
    cursor = frame.cursor
    assert cursor is not None
    return cursor


def pack_ghostty_mode(value: int, *, ansi: bool = False) -> int:
    """Pack a mode number and ANSI/DEC flag into a 16-bit ``GhosttyMode``.

    Parameters
    ----------
    value : int
        Numeric mode identifier in ``0..32767``.
    ansi : bool, default False
        ``True`` for ANSI modes, ``False`` for ``?``-prefixed DEC private modes.

    Returns
    -------
    int
        Packed ``uint16_t`` matching ``ghostty_mode_new(value, ansi)``.

    References
    ----------
    - `ghostty-org/ghostty include/ghostty/vt/modes.h — ghostty_mode_new (vt-1.0.1)
      <https://github.com/ghostty-org/ghostty/blob/vt-1.0.1/include/ghostty/vt/modes.h#L115-L117>`__

    Examples
    --------
    >>> pack_ghostty_mode(2027, ansi=False)
    2027
    >>> pack_ghostty_mode(4, ansi=True)
    32772
    """
    return (value & 0x7FFF) | ((1 if ansi else 0) << 15)


@dataclass(frozen=True, slots=True, kw_only=True)
class TraceStep:
    """One deterministic event in a differential terminal session trace."""

    kind: t.Literal["write", "resize", "checkpoint"]
    data: bytes = b""
    rows: int = 0
    cols: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordedTrace:
    """Named differential session trace loaded from ``.jsonl`` fixtures."""

    name: str
    rows: int
    cols: int
    steps: tuple[TraceStep, ...]
    scrollback: int = 200
    profile: Profile = DEFAULT
    compare_scrollback: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class OracleSnapshot:
    """Normalized state read from ``libvt`` or ``libghostty-vt`` at ground."""

    lines: tuple[str, ...]
    wraps: tuple[bool, ...]
    styles: tuple[tuple[_NormalizedStyle, ...], ...]
    cell_shapes: tuple[tuple[_CellShape, ...], ...]
    scrollback_rows: int
    history_lines: tuple[str, ...]
    history_wraps: tuple[bool, ...]
    history_styles: tuple[tuple[_NormalizedStyle, ...], ...]
    history_shapes: tuple[tuple[_CellShape, ...], ...]
    cursor_row: int
    cursor_col: int
    pending_wrap: bool
    alt_screen: bool
    at_ground: bool
    sync_output: bool
    replies: bytes


class GhosttyVtLibrary:
    """Loaded ``libghostty-vt`` shared library with 1.0 C ABI bindings."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._lib = ctypes.CDLL(str(self.path))
        self._bind_functions()
        self._manifest = self._load_manifest()

    def _bind_functions(self) -> None:
        lib = self._lib
        lib.ghostty_terminal_new.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_uint16,
            ctypes.c_uint16,
        ]
        lib.ghostty_terminal_new.restype = ctypes.c_int
        lib.ghostty_terminal_free.argtypes = [ctypes.c_void_p]
        lib.ghostty_terminal_free.restype = None
        lib.ghostty_terminal_resize.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_uint16,
            ctypes.c_uint32,
            ctypes.c_uint32,
        ]
        lib.ghostty_terminal_resize.restype = ctypes.c_int
        lib.ghostty_terminal_set.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.ghostty_terminal_set.restype = ctypes.c_int
        lib.ghostty_terminal_get.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.ghostty_terminal_get.restype = ctypes.c_int
        lib.ghostty_terminal_grid_ref.argtypes = [
            ctypes.c_void_p,
            _GhosttyPoint,
            ctypes.POINTER(_GhosttyGridRef),
        ]
        lib.ghostty_terminal_grid_ref.restype = ctypes.c_int
        lib.ghostty_grid_ref_style.argtypes = [
            ctypes.POINTER(_GhosttyGridRef),
            ctypes.POINTER(_GhosttyStyle),
        ]
        lib.ghostty_grid_ref_style.restype = ctypes.c_int
        lib.ghostty_grid_ref_cell.argtypes = [
            ctypes.POINTER(_GhosttyGridRef),
            ctypes.POINTER(ctypes.c_uint64),
        ]
        lib.ghostty_grid_ref_cell.restype = ctypes.c_int
        lib.ghostty_grid_ref_row.argtypes = [
            ctypes.POINTER(_GhosttyGridRef),
            ctypes.POINTER(ctypes.c_uint64),
        ]
        lib.ghostty_grid_ref_row.restype = ctypes.c_int
        lib.ghostty_cell_get.argtypes = [
            ctypes.c_uint64,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.ghostty_cell_get.restype = ctypes.c_int
        lib.ghostty_row_get.argtypes = [
            ctypes.c_uint64,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.ghostty_row_get.restype = ctypes.c_int
        lib.ghostty_terminal_vt_write.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_size_t,
        ]
        lib.ghostty_terminal_vt_write.restype = None

        lib.ghostty_formatter_terminal_new.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        lib.ghostty_formatter_terminal_new.restype = ctypes.c_int
        lib.ghostty_formatter_set.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.ghostty_formatter_set.restype = ctypes.c_int
        lib.ghostty_formatter_format_alloc.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8)),
            ctypes.POINTER(ctypes.c_size_t),
        ]
        lib.ghostty_formatter_format_alloc.restype = ctypes.c_int
        lib.ghostty_formatter_free.argtypes = [ctypes.c_void_p]
        lib.ghostty_formatter_free.restype = None
        lib.ghostty_free.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_size_t,
        ]
        lib.ghostty_free.restype = None
        if hasattr(lib, "ghostty_type_json"):
            lib.ghostty_type_json.argtypes = []
            lib.ghostty_type_json.restype = ctypes.c_char_p

    def _load_manifest(self) -> dict[str, t.Any]:
        if hasattr(self._lib, "ghostty_type_json"):
            raw = self._lib.ghostty_type_json()
            if raw:
                return json.loads(raw.decode("utf-8"))
        return {}

    def enum_val(self, type_name: str, key: str, default: int) -> int:
        """Resolve an enum constant from ``ghostty_type_json()`` or *default*."""
        types_map = self._manifest.get("types", {})
        values = types_map.get(type_name, {}).get("values", {})
        val = values.get(key)
        return int(val) if isinstance(val, int) else default


class GhosttyVtSession:
    """Normalized ``GhosttyTerminal`` session aligned with the default profile."""

    def __init__(
        self,
        library: GhosttyVtLibrary,
        *,
        rows: int,
        cols: int,
        scrollback: int = 1000,
        profile: Profile = DEFAULT,
    ) -> None:
        self._lib_wrap = library
        self._lib = library._lib
        self._replies = bytearray()
        self._write_cb: object = None
        self._handle = ctypes.c_void_p()
        rc = self._lib.ghostty_terminal_new(
            None,
            ctypes.byref(self._handle),
            cols,
            rows,
        )
        self._check(rc, "ghostty_terminal_new")
        try:
            self._configure(scrollback=scrollback, profile=profile)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _check(rc: int, op: str) -> None:
        if rc != GHOSTTY_SUCCESS:
            msg = f"{op} failed with GhosttyResult={rc}"
            raise RuntimeError(msg)

    def _configure(self, *, scrollback: int, profile: Profile) -> None:
        library = self._lib_wrap

        def _on_write(
            _term: int | None,
            _ud: int | None,
            ptr: t.Any,
            length: int,
        ) -> None:
            if length > 0:
                self._replies.extend(ctypes.string_at(ptr, length))

        write_cb = _WRITE_PTY_FN(_on_write)
        self._write_cb = write_cb
        opt_write = library.enum_val("GhosttyTerminalOption", "WRITE_PTY", 2)
        opt_fg = library.enum_val("GhosttyTerminalOption", "COLOR_FOREGROUND", 12)
        opt_bg = library.enum_val("GhosttyTerminalOption", "COLOR_BACKGROUND", 13)
        opt_cur = library.enum_val("GhosttyTerminalOption", "COLOR_CURSOR", 14)
        opt_sb_bytes = library.enum_val(
            "GhosttyTerminalOption",
            "SCROLLBACK_MAX_BYTES",
            28,
        )
        opt_sb_lines = library.enum_val(
            "GhosttyTerminalOption",
            "SCROLLBACK_MAX_LINES",
            29,
        )
        opt_mode_def = library.enum_val("GhosttyTerminalOption", "MODE_DEFAULT", 34)

        self._check(
            self._lib.ghostty_terminal_set(
                self._handle,
                opt_write,
                ctypes.cast(write_cb, ctypes.c_void_p),
            ),
            "ghostty_terminal_set(WRITE_PTY)",
        )
        config = _libvt_config(profile, scrollback)
        fg = _GhosttyColorRgb(*config.theme.foreground)
        bg = _GhosttyColorRgb(*config.theme.background)
        cur = _GhosttyColorRgb(*config.theme.cursor)
        self._check(
            self._lib.ghostty_terminal_set(self._handle, opt_fg, ctypes.byref(fg)),
            "ghostty_terminal_set(COLOR_FOREGROUND)",
        )
        self._check(
            self._lib.ghostty_terminal_set(self._handle, opt_bg, ctypes.byref(bg)),
            "ghostty_terminal_set(COLOR_BACKGROUND)",
        )
        self._check(
            self._lib.ghostty_terminal_set(self._handle, opt_cur, ctypes.byref(cur)),
            "ghostty_terminal_set(COLOR_CURSOR)",
        )

        max_size = ctypes.c_size_t((1 << (ctypes.sizeof(ctypes.c_size_t) * 8)) - 1)
        sb_lines = ctypes.c_size_t(scrollback)
        self._check(
            self._lib.ghostty_terminal_set(
                self._handle,
                opt_sb_bytes,
                ctypes.byref(max_size),
            ),
            "ghostty_terminal_set(SCROLLBACK_MAX_BYTES)",
        )
        self._check(
            self._lib.ghostty_terminal_set(
                self._handle,
                opt_sb_lines,
                ctypes.byref(sb_lines),
            ),
            "ghostty_terminal_set(SCROLLBACK_MAX_LINES)",
        )

        probe_term = libvt.Terminal(rows=1, cols=1, config=config)
        mode_2027 = _GhosttyModeConfig(
            pack_ghostty_mode(2027, ansi=False),
            DecMode.GRAPHEME_CLUSTERING in probe_term.frame.modes,
        )
        self._check(
            self._lib.ghostty_terminal_set(
                self._handle,
                opt_mode_def,
                ctypes.byref(mode_2027),
            ),
            "ghostty_terminal_set(MODE_DEFAULT ?2027)",
        )

    def close(self) -> None:
        """Release the underlying ``GhosttyTerminal`` handle and callback cycle."""
        if self._handle.value:
            self._lib.ghostty_terminal_free(self._handle)
            self._handle = ctypes.c_void_p()
        self._write_cb = None

    def __enter__(self) -> t.Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def feed(self, data: bytes) -> None:
        """Write raw VT bytes into ``ghostty_terminal_vt_write``."""
        if not data:
            return
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        self._lib.ghostty_terminal_vt_write(self._handle, buf, len(data))

    def resize(self, *, rows: int, cols: int) -> None:
        """Resize the terminal grid in cells."""
        self._check(
            self._lib.ghostty_terminal_resize(self._handle, cols, rows, 8, 16),
            "ghostty_terminal_resize",
        )

    def drain_replies(self) -> bytes:
        """Return and clear accumulated PTY response bytes."""
        out = bytes(self._replies)
        self._replies.clear()
        return out

    def _read_grid_region(
        self,
        *,
        point_tag: int,
        row_count: int,
        col_count: int,
    ) -> tuple[
        tuple[str, ...],
        tuple[bool, ...],
        tuple[tuple[_NormalizedStyle, ...], ...],
        tuple[tuple[_CellShape, ...], ...],
    ]:
        if row_count <= 0 or col_count <= 0:
            return (), (), (), ()
        lw = self._lib_wrap
        sel = _GhosttySelection()
        start_pt = _GhosttyPoint(
            tag=point_tag,
            value=_GhosttyPointValue(coordinate=_GhosttyPointCoordinate(x=0, y=0)),
        )
        end_pt = _GhosttyPoint(
            tag=point_tag,
            value=_GhosttyPointValue(
                coordinate=_GhosttyPointCoordinate(
                    x=col_count - 1,
                    y=row_count - 1,
                ),
            ),
        )
        self._check(
            self._lib.ghostty_terminal_grid_ref(
                self._handle,
                start_pt,
                ctypes.byref(sel.start),
            ),
            f"ghostty_terminal_grid_ref(start, tag={point_tag})",
        )
        self._check(
            self._lib.ghostty_terminal_grid_ref(
                self._handle,
                end_pt,
                ctypes.byref(sel.end),
            ),
            f"ghostty_terminal_grid_ref(end, tag={point_tag})",
        )

        fmt = ctypes.c_void_p()
        self._check(
            self._lib.ghostty_formatter_terminal_new(
                None,
                ctypes.byref(fmt),
                self._handle,
            ),
            "ghostty_formatter_terminal_new",
        )
        try:
            # Match Snapshot.lines, which preserves spaces printed by the application.
            trim = ctypes.c_bool(False)
            self._check(
                self._lib.ghostty_formatter_set(
                    fmt,
                    lw.enum_val("GhosttyFormatterOption", "TRIM", 3),
                    ctypes.byref(trim),
                ),
                "ghostty_formatter_set(TRIM)",
            )
            opt_sel = lw.enum_val("GhosttyFormatterOption", "SELECTION", 4)
            self._check(
                self._lib.ghostty_formatter_set(fmt, opt_sel, ctypes.byref(sel)),
                "ghostty_formatter_set(SELECTION)",
            )
            out_ptr = ctypes.POINTER(ctypes.c_uint8)()
            out_len = ctypes.c_size_t(0)
            self._check(
                self._lib.ghostty_formatter_format_alloc(
                    fmt,
                    None,
                    ctypes.byref(out_ptr),
                    ctypes.byref(out_len),
                ),
                "ghostty_formatter_format_alloc",
            )
            try:
                raw_text = (
                    ctypes.string_at(out_ptr, out_len.value).decode(
                        "utf-8",
                        errors="replace",
                    )
                    if out_len.value > 0
                    else ""
                )
            finally:
                self._lib.ghostty_free(None, out_ptr, out_len.value)
        finally:
            self._lib.ghostty_formatter_free(fmt)

        split_lines = raw_text.split("\n") if raw_text else []
        padded = tuple(
            split_lines[r] if r < len(split_lines) else "" for r in range(row_count)
        )
        grid_styles: list[tuple[_NormalizedStyle, ...]] = []
        grid_shapes: list[tuple[_CellShape, ...]] = []
        row_wraps: list[bool] = []
        cell_ref = _GhosttyGridRef()
        cell_style = _GhosttyStyle()
        cell_val = ctypes.c_uint64(0)
        row_val = ctypes.c_uint64(0)
        wrap_val = ctypes.c_bool(False)
        wide_val = ctypes.c_int(0)
        content_tag = ctypes.c_int(0)
        bg_palette = ctypes.c_uint8(0)
        bg_rgb = _GhosttyColorRgb()
        cell_data_tag = lw.enum_val("GhosttyCellData", "CONTENT_TAG", 2)
        cell_data_wide = lw.enum_val("GhosttyCellData", "WIDE", 3)
        cell_data_pal = lw.enum_val("GhosttyCellData", "COLOR_PALETTE", 10)
        cell_data_rgb = lw.enum_val("GhosttyCellData", "COLOR_RGB", 11)
        wide_narrow = lw.enum_val("GhosttyCellWide", "NARROW", 0)
        wide_wide = lw.enum_val("GhosttyCellWide", "WIDE", 1)
        wide_tail = lw.enum_val("GhosttyCellWide", "SPACER_TAIL", 2)
        wide_head = lw.enum_val("GhosttyCellWide", "SPACER_HEAD", 3)
        tag_bg_pal = lw.enum_val("GhosttyCellContentTag", "BG_COLOR_PALETTE", 2)
        tag_bg_rgb = lw.enum_val("GhosttyCellContentTag", "BG_COLOR_RGB", 3)
        row_data_wrap = lw.enum_val("GhosttyRowData", "WRAP", 1)
        default_flags = (False, False, False, 0, False, False, False, False, False)
        for r in range(row_count):
            row_styles: list[_NormalizedStyle] = []
            row_shapes: list[_CellShape] = []
            for c in range(col_count):
                pt = _GhosttyPoint(
                    tag=point_tag,
                    value=_GhosttyPointValue(
                        coordinate=_GhosttyPointCoordinate(x=c, y=r),
                    ),
                )
                self._check(
                    self._lib.ghostty_terminal_grid_ref(
                        self._handle,
                        pt,
                        ctypes.byref(cell_ref),
                    ),
                    f"ghostty_terminal_grid_ref({point_tag}, {r},{c})",
                )
                if c == 0:
                    self._check(
                        self._lib.ghostty_grid_ref_row(
                            ctypes.byref(cell_ref),
                            ctypes.byref(row_val),
                        ),
                        f"ghostty_grid_ref_row({point_tag}, {r})",
                    )
                    self._check(
                        self._lib.ghostty_row_get(
                            row_val,
                            row_data_wrap,
                            ctypes.byref(wrap_val),
                        ),
                        f"ghostty_row_get(WRAP, {point_tag}, {r})",
                    )
                    row_wraps.append(bool(wrap_val.value))
                self._check(
                    self._lib.ghostty_grid_ref_cell(
                        ctypes.byref(cell_ref),
                        ctypes.byref(cell_val),
                    ),
                    f"ghostty_grid_ref_cell({point_tag}, {r},{c})",
                )
                self._check(
                    self._lib.ghostty_cell_get(
                        cell_val,
                        cell_data_wide,
                        ctypes.byref(wide_val),
                    ),
                    f"ghostty_cell_get(WIDE, {point_tag}, {r},{c})",
                )
                row_shapes.append(
                    _normalize_ghostty_wide(
                        wide_val.value,
                        narrow_val=wide_narrow,
                        wide_val=wide_wide,
                        tail_val=wide_tail,
                        head_val=wide_head,
                    )
                )
                self._check(
                    self._lib.ghostty_cell_get(
                        cell_val,
                        cell_data_tag,
                        ctypes.byref(content_tag),
                    ),
                    f"ghostty_cell_get(CONTENT_TAG, {point_tag}, {r},{c})",
                )
                if content_tag.value == tag_bg_pal:
                    self._check(
                        self._lib.ghostty_cell_get(
                            cell_val,
                            cell_data_pal,
                            ctypes.byref(bg_palette),
                        ),
                        f"ghostty_cell_get(COLOR_PALETTE, {point_tag}, {r},{c})",
                    )
                    row_styles.append(
                        (None, ("palette", int(bg_palette.value)), None, *default_flags)
                    )
                elif content_tag.value == tag_bg_rgb:
                    self._check(
                        self._lib.ghostty_cell_get(
                            cell_val,
                            cell_data_rgb,
                            ctypes.byref(bg_rgb),
                        ),
                        f"ghostty_cell_get(COLOR_RGB, {point_tag}, {r},{c})",
                    )
                    row_styles.append(
                        (
                            None,
                            ("rgb", int(bg_rgb.r), int(bg_rgb.g), int(bg_rgb.b)),
                            None,
                            *default_flags,
                        )
                    )
                else:
                    self._check(
                        self._lib.ghostty_grid_ref_style(
                            ctypes.byref(cell_ref),
                            ctypes.byref(cell_style),
                        ),
                        f"ghostty_grid_ref_style({point_tag}, {r},{c})",
                    )
                    row_styles.append(_normalize_ghostty_style(cell_style))
            grid_styles.append(tuple(row_styles))
            grid_shapes.append(tuple(row_shapes))
        return padded, tuple(row_wraps), tuple(grid_styles), tuple(grid_shapes)

    def snapshot(self) -> OracleSnapshot:
        """Read normalized grid, history, mode, cursor, and ground state."""
        lw = self._lib_wrap
        cols = ctypes.c_uint16()
        rows = ctypes.c_uint16()
        cx = ctypes.c_uint16()
        cy = ctypes.c_uint16()
        pw = ctypes.c_bool()
        scr = ctypes.c_int()
        sb_rows = ctypes.c_size_t()
        ground = ctypes.c_bool(True)
        sync_cfg = _GhosttyModeConfig(
            mode=pack_ghostty_mode(int(DecMode.SYNC_OUTPUT), ansi=False),
            value=False,
        )

        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "COLS", 1),
                ctypes.byref(cols),
            ),
            "ghostty_terminal_get(COLS)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "ROWS", 2),
                ctypes.byref(rows),
            ),
            "ghostty_terminal_get(ROWS)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "CURSOR_X", 3),
                ctypes.byref(cx),
            ),
            "ghostty_terminal_get(CURSOR_X)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "CURSOR_Y", 4),
                ctypes.byref(cy),
            ),
            "ghostty_terminal_get(CURSOR_Y)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "CURSOR_PENDING_WRAP", 5),
                ctypes.byref(pw),
            ),
            "ghostty_terminal_get(CURSOR_PENDING_WRAP)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "ACTIVE_SCREEN", 6),
                ctypes.byref(scr),
            ),
            "ghostty_terminal_get(ACTIVE_SCREEN)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "SCROLLBACK_ROWS", 15),
                ctypes.byref(sb_rows),
            ),
            "ghostty_terminal_get(SCROLLBACK_ROWS)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "MODE", 37),
                ctypes.byref(sync_cfg),
            ),
            "ghostty_terminal_get(MODE 2026)",
        )
        self._check(
            self._lib.ghostty_terminal_get(
                self._handle,
                lw.enum_val("GhosttyTerminalData", "VT_GROUND", 38),
                ctypes.byref(ground),
            ),
            "ghostty_terminal_get(VT_GROUND)",
        )

        active_tag = lw.enum_val("GhosttyPointTag", "ACTIVE", GHOSTTY_POINT_TAG_ACTIVE)
        history_tag = lw.enum_val(
            "GhosttyPointTag", "HISTORY", GHOSTTY_POINT_TAG_HISTORY
        )
        lines, wraps, styles, cell_shapes = self._read_grid_region(
            point_tag=active_tag,
            row_count=rows.value,
            col_count=cols.value,
        )
        hist_lines, hist_wraps, hist_styles, hist_shapes = self._read_grid_region(
            point_tag=history_tag,
            row_count=sb_rows.value,
            col_count=cols.value,
        )
        return OracleSnapshot(
            lines=lines,
            wraps=wraps,
            styles=styles,
            cell_shapes=cell_shapes,
            scrollback_rows=sb_rows.value,
            history_lines=hist_lines,
            history_wraps=hist_wraps,
            history_styles=hist_styles,
            history_shapes=hist_shapes,
            cursor_row=cy.value,
            cursor_col=cx.value,
            pending_wrap=bool(pw.value),
            alt_screen=scr.value == 1,
            at_ground=bool(ground.value),
            sync_output=bool(sync_cfg.value),
            replies=self.drain_replies(),
        )


def load_optional_ghostty_vt() -> GhosttyVtLibrary | None:
    """Load ``libghostty-vt`` when ``LIBGHOSTTY_VT_PATH`` is configured.

    Returns ``None`` when ``LIBGHOSTTY_VT_PATH`` is unset or blank so local
    runs without a native toolchain skip optional differential tests. Raises
    :exc:`FileNotFoundError` when ``LIBGHOSTTY_VT_PATH`` is set to a missing
    path so configured parity jobs cannot silently skip.
    """
    raw = os.environ.get("LIBGHOSTTY_VT_PATH", "").strip()
    if not raw:
        return None
    path = pathlib.Path(raw)
    if not path.is_file():
        msg = f"LIBGHOSTTY_VT_PATH does not point to an existing file: {path}"
        raise FileNotFoundError(msg)
    return GhosttyVtLibrary(path)


def _require_int(
    raw: dict[str, object],
    key: str,
    *,
    minimum: int,
    default: int | None = None,
) -> int:
    if key not in raw:
        if default is not None:
            return default
        msg = f"missing required integer field {key!r} in {raw!r}"
        raise ValueError(msg)
    val = raw[key]
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        msg = f"field {key!r} must be an int >= {minimum}, got {val!r}"
        raise ValueError(msg)
    return val


def _require_nonempty_str(raw: dict[str, object], key: str) -> str:
    val = raw.get(key)
    if not isinstance(val, str) or not val.strip():
        msg = f"field {key!r} must be a non-empty string, got {val!r}"
        raise ValueError(msg)
    return val


def _require_bool(raw: dict[str, object], key: str, *, default: bool) -> bool:
    if key not in raw:
        return default
    val = raw[key]
    if not isinstance(val, bool):
        msg = f"field {key!r} must be a bool, got {val!r}"
        raise TypeError(msg)
    return val


def _parse_step(raw: object) -> TraceStep:
    if not isinstance(raw, dict):
        msg = f"trace step must be a JSON object, got {raw!r}"
        raise TypeError(msg)
    kind = raw.get("type")
    if kind == "write":
        has_hex = "hex" in raw
        has_utf8 = "utf8" in raw
        if has_hex == has_utf8:
            msg = f"write step requires exactly one of 'hex' or 'utf8', got {raw!r}"
            raise ValueError(msg)
        if has_hex:
            hex_str = raw["hex"]
            if not isinstance(hex_str, str):
                msg = f"write step 'hex' must be a string, got {hex_str!r}"
                raise ValueError(msg)
            return TraceStep(kind="write", data=bytes.fromhex(hex_str))
        utf8_str = raw["utf8"]
        if not isinstance(utf8_str, str):
            msg = f"write step 'utf8' must be a string, got {utf8_str!r}"
            raise ValueError(msg)
        return TraceStep(kind="write", data=utf8_str.encode("utf-8"))
    if kind == "resize":
        rows = _require_int(raw, "rows", minimum=1)
        cols = _require_int(raw, "cols", minimum=1)
        return TraceStep(kind="resize", rows=rows, cols=cols)
    if kind == "checkpoint":
        return TraceStep(kind="checkpoint")
    msg = f"unsupported trace step kind: {kind!r}"
    raise ValueError(msg)


def _resolve_profile(name: object) -> Profile:
    if name is None or name == "default":
        return DEFAULT
    if name == "ghostty":
        return GHOSTTY
    msg = f"unsupported trace profile: {name!r}"
    raise ValueError(msg)


def _build_trace(header: dict[str, object], raw_steps: list[object]) -> RecordedTrace:
    steps = tuple(_parse_step(item) for item in raw_steps)
    if not any(step.kind == "checkpoint" for step in steps):
        msg = f"trace {header.get('name')!r} must include at least one checkpoint step"
        raise ValueError(msg)
    return RecordedTrace(
        name=_require_nonempty_str(header, "name"),
        rows=_require_int(header, "rows", minimum=1),
        cols=_require_int(header, "cols", minimum=1),
        scrollback=_require_int(header, "scrollback", minimum=0, default=200),
        profile=_resolve_profile(header.get("profile")),
        compare_scrollback=_require_bool(header, "compare_scrollback", default=True),
        steps=steps,
    )


def load_jsonl_trace(path: pathlib.Path) -> RecordedTrace:
    """Load one multi-line ``.jsonl`` trace file (header + step lines)."""
    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if (
        not records
        or not isinstance(records[0], dict)
        or records[0].get("type") != "header"
    ):
        msg = f"{path}: first JSONL record must be an object with type='header'"
        raise ValueError(msg)
    return _build_trace(records[0], records[1:])


def load_corpus_jsonl(path: pathlib.Path) -> tuple[RecordedTrace, ...]:
    """Load a multi-session ``.jsonl`` file (one session record per line)."""
    traces: list[RecordedTrace] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if not isinstance(rec, dict):
            msg = f"{path}: corpus line must be a JSON object, got {rec!r}"
            raise TypeError(msg)
        raw_steps = rec.get("steps")
        if not isinstance(raw_steps, list):
            msg = f"{path}: corpus record requires a 'steps' list, got {rec!r}"
            raise TypeError(msg)
        traces.append(_build_trace(rec, raw_steps))
    return tuple(traces)


def assert_ghostty_differential_parity(
    library: GhosttyVtLibrary,
    trace: RecordedTrace,
    *,
    chunk_sizes: tuple[int | None, ...] = (None, 1),
) -> None:
    """Verify ``libvt`` matches ``libghostty-vt`` across whole and split feeds."""
    for chunk_size in chunk_sizes:
        vt = libvt.Terminal(
            rows=trace.rows,
            cols=trace.cols,
            config=_libvt_config(trace.profile, trace.scrollback),
        )
        with GhosttyVtSession(
            library,
            rows=trace.rows,
            cols=trace.cols,
            scrollback=trace.scrollback,
            profile=trace.profile,
        ) as gh:
            cp_idx = 0
            for step in trace.steps:
                if step.kind == "write":
                    if chunk_size is None or chunk_size <= 0:
                        vt.feed(step.data)
                        gh.feed(step.data)
                    else:
                        for idx in range(0, len(step.data), chunk_size):
                            chunk = step.data[idx : idx + chunk_size]
                            vt.feed(chunk)
                            gh.feed(chunk)
                elif step.kind == "resize":
                    vt.resize(rows=step.rows, cols=step.cols)
                    gh.resize(rows=step.rows, cols=step.cols)
                elif step.kind == "checkpoint":
                    ctx = f"{trace.name} chunk_size={chunk_size} cp={cp_idx}"
                    gh_snap = gh.snapshot()
                    # The working frame is the live state; ``vt.frame`` lags it
                    # while a ?2026 hold is open, and libghostty-vt has no hold.
                    vt_frame = vt.working_frame()
                    vt_cursor = _cursor(vt_frame)
                    vt_styles = tuple(
                        tuple(_normalize_libvt_style(cell.style) for cell in row)
                        for row in vt_frame
                    )
                    vt_shapes = tuple(
                        tuple(_normalize_libvt_cell_shape(cell) for cell in row)
                        for row in vt_frame
                    )
                    assert gh_snap.at_ground == vt.at_ground_state, ctx
                    assert gh_snap.alt_screen == (
                        vt_frame.buffer_kind == "alternate"
                    ), ctx
                    assert gh_snap.lines == vt_frame.lines, ctx
                    assert gh_snap.wraps == tuple(row.wrapped for row in vt_frame), ctx
                    assert gh_snap.styles == vt_styles, ctx
                    assert gh_snap.cell_shapes == vt_shapes, ctx
                    if trace.compare_scrollback:
                        vt_history_styles = tuple(
                            tuple(_normalize_libvt_style(cell.style) for cell in row)
                            for row in vt_frame.history
                        )
                        vt_history_shapes = tuple(
                            tuple(_normalize_libvt_cell_shape(cell) for cell in row)
                            for row in vt_frame.history
                        )
                        assert gh_snap.scrollback_rows == len(vt_frame.history), ctx
                        assert gh_snap.history_lines == tuple(
                            row.text for row in vt_frame.history
                        ), ctx
                        assert gh_snap.history_wraps == tuple(
                            row.wrapped for row in vt_frame.history
                        ), ctx
                        assert gh_snap.history_styles == vt_history_styles, ctx
                        assert gh_snap.history_shapes == vt_history_shapes, ctx
                    assert gh_snap.sync_output == (
                        DecMode.SYNC_OUTPUT in vt_frame.modes
                    ), ctx
                    assert (vt.sync_hold is not None) == gh_snap.sync_output, ctx
                    published = vt.frame
                    assert DecMode.SYNC_OUTPUT not in published.modes, ctx
                    if not gh_snap.sync_output:
                        assert published.lines == vt_frame.lines, ctx
                        assert tuple(row.wrapped for row in published) == tuple(
                            row.wrapped for row in vt_frame
                        ), ctx
                    assert (gh_snap.cursor_row, gh_snap.cursor_col) == (
                        vt_cursor.row,
                        vt_cursor.col,
                    ), ctx
                    assert gh_snap.pending_wrap == vt_cursor.pending_wrap, ctx
                    assert gh_snap.replies == vt.take_replies(), ctx
                    cp_idx += 1
            assert cp_idx > 0, f"{trace.name}: trace executed zero checkpoints"


def _snapshot_signature(frame: Frame) -> object:
    """Capture text, wrap flags, cell shapes, styles, links, and history."""
    return (
        tuple(
            (
                row.text,
                row.wrapped,
                tuple(
                    (cell.width, cell.role, cell.style, cell.hyperlink, cell.protected)
                    for cell in row
                ),
            )
            for row in frame
        ),
        tuple(
            (
                row.text,
                row.wrapped,
                tuple((cell.width, cell.role, cell.style) for cell in row),
                row.runs,
            )
            for row in frame.history
        ),
    )


def _run_libvt_trace(
    steps: t.Sequence[TraceStep],
    *,
    rows: int,
    cols: int,
    scrollback: int = 200,
    profile: Profile = DEFAULT,
    chunk_size: int | None,
) -> list[tuple[object, object, tuple[int, int, bool], bytes]]:
    term = libvt.Terminal(
        rows=rows, cols=cols, config=_libvt_config(profile, scrollback)
    )
    checkpoints: list[tuple[object, object, tuple[int, int, bool], bytes]] = []
    replies = bytearray()
    for step in steps:
        if step.kind == "write":
            if chunk_size is None or chunk_size <= 0:
                term.feed(step.data)
                replies.extend(term.take_replies())
            else:
                for idx in range(0, len(step.data), chunk_size):
                    term.feed(step.data[idx : idx + chunk_size])
                    # Interpose published-frame reads mid-chunk during ?2026 holds.
                    _ = term.frame.lines
                    replies.extend(term.take_replies())
        elif step.kind == "resize":
            term.resize(rows=step.rows, cols=step.cols)
            replies.extend(term.take_replies())
        elif step.kind == "checkpoint":
            working = term.working_frame()
            cur = _cursor(working)
            checkpoints.append(
                (
                    _snapshot_signature(working),
                    _snapshot_signature(term.frame),
                    (cur.row, cur.col, cur.pending_wrap),
                    bytes(replies),
                ),
            )
            replies.clear()
    return checkpoints


def assert_prefix_determinism(
    steps: t.Sequence[TraceStep],
    *,
    rows: int,
    cols: int,
    scrollback: int = 200,
    profile: Profile = DEFAULT,
) -> None:
    """Assert whole-write, 1-byte, and prime-chunk feeds yield identical states."""
    whole = _run_libvt_trace(
        steps,
        rows=rows,
        cols=cols,
        scrollback=scrollback,
        profile=profile,
        chunk_size=None,
    )
    bytewise = _run_libvt_trace(
        steps,
        rows=rows,
        cols=cols,
        scrollback=scrollback,
        profile=profile,
        chunk_size=1,
    )
    prime_3 = _run_libvt_trace(
        steps,
        rows=rows,
        cols=cols,
        scrollback=scrollback,
        profile=profile,
        chunk_size=3,
    )
    prime_7 = _run_libvt_trace(
        steps,
        rows=rows,
        cols=cols,
        scrollback=scrollback,
        profile=profile,
        chunk_size=7,
    )
    assert len(whole) > 0, "trace must include at least one checkpoint step"
    assert bytewise == whole
    assert prime_3 == whole
    assert prime_7 == whole
