"""VT sequence dispatch (CSI, OSC, ESC, DCS) and wire-format helpers for Terminal."""

from __future__ import annotations

import base64
import binascii
import typing as t

from libvt._grid import _PEN_BG_MASK
from libvt._ucd import display_width, sanitize_terminal_text
from libvt._util import _parse_ascii_int, _parse_ascii_uint
from libvt.config import ClipboardReadPolicy
from libvt.events import (
    ClipboardReadRequested,
    ClipboardWrite,
    ColorSchemeQueried,
    CwdSource,
    EraseCause,
    Notification,
    NotificationSource,
    NotificationUrgency,
    Passthrough,
    ProgramStatusChanged,
    PromptKind,
    Rect,
    ShellCommandReported,
    ShellPropertyChanged,
    SixelData,
    SixelGraphic,
    TitleChanged,
    TitleTarget,
)
from libvt.format import _format_osc_rgb, _style_to_sgr
from libvt.modes import (
    ALT_SCREEN_MODES,
    DEC_PRIVATE_MASK,
    Mode,
    is_private_mode_supported,
)
from libvt.parser import CsiParams, Parser, parse_sgr
from libvt.screen import ScrollRegion
from libvt.style import Hyperlink
from libvt.views import CursorShape

if t.TYPE_CHECKING:
    from libvt.terminal import Terminal

_OSC52_SELECTION_BYTES: frozenset[int] = frozenset(b"cpqs01234567")

_TERMINFO_CAPS: dict[str, str] = {
    "TN": "xterm-256color",
    "Co": "256",
    "colors": "256",
    "RGB": "8/8/8",
    "Tc": "",
    "Smulx": "\x1b[4:%p1%dm",
    "Setulc": "\x1b[58:2::%p1%{65536}%/%d:%p1%{256}%/%{255}%&%d:%p1%{255}%&%dm",
    "Sync": "\x1b[?2026%?%p1%{1}%-%tl%eh%;",
}


def _parse_ascii_uint_bytes(raw: bytes, *, max_val: int) -> int | None:
    if not raw:
        return None
    acc = 0
    for b in raw:
        if not (0x30 <= b <= 0x39):
            return None
        acc = acc * 10 + (b - 0x30)
        if acc > max_val:
            return None
    return acc


def _parse_ascii_hex(raw: str) -> int | None:
    if not raw:
        return None
    acc = 0
    for ch in raw:
        code = ord(ch)
        if 0x30 <= code <= 0x39:
            digit = code - 0x30
        elif 0x41 <= code <= 0x46:
            digit = code - 0x41 + 10
        elif 0x61 <= code <= 0x66:
            digit = code - 0x61 + 10
        else:
            return None
        acc = (acc << 4) | digit
    return acc


def _parse_osc_rgb(spec: bytes) -> tuple[int, int, int] | None:
    try:
        text = spec.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if text.startswith("#") and len(text) == 7:
        r = _parse_ascii_hex(text[1:3])
        g = _parse_ascii_hex(text[3:5])
        b = _parse_ascii_hex(text[5:7])
        if r is None or g is None or b is None:
            return None
        return (r, g, b)
    if text.lower().startswith("rgb:"):
        parts = text[4:].split("/")
        if len(parts) != 3:
            return None
        vals: list[int] = []
        for comp in parts:
            if not (1 <= len(comp) <= 4):
                return None
            raw = _parse_ascii_hex(comp)
            if raw is None:
                return None
            scale = (1 << (4 * len(comp))) - 1
            vals.append((raw * 255) // scale)
        return (vals[0], vals[1], vals[2])
    return None


def _parse_osc52_selection(raw: bytes) -> str | None:
    r"""Validate an ``OSC 52`` selection designator token against ``[cpqs0-7]*``.

    Parameters
    ----------
    raw : bytes
        Bytes preceding the first ``;`` inside an ``OSC 52`` payload.

    Returns
    -------
    str | None
        Validated ASCII selection string (``"c"`` when *raw* is empty), or
        ``None`` if *raw* exceeds ``16`` bytes or contains any byte outside
        ``cpqs01234567``.

    References
    ----------
    - `xterm Control Sequences — Manipulate Selection Data (OSC 52)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
    - `tmux/tmux input.c — input_osc_52 (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L3376-L3392>`__

    Examples
    --------
    >>> from libvt._vt_dispatch import _parse_osc52_selection
    >>> _parse_osc52_selection(b""), _parse_osc52_selection(b"pc")
    ('c', 'pc')
    >>> _parse_osc52_selection(b"\x00evil"), _parse_osc52_selection(b"\xff")
    (None, None)
    """
    if not raw:
        return "c"
    if len(raw) > 16 or any(b not in _OSC52_SELECTION_BYTES for b in raw):
        return None
    return raw.decode("ascii")


def _hex_encode(text: str) -> str:
    return text.encode("utf-8").hex()


def _unescape_osc_633(raw: str) -> str:
    r"""Decode ``OSC 633`` backslash and ``\xAB`` hex-byte escape sequences.

    VS Code shell-integration scripts serialize ``\`` as ``\\`` and ``;`` plus
    control bytes ``0x00..0x20`` as ``\xAB`` so semicolons inside command text
    or paths never collide with ``OSC 633`` field delimiters. Split ``OSC 633``
    fields on ``;`` first, then pass each field through :func:`_unescape_osc_633`.
    Consecutive ``\xAB`` escapes are buffered and decoded together as UTF-8.

    Parameters
    ----------
    raw : str
        Single semicolon-delimited ``OSC 633`` field before unescaping.

    Returns
    -------
    str
        Unescaped field string.

    References
    ----------
    - `VS Code Terminal Shell Integration — Escaping values
      <https://code.visualstudio.com/docs/terminal/shell-integration>`__
    - `microsoft/vscode osc633Parser.ts (1.148.0)
      <https://github.com/microsoft/vscode/blob/1.148.0/src/vs/platform/agentHost/node/osc633Parser.ts#L86-L97>`__
    - `microsoft/vscode shellIntegrationAddon.ts (1.148.0)
      <https://github.com/microsoft/vscode/blob/1.148.0/src/vs/platform/terminal/common/xterm/shellIntegrationAddon.ts#L812-L835>`__

    Examples
    --------
    >>> from libvt._vt_dispatch import _unescape_osc_633
    >>> _unescape_osc_633(r"printf \\x3b\x3becho\x0aok")
    'printf \\x3b;echo\nok'
    >>> _unescape_osc_633(r"/tmp/\xe6\x97\xa5\xe6\x9c\xac")
    '/tmp/日本'
    """
    if "\\" not in raw:
        return raw
    out: list[str] = []
    hex_buf = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in ("x", "X") and i + 3 < n:
                hv = _parse_ascii_hex(raw[i + 2 : i + 4])
                if hv is not None:
                    hex_buf.append(hv)
                    i += 4
                    continue
            if hex_buf:
                out.append(hex_buf.decode("utf-8", errors="replace"))
                hex_buf.clear()
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
        if hex_buf:
            out.append(hex_buf.decode("utf-8", errors="replace"))
            hex_buf.clear()
        out.append(raw[i])
        i += 1
    if hex_buf:
        out.append(hex_buf.decode("utf-8", errors="replace"))
    return "".join(out)


def _cap_sanitized_bytes(
    raw: bytes | bytearray,
    max_bytes: int,
) -> tuple[str, int]:
    r"""Decode, sanitize, and cap *raw* UTF-8 bytes to at most *max_bytes*.

    Examples
    --------
    >>> from libvt._vt_dispatch import _cap_sanitized_bytes
    >>> _cap_sanitized_bytes(b"ok\x01", 6)
    ('ok\\x01', 6)
    >>> _cap_sanitized_bytes(b"ok\x01", 5)
    ('ok', 2)
    """
    if max_bytes <= 0 or not raw:
        return ("", 0)
    decoded = bytes(raw[:max_bytes]).decode("utf-8", errors="ignore")
    sanitized = sanitize_terminal_text(decoded)
    enc = sanitized.encode("utf-8")
    if len(enc) <= max_bytes:
        return (sanitized, len(enc))
    out: list[str] = []
    used = 0
    for ch in decoded:
        frag = sanitize_terminal_text(ch)
        cost = len(frag.encode("utf-8"))
        if used + cost > max_bytes:
            break
        out.append(frag)
        used += cost
    return ("".join(out), used)


def handle_esc(term: Terminal, intermediates: bytes, final: int) -> None:
    """Dispatch a completed ``ESC`` sequence onto *term*."""
    term._interrupt_rep()
    scr = term._screens.active
    if not intermediates:
        if final == 0x37:  # ESC 7 DECSC
            term._save_cursor()
        elif final == 0x38:  # ESC 8 DECRC
            term._restore_cursor()
        elif final == 0x44:  # ESC D IND
            term._linefeed(scr)
        elif final == 0x45:  # ESC E NEL
            term._linefeed(scr, carriage_return=True)
        elif final == 0x48:  # ESC H HTS
            scr.add_tabstop(scr._cur_col)
        elif final == 0x4D:  # ESC M RI
            term._before_mutate()
            top, bottom, left, right = term._effective_margins(scr)
            keep_wrap = (
                term._profile.screen.pending_wrap_phantom_col and scr._pending_wrap
            )
            if scr._cur_row == top and left <= scr._cur_col <= right:
                scr.scroll_down(
                    1,
                    top=top,
                    bottom=bottom,
                    left=left,
                    right=right,
                    bce_word=term._pen_word & _PEN_BG_MASK,
                )
                term._notify_erase(
                    Rect(top, left, 1, right - left + 1),
                    EraseCause.SCROLL,
                )
                term._clear_cluster_anchor()
            elif scr._cur_row > 0:
                term._set_cursor(
                    scr,
                    scr._cur_row - 1,
                    scr._cur_col,
                    pending_wrap=keep_wrap,
                )
        elif final == 0x4E:  # ESC N SS2 -> G2
            term._single_shift = 2
        elif final == 0x4F:  # ESC O SS3 -> G3
            term._single_shift = 3
        elif final == 0x6E:  # ESC n LS2 -> G2
            term._gl = 2
        elif final == 0x6F:  # ESC o LS3 -> G3
            term._gl = 3
        elif final == 0x63:  # ESC c RIS
            term.reset(soft=False)
        elif final == 0x3D:  # ESC = DECKPAM
            term._apply_mode(66, private=True, enabled=True)
        elif final == 0x3E:  # ESC > DECKPNM
            term._apply_mode(66, private=True, enabled=False)
        else:
            term._unhandled("esc", f"ESC {chr(final)}")
    elif intermediates in (b"(", b")", b"*", b"+"):
        slot = {b"(": 0, b")": 1, b"*": 2, b"+": 3}[intermediates]
        desig = chr(final)
        if desig in ("0", "A", "B", "U"):
            term._g_sets[slot] = desig
        else:
            term._g_sets[slot] = "B"
    elif intermediates == b"%" and final in (0x40, 0x47):  # ISO-2022 DOCS
        if term._profile.screen.allow_encoding_switch:
            if final == 0x47:  # ESC % G -> UTF-8
                if not term._docs_utf8_active:
                    term._before_mutate()
                    term._saved_docs_charset = (
                        (
                            term._g_sets[0],
                            term._g_sets[1],
                            term._g_sets[2],
                            term._g_sets[3],
                        ),
                        term._gl,
                        term._single_shift,
                    )
                    term._g_sets = [
                        "B",
                        term._profile.screen.default_g1_charset,
                        "B",
                        "B",
                    ]
                    term._gl = 0
                    term._single_shift = None
                    term._docs_utf8_active = True
            elif term._docs_utf8_active:  # ESC % @ -> legacy 8-bit
                term._before_mutate()
                if term._saved_docs_charset is not None:
                    saved_g, saved_gl, saved_ss = term._saved_docs_charset
                    term._g_sets = list(saved_g)
                    term._gl = saved_gl
                    term._single_shift = saved_ss
                    term._saved_docs_charset = None
                term._docs_utf8_active = False
    elif intermediates == b"#" and final == 0x38:  # DECALN
        term._before_mutate()
        scr._sever_incoming_wrap(0)
        fill = "E" * scr.cols
        for r in scr._rows:
            r.reset_blank(scr.cols)
            r.write_ascii_slice(0, fill, 0, None)
        scr.scroll_region = ScrollRegion(
            top=0,
            bottom=scr.rows - 1,
            left=0,
            right=scr.cols - 1,
        )
        term._set_cursor(scr, 0, 0, pending_wrap=False)
    else:
        inter_s = intermediates.decode("ascii", errors="replace")
        term._unhandled("esc", f"ESC {inter_s}{chr(final)}")


def handle_xtsmgraphics(term: Terminal, params: CsiParams) -> None:
    r"""Handle ``XTSMGRAPHICS`` (``CSI ? Pi ; Pa ; Pv S``) register queries.

    Supports color-register count (``Pi = 1``) and ``SIXEL`` pixel geometry
    (``Pi = 2``) across read (``Pa = 1``), reset (``Pa = 2``), set
    (``Pa = 3``), and read-maximum (``Pa = 4``), clamped by
    :attr:`~libvt.config.Limits.max_image_dimension` and
    :attr:`~libvt.config.QueryBehavior.max_sixel_color_registers`. Replies
    ``CSI ? Pi ; 3 S`` when disabled or unsupported so ``SIXEL`` clients
    never stall.

    References
    ----------
    - `xterm Control Sequences — XTSMGRAPHICS (CSI ? Pi ; Pa ; Pv S)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
    - `tmux/tmux input.c — input_csi_dispatch_sm_graphics (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L2103-L2120>`__

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> term = Terminal(rows=10, cols=20)
    >>> term.feed(b"\x1b[?1;1;0S\x1b[?2;1;0S")
    >>> term.drain_replies()
    b'\x1b[?1;0;256S\x1b[?2;0;160;160S'
    """
    q_cfg = term._profile.queries
    if not q_cfg.xtsmgraphics_enabled:
        return
    pi = params.raw_or_default(0, 0)
    pa = params.raw_or_default(1, 0)
    if not term._policy.track_graphics or params.colon_mask != 0:
        term._emit_reply(f"\x1b[?{pi};3S".encode("ascii"))
        return
    if pi not in (1, 2, 3):
        term._emit_reply(f"\x1b[?{pi};1S".encode("ascii"))
        return
    if pa not in (1, 2, 3, 4):
        term._emit_reply(f"\x1b[?{pi};2S".encode("ascii"))
        return

    if pi == 1:
        max_regs = q_cfg.max_sixel_color_registers
        def_regs = min(q_cfg.sixel_color_registers, max_regs)
        if pa == 1:
            term._emit_reply(
                f"\x1b[?1;0;{term._sixel_color_registers}S".encode("ascii"),
            )
        elif pa == 2:
            if term._sixel_color_registers != def_regs:
                term._before_mutate()
                term._sixel_color_registers = def_regs
            term._emit_reply(f"\x1b[?1;0;{def_regs}S".encode("ascii"))
        elif (
            pa == 3
            and q_cfg.xtsmgraphics_set_enabled
            and len(params.values) == 3
            and ((params.omitted_mask >> 2) & 1) == 0
            and params.values[2] >= 2
        ):
            clamped_regs = min(params.values[2], max_regs)
            if term._sixel_color_registers != clamped_regs:
                term._before_mutate()
                term._sixel_color_registers = clamped_regs
            term._emit_reply(f"\x1b[?1;0;{clamped_regs}S".encode("ascii"))
        elif pa == 4:
            term._emit_reply(f"\x1b[?1;0;{max_regs}S".encode("ascii"))
        else:
            term._emit_reply(b"\x1b[?1;3S")
        return

    if pi == 2 and q_cfg.xtsmgraphics_geometry_enabled:
        cw = term._profile.screen.cell_width_px
        ch = term._profile.screen.cell_height_px
        max_dim = term._limits.max_image_dimension
        if cw <= 0 or ch <= 0 or max_dim <= 0:
            term._emit_reply(b"\x1b[?2;3S")
            return
        def_w = min(max_dim, term.cols * cw)
        def_h = min(max_dim, term.rows * ch)
        if pa == 1:
            cur_w, cur_h = (
                term._sixel_geometry_px
                if term._sixel_geometry_px is not None
                else (def_w, def_h)
            )
            term._emit_reply(
                f"\x1b[?2;0;{min(max_dim, cur_w)};{min(max_dim, cur_h)}S".encode(
                    "ascii",
                ),
            )
        elif pa == 2:
            if term._sixel_geometry_px is not None:
                term._before_mutate()
                term._sixel_geometry_px = None
            term._emit_reply(f"\x1b[?2;0;{def_w};{def_h}S".encode("ascii"))
        elif (
            pa == 3
            and q_cfg.xtsmgraphics_set_enabled
            and len(params.values) == 4
            and (params.omitted_mask & 0b1100) == 0
            and params.values[2] >= 1
            and params.values[3] >= 1
        ):
            clamped_geo = (
                min(params.values[2], max_dim),
                min(params.values[3], max_dim),
            )
            if term._sixel_geometry_px != clamped_geo:
                term._before_mutate()
                term._sixel_geometry_px = clamped_geo
            term._emit_reply(
                f"\x1b[?2;0;{clamped_geo[0]};{clamped_geo[1]}S".encode("ascii"),
            )
        elif pa == 4:
            term._emit_reply(f"\x1b[?2;0;{max_dim};{max_dim}S".encode("ascii"))
        else:
            term._emit_reply(b"\x1b[?2;3S")
        return

    term._emit_reply(f"\x1b[?{pi};3S".encode("ascii"))


def xtsave_modes(term: Terminal, params: CsiParams) -> None:
    r"""Save DEC private mode flags for ``XTSAVE`` (``CSI ? Pm s``).

    When *params* carries no arguments (``CSI ? s``), snapshots every
    profile-supported DEC private mode except ``?1048``; otherwise saves
    each explicit ``Pm`` code while ignoring omitted parameters.

    Parameters
    ----------
    term : Terminal
        Target terminal emulator instance.
    params : CsiParams
        Parsed ``CSI ? ... s`` parameter list.

    References
    ----------
    - `xterm Control Sequences — XTSAVE (CSI ? Pm s)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
    - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L57-L68>`__
    - `tmux/tmux input.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L1945-L1993>`__

    Examples
    --------
    >>> from libvt.modes import Mode
    >>> from libvt.terminal import Terminal
    >>> term = Terminal(rows=4, cols=10)
    >>> term.feed(b"\x1b[?2004h\x1b[?2004s\x1b[?2004l")
    >>> term.modes.is_set(Mode.BRACKETED_PASTE)
    False
    >>> term._saved_private_modes[Mode.BRACKETED_PASTE]
    True
    """
    if not term._profile.screen.xtsave_enabled:
        return
    prof = term._profile
    if not params.values:
        entered_alt = next(
            iter(term._modes.enabled_modes() & ALT_SCREEN_MODES),
            Mode.ALT_SCREEN,
        )
        for alt_m in ALT_SCREEN_MODES:
            if alt_m != entered_alt:
                term._saved_private_modes.pop(alt_m, None)
        targets = [
            m
            for m in Mode
            if (int(m) & DEC_PRIVATE_MASK)
            and m not in (Mode.DECSC_1048, Mode.SYNCHRONIZED_OUTPUT)
            and (m not in ALT_SCREEN_MODES or m == entered_alt)
            and is_private_mode_supported(m, prof)
        ]
    else:
        targets = []
        for idx, code in enumerate(params.values):
            if (params.omitted_mask >> idx) & 1:
                continue
            if not (0 <= code < DEC_PRIVATE_MASK):
                continue
            try:
                m = Mode(DEC_PRIVATE_MASK | code)
            except ValueError:
                continue
            if m != Mode.DECSC_1048 and is_private_mode_supported(m, prof):
                targets.append(m)
    for m in targets:
        if m in ALT_SCREEN_MODES:
            for alt_m in ALT_SCREEN_MODES:
                if alt_m != m:
                    term._saved_private_modes.pop(alt_m, None)
            term._saved_private_modes[m] = term._screens.active_is_alt
        else:
            term._saved_private_modes[m] = term._modes.is_set(m)


def xtrestore_modes(term: Terminal, params: CsiParams) -> None:
    r"""Restore saved DEC private modes for ``XTRESTORE`` (``CSI ? Pm r``).

    Applies each previously saved mode whose effective state differs from
    the saved value through :meth:`~libvt.terminal.Terminal._apply_mode` so
    screen-switching (``?1049``), synchronized-output (``?2026``), and margin
    (``?69``) transitions execute identically to ``DECSET`` / ``DECRST``
    without disturbing unchanged modes.

    Parameters
    ----------
    term : Terminal
        Target terminal emulator instance.
    params : CsiParams
        Parsed ``CSI ? ... r`` parameter list.

    References
    ----------
    - `xterm Control Sequences — XTRESTORE (CSI ? Pm r)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
    - `ghostty-org/ghostty src/terminal/modes.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/modes.zig#L70-L79>`__

    Examples
    --------
    >>> from libvt.modes import Mode
    >>> from libvt.terminal import Terminal
    >>> term = Terminal(rows=4, cols=10)
    >>> term.feed(b"\x1b[?2004h\x1b[?2004s\x1b[?2004l\x1b[?2004r")
    >>> term.modes.is_set(Mode.BRACKETED_PASTE)
    True
    """
    if not term._profile.screen.xtsave_enabled or not term._saved_private_modes:
        return
    if not params.values:
        items = [
            (m, v)
            for m, v in term._saved_private_modes.items()
            if m != Mode.SYNCHRONIZED_OUTPUT
        ]
    else:
        items = []
        for idx, code in enumerate(params.values):
            if (params.omitted_mask >> idx) & 1:
                continue
            if not (0 <= code < DEC_PRIVATE_MASK):
                continue
            try:
                m = Mode(DEC_PRIVATE_MASK | code)
            except ValueError:
                continue
            if m in ALT_SCREEN_MODES:
                saved_alt = next(
                    (
                        term._saved_private_modes[alt_m]
                        for alt_m in ALT_SCREEN_MODES
                        if alt_m in term._saved_private_modes
                    ),
                    None,
                )
                if saved_alt is not None:
                    items.append((m, saved_alt))
            elif m in term._saved_private_modes:
                items.append((m, term._saved_private_modes[m]))
    items.sort(
        key=lambda item: (
            0
            if item[0] == Mode.DECNCSM
            else (
                1
                if (
                    item[0] != Mode.DECCOLM
                    and not (item[0] == Mode.ALLOW_80_132 and not item[1])
                )
                else (2 if item[0] == Mode.DECCOLM else 3)
            )
        ),
    )
    for m, saved_enabled in items:
        cur_enabled = (
            term._screens.active_is_alt
            if m in ALT_SCREEN_MODES
            else term._modes.is_set(m)
        )
        if cur_enabled == saved_enabled:
            continue
        term._apply_mode(
            int(m) & ~DEC_PRIVATE_MASK,
            private=True,
            enabled=saved_enabled,
        )


def _handle_plain_csi(
    term: Terminal,
    params: CsiParams,
    final: int,
    prev_printed: str,
) -> None:
    """Dispatch unprefixed, intermediate-free CSI sequences (hot path)."""
    scr = term._screens.active
    if final in (0x48, 0x66):  # H / f: CUP / HVP
        row_1 = params.get(0, 1)
        col_1 = params.get(1, 1)
        if term._modes.is_set(Mode.DECOM):
            top, bottom, left, right = term._effective_margins(scr)
            r = min(bottom, max(top, top + row_1 - 1))
            c = min(right, max(left, left + col_1 - 1))
        else:
            r = min(scr.rows - 1, max(0, row_1 - 1))
            c = min(scr.cols - 1, max(0, col_1 - 1))
        term._set_cursor(scr, r, c)
        return
    if final == 0x4B:  # K: EL
        term._erase_line(scr, params.raw_or_default(0, 0), selective=False)
        return
    if final == 0x4A:  # J: ED
        term._erase_display(scr, params.raw_or_default(0, 0), selective=False)
        return
    if final in (0x68, 0x6C):  # h / l: SM / RM
        enable = final == 0x68
        for val in params.values:
            term._apply_mode(val, private=False, enabled=enable)
        return

    top, bottom, left, right = term._effective_margins(scr)
    c_row = scr._cur_row
    c_col = scr._cur_col

    if final == 0x41:  # A: CUU
        n = params.get(0, 1)
        floor = top if c_row >= top else 0
        term._set_cursor(scr, max(floor, c_row - n), c_col)
    elif final == 0x42:  # B: CUD
        n = params.get(0, 1)
        ceil = bottom if c_row <= bottom else scr.rows - 1
        term._set_cursor(scr, min(ceil, c_row + n), c_col)
    elif final == 0x43:  # C: CUF
        n = params.get(0, 1)
        ceil = right if c_col <= right else scr.cols - 1
        term._set_cursor(scr, c_row, min(ceil, c_col + n))
    elif final == 0x44:  # D: CUB
        term._cursor_left(scr, params.get(0, 1), is_backspace=False)
    elif final == 0x45:  # E: CNL
        n = params.get(0, 1)
        ceil = bottom if c_row <= bottom else scr.rows - 1
        term._set_cursor(scr, min(ceil, c_row + n), left)
    elif final == 0x46:  # F: CPL
        n = params.get(0, 1)
        floor = top if c_row >= top else 0
        term._set_cursor(scr, max(floor, c_row - n), left)
    elif final in (0x47, 0x60):  # G / `: CHA / HPA
        col_1 = params.get(0, 1)
        if term._modes.is_set(Mode.DECOM):
            target_c = min(right, left + col_1 - 1)
        else:
            target_c = min(scr.cols - 1, col_1 - 1)
        term._set_cursor(scr, c_row, max(0, target_c))
    elif final == 0x49:  # I: CHT (Cursor Forward Tabulation)
        term._forward_tab(scr, params.get(0, 1), right)
    elif final == 0x5A:  # Z: CBT (Cursor Backward Tabulation)
        count = params.get(0, 1)
        floor = left if c_col >= left else 0
        col_iter = c_col
        for _ in range(count):
            prev_tabs = [t_c for t_c in scr._tabstops_sorted if floor <= t_c < col_iter]
            col_iter = prev_tabs[-1] if prev_tabs else floor
            if col_iter <= floor:
                break
        pending = scr._pending_wrap and term._profile.screen.cbt_preserves_pending_wrap
        term._set_cursor(scr, c_row, col_iter, pending_wrap=pending)
    elif final == 0x61:  # a: HPR
        if not term._profile.screen.hpr_vpr_enabled:
            return
        n = params.get(0, 1)
        ceil = right if term._modes.is_set(Mode.DECOM) else scr.cols - 1
        term._set_cursor(scr, c_row, min(ceil, c_col + n), pending_wrap=False)
    elif final == 0x64:  # d: VPA
        row_1 = params.get(0, 1)
        if term._modes.is_set(Mode.DECOM):
            target_r = min(bottom, top + row_1 - 1)
        else:
            target_r = min(scr.rows - 1, row_1 - 1)
        keep_wrap = term._profile.screen.pending_wrap_phantom_col and scr._pending_wrap
        term._set_cursor(scr, max(0, target_r), c_col, pending_wrap=keep_wrap)
    elif final == 0x65:  # e: VPR
        if not term._profile.screen.hpr_vpr_enabled:
            return
        n = params.get(0, 1)
        ceil = bottom if term._modes.is_set(Mode.DECOM) else scr.rows - 1
        term._set_cursor(scr, min(ceil, c_row + n), c_col, pending_wrap=False)
    elif final == 0x58:  # X: ECH
        if term._profile.screen.pending_wrap_phantom_col and scr._pending_wrap:
            return
        term._before_mutate()
        n = min(scr.cols - c_col, params.get(0, 1))
        bce_w = term._pen_word & _PEN_BG_MASK
        scr.heal_before_edit(c_row, c_col, c_col + n)
        scr._rows[c_row].clear_range(c_col, c_col + n, bce_w, None)
        if c_col + n >= scr.cols:
            scr._rows[c_row].wrapped = False
        if scr._gfx is not None and scr._gfx.has_sixels:
            scr._gfx.erase_sixel_rect(
                row=c_row,
                col=c_col,
                rows=1,
                cols=n,
                scrolled_total=scr._scrolled_total,
                policy=term._profile.screen.sixel_erase_policy,
            )
        term._notify_erase(Rect(c_row, c_col, 1, n), EraseCause.ECH)
        term._set_cursor(scr, c_row, c_col, pending_wrap=False)
    elif final == 0x40:  # @: ICH
        if term._profile.screen.pending_wrap_phantom_col and scr._pending_wrap:
            return
        term._before_mutate()
        if left <= c_col <= right:
            n = params.get(0, 1)
            bce_w = term._pen_word & _PEN_BG_MASK
            scr.heal_before_edit(c_row, c_col, right + 1)
            scr._rows[c_row].insert_blanks(
                c_col,
                n,
                left=left,
                right=right,
                bce_word=bce_w,
                bce_ext=None,
            )
            if scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=c_col,
                    rows=1,
                    cols=right - c_col + 1,
                    scrolled_total=scr._scrolled_total,
                    policy=term._profile.screen.sixel_erase_policy,
                )
        term._set_cursor(scr, c_row, c_col, pending_wrap=False)
    elif final == 0x50:  # P: DCH
        if term._profile.screen.pending_wrap_phantom_col and scr._pending_wrap:
            return
        term._before_mutate()
        if left <= c_col <= right:
            n = params.get(0, 1)
            bce_w = term._pen_word & _PEN_BG_MASK
            scr.heal_before_edit(c_row, c_col, right + 1)
            if c_col == 0 and left == 0 and c_row > 0 and scr._rows[c_row - 1].wrapped:
                scr._rows[c_row - 1].wrapped = False
            scr._rows[c_row].delete_cells(
                c_col,
                n,
                left=left,
                right=right,
                bce_word=bce_w,
                bce_ext=None,
            )
            if right == scr.cols - 1:
                scr._rows[c_row].wrapped = False
            if scr._gfx is not None and scr._gfx.has_sixels:
                scr._gfx.erase_sixel_rect(
                    row=c_row,
                    col=c_col,
                    rows=1,
                    cols=right - c_col + 1,
                    scrolled_total=scr._scrolled_total,
                    policy=term._profile.screen.sixel_erase_policy,
                )
        term._set_cursor(scr, c_row, c_col, pending_wrap=False)
    elif final == 0x4C:  # L: IL
        if top <= c_row <= bottom and left <= c_col <= right:
            term._before_mutate()
            n = params.get(0, 1)
            bce_w = term._pen_word & _PEN_BG_MASK
            keep_wrap = (
                not term._profile.screen.il_dl_resets_col
                and term._profile.screen.pending_wrap_phantom_col
                and scr._pending_wrap
            )
            scr.scroll_down(
                n,
                top=c_row,
                bottom=bottom,
                left=left,
                right=right,
                bce_word=bce_w,
                is_line_op=True,
            )
            term._notify_erase(
                Rect(c_row, left, min(n, bottom - c_row + 1), right - left + 1),
                EraseCause.SCROLL,
            )
            target_col = left if term._profile.screen.il_dl_resets_col else c_col
            term._set_cursor(scr, c_row, target_col, pending_wrap=keep_wrap)
    elif final == 0x4D:  # M: DL
        if top <= c_row <= bottom and left <= c_col <= right:
            term._before_mutate()
            n = params.get(0, 1)
            bce_w = term._pen_word & _PEN_BG_MASK
            keep_wrap = (
                not term._profile.screen.il_dl_resets_col
                and term._profile.screen.pending_wrap_phantom_col
                and scr._pending_wrap
            )
            scr.scroll_up(
                n,
                top=c_row,
                bottom=bottom,
                left=left,
                right=right,
                save_history=False,
                bce_word=bce_w,
                is_line_op=True,
            )
            term._notify_erase(
                Rect(
                    max(c_row, bottom - n + 1),
                    left,
                    min(n, bottom - c_row + 1),
                    right - left + 1,
                ),
                EraseCause.SCROLL,
            )
            target_col = left if term._profile.screen.il_dl_resets_col else c_col
            term._set_cursor(scr, c_row, target_col, pending_wrap=keep_wrap)
    elif final == 0x53:  # S: SU
        term._before_mutate()
        region_h = bottom - top + 1
        n = min(params.get(0, 1), region_h)
        prev_scrolled = scr._scrolled_total
        scr.scroll_up(
            n,
            top=top,
            bottom=bottom,
            left=left,
            right=right,
            save_history=not term._screens.active_is_alt,
            bce_word=term._pen_word & _PEN_BG_MASK,
        )
        hist_delta = scr._scrolled_total - prev_scrolled
        if hist_delta > 0 and left == 0 and right == scr.cols - 1:
            term._remap_prompt_zones_on_scroll(
                prev_scrolled,
                top=top,
                bottom=bottom,
                rows=scr.rows,
                hist_delta=hist_delta,
            )
        term._notify_erase(
            Rect(
                max(top, bottom - n + 1),
                left,
                min(n, region_h),
                right - left + 1,
            ),
            EraseCause.SCROLL,
        )
        term._clear_cluster_anchor()
    elif final == 0x54:  # T: SD
        term._before_mutate()
        n = params.get(0, 1)
        scr.scroll_down(
            n,
            top=top,
            bottom=bottom,
            left=left,
            right=right,
            bce_word=term._pen_word & _PEN_BG_MASK,
        )
        term._notify_erase(
            Rect(top, left, min(n, bottom - top + 1), right - left + 1),
            EraseCause.SCROLL,
        )
        term._clear_cluster_anchor()
    elif final == 0x62:  # b: REP
        if prev_printed:
            count = min(term._limits.max_rep_count, params.get(0, 1))
            if not term._profile.screen.rep_wraps and term._modes.is_set(Mode.DECAWM):
                if scr._pending_wrap and term._profile.screen.pending_wrap_phantom_col:
                    term._last_printed = prev_printed
                else:
                    w = max(
                        1,
                        display_width(
                            prev_printed,
                            mode_2027=term._modes.is_set(Mode.GRAPHEME_CLUSTERING),
                            profile=term._profile,
                        ),
                    )
                    max_c = right if c_col <= right else scr.cols - 1
                    avail_cols = max_c - c_col + 1
                    fit = max(0, avail_cols // w)
                    if fit > 0:
                        term._handle_print(prev_printed * min(count, fit))
                    term._last_printed = prev_printed
            else:
                term._handle_print(prev_printed * count)
    elif final == 0x72:  # r: DECSTBM
        t_arg = params.get(0, 1) - 1
        b_arg = params.get(1, scr.rows) - 1
        t_clamped = max(0, min(scr.rows - 1, t_arg))
        b_clamped = max(0, min(scr.rows - 1, b_arg))
        if t_clamped < b_clamped:
            sr = scr.scroll_region
            scr.scroll_region = ScrollRegion(
                top=t_clamped,
                bottom=b_clamped,
                left=sr.left,
                right=sr.right,
            )
            decom = term._modes.is_set(Mode.DECOM)
            _, _, eff_left, _ = term._effective_margins(scr)
            term._set_cursor(
                scr,
                t_clamped if decom else 0,
                eff_left if decom else 0,
            )
    elif final == 0x73:  # s: DECSLRM (when ?69 set) or SCOSC
        if term._modes.is_set(Mode.DECLRMM):
            if len(params.values) <= 2:
                l_arg = params.get(0, 1) - 1
                r_arg = params.get(1, scr.cols) - 1
                l_clamped = max(0, min(scr.cols - 1, l_arg))
                r_clamped = max(0, min(scr.cols - 1, r_arg))
                if l_clamped < r_clamped:
                    sr = scr.scroll_region
                    scr.scroll_region = ScrollRegion(
                        top=sr.top,
                        bottom=sr.bottom,
                        left=l_clamped,
                        right=r_clamped,
                    )
                    decom = term._modes.is_set(Mode.DECOM)
                    term._set_cursor(
                        scr,
                        sr.top if decom else 0,
                        l_clamped if decom else 0,
                    )
        elif not term._profile.screen.declrmm_enabled or not params.values:
            term._save_cursor()
    elif final == 0x75:  # u: SCORC
        term._restore_cursor()
    elif final == 0x67:  # g: TBC
        mode = params.raw_or_default(0, 0)
        if mode == 0:
            scr.clear_tabstop(c_col)
        elif mode == 3:
            scr.clear_all_tabstops()
    elif final == 0x63:  # c: DA1
        if params.raw_or_default(0, 0) == 0 and term._profile.identity.da1:
            term._emit_reply(term._profile.identity.da1)
    elif final == 0x6E:  # n: DSR
        ps = params.raw_or_default(0, 0)
        if ps == 5:
            term._emit_reply(b"\x1b[0n")
        elif ps == 6:
            phantom_extra = (
                1
                if (term._profile.screen.pending_wrap_phantom_col and scr._pending_wrap)
                else 0
            )
            r_out = (c_row - top + 1) if term._modes.is_set(Mode.DECOM) else (c_row + 1)
            c_out = (
                (c_col - left + 1 + phantom_extra)
                if term._modes.is_set(Mode.DECOM)
                else (c_col + 1 + phantom_extra)
            )
            term._emit_reply(f"\x1b[{r_out};{c_out}R".encode("ascii"))
    elif final == 0x74:  # t: XTWINOPS
        op = params.raw_or_default(0, 0)
        if op == 18:  # report text area size in chars
            term._emit_reply(f"\x1b[8;{scr.rows};{scr.cols}t".encode("ascii"))
        elif op == 14:  # report text area size in pixels
            px_h = scr.rows * max(0, term._profile.screen.cell_height_px)
            px_w = scr.cols * max(0, term._profile.screen.cell_width_px)
            term._emit_reply(f"\x1b[4;{px_h};{px_w}t".encode("ascii"))
        elif op == 16:  # report cell size in pixels
            ch_px = max(0, term._profile.screen.cell_height_px)
            cw_px = max(0, term._profile.screen.cell_width_px)
            term._emit_reply(f"\x1b[6;{ch_px};{cw_px}t".encode("ascii"))
        elif op == 21 and term._policy.allow_title_report:
            safe_title = "".join(
                ch for ch in term._title if " " <= ch <= "~" and ch != "\\"
            )
            term._emit_reply(f"\x1b]l{safe_title}\x1b\\".encode("ascii"))
        elif op == 22:  # push icon/window title onto stack
            sub_op = params.raw_or_default(1, 0)
            if sub_op in (0, 1) and len(term._icon_title_stack) < 16:
                term._icon_title_stack.append(term._icon_title)
            if sub_op in (0, 2) and len(term._title_stack) < 16:
                term._title_stack.append(term._title)
        elif op == 23:  # pop icon/window title from stack
            sub_op = params.raw_or_default(1, 0)
            if sub_op == 0:
                pop_icon = bool(term._icon_title_stack)
                pop_win = bool(term._title_stack)
                if pop_icon or pop_win:
                    term._before_mutate()
                    if pop_icon:
                        term._icon_title = term._icon_title_stack.pop()
                    if pop_win:
                        term._title = term._title_stack.pop()
                    term._aux_revision += 1
                    if pop_icon and pop_win and term._icon_title == term._title:
                        term._emit_event(
                            TitleChanged(
                                title=term._title,
                                target=TitleTarget.BOTH,
                            ),
                        )
                    else:
                        if pop_icon:
                            term._emit_event(
                                TitleChanged(
                                    title=term._icon_title,
                                    target=TitleTarget.ICON,
                                ),
                            )
                        if pop_win:
                            term._emit_event(
                                TitleChanged(
                                    title=term._title,
                                    target=TitleTarget.WINDOW,
                                ),
                            )
            elif sub_op == 1 and term._icon_title_stack:
                term._before_mutate()
                term._icon_title = term._icon_title_stack.pop()
                term._aux_revision += 1
                term._emit_event(
                    TitleChanged(title=term._icon_title, target=TitleTarget.ICON),
                )
            elif sub_op == 2 and term._title_stack:
                term._before_mutate()
                term._title = term._title_stack.pop()
                term._aux_revision += 1
                term._emit_event(
                    TitleChanged(title=term._title, target=TitleTarget.WINDOW),
                )
    else:
        term._unhandled("csi", f"CSI {chr(final)}")


def handle_csi(
    term: Terminal,
    prefix: int,
    params: CsiParams,
    intermediates: bytes,
    final: int,
) -> None:
    """Dispatch a completed ``CSI`` sequence onto *term*."""
    prev_printed = term._last_printed
    term._interrupt_rep()

    # Fast path: unprefixed, intermediate-free CSI (SGR, CUP, EL, ED, cursor ops).
    if prefix == 0 and not intermediates:
        if final == 0x6D:  # 'm' SGR (allows colon subparameters)
            term._before_mutate()
            term._style = parse_sgr(params, term._style, memo=term._sgr_memo)
            term._sync_pen_cache()
            return
        if params.colon_mask != 0:
            return
        _handle_plain_csi(term, params, final, prev_printed)
        return

    if params.colon_mask != 0:
        return

    scr = term._screens.active

    # DA2: CSI > Ps c
    if prefix == 0x3E and not intermediates and final == 0x63:
        if params.raw_or_default(0, 0) == 0 and term._profile.identity.da2:
            term._emit_reply(term._profile.identity.da2)
        return

    # XTVERSION: CSI > q
    if prefix == 0x3E and not intermediates and final == 0x71:
        if term._profile.identity.xtversion:
            term._emit_reply(
                f"\x1bP>|{term._profile.identity.xtversion}\x1b\\".encode("ascii"),
            )
        return

    # Kitty keyboard protocol: CSI > flags u | CSI < n u | CSI = flags;m u | CSI ? u
    if not intermediates and final == 0x75 and prefix in (0x3E, 0x3C, 0x3D, 0x3F):
        kbd = scr.keyboard_stack
        if prefix == 0x3F:
            if term._profile.queries.kitty_keyboard_query_enabled:
                term._emit_reply(f"\x1b[?{int(kbd.flags)}u".encode("ascii"))
        elif term._profile.input.kitty_keyboard_enabled:
            if prefix == 0x3E:
                kbd.push(params.raw_or_default(0, 0))
            elif prefix == 0x3C:
                kbd.pop(params.get(0, 1))
            elif prefix == 0x3D:
                kbd.set_flags(params.raw_or_default(0, 0), params.get(1, 1))
        return

    # DECRQM: CSI ? Ps $ p or CSI Ps $ p
    if intermediates == b"$" and final == 0x70:
        if prefix not in (0, 0x3F) or len(params.values) > 1:
            return
        private = prefix == 0x3F
        code = params.raw_or_default(0, 0)
        pm = int(
            term._modes.decrpm(
                code,
                private=private,
                active_is_alt=term._screens.active_is_alt,
                screen=term._profile.screen,
            ),
        )
        q = "?" if private else ""
        term._emit_reply(f"\x1b[{q}{code};{pm}$y".encode("ascii"))
        return

    # DECSTR: CSI ! p
    if prefix == 0 and intermediates == b"!" and final == 0x70:
        if term._profile.screen.decstr_enabled:
            term.reset(soft=True)
        return

    # DECSCUSR: CSI Ps SP q
    if prefix == 0 and intermediates == b" " and final == 0x71:
        term._before_mutate()
        ps = params.raw_or_default(0, 0)
        shape = CursorShape.BLOCK
        blinking = True
        if ps == 2:
            shape, blinking = CursorShape.BLOCK, False
        elif ps == 3:
            shape, blinking = CursorShape.UNDERLINE, True
        elif ps == 4:
            shape, blinking = CursorShape.UNDERLINE, False
        elif ps == 5:
            shape, blinking = CursorShape.BAR, True
        elif ps == 6:
            shape, blinking = CursorShape.BAR, False
        scr._cur_shape = shape
        scr._cur_blinking = blinking
        return

    # DECSCA: CSI Ps " q (character protection attribute)
    if prefix == 0 and intermediates == b'"' and final == 0x71:
        ps = params.raw_or_default(0, 0)
        term._before_mutate()
        term._protected = ps == 1
        term._sync_pen_cache()
        return

    # DECRQCRA: CSI Pid ; Pp ; Pt ; Pl ; Pb ; Pr * y (dispatched no-op)
    if prefix == 0 and intermediates == b"*" and final == 0x79:
        return

    if intermediates:
        inter_s = intermediates.decode("ascii", errors="replace")
        pfx_s = chr(prefix) if prefix else ""
        term._unhandled("csi", f"CSI {pfx_s}{inter_s}{chr(final)}")
        return

    if prefix == 0x3F:  # '?'
        if final in (0x68, 0x6C):  # h / l
            enable = final == 0x68
            for val in params.values:
                term._apply_mode(val, private=True, enabled=enable)
        elif final == 0x4A:  # J: DECSED
            term._erase_display(scr, params.raw_or_default(0, 0), selective=True)
        elif final == 0x4B:  # K: DECSEL
            term._erase_line(scr, params.raw_or_default(0, 0), selective=True)
        elif final == 0x6E:  # n: Private DSR (?6n DECXCPR, ?996n color scheme)
            ps = params.raw_or_default(0, 0)
            if ps == 6:
                top, _, left, _ = term._effective_margins(scr)
                phantom_extra = (
                    1
                    if (
                        term._profile.screen.pending_wrap_phantom_col
                        and scr._pending_wrap
                    )
                    else 0
                )
                r_out = (
                    (scr._cur_row - top + 1)
                    if term._modes.is_set(Mode.DECOM)
                    else (scr._cur_row + 1)
                )
                c_out = (
                    (scr._cur_col - left + 1 + phantom_extra)
                    if term._modes.is_set(Mode.DECOM)
                    else (scr._cur_col + 1 + phantom_extra)
                )
                term._emit_reply(f"\x1b[?{r_out};{c_out}R".encode("ascii"))
            elif ps == 996 and term._policy.allow_color_queries:
                scheme = term._host_scheme
                term._emit_reply(f"\x1b[?997;{int(scheme)}n".encode("ascii"))
                term._emit_event(ColorSchemeQueried(scheme=scheme))
        elif final == 0x6D:  # m: XTQMODKEYS: CSI ? Pp m
            if (
                term._profile.input.modify_other_keys_enabled
                and len(params.values) == 1
                and params.raw_or_default(0, -1) == 4
            ):
                term._emit_reply(
                    f"\x1b[>4;{scr._modify_other_keys}m".encode("ascii"),
                )
        elif final == 0x53 and 1 <= len(params.values) <= 4:  # S: XTSMGRAPHICS
            handle_xtsmgraphics(term, params)
        elif final == 0x73:  # s: XTSAVE: CSI ? Pm s
            xtsave_modes(term, params)
        elif final == 0x72:  # r: XTRESTORE: CSI ? Pm r
            xtrestore_modes(term, params)
        return

    if prefix == 0x3E and final == 0x6D:  # '>m' XTMODKEYS
        if not term._profile.input.modify_other_keys_enabled:
            return
        if not params.values:
            if scr._modify_other_keys != 0:
                term._before_mutate()
                scr._modify_other_keys = 0
        elif len(params.values) <= 2:
            pp = params.raw_or_default(0, 0)
            if pp == 0 and len(params.values) == 1:
                if scr._modify_other_keys != 0:
                    term._before_mutate()
                    scr._modify_other_keys = 0
            elif pp == 4:
                pv = params.raw_or_default(1, 0) if len(params.values) == 2 else 0
                if pv in (0, 1, 2) and scr._modify_other_keys != pv:
                    term._before_mutate()
                    scr._modify_other_keys = pv
        return
    if prefix == 0x3E and final == 0x6E:  # '>n' XTMODKEYS reset
        if (
            term._profile.input.modify_other_keys_enabled
            and (
                not params.values
                or (len(params.values) == 1 and params.raw_or_default(0, -1) in (0, 4))
            )
            and scr._modify_other_keys != 0
        ):
            term._before_mutate()
            scr._modify_other_keys = 0
        return
    term._unhandled("csi", f"CSI {chr(prefix)}{chr(final)}")


def handle_osc_777(term: Terminal, data: bytes) -> None:
    r"""Parse ``OSC 777 ; notify ; <title> ; <body>`` desktop notifications.

    References
    ----------
    - `ghostty-org/ghostty rxvt_extension.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/osc/parsers/rxvt_extension.zig#L8-L45>`__

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> term = Terminal(record_events=True)
    >>> term.feed(b"\x1b]777;notify;Alert;Done\x07")
    >>> term.drain_events()[0].title
    'Alert'
    """
    if not term._policy.allow_notifications:
        return
    k = data.find(b";")
    if k == -1 or data[:k] != b"notify":
        return
    t_sep = data.find(b";", k + 1)
    if t_sep == -1:
        return
    max_nb = max(0, term._limits.max_notification_bytes)
    title_s, title_used = _cap_sanitized_bytes(data[k + 1 : t_sep], max_nb)
    body_s, _ = _cap_sanitized_bytes(
        data[t_sep + 1 :],
        max(0, max_nb - title_used),
    )
    if not title_s and not body_s:
        return
    term._emit_event(
        Notification(
            source=NotificationSource.OSC_777,
            title=title_s,
            body=body_s,
        ),
    )


def handle_osc_99(term: Terminal, data: bytes, out_term: bytes) -> None:
    r"""Parse Kitty ``OSC 99 ; <metadata> ; <payload>`` desktop notifications.

    Supports ``i=`` identifiers, ``d=0``/``1`` multi-chunk reassembly
    bounded by :attr:`~libvt.config.Limits.max_pending_notifications` and
    :attr:`~libvt.config.Limits.max_notification_bytes`, ``e=1`` Base64
    decoding, ``p=title``/``body``/``?``/``close``/``alive``, and
    ``u=0``/``1``/``2`` urgency levels.

    References
    ----------
    - `Kitty Desktop Notification Protocol (OSC 99)
      <https://sw.kovidgoyal.net/kitty/desktop-notifications/>`__
    - `ghostty-org/ghostty kitty_desktop_notification.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/osc/parsers/kitty_desktop_notification.zig#L287-L335>`__

    Examples
    --------
    >>> from libvt.terminal import Terminal
    >>> term = Terminal(record_events=True)
    >>> term.feed(b"\x1b]99;i=n1:d=0:p=title;Hi\x1b\\")
    >>> term.feed(b"\x1b]99;i=n1:d=1:p=body;Ok\x1b\\")
    >>> ev = term.drain_events()[0]
    >>> (ev.notification_id, ev.title, ev.body)
    ('n1', 'Hi', 'Ok')
    """
    if not term._policy.allow_notifications:
        return
    sep = data.find(b";")
    if sep == -1 or not data[:sep].isascii():
        return
    meta_s = data[:sep].decode("ascii")
    payload_b = data[sep + 1 :]

    notif_id = ""
    done = True
    b64 = False
    ptype = "title"
    urgency: NotificationUrgency | None = None
    if meta_s:
        for item in meta_s.split(":"):
            eq = item.find("=")
            if eq == -1:
                continue
            key = item[:eq]
            val = item[eq + 1 :]
            if key == "i":
                if val and all(
                    "a" <= ch <= "z"
                    or "A" <= ch <= "Z"
                    or "0" <= ch <= "9"
                    or ch in "-_+."
                    for ch in val
                ):
                    notif_id = val[:128]
            elif key == "d":
                done = val != "0"
            elif key == "e":
                b64 = val == "1"
            elif key == "p":
                ptype = val or "unknown"
            elif key == "u":
                if val == "0":
                    urgency = NotificationUrgency.LOW
                elif val == "1":
                    urgency = NotificationUrgency.NORMAL
                elif val == "2":
                    urgency = NotificationUrgency.HIGH

    if ptype == "?":
        if term._policy.allow_notification_queries:
            qid = notif_id or "0"
            reply = (
                f"\x1b]99;i={qid}:p=?;p=title,body:a=focus:u=0,1,2".encode("ascii")
                + out_term
            )
            term._emit_reply(reply)
        return

    if ptype in ("close", "alive"):
        term._pending_osc99.pop(notif_id, None)
        return

    max_nb = max(0, term._limits.max_notification_bytes)
    max_pend = max(0, term._limits.max_pending_notifications)
    entry = term._pending_osc99.get(notif_id)
    if entry is None:
        title_buf = bytearray()
        body_buf = bytearray()
        cur_urg = urgency if urgency is not None else NotificationUrgency.NORMAL
        used = 0
    else:
        title_buf, body_buf, prev_urg, used = entry
        cur_urg = urgency if urgency is not None else prev_urg

    rem = max(0, max_nb - used)
    if ptype in ("title", "body"):
        if b64:
            cleaned = payload_b.strip(b" \t\r\n")
            if len(cleaned) % 4 == 1:
                return
            padded = cleaned + (b"=" * ((-len(cleaned)) % 4))
            try:
                decoded_b = base64.b64decode(padded, validate=True) if rem > 0 else b""
            except binascii.Error:
                return
        else:
            decoded_b = payload_b
        chunk_b = decoded_b[:rem]
        used += len(chunk_b)
        if ptype == "body":
            body_buf.extend(chunk_b)
        else:
            title_buf.extend(chunk_b)

    if not done:
        if max_pend > 0:
            if (
                notif_id not in term._pending_osc99
                and len(term._pending_osc99) >= max_pend
            ):
                oldest_key = next(iter(term._pending_osc99))
                term._pending_osc99.pop(oldest_key, None)
            term._pending_osc99[notif_id] = (title_buf, body_buf, cur_urg, used)
        return

    term._pending_osc99.pop(notif_id, None)
    title_s, title_used = _cap_sanitized_bytes(title_buf, max_nb)
    body_s, _ = _cap_sanitized_bytes(body_buf, max(0, max_nb - title_used))
    if not title_s and not body_s:
        return
    term._emit_event(
        Notification(
            source=NotificationSource.OSC_99,
            notification_id=sanitize_terminal_text(notif_id),
            title=title_s,
            body=body_s,
            urgency=cur_urg,
        ),
    )


def handle_osc(
    term: Terminal,
    code: int,
    data: bytes,
    terminator: bytes,
) -> None:
    """Dispatch a completed ``OSC`` sequence onto *term*."""
    term._interrupt_rep()
    out_term = b"\x07" if terminator == b"\x07" else b"\x1b\\"

    if code == 0:
        term._before_mutate()
        text = data.decode("utf-8", errors="replace")
        term._title = text
        term._icon_title = text
        term._emit_event(TitleChanged(title=text, target=TitleTarget.BOTH))
    elif code == 1:
        term._before_mutate()
        text = data.decode("utf-8", errors="replace")
        term._icon_title = text
        term._aux_revision += 1
        term._emit_event(TitleChanged(title=text, target=TitleTarget.ICON))
    elif code == 2:
        term._before_mutate()
        text = data.decode("utf-8", errors="replace")
        term._title = text
        term._emit_event(TitleChanged(title=text, target=TitleTarget.WINDOW))
    elif code == 4:
        if not data:
            return
        pos = 0
        n_data = len(data)
        while pos <= n_data:
            semi1 = data.find(b";", pos)
            if semi1 == -1:
                break
            pal_idx = _parse_ascii_uint_bytes(data[pos:semi1], max_val=255)
            if pal_idx is None:
                break
            semi2 = data.find(b";", semi1 + 1)
            if semi2 == -1:
                spec_b = data[semi1 + 1 :]
                pos = n_data + 1
            else:
                spec_b = data[semi1 + 1 : semi2]
                pos = semi2 + 1
            if spec_b == b"?":
                if (
                    term._policy.emit_replies
                    and term._policy.allow_color_queries
                    and (
                        term._on_pty_write is not None
                        or len(term._replies) + 24 <= term._limits.max_reply_bytes
                    )
                ):
                    rgb_val = term._effective_palette_entry(pal_idx)
                    reply = (f"\x1b]4;{pal_idx};{_format_osc_rgb(rgb_val)}").encode(
                        "ascii",
                    )
                    term._emit_reply(reply + out_term)
                continue
            parsed_pal = _parse_osc_rgb(spec_b)
            if parsed_pal is None:
                break
            if term._guest_palette.get(pal_idx) != parsed_pal:
                term._before_mutate()
                term._guest_palette[pal_idx] = parsed_pal
                term._bump_appearance()
    elif code == 7:
        term._update_cwd(
            data.decode("utf-8", errors="replace"),
            source=CwdSource.OSC_7,
        )
    elif code == 8:
        text = data.decode("utf-8", errors="replace")
        sep = text.find(";")
        if sep == -1:
            return
        params_part = text[:sep]
        uri = text[sep + 1 :]
        term._before_mutate()
        if not uri:
            term._hyperlink = None
        else:
            link_id = ""
            for kv in params_part.split(":"):
                if kv.startswith("id="):
                    link_id = kv[3:]
                    break
            term._hyperlink = Hyperlink(uri=uri, id=link_id)
        term._sync_pen_cache()
    elif code == 9:
        text = data.decode("utf-8", errors="replace")
        parts = text.split(";")
        if (
            len(parts) >= 2
            and parts[0] == "4"
            and parts[1] in ("0", "1", "2", "3", "4")
        ):
            sub = int(parts[1])
            term._before_mutate()
            prog = (
                _parse_ascii_uint(parts[2], max_val=1_000) if len(parts) >= 3 else None
            )
            changed, status = term._status_store.apply_osc_9_4(sub, prog)
            if changed:
                term._aux_revision += 1
                term._emit_event(ProgramStatusChanged(status=status, task_id=""))
        elif len(parts) >= 2 and parts[0] == "9":
            term._update_cwd(";".join(parts[1:]), source=CwdSource.OSC_9_9)
        elif (
            (len(parts) == 1 and parts[0] in ("5", "10", "12"))
            or (
                len(parts) == 2
                and parts[0] == "10"
                and parts[1] in ("0", "1", "2", "3")
            )
            or (len(parts) >= 2 and parts[0] in ("1", "2", "3", "6", "7", "8", "11"))
        ):
            return
        elif data and term._policy.allow_notifications:
            max_nb = max(0, term._limits.max_notification_bytes)
            body_s, _ = _cap_sanitized_bytes(data, max_nb)
            if body_s:
                term._emit_event(
                    Notification(
                        source=NotificationSource.OSC_9,
                        body=body_s,
                    ),
                )
    elif code in (10, 11, 12):
        if not data:
            return
        cur_code = code
        pos = 0
        n_data = len(data)
        while cur_code <= 12 and pos <= n_data:
            semi = data.find(b";", pos)
            if semi == -1:
                spec_b = data[pos:]
                pos = n_data + 1
            else:
                spec_b = data[pos:semi]
                pos = semi + 1
            if spec_b == b"?":
                if (
                    term._policy.emit_replies
                    and term._policy.allow_color_queries
                    and (
                        term._on_pty_write is not None
                        or len(term._replies) + 23 <= term._limits.max_reply_bytes
                    )
                ):
                    cur_rgb = (
                        term._effective_fg_rgb()
                        if cur_code == 10
                        else (
                            term._effective_bg_rgb()
                            if cur_code == 11
                            else term._effective_cursor_rgb()
                        )
                    )
                    reply = (f"\x1b]{cur_code};{_format_osc_rgb(cur_rgb)}").encode(
                        "ascii",
                    )
                    term._emit_reply(reply + out_term)
            else:
                parsed_rgb = _parse_osc_rgb(spec_b)
                if parsed_rgb is None:
                    break
                if cur_code == 10 and term._guest_fg_rgb != parsed_rgb:
                    term._before_mutate()
                    term._guest_fg_rgb = parsed_rgb
                    term._bump_appearance()
                elif cur_code == 11 and term._guest_bg_rgb != parsed_rgb:
                    term._before_mutate()
                    term._guest_bg_rgb = parsed_rgb
                    term._bump_appearance()
                elif cur_code == 12 and term._guest_cursor_rgb != parsed_rgb:
                    term._before_mutate()
                    term._guest_cursor_rgb = parsed_rgb
                    term._bump_appearance()
            cur_code += 1
    elif code == 99:
        handle_osc_99(term, data, out_term)
    elif code == 777:
        handle_osc_777(term, data)
    elif code == 104:
        if not term._guest_palette:
            return
        if not data:
            term._before_mutate()
            term._guest_palette.clear()
            term._bump_appearance()
            return
        saw_nonempty = False
        mutated_pal = False
        pos = 0
        n_data = len(data)
        while pos <= n_data:
            semi = data.find(b";", pos)
            if semi == -1:
                tok = data[pos:]
                pos = n_data + 1
            else:
                tok = data[pos:semi]
                pos = semi + 1
            if not tok:
                continue
            saw_nonempty = True
            pal_idx = _parse_ascii_uint_bytes(tok, max_val=255)
            if pal_idx is not None and pal_idx in term._guest_palette:
                if not mutated_pal:
                    term._before_mutate()
                    mutated_pal = True
                term._guest_palette.pop(pal_idx, None)
        if not saw_nonempty and term._guest_palette:
            term._before_mutate()
            term._guest_palette.clear()
            mutated_pal = True
        if mutated_pal:
            term._bump_appearance()
    elif code == 110:
        if not data and term._guest_fg_rgb is not None:
            term._before_mutate()
            term._guest_fg_rgb = None
            term._bump_appearance()
    elif code == 111:
        if not data and term._guest_bg_rgb is not None:
            term._before_mutate()
            term._guest_bg_rgb = None
            term._bump_appearance()
    elif code == 112:
        if not data and term._guest_cursor_rgb is not None:
            term._before_mutate()
            term._guest_cursor_rgb = None
            term._bump_appearance()
    elif code == 52:
        semi = data.find(b";")
        if semi == -1:
            return
        sel = _parse_osc52_selection(data[:semi])
        if sel is None:
            return
        body = data[semi + 1 :]
        if body == b"?":
            if term._policy.clipboard_read == ClipboardReadPolicy.EMIT_EVENT:
                term._emit_event(ClipboardReadRequested(selection=sel))
            return
        if term._policy.allow_clipboard_write:
            try:
                raw_clip = base64.b64decode(body, validate=False)
                clip_text = raw_clip.decode("utf-8", errors="replace")
            except (binascii.Error, ValueError):
                return
            term._emit_event(ClipboardWrite(selection=sel, text=clip_text))
    elif code == 133:
        text = data.decode("utf-8", errors="replace")
        parts = text.split(";")
        raw_kind = parts[0][:1] if parts and parts[0] else ""
        if raw_kind in ("A", "B", "C", "D"):
            kind = PromptKind(raw_kind)
            exit_code: int | None = None
            is_continuation = any(p.strip() in ("k=c", "k=s", "k=r") for p in parts[1:])
            if kind == PromptKind.COMMAND_FINISHED and len(parts) >= 2:
                exit_code = _parse_ascii_int(
                    parts[1],
                    min_val=-2_147_483_648,
                    max_val=2_147_483_647,
                )
            term._record_prompt_mark(
                kind,
                osc_code=133,
                exit_code=exit_code,
                is_continuation=is_continuation,
            )
    elif code == 633:
        text = data.decode("utf-8", errors="replace")
        subcmd, sep0, rest = text.partition(";")
        if subcmd in ("A", "B", "C", "D"):
            parts = text.split(";")
            kind = PromptKind(subcmd)
            exit_code_633: int | None = None
            is_cont_633 = any(p.strip() in ("k=c", "k=s", "k=r") for p in parts[1:])
            if kind == PromptKind.COMMAND_FINISHED and len(parts) >= 2:
                exit_code_633 = _parse_ascii_int(
                    parts[1],
                    min_val=-2_147_483_648,
                    max_val=2_147_483_647,
                )
            term._record_prompt_mark(
                kind,
                osc_code=633,
                exit_code=exit_code_633,
                is_continuation=is_cont_633,
            )
        elif subcmd == "E" and sep0:
            cmd_raw, sep_n, nonce_raw = rest.partition(";")
            command = _unescape_osc_633(cmd_raw)
            nonce = _unescape_osc_633(nonce_raw) if sep_n and nonce_raw else None
            term._emit_event(ShellCommandReported(command=command, nonce=nonce))
        elif subcmd == "P" and sep0:
            prop_field, _, _ = rest.partition(";")
            prop_k_raw, sep_eq, prop_v_raw = prop_field.partition("=")
            prop_k = _unescape_osc_633(prop_k_raw)
            if sep_eq and prop_k:
                prop_v = _unescape_osc_633(prop_v_raw)
                if prop_k == "Cwd":
                    term._update_cwd(prop_v, source=CwdSource.OSC_633_P)
                else:
                    term._emit_event(
                        ShellPropertyChanged(name=prop_k, value=prop_v),
                    )
    elif code == 7501:
        if data == b"?":
            cap = term._profile.identity.osc_7501_capabilities
            if term._policy.allow_program_status_query and cap:
                term._emit_reply(f"\x1b]7501;{cap}".encode("ascii") + out_term)
            return
        term._before_mutate()
        changed, rec = term._status_store.apply_osc_7501(data)
        if changed:
            term._aux_revision += 1
            tid = rec.id if rec is not None else ""
            term._emit_event(ProgramStatusChanged(status=rec, task_id=tid))
    else:
        term._unhandled("osc", f"OSC {code}")


def handle_decrqss(term: Terminal, req: bytes) -> None:
    """Dispatch a ``DECRQSS`` (``DCS $ q <req> ST``) status-string request."""
    scr = term._screens.active
    if req == b"m":
        sgr_body = _style_to_sgr(term._style)[2:]  # strip leading ESC [
        term._emit_reply(f"\x1bP1$r{sgr_body}\x1b\\".encode("ascii"))
    elif req == b"r":
        sr = scr.scroll_region
        term._emit_reply(
            f"\x1bP1$r{sr.top + 1};{sr.bottom + 1}r\x1b\\".encode("ascii"),
        )
    elif req == b"s" and term._modes.is_set(Mode.DECLRMM):
        sr = scr.scroll_region
        term._emit_reply(
            f"\x1bP1$r{sr.left + 1};{sr.right + 1}s\x1b\\".encode("ascii"),
        )
    elif req == b" q":
        shape_map = {
            (CursorShape.BLOCK, True): 1,
            (CursorShape.BLOCK, False): 2,
            (CursorShape.UNDERLINE, True): 3,
            (CursorShape.UNDERLINE, False): 4,
            (CursorShape.BAR, True): 5,
            (CursorShape.BAR, False): 6,
        }
        code = shape_map[(scr._cur_shape, scr._cur_blinking)]
        term._emit_reply(f"\x1bP1$r{code} q\x1b\\".encode("ascii"))
    elif req == b'"q':
        code = 1 if term._protected else 0
        term._emit_reply(f'\x1bP1$r{code}"q\x1b\\'.encode("ascii"))
    else:
        term._emit_reply(b"\x1bP0$r\x1b\\")


def handle_xtgettcap(term: Terminal, data: bytes) -> None:
    """Dispatch an ``XTGETTCAP`` (``DCS + q <hex-names> ST``) capability query."""
    for hex_name in data.split(b";"):
        if not hex_name:
            continue
        try:
            cap_name = bytes.fromhex(hex_name.decode("ascii")).decode("ascii")
        except ValueError:
            term._emit_reply(b"\x1bP0+r\x1b\\")
            continue
        if cap_name in _TERMINFO_CAPS:
            val = _TERMINFO_CAPS[cap_name]
            enc_k = _hex_encode(cap_name)
            if val:
                enc_v = _hex_encode(val)
                term._emit_reply(f"\x1bP1+r{enc_k}={enc_v}\x1b\\".encode("ascii"))
            else:
                term._emit_reply(f"\x1bP1+r{enc_k}\x1b\\".encode("ascii"))
        else:
            term._emit_reply(b"\x1bP0+r\x1b\\")


def handle_dcs(
    term: Terminal,
    prefix: int,
    params: CsiParams,
    intermediates: bytes,
    final: int,
    data: bytes,
) -> None:
    """Dispatch a completed ``DCS`` sequence onto *term*."""
    term._interrupt_rep()
    # DECRQSS: DCS $ q <req> ST
    if prefix == 0 and intermediates == b"$" and final == 0x71:
        if term._profile.queries.decrqss_enabled:
            handle_decrqss(term, data)
        return

    # XTGETTCAP: DCS + q <hex-names> ST
    if prefix == 0 and intermediates == b"+" and final == 0x71:
        if term._profile.queries.xtgettcap_enabled:
            handle_xtgettcap(term, data)
        return

    # tmux passthrough: DCS tmux; ESC ESC ... ST (final='t', data=b"mux;...")
    if (
        prefix == 0
        and not intermediates
        and not params.values
        and final == 0x74
        and data.startswith(b"mux;")
    ):
        unwrapped = bytes(memoryview(data)[4:])
        if term._record_events or term._on_event is not None:
            term._emit_event(Passthrough(data=unwrapped))
        if term._policy.allow_passthrough and term._passthrough_depth < 2:
            if term._passthrough_depth == 0:
                if term._passthrough_parser is None:
                    term._passthrough_parser = Parser(
                        encoding=term._parser.encoding,
                        allow_encoding_switch=term._profile.screen.allow_encoding_switch,
                        tmux_window_rename=term._profile.screen.allow_esc_k_title,
                        abort_dispatch_osc=term._policy.abort_dispatch_osc,
                        limits=term._limits,
                    )
                inner_parser = term._passthrough_parser
            else:
                inner_parser = Parser(
                    encoding=term._parser.encoding,
                    allow_encoding_switch=term._profile.screen.allow_encoding_switch,
                    tmux_window_rename=term._profile.screen.allow_esc_k_title,
                    abort_dispatch_osc=term._policy.abort_dispatch_osc,
                    limits=term._limits,
                )
            term._passthrough_depth += 1
            try:
                inner_parser.feed_to(unwrapped, term._sink)
            finally:
                term._passthrough_depth -= 1
        return

    # SIXEL: DCS Ps... q <sixel> ST
    if prefix == 0 and not intermediates and final == 0x71:
        scr = term._screens.active
        orig_row, orig_col = scr._cur_row, scr._cur_col
        if term._policy.track_graphics:
            term._before_mutate()
            decsdm = term._modes.is_set(Mode.DECSDM)
            anchor_r = 0 if decsdm else orig_row
            anchor_c = 0 if decsdm else orig_col
            gfx = scr.ensure_graphics()
            prepared = gfx.prepare_sixel(
                data,
                col=anchor_c,
                screen_cols=scr.cols,
                cell_width_px=term._profile.screen.cell_width_px,
                cell_height_px=term._profile.screen.cell_height_px,
            )
            if prepared is not None:
                w_px, h_px, s_rows, s_cols = prepared
                pre_scrolled = scr._scrolled_total
                top, bottom, left, right = term._effective_margins(scr)
                in_margins = top <= orig_row <= bottom and left <= orig_col <= right
                if decsdm:
                    post_r = anchor_r
                    eff_rows = max(1, min(s_rows, scr.rows - anchor_r))
                    min_sixel_abs = 0
                else:
                    post_r = term._advance_rows(scr, s_rows, final_col=0)
                    eff_rows = min(s_rows, max(1, scr.rows - post_r))
                    if in_margins and top > 0:
                        min_sixel_abs = scr._scrolled_total + top
                    elif scr._scrolled_total == pre_scrolled:
                        min_sixel_abs = scr._scrolled_total + (top if in_margins else 0)
                    else:
                        min_sixel_abs = scr._scrolled_total - len(scr._history)
                gfx.commit_sixel(
                    payload_len=len(data),
                    width_px=w_px,
                    height_px=h_px,
                    row=post_r,
                    col=anchor_c,
                    rows=eff_rows,
                    cols=s_cols,
                    scrolled_total=scr._scrolled_total,
                    min_abs=min_sixel_abs,
                )
        if term._record_events or term._on_event is not None:
            term._emit_event(
                SixelGraphic(
                    data=SixelData(
                        row=orig_row,
                        col=orig_col,
                        params=params.values,
                        payload=data,
                    ),
                ),
            )
        return

    inter_s = intermediates.decode("ascii", errors="replace")
    term._unhandled("dcs", f"DCS {inter_s}{chr(final)}")
