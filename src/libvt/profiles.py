r"""Host terminal emulator :class:`~libvt.config.Profile` presets.

Provides frozen capability presets modeled on ``Ghostty``, ``Kitty``,
``xterm``, and the Linux virtual console.

References
----------
- `ghostty-org/ghostty src/terminal/device_attributes.zig (v1.4.0)
  <https://github.com/ghostty-org/ghostty/blob/v1.4.0/src/terminal/device_attributes.zig#L37-L68>`__
- `Kitty Keyboard Protocol Specification
  <https://sw.kovidgoyal.net/kitty/keyboard-protocol/>`__
- `xterm Control Sequences
  <https://invisible-island.net/xterm/ctlseqs/ctlseqs.html>`__
- `Linux console_codes(4) Manual Page
  <https://man7.org/linux/man-pages/man4/console_codes.4.html>`__

Examples
--------
>>> from libvt.profiles import (
...     GHOSTTY_PROFILE,
...     KITTY_PROFILE,
...     LINUX_CONSOLE_PROFILE,
...     XTERM_PROFILE,
... )
>>> from libvt.terminal import Terminal
>>> term = Terminal(rows=2, cols=10, profile=XTERM_PROFILE)
>>> term.feed(b"\x1b[>q")
>>> term.drain_replies()
b'\x1bP>|XTerm(388)\x1b\\'
>>> (GHOSTTY_PROFILE.identity.name, KITTY_PROFILE.identity.name)
('ghostty', 'kitty')
>>> LINUX_CONSOLE_PROFILE.screen.default_g1_charset
'0'
"""

from __future__ import annotations

from libvt.config import (
    DeccolmBehavior,
    Identity,
    InputBehavior,
    Profile,
    QueryBehavior,
    ScreenBehavior,
)

#: ``Ghostty``-aligned modern VT500 host terminal profile.
GHOSTTY_PROFILE: Profile = Profile(
    identity=Identity(
        name="ghostty",
        da1=b"\x1b[?62;22c",
        da2=b"\x1b[>1;10;0c",
        xtversion="ghostty 1.4.0",
    ),
    queries=QueryBehavior(
        xtsmgraphics_enabled=False,
    ),
    screen=ScreenBehavior(
        cbt_preserves_pending_wrap=True,
        # libghostty-vt retains the scrollback row's wrap after ED/EL and DECALN.
        erase_severs_history_wrap=False,
        rep_uses_last_graphic=True,
    ),
    input=InputBehavior(
        reset_any_mouse_encoding=True,
    ),
)

#: ``Kitty`` host terminal profile (CSI u keyboard stack, XTGETTCAP, reflow).
KITTY_PROFILE: Profile = Profile(
    identity=Identity(
        name="kitty",
        da1=b"\x1b[?62;c",
        da2=b"\x1b[>1;4000;29c",
        xtversion="kitty(0.40.0)",
        osc_7501_capabilities="",
    ),
    queries=QueryBehavior(
        xtsmgraphics_enabled=False,
    ),
    screen=ScreenBehavior(
        ed3_clears_scrollback_on_alt=True,
    ),
    input=InputBehavior(
        modify_other_keys_enabled=False,
    ),
)

#: ``xterm`` compatibility profile (no resize reflow, alt-screen ``ED 3`` clear).
XTERM_PROFILE: Profile = Profile(
    identity=Identity(
        name="xterm",
        da1=b"\x1b[?64;1;2;4;6;9;15;16;17;18;21;22;28c",
        da2=b"\x1b[>41;388;0c",
        xtversion="XTerm(388)",
        osc_7501_capabilities="",
    ),
    queries=QueryBehavior(
        kitty_keyboard_query_enabled=False,
    ),
    screen=ScreenBehavior(
        reflow_on_resize=False,
        ed3_clears_scrollback_on_alt=True,
        cbt_preserves_pending_wrap=True,
    ),
    input=InputBehavior(
        kitty_keyboard_enabled=False,
    ),
)

#: Linux virtual-console compatibility profile (``G1`` DEC Special Graphics).
LINUX_CONSOLE_PROFILE: Profile = Profile(
    identity=Identity(
        name="linux",
        da1=b"\x1b[?6c",
        da2=b"",
        xtversion="",
        osc_7501_capabilities="",
    ),
    queries=QueryBehavior(
        decrqss_enabled=False,
        xtgettcap_enabled=False,
        kitty_keyboard_query_enabled=False,
        xtsmgraphics_enabled=False,
    ),
    screen=ScreenBehavior(
        reflow_on_resize=False,
        default_g1_charset="0",
        decstr_enabled=False,
        declrmm_enabled=False,
        deccolm=DeccolmBehavior.IGNORE,
        allow_encoding_switch=True,
    ),
    input=InputBehavior(
        kitty_keyboard_enabled=False,
        modify_other_keys_enabled=False,
    ),
)

__all__ = [
    "GHOSTTY_PROFILE",
    "KITTY_PROFILE",
    "LINUX_CONSOLE_PROFILE",
    "XTERM_PROFILE",
]
