"""A reader can need a publication that produces zero final damage."""

from __future__ import annotations

import dataclasses
import gc
import pathlib
import string
import weakref

import pytest

import libvt as vt
from libvt.config import ScreenBehavior
from libvt.errors import CheckpointError, EndOfStream, ObservationGap, WaitTimeout
from libvt.observation import frame_bytes

BEGIN = b"\x1b[?2026h"
END = b"\x1b[?2026l"


def test_publication_bus_keeps_its_latest_until_a_reader_subscribes() -> None:
    """A standalone publisher can release its source before a reader arrives."""
    from libvt.observation import Publications

    bus = Publications()
    with pytest.raises(RuntimeError, match="initial frame"):
        bus.observe()

    def publish(red: int) -> weakref.ReferenceType[vt.Theme]:
        theme = vt.Theme(foreground=(red, 0, 0))
        source = vt.Terminal(rows=1, cols=1, config=vt.Config(theme=theme))
        bus.publish(source.frame)
        return weakref.ref(theme)

    unread = publish(1)
    current = publish(2)
    gc.collect()
    assert unread() is None and current() is not None
    with bus.observe() as reader:
        assert reader.initial.appearance.theme is current()
        following = publish(3)
        assert next(reader).appearance.theme is following()


def test_revision_alone_retains_damage_until_its_publication_expires() -> None:
    """A slow painter can discard its frame and keep just its revision."""
    term = vt.Terminal(rows=1, cols=4)
    term.feed(b"0")
    revision = term.frame.revision
    for _ in range(31):
        term.feed(b"\rA")
        term.feed(b"\rB")
    term.feed(b"\rC")
    change = term.changes_since(revision)
    assert not change.full_repaint
    assert [(span.row, span.start, span.stop) for span in change.spans] == [(0, 0, 1)]
    term.feed(b"\rD")
    assert term.changes_since(revision).reason == "expired revision"


def test_queued_and_gap_revisions_can_be_used_after_the_observer_closes() -> None:
    """A renderer can take its baseline from a waiter or its recovery frame."""
    term = vt.Terminal(rows=1, cols=4)
    with term.observe() as fast, term.observe(capacity=1) as slow:
        term.feed(b"A")
        term.feed(b"\rB")
        from_queue = next(fast).revision
        with pytest.raises(ObservationGap) as gap:
            next(slow)
        assert gap.value.baseline is not None
        from_gap = gap.value.baseline.revision
    term.feed(b"\rA")
    restored = term.changes_since(from_queue)
    assert not restored.full_repaint and not restored.spans
    changed = term.changes_since(from_gap)
    assert not changed.full_repaint
    assert [(span.row, span.start, span.stop) for span in changed.spans] == [(0, 0, 1)]


def test_row_runs_carry_cell_intervals_style_and_optional_link_id() -> None:
    """A style reset keeps the link until OSC 8 closes or replaces it."""
    from libvt.style import AnsiColor, Hyperlink, Style

    term = vt.Terminal(rows=1, cols=10)
    term.feed(
        b"\x1b]8;id=group;https://example.org/a\x07\x1b[31mAB\x1b[0mC"
        b"\x1b]8;;https://example.org/b\x07D\x1b]8;;\x07EF"
    )
    row = term.frame[0]
    group = Hyperlink("https://example.org/a", "group")
    ungrouped = Hyperlink("https://example.org/b")
    assert [(r.start, r.stop, r.text, r.style, r.hyperlink) for r in row.runs] == [
        (0, 2, "AB", Style(fg=AnsiColor.RED), group),
        (2, 3, "C", Style(), group),
        (3, 4, "D", Style(), ungrouped),
        (4, 6, "EF", Style(), None),
    ]
    for run in row.runs:
        assert all(
            (row[i].style, row[i].hyperlink) == (run.style, run.hyperlink)
            for i in range(run.start, run.stop)
        )


def test_held_publication_and_ordered_gap() -> None:
    """A fast reader sees a transient publication while a slow reader gets a gap."""
    term = vt.Terminal(rows=1, cols=8)
    term.feed(b"base")
    base = term.frame
    with term.observe(capacity=8) as fast, term.observe(capacity=1) as slow:
        term.feed(BEGIN + b"\rflash")
        assert term.frame is base
        assert term.working_frame().text == "flash"
        term.feed(END + BEGIN + b"\r\x1b[Kbase" + END)
        assert fast.wait_for_appearance("flash", timeout=0).text == "flash"
        assert fast.wait_for_appearance("base", timeout=0).text == "base"
        with pytest.raises(ObservationGap) as gap:
            slow.wait_for("flash", timeout=0)
        assert gap.value.baseline is not None
        assert gap.value.baseline.text == "base"
    assert term.changes_since(base.revision).spans == ()
    assert base[0, 0].text == "b"


def test_wait_consumes_each_matching_publication_once() -> None:
    """A subscription checks its initial frame once, then consumes later matches."""
    term = vt.Terminal(rows=1, cols=10)
    term.feed(b"ACK 0")
    with (
        term.observe() as seen,
        term.observe() as next_only,
        term.observe() as transitions,
    ):
        assert seen.initial.text == "ACK 0"
        assert seen.wait_for("ACK", timeout=0) is seen.initial
        with pytest.raises(WaitTimeout, match="in next publication"):
            seen.wait_for("ACK", timeout=0)
        with pytest.raises(WaitTimeout, match="in next publication"):
            next_only.wait_for_next("ACK", timeout=0)
        for line in (b"ACK 1", b"ACK 2", b"clear", b"ACK 3"):
            term.feed(b"\r\x1b[K" + line)
        assert [seen.wait_for("ACK", timeout=0).text for _ in range(3)] == [
            "ACK 1",
            "ACK 2",
            "ACK 3",
        ]
        assert [next_only.wait_for_next("ACK", timeout=0).text for _ in range(3)] == [
            "ACK 1",
            "ACK 2",
            "ACK 3",
        ]
        assert transitions.wait_for_appearance("ACK", timeout=0).text == "ACK 3"
        term.finish()
        list(seen)
        with pytest.raises(EndOfStream):
            seen.wait_for("ACK", timeout=0)


def _show(term: vt.Terminal, text: str) -> vt.Frame:
    """Replace the one visible line, publish it and return the frame."""
    term.feed(b"\r\x1b[K" + text.encode())
    return term.frame


def test_failed_wait_gives_back_only_its_newest_publication() -> None:
    """A timeout, a raising predicate or the end of the stream keeps the frame shown."""
    term = vt.Terminal(rows=1, cols=8)
    with term.observe() as seen:
        _show(term, "A")
        _show(term, "B")
        newest = _show(term, "C")
        with pytest.raises(WaitTimeout) as timed_out:
            seen.wait_for("never", timeout=0)
        assert timed_out.value.frame is newest
        for older in ("A", "B"):
            with pytest.raises(WaitTimeout):
                seen.wait_for(older, timeout=0)
        assert seen.wait_for("C", timeout=0) is newest

        def broken(frame: vt.Frame) -> bool:
            if frame.text == "E":
                raise LookupError
            return False

        _show(term, "D")
        shown = _show(term, "E")
        later = _show(term, "F")
        with pytest.raises(LookupError):
            seen.wait_for(broken, timeout=0)
        assert seen.wait_for("E", timeout=0) is shown
        assert seen.wait_for("F", timeout=0) is later
        with pytest.raises(WaitTimeout):
            seen.wait_for("F", timeout=0)
        _show(term, "G")
        final = _show(term, "H")
        term.finish()
        with pytest.raises(EndOfStream):
            seen.wait_for("never", timeout=0)
        with pytest.raises(EndOfStream):
            seen.wait_for("G", timeout=0)
        assert seen.wait_for("H", timeout=0) is final
        with pytest.raises(EndOfStream):
            seen.wait_for("H", timeout=0)


def test_failed_wait_keeps_the_state_an_appearance_wait_compares_against() -> None:
    """The publication before the one given back is the baseline of the next wait."""
    term = vt.Terminal(rows=1, cols=8)
    with term.observe() as seen:
        _show(term, "X")
        _show(term, "x")
        newest = _show(term, "X")
        with pytest.raises(WaitTimeout):
            seen.wait_for("never", timeout=0)
        assert seen.wait_for_appearance("X", timeout=0) is newest
        with pytest.raises(WaitTimeout):
            seen.wait_for_appearance("X", timeout=0)

    term = vt.Terminal(rows=1, cols=8)
    term.feed(b"X")
    with term.observe() as shown:
        _show(term, "X1")
        _show(term, "X2")
        for _ in range(2):
            with pytest.raises(WaitTimeout):
                shown.wait_for_appearance("X", timeout=0)


def test_wait_may_read_more_publications_than_the_observer_holds() -> None:
    """A match is not limited by capacity, and a long wait keeps no more than that."""
    term = vt.Terminal(rows=1, cols=8)
    theme = vt.Theme(foreground=(31, 41, 59))
    first = weakref.ref(theme)
    with term.observe(capacity=2) as seen:
        term.set_theme(theme)
        term.set_theme(vt.Theme())
        del theme
        letters = iter(string.ascii_lowercase * 4)

        def last(frame: vt.Frame) -> bool:
            if frame.revision.serial > 90:
                gc.collect()
                assert first() is None
            if (letter := next(letters, None)) is not None:
                term.feed(letter.encode())
            return frame.revision.serial >= 100

        assert seen.wait_for_next(last, timeout=0).revision.serial >= 100
        with pytest.raises(WaitTimeout):
            seen.wait_for("never", timeout=0)


def test_closing_an_observer_during_a_wait_does_not_refill_it() -> None:
    """A wait that ends because its observer closed gives nothing back."""
    term = vt.Terminal(rows=1, cols=8)
    with term.observe() as seen:
        term.feed(b"A")
        term.feed(b"B")

        def closer(frame: vt.Frame) -> bool:
            seen.close()
            return False

        with pytest.raises(EndOfStream):
            seen.wait_for(closer, timeout=0)
        with pytest.raises(EndOfStream):
            seen.wait_for("A", timeout=0)


@pytest.mark.parametrize(
    ("history", "limit"), [(0, {}), (2000, {}), (0, {"capacity": 1})]
)
def test_a_retry_loop_of_instant_waits_never_ends_its_observer(
    history: int, limit: dict[str, int]
) -> None:
    """Polling with a zero timeout leaves one publication behind, however long."""
    term = vt.Terminal(rows=4, cols=40)
    term.feed(b"".join(b"line %d\r\n" % n for n in range(4 + history)))
    with term.observe(**limit) as seen:
        for n in range(500):
            term.feed(b"tick %d\r\n" % n)
            with pytest.raises(WaitTimeout):
                seen.wait_for("never", timeout=0)
        assert seen.wait_for("tick 499", timeout=0) is term.frame


def test_publications_that_share_scrollback_are_charged_for_it_once() -> None:
    """Sixty queued publications over a full scrollback fit the default budget."""
    term = vt.Terminal(rows=24, cols=80)
    term.feed(b"".join(b"line %d\r\n" % n for n in range(2024)))
    assert len(term.frame.history) == 2000
    with term.observe() as seen:
        for n in range(60):
            term.feed(b"tick %d\r\n" % n)
        assert seen.wait_for("tick 59", timeout=0) is term.frame

    wide = vt.Terminal(rows=24, cols=250)
    wide.feed(b"".join(b"line %d\r\n" % n for n in range(2200)))
    with wide.observe() as seen:
        wide.feed(b"READY\r\n")
        assert seen.wait_for("READY", timeout=0) is wide.frame


def test_a_budget_still_ends_an_observer_when_new_content_exceeds_it() -> None:
    """A publication pays for its own viewport, so a budget of three holds three."""
    term = vt.Terminal(rows=24, cols=80)

    def repaint(n: int) -> vt.Frame:
        term.feed(b"\x1b[H" + b"".join(b"%-80d" % n for _ in range(24)))
        return term.frame

    one = frame_bytes(repaint(0))
    with term.observe(max_bytes=3 * one) as seen:
        for n in range(1, 4):
            assert frame_bytes(repaint(n)) == one
        assert seen.wait_for("3", timeout=0).text.startswith("3")
        for n in range(4, 8):
            repaint(n)
        with pytest.raises(ObservationGap) as gap:
            seen.wait_for("never", timeout=0)
        assert gap.value.reason == "observer publication budget exceeded"


def test_observer_timeout_reports_the_live_parser_after_an_incomplete_csi() -> None:
    """Parser progress can precede publication of the next visible cell."""
    from libvt.errors import WaitTimeout

    term = vt.Terminal(rows=1, cols=5)
    with term.observe() as seen:
        term.feed(b"\x1b[")
        with pytest.raises(WaitTimeout) as stalled:
            seen.wait_for("absent", timeout=0)
        assert stalled.value.parser_state == term.parser_state == "csi"
        assert stalled.value.frame is seen.initial


def test_exact_continuation_and_fork(tmp_path: pathlib.Path) -> None:
    """Fork immediately or set an adequate budget for a portable partial sequence."""
    term = vt.Terminal(
        rows=1,
        cols=5,
        config=vt.Config(
            limits=dataclasses.replace(vt.Limits(), max_continuation_bytes=0)
        ),
    )
    term.feed(b"\xe7")
    with pytest.raises(CheckpointError):
        term.checkpoint()
    clone = term.fork()
    clone.feed(b"\x95\x8c")
    assert clone.frame.text == "界"
    config = vt.Config(
        limits=dataclasses.replace(vt.Limits(), max_continuation_bytes=16)
    )
    term = vt.Terminal(config=config)
    term.feed(b"\x1b[3")
    path = tmp_path / "cursor.vtc"
    checkpoint = term.checkpoint()
    checkpoint.save(path)
    restored = vt.Terminal.resume(type(checkpoint).load(path, limits=config.limits))
    restored.feed(b"1mA")
    assert restored.frame[0, 0].style.fg == vt.style.AnsiColor.RED


def test_named_working_buffers_preserve_primary_history() -> None:
    """An inactive viewport and its archive remain available across a screen switch."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed(b"one\r\ntwo\r\nthree\x1b[?1049hscreen\r\nA\r\nB")
    assert term.frame.retained.lines == ("A", "B")
    primary = term.working_frame(buffer="primary")
    assert primary.lines == ("two", "three")
    assert tuple(row.text for row in primary.history) == ("one",)
    term.feed(b"\x1b[?1047l")
    assert term.working_frame(buffer="alternate").lines == ("", "")
    term.feed(b"\x1b[?1049hX\x1bc")
    assert term.frame.lines == ("", "")
    assert term.frame.retained.lines == ("one", "", "")
    assert term.working_frame(buffer="alternate").text == ""
    term.reset()
    assert term.frame.history == ()
    assert primary.retained.lines == ("one", "two", "three")


@pytest.mark.parametrize("operation", [b"L", b"M"])
def test_line_edit_returns_cursor_to_left_margin(operation: bytes) -> None:
    """A row edit inside partial margins returns to the left margin."""
    term = vt.Terminal(rows=4, cols=8)
    term.feed(b"\x1b[?69h\x1b[2;7s\x1b[2;3r\x1b[2;4H\x1b[" + operation)
    assert term.frame.cursor is not None
    assert term.frame.cursor.position == (1, 1)


def test_primary_reflow_retains_output_below_a_home_positioned_cursor() -> None:
    """Narrowing a screen keeps the guest's last line in retained output."""
    term = vt.Terminal(rows=3, cols=6, config=vt.Config(scrollback=24))
    term.feed(b"alpha\r\nbeta\r\nEND\x1b[H")
    initial = term.frame
    for width in (3, 1, 3, 6):
        term.resize(rows=3, cols=width)
        picture = term.frame
        text = "".join(row.text for row in (*picture.history, *picture.grid))
        assert text == "alphabetaEND"
    assert initial.lines == ("alpha", "beta", "END")


def test_wide_glyph_reflows_through_a_one_column_primary() -> None:
    """Widening restores the cells and the bookmark of a clipped glyph."""
    from libvt.observation import Visible

    term = vt.Terminal(rows=2, cols=2, config=vt.Config(scrollback=0))
    term.feed_text("\x1b[1;35m\x1b]8;;https://example.org/wide\x1b\\界")
    before = term.frame
    view = term.open_view()
    saved = view.bookmark(view.frame.find("界")[0])

    term.resize(rows=2, cols=1, reflow=True)
    narrow = term.frame
    assert narrow.cols == 1
    assert all(row[0].width == 1 and "\ufffd" not in row[0].text for row in narrow.grid)
    term.resize(rows=3, cols=1, reflow=True)
    term.resize(rows=2, cols=2, reflow=True)

    after = term.frame
    assert after[0, 0].text == before[0, 0].text == "界"
    assert after.grid == before.grid and after.cursor == before.cursor
    assert view.locate(saved) == Visible(vt.frame.Position(0, 0))
    assert narrow.cols == 1 and before[0, 1].role == "continuation"


def test_pending_wrap_at_one_column_retains_the_wide_glyph() -> None:
    """Autowrap keeps the clipped glyph to the left of the new text."""
    term = vt.Terminal(rows=2, cols=2, config=vt.Config(scrollback=0))
    term.feed_text("界")
    term.resize(rows=2, cols=1, reflow=True)
    term.feed(b"!")
    assert term.frame[0].wrapped

    term.resize(rows=2, cols=3, reflow=True)
    assert term.frame.lines == ("界!", "")


def test_checkpoint_restores_a_wide_glyph_archived_at_one_column(
    tmp_path: pathlib.Path,
) -> None:
    """A collapsed glyph follows its archived row until that row is evicted."""
    from libvt.recording import Checkpoint

    term = vt.Terminal(rows=2, cols=2, config=vt.Config(scrollback=2))
    term.feed_text("界\r\nA")
    term.resize(rows=2, cols=1, reflow=True)
    term.feed(b"\r\nB")
    assert term.frame.history and all(len(row) == 1 for row in term.frame.history)

    path = tmp_path / "narrow.libvt"
    term.checkpoint().save(path)
    restored = Checkpoint.load(path).restore()
    restored.resize(rows=2, cols=2, reflow=True)
    assert restored.frame.history[0].text == "界"

    term.feed(b"\r\nC\r\nD")
    term.resize(rows=2, cols=2, reflow=True)
    assert "界" not in term.frame.retained.text


def test_saved_cursor_follows_reflow_on_inactive_primary() -> None:
    """An inactive primary cursor follows the same reflow as its content."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(b"canopy\x1b[?1049haux")
    term.resize(rows=2, cols=8)
    term.feed(b"\x1b[?1049l!")
    assert term.frame.lines == ("canopy!", "")


def test_resized_renderer_rebuilds_at_new_cell_width() -> None:
    """A renderer can rebuild from complete rows after a width change."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(b"canopy")
    before = term.changes_since()
    assert before.frame.lines == ("cano", "py")
    term.resize(rows=2, cols=8)
    change = term.changes_since(before.frame.revision)
    assert change.full_repaint and change.reason == "geometry changed"
    assert change.frame.lines == ("canopy", "")
    assert [len(row) for row in change.frame.grid] == [8, 8]


def test_working_replica_has_its_own_revision_and_cell_rows() -> None:
    """A held redraw updates a working row replica before the next publication."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(b"old")
    published = term.frame
    initial = term.working_frame()
    assert initial.revision != published.revision
    term.feed(BEGIN + b"\rnew")
    current = term.working_frame()
    change = current.row_changes_since(initial)
    assert current.revision != initial.revision
    assert change.dirty_rows == (0,) and change.has_changes
    assert not current.row_changes_since(current).has_changes
    assert current.row_changes_since(published).reason == "foreign revision"
    assert published is term.frame
    history, viewport = list(initial.history), list(initial.grid)
    change.apply_rows(history, viewport)
    assert tuple(viewport) == current.grid


@pytest.mark.parametrize(
    ("scrollback", "output", "scrolled", "added", "evicted"),
    [
        (0, b"\r\nC", 1, 0, 0),
        (1, b"\r\nC\r\nD", 2, 1, 1),
        (2, b"\r\nC\x1b[3J", 1, 0, 1),
    ],
    ids=["disabled", "rotated", "cleared"],
)
def test_renderer_scroll_is_independent_of_retained_history(
    scrollback: int, output: bytes, scrolled: int, added: int, evicted: int
) -> None:
    """Moving rows on screen and keeping rows in history are separate operations."""
    term = vt.Terminal(rows=3, cols=5, config=vt.Config(scrollback=scrollback))
    term.feed(b"past\r\none\r\nA\r\nB")
    before = term.frame
    term.feed(output)
    delta = term.changes_since(before.revision)
    assert not delta.full_repaint
    assert (delta.history_added, delta.history_evicted) == (added, evicted)
    assert (
        delta.scroll_rows
        == term.frame.scrolled_total - before.scrolled_total
        == scrolled
    )
    replica = term.frame.row_changes_since(before)
    assert replica.scroll_rows == scrolled
    assert (len(replica.new_history), replica.history_evicted) == (added, evicted)
    history, viewport = list(before.history), list(before.grid)
    replica.apply_rows(history, viewport)
    assert tuple(history) == term.frame.history
    assert tuple(viewport) == term.frame.grid


def test_row_replica_keeps_cursor_damage_separate_and_reports_evicted_history() -> None:
    """Cell replicas scroll retained rows or rebuild after unobservable history loss."""
    term = vt.Terminal(rows=2, cols=6, config=vt.Config(scrollback=1))
    term.feed(b"one\r\ntwo")
    first = term.frame
    term.feed(b"\x1b[1;3H")
    moved = term.frame
    assert moved.row_changes_since(first).dirty_rows == ()
    assert term.changes_since(first.revision).spans
    term.feed(b"\x1b[2;1H\r\nthree")
    second = term.frame
    step = second.row_changes_since(moved)
    assert step.dirty_rows == (1,) and tuple(r.text for r in step.new_history) == (
        "one",
    )
    history, viewport = list(moved.history), list(moved.grid)
    step.apply_rows(history, viewport)
    assert tuple(history) == second.history and tuple(viewport) == second.grid
    term.feed(b"\r\nfour\r\nfive")
    recent = term.frame
    lost = recent.row_changes_since(second)
    assert lost.full_rebuild and lost.reason == "history evicted"
    lost.apply_rows(history, viewport)
    assert tuple(history) == recent.history and tuple(viewport) == recent.grid


def test_erasing_wide_wrap_repairs_retained_boundary() -> None:
    """Erasing either edge of a wrapped wide glyph repairs both physical rows."""
    term = vt.Terminal(rows=2, cols=5)
    term.feed_text("ABCD界x\r\nok")
    old = term.frame
    assert old.history[-1][-1].role == "spacer"
    term.feed(b"\x1b[1;2H\x1b[K")
    assert term.frame.lines == ("", "ok")
    assert not any(cell.written for cell in term.frame[0])
    assert not term.frame.history[-1].wrapped
    assert old.history[-1].wrapped and old[0, 0].text == "界"
    term.resize(rows=2, cols=10)
    assert term.frame.history[-1].text == "ABCD"
    assert term.frame.lines == ("", "ok")


def test_selective_erase_retains_wrapped_protected_wide_glyph() -> None:
    """A protected glyph crossing a physical row boundary keeps its full footprint."""
    term = vt.Terminal(rows=3, cols=5)
    term.feed_text('1234\x1b[1"q界\x1b[0"qxyz\x1b[?2J')
    assert term.frame[0].wrapped and term.frame[0, 4].role == "normal"
    assert term.frame[1, 0].text == "界" and term.frame[1, 1].protected
    term.reset()
    term.feed_text("1234界xyz")
    term.feed(b"\x1b[1;5H\x1b[1J")
    assert not term.frame[0].wrapped and term.frame[1, 0].text == " "


def test_lr_margin_home_and_erase_to_history() -> None:
    """Margin selection homes under DECOM and an explicit ED 22 archives text."""
    term = vt.Terminal(rows=3, cols=8)
    term.feed(b"\x1b[?69h\x1b[2;6s")
    assert term.frame.cursor is not None and term.frame.cursor.position == (0, 0)
    term.feed(b"\x1b[?6h\x1b[2;3r")
    assert term.frame.cursor is not None and term.frame.cursor.position == (1, 1)
    term.feed(b"\x1b[?69l\x1b[?6l\x1b[r\x1b[Hone\r\ntwo\x1b[22J")
    assert tuple(row.text for row in term.frame.history) == ("one", "two")
    assert term.frame.lines == ("", "", "")


def test_height_growth_preserves_archive_and_viewport_anchor() -> None:
    """A physical resize archives only the rows needed to keep the cursor visible."""
    term = vt.Terminal(rows=3, cols=5)
    term.feed(b"first\r\nother\r\nthird")
    term.resize(rows=1, cols=3, reflow=False)
    term.resize(rows=4, cols=8, reflow=False)
    assert [r.text for r in term.frame.history] == ["fir", "oth"]
    assert term.frame.lines == ("thi", "", "", "")
    assert term.frame.cursor is not None and term.frame.cursor.position == (0, 2)
    assert not term.frame.cursor.pending_wrap
    term = vt.Terminal(rows=3, cols=6)
    term.feed_text("aaa界\r\nB\r\nC\r\nD")
    term.resize(rows=3, cols=4, reflow=False)
    assert [r.text for r in term.frame.history] == ["aaa界"]


def test_scroll_margins_and_edit_footprints() -> None:
    """Scrolling a top-aligned band archives the first row and repairs its wrap."""
    term = vt.Terminal(rows=4, cols=5)
    term.feed(b"first\r\nnext\r\nstop\x1b[1;2r\x1b[S")
    assert [r.text for r in term.frame.history] == ["first"]
    assert term.frame.lines == ("next", "", "stop", "")
    term.reset()
    term = vt.Terminal(rows=3, cols=8)
    term.feed_text("日月水\x1b[1;2H\x1b[2P")
    assert term.frame[0].text == "  水"
    term.reset()
    term.feed_text("abc\x1b[32m界日")
    assert term.frame[0, 4].role == "continuation"


def test_print_onto_wide_glyph_or_wrap_spacer() -> None:
    """A narrow overwrite preserves retired cells' pen and severs a wrap spacer."""
    term = vt.Terminal(rows=3, cols=5)
    term.feed_text("\x1b[31;44m界Z\x1b[0m\rA")
    assert term.frame.lines[0] == "A Z"
    assert term.frame[0, 1].style == term.frame[0, 2].style
    term.reset()
    term.feed_text("abcd界next\x1b[1;5HX")
    assert term.frame[0].text == "abcdX" and not term.frame[0].wrapped
    assert term.frame[1, 0].text == term.frame[1, 1].text == " "
    term.reset()
    term.feed_text("界\x1b[?69h\x1b[2;4s\x1b[1;2H\x1b[M")
    assert term.frame[0].text == ""


def test_bookmarks_follow_the_selected_grapheme_across_reflow_and_edits() -> None:
    """Repeated search text keeps each hit's own identity through reflow and editing."""
    from libvt.observation import Expired, Offscreen, Visible

    term = vt.Terminal(rows=3, cols=8, config=vt.Config(scrollback=2))
    term.feed_text("aa界bb界")
    view = term.open_view()
    left, right = [view.bookmark(hit) for hit in view.frame.find("界")]
    term.resize(rows=3, cols=4)
    assert view.locate(left) == Visible(vt.frame.Position(0, 2))
    assert view.locate(right) == Visible(vt.frame.Position(1, 2))
    term.feed(b"\x1b[1;3HX")
    assert view.locate(left) == Expired()
    term.feed(b"\x1b[2;1H\x1b[P")
    assert view.locate(right) == Visible(vt.frame.Position(1, 1))
    term.feed(b"\r\n1\r\n2\r\n3")
    assert view.locate(right) == Offscreen()
    view.scroll(2)
    assert view.locate(right) == Visible(vt.frame.Position(1, 1))
    view.scroll_down(2)
    assert view.locate(right) == Offscreen()
    view.scroll_up(2)
    assert view.locate(right) == Visible(vt.frame.Position(1, 1))
    with pytest.raises(ValueError, match="nonnegative"):
        view.scroll_up(-1)
    with pytest.raises(ValueError, match="nonnegative"):
        view.scroll_down(-1)
    term.feed(b"\r\n4\r\n5")
    assert view.locate(right) == Expired()


def test_consumer_overscan_selection_and_paint_revisions_are_independent() -> None:
    """A scrolled renderer prefetches adjacent rows and paints its own highlight."""
    from libvt.frame import Position, Span

    term = vt.Terminal(rows=2, cols=5, config=vt.Config(scrollback=5))
    term.feed_text("old\r\nA界B\r\nlast\r\nnext")
    reader = term.open_view(overscan=1)
    live = term.open_view()
    reader.scroll(1)
    before, after = reader.overscan_rows
    assert [row.text for row in before] == ["old"]
    assert [row.text for row in after] == ["next"]
    assert live.overscan_rows == ((), ())
    base, live_base = reader.frame.revision, live.frame.revision
    reader.select(Position(1, 2), Position(0, 2))
    assert reader.selected_text == "界B\nla" and live.selected_text == ""
    assert reader.selection == (Span(0, 1, 5), Span(1, 0, 2))
    assert reader.changes_since(base).spans == reader.selection
    marked = reader.frame.revision
    assert not reader.changes_since(marked).spans
    assert not live.changes_since(live_base).spans
    reader.follow()
    assert reader.selected_text == "界B\nla" and reader.selection == (Span(0, 0, 2),)
    reader.clear_selection()
    assert reader.selected_text == "" and live.frame.revision == live_base
    reader.scroll(1)
    assert not reader.changes_since(base).spans
    with pytest.raises(ValueError, match="overscan"):
        reader.overscan = -1
    with pytest.raises(IndexError):
        reader.select(Position(2, 0), Position(0, 0))


def test_selection_includes_the_wide_glyph_completed_by_a_wrap_spacer() -> None:
    """Either half of a wide glyph selects the same text in either direction."""
    from libvt.frame import Position, Span

    term = vt.Terminal(rows=2, cols=3)
    term.feed_text("A界\x1b[3G字")
    assert term.frame[0, 1].width == 2 and term.frame[0, 2].role == "spacer"
    view = term.open_view()
    for start, end in ((2, 3), (3, 2), (1, 2), (2, 1)):
        view.select(Position(0, start), Position(0, end))
        assert view.selection == (Span(0, 1, 3),)
        assert view.selected_text == "界"


def test_selection_keeps_interior_blanks_at_a_soft_wrap() -> None:
    """An erased gap between retained glyphs remains part of the logical line."""
    from libvt.frame import Position

    term = vt.Terminal(rows=2, cols=5)
    term.feed(b'\x1b[1"qA\x1b[0"qBCDEZ\x1b[H\x1b[?K')
    view = term.open_view()
    view.select(Position(0, 0), Position(1, 1))
    assert view.selected_text == term.frame.logical_text == "A    Z"
    term.reset()
    term.feed(b"A \r\nZ")
    view.select(Position(0, 0), Position(1, 1))
    assert view.selected_text == "A \nZ"


def test_selected_content_tracks_reflow_soft_wrap_and_expiry() -> None:
    """Selection endpoints retain grapheme identity until a replacement or eviction."""
    from libvt.frame import Position, Span

    term = vt.Terminal(rows=3, cols=5, config=vt.Config(scrollback=1))
    term.feed_text("ab界cdef")
    reader = term.open_view(overscan=99)
    reader.select(Position(0, 3), Position(0, 3))
    assert reader.selection == () and reader.selected_text == ""
    reader.select(Position(0, 2), Position(0, 3))
    assert reader.selection == (Span(0, 2, 4),) and reader.selected_text == "界"
    reader.select(Position(0, 5), Position(1, 0))
    assert reader.selection == () and reader.selected_text == ""
    reader.select(Position(0, 3), Position(1, 2))
    assert reader.selected_text == "界cde"
    term.resize(rows=3, cols=4)
    assert reader.selected_text == "界cde"
    assert reader.selection == (Span(0, 2, 4), Span(1, 0, 3))
    term.feed(b"\x1b[?1049hALT")
    assert reader.selected_text == "" and reader.selection == ()
    term.feed(b"\x1b[?1049l")
    assert reader.selected_text == "界cde"
    term.feed(b"\r\n1\r\n2\r\n3\r\n4")
    assert reader.selected_text == "" and reader.selection == ()


def test_search_preserves_interior_gaps_and_literal_breaks() -> None:
    """A cursor movement and literal spaces put the next word in the same place."""
    from libvt.frame import Span

    term = vt.Terminal(rows=3, cols=8)
    term.feed(b"A\x1b[1;5HB \r\nC")
    hits = term.frame.find("A   B ")
    assert len(hits) == 1 and hits[0].spans == (Span(0, 0, 6),)
    assert not term.frame.find("AB ")
    typed = vt.Terminal(rows=1, cols=8)
    typed.feed(b"A   B ")
    assert typed.frame.find("A   B ")[0].spans == hits[0].spans
    assert term.frame.find("B \nC")[0].spans == (Span(0, 4, 6), Span(1, 0, 1))
    assert term.frame.find("\n")[0].spans == (Span(0, 6, 6),)
    term = vt.Terminal(rows=2, cols=3)
    term.feed(b"ABCD")
    assert term.frame.find("CD")
    assert not term.frame.find("CD", across_wraps=False)
    assert not term.frame.find("\x00", across_wraps=False)


def test_cropped_wide_blanks_keep_their_physical_style_and_link() -> None:
    """A cut through either side of a wide glyph preserves its physical pen."""
    from libvt.testing import golden

    term = vt.Terminal(rows=2, cols=6)
    term.feed_text(
        "\x1b]8;;https://example.test/\x1b\\\x1b[32m界\x1b[31mAB語\x1b]8;;\x1b\\C"
    )
    crop = term.frame[:, 1:5]
    for target, original in (
        (crop[0, 0], term.frame[0, 1]),
        (crop[0, 3], term.frame[0, 4]),
    ):
        assert (target.text, target.width) == (" ", 1)
        assert target.style == original.style
        assert target.hyperlink == original.hyperlink
    assert term.frame[:, :][0].wrapped
    assert not crop[0].wrapped
    assert "↪" in golden(term.frame[:, :]).serialize()


def test_bookmarks_see_only_published_inactive_buffer_retention() -> None:
    """A saved screen stays offscreen until it is restored or cleared."""
    from libvt.observation import Expired, Offscreen, Visible

    term = vt.Terminal(rows=2, cols=6)
    term.feed(b"base")
    view = term.open_view()
    primary = view.bookmark(view.frame.find("base")[0])
    term.feed(b"\x1b[?47hflash")
    alternate = view.bookmark(view.frame.find("flash")[0])
    assert view.locate(primary) == Offscreen()
    term.feed(b"\x1b[?47l")
    assert view.locate(primary) == Visible(vt.frame.Position(0, 0))
    assert view.locate(alternate) == Offscreen()
    term.feed(BEGIN + b"\x1b[?47h\r\x1b[2K\x1b[?47l")
    assert view.locate(alternate) == Offscreen()
    term.feed(END)
    assert view.locate(alternate) == Expired()
    assert view.locate(primary) == Visible(vt.frame.Position(0, 0))


@pytest.mark.parametrize(
    ("cols", "prefix"),
    [
        (3, "ABC"),
        (3, "AB "),
        (1, "A"),
        (4, "ab日"),
        (4, "abc日"),
        (2, "a日"),
        (4, "abc日月"),
    ],
)
def test_painted_frame_retains_wrap_and_cursor(cols: int, prefix: str) -> None:
    """Continuing a painted right-edge cursor wraps the same stored glyph."""
    live = vt.Terminal(rows=3, cols=cols)
    live.feed_text(prefix)
    frozen = live.frame
    replay = vt.Terminal(rows=frozen.rows, cols=frozen.cols)
    replay.feed(frozen.to_vt())
    assert replay.frame.grid == frozen.grid
    assert replay.frame.cursor == frozen.cursor
    live.feed(b"D")
    replay.feed(b"D")
    assert (
        replay.frame.grid == live.frame.grid
        and replay.frame.cursor == live.frame.cursor
    )


def test_frame_exports_captured_appearance_and_qualified_links() -> None:
    """Paint styled erasure, links and the cursor without replaying host requests."""
    import dataclasses
    from html.parser import HTMLParser

    class Tags(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.opened: list[tuple[str, dict[str, str | None]]] = []

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            self.opened.append((tag, dict(attrs)))

    source = vt.Terminal(rows=3, cols=14)
    source.feed_text(
        "\x1b]4;1;#112233\a\x1b]11;#171819\a\x1b]12;#abcdef\a"
        "\x1b[31;42;4:3;58:2::5:6:7;9;53mHI\x1b[K\r\n"
        "\x1b[0m\x1b]8;id=job;https://example.test/a?c=1&d=2\a<x>\x1b]8;;\a "
        "\x1b]8;;private:ticket\aN\x1b]8;;\a\x1b[6 q\x1b[6n\a"
    )
    frozen = source.frame
    source.set_theme(dataclasses.replace(vt.Theme(), foreground=(9, 8, 7)))
    replay_events = []
    replay = vt.Terminal(rows=3, cols=14, on_event=replay_events.append)
    replay.feed(frozen.to_vt())
    assert replay.frame.lines == frozen.lines
    assert replay.frame[0, 13] == frozen[0, 13] and not replay.frame[0, 13].written
    assert replay.frame[1, 0].hyperlink == frozen[1, 0].hyperlink
    assert replay.frame.cursor == frozen.cursor
    assert replay.frame.appearance.colors(
        replay.frame[0, 0]
    ) == frozen.appearance.colors(frozen[0, 0])
    assert replay.take_replies() == b""
    assert not any(
        isinstance(
            event,
            (
                vt.events.Bell,
                vt.events.TitleChanged,
                vt.events.Notification,
                vt.events.ClipboardRead,
                vt.events.Passthrough,
            ),
        )
        for event in replay_events
    )
    reverse = vt.Terminal(rows=1, cols=3)
    reverse.feed(b"\x1b[?5h\x1b[31mR\x1b[0;7mV")
    appearance = reverse.frame.appearance
    assert appearance.colors(reverse.frame[0, 0]) == (
        appearance.theme.palette[1],
        appearance.theme.foreground,
    )
    assert appearance.colors(reverse.frame[0, 1]) == (
        appearance.theme.foreground,
        appearance.theme.background,
    )
    tags = Tags()
    fragment = frozen.to_html()
    tags.feed(fragment)
    links = [attrs["href"] for tag, attrs in tags.opened if tag == "a"]
    assert links == ["https://example.test/a?c=1&d=2"]
    assert "&lt;x&gt;" in fragment and "private:ticket" not in fragment
    assert "text-decoration-style:wavy" in fragment
    assert "text-decoration-color:rgb(5,6,7)" in fragment
    assert "line-through" in fragment and "overline" in fragment
    assert any(a.get("data-cursor-shape") == "bar" for _, a in tags.opened)


@pytest.mark.parametrize(
    ("cols", "wire"),
    [
        (3, '\x1b[?2027l\x1b[1"q🇺\x1b[0"q🇬Z\x1b[?2027h'),
        (4, '\x1b[?2027h\x1b[1"q🇺🇬\x1b[0"q🇨Z\x1b[?2027l'),
        (2, '\x1b[?2027l\x1b[1"q✈️\x1b[0"qZ\x1b[?2027h'),
        (3, '\x1b[?2027h\x1b[1"qA✈️\x1b[?2027l'),
        (2, "\x1b[?2027lA🇺\x1b[?2027h🇺🇬"),
    ],
)
def test_frame_paints_stored_widths_and_protection(cols: int, wire: str) -> None:
    """Cells retain the widths recorded before the application's last mode change."""
    live = vt.Terminal(rows=3, cols=cols)
    live.feed_text(wire)
    replay = vt.Terminal(rows=3, cols=cols)
    replay.feed(live.frame.to_vt())
    assert (
        replay.frame.cursor == live.frame.cursor
        and replay.frame.grid == live.frame.grid
    )
    for term in (live, replay):
        term.feed(b"\r\x1b[?2K")
    assert replay.frame.grid == live.frame.grid


@pytest.mark.parametrize(
    "wire",
    [
        b"ABCD\x1b[42m\x1b[2K",
        b"ABCD",
        "ab\x1b[31m界".encode(),
        b"ABCD\x1b[2d",
        b"\x1b[2;1Hi\x1b[HABCD\x1b[2d",
    ],
    ids=["erased", "written", "wide", "next-row", "over-text"],
)
def test_frame_paints_tmux_pending_wrap(wire: bytes) -> None:
    """An exported pane keeps its phantom column, colors and unwritten extent."""
    from libvt.contrib import tmux

    config = vt.Config(profile=tmux.PROFILE)
    live = vt.Terminal(rows=2, cols=4, config=config)
    live.feed(wire)
    assert live.frame.cursor is not None and live.frame.cursor.pending_wrap
    for frame in (live.frame, live.checkpoint().restore().frame):
        replay = vt.Terminal(rows=2, cols=4, config=config)
        replay.feed(frame.to_vt())
        assert replay.frame.cursor == live.frame.cursor
        assert replay.frame.grid == live.frame.grid


def test_physical_cell_lookup_keeps_gaps_clusters_and_retained_coordinates() -> None:
    """A retained view locates physical blanks and excludes partial graphemes."""
    import copy
    import pickle

    term = vt.Terminal(rows=2, cols=12)
    term.feed("\x1b[3G界界界e\u0301\r\n\x1b[44m\x1b[K".encode())
    frame = term.frame
    blanks = frame.find_cells(" ")
    assert [(s.row, s.start, s.stop) for s in blanks] == [(0, 0, 1), (0, 1, 2)]
    hits = frame.find_cells("界界")
    assert [(h.row, h.start, h.stop) for h in hits] == [(0, 2, 6), (0, 4, 8)]
    first = hits[0]
    assert isinstance(first, vt.frame.Span) and hash(copy.deepcopy(first)) == hash(
        first
    )
    assert pickle.loads(pickle.dumps(first)) == first
    assert frame[first.row, first.start : first.stop].text == "界界"
    assert frame.find_cells("e") == () and frame.find_cells("\u0301") == ()
    assert frame[0:1, 3:].find_cells("界界")[0].start == 1
    assert frame.find_cells("  界")[0].start == 0
    assert frame.find("  界")[0].spans == (vt.frame.Span(0, 0, 4),)
    term.feed(b"\x1b[2J")
    assert not term.frame.find_cells("界界") and frame.find_cells("界界") == hits
    for needle in ("", "\r", "\n"):
        with pytest.raises(ValueError, match="nonempty"):
            frame.find_cells(needle)
    with pytest.raises(TypeError, match="text must be str"):
        frame.find_cells(b"Go")  # ty: ignore[invalid-argument-type]


def test_ascii_row_runs_match_scalar_writes_at_terminal_boundaries() -> None:
    """Bulk ASCII preserves partial wide cells, cluster joins and saved revisions."""
    for prefix in (
        b"",
        b"\x1b[1;4;31m\x1b]8;;https://example.org\x1b\\",
        b'\x1b[1"q',
        "A界界".encode() + b"\r\x1b[C",
        "\u0600".encode(),
        b"\x1b[?69h\x1b[2;6s\x1b[2;3H",
        b"\x1b[?1049h\x1b[?7l",
        b"\x1b[4h",
        b"\x1b(0",
    ):
        batched = vt.Terminal(rows=3, cols=8)
        scalar = vt.Terminal(rows=3, cols=8)
        for term in batched, scalar:
            term.feed(prefix)
        for payload in (
            b"#Mix abcdeFG",
            b"\x1b[3D",
            b"bcde",
            b"\x1b[2b",
            "́界".encode(),
        ):
            prior = batched.frame
            retained = prior.lines
            batched.feed(payload)
            for value in payload:
                scalar.feed(bytes([value]))
            assert prior.lines == retained
            assert batched.frame.grid == scalar.frame.grid
            assert batched.frame.history == scalar.frame.history
            assert batched.frame.cursor == scalar.frame.cursor
            assert [c._origin for r in batched.frame.grid for c in r] == [
                c._origin for r in scalar.frame.grid for c in r
            ]


def test_absolute_rows_survive_eviction_reflow_and_view_scrolling() -> None:
    """Resolve coordinates against the retained history of the selected publication."""
    t = vt.Terminal(rows=2, cols=10, config=vt.Config(scrollback=2))
    t.feed(b"0123456789\r\nabcdefghij")
    original = t.frame
    t.resize(rows=2, cols=2)
    f = t.frame
    assert (f.scrolled_total, f.evicted_total) == (8, 6)
    assert f.at_abs(6).text == "cd"
    assert f.viewport_row(6) is None and f.viewport_row(8) == 0
    with pytest.raises(IndexError):
        f.at_abs(5)
    with pytest.raises(TypeError):
        f.at_abs(True)
    with pytest.raises(TypeError):
        f.viewport_row(False)
    assert original.at_abs(0).text == "0123456789"
    view = t.open_view()
    view.scroll(1)
    scrolled = view.frame
    assert scrolled.scrolled_total == 7 and scrolled.evicted_total == 6
    assert scrolled.at_abs(8).text == f.at_abs(8).text
    assert scrolled.viewport_row(8) == 1
    t.resize(rows=2, cols=10)
    assert t.frame.scrolled_total >= f.scrolled_total
    assert t.frame.evicted_total == t.frame.scrolled_total - len(t.frame.history)
    t.feed(b"\x1bc")
    assert t.frame.scrolled_total >= f.scrolled_total
    t.feed(b"\x1b[?1049hA\r\nB\r\nC")
    alt = t.frame
    assert alt.scrolled_total == alt.evicted_total == 0
    assert alt.at_abs(0).text == "B"
    with pytest.raises(IndexError):
        alt.at_abs(-1)


def test_tmux_capture_uses_the_native_absolute_history_origin() -> None:
    """A range of native history keeps its coordinates after import."""
    from libvt.contrib import tmux

    capture = tmux.decode_capture(
        ["H48", "H49", "V0", "V1"],
        rows=4,
        cols=5,
        metadata={"history_size": 50},
        history_lines=2,
    )
    assert not capture.fidelity.exact_cells
    frame = capture.frame
    assert (frame.scrolled_total, frame.evicted_total) == (50, 48)
    assert frame.at_abs(48).text == "H48" and frame.at_abs(50).text == "V0"
    assert frame.lines == ("V0", "V1", "", "")
    alternate = tmux.decode_capture(
        ["- H48", "- H49", "- alt1", "- alt2"],
        rows=2,
        cols=5,
        history_lines=2,
        flagged=True,
        metadata={"history_size": 50, "alternate_on": True},
        saved_primary=tmux.SavedPrimaryCapture(capture=["- kept", "- "]),
    )
    assert alternate.frame.scrolled_total == alternate.frame.evicted_total == 0
    assert alternate.primary and alternate.primary.evicted_total == 48
    assert alternate.primary.at_abs(49).text == "H49"


def test_prompt_marks_keep_absolute_rows_and_a_bounded_snapshot(
    tmp_path: pathlib.Path,
) -> None:
    """Retain prompt positions through scroll, deduplication, and checkpoint restore."""
    from libvt.events import PromptMark

    seen = []
    term = vt.Terminal(
        rows=2, cols=5, config=vt.Config(scrollback=1), on_event=seen.append
    )
    term.feed(
        b"\x1b]133;A\x07\x1b]633;A\x07$ \x1b]633;B\x07in\r\n"
        b"\x1b]133;C\x07ok\r\n\x1b]633;D\x07"
    )
    first = term.frame
    assert [(z.kind.value, z.abs_row, z.col) for z in first.prompt_zones] == [
        ("A", 0, 0),
        ("B", 0, 2),
        ("C", 1, 0),
        ("D", 2, 0),
    ]
    term.feed(b"\x1b]133;D;9\x07")
    assert [e.zone for e in seen if isinstance(e, PromptMark)] == list(
        first.prompt_zones
    )
    assert term.frame.prompt_zones[-1].exit_code == 9
    assert first.prompt_zones[-1].exit_code is None
    branch = vt.Terminal.resume(term.checkpoint())
    branch.feed(b"new\r\n")
    assert branch.frame.prompt_zones == term.frame.prompt_zones
    with pytest.raises(IndexError):
        branch.frame.at_abs(branch.frame.prompt_zones[0].abs_row)
    assert first.at_abs(0).text == "$ in"
    held = term.frame
    term.feed(BEGIN + b"\x1b]133;A\x07")
    assert term.frame is held
    assert len(term.working_frame().prompt_zones) == 5
    term.feed(END)
    assert term.frame.row_changes_since(held).metadata_changed
    assert term.changes_since(held.revision).metadata_changed
    checkpoint = term.checkpoint()
    path = tmp_path / "zones.vtcp"
    checkpoint.save(path)
    recipient = vt.Limits(max_shell_marks=1)
    with pytest.raises(CheckpointError, match="prompt zones"):
        vt.Terminal.resume(checkpoint, limits=recipient)
    with pytest.raises(CheckpointError, match="prompt zones"):
        type(checkpoint).load(path, limits=recipient)
    for limit in (0, 2):
        small = vt.Terminal(
            config=vt.Config(
                limits=dataclasses.replace(vt.Limits(), max_shell_marks=limit)
            )
        )
        small.feed(b"\x1b]133;A\x07\x1b]633;B\x07\x1b]133;C\x07\x1b]633;D;5\x07")
        assert [z.kind.value for z in small.frame.prompt_zones] == (
            ["C", "D"] if limit else []
        )


def test_tmux_flags_retain_primary_and_alternate_prompt_rows() -> None:
    """Store native P and O flags on the corresponding retained rows."""
    from libvt.contrib import tmux

    capture = tmux.decode_capture(
        ["P H0", "P H1", "- V0", "O V1", "- V2", "- V3", "- V4"],
        rows=5,
        cols=4,
        metadata={"history_size": 2},
        scrollback=1,
        flagged=True,
    )
    f = capture.frame
    assert [
        (z.kind.value, z.abs_row, f.viewport_row(z.abs_row), f.at_abs(z.abs_row).text)
        for z in f.prompt_zones
    ] == [("A", 1, None, "H1"), ("C", 3, 1, "V1")]
    alt = tmux.decode_capture(
        ["P H0", "P H1", "O alt", "- end"],
        rows=2,
        cols=5,
        history_lines=2,
        metadata={"history_size": 12, "alternate_on": True},
        scrollback=1,
        flagged=True,
        saved_primary=tmux.SavedPrimaryCapture(capture=["O saved", "- "]),
    )
    assert alt.primary and [
        (z.kind.value, z.abs_row) for z in alt.primary.prompt_zones
    ] == [
        ("A", 11),
        ("C", 12),
    ]
    assert alt.frame.prompt_zones == ()
    assert "O" in alt.line_flags[2]
    tiny = tmux.decode_capture(
        ["P old", "O keep"],
        rows=1,
        cols=4,
        flagged=True,
        metadata={"history_size": 1},
        limits=vt.Limits(max_scrollback_bytes=0),
    ).frame
    assert tiny.history == () and tiny.evicted_total == 1
    assert [z.kind.value for z in tiny.prompt_zones] == ["C"]


def test_prompt_positions_follow_archived_margin_rows_and_reflow() -> None:
    """Keep fixed headers, footers, archived rows, and wrapped prompts addressable."""
    from libvt.contrib import tmux

    terminal = vt.Terminal(
        rows=4, cols=8, config=vt.Config(profile=tmux.PROFILE, scrollback=10)
    )
    old = terminal.frame
    terminal.feed(
        b"\x1b]133;A\x07HDR\r\n\x1b]133;A\x07R1\r\nR2\r\n\x1b]133;A\x07FTR"
        b"\x1b[2;3r\x1b[3;1H\nNEW2"
    )
    frame = terminal.frame
    assert [r.text for r in frame.history] == ["R1"]
    assert [frame.at_abs(z.abs_row).text for z in frame.prompt_zones] == [
        "HDR",
        "R1",
        "FTR",
    ]
    history, view = list(old.history), list(old.grid)
    frame.row_changes_since(old).apply_rows(history, view)
    assert tuple(history) == frame.history and tuple(view) == frame.grid
    terminal.feed(b"\x1b[2;1H\x1b[M")
    assert terminal.frame.history == frame.history
    assert terminal.frame.lines == ("HDR", "NEW2", "", "FTR")
    graphic = vt.Terminal(rows=4, cols=8, config=vt.Config(profile=tmux.PROFILE))
    graphic.feed(
        b"HEADER\r\nR1\r\nR2\r\nFOOTER\x1b[2;3r\x1b[3;1H"
        b'\x1bP0;1;0q"1;1;16;48#0!16~\x1b\\'
    )
    image = graphic.frame.graphics[0]
    assert (image.rect.row, image.rect.rows, image.source_y, image.source_height) == (
        3,
        1,
        32,
        16,
    )
    assert not image.occupies(graphic.frame.scrolled_total, 0)
    wrapped = vt.Terminal(rows=4, cols=8, config=vt.Config(profile=tmux.PROFILE))
    wrapped.feed(b"HEADER\r\n1234567890\r\nFOOTER\x1b[2;3r\x1b[3;1H\n")
    assert not wrapped.frame.history[-1].wrapped
    wrapped.resize(rows=4, cols=16)
    assert wrapped.frame.lines[0] == "HEADER"
    grouped = vt.Terminal(rows=5, cols=4, config=vt.Config(profile=tmux.PROFILE))
    grouped.feed(b"H\r\n123456789\x1b[2;4r\x1b[2S")
    assert [(r.text, r.wrapped) for r in grouped.frame.history] == [
        ("1234", True),
        ("5678", False),
    ]
    generic = vt.Terminal(rows=3, cols=8)
    generic.feed(b"\x1b]133;A\x07rowA\r\nrowB\r\n\x1b]133;A\x07rowC\x1b[1;2r\x1b[S")
    assert [
        generic.frame.at_abs(z.abs_row).text for z in generic.frame.prompt_zones
    ] == ["rowA", "rowC"]
    t = vt.Terminal(rows=4, cols=6)
    t.feed(b"012345$\x1b]133;A\x07 ok\x1b]133;B\x07")
    original = t.frame
    assert [(z.abs_row, z.col) for z in original.prompt_zones] == [(1, 1), (1, 4)]
    t.resize(rows=4, cols=12)
    assert [(z.abs_row, z.col) for z in t.frame.prompt_zones] == [(0, 7), (0, 10)]
    assert [(z.abs_row, z.col) for z in original.prompt_zones] == [(1, 1), (1, 4)]
    t.reset()
    t.feed(b"\x1b[4;1H\x1b]133;A\x07\x1b[H")
    t.resize(rows=2, cols=14)
    assert t.frame.prompt_zones == ()


@pytest.mark.parametrize(
    "wire",
    [
        b"\x1b]2;" + b"t" * 2048 + b"\x07",
        b"\x1b]8;;https://example.test/" + b"x" * 2048 + b"\x07Y",
    ],
    ids=["title", "link"],
)
def test_deep_history_never_discounts_new_metadata(wire: bytes) -> None:
    """Shared history leaves room for a small edit and charges a new link in full."""
    term = vt.Terminal(rows=1, cols=2)
    term.feed(b"x\r\n" * 100)
    with term.observe(max_bytes=512) as reader:
        term.feed(b"A")
        assert reader.wait_for("A", timeout=0) is term.frame
        term.feed(wire)
        with pytest.raises(ObservationGap) as gap:
            next(reader)
        assert gap.value.baseline is term.frame


def test_observer_budget_includes_stored_links_and_reported_metadata() -> None:
    """Enforce receiver limits against variable-length fields outside the grid text."""
    value = b"x" * 2048
    title = b"\x1b]2;" + value + b"\x07"
    linked = b"\x1b]8;;https://example.test/" + value + b"\x07Y\x1b]8;;\x07"
    for wire in (
        title,
        linked,
        b"\x1b]7;file://host/" + value + b"\x07",
        b"\x1b]633;E;" + value + b"\x07",
    ):
        term = vt.Terminal(rows=1, cols=3)
        with (
            term.observe(max_bytes=640) as small,
            term.observe(max_bytes=32768) as full,
        ):
            term.feed(wire)
            with pytest.raises(ObservationGap) as gap:
                next(small)
            assert gap.value.baseline is term.frame
            assert next(full) is term.frame

    term = vt.Terminal(
        rows=1, cols=3, config=vt.Config(limits=vt.Limits(max_scrollback_bytes=640))
    )
    term.feed(linked)
    earlier = term.frame
    term.feed(b"\r\nOK")
    assert term.frame.history == ()
    link = earlier[0, 0].hyperlink
    assert link and link.uri.endswith(value.decode())
    large = vt.Terminal(rows=1, cols=3)
    large.feed(linked + b"\r\nOK")
    assert large.frame.at_abs(0)[0].hyperlink == earlier[0, 0].hyperlink
    with pytest.raises(CheckpointError, match="scrollback"):
        vt.Terminal.resume(
            large.checkpoint(), limits=vt.Limits(max_scrollback_bytes=640)
        )


def test_recipient_checks_history_of_the_last_publication_during_a_hold(
    tmp_path: pathlib.Path,
) -> None:
    """A hold can clear working history while the checkpoint retains its publication."""
    term = vt.Terminal(rows=1, cols=3)
    term.feed(b"\x1b]8;;https://local/" + b"x" * 2048 + b"\x07X\x1b]8;;\x07\r\nY")
    term.feed(BEGIN + b"\x1b[3J")
    assert term.frame.history and not term.working_frame().history
    saved = term.checkpoint()
    path = tmp_path / "held-history.vtc"
    saved.save(path)
    limits = vt.Limits(max_scrollback_bytes=512)
    with pytest.raises(CheckpointError, match="scrollback"):
        vt.Terminal.resume(saved, limits=limits)
    with pytest.raises(CheckpointError, match="scrollback"):
        type(saved).load(path, limits=limits)


@pytest.mark.parametrize("invalid", [True, 1.5, float("nan")])
def test_retention_budgets_require_integer_counts(invalid: int) -> None:
    """Validate bounds before installing a new observer, journal or control parser."""
    from libvt.contrib import tmux

    t = vt.Terminal(rows=1, cols=2)
    for action in (
        lambda: t.observe(capacity=invalid),
        lambda: t.observe(max_bytes=invalid),
        lambda: t.record(max_bytes=invalid),
        lambda: tmux.ControlParser(limit=invalid),
        lambda: tmux.ControlParser(max_line_bytes=invalid),
        lambda: tmux.ControlParser(max_block_bytes=invalid),
    ):
        with pytest.raises(ValueError, match="integer"):
            action()


@pytest.mark.parametrize(
    ("wire", "linked"),
    [
        (b"\x1b[H\x1b[1J", False),
        (b"\x1b[1;2H\x1b[1J", False),
        (b"\x1b[1;2H\x1b[J", True),
        (b"\x1b[J", True),
        (b"\x1b[1;2H\x1b[K", True),
        (b"\x1b[1;2H\x1b[1K", True),
        (b"\x1b[2K", True),
        (b"\x1b[H\x1b[X", True),
        (b"\x1b[H\x1b[8X", True),
        (b"\x1b[?1049h\x1b[2J\x1b[?1049l", True),
    ],
)
def test_erase_at_the_viewport_boundary_updates_the_archived_wrap(
    wire: bytes, *, linked: bool
) -> None:
    """Only the completed erase can separate the archive from the visible row."""
    for step in (1, len(wire)):
        term = vt.Terminal(rows=2, cols=8)
        term.feed(b"abcdefghijklmnopqr")
        previous = term.frame
        assert previous.history[-1].text == "abcdefgh" and previous.history[-1].wrapped
        for n in range(0, len(wire), step):
            term.feed(wire[n : n + step])
        assert previous.history[-1].wrapped
        assert term.frame.history[-1].wrapped is linked
        if linked:
            assert term.frame.history is previous.history
        else:
            assert term.frame.lines[0] in (" jklmnop", "  klmnop")


def test_profile_can_retain_the_archived_wrap_across_erase_and_alignment() -> None:
    """Retained history participates in the next reflow under the Ghostty profile."""
    for operation, expected in (
        (b"\x1b[2J\x1b[HFresh", ("abcdefghFresh", "")),
        (b"\x1b#8", ("abcdefghEEEEEEEE", "EEEEEEEE")),
    ):
        term = vt.Terminal(
            rows=2, cols=8, config=vt.Config(profile=vt.profiles.GHOSTTY)
        )
        term.feed(b"abcdefghijklmnopqr" + operation)
        assert term.frame.history[-1].wrapped
        term.resize(rows=2, cols=16)
        assert term.frame.lines == expected
    screen = dataclasses.replace(ScreenBehavior(), erase_to_history=True)
    term = vt.Terminal(
        rows=2, cols=8, config=vt.Config(profile=vt.Profile(screen=screen))
    )
    term.feed(b"abcdefghijklmnopqr\x1b[H\x1b[J")
    assert [(r.text, r.wrapped) for r in term.frame.history] == [
        ("abcdefgh", True),
        ("ijklmnop", True),
        ("qr", False),
    ]
    assert term.frame.lines == ("", "")


def test_complete_display_and_line_erase_detach_the_archive_before_reflow() -> None:
    """Full erases keep a prior immutable row wrapped and the new archive detached."""
    from libvt.testing import serialize_vt_snapshot

    for wire, lines in (
        (b"\x1b[H\x1b[J", ("", "")),
        (b"\x1b[H\x1b[1J", (" jklmnop", "qr")),
        (b"\x1b[1J", ("", "")),
        (b"\x1b[2J", ("", "")),
        (b"\x1b[H\x1b[K", ("", "qr")),
        (b"\x1b[1;8H\x1b[1K", ("", "qr")),
        (b"\x1b[H\x1b[2K", ("", "qr")),
    ):
        for step in (1, len(wire)):
            term = vt.Terminal(rows=2, cols=8)
            term.feed(b"abcdefghijklmnopqr")
            before = term.frame
            for n in range(0, len(wire), step):
                term.feed(wire[n : n + step])
            assert term.frame.lines == lines
            assert term.frame.history[-1].text == "abcdefgh"
            assert not term.frame.history[-1].wrapped and before.history[-1].wrapped
            if wire == b"\x1b[2J":
                term.feed(b"\x1b[HFresh")
                assert "│OK      │" in serialize_vt_snapshot(
                    term, scrubbers=[("Fresh", "OK")]
                )
                term.resize(rows=2, cols=16)
                assert term.frame.lines == ("Fresh", "")
                assert term.frame.cursor is not None
                assert term.frame.cursor.position == (0, 5)


def test_logical_text_preserves_wrapped_display_gaps_and_written_spaces() -> None:
    """Text readers preserve the measured gap before a continued word."""
    from libvt.contrib.tmux import decode_capture

    captured = decode_capture(
        ["W ab", "W ", "- GH ", "- "],
        rows=4,
        cols=6,
        flagged=True,
        trim_trailing=False,
    ).frame
    assert captured.lines == ("ab", "", "GH", "")
    assert captured.text == "ab\n\nGH"
    assert captured.logical_text == "ab          GH"
    assert captured[:2].logical_text == "ab"
    assert captured[1:3].logical_text == "      GH"
    assert captured[:, :4].logical_text == "ab\n\nGH"

    terminal = vt.Terminal(rows=2, cols=8)
    terminal.feed(b"12345678prompt$ ")
    assert terminal.frame.logical_text == "12345678prompt$ "
    assert vt.render("abcd界", rows=2, cols=5, unwrap=True) == "abcd界"
    terminal.feed(b"\x1b[2J\x1b[Hhi\x1b[2;1H\x1b[41m\x1b[K")
    assert terminal.frame[1].used == 8
    assert terminal.frame.text == terminal.frame.logical_text == "hi"
    terminal.feed(b"\x1b[?2026h\x1b[2J\x1b[Hnew")
    assert terminal.frame.logical_text == "hi"
    assert terminal.working_frame().logical_text == "new"
    terminal.feed(b"\x1b[?2026l")
    assert terminal.frame.logical_text == "new"


@pytest.mark.parametrize(
    ("cols", "new_cols", "wire", "before", "after"),
    [
        (8, 4, "abcdefghIJ\r\n\r\n\r\n", "abcdefghIJ", "abcd\nIJ"),
        (4, 6, "abc界\r\n0\r\n1", "abc界", "abc\n界"),
        (4, 6, "abcdX\r\n0\r\n1", "abcdX", "abcdX"),
        (5, 4, "abc界X\r\n0\r\n1", "abc界X", "abc\nX"),
    ],
)
def test_saved_viewport_and_live_view_project_the_archived_width(
    cols: int,
    new_cols: int,
    wire: str,
    before: str,
    after: str,
) -> None:
    """Scrolling a saved publication and live View projects the same columns."""
    term = vt.Terminal(rows=2, cols=cols)
    term.feed(wire.encode())
    old = term.frame
    term.resize(rows=2, cols=new_cols, reflow=False)
    saved = term.frame
    view = term.open_view()
    view.scroll(100)
    assert all(len(row) == new_cols for row in view.frame.grid)
    assert view.frame.logical_text == after
    assert old.viewport(100).logical_text == before
    projected = saved.viewport(100)
    assert projected.logical_text == projected[:].logical_text == after
    assert len(projected) == 2
    assert tuple(projected) == projected.grid == view.frame.grid
    assert tuple(len(r) for r in projected) == (new_cols, new_cols)
    assert projected.cursor is None
    assert all(len(row) == new_cols for row in saved.retained.grid)
    assert len(saved.at_abs(saved.evicted_total)) == cols
    term.feed(b"\x1bc")
    assert projected.logical_text == after
    assert old.viewport(100).logical_text == before


def test_logical_html_joins_styled_link_across_rows_and_keeps_erased_color() -> None:
    """HTML preserves a link crossing a wrap and the gap before a painted blank."""
    from html.parser import HTMLParser

    from libvt.contrib.tmux import decode_capture

    class Reader(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.content: list[str] = []
            self.links: list[str] = []
            self.styles: list[str] = []

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            fields = dict(attrs)
            if href := fields.get("href"):
                self.links.append(href)
            if style := fields.get("style"):
                self.styles.append(style)

        def handle_data(self, data: str) -> None:
            self.content.append(data)

    term = vt.Terminal(rows=2, cols=5)
    term.feed(b"\x1b[1;31m\x1b]8;;https://example.com/a&b\x07abcde<X>\x1b]8;;\x07")
    kept = term.frame
    term.feed(b"\x1bc")
    link = Reader()
    link.feed(kept.to_html(unwrap=True))
    assert "".join(link.content) == "abcde<X>"
    assert link.links == ["https://example.com/a&b"]
    assert any("font-weight:bold" in item for item in link.styles)
    assert "&lt;X&gt;" in kept.to_html(unwrap=True)
    assert "\n" in kept.to_html()

    imported = decode_capture(
        ["W ab", "- \x1b[41m   \x1b[0m   "],
        rows=2,
        cols=6,
        flagged=True,
        trim_trailing=False,
    ).frame
    color = Reader()
    color.feed(imported.to_html(unwrap=True))
    assert "".join(color.content) == "ab       "
    assert any("background-color:rgb(205,0,0)" in item for item in color.styles)
    assert imported.logical_text == "ab"
    term.feed("abcd界".encode())
    wide = Reader()
    wide.feed(term.frame.to_html(unwrap=True))
    assert "".join(wide.content) == "abcd界"


def test_nested_column_selection_reports_original_columns_and_retained_row() -> None:
    """A screen inspector can index local cells and recover the captured full row."""
    from libvt.frame import Region, Row

    term = vt.Terminal(rows=3, cols=6)
    term.feed(b"A\x1b[31mBCD\x1b[0mEF\r\nghijkl\r\nmnopqr")
    frame = term.frame
    outer = frame[:, 1:5]
    inner = outer[:2, 1:-1]
    last = outer[:2, -1]
    assert isinstance(last, Region) and last.display_lines == ("E", "k")
    assert last.columns == range(4, 5) and last[1, 0] == frame[1, 4]
    assert inner.display_lines == ("CD", "ij") and inner[0, 0] == frame[0, 2]
    assert inner.columns == inner[0].columns == range(2, 4)
    assert inner[0].full_row is frame[0]
    chosen = outer[-1, 1:3]
    assert isinstance(chosen, Row) and chosen.display_text == "op"
    assert chosen.columns == range(2, 4) and chosen.full_row is frame[2]
    assert inner[1, 2:1].columns.start == 4
    assert outer[1:2, 1:1].cols == 0 and outer[1:1, :].rows == 0
    for col in (-5, 4):
        with pytest.raises(IndexError, match="col index"):
            _ = outer[:0, col]
    term.resize(rows=2, cols=3, reflow=False)
    term.feed(b"\r\nnew")
    assert inner[0].full_row.display_text == "ABCDEF"
    assert term.frame[0].columns == range(3)


def test_column_selection_heals_wide_edges_and_translates_a_cursor() -> None:
    """Clipping half a wide glyph keeps its original physical style and row context."""
    from libvt.style import AnsiColor

    term = vt.Terminal(rows=2, cols=4)
    term.feed_text("A\x1b[1;31m界\x1b[mB\r\n0123\x1b[1;3H")
    frame = term.frame
    column = frame[:, -2]
    assert column.display_lines == (" ", "2")
    assert column[0, 0].style.bold and column[0, 0].style.fg == AnsiColor.RED
    assert column.cursor and column.cursor.position == (0, 0)
    assert column[0].full_row[2].role == "continuation"
    assert frame[:, 1].cursor is None
    with pytest.raises(ValueError, match="step=1"):
        _ = frame[::2, 1]


@pytest.mark.parametrize("action", ["scroll", "bookmark"])
def test_view_action_uses_one_publication_from_its_source(action: str) -> None:
    """A second publication can arrive while the reader follows a retained match."""
    from libvt.observation import View, Visible

    term = vt.Terminal(rows=2, cols=6)
    term.feed(b"a\r\nb\r\nc\r\nd\r\ne")
    frame = term.frame
    replacement = vt.Terminal(rows=2, cols=6)
    replacement.feed(b"other")

    class Feed:
        reads = 0

        @property
        def frame(self) -> vt.Frame:
            self.reads += 1
            return frame if self.reads == 1 else replacement.frame

    source = Feed()
    view = View(source)
    if action == "scroll":
        view.scroll(1)
        assert source.reads == 1
        source.reads = 0
        assert view.frame.lines == ("c", "d")
    else:
        selected = view.bookmark(frame.find("d")[0])
        assert source.reads == 1
        source.reads = 0
        assert view.locate(selected) == Visible(vt.frame.Position(0, 0))
        with pytest.raises(vt.errors.ForeignSourceError):
            view.bookmark(frame.find("d")[0])
