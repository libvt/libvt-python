"""Saved frames: history paging, archived rows, runs, search and text export."""

from __future__ import annotations

import copy
import dataclasses
import itertools
import re
import sys
from xml.etree import ElementTree

import pytest

import libvt as vt
from libvt.frame import Cell, CellSpan, Row
from libvt.style import AnsiColor

_PROTECTED_LINKED_ROW = (
    b'\x1b[32m\x1b[1"qPP\x1b[0"qUU'
    b"\x1b]8;;https://a.test\x07LL\x1b]8;;\x07"
    b"\x1b[58:2::10:20:30mCC\x1b[59mDD"
)


def test_viewport_pages_saved_history_and_validates_its_offset() -> None:
    """A saved frame pages through its history without touching the live terminal."""
    term = vt.Terminal(rows=3, cols=6, config=vt.Config(scrollback=4))
    term.feed_text("\r\n".join(f"L{n}" for n in range(7)))
    frame = term.frame
    assert [row.text for row in frame.history] == ["L0", "L1", "L2", "L3"]
    assert frame.viewport(0).lines == ("L4", "L5", "L6")
    assert frame.viewport(0).display_lines == ("L4    ", "L5    ", "L6    ")
    pages = {
        1: ("L3", "L4", "L5"),
        2: ("L2", "L3", "L4"),
        4: ("L0", "L1", "L2"),
        99: ("L0", "L1", "L2"),
    }
    for offset, lines in pages.items():
        assert frame.viewport(offset).lines == lines
    assert frame.viewport(99).size == (3, 6)

    with pytest.raises(ValueError, match="offset"):
        frame.viewport(-1)
    with pytest.raises(TypeError, match="offset"):
        frame.viewport(True)

    # A page taken earlier stays the same after the terminal moves on.
    paged = frame.viewport(2)
    term.feed(b"\r\nNEW1\r\nNEW2\x1b[3J\x1b[?1049hALT_ONLY")
    assert paged.display_lines == ("L2    ", "L3    ", "L4    ")
    assert frame.viewport(4).lines == ("L0", "L1", "L2")

    # The alternate buffer has no history, so no offset reaches the primary rows.
    alt = vt.Terminal(rows=2, cols=8, config=vt.Config(scrollback=10))
    alt.feed(b"P0\r\nP1\r\nP2\r\nP3\x1b[?1049hALT0\r\nALT1")
    assert alt.frame.buffer_kind == "alternate"
    assert alt.frame.viewport(0).lines == ("ALT0", "ALT1")
    assert alt.frame.viewport(3).display_lines == ("ALT0    ", "ALT1    ")

    # A wide glyph clipped by a resize without reflow is shown as a blank.
    shrunk = vt.Terminal(rows=2, cols=6, config=vt.Config(scrollback=5))
    shrunk.feed_text("abcd日本\r\nv0\r\nv1")
    shrunk.resize(rows=2, cols=5, reflow=False)
    top = shrunk.frame.viewport(10)
    assert top.size == (2, 5)
    assert [len(row) for row in top] == [5, 5]
    assert top.display_lines == ("abcd ", "本   ")
    assert top[0, 4].text == " "


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize("reflow", [False, True], ids=["crop", "reflow"])
def test_resizing_keeps_the_second_column_of_a_wide_glyph_at_a_wrap(
    *, bytewise: bool, reflow: bool
) -> None:
    """Wrapping from the right half of a glyph keeps both glyphs intact."""
    term = vt.Terminal(rows=3, cols=4)
    data = "ab\x1b[42m界\x1b[1;4H\x1b[44m好!".encode()
    if bytewise:
        for byte in data:
            term.feed(bytes([byte]))
    else:
        term.feed(data)
    before = term.frame
    assert before.lines == ("ab界", "好!", "")
    assert before[0].wrapped and before[0, 3].role == "spacer"
    term.resize(rows=3, cols=8, reflow=reflow)
    frame = term.frame
    assert frame.lines == (("ab界好!", "", "") if reflow else before.lines)
    assert frame.cursor is not None
    assert frame.cursor.position == ((0, 7) if reflow else (1, 3))
    assert not frame.cursor.pending_wrap
    assert not frame[0].wrapped
    assert tuple(c.width for c in frame[0].cells[:4]) == (1, 1, 2, 0)
    assert frame[0, 3].role == "continuation"
    assert frame[0, 3].style.bg == frame[0, 2].style.bg == AnsiColor.GREEN
    row, col = (0, 4) if reflow else (1, 0)
    assert frame[row, col].text == "好"
    assert frame[row, col + 1].role == "continuation"
    assert frame[row, col + 1].style.bg == AnsiColor.BLUE
    assert before[0, 3].role == "spacer" and before[0].wrapped
    replay = vt.Terminal(rows=3, cols=8)
    replay.feed(frame.to_vt())
    assert replay.frame.lines == frame.lines
    assert replay.frame.cursor == frame.cursor
    assert replay.frame[0].cells[:4] == frame[0].cells[:4]


@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_one_column_vt_export_keeps_the_clipped_background(*, split: bool) -> None:
    """An unwritten half has no space left to recreate its other half."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed_text("\x1b[1;44m界\x1b[0m\r\nB")
    term.resize(rows=2, cols=1, reflow=False)
    frame = term.frame
    assert frame[0, 0].style.bold and frame[0, 0].style.bg is AnsiColor.BLUE
    replica = vt.Terminal(rows=2, cols=1)
    wire = frame.to_vt()
    for chunk in (wire[i : i + 1] for i in range(len(wire))) if split else (wire,):
        replica.feed(chunk)
    assert replica.frame.cursor == frame.cursor
    assert replica.frame.lines == frame.lines == ("", "B")
    blank = replica.frame[0, 0]
    assert not blank.written and blank.style.bg is AnsiColor.BLUE
    assert not blank.style.bold and frame[0, 0].style.bold


def test_one_column_reflow_shows_a_styled_space_until_a_wide_glyph_fits() -> None:
    """A saved wide glyph occupies one row and survives a round trip."""
    term = vt.Terminal(rows=3, cols=4)
    term.feed_text("\x1b[31mA界B")
    wide = term.frame
    term.resize(rows=3, cols=1)
    narrow = term.frame
    assert narrow.lines == ("A", " ", "B") and not narrow.history
    assert narrow[1, 0].style == wide[0, 1].style
    assert narrow[1, 0].width == 1
    clone = term.checkpoint().restore()
    clone.resize(rows=3, cols=4)
    assert clone.frame.grid == wide.grid
    term.feed(b"\x1b[2;1HX")
    term.resize(rows=3, cols=4)
    assert term.frame.text == "AXB"


def test_scrubbing_a_region_uses_its_original_column_widths() -> None:
    """A replacement with ambiguous width occupies two columns in this profile."""
    from libvt.config import UnicodeBehavior
    from libvt.testing import serialize_vt_snapshot, vt_screen

    profile = vt.Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = vt.Terminal(rows=1, cols=6, config=vt.Config(profile=profile))
    term.feed(b"AB")
    frame = term.frame
    rules = [("A", "·")]
    direct = serialize_vt_snapshot(frame[:], scrubbers=rules)
    cropped = vt_screen(frame, region=(0, 1, 0, 6), scrubbers=rules)
    assert direct.splitlines()[2] == "│·B   │"
    assert direct == serialize_vt_snapshot(cropped)


def test_logical_search_tracks_visible_columns_in_a_crop() -> None:
    """Cropping the left edge cuts a wrap and leaves a physical gap."""
    from libvt.frame import Span

    term = vt.Terminal(rows=3, cols=4)
    assert not term.frame.find("\n")
    term.feed_text("abc界X")
    crop = term.frame[:, 1:]
    assert crop.logical_text == "bc\n X"
    assert crop.find("c\n X")[0].spans == (Span(0, 1, 2), Span(1, 0, 2))
    assert not crop.find("c\nX") and not crop.find("X\n")
    assert term.frame.find("c界X")[0].spans == (Span(0, 2, 3), Span(1, 0, 3))
    assert not term.frame.find("c界X", across_wraps=False)
    with pytest.raises(TypeError, match="text must be str"):
        crop.find(b"X")  # ty: ignore[invalid-argument-type]


def test_bookmark_from_a_crop_locates_the_original_display_column() -> None:
    """A leading break anchors at the next glyph, a gap at its source column."""
    from libvt.frame import Position
    from libvt.observation import Visible

    term = vt.Terminal(rows=3, cols=6)
    term.feed_text("first\r\nZAB\r\nYCD\x1b[6GX")
    view = term.open_view()
    crop = view.frame[1:, 1:]
    after_break = view.bookmark(crop.find("\nC")[0])
    assert view.locate(after_break) == Visible(Position(2, 1))
    gap = view.bookmark(crop.find("  X")[0])
    assert view.locate(gap) == Visible(Position(2, 3))


def test_invalid_wait_leaves_the_next_publication_available() -> None:
    """An empty search must fail before taking a frame off the queue."""
    term = vt.Terminal(rows=1, cols=8)
    with term.observe() as seen:
        term.feed(b"RE\x1b[6GADY")
        with pytest.raises(ValueError, match="empty search"):
            seen.wait_for("", timeout=0)
        assert seen.wait_for("RE   ADY", timeout=0).text == "RE   ADY"


def test_mask_uses_two_columns_for_a_wide_glyph_inside_a_match() -> None:
    """The continuation occupies one of the glyph's two masked columns."""
    from libvt.testing import golden

    term = vt.Terminal(rows=1, cols=4)
    term.feed_text("界AB")
    masked = golden(term.frame, mask=[re.compile("界A")])
    picture = masked.serialize()
    assert picture.split("\n")[2] == "│···B│"
    assert "cell 0,1 width=0 role=continuation" in picture
    assert "columns:" not in picture


@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize(("prefix", "line"), [("AB", "AB "), ("A界\x1b[3G", "A界")])
def test_a_wrap_spacer_paints_exactly_the_free_columns(
    prefix: str, line: str, *, split: bool
) -> None:
    """A spacer can occupy a free column or finish the previous wide glyph."""
    from libvt.testing import (
        assert_box,
        format_screen_box,
        golden,
        serialize_vt_snapshot,
    )

    term = vt.Terminal(rows=2, cols=3)
    data = (prefix + "\x1b[44m日").encode()
    for chunk in (data[i : i + 1] for i in range(len(data))) if split else (data,):
        term.feed(chunk)
    frame = term.frame
    assert frame.lines == (line.rstrip(), "日")
    assert frame.display_lines == (line, "日 ")
    assert frame.cursor and frame.cursor.position == (1, 2)
    assert frame[0].wrapped and frame[0, 2].role == "spacer"
    assert frame[0, 2].style.bg == AnsiColor.BLUE
    clipped = frame[0, 2:]
    assert not clipped.wrapped and clipped[0].role == "normal"
    assert clipped[0].width == 1 and clipped[0].style.bg == AnsiColor.BLUE
    if line == "A界":
        assert frame[0, 1:][1].role == "continuation"
    box = f"┌───┐\n│{line}│↪\n│日 │\n└───┘"
    assert_box(frame, box)
    assert format_screen_box(frame) == box
    assert golden(frame).serialize().split("\n")[2] == f"│{line}│↪"
    assert serialize_vt_snapshot(frame).split("\n")[2] == f"│{line}│↪"
    assert "".join(ElementTree.fromstring(frame.to_html()).itertext()) == (
        line + "\n日 "
    )

    replica = vt.Terminal(rows=2, cols=3)
    wire = frame.to_vt()
    for chunk in (wire[i : i + 1] for i in range(len(wire))) if split else (wire,):
        replica.feed(chunk)
    assert replica.frame.grid == frame.grid
    assert replica.frame.cursor == frame.cursor
    for target in (term, replica):
        target.feed(b"\x1b[44m\x1b[1;3H\x1b[K")
    assert (
        replica.frame.lines == term.frame.lines == ("A" if line == "A界" else "AB", "")
    )
    assert replica.frame.grid == term.frame.grid


@pytest.mark.parametrize(
    "wire",
    [
        b"abcd\x1b[Z",
        b"abcde\r\x1b[X",
        "abc界x\r\x1b[2P".encode(),
        "abc界x\r\x1b[@".encode(),
        "abc界x\r\x1b[4h!".encode(),
    ],
    ids=["tab", "erased-wrap", "delete", "insert", "insert-mode"],
)
def test_vt_export_keeps_the_next_write_on_the_same_row(wire: bytes) -> None:
    """Replay preserves the soft wrap and cursor, including an empty next row."""
    original = vt.Terminal(rows=2, cols=4)
    original.feed(wire)
    expected = original.frame
    replica = vt.Terminal(rows=2, cols=4)
    for byte in expected.to_vt():
        replica.feed(bytes([byte]))
    assert replica.frame.grid == expected.grid
    assert replica.frame.cursor == expected.cursor
    assert replica.frame.logical_text == expected.logical_text
    for term in (original, replica):
        term.feed(b"\x1b[4l!")
    assert replica.frame.lines == original.frame.lines
    assert replica.frame.logical_text == original.frame.logical_text
    assert replica.frame.cursor == original.frame.cursor


def test_erasing_the_following_row_keeps_the_complete_preceding_glyph() -> None:
    """Severing an incoming wrap preserves a wide glyph that ends on its spacer."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed_text("ab界\x1b[1;4H好\x1b[2;1H\x1b[K")
    assert term.frame.lines == ("ab界", "")
    assert not term.frame[0].wrapped
    assert term.frame[0, 3].role == "continuation"
    assert term.frame[0, 3].written


def test_reflow_retains_erase_colors_without_wrapping_unwritten_blanks() -> None:
    """Erased cells keep their color without adding rows to a line."""
    term = vt.Terminal(rows=2, cols=8)
    term.feed(b"\x1b[44m\x1b[2K\x1b[3G\x1b[41m\x1b[K\r\nz")
    before = term.frame
    for cols in (12, 4):
        term.resize(rows=2, cols=cols)
        frame = term.frame
        assert frame.lines == ("", "z")
        assert not frame[0].wrapped and not frame.history
        assert frame[0].text_used == 0 and frame[0].used == min(cols, 8)
        assert frame[0, 0].style.bg == frame[0, 1].style.bg == AnsiColor.BLUE
        assert (
            frame[0, 2].style.bg == frame[0, min(cols, 8) - 1].style.bg == AnsiColor.RED
        )
        assert frame.cursor is not None and frame.cursor.position == (1, 1)
    assert before[0].used == 8 and before[0].text_used == 0


@pytest.mark.parametrize("command", [b"K", b"J", b"X", b"P"])
@pytest.mark.parametrize(
    ("prefix", "expected", "written"),
    [
        (b"", "", ()),
        (b" ", " ", (0,)),
        (b"A", "A", (0,)),
        (b"A ", "A ", (0, 1)),
        ("界".encode(), "界", (0, 1)),
        (b"   ", "   ", (0, 1, 2)),
        (b"\x1b[1;3H ", "   ", (2,)),
    ],
)
def test_erasing_only_the_final_letter_preserves_written_columns(
    command: bytes, prefix: bytes, expected: str, written: tuple[int, ...]
) -> None:
    """Surviving physical blanks keep their own written status after erase or delete."""
    term = vt.Terminal(rows=2, cols=8)
    term.feed(prefix + b"\x1b[1;4HX\x1b[1;4H\x1b[" + command)
    frame = term.frame
    assert frame.lines == (expected, "")
    assert tuple(i for i, cell in enumerate(frame[0]) if cell.written) == written


@pytest.mark.parametrize("erase", [b"\x1b[J", b"\x1b[K"], ids=["ed", "el"])
@pytest.mark.parametrize("suffix", ["", "z"], ids=["last-glyph", "before-text"])
def test_erasing_half_a_wide_glyph_keeps_only_the_typed_space(
    erase: bytes, suffix: str
) -> None:
    """An erased half keeps its own background and drops out of cell search."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed_text("\x1b[44m 界" + suffix)
    before = term.frame
    term.feed(b"\x1b[1;3H\x1b[41m" + erase)
    for width in (6, 9):
        if width != 6:
            term.resize(rows=2, cols=width)
        frame = term.frame
        assert frame.lines == (" ", "")
        assert frame.find_cells(" ") == (CellSpan(0, 0, 1),)
        assert (frame[0].used, frame[0].text_used) == (6, 1)
        assert frame[0, 0].written and not frame[0, 1].written
        assert frame[0, 1].style.bg == AnsiColor.BLUE
        assert frame[0, 2].style.bg == AnsiColor.RED
        assert not frame[0].wrapped
        assert frame.cursor is not None and frame.cursor.position == (0, 2)
    assert before[0].text == " 界" + suffix


@pytest.mark.parametrize("alternate", [False, True])
def test_resize_updates_both_buffers_and_keeps_prior_frames(*, alternate: bool) -> None:
    """Primary rows reflow while alternate rows keep their physical positions."""
    term = vt.Terminal(rows=3, cols=4)
    term.feed(b"canopy\x1b[?47habcdef")
    if not alternate:
        term.feed(b"\x1b[?47l")
    primary = term.working_frame(buffer="primary")
    other = term.working_frame(buffer="alternate")
    term.resize(rows=2, cols=6)
    assert term.working_frame(buffer="primary").lines == ("canopy", "")
    assert term.working_frame(buffer="alternate").lines == ("abcd", "ef")
    assert term.frame.lines == (("abcd", "ef") if alternate else ("canopy", ""))
    assert primary.size == other.size == (3, 4)
    assert primary.lines == ("cano", "py", "") and other.lines == ("abcd", "ef", "")


def test_archived_rows_keep_combining_wide_and_bce_cells() -> None:
    """Rows that scroll into history keep their glyphs, widths and erased colors."""
    term = vt.Terminal(rows=2, cols=8, config=vt.Config(scrollback=10))
    term.feed("e\u0301中\x1b[44m\x1b[K\r\n❤\ufe0f🇯🇵👋🏻Z\r\nv0\r\nv1".encode())
    first, second = term.frame.history
    assert first.text == "e\u0301中"
    assert [(c.text, c.width, c.role) for c in first.cells[:3]] == [
        ("e\u0301", 1, "normal"),
        ("中", 2, "wide"),
        ("", 0, "continuation"),
    ]
    assert [r.text for r in first.runs] == ["e\u0301中", "     "]
    assert first.runs[1].style.bg == AnsiColor.BLUE
    assert (first.runs[1].start, first.runs[1].stop) == (3, 8)
    glyphs = [second[col] for col in (0, 2, 4, 6)]
    assert [c.text for c in glyphs] == ["❤\ufe0f", "🇯🇵", "👋🏻", "Z"]
    assert [c.width for c in glyphs] == [2, 2, 2, 1]

    # A wide glyph followed by an erase keeps a separate colored run.
    bce = vt.Terminal(rows=2, cols=8, config=vt.Config(scrollback=10))
    bce.feed("中\x1b[44m\x1b[K\r\n\n\n".encode())
    runs = bce.frame.history[0].runs
    assert [(r.start, r.stop, r.text, r.style.bg) for r in runs] == [
        (0, 2, "中", None),
        (2, 8, "      ", AnsiColor.BLUE),
    ]

    # Erasing with the default pen after a colored run leaves only the written cells.
    erased = vt.Terminal(rows=2, cols=10, config=vt.Config(scrollback=4))
    erased.feed(b"\x1b[41mAB\x1b[K\x1b[0m\x1b[3G\x1b[5X\x1b[8G\x1b[K\r\n\n\n")
    row = erased.frame.history[0]
    assert row.used == 2
    assert [r.text for r in row.runs] == ["AB"]

    # Blank cells exposed by a margin scroll count as written spaces.
    margins = vt.Terminal(rows=3, cols=6, config=vt.Config(scrollback=10))
    margins.feed(
        b"\r\nA  \x1b[?69h\x1b[1;4s\x1b[1;1H\x1b[S\x1b[?69l\x1b[3;1H\r\n\r\n\r\n"
    )
    assert margins.frame.history[0].text == "A  "
    assert [r.text for r in margins.frame.history[0].runs] == ["A  "]
    margins.resize(rows=3, cols=8)
    assert margins.frame.history[0].text == "A  "

    # A resize without reflow keeps the archived row at its stored width.
    kept = vt.Terminal(rows=2, cols=6, config=vt.Config(scrollback=10))
    kept.feed_text("aaa中\r\nx\r\ny")
    kept.resize(rows=2, cols=4, reflow=False)
    archived = kept.frame.history[0]
    assert (archived.text, archived[3].role, archived[4].role) == (
        "aaa中",
        "wide",
        "continuation",
    )
    assert kept.frame.at_abs(0) == archived and archived in kept.frame.history


def test_frames_rows_and_regions_are_immutable_values() -> None:
    """Frames, rows, regions, cells and cursors reject changes and deep-copy equal."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed(b"hist0\r\nrow 1\r\nrow 2")
    frame = term.frame
    assert frame.cursor is not None
    targets: list[tuple[object, tuple[str, ...]]] = [
        (frame, ("cursor", "history", "title", "lines", "extra_attr")),
        (frame[0], ("cells", "wrapped", "text", "runs", "extra_attr")),
        (frame[0, 0], ("text", "style", "extra_attr")),
        (frame.cursor, ("position", "visible")),
        (frame[0:2, 0:4], ("rows", "cols", "lines", "extra_attr")),
        (frame.viewport(1), ("rows", "cols", "lines")),
    ]
    for target, names in targets:
        assert dataclasses.is_dataclass(target)
        fields = {field.name for field in dataclasses.fields(target)}
        for name in names:
            # Older slotted dataclasses can reject an unknown name with TypeError.
            rejected = (
                (AttributeError, TypeError)
                if name not in fields and sys.version_info < (3, 14)
                else AttributeError
            )
            with pytest.raises(rejected):
                setattr(target, name, None)
            with pytest.raises(rejected):
                delattr(target, name)
    assert term.frame is frame
    assert frame.lines == ("row 1", "row 2")

    # A saved frame is unchanged by later output, including a held update.
    term.feed(b"\x1b[?2026h\x1b[2J\x1b[HB")
    assert term.frame is frame and frame.lines == ("row 1", "row 2")
    assert term.working_frame().lines == ("B", "")

    region = frame[0:2, 0:4]
    for value in (frame, frame[0], region, frame[0, 0], frame.cursor):
        assert copy.deepcopy(value) == value
    assert copy.deepcopy(region).lines == region.lines


def test_row_runs_tile_the_used_extent_and_match_their_cells() -> None:
    """Runs cover a row's used columns once, and every slice keeps that property."""
    wires = (
        (b"hello", 8),
        (b"\x1b[42m\x1b[2J", 8),
        (b"\x1b[31mAA\x1b[32mBBB\x1b[1;34mCC\x1b[0mDD", 10),
        ("\x1b[32mA日本B日".encode(), 7),
        (_PROTECTED_LINKED_ROW, 12),
    )
    for wire, cols in wires:
        term = vt.Terminal(rows=2, cols=cols)
        term.feed(wire)
        for row in term.frame:
            for start, stop in itertools.combinations_with_replacement(
                range(len(row) + 1), 2
            ):
                _assert_runs_match_cells(row[start:stop])

    term = vt.Terminal(rows=1, cols=12)
    term.feed(_PROTECTED_LINKED_ROW)
    row = term.frame[0]
    # Protected and plain cells with equal styles share one run; a link or an
    # underline color starts a new one.
    assert [c.protected for c in row.cells[:4]] == [True, True, False, False]
    assert [r.text for r in row.runs] == ["PPUU", "LL", "CC", "DD"]
    assert row.runs[1].hyperlink is not None
    assert row.runs[1].hyperlink.uri == "https://a.test"
    assert row.runs[2].style.underline_color == (10, 20, 30)
    cropped = row[1:7].runs
    assert [(r.start, r.stop, r.text) for r in cropped] == [
        (0, 3, "PUU"),
        (3, 5, "LL"),
        (5, 6, "C"),
    ]


def _assert_runs_match_cells(row: Row) -> None:
    """Check that a row's runs tile its used columns and agree with its cells."""
    runs = row.runs
    stops = [run.stop for run in runs]
    assert [run.start for run in runs] == [0, *stops][: len(runs)]
    assert (stops[-1] if runs else 0) == row.used
    for run in runs:
        cells = row.cells[run.start : run.stop]
        assert run.text == "".join(c.text for c in cells)
        assert {(c.style, c.hyperlink) for c in cells} == {(run.style, run.hyperlink)}
    for left, right in itertools.pairwise(runs):
        assert (left.style, left.hyperlink) != (right.style, right.hyperlink)


@pytest.mark.parametrize("sgr", [b"48;2;22;179;205", b"38;2;22;179;205;7"])
def test_concealed_cell_keeps_its_background_in_html(sgr: bytes) -> None:
    """A concealed, linked cell paints its glyph in the background color."""
    term = vt.Terminal(rows=1, cols=4)
    before = term.frame
    term.feed(b"\x1b[" + sgr + b"mA\x1b[2;4;8m\x1b]8;;https://example.org/\x1b\\B")
    term.feed(b"\x1b]8;;\x1b\\\x1b[22;24;28mC")
    frame = term.frame
    assert frame.cursor is not None
    assert (frame.lines, frame.cursor.col, frame[0].wrapped, before.lines) == (
        ("ABC",),
        3,
        False,
        ("",),
    )
    assert [cell.style.conceal for cell in frame[0]][:3] == [False, True, False]

    pre = ElementTree.fromstring(frame.to_html())
    link = pre.find("a")
    assert link is not None and link.get("href") == "https://example.org/"
    hidden = link.find("span")
    assert hidden is not None and "".join(hidden.itertext()) == "B"
    painted = _css(hidden)
    assert painted["background-color"] == "rgb(22,179,205)"
    assert painted["color"] == painted["background-color"]
    for plain in (pre[0], pre[2]):
        assert _css(plain)["color"] != _css(plain)["background-color"]


def _css(node: ElementTree.Element) -> dict[str, str]:
    """Read an element's inline style as a property map."""
    style = node.get("style", "")
    return dict(item.split(":", 1) for item in style.split(";") if item)


def test_find_cells_respects_written_extents_wraps_bce_and_holds() -> None:
    """Cell search ignores padding, matches across blanks and reads the saved frame."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed("abc界 ".encode())
    frame = term.frame
    assert frame.lines == ("abc", "界 ")
    assert (frame[0].wrapped, frame[1].wrapped) == (True, False)
    assert frame[0, 3].role == "spacer"
    assert frame.find_cells("abc") == (CellSpan(0, 0, 3),)
    assert frame.find_cells("c") == (CellSpan(0, 2, 3),)
    assert frame.find_cells(" ") == (CellSpan(1, 2, 3),)
    assert frame.find_cells("界 ") == (CellSpan(1, 0, 3),)
    assert frame.find_cells("c界") == ()

    # Writing over the continuation of a wide glyph leaves a narrow blank.
    healed = vt.Terminal(rows=1, cols=4)
    healed.feed("界a\x1b[1;2Hx".encode())
    assert healed.frame.lines == (" xa",)
    assert healed.frame.find_cells(" x") == (CellSpan(0, 0, 2),)
    assert healed.frame.find_cells("界") == ()

    # A one-column screen cannot hold a wide glyph, so it shows U+FFFD.
    one = vt.Terminal(rows=2, cols=1)
    one.feed("a\r\n界".encode())
    assert one.frame.lines == ("a", "\ufffd")
    assert one.frame.find_cells("a") == (CellSpan(0, 0, 1),)
    assert one.frame.find_cells("\ufffd") == (CellSpan(1, 0, 1),)
    assert one.frame.find_cells("界") == ()

    # With autowrap off, a wide glyph at the last column becomes U+FFFD.
    nowrap = vt.Terminal(rows=1, cols=3)
    nowrap.feed("\x1b[?7lab界".encode())
    assert nowrap.frame.lines == ("ab\ufffd",)
    assert nowrap.frame.find_cells("\ufffd") == (CellSpan(0, 2, 3),)

    # Cropping to one column removes the wide glyph from the search.
    term.resize(rows=2, cols=1, reflow=False)
    assert term.frame.find_cells("a") == (CellSpan(0, 0, 1),)
    assert term.frame.find_cells("界") == term.frame.find_cells(" ") == ()

    # Erased background blanks are searchable only before later text.
    bce = vt.Terminal(rows=2, cols=8)
    bce.feed(b"past\r\n\x1b[41m\x1b[2K\r\n\x1b[3GGo\x1b[41m\x1b[K")
    painted = bce.frame
    assert painted.history[0].text == "past"
    assert (painted[0].used, painted[0].text_used) == (8, 0)
    assert (painted[1].used, painted[1].text_used) == (8, 4)
    assert painted.find_cells("past") == ()
    assert painted.find_cells(" ") == (CellSpan(1, 0, 1), CellSpan(1, 1, 2))
    assert painted.find_cells("  Go") == (CellSpan(1, 0, 4),)
    assert painted.find_cells("Go ") == ()

    # During a synchronized update the saved frame and the working frame differ.
    held = vt.Terminal(rows=1, cols=12)
    held.feed("界Old".encode())
    held.feed("\x1b[?2026h\x1b[2K\r界New".encode())
    assert held.frame.find_cells("Old") == (CellSpan(0, 2, 5),)
    assert held.frame.find_cells("New") == ()
    assert held.working_frame().find_cells("New") == (CellSpan(0, 2, 5),)
    assert held.working_frame().find_cells("Old") == ()
    held.feed(b"\x1b[?2026l")
    assert held.frame.find_cells("New") == (CellSpan(0, 2, 5),)
    assert held.frame.find_cells("Old") == ()


@pytest.mark.parametrize(
    ("rows", "cols", "wire", "text", "logical"),
    [
        (3, 8, b"hello world", "hello wo\nrld", "hello world"),
        (2, 6, b"ab\x1b[6Gxy", "ab   x\ny", "ab   xy"),
        (3, 8, b"hello\r\nworld", "hello\nworld", "hello\nworld"),
        (4, 8, b"hello world\r\nnext", "hello wo\nrld\nnext", "hello world\nnext"),
    ],
    ids=["mid-word-wrap", "cursor-gap-before-wrap", "hard-break", "wrap-then-break"],
)
def test_logical_text_joins_soft_wraps_but_not_hard_breaks(
    rows: int, cols: int, wire: bytes, text: str, logical: str
) -> None:
    """A soft wrap joins its rows, keeping skipped columns, and a hard break stays."""
    term = vt.Terminal(rows=rows, cols=cols)
    term.feed(wire)
    assert term.frame.text == text
    assert term.frame.logical_text == term.frame.unwrapped_text == logical


@pytest.mark.parametrize("last", [True, False], ids=["last-row", "first-row"])
def test_vt_rejoins_wraps_around_protected_blanks(*, last: bool) -> None:
    """A full row of protected blanks needs a neighboring row during repaint."""
    from libvt.frame import Cell

    text = Row(tuple(Cell(c, written=True) for c in "ABC"), wrapped=True)
    blank = Row((Cell(),) * 3)
    protected = Row((Cell(protected=True),) * 3, wrapped=not last)
    rows = (blank, text, blank, text, protected) if last else (protected, blank)
    frame = vt.Frame(grid=rows, cols=3)
    receiver = vt.Terminal(rows=frame.rows, cols=frame.cols)
    receiver.feed(frame.to_vt())
    assert receiver.frame.grid == frame.grid


def test_vt_export_handles_two_column_retained_halves_bottom_wraps_and_phantom() -> (
    None
):
    """Serialize two-col retained halves, bottom wraps and phantom fallbacks."""
    from libvt.contrib import tmux
    from libvt.frame import Cell, Cursor, Position
    from libvt.surface import diff_vt

    # Resizing two retained halves into two columns leaves no spare column on row 0.
    shrunk = vt.Terminal(rows=2, cols=3)
    shrunk.feed(b"\x1b[1;44m\xe7\x95\x8c\x1b[1;1H\x1b[0;44ma\x1b[1;1H\x1b[P")
    shrunk.feed(b"\x1b[1;2H\x1b[1;44m\xe7\x95\x8c\x1b[1;2H\x1b[0;44ma\x1b[1;2H\x1b[P")
    shrunk.resize(rows=2, cols=2)
    wire = shrunk.frame.to_vt()
    assert isinstance(diff_vt(None, shrunk.frame), bytes)
    replica = vt.Terminal(rows=2, cols=2)
    replica.feed(wire)
    assert (
        replica.frame[0, 0].style.bold
        and replica.frame[0, 1].style.bg is AnsiColor.BLUE
    )

    # Wrapping below a scrolling region can mark the last row wrapped with a blank edge.
    wrapped_bottom = vt.Terminal(rows=3, cols=2)
    wrapped_bottom.feed(b"\x1b[1;2r\x1b[3;1H\xe7\x95\x8ca")
    bottom_wire = wrapped_bottom.frame.to_vt()
    assert isinstance(diff_vt(None, wrapped_bottom.frame), bytes)
    bottom_reply = vt.Terminal(rows=3, cols=2)
    bottom_reply.feed(bottom_wire)
    assert bottom_reply.frame.lines == wrapped_bottom.frame.lines

    # Widening a tmux pane with reflow=False keeps phantom pending_wrap on col 0.
    phantom = vt.Terminal(rows=1, cols=1, config=vt.Config(profile=tmux.profile()))
    phantom.feed(b"b")
    phantom.resize(rows=1, cols=2, reflow=False)
    assert phantom.frame.cursor is not None and phantom.frame.cursor.pending_wrap
    phantom_wire = phantom.frame.to_vt()
    phantom_reply = vt.Terminal(
        rows=1, cols=2, config=vt.Config(profile=tmux.profile())
    )
    phantom_reply.feed(phantom_wire)
    assert phantom_reply.frame.lines == phantom.frame.lines

    # Pending wrap on retained-half or unwrapped phantom rows never raises ValueError.
    rh = Cell(style=vt.Style(bold=True))
    wrapped_blank = Row((Cell(), Cell()), wrapped=True)
    for bad in (
        vt.Frame(
            grid=(Row((rh,)), Row((Cell(),), wrapped=True), Row((Cell(),))),
            cols=1,
            cursor=Cursor(Position(0, 0), pending_wrap=True),
        ),
        vt.Frame(
            grid=(wrapped_blank, Row((rh, rh))),
            cols=2,
            cursor=Cursor(Position(1, 1), pending_wrap=True),
        ),
        vt.Frame(
            grid=(
                Row((rh, rh, rh)),
                Row((Cell("a", written=True), Cell(), Cell()), wrapped=True),
                Row((Cell(), Cell(), Cell())),
            ),
            cols=3,
            cursor=Cursor(Position(0, 2), pending_wrap=True),
        ),
        vt.Frame(
            grid=(wrapped_blank,),
            cols=2,
            cursor=Cursor(Position(0, 1), pending_wrap=True),
            _phantom_column=True,
        ),
    ):
        assert isinstance(bad.to_vt(), bytes)


def test_frame_modes_supports_ansi_mode_and_set_operations() -> None:
    """AnsiMode checks work on Frame.modes without colliding with DEC modes."""
    import dataclasses

    from libvt.modes import AnsiMode, DecMode, ModeSet
    from libvt.recording import Checkpoint

    term = vt.Terminal(rows=2, cols=8)
    term.feed(b"\x1b[4h\x1b[20h")
    frame = term.frame

    assert isinstance(frame.modes, frozenset)
    assert isinstance(frame.modes, ModeSet)
    assert isinstance(frame.modes.copy(), ModeSet)
    assert AnsiMode.INSERT in frame.modes.copy()
    assert AnsiMode.INSERT in frame.modes
    assert AnsiMode.NEWLINE in frame.modes
    assert DecMode.AUTOWRAP in frame.modes
    assert 4 not in frame.modes
    assert 20 not in frame.modes
    assert 10004 in frame.modes
    assert 10020 in frame.modes
    assert frame.modes == frozenset(frame.modes)

    added = frame.modes | {AnsiMode.INSERT, 6}
    assert isinstance(added, ModeSet)
    assert dataclasses.replace(frame, modes=added).modes == added
    assert 6 in added and AnsiMode.INSERT in added
    removed = frame.modes - {AnsiMode.INSERT}
    assert isinstance(removed, ModeSet)
    assert AnsiMode.INSERT not in removed and AnsiMode.NEWLINE in removed
    common = frame.modes & {AnsiMode.INSERT, DecMode.AUTOWRAP, 4}
    assert isinstance(common, ModeSet)
    assert common == frozenset({10004, int(DecMode.AUTOWRAP)})
    toggled = frame.modes ^ {AnsiMode.INSERT, 6}
    assert isinstance(toggled, ModeSet)
    assert AnsiMode.INSERT not in toggled and 6 in toggled
    reflected_or = frozenset({AnsiMode.INSERT, 6}) | frame.modes
    assert isinstance(reflected_or, ModeSet) and 4 not in reflected_or
    reflected_and = frozenset({AnsiMode.INSERT, 4}) & frame.modes
    assert isinstance(reflected_and, ModeSet)
    assert reflected_and == frozenset({10004})
    reflected_sub = frozenset({AnsiMode.INSERT, 6}) - frame.modes
    assert isinstance(reflected_sub, ModeSet)
    assert reflected_sub == frozenset({6})
    reflected_xor = frozenset({AnsiMode.INSERT}) ^ frame.modes
    assert isinstance(reflected_xor, ModeSet)
    assert AnsiMode.INSERT not in reflected_xor
    mixed_sub = frozenset({"x", 6, AnsiMode.INSERT}) - frame.modes
    assert type(mixed_sub) is frozenset and mixed_sub == frozenset({"x", 6})
    assert isinstance(frame.modes.union({AnsiMode.INSERT}), ModeSet)
    assert isinstance(frame.modes.intersection({AnsiMode.INSERT}), ModeSet)
    assert isinstance(frame.modes.difference({AnsiMode.INSERT}), ModeSet)
    assert isinstance(frame.modes.symmetric_difference({AnsiMode.INSERT}), ModeSet)
    assert frame.modes >= {AnsiMode.INSERT, DecMode.AUTOWRAP}
    assert ModeSet([AnsiMode.INSERT, DecMode.AUTOWRAP]) <= frame.modes
    assert ModeSet([AnsiMode.INSERT]).issubset(frame.modes)
    assert not frame.modes.isdisjoint({AnsiMode.INSERT})
    assert frame.modes.isdisjoint({4})

    restored = Checkpoint.from_terminal(term).restore()
    assert isinstance(restored.frame.modes, ModeSet)
    assert AnsiMode.INSERT in restored.frame.modes
    assert 4 not in restored.frame.modes
    restored.feed(b"\x1b[4l")
    assert AnsiMode.INSERT not in restored.frame.modes


def test_frame_and_row_out_of_bounds_errors_name_size() -> None:
    """Direct row and column indexing includes index and axis length on failure."""
    term = vt.Terminal(rows=2, cols=3)
    frame = term.frame
    with pytest.raises(IndexError, match="row index 9 out of range for size 2"):
        _ = frame[9]
    with pytest.raises(IndexError, match="row index 9 out of range for size 2"):
        _ = frame[9, 0]
    with pytest.raises(IndexError, match="col index 99 out of range for size 3"):
        _ = frame[0, 99]
    with pytest.raises(IndexError, match="row index -9 out of range for size 2"):
        _ = frame[-9]
    with pytest.raises(IndexError, match="row index -9 out of range for size 2"):
        _ = frame[-9, 0]
    with pytest.raises(IndexError, match="col index -99 out of range for size 3"):
        _ = frame[0, -99]
    with pytest.raises(IndexError, match="col index -99 out of range for size 3"):
        _ = frame[0][-99]
    with pytest.raises(IndexError, match="col index -99 out of range for size 3"):
        _ = frame[0:1, -99]
    plain = Row((Cell(), Cell(), Cell()))
    with pytest.raises(IndexError, match="col index -99 out of range for size 3"):
        _ = plain[-99]
