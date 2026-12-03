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
from libvt.config import DEFAULT_PROFILE, Profile
from libvt.modes import Mode

GHOSTTY_SUCCESS = 0
GHOSTTY_POINT_TAG_ACTIVE = 0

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
class OracleSnapshot:
    """Normalized state read from ``libvt`` or ``libghostty-vt`` at ground."""

    lines: tuple[str, ...]
    scrollback_rows: int
    cursor_row: int
    cursor_col: int
    pending_wrap: bool
    alt_screen: bool
    at_ground: bool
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
    """Normalized ``GhosttyTerminal`` session aligned with ``DEFAULT_PROFILE``."""

    def __init__(
        self,
        library: GhosttyVtLibrary,
        *,
        rows: int,
        cols: int,
        scrollback: int = 1000,
        profile: Profile = DEFAULT_PROFILE,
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
        fg = _GhosttyColorRgb(*profile.queries.fg_rgb)
        bg = _GhosttyColorRgb(*profile.queries.bg_rgb)
        cur = _GhosttyColorRgb(*profile.queries.cursor_rgb)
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

        probe_term = libvt.Terminal(rows=1, cols=1, profile=profile)
        mode_2027 = _GhosttyModeConfig(
            pack_ghostty_mode(2027, ansi=False),
            probe_term.modes.is_set(Mode.GRAPHEME_CLUSTERING),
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

    def snapshot(self) -> OracleSnapshot:
        """Read normalized active-viewport lines, cursor, screen, and ground state."""
        lw = self._lib_wrap
        cols = ctypes.c_uint16()
        rows = ctypes.c_uint16()
        cx = ctypes.c_uint16()
        cy = ctypes.c_uint16()
        pw = ctypes.c_bool()
        scr = ctypes.c_int()
        sb_rows = ctypes.c_size_t()
        ground = ctypes.c_bool(True)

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
                lw.enum_val("GhosttyTerminalData", "VT_GROUND", 38),
                ctypes.byref(ground),
            ),
            "ghostty_terminal_get(VT_GROUND)",
        )

        sel = _GhosttySelection()
        start_pt = _GhosttyPoint(
            tag=GHOSTTY_POINT_TAG_ACTIVE,
            value=_GhosttyPointValue(coordinate=_GhosttyPointCoordinate(x=0, y=0)),
        )
        end_pt = _GhosttyPoint(
            tag=GHOSTTY_POINT_TAG_ACTIVE,
            value=_GhosttyPointValue(
                coordinate=_GhosttyPointCoordinate(
                    x=max(0, cols.value - 1),
                    y=max(0, rows.value - 1),
                ),
            ),
        )
        self._check(
            self._lib.ghostty_terminal_grid_ref(
                self._handle,
                start_pt,
                ctypes.byref(sel.start),
            ),
            "ghostty_terminal_grid_ref(start)",
        )
        self._check(
            self._lib.ghostty_terminal_grid_ref(
                self._handle,
                end_pt,
                ctypes.byref(sel.end),
            ),
            "ghostty_terminal_grid_ref(end)",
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
            split_lines[r] if r < len(split_lines) else "" for r in range(rows.value)
        )
        return OracleSnapshot(
            lines=padded,
            scrollback_rows=sb_rows.value,
            cursor_row=cy.value,
            cursor_col=cx.value,
            pending_wrap=bool(pw.value),
            alt_screen=scr.value == 1,
            at_ground=bool(ground.value),
            replies=self.drain_replies(),
        )


def load_optional_ghostty_vt() -> GhosttyVtLibrary | None:
    """Load ``libghostty-vt`` when ``LIBGHOSTTY_VT_PATH`` points to a library."""
    raw = os.environ.get("LIBGHOSTTY_VT_PATH", "").strip()
    if not raw:
        return None
    path = pathlib.Path(raw)
    if not path.is_file():
        return None
    return GhosttyVtLibrary(path)


def _snapshot_signature(snap: libvt.Snapshot) -> object:
    """Capture text, soft-wrap flags, SGR styles, hyperlinks, and history."""
    return (
        tuple(
            (
                row.text,
                row.wrapped,
                tuple((cell.style, cell.hyperlink, cell.protected) for cell in row),
            )
            for row in (snap[r] for r in range(snap.rows))
        ),
        tuple((row.text, row.wrapped, row.runs) for row in snap.history),
    )


def _run_libvt_trace(
    steps: t.Sequence[TraceStep],
    *,
    rows: int,
    cols: int,
    chunk_size: int | None,
) -> list[tuple[object, object, tuple[int, int, bool], bytes]]:
    term = libvt.Terminal(rows=rows, cols=cols, scrollback=200)
    checkpoints: list[tuple[object, object, tuple[int, int, bool], bytes]] = []
    replies = bytearray()
    for step in steps:
        if step.kind == "write":
            if chunk_size is None or chunk_size <= 0:
                term.feed(step.data)
                replies.extend(term.drain_replies())
            else:
                for idx in range(0, len(step.data), chunk_size):
                    term.feed(step.data[idx : idx + chunk_size])
                    # Interpose committed-frame reads mid-chunk during ?2026 holds.
                    _ = term.committed.lines
                    replies.extend(term.drain_replies())
        elif step.kind == "resize":
            term.resize(rows=step.rows, cols=step.cols)
            replies.extend(term.drain_replies())
        elif step.kind == "checkpoint":
            cur = term.cursor
            checkpoints.append(
                (
                    _snapshot_signature(term.snapshot()),
                    _snapshot_signature(term.committed),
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
) -> None:
    """Assert whole-write, 1-byte, and prime-chunk feeds yield identical states."""
    whole = _run_libvt_trace(steps, rows=rows, cols=cols, chunk_size=None)
    bytewise = _run_libvt_trace(steps, rows=rows, cols=cols, chunk_size=1)
    prime_3 = _run_libvt_trace(steps, rows=rows, cols=cols, chunk_size=3)
    prime_7 = _run_libvt_trace(steps, rows=rows, cols=cols, chunk_size=7)
    assert bytewise == whole
    assert prime_3 == whole
    assert prime_7 == whole
