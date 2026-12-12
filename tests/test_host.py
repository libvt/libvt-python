"""Host replies to guest color, graphics-size and mode queries."""

from __future__ import annotations

import libvt as vt
from libvt import profiles
from libvt.contrib import tmux


def _answer(term: vt.Terminal, wire: bytes) -> bytes:
    """Feed one guest request and return the host bytes it produced."""
    term.feed(wire)
    return term.take_replies()


def test_osc_color_and_xtsm_replies_follow_limits() -> None:
    """Color, graphics-size and mode queries stop at bad input and honor the limits."""
    # OSC 4 applies pairs up to the first malformed one and ignores bad indexes.
    capped = vt.Terminal(
        rows=2, cols=8, config=vt.Config(limits=vt.Limits(max_reply_bytes=64))
    )
    capped.feed(
        b"\x1b]4;1;#112233;bad;#445566;2;#778899\x07"
        b"\x1b]4;2;#223344;3;notacolor;4;#778899\x07"
        b"\x1b]4;+1;#999999;256;#999999\x07"
    )
    reply = _answer(capped, b"\x1b]4;1;?;2;?;3;?;4;?\x07")
    assert len(reply) <= 64
    assert reply.startswith(
        b"\x1b]4;1;rgb:1111/2222/3333\x07\x1b]4;2;rgb:2222/3333/4444\x07"
    )
    assert _answer(capped, b"\x1b]4;3;?;4;?\x07") == (
        b"\x1b]4;3;rgb:cdcd/cdcd/0000\x07\x1b]4;4;rgb:0000/0000/eeee\x07"
    )
    assert _answer(capped, b"\x1b]104;;\x07\x1b]4;1;?\x07") == (
        b"\x1b]4;1;rgb:cdcd/0000/0000\x07"
    )

    # A flood of queries stays within the reply limit and still applies the set.
    flood = b"\x1b]4;" + b"1;?;" * 2_000 + b"5;#abcdef\x07"
    assert len(_answer(capped, flood)) <= 64
    assert _answer(capped, b"\x1b]4;5;?\x07") == b"\x1b]4;5;rgb:abab/cdcd/efef\x07"
    assert _answer(capped, b"\x1b]104\x07\x1b]4;5;?\x07") == (
        b"\x1b]4;5;rgb:cdcd/0000/cdcd\x07"
    )

    # OSC 10 chains foreground, background and cursor, and stops at a bad value.
    themed = vt.Terminal(
        rows=2, cols=8, config=vt.Config(theme=vt.Theme(cursor=(1, 2, 3)))
    )
    assert _answer(themed, b"\x1b]10;#112233;bad;#778899\x07\x1b]10;?;?;?;?\x07") == (
        b"\x1b]10;rgb:1111/2222/3333\x07"
        b"\x1b]11;rgb:1e1e/1e1e/1e1e\x07"
        b"\x1b]12;rgb:0101/0202/0303\x07"
    )
    assert _answer(
        themed, b"\x1b]110;extra\x07\x1b]10;?\x07\x1b]110\x07\x1b]10;?\x07"
    ) == (b"\x1b]10;rgb:1111/2222/3333\x07\x1b]10;rgb:e5e5/e5e5/e5e5\x07")
    assert _answer(
        themed, b"\x1b]10;#112233;#445566;#778899\x07\x1bc\x1b]12;?\x07"
    ) == (b"\x1b]12;rgb:0101/0202/0303\x07")

    # Mode numbers from 32768 up never alias a private mode.
    assert (
        _answer(themed, b"\x1b[32769$p\x1b[33775$p\x1b[?32769$p\x1b[33817h\x1b[?1007l")
        == b"\x1b[32769;0$y\x1b[33775;0$y\x1b[?32769;0$y"
    )
    assert themed.frame.buffer_kind == "primary"

    # XTSMGRAPHICS clamps requests to the registers and the image size limit.
    sized = vt.Terminal(
        rows=10, cols=20, config=vt.Config(limits=vt.Limits(max_image_dimension=500))
    )
    assert _answer(
        sized,
        b"\x1b[?1;3;2048S\x1b[?1;1S\x1b[?1;4;0S\x1b[?1;2;0S"
        b"\x1b[?2;3;900;700S\x1b[?2;4;0S\x1b[?2;2;0S"
        b"\x1b[?99;1;0S\x1b[?1;9;0S",
    ) == (
        b"\x1b[?1;0;1024S\x1b[?1;0;1024S\x1b[?1;0;1024S\x1b[?1;0;256S"
        b"\x1b[?2;0;500;500S\x1b[?2;0;500;500S\x1b[?2;0;160;160S"
        b"\x1b[?99;1S\x1b[?1;2S"
    )

    # The profile and policy decide whether the host answers at all.
    gates = (
        (vt.Config(profile=profiles.GHOSTTY), b"\x1b[?1;1;0S\x1b[?2;1;0S", b""),
        (vt.Config(profile=tmux.profile("3.8")), b"\x1b[?1;1;0S", b""),
        (
            vt.Config(profile=tmux.profile("3.8", sixel=True)),
            b"\x1b[?1;1;0S\x1b[?1;4;0S\x1b[?1;3;512S\x1b[?2;1;0S",
            b"\x1b[?1;0;1024S\x1b[?1;0;1024S\x1b[?1;3S\x1b[?2;3S",
        ),
        (
            vt.Config(policy=vt.Policy(track_graphics=False)),
            b"\x1b[?1;3;512S\x1b[?1;1;0S\x1b[?2;1;0S",
            b"\x1b[?1;3S\x1b[?1;3S\x1b[?2;3S",
        ),
    )
    for config, wire, expected in gates:
        assert _answer(vt.Terminal(rows=4, cols=10, config=config), wire) == expected
