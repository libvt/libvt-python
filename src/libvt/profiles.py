"""Named, immutable emulation personalities for applications and attached clients."""

from __future__ import annotations

from .config import Identity, InputBehavior, Profile, QueryBehavior, ScreenBehavior

DEFAULT = Profile()
GHOSTTY = Profile(
    version="ghostty/1.4.0",
    identity=Identity(
        name="ghostty", term="xterm-ghostty", version_reply="ghostty 1.4.0"
    ),
    input=InputBehavior(reset_any_mouse_encoding=True),
    screen=ScreenBehavior(
        rep_uses_last_graphic=True,
        wide_overwrite="background",
        erase_severs_history_wrap=False,
    ),
    queries=QueryBehavior(terminfo_name="xterm-256color", sixel_registers=None),
)
KITTY = Profile(
    version="kitty/0.40.0",
    identity=Identity(
        name="kitty",
        term="xterm-kitty",
        da1=b"\x1b[?62;c",
        da2=b"\x1b[>1;4000;29c",
        version_reply="kitty(0.40.0)",
    ),
    input=InputBehavior(modify_other_keys=False),
    screen=ScreenBehavior(clear_primary_history_on_alt=True),
    queries=QueryBehavior(
        terminfo_name="xterm-256color", status_queries=False, sixel_registers=None
    ),
)
XTERM = Profile(
    version="xterm/388",
    identity=Identity(
        name="xterm",
        da1=b"\x1b[?64;1;2;4;6;9;15;16;17;18;21;22;28c",
        da2=b"\x1b[>41;388;0c",
        version_reply="XTerm(388)",
    ),
    input=InputBehavior(kitty_keyboard=False),
    screen=ScreenBehavior(reflow_on_resize=False, clear_primary_history_on_alt=True),
    queries=QueryBehavior(status_queries=False),
)
LINUX_CONSOLE = Profile(
    version="linux-console/1",
    identity=Identity(
        name="linux", term="linux", da1=b"\x1b[?6c", da2=b"", version_reply=""
    ),
    input=InputBehavior(kitty_keyboard=False, modify_other_keys=False),
    screen=ScreenBehavior(
        reflow_on_resize=False,
        default_g1="0",
        allow_encoding_switch=True,
        dec_soft_reset=False,
        left_right_margins=False,
        column_change="ignore",
    ),
    queries=QueryBehavior(
        status_queries=False, decrqss=False, xtgettcap=False, sixel_registers=None
    ),
)

__all__ = ["DEFAULT", "GHOSTTY", "KITTY", "LINUX_CONSOLE", "XTERM"]
