"""Physical composition and incremental VT reproduce the published cells."""

from __future__ import annotations

import pytest

from libvt import Terminal
from libvt.frame import Cell, Position, Rect
from libvt.style import Style
from libvt.surface import Surface, diff_vt


def test_composite_clips_both_wide_edges_and_retains_intact_cells() -> None:
    """A clipped edge loses its link while adjacent intact written cells keep it."""
    pane = Terminal(rows=1, cols=10)
    pane.feed_text('\x1b[31;43;1m\x1b[1"q\x1b]8;id=n;https://example.org/x\x1b\\界 界')
    surface = Surface(2, 9)
    surface.blit(pane.frame, Position(0, 1), Rect(0, 1, 1, 3))
    first = surface.to_frame()
    blank = Cell(style=Style(bg=pane.frame[0, 0].style.bg))
    assert first[0, 1] == first[0, 3] == blank
    assert first[0, 2] == pane.frame[0, 2]
    assert first[0, 2].written and first[0, 2].protected and first[0, 2].hyperlink
    surface.blit(pane.frame, Position(1, -2))
    prior = surface.to_frame()
    assert prior[1, 1].width == 2 and prior[1, 2].role == "continuation"
    stamp = Terminal(rows=1, cols=1)
    stamp.feed(b"X")
    surface.blit(stamp.frame, Position(1, 2))
    final = surface.to_frame()
    assert final[1, 1] == blank and final[1, 2].text == "X"
    assert final.cursor and final.cursor.position == Position(1, 2)
    assert not final.cursor.pending_wrap
    receiver = Terminal(rows=2, cols=9)
    for old, new in ((None, first), (first, prior), (prior, final)):
        receiver.feed(diff_vt(old, new))
        assert (receiver.frame.grid, receiver.frame.cursor) == (new.grid, new.cursor)
    assert prior[1, 1].width == 2 and first[1, 2] == Cell()


def test_confirmed_display_patch_is_atomic_and_incremental() -> None:
    """The old frame remains visible until the closing synchronized update."""
    source = Terminal(rows=2, cols=40)
    receiver = Terminal(rows=2, cols=40)
    source.feed(b"left\r\nright")
    before = source.frame
    initial = diff_vt(None, before)
    receiver.feed(initial)
    source.feed(b"\x1b[1;10HX")
    target = source.frame
    change = diff_vt(before, target)
    assert 0 < len(change) < len(initial)
    assert b"\x1b[2J" not in change and change.endswith(b"\x1b[?2026l")
    receiver.feed(change[:-1])
    assert receiver.frame.grid == before.grid
    receiver.feed(change[-1:])
    assert (receiver.frame.grid, receiver.frame.cursor) == (target.grid, target.cursor)
    assert not diff_vt(receiver.frame, target)
    assert b"\x1b[?2026" not in diff_vt(before, target, sync=False)
    with pytest.raises(ValueError, match="resize"):
        diff_vt(target, Terminal(rows=3, cols=40).frame)


@pytest.mark.parametrize("shift", [False, True])
def test_replay_retains_unwritten_style_link_and_protection(shift: bool) -> None:
    """Replay both the original orphan and one moved to the left edge by DCH."""
    term = Terminal(rows=2, cols=12)
    term.feed_text('\x1b[1;32m\x1b[1"q\x1b]8;id=old;https://example.org/o\x1b\\界')
    previous = term.frame
    term.feed(b'\r\x1b[m\x1b[0"q\x1b]8;;\x1b\\x')
    if shift:
        term.feed(b"\r\x1b[P")
    following = term.frame
    half = following[0, int(not shift)]
    assert not half.written and half.protected and half.hyperlink and half.style.bold
    for before in (None, previous):
        recipient = Terminal(rows=2, cols=12)
        if before is not None:
            recipient.feed(before.to_vt())
        patch = diff_vt(before, following)
        recipient.feed(patch)
        assert recipient.frame.grid == following.grid
        assert recipient.frame.cursor == following.cursor
        if before is not None:
            assert b"\x1b[2J" not in patch


def test_shorter_line_erases_the_preceding_unwritten_gap() -> None:
    """Erasing the last written cell also removes any intermediate extent marker."""
    term = Terminal(rows=1, cols=8)
    term.feed(b"\x1b[1;6HX")
    before = term.frame
    term.feed(b"\x1b[2K")
    recipient = Terminal(rows=1, cols=8)
    recipient.feed(diff_vt(None, before))
    recipient.feed(diff_vt(before, term.frame))
    assert recipient.frame.grid == term.frame.grid
    assert not recipient.frame[0, 4].written
