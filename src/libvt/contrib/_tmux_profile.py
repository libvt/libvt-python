"""Device replies for the terminal inside a tmux pane."""

from __future__ import annotations

import re

from ..config import (
    Identity,
    InputBehavior,
    Profile,
    QueryBehavior,
    ScreenBehavior,
    UnicodeBehavior,
)


def parse_version(version: str | tuple[int, int]) -> tuple[int, int]:
    """Read a native release, vendor development tag or numeric version pair."""
    if isinstance(version, tuple):
        if len(version) == 2 and all(type(v) is int and 0 <= v <= 999 for v in version):
            return version
    elif isinstance(version, str):
        parsed = version.strip().removeprefix("tmux ").strip()
        if parsed == "master":
            return 3, 9
        match = re.fullmatch(
            r"(?:next-)?([0-9]{1,3})\.([0-9]{1,3})(?:[a-z]|-[\w.-]+)?", parsed, re.ASCII
        )
        if match:
            return int(match[1]), int(match[2])
    else:
        msg = "tmux version must be a string or an integer pair"
        raise TypeError(msg)
    msg = "invalid tmux version"
    raise ValueError(msg)


def profile(
    version: str | tuple[int, int] = "3.8a",
    *,
    sixel: bool = False,
    clipboard: bool = False,
) -> Profile:
    """Select the inner-pane version, SIXEL build and clipboard advertisement."""
    v = parse_version(version)
    name = (
        version.strip().removeprefix("tmux ").strip()
        if isinstance(version, str)
        else f"{v[0]}.{v[1]}"
    )
    attrs = "1;2" + (";4" if sixel else "") + (";52" if clipboard else "")
    return Profile(
        version="tmux/" + name,
        identity=Identity(
            name="tmux",
            term="tmux-256color",
            da1=f"\x1b[?{attrs}c".encode(),
            da2=b"\x1b[>84;0;0c",
            version_reply=("tmux " + name) if v >= (3, 2) else "",
        ),
        screen=ScreenBehavior(
            pending_wrap_phantom_col=True,
            erase_to_history=True,
            top_margin_scrolls_to_history=True,
            rep_wraps=v >= (3, 9),
            sixel_erase_policy="cell_mask" if v >= (3, 9) else "whole_image",
            dec_soft_reset=False,
            left_right_margins=False,
            reset_active_buffer=True,
            clear_primary_history_on_alt=True,
            relative_horizontal_vertical=False,
            line_edits_home_column=False,
            preserve_alternate_cursor=True,
            column_change="clear",
            xtsave_enabled=False,
            separate_alt_save_cursor=True,
            allow_esc_k_title=True,
        ),
        input=InputBehavior(kitty_keyboard=False),
        unicode=UnicodeBehavior(vs15_narrows=False),
        queries=QueryBehavior(
            status_queries=v >= (3, 9),
            rex_capabilities="?",
            xtgettcap=False,
            decrqss=v >= (3, 6),
            sixel_registers=1024 if sixel else None,
            sixel_geometry=False,
            set_sixel_registers=False,
        ),
    )


PROFILE = profile()
