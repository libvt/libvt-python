"""Terminal identity profiles, security policies, and resource ceilings."""

from __future__ import annotations

import enum
import typing as t
from dataclasses import dataclass

#: East Asian Ambiguous (``EA=A``) cell width setting (``1`` Western, ``2`` CJK).
type AmbiguousWidth = t.Literal[1, 2]

#: Supported ``G0``..``G3`` charsets (US-ASCII, DEC Special, UK, CP437).
type Charset = t.Literal["B", "0", "A", "U"]

#: ``SIXEL`` cell-overwrite and rectangular-erase clipping policy.
type SixelErasePolicy = t.Literal["cell_mask", "whole_image"]


class DeccolmBehavior(enum.StrEnum):
    """How ``DECCOLM`` (``CSI ? 3 h`` / ``CSI ? 3 l``) handles column switching."""

    IGNORE = "ignore"
    CLEAR_ONLY = "clear_only"
    GATED_BY_MODE_40 = "gated_by_mode_40"
    ALWAYS = "always"


class ColorScheme(enum.IntEnum):
    """``CSI ? 997 ; Ps n`` color-scheme values (``DEC ?2031`` / ``DSR ?996n``)."""

    DARK = 1
    LIGHT = 2


class RisAltScreenBehavior(enum.StrEnum):
    """How ``RIS`` (``ESC c``) handles an active ``?47``/``?1047``/``?1049`` screen."""

    EXIT_TO_PRIMARY = "exit_to_primary"
    KEEP_ACTIVE_SCREEN = "keep_active_screen"


class ClipboardReadPolicy(enum.StrEnum):
    """How ``OSC 52 ; <selection> ; ?`` clipboard read requests are handled."""

    IGNORE = "ignore"
    EMIT_EVENT = "emit_event"


@dataclass(frozen=True, slots=True, kw_only=True)
class Identity:
    r"""Device identification strings and ``OSC 7501`` capability advertisement.

    Attributes
    ----------
    name : str
        Human-readable profile identifier.
    da1 : bytes
        Primary Device Attributes (``CSI c``) response bytes.
    da2 : bytes
        Secondary Device Attributes (``CSI > c``) response bytes.
    xtversion : str
        Version banner emitted in ``DCS > | <xtversion> ST`` (``CSI > q``).
    osc_7501_capabilities : str
        Payload body returned for ``OSC 7501 ; ?`` queries when enabled
        (``""`` when unsupported, ``"?"`` for ``tmux``, or full capability
        list on :data:`DEFAULT_PROFILE`).

    References
    ----------
    - `ghostty-org/ghostty src/terminal/device_attributes.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/device_attributes.zig#L37-L68>`__
    - `tmux/tmux input.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L1582-L1609>`__

    Examples
    --------
    >>> from libvt.config import Identity
    >>> Identity(name="custom", xtversion="custom 1.0").xtversion
    'custom 1.0'
    """

    name: str = "libvt"
    da1: bytes = b"\x1b[?62;22c"
    da2: bytes = b"\x1b[>1;10;0c"
    xtversion: str = "libvt 0.1"
    osc_7501_capabilities: str = (
        "?:states=idle,working,done,blocked,error:kinds=permission,question,auth"
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryBehavior:
    """Terminal status-request and default-color query capabilities.

    Attributes
    ----------
    decrqss_enabled : bool
        Answer ``DECRQSS`` (``DCS $ q Pt ST``) requests (default ``True``).
    xtgettcap_enabled : bool
        Answer ``XTGETTCAP`` (``DCS + q <hex> ST``) capability queries
        (default ``True``; ``False`` inside ``tmux`` panes).
    kitty_keyboard_query_enabled : bool
        Answer ``CSI ? u`` Kitty keyboard flag queries (default ``True``;
        ``False`` inside ``tmux`` panes and ``xterm``).
    color_scheme : ColorScheme
        Default scheme reported for ``CSI ? 996 n`` color-scheme queries.
    fg_rgb : tuple[int, int, int]
        Default foreground 8-bit RGB reported for ``OSC 10 ; ?``.
    bg_rgb : tuple[int, int, int]
        Default background 8-bit RGB reported for ``OSC 11 ; ?``.
    cursor_rgb : tuple[int, int, int]
        Default cursor 8-bit RGB reported for ``OSC 12 ; ?``.
    xtsmgraphics_enabled : bool
        Answer ``XTSMGRAPHICS`` (``CSI ? Pi ; Pa ; Pv S``) queries; when
        ``False``, ignore ``XTSMGRAPHICS`` silently (default ``True``).
    xtsmgraphics_geometry_enabled : bool
        Allow ``XTSMGRAPHICS`` ``Pi = 2`` ``SIXEL`` pixel-geometry queries
        (default ``True``; ``False`` in ``tmux``).
    xtsmgraphics_set_enabled : bool
        Allow ``XTSMGRAPHICS`` ``Pa = 3`` register and geometry writes
        (default ``True``; ``False`` in ``tmux``).
    sixel_color_registers : int
        Default ``SIXEL`` color-register count for ``Pi = 1`` (default ``256``).
    max_sixel_color_registers : int
        Maximum ``SIXEL`` color-register count for ``Pi = 1, Pa = 4`` (default
        ``1024``).

    Raises
    ------
    ValueError
        If ``sixel_color_registers < 2`` or exceeds ``max_sixel_color_registers``.

    References
    ----------
    - `xterm Control Sequences — XTSMGRAPHICS (CSI ? Pi ; Pa ; Pv S)
      <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__

    Examples
    --------
    >>> from libvt.config import QueryBehavior
    >>> QueryBehavior().sixel_color_registers
    256
    """

    decrqss_enabled: bool = True
    xtgettcap_enabled: bool = True
    kitty_keyboard_query_enabled: bool = True
    color_scheme: ColorScheme = ColorScheme.DARK
    fg_rgb: tuple[int, int, int] = (0xE5, 0xE5, 0xE5)
    bg_rgb: tuple[int, int, int] = (0x1E, 0x1E, 0x1E)
    cursor_rgb: tuple[int, int, int] = (0xE5, 0xE5, 0xE5)
    xtsmgraphics_enabled: bool = True
    xtsmgraphics_geometry_enabled: bool = True
    xtsmgraphics_set_enabled: bool = True
    sixel_color_registers: int = 256
    max_sixel_color_registers: int = 1_024

    def __post_init__(self) -> None:
        """Validate ``SIXEL`` color-register bounds."""
        if (
            isinstance(self.sixel_color_registers, bool)
            or not isinstance(self.sixel_color_registers, int)
            or isinstance(self.max_sixel_color_registers, bool)
            or not isinstance(self.max_sixel_color_registers, int)
            or self.sixel_color_registers < 2
            or self.max_sixel_color_registers < self.sixel_color_registers
        ):
            msg = (
                "expected 2 <= sixel_color_registers <= max_sixel_color_registers, "
                f"got ({self.sixel_color_registers!r}, "
                f"{self.max_sixel_color_registers!r})"
            )
            raise ValueError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class ScreenBehavior:
    r"""Grid, margin, reset, and pixel-geometry semantics.

    Attributes
    ----------
    pending_wrap_phantom_col : bool
        When ``True``, ``pending_wrap`` treats the cursor as occupying phantom
        column ``cols`` across ``EL``/``ED``, ``ECH``/``ICH``/``DCH``, vertical
        motions, ``DECRC``, ``CPR``, and ``CUB`` / ``BS``.
    cbt_preserves_pending_wrap : bool
        Keep a deferred line wrap when cursor backward tabulation moves the cursor.
    reflow_on_resize : bool
        Default reflow behavior for :meth:`~libvt.terminal.Terminal.resize`
        when ``reflow=None``.
    ed3_clears_scrollback_on_alt : bool
        When ``True``, ``CSI 3 J`` executed while the alternate screen is active
        clears primary scrollback history.
    ed2_scrolls_primary_to_history : bool
        When ``True``, primary-screen ``CSI 2 J`` (and ``CSI J`` at ``(0, 0)``)
        scrolls rows up to the last non-empty or image-bearing row into
        scrollback before clearing with ``BCE``.
    erase_severs_history_wrap : bool
        When ``True``, an in-place ``ED`` or ``EL`` that erases the incoming
        continuation at the top of the screen ends the scrollback line, as
        does ``DECALN``. When ``False``, these operations retain the soft wrap.
    top_margin_scrolls_to_history : bool
        When ``True``, primary-screen full-width upward scrolls push
        ``DECSTBM``'s top row into scrollback even when ``top > 0``.
    hpr_vpr_enabled : bool
        When ``True``, ``HPR`` (``CSI Ps a``) and ``VPR`` (``CSI Ps e``) move
        the cursor relatively; when ``False``, both are ignored.
    il_dl_resets_col : bool
        When ``True``, ``IL`` and ``DL`` move the cursor to the active left
        margin; when ``False``, the cursor column is preserved.
    rep_wraps : bool
        When ``True``, ``REP`` (``CSI Ps b``) autowraps across the right
        margin; when ``False``, ``REP`` halts at phantom column ``cols``.
    rep_uses_last_graphic : bool
        Repeat the last spacing character across intervening controls, until a
        hard reset. When false, an intervening control clears the REP source.
    default_g1_charset : Charset
        Initial ``G1`` character-set designation on startup and ``RIS``.
    decstr_enabled : bool
        When ``True``, ``DECSTR`` (``CSI ! p``) performs a soft terminal reset;
        when ``False``, ``CSI ! p`` is ignored.
    declrmm_enabled : bool
        When ``True``, DEC mode ``?69`` (``DECLRMM``) enables ``DECSLRM``
        horizontal margins on ``CSI Pl ; Pr s``; when ``False``, ``?69`` is
        unrecognized and ``CSI ... s`` executes ``SCOSC``.
    xtsave_enabled : bool
        When ``True``, ``XTSAVE`` (``CSI ? Pm s``) and ``XTRESTORE``
        (``CSI ? Pm r``) save and restore DEC private modes (default ``True``;
        ``False`` inside ``tmux`` panes).
    separate_alt_save_cursor : bool
        When ``True``, ``DECSC`` / ``SCOSC`` uses an independent cursor save
        slot rather than sharing primary-screen state with ``?1049`` (and
        ``?1048`` is unrecognized).
    alternate_entry_preserves_cursor : bool
        Carry the current cursor position and pending wrap into the blank
        alternate screen on ``?47h``, ``?1047h``, and ``?1049h``.
    ris_alt_screen : RisAltScreenBehavior
        Whether ``RIS`` (``ESC c``) exits to the primary screen
        (``EXIT_TO_PRIMARY``) or resets the active alternate screen in place
        while preserving primary history and saved cursor
        (``KEEP_ACTIVE_SCREEN``).
    allow_esc_k_title : bool
        When ``True``, ``ESC k <name> ESC \`` is consumed as a window-rename
        control string rather than printed onto the grid.
    cell_width_px : int
        Nominal cell width in pixels for ``CSI 14 t``, ``CSI 16 t``, ``?1016``,
        ``?2048``, ``TIOCSWINSZ``, and ``SIXEL`` / Kitty geometry (default ``8``).
    cell_height_px : int
        Nominal cell height in pixels for ``CSI 14 t``, ``CSI 16 t``,
        ``?1016``, ``?2048``, ``TIOCSWINSZ``, and ``SIXEL`` / Kitty geometry
        (default ``16``).
    sixel_erase_policy : SixelErasePolicy
        How text overwrites and cell erases affect ``SIXEL`` placements
        (``"cell_mask"`` or ``"whole_image"``).
    deccolm : DeccolmBehavior
        How ``DECCOLM`` (``CSI ? 3 h`` / ``CSI ? 3 l``) switches between 80 and
        132 columns (default ``DeccolmBehavior.GATED_BY_MODE_40``, requiring
        ``CSI ? 40 h`` first; ``DeccolmBehavior.ALWAYS`` honors ``?3``
        unconditionally; ``DeccolmBehavior.CLEAR_ONLY`` clears and homes
        without resizing; ``DeccolmBehavior.IGNORE`` ignores ``?3`` and
        ``?40``). Resetting ``?3l`` when enabled selects 80 columns rather than
        restoring a prior arbitrary width.
    allow_encoding_switch : bool
        When ``True``, ``ESC % G`` selects UTF-8 wire decoding and ``ESC % @``
        selects legacy Latin-1 wire decoding (default ``False``).
    """

    pending_wrap_phantom_col: bool = False
    cbt_preserves_pending_wrap: bool = False
    reflow_on_resize: bool = True
    ed3_clears_scrollback_on_alt: bool = False
    ed2_scrolls_primary_to_history: bool = False
    erase_severs_history_wrap: bool = True
    top_margin_scrolls_to_history: bool = False
    hpr_vpr_enabled: bool = True
    il_dl_resets_col: bool = True
    rep_wraps: bool = True
    rep_uses_last_graphic: bool = False
    default_g1_charset: Charset = "B"
    decstr_enabled: bool = True
    declrmm_enabled: bool = True
    xtsave_enabled: bool = True
    separate_alt_save_cursor: bool = False
    alternate_entry_preserves_cursor: bool = False
    ris_alt_screen: RisAltScreenBehavior = RisAltScreenBehavior.EXIT_TO_PRIMARY
    allow_esc_k_title: bool = False
    cell_width_px: int = 8
    cell_height_px: int = 16
    sixel_erase_policy: SixelErasePolicy = "cell_mask"
    deccolm: DeccolmBehavior = DeccolmBehavior.GATED_BY_MODE_40
    allow_encoding_switch: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class InputBehavior:
    """Protocol negotiation switches governing keyboard state mutations.

    Attributes
    ----------
    kitty_keyboard_enabled : bool
        Accept ``CSI > flags u``, ``CSI < n u``, and ``CSI = flags ; m u``
        Kitty keyboard stack updates (default ``True``).
    modify_other_keys_enabled : bool
        Accept ``CSI > 4 ; Pv m`` / ``CSI > 4 n`` and ``CSI ? 4 m``
        ``XTMODKEYS`` updates and queries (default ``True``).
    reset_any_mouse_encoding : bool
        A reset of either SGR mouse encoding selects classic coordinates.
        By default the reset applies only to the selected encoding.
    """

    kitty_keyboard_enabled: bool = True
    modify_other_keys_enabled: bool = True
    reset_any_mouse_encoding: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class UnicodeBehavior:
    """Unicode East Asian width and emoji variation-selector semantics.

    Attributes
    ----------
    ambiguous_width : AmbiguousWidth
        Rendered cell width of Unicode ``East_Asian_Width=A`` (Ambiguous)
        characters excluding ``U+FFFD`` (``1`` Western default, ``2`` CJK
        legacy width).
    vs15_narrows_wide_emoji : bool
        When ``True`` (default), ``U+FE0E`` narrows standalone wide emoji
        listed in ``emoji-variation-sequences.txt`` from ``2`` columns to ``1``.
    vs16_always_wide : bool
        When ``True``, ``U+FE0F`` widens any narrow spacing base rather than
        only ``emoji-variation-sequences.txt`` bases.
    """

    ambiguous_width: AmbiguousWidth = 1
    vs15_narrows_wide_emoji: bool = True
    vs16_always_wide: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Profile:
    r"""Peer-neutral terminal capability profile composed of domain groups.

    Attributes
    ----------
    identity : Identity
        Device attributes, ``XTVERSION`` banner, and ``OSC 7501`` capabilities.
    queries : QueryBehavior
        Status-request switches and default RGB / color-scheme values.
    screen : ScreenBehavior
        Grid wrapping, margin, reset, ``ESC k`` rename, and pixel geometry rules.
    input : InputBehavior
        Keyboard protocol state switches (Kitty ``CSI u`` and ``XTMODKEYS``).
    unicode : UnicodeBehavior
        East Asian Ambiguous cell width and variation-selector rules.

    References
    ----------
    - `ghostty-org/ghostty src/terminal/device_attributes.zig (v1.4.0)
      <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/device_attributes.zig#L37-L68>`__
    - `tmux/tmux screen-write.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/screen-write.c#L423-L437>`__
    - `Unicode Standard Annex #11 — East Asian Width
      <https://www.unicode.org/reports/tr11/>`__

    Examples
    --------
    >>> from libvt.config import Profile, ScreenBehavior
    >>> prof = Profile(screen=ScreenBehavior(cell_width_px=10, cell_height_px=20))
    >>> (prof.screen.cell_width_px, prof.screen.cell_height_px)
    (10, 20)
    """

    identity: Identity = Identity()
    queries: QueryBehavior = QueryBehavior()
    screen: ScreenBehavior = ScreenBehavior()
    input: InputBehavior = InputBehavior()
    unicode: UnicodeBehavior = UnicodeBehavior()


#: Default ``OSC 7`` ``file://`` hostnames accepted by
#: :class:`~libvt.terminal.Terminal`.
DEFAULT_OSC7_HOSTS: frozenset[str] = frozenset({"", "localhost"})


@dataclass(frozen=True, slots=True, kw_only=True)
class Policy:
    r"""Default-deny host security and strictness policy.

    Attributes
    ----------
    emit_replies : bool
        Emit automatic terminal query and notification response bytes into
        :meth:`~libvt.terminal.Terminal.drain_replies` or ``on_pty_write``
        (default ``True``; set ``False`` for passive multiplexer/observer taps).
    allow_title_report : bool
        Permit ``CSI 21 t`` window-title report replies (default ``False``).
    clipboard_read : ClipboardReadPolicy
        Disposition for ``OSC 52 ; <selection> ; ?`` clipboard read queries
        (``IGNORE`` drops silently by default; ``EMIT_EVENT`` emits
        :class:`~libvt.events.ClipboardReadRequested` without fabricating reply
        bytes).
    allow_clipboard_write : bool
        Emit :class:`~libvt.events.ClipboardWrite` events on ``OSC 52`` writes
        (default ``True``; no host clipboard is ever mutated by ``libvt``).
    allow_color_queries : bool
        Permit ``OSC 4 ; c ; ?``, ``OSC 10 ; ?`` through ``OSC 12 ; ?``, and
        ``CSI ? 996 n`` palette and color-scheme replies (default ``True``).
    allow_program_status_query : bool
        Permit ``OSC 7501 ; ?`` capability replies whenever
        ``profile.identity.osc_7501_capabilities`` is non-empty (default ``True``).
    allow_unsafe_uris : bool
        Allow schemes outside ``http://``, ``https://``, and ``mailto:`` in
        HTML ``<a href>`` output (default ``False``).
    allow_passthrough : bool
        Replay unwrapped ``DCS tmux; ESC ESC ... ST`` inner byte streams
        through a persistent passthrough parser in addition to emitting
        :class:`~libvt.events.Passthrough` (default ``False``, matching
        ``tmux``'s ``allow-passthrough off``).
    abort_dispatch_osc : bool
        When ``True``, dispatch an accumulated ``OSC`` string if interrupted by
        a non-``\`` ``ESC`` byte (matching ``tmux`` / ``Ghostty`` state-exit
        behavior). Defaults to ``False`` (DEC STD 070 abort-and-drop).
    osc7_hosts : frozenset[str] | None
        Lowercase hostnames in ``OSC 7`` ``file://<host>/...`` URIs permitted
        to update :attr:`~libvt.terminal.Terminal.cwd`. ``None`` (default)
        uses ``{"", "localhost"}`` on :class:`~libvt.terminal.Terminal` and
        automatically adds the local hostname in
        :func:`~libvt.aio.open_pty`.
    strict : bool
        Raise :exc:`~libvt.exc.ProtocolError` on unrecognized or overflowing
        escape sequences instead of ignoring or recording
        :class:`~libvt.events.UnhandledSequence` (default ``False``).
    track_graphics : bool
        Track ``SIXEL`` and Kitty ``APC G`` image metadata and grid
        placements (default ``True``).
    allow_notifications : bool
        Emit :class:`~libvt.events.Notification` events on ``OSC 9``, Kitty
        ``OSC 99``, and ``OSC 777;notify`` sequences (default ``True``).
    allow_notification_queries : bool
        Answer Kitty ``OSC 99`` ``p=?`` capability queries when
        ``emit_replies`` and ``allow_notifications`` are ``True`` (default
        ``False``).
    """

    emit_replies: bool = True
    allow_title_report: bool = False
    clipboard_read: ClipboardReadPolicy = ClipboardReadPolicy.IGNORE
    allow_clipboard_write: bool = True
    allow_color_queries: bool = True
    allow_program_status_query: bool = True
    allow_unsafe_uris: bool = False
    allow_passthrough: bool = False
    abort_dispatch_osc: bool = False
    osc7_hosts: frozenset[str] | None = None
    strict: bool = False
    track_graphics: bool = True
    allow_notifications: bool = True
    allow_notification_queries: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    """Resource ceilings protecting memory and CPU against hostile byte streams.

    Attributes
    ----------
    max_grapheme_codepoints : int
        Maximum Unicode codepoints stored in a single grid cell (default ``32``).
    max_csi_params : int
        Maximum parameter slots retained in a ``CSI`` or ``DCS`` header.
    max_osc_bytes : int
        Maximum payload bytes buffered for an ``OSC`` sequence.
    max_dcs_bytes : int
        Maximum payload bytes buffered for a ``DCS`` sequence (default
        ``8_388_608``, sized above ``max_apc_bytes`` so 4 MiB graphics wrapped
        in ``DCS tmux;`` fit without truncation).
    max_apc_bytes : int
        Maximum payload bytes buffered for an ``APC`` sequence.
    max_reply_bytes : int
        Maximum unread bytes queued in :meth:`~libvt.terminal.Terminal.drain_replies`.
    max_rep_count : int
        Maximum repeat count executed by ``REP`` (``CSI Ps b``).
    max_prompt_zones : int
        Maximum ``OSC 133`` prompt zones retained on a terminal.
    max_status_records : int
        Maximum concurrent ``OSC 7501`` task records retained in the store
        (default ``256``).
    max_events : int
        Maximum unread :data:`~libvt.events.Event` items retained when
        ``record_events=True``.
    max_event_bytes : int
        Maximum cumulative payload bytes retained across unread events when
        ``record_events=True`` (default ``16_777_216``).
    max_keyboard_stack : int
        Maximum entries per screen in the Kitty ``CSI u`` keyboard stack.
    max_recorder_bytes : int
        Maximum raw input bytes retained by :class:`~libvt.terminal.FlightRecorder`.
    max_images : int
        Maximum stored Kitty / ``SIXEL`` image metadata entries per screen
        (default ``256``).
    max_placements : int
        Maximum active + scrollback image placements retained per screen
        (default ``1_024``).
    max_image_dimension : int
        Maximum pixel width or height accepted for ``SIXEL`` or Kitty images
        (default ``10_000``).
    max_pending_notifications : int
        Maximum concurrent incomplete Kitty ``OSC 99`` (``d=0``) chunked
        notifications retained (default ``16``).
    max_notification_bytes : int
        Maximum cumulative UTF-8 text bytes retained per notification payload
        (default ``16_384``).
    """

    max_grapheme_codepoints: int = 32
    max_csi_params: int = 32
    max_osc_bytes: int = 131_072
    max_dcs_bytes: int = 8_388_608
    max_apc_bytes: int = 4_194_304
    max_reply_bytes: int = 65_536
    max_rep_count: int = 4_096
    max_prompt_zones: int = 1_024
    max_status_records: int = 256
    max_events: int = 4_096
    max_event_bytes: int = 16_777_216
    max_keyboard_stack: int = 8
    max_recorder_bytes: int = 4_096
    max_images: int = 256
    max_placements: int = 1_024
    max_image_dimension: int = 10_000
    max_pending_notifications: int = 16
    max_notification_bytes: int = 16_384


#: Default modern VT500 / ``Ghostty``-aligned terminal profile.
DEFAULT_PROFILE: Profile = Profile()

#: Default host security and query policy.
DEFAULT_POLICY: Policy = Policy()

#: Default memory and sequence-size ceilings.
DEFAULT_LIMITS: Limits = Limits()

__all__ = [
    "DEFAULT_LIMITS",
    "DEFAULT_OSC7_HOSTS",
    "DEFAULT_POLICY",
    "DEFAULT_PROFILE",
    "AmbiguousWidth",
    "Charset",
    "ClipboardReadPolicy",
    "ColorScheme",
    "DeccolmBehavior",
    "Identity",
    "InputBehavior",
    "Limits",
    "Policy",
    "Profile",
    "QueryBehavior",
    "RisAltScreenBehavior",
    "ScreenBehavior",
    "SixelErasePolicy",
    "UnicodeBehavior",
]
