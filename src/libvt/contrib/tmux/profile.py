"""``tmux`` inner-pane compatibility profiles and capture policies."""

from __future__ import annotations

import re

from libvt.config import (
    DeccolmBehavior,
    Identity,
    InputBehavior,
    Policy,
    Profile,
    QueryBehavior,
    RisAltScreenBehavior,
    ScreenBehavior,
    UnicodeBehavior,
)

_TMUX_MASTER_RE = re.compile(r"^\s*(?:tmux\s+)?master\s*\Z", re.ASCII)
_TMUX_VERSION_RE = re.compile(
    r"^\s*(?:tmux\s+)?(?:next-)?([0-9]{1,3})\.([0-9]{1,3})"
    r"(?:[a-z]|-[A-Za-z0-9._-]+)?\s*\Z",
    re.ASCII,
)


def parse_tmux_version(version: tuple[int, int] | str) -> tuple[int, int]:
    """Parse *version* tuple or ``tmux -V`` string into ``(major, minor)``.

    Parameters
    ----------
    version : tuple[int, int] | str
        Two-int ``(major, minor)`` tuple or ``tmux -V`` string (such as
        ``"3.8a"``, ``"tmux 3.8-rc3"``, or ``"next-3.9"``).

    Returns
    -------
    tuple[int, int]
        Parsed ``(major, minor)`` version integers in ``0..999``.

    Raises
    ------
    TypeError
        If *version* is neither a ``tuple`` nor a ``str``.
    ValueError
        If *version* does not match a valid ``(major, minor)`` pair.

    References
    ----------
    - `tmux/tmux input.c — XTVERSION (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L1885-L1891>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.profile import parse_tmux_version
    >>> parse_tmux_version("tmux 3.8-rc3")
    (3, 8)
    >>> parse_tmux_version("next-3.9")
    (3, 9)
    """
    if isinstance(version, tuple):
        if len(version) != 2 or any(
            isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= 999)
            for v in version
        ):
            msg = (
                f"invalid tmux version {repr(version)[:64]}; expected "
                "(major, minor) ints in 0..999"
            )
            raise ValueError(msg)
        return version
    if not isinstance(version, str):
        msg = f"invalid tmux version type {type(version).__name__}"
        raise TypeError(msg)
    if _TMUX_MASTER_RE.match(version) is not None:
        return (3, 9)
    m = _TMUX_VERSION_RE.match(version)
    if m is None:
        msg = (
            f"invalid tmux version {version[:64]!r}; expected e.g. "
            "'3.8a', 'next-3.9', or (3, 8)"
        )
        raise ValueError(msg)
    return int(m.group(1)), int(m.group(2))


def tmux_profile(
    version: tuple[int, int] | str = "3.8a",
    *,
    sixel: bool = False,
    clipboard: bool = False,
) -> Profile:
    r"""Build a version-specific ``tmux`` inner-pane :class:`~libvt.config.Profile`.

    The profile carries the current cursor, including pending wrap, into
    the blank alternate screen on ``?47h``, ``?1047h``, and ``?1049h``.

    Parameters
    ----------
    version : tuple[int, int] | str
        Target ``tmux`` version string or ``(major, minor)`` tuple.
    sixel : bool
        Advertise ``;4`` in ``DA1`` (``tmux`` built with ``SIXEL`` support).
    clipboard : bool
        Advertise ``;52`` in ``DA1`` (explicit override matching ``tmux >= 3.9``
        with ``set-clipboard on``).

    Returns
    -------
    Profile
        Frozen capability profile matching ``tmux`` inner-pane emulation.

    References
    ----------
    - `tmux/tmux input.c — DA1 ;4 / ;52 (3daf263)
      <https://github.com/tmux/tmux/blob/3daf263/input.c#L1649-L1670>`__
    - `tmux/tmux input.c — DECRQSS (3.8)
      <https://github.com/tmux/tmux/blob/3.8/input.c#L2800-L2865>`__
    - `tmux/tmux screen-write.c — screen_write_reset (3.8)
      <https://github.com/tmux/tmux/blob/3.8/screen-write.c#L423-L437>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.profile import tmux_profile
    >>> prof = tmux_profile("3.9", sixel=True, clipboard=True)
    >>> prof.identity.da1
    b'\x1b[?1;2;4;52c'
    >>> (
    ...     tmux_profile("3.5").queries.decrqss_enabled,
    ...     tmux_profile("3.6").queries.decrqss_enabled,
    ... )
    (False, True)
    """
    major, minor = parse_tmux_version(version)
    banner = (
        version.strip().removeprefix("tmux").lstrip()
        if isinstance(version, str)
        else f"{major}.{minor}"
    )
    at_least_3_6 = (major, minor) >= (3, 6)
    at_least_3_9 = (major, minor) >= (3, 9)
    da1_attrs = ["1", "2"]
    if sixel:
        da1_attrs.append("4")
    if clipboard:
        da1_attrs.append("52")
    da1 = f"\x1b[?{';'.join(da1_attrs)}c".encode("ascii")
    return Profile(
        identity=Identity(
            name="tmux",
            da1=da1,
            da2=b"\x1b[>84;0;0c",
            xtversion=f"tmux {banner}" if (major, minor) >= (3, 2) else "",
            osc_7501_capabilities="?" if at_least_3_9 else "",
        ),
        queries=QueryBehavior(
            decrqss_enabled=at_least_3_6,
            xtgettcap_enabled=False,
            kitty_keyboard_query_enabled=False,
            xtsmgraphics_enabled=sixel,
            xtsmgraphics_geometry_enabled=False,
            xtsmgraphics_set_enabled=False,
            sixel_color_registers=1_024,
            max_sixel_color_registers=1_024,
        ),
        screen=ScreenBehavior(
            pending_wrap_phantom_col=True,
            ed3_clears_scrollback_on_alt=True,
            ed2_scrolls_primary_to_history=True,
            top_margin_scrolls_to_history=True,
            hpr_vpr_enabled=False,
            il_dl_resets_col=False,
            rep_wraps=at_least_3_9,
            decstr_enabled=False,
            declrmm_enabled=False,
            xtsave_enabled=False,
            separate_alt_save_cursor=True,
            alternate_entry_preserves_cursor=True,
            ris_alt_screen=RisAltScreenBehavior.KEEP_ACTIVE_SCREEN,
            allow_esc_k_title=True,
            sixel_erase_policy="cell_mask" if at_least_3_9 else "whole_image",
            deccolm=DeccolmBehavior.CLEAR_ONLY,
        ),
        input=InputBehavior(
            kitty_keyboard_enabled=False,
        ),
        unicode=UnicodeBehavior(
            vs15_narrows_wide_emoji=False,
        ),
    )


#: Default ``tmux 3.8a`` inner-pane compatibility profile.
TMUX_PROFILE: Profile = tmux_profile("3.8a")

#: Default policy for :func:`~libvt.contrib.tmux.capture.decode_tmux_capture`.
TMUX_CAPTURE_POLICY: Policy = Policy(allow_passthrough=False)

#: Passive observer policy suppressing auto-replies for ``tmux -CC`` pane taps.
TMUX_OBSERVER_POLICY: Policy = Policy(emit_replies=False, allow_passthrough=False)

__all__ = [
    "TMUX_CAPTURE_POLICY",
    "TMUX_OBSERVER_POLICY",
    "TMUX_PROFILE",
    "parse_tmux_version",
    "tmux_profile",
]
