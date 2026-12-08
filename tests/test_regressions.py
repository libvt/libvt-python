"""Independent reduced cases for observed margin and alternate-buffer differences."""

from __future__ import annotations

import pytest

import libvt as vt


def test_left_right_margin_wrap_is_local() -> None:
    """A partial-width margin wrap preserves the physical row boundary."""
    t = vt.Terminal(rows=3, cols=8)
    t.feed(b"\x1b[?69h\x1b[2;6s\x1b[1;2H123456")
    assert t.frame.lines[:2] == (" 12345", " 6")
    assert not t.frame[0].wrapped


def test_1047_exit_discards_its_alternate_contents() -> None:
    """Leaving 1047 clears its alternate viewport before the next 47 entry."""
    t = vt.Terminal(rows=2, cols=10)
    t.feed(b"main\x1b[?1047h\x1b[Hlengthy\x1b[?1047l\x1b[?47h\x1b[Halt")
    assert t.frame.lines == ("alt", "")


def test_ghostty_rep_retains_spacing_glyph_after_sgr() -> None:
    """A rendition change preserves the last spacing character for REP."""
    t = vt.Terminal(rows=2, cols=5, config=vt.Config(profile=vt.profiles.GHOSTTY))
    t.feed(b"ABCDE\x1b[Z!")
    assert t.frame.lines == ("ABCDE", "!")
    assert not t.frame[0].wrapped
    t.feed_text("\r\n漢\x1b[31m\x1b[b")
    assert t.frame.lines[-1] == "漢漢"


@pytest.mark.parametrize("col", [0, 1])
@pytest.mark.parametrize("old_sgr", [b"0", b"1;31;43"])
@pytest.mark.parametrize("new_sgr", [b"0", b"1;34;42"])
def test_wide_overwrite_uses_the_selected_profile_pen(
    col: int, old_sgr: bytes, new_sgr: bytes
) -> None:
    """Legacy and native Ghostty differ on the pen of the displaced half."""
    import dataclasses

    from libvt import profiles
    from libvt.style import AnsiColor, Style

    prior = (
        Style()
        if old_sgr == b"0"
        else Style(fg=AnsiColor.RED, bg=AnsiColor.YELLOW, bold=True)
    )
    current = (
        Style()
        if new_sgr == b"0"
        else Style(fg=AnsiColor.BLUE, bg=AnsiColor.GREEN, bold=True)
    )
    config = vt.Config()
    legacy_ghostty = dataclasses.replace(
        profiles.GHOSTTY,
        screen=dataclasses.replace(profiles.GHOSTTY.screen, wide_overwrite="preserve"),
    )
    wire = b"\x1b[" + old_sgr + b"m" + "甲".encode() + b"\x1b[" + new_sgr + b"m"
    wire += f"\x1b[1;{col + 1}HQ\x1b[6n".encode()
    for profile, orphan in (
        (profiles.DEFAULT, prior),
        (profiles.GHOSTTY, Style(bg=current.bg)),
        (legacy_ghostty, prior),
    ):
        term = vt.Terminal(
            rows=1, cols=5, config=dataclasses.replace(config, profile=profile)
        )
        for byte in wire:
            term.feed(bytes((byte,)))
        assert term.frame[0, col].text == "Q" and term.frame[0, col].style == current
        other = term.frame[0, 1 - col]
        assert (other.text, other.width, other.style) == (" ", 1, orphan)
        assert term.take_replies() == f"\x1b[1;{col + 2}R".encode()
