"""Physical composition and incremental VT reproduce the published cells."""

from __future__ import annotations

import dataclasses

import pytest

from libvt import Config, Terminal
from libvt.frame import Cell, Frame, FrameSource, Position, Rect, Row
from libvt.style import AnsiColor, Style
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


@pytest.mark.parametrize("reset", [False, True])
def test_first_palette_use_after_a_full_paint(reset: bool) -> None:
    """An index first referenced in a patch has the same RGB as a full paint."""
    source, receiver, full = (Terminal(rows=2, cols=12) for _ in range(3))
    source.feed(b"\x1b]4;1;#112233;200;#abcdef\x07Ready")
    before = source.frame
    receiver.feed(diff_vt(None, before))
    assert receiver.frame.appearance == before.appearance
    if reset:
        source.feed(b"\x1b]104;1;200\x07")
        receiver.feed(diff_vt(before, source.frame))
        before = source.frame
        assert receiver.frame.appearance == before.appearance
    source.feed(b"\x1b[31;48;5;200m!")
    current = source.frame
    patch = diff_vt(before, current)
    assert b"\x1b[2J" not in patch
    receiver.feed(patch)
    full.feed(current.to_vt())
    expected = current.appearance.colors(current[0, 5])
    assert expected == full.frame.appearance.colors(full.frame[0, 5])
    assert receiver.frame.grid == current.grid
    assert receiver.frame.appearance.colors(receiver.frame[0, 5]) == expected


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


def test_patch_retains_wide_glyph_wrapped_from_rebuilt_row() -> None:
    """A wrapped wide glyph survives an edit elsewhere in its source row."""
    source = Terminal(rows=2, cols=6)
    source.feed_text("\x1b[1;6H\x1b[30;2m界\x1b[m\x1b[1;2H\x1b[35;1m界\x1b[m")
    surface = Surface(2, 6)
    surface.blit(source.frame)
    before = surface.to_frame()
    replica = Terminal(rows=2, cols=6)
    replica.feed(diff_vt(None, before))
    assert replica.frame.grid == before.grid

    source.feed_text("\x1b[1;2H\x1b[36;2me\u0301\x1b[m")
    surface.blit(source.frame)
    after = surface.to_frame()
    assert after[0, 5].role == "spacer" and after[1, 0].text == "界"
    replica.feed(diff_vt(before, after))
    assert replica.frame.grid == after.grid
    assert replica.frame.cursor == after.cursor


@pytest.mark.parametrize("cols", [3, 7])
@pytest.mark.parametrize("scratch_row", [0, 1, 3])
def test_vt_replays_rows_of_decorated_blanks_using_a_neighbor(
    cols: int, scratch_row: int
) -> None:
    """Borrow an unpainted row while preserving every cell in the final frame."""
    source = Terminal(rows=1, cols=2)
    canvas = Surface(4, cols)
    before = canvas.to_frame()
    for y in range(4):
        if y == scratch_row:
            text = Terminal(rows=1, cols=cols)
            text.feed_text("\x1b[34m界X\x1b[H\x1b[4 q")
            canvas.blit(text.frame, at=Position(y, 0))
            continue
        for x in range(cols):
            link = f"{y}-{x}"
            source.feed_text(
                f'\x1b[H\x1b[1;{31 + x % 6};{41 + y}m\x1b[1"q'
                f"\x1b]8;id={link};https://example.org/{link}\x1b\\界"
                '\x1b[H\x1b[m\x1b[0"q\x1b]8;;\x1b\\.'
            )
            canvas.blit(source.frame, at=Position(y, x), src_rect=Rect(0, 1, 1, 1))
    target = canvas.to_frame()
    rich_row = 3 if scratch_row == 0 else 0
    for col, cell in enumerate(target[rich_row]):
        assert not cell.written and cell.protected and cell.style.bold
        assert cell.hyperlink and cell.hyperlink.id == f"{rich_row}-{col}"

    for old in (None, before):
        replica = Terminal(rows=4, cols=cols)
        if old is not None:
            replica.feed(diff_vt(None, old))
        prior = replica.frame
        wire = diff_vt(old, target)
        for byte in wire:
            replica.feed(bytes((byte,)))
            if replica.sync_hold is not None:
                assert replica.frame is prior
        assert replica.frame.grid == target.grid
        assert replica.frame.cursor == target.cursor

    export = Terminal(rows=4, cols=cols)
    export.feed(target.to_vt())
    assert export.frame.grid == target.grid
    assert export.frame.cursor == target.cursor


@pytest.mark.parametrize("incoming", [False, True])
def test_vt_preserves_a_soft_wrap_at_decorated_blanks(incoming: bool) -> None:
    """A protected blank can sit on either side of a soft wrap."""
    rich = 2 if incoming else 1
    text = Terminal(rows=rich + 1, cols=3)
    text.feed(b"ABCQ" if incoming else b"\x1b[1;3HX\x1b7\x1b[2J")
    for row, col, edit in ((rich, 1, "P"), (rich + 1, 2, "X"), (rich + 1, 1, "X")):
        at = f"\x1b[{row};{col}H"
        text.feed_text(f'{at}\x1b[1"q界{at}\x1b[0"q {at}\x1b[{edit}')
    text.feed_text(f"\x1b[{rich};{rich + 1}r\x1b[?69h\x1b[2;3s\x1b[S\x1b[?69l\x1b[r")
    text.feed_text(f"\x1b[{rich + 1};1H\x1b[3X")
    if not incoming:
        text.feed(b"\x1b8Q")
    after = text.frame
    assert after[0].wrapped and after.lines == (
        ("ABC", "", "") if incoming else ("", "Q")
    )
    assert all(cell.protected and not cell.written for cell in after[rich - 1])
    for wire in (after.to_vt(), diff_vt(None, after)):
        replica = Terminal(rows=rich + 1, cols=3)
        replica.feed(wire)
        assert replica.frame.grid == after.grid
        assert replica.frame.cursor == after.cursor


@pytest.mark.parametrize(
    ("wire", "row", "col", "protected"),
    [
        ('XX\x1b7\r\x1b[1"q界\rX\x1b8Q', 0, 1, True),
        ('XX\x1b7\r\x1b[1"q界\rX\x1b8QR', 0, 1, True),
        ('ABQ\r\x1b[1"q界\rX\r\x1b[P', 1, 0, True),
        ("AB\x1b7\x1b[X\x1b8Q", 0, 1, False),
        ("AB\x1b7\x1b[44m\x1b[X\x1b8Q", 0, 1, False),
    ],
)
def test_vt_keeps_a_decorated_blank_at_a_wrap_boundary(
    wire: str, row: int, col: int, protected: bool
) -> None:
    """A wrap boundary may have a retained half even on a partly written row."""
    source = Terminal(rows=2, cols=2)
    source.feed_text(wire)
    frame = source.frame
    assert frame[0].wrapped
    cell = frame[row, col]
    assert cell.protected is protected and not cell.written
    for encoded in (frame.to_vt(), diff_vt(None, frame)):
        receiver = Terminal(rows=2, cols=2)
        for byte in encoded:
            receiver.feed(bytes((byte,)))
        assert receiver.frame.grid == frame.grid
        assert receiver.frame.cursor == frame.cursor


@pytest.mark.parametrize(
    ("spare", "cols", "rich_rows", "wrap_into_spare", "wrap_from_spare"),
    [
        (0, 3, 1, False, False),
        (1, 5, 2, False, False),
        (0, 3, 2, False, True),
        (1, 3, 1, True, False),
        (1, 3, 1, True, True),
    ],
)
def test_vt_replays_a_wrapped_chain_on_the_last_row(
    spare: int, cols: int, rich_rows: int, wrap_into_spare: bool, wrap_from_spare: bool
) -> None:
    """Keep the incoming wraps when the final decorated row moves into place."""
    rows = spare + rich_rows + 2
    source = Terminal(rows=rows, cols=cols)
    normal = '\x1b[m\x1b[0"q\x1b]8;;\x1b\\'

    def at(y: int, x: int) -> str:
        return f"\x1b[{y + 1};{x + 1}H"

    if spare:
        source.feed_text("up")
    source.feed_text(at(spare, 0) + "A" * (cols - 1) + "BQ")
    for y in range(spare + 1, rows - 1):
        wrap = y < rows - 2
        if wrap:
            source.feed_text(at(y, cols - 1) + " \x1b7")
        source.feed_text(f"{at(y, 0)}\x1b[{cols}X")
        for x in (0, *range(cols - 1, 0, -1)):
            pos = at(y, 0) if x == 0 else at(y + 1, x - 1)
            link = f"{y}-{x}"
            erase = "P" if x == 0 else "X"
            source.feed_text(
                f'{pos}\x1b[1;{31 + x % 7};{41 + y % 7}m\x1b[1"q'
                f"\x1b]8;id={link};https://example.org/{link}\x1b\\界"
                f"{pos}{normal} {pos}\x1b[{erase}"
            )
        source.feed_text(
            f"\x1b[{y + 1};{y + 2}r\x1b[?69h\x1b[2;{cols}s"
            f"\x1b[S\x1b[?69l\x1b[r{at(y + 1, 0)}\x1b[{cols}X"
        )
        if wrap:
            source.feed_text("\x1b8Q")
    source.feed_text(f"\x1b[{spare + 1};{rows}r\x1b[T\x1b[r")
    prefix = ("up",) * spare
    spare_text = "界"
    if wrap_into_spare:
        prefix = ("R" * cols,)
        source.feed_text(at(spare - 1, 0) + prefix[0] + "Q")
        start = at(spare, 0)
        source.feed_text(
            f'{start}\x1b[35m\x1b[1"q\x1b]8;id=s;https://example.org/s\x1b\\界'
            f"{start}{normal} {start}\x1b[P{at(spare, 1)}Z"
        )
        spare_text = " Z"
    else:
        source.feed_text(at(spare, 0) + "\x1b[32m界")
    if wrap_from_spare:
        tail = "X" * (cols - 2)
        source.feed_text(tail + "\x1b[mA")
        source.feed_text(at(spare + 1, cols - 1) + "B")
        spare_text += tail
    else:
        source.feed_text(at(rows - 1, 1))
    source.feed_text("\x1b[4 q")
    target = source.frame
    assert target.lines[: spare + 2] == (*prefix, spare_text, "A" * (cols - 1) + "B")
    assert [row.wrapped for row in target] == (
        [wrap_into_spare] * spare + [wrap_from_spare] + [True] * rich_rows + [False]
    )
    assert target.cursor and target.cursor.pending_wrap is wrap_from_spare
    if wrap_into_spare:
        first = target[spare, 0]
        assert first.hyperlink and first.protected and not first.written
    for y in range(spare + 2, rows):
        for x, cell in enumerate(target[y]):
            assert not cell.written and cell.protected and cell.style.bold
            assert cell.hyperlink and cell.hyperlink.id == f"{y - 1}-{x}"

    for seed in ("", "\x1b[34mold"):
        replica = Terminal(rows=rows, cols=cols)
        replica.feed_text(seed)
        before = replica.frame
        patch = diff_vt(before if seed else None, target)
        for value in patch:
            replica.feed(bytes((value,)))
            if replica.sync_hold is not None:
                assert replica.frame is before
        assert replica.frame.grid == target.grid
        assert replica.frame.cursor == target.cursor

    replica = Terminal(rows=rows, cols=cols)
    replica.feed(target.to_vt())
    assert replica.frame.grid == target.grid
    assert replica.frame.cursor == target.cursor


@pytest.mark.parametrize(
    ("cols", "row", "col", "wire", "decorated"),
    [
        (2, 1, 1, "AB\x1b7\x1b[X\x1b8QR\x1b7\x1b[X\x1b8", False),
        (2, 1, 1, "AB\x1b7\x1b[X\x1b8QR\x1b7\x1b[44m\x1b[X\x1b8", False),
        (2, 0, 1, "AB\x1b7\x1b[X\x1b8Q\x1b8", False),
        (2, 0, 1, "AB\x1b7\x1b[X\x1b8Q\r界S\x1b[2;1HQ\x1b8", False),
        (
            3,
            1,
            2,
            "AA\x1b[44m界\x1b[m\x1b[2;3HX\x1b7\x1b[X\x1b8Q\x1b8",
            False,
        ),
        (
            3,
            1,
            2,
            ("\x1b[2;3HX\x1b7\x1b[HAA\x1b[41m界\x1b[2H\x1b[@\x1b[44m界\x1b8Q\x1b8"),
            False,
        ),
        (
            4,
            1,
            2,
            "ABCD\x1b7\x1b[X\x1b8Q\x1b[?69h\x1b[1;3s\x1b[2;3HR\x1b7\x1b[44m\x1b[X\x1b8",
            False,
        ),
        (
            2,
            1,
            1,
            (
                'AB\x1b7\x1b[X\x1b8Q\r\x1b[1;35;46m\x1b[1"q\x1b]8;id=p;https://example.org/p\x1b\\'
                '界\x1b7\r\x1b[m\x1b[0"q\x1b]8;;\x1b\\Q\x1b8'
            ),
            True,
        ),
        (
            4,
            1,
            2,
            (
                "ABCD\x1b7\x1b[X\x1b8Q\x1b[?69h\x1b[1;3s\x1b[2;2H"
                '\x1b[1;35;46m\x1b[1"q\x1b]8;id=p;https://example.org/p\x1b\\界\x1b7'
                '\x1b[2;2H\x1b[m\x1b[0"q\x1b]8;;\x1b\\Q\x1b8'
            ),
            True,
        ),
        (4, 0, 0, "ABCD\x1b7Q\x1b8\x1b[Z", False),
        (4, 0, 0, "ABCD\x1b7\x1b[X\x1b8Q\x1b8\x1b[Z", False),
    ],
    ids=[
        "next-row",
        "background",
        "wrapped-row",
        "earlier-wrap",
        "after-wide-wrap-spacer",
        "after-independently-colored-spacer",
        "interior-margin",
        "linked-blank",
        "linked-interior-margin",
        "tabbed-left-from-written",
        "tabbed-left-from-erased",
    ],
)
def test_repaint_restores_pending_cursor_after_reusing_the_save_slot(
    cols: int, row: int, col: int, wire: str, decorated: bool
) -> None:
    """Paint the exact cells and physical wraps before restoring the pending cursor."""
    rows = 3
    source = Terminal(rows=rows, cols=cols)
    source.feed_text(wire)
    target = source.frame
    assert target.cursor and target.cursor.pending_wrap
    assert target.cursor.position == Position(row, col)
    assert target[0].wrapped
    if col:
        assert not target[row, col].written
    assert target[row, col].protected is decorated
    assert (target[row, col].hyperlink is not None) is decorated

    replica = Terminal(rows=rows, cols=cols)
    replica.feed(target.to_vt())
    assert replica.frame.grid == target.grid
    assert replica.frame.cursor == target.cursor
    for seed in (b"", b"\x1b[1;2HXY"):
        replica = Terminal(rows=rows, cols=cols)
        replica.feed(seed)
        before = replica.frame
        update = diff_vt(before if seed else None, target)
        for byte in update:
            replica.feed(bytes((byte,)))
            if replica.sync_hold is not None:
                assert replica.frame is before
        assert replica.frame.grid == target.grid
        assert replica.frame.cursor == target.cursor


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize(
    "presentation", [b"\x1b[?25l", b"\x1b[4 q", b"\x1b[4 q\x1b[?25l"]
)
def test_cursor_presentation_preserves_a_decorated_cell_in_one_column(
    sync: bool, presentation: bytes
) -> None:
    """Change presentation without moving a cursor that is already pending."""
    seed = (
        '\x1b[35;46m\x1b[1"q\x1b]8;id=p;https://example.org/p\x1b\\界'
        '\x1b[2Z\x1b7\r\x1b[0"q\x1b[0m\x1b]8;;\x1b\\X\r\x1b[P\x1b8'
    ).encode()
    source = Terminal(rows=1, cols=2)
    receiver = Terminal(rows=1, cols=2)
    for term in (source, receiver):
        term.feed(seed)
        term.resize(rows=1, cols=1, reflow=False)
    previous = source.frame
    assert previous.cursor and previous.cursor.pending_wrap
    cell = previous[0, 0]
    assert not cell.written and cell.protected and cell.hyperlink

    source.feed(presentation)
    following = source.frame
    assert following.grid == previous.grid and following.cursor != previous.cursor
    wire = diff_vt(previous, following, sync=sync)
    if sync:
        assert wire == b"\x1b[?2026h" + presentation + b"\x1b[?2026l"
    else:
        assert wire == presentation
    for byte in wire:
        receiver.feed(bytes((byte,)))
    assert receiver.frame[0, 0] == cell
    assert receiver.frame.appearance == following.appearance
    assert receiver.frame.cursor == following.cursor


@pytest.mark.parametrize(
    ("cols", "line", "next_row"),
    [
        (1, "A", "B"),
        (2, "界", "界"),
        (3, "A\x1b[35;46m\x1b]8;id=wrap;https://example.org/wrap\x1b\\界", "B"),
    ],
)
@pytest.mark.parametrize("bytewise", [False, True])
def test_repaint_preserves_wrap_into_an_erased_row(
    cols: int, line: str, next_row: str, bytewise: bool
) -> None:
    """Repaint the wrap boundary even when its destination has no cells to paint."""
    source = Terminal(rows=3, cols=cols)
    initial = (line + next_row).encode()
    source.feed(initial)
    before = source.frame
    source.feed_text(f"\x1b[0m\r\x1b[{cols}X")
    target = source.frame
    assert [row.wrapped for row in target.grid] == [True, False, False]
    assert target[1].used == 0

    for baseline, wire in (
        (b"", target.to_vt()),
        (b"", diff_vt(None, target)),
        (initial, diff_vt(before, target)),
    ):
        replica = Terminal(rows=3, cols=cols)
        replica.feed(baseline)
        if bytewise:
            for byte in wire:
                replica.feed(bytes((byte,)))
        else:
            replica.feed(wire)
        assert replica.frame.grid == target.grid
        assert replica.frame.cursor == target.cursor
        assert replica.frame.appearance == target.appearance


def test_two_backgrounds_on_a_wide_wrap_keep_their_original_cells() -> None:
    """An insertion can retain the spacer's background while replacing its glyph."""
    source = Terminal(rows=3, cols=3)
    source.feed_text("AA\x1b[41m界\x1b[2H\x1b[@\x1b[44m界\x1b[3H")
    target = source.frame
    assert target[0, 2].role == "spacer"
    assert target[1, 0].width == 2
    assert target[0, 2].style.bg != target[1, 0].style.bg
    replica = Terminal(rows=3, cols=3)
    replica.feed(diff_vt(None, target))
    assert replica.frame.grid == target.grid
    assert replica.frame.cursor == target.cursor


@pytest.mark.parametrize("cols", [2, 3, 5])
@pytest.mark.parametrize("inserted", ["", "L"])
def test_inserting_at_the_next_row_keeps_the_previous_wide_spacer(
    cols: int, inserted: str
) -> None:
    """Insertion can shift the wide glyph away without erasing its old spacer."""
    source = Terminal(rows=2, cols=cols)
    source.feed_text("A" * (cols - 1) + "\x1b[41m界\r\x1b[@" + inserted)
    target = source.frame
    assert target[0].wrapped and target[0][-1].role == "spacer"
    assert target[1, 0].width == 1
    assert target[1, 0].written is bool(inserted)
    if cols > 2:
        assert target[1, 1].width == 2

    replica = Terminal(rows=2, cols=cols)
    replica.feed(target.to_vt())
    assert replica.frame.grid == target.grid
    assert replica.frame.cursor == target.cursor

    replica = Terminal(rows=2, cols=cols)
    replica.feed(b"old")
    before = replica.frame
    for byte in diff_vt(before, target):
        replica.feed(bytes((byte,)))
        if replica.sync_hold is not None:
            assert replica.frame is before
    assert replica.frame.grid == target.grid
    assert replica.frame.cursor == target.cursor


def test_wrapped_glyph_at_a_pane_edge_leaves_the_next_pane_in_place() -> None:
    """A spacer copied into a composed row reads and replays as a blank."""
    left = Terminal(rows=2, cols=4)
    left.feed_text("abc\x1b[44m界")
    spacer = left.frame[0, 3]
    assert spacer.role == "spacer" and spacer.style.bg == AnsiColor.BLUE
    right = Terminal(rows=2, cols=4)
    right.feed(b"XYZW")
    bar = Terminal(rows=2, cols=1)
    bar.feed_text("│\r\n│")
    surface = Surface(2, 9)
    surface.blit(left.frame, Position(0, 0))
    surface.blit(dataclasses.replace(bar.frame, cursor=None), Position(0, 4))
    surface.blit(right.frame, Position(0, 5))
    first = surface.to_frame()
    assert first[0, 3] == Cell(style=Style(bg=AnsiColor.BLUE))
    assert "".join(c.text for c in first[0]) == "abc │XYZW"
    assert first[1, 0].width == 2
    receiver = Terminal(rows=2, cols=9, config=Config(scrollback=0))
    receiver.feed(diff_vt(None, first))
    assert receiver.frame.grid == first.grid
    right.feed(b"\x1b[1;1Hxy")
    surface.blit(right.frame, Position(0, 5))
    second = surface.to_frame()
    receiver.feed(diff_vt(first, second))
    assert receiver.frame.grid == second.grid


def test_a_full_width_wrap_replays_until_the_surface_cuts_off_its_next_row() -> None:
    """A spacer head stays while a row below can continue it, else it is a blank."""
    pane = Terminal(rows=3, cols=5)
    pane.feed_text("abcd界XY")
    assert pane.frame[0].wrapped and pane.frame[0, 4].role == "spacer"
    tall, short = Surface(3, 5), Surface(1, 5)
    tall.blit(pane.frame)
    short.blit(pane.frame)
    kept, cut = tall.to_frame(), short.to_frame()
    assert kept[0].wrapped and kept[0, 4].role == "spacer"
    assert not cut[0].wrapped and cut[0, 4] == Cell()
    for frame in (kept, cut):
        receiver = Terminal(rows=frame.rows, cols=5, config=Config(scrollback=0))
        receiver.feed(diff_vt(None, frame))
        assert receiver.frame.grid == frame.grid


def _hand_built(*cells: Cell) -> Frame:
    """Build a one-row frame of cells that a terminal never produces together."""
    base = Terminal(rows=1, cols=len(cells)).frame
    return dataclasses.replace(base, grid=(Row(cells),), cursor=None)


def _text(text: str) -> tuple[Cell, ...]:
    return tuple(Cell(c, 1, "normal", Style(), written=True) for c in text)


_SPACER = Cell("", 0, "spacer", Style(bg=AnsiColor.RED), written=True)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # full repaint of a row with a spacer in the middle
        (None, (*_text("ab"), _SPACER, *_text("cd"))),
        # one changed interval that covers the spacer and the glyph after it
        (_text("abxcd"), (*_text("ab"), _SPACER, *_text("Xd"))),
        # a row with less text than before is rebuilt from the left edge
        (_text("abcdefg"), (*_text("ab"), _SPACER, *_text("X"), *_text("  "), Cell())),
        # the last column of a row that no wrap continues
        (None, (*_text("abc"), _SPACER)),
        (_text("abcde"), (*_text("abcd"), _SPACER)),
    ],
    ids=["full", "interval", "rebuild", "full-last-column", "interval-last-column"],
)
def test_vt_paints_a_spacer_that_is_not_a_wrap_head_as_a_blank(
    before: tuple[Cell, ...] | None, after: tuple[Cell, ...]
) -> None:
    """A width-zero cell occupies one column, so no later cell moves."""
    target = _hand_built(*after)
    receiver = Terminal(rows=1, cols=len(after), config=Config(scrollback=0))
    prior = None
    if before is not None:
        prior = _hand_built(*before)
        receiver.feed(diff_vt(None, prior))
        assert receiver.frame.grid == prior.grid
    receiver.feed(diff_vt(prior, target))
    shown = tuple(
        Cell(style=Style(bg=c.style.bg)) if c.role == "spacer" else c for c in after
    )
    assert receiver.frame.grid[0].cells == shown


_ODD_PANE = "\x1b[?69h\x1b[1;4s\x1b[1;5H世\x1b[1;6H字\x1b[1;1Hgcc❤️"


def _odd_pane() -> Frame:
    """Return a terminal frame whose first row ends in a wide glyph and a spacer."""
    pane = Terminal(rows=2, cols=6)
    pane.feed_text(_ODD_PANE)
    row = pane.frame.grid[0]
    assert (row[4].width, row[5].role, row.wrapped) == (2, "spacer", False)
    return pane.frame


def _replayed(first: Frame | None, second: Frame) -> Frame:
    receiver = Terminal(rows=second.rows, cols=second.cols, config=Config(scrollback=0))
    if first is not None:
        receiver.feed(diff_vt(None, first))
    receiver.feed(diff_vt(first, second))
    return receiver.frame


def test_blit_keeps_a_wide_glyph_and_its_spacer_together() -> None:
    """A copy holds both halves of the glyph or neither, whatever it overwrites."""
    pane = _odd_pane()
    surface = Surface(2, 9)
    surface.blit(pane, Position(0, 2))
    kept = surface.to_frame()
    assert (kept[0, 6].width, kept[0, 7].role) == (2, "spacer")
    assert _replayed(None, kept).lines == kept.lines == ("  gcc 世", "  ❤️")
    whole = Surface(2, 6)
    whole.blit(pane)
    assert _replayed(None, whole.to_frame()).lines == pane.lines
    for cut, erased_at in ((Rect(0, 0, 2, 5), 6), (Rect(0, 5, 2, 1), 7)):
        part = Surface(2, 9)
        part.blit(pane, Position(0, 2), cut)
        row = part.to_frame()[0]
        assert not any(c.width == 2 or c.role == "spacer" for c in row)
        assert row[erased_at] == Cell()
    narrow = Terminal(rows=2, cols=1)
    narrow.feed(b"x")
    for col in (6, 7):
        surface = Surface(2, 9)
        surface.blit(pane, Position(0, 2))
        surface.blit(narrow.frame, Position(0, col))
        row = surface.to_frame()[0]
        assert not any(c.width == 2 or c.role == "spacer" for c in row)
        assert row[col].text == "x"


def test_blit_keeps_a_wrapped_wide_glyph_whole_on_the_bottom_row() -> None:
    """The bottom row loses its wrap but not the second half of its last glyph."""
    pane = Terminal(rows=2, cols=6)
    pane.feed_text("\x1b[?69h\x1b[1;4s\x1b[1;5H世\x1b[1;6H字")
    row = pane.frame.grid[0]
    assert row.wrapped and (row[4].width, row[5].role) == (2, "spacer")
    surface = Surface(1, 6)
    surface.blit(pane.frame)
    composite = surface.to_frame()
    assert not composite[0].wrapped
    assert (composite[0, 4].width, composite[0, 5].role) == (2, "spacer")
    assert _replayed(None, composite).lines == composite.lines == ("    世",)
    source: FrameSource = surface
    assert surface.frame == composite and source.frame == composite
