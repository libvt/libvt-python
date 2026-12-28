"""The live viewport and compressed archive preserve published display values."""

from __future__ import annotations

import copy
import dataclasses
import pickle
from pathlib import Path

import pytest

from libvt import Config, Terminal
from libvt._packed import PackedRow, _RowHandle
from libvt.config import Limits
from libvt.frame import Row, Run
from libvt.recording import Checkpoint


@pytest.mark.parametrize("row_type", [Row, PackedRow])
def test_search_skips_the_text_of_a_zero_width_continuation(
    row_type: type[Row],
) -> None:
    """The default space of a hand-built continuation owns no text column."""
    from libvt.frame import Cell, Region, Span

    row = row_type(
        (
            Cell("界", 2, "wide", written=True),
            Cell(width=0, role="continuation", written=True),
            Cell("x", written=True),
        )
    )
    view = Region(grid=(row,), cols=3)
    assert view.find("x")[0].spans == (Span(0, 2, 3),)
    assert view.find("界x")[0].spans == (Span(0, 0, 3),)
    assert view.logical_text == "界x"


@pytest.mark.parametrize("row_type", [Row, PackedRow])
def test_physical_search_uses_complete_cells_even_for_equal_length_text(
    row_type: type[Row],
) -> None:
    """A cluster and a wide glyph can cancel out in the row's text length."""
    from libvt.frame import Cell, Region, Span

    row = row_type(
        (
            Cell("e\u0301", written=True),
            Cell("界", 2, "wide", written=True),
            Cell("", 0, "continuation", written=True),
            *(Cell("a", written=True) for _ in range(3)),
        )
    )
    view = Region(grid=(row,), cols=6)
    assert len(row.text) == row.text_used
    assert not view.find_cells("e")
    assert not view.find_cells("\u0301界")
    assert view.find_cells("e\u0301界") == (Span(0, 0, 3),)
    assert view.find_cells("aa") == (Span(0, 3, 5), Span(0, 4, 6))


def test_timeout_excerpt_leaves_room_after_a_long_grapheme() -> None:
    """Bound a single cluster before taking the excerpt of a whole screen."""
    from libvt.errors import WaitTimeout

    term = Terminal(
        rows=2, cols=6, config=Config(limits=Limits(max_grapheme_codepoints=200))
    )
    term.feed_text("e" + "\u0301" * 170 + "XYZ")
    error = WaitTimeout("wait", term.frame)
    assert "e" + "\u0301" * 119 + "XYZ" in str(error)
    assert error.frame[0, 0].text == "e" + "\u0301" * 170


def test_finding_many_glyphs_reads_an_archived_row_in_bulk() -> None:
    """Reading another hit must not inflate the whole scrollback row again."""
    import zlib
    from unittest.mock import patch

    from libvt.frame import Region

    term = Terminal(rows=1, cols=256)
    term.feed_text("界" + "x" * 254)
    row = PackedRow(term.frame[0].cells).archived()
    assert row._columns.compressed
    region = Region(grid=(row,), cols=len(row))
    with patch.object(zlib, "decompress", wraps=zlib.decompress) as inflate:
        matches = region.find("x")
    assert len(matches) == 254
    assert matches[0]._origin == row[2]._origin
    assert matches[-1]._origin == row[-1]._origin
    # Read text, map glyph widths, then look up origins in the same row.
    assert inflate.call_count <= 3
    with patch.object(zlib, "decompress", wraps=zlib.decompress) as inflate:
        spans = region.find_cells("xx")
    assert len(spans) == 253
    assert spans[0].start == 2
    assert spans[-1].stop == 256
    assert inflate.call_count <= 2


@pytest.mark.parametrize("saved", [False, True], ids=["active", "saved-cursor"])
def test_fork_keeps_one_charge_for_an_open_link(*, saved: bool) -> None:
    """The two letters share a link, even when a fork separates the writes."""
    config = Config(limits=Limits(max_scrollback_bytes=75))
    term = Terminal(rows=1, cols=2, config=config)
    term.feed(b"\x1b]8;;https://example.test/\x07A")
    if saved:
        term.feed(b"\x1b7\x1b]8;;\x07")
    for source in (term, term.fork(), term.checkpoint().restore()):
        if saved:
            source.feed(b"\x1b8")
        source.feed(b"B\x1b]8;;\x07\r\nC")
        assert tuple(row.text for row in source.frame.history) == ("AB",)
        assert source.frame.lines == ("C",)


def test_a_reader_inside_materialize_survives_the_hand_back_archive() -> None:
    """Archiving can release a native row while another reader unpacks it.

    ``archived()`` publishes the row's columns, then lets go of the engine row. A
    reader that read ``_packed`` before the writer got there holds the engine row
    in a local variable until it finishes.
    """
    from libvt.style import Style

    term = Terminal(rows=2, cols=1)
    term._native = None
    term.feed(b"x")
    made = term.frame.grid[0]
    assert isinstance(made, PackedRow) and made._columns.archive() is made._columns
    data, styles = made._columns.data, made._columns.styles  # one column zlib keeps

    class Engine:
        cols = 1
        archived = False

        def __init__(self) -> None:
            self.row: PackedRow | None = None
            self.calls = 0

        def materialize(self) -> tuple[bytes, tuple[Style, ...], None, bool]:
            self.calls += 1
            if self.calls == 1 and self.row is not None:
                self.row.archived()  # the writer hands the row back mid-build
            return data, styles, None, False

        def metrics(self) -> tuple[int, int, int]:
            return 1, 1, 33

        def text(self, stop: int, display: bool) -> str:
            return made._columns.text(stop, display=display)

        def runs(self) -> tuple[Run, ...]:
            return made.runs

        def same(self, other: _RowHandle) -> bool:
            return self is other

    engine = Engine()
    row = PackedRow._from_native(engine, False, 1)
    engine.row = row
    assert row.text == "x" and row.runs == made.runs
    assert [cell.text for cell in row.cells] == ["x"]
    assert row._native is None and row._packed is not None


def test_linked_wide_frame_outlives_repaint_archival_and_eviction() -> None:
    """Only a changed row is frozen again, including across a held redraw."""
    term = Terminal(rows=2, cols=32, config=Config(scrollback=2))
    term.feed_text(
        "\x1b]8;id=note;https://example.org/\x1b\\\x1b[1;32mé界\x1b[m\x1b]8;;\x1b\\"
    )
    saved = term.frame
    before, blank = saved.grid
    assert isinstance(before, PackedRow)
    assert tuple(before) == before.cells
    assert before.cells[0].text == "é" and before.cells[1].width == 2
    assert before[1].hyperlink is not None and before[1].hyperlink.id == "note"
    assert before[2].role == "continuation" and before[1].style.bold
    term.feed(b"\x1b[?2026h\r\x1b[Knew")
    assert term.frame is saved and term.working_frame().lines[0] == "new"
    term.feed(b"\x1b[?2026l")
    assert term.frame.grid[0] is not before and term.frame.grid[1] is blank
    for _ in range(6):
        term.feed(b"\r\nabcdefghijklmnopqrstuvwx")
    archived = term.frame.history
    assert len(archived) == 2
    for row in archived:
        assert isinstance(row, PackedRow) and row._columns.compressed
        assert len(row._columns.data) < 16 * len(row)
        assert not row._columns.extras and row.text == "abcdefghijklmnopqrstuvwx"
    term.resize(rows=4, cols=9)
    assert saved.lines == ("é界", "")
    assert saved[0, 1:3].display_text == "界"
    materialized = Row(before.cells, before.wrapped, before.identity)
    assert before == materialized and materialized == before
    assert hash(before) == hash(materialized)
    assert dataclasses.replace(before, wrapped=True).cells == materialized.cells


def test_saved_history_and_partial_input_resume_after_packed_resize(
    tmp_path: Path,
) -> None:
    """A stored checkpoint keeps all retained rows, links and a partial scalar."""
    term = Terminal(
        rows=2,
        cols=12,
        config=Config(scrollback=3, limits=Limits(max_continuation_bytes=16)),
    )
    term.feed_text(
        "\x1b]8;;https://example.org/\x1b\\one\x1b]8;;\x1b\\\r\ntwo\r\nthree\r\nfour"
    )
    prior = term.frame
    term.feed(b"\r\n\xe7\x95")
    target = tmp_path / "packed.vtcp"
    term.checkpoint().save(target)
    resumed = Terminal.resume(
        Checkpoint.load(target, limits=Limits(max_continuation_bytes=16))
    )
    for owner in (term, resumed):
        owner.feed(b"\x8c")
        owner.resize(rows=3, cols=8)
    assert resumed.frame.grid == term.frame.grid
    assert resumed.frame.history == term.frame.history
    assert resumed.frame.cursor == term.frame.cursor
    assert any(c.text == "界" and c.width == 2 for row in resumed.frame for c in row)
    assert prior.history[0][0].hyperlink and prior.history[0][0].text == "o"


def test_copied_frame_keeps_archived_rows_and_collapsed_glyphs() -> None:
    """Copy and pickle a frame without keeping the original storage alive."""
    term = Terminal(rows=2, cols=2, config=Config(scrollback=2))
    term.feed_text("\x1b[32m界\r\nA")
    term.resize(rows=2, cols=1)
    term.feed(b"\r\nB")
    frame = term.frame
    row = frame.history[-1]
    assert row._reflow_glyph == "界"
    assert copy.copy(row) == copy.deepcopy(row) == row
    restored = pickle.loads(pickle.dumps(frame))
    assert restored == frame
    assert restored.history[-1]._reflow_glyph == "界"
    assert restored.history[-1]._retained_bytes == row._retained_bytes


@pytest.mark.parametrize("link", ["", "https://example.org/"])
def test_ascii_run_replaces_the_second_half_of_a_published_wide_cell(link: str) -> None:
    """A frozen row still identifies a wide glyph before a narrow run writes over it."""
    term = Terminal(rows=2, cols=80)
    term.feed_text(f"\x1b]8;;{link}\x1b\\界\x1b]8;;\x1b\\")
    saved = term.frame
    text = "x" * 40
    term.feed_text("\x1b[1;2H" + text)

    assert term.frame.lines == (" " + text, "")
    assert term.frame[0, 0].role == "normal"
    assert term.frame[0, 1].text == "x" and term.frame[0, 1].width == 1
    assert saved[0, 0].text == "界" and saved[0, 0].width == 2
    assert saved[0, 1].role == "continuation"


@pytest.mark.parametrize("command", [b"\x1b[2K", b"\x1b[8X", b"\x1b[2J"])
def test_full_erase_reuses_blank_columns_without_replacing_row_identity(
    command: bytes,
) -> None:
    """The Python grid can clear a whole row without repacking its cells."""
    import unittest.mock

    from libvt._packed import PackedCells, blank_columns

    term = Terminal(rows=2, cols=8, on_event=lambda _: None)
    term.feed(b"abcdefghij\x1b[H")
    before = term.frame
    with unittest.mock.patch.object(
        PackedCells, "cells", side_effect=AssertionError("expanded a row during erase")
    ):
        term.feed(command)
    cleared = term.frame
    row = cleared[0]
    assert isinstance(row, PackedRow)
    assert row.identity == before[0].identity
    assert not row.wrapped and row.used == row.text_used == 0
    assert row._columns is blank_columns(8)
    term.feed(b"new")
    assert before[0].text == "abcdefgh" and before[0].wrapped
    assert not cleared[0].text and term.frame[0].text == "new"
