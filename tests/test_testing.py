"""Tests for ``libvt.testing`` utilities and ``libvt.pytest_plugin`` fixtures."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

from libvt.config import Profile, UnicodeBehavior
from libvt.contrib.tmux.capture import (
    TmuxPaneMetadata,
    build_tmux_capture_command,
    decode_tmux_capture,
)
from libvt.contrib.tmux.profile import tmux_profile
from libvt.parser import Parser
from libvt.pytest_plugin import TerminalFactory
from libvt.terminal import FlightRecorder, Terminal, strip
from libvt.testing import (
    assert_screen,
    assert_screen_box,
    format_screen_box,
    format_vt_diff_lines,
    serialize_vt_snapshot,
    vt_screen,
)


def test_pytest_fixtures_and_assert_screen_literal_borders(
    vt_terminal: Terminal,
    vt_factory: TerminalFactory,
    vt_parser: Parser,
    vt_recorder: FlightRecorder,
) -> None:
    """``vt_*`` fixtures wire recorders; ``assert_screen`` keeps ACS borders."""
    assert (vt_terminal.rows, vt_terminal.cols) == (24, 80)
    assert vt_terminal.recorder is vt_recorder
    assert isinstance(vt_parser, Parser)

    bordered = vt_factory(rows=3, cols=5)
    bordered.feed(b"\x1b(0lqqqk\r\nx X x\r\nmqqqj\x1b(B")
    assert bordered.text == "┌───┐\n│ X │\n└───┘"
    assert_screen(bordered, bordered.text)
    assert_screen(
        bordered,
        """
        ┌───┐
        │ X │
        └───┘
        """,
    )


def test_assert_screen_box_wide_soft_wrap_and_bidi_diagnostics(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
) -> None:
    """``assert_screen_box`` validates widths, ``W`` markers, and BiDi escapes."""
    small = vt_factory(rows=2, cols=8)
    small.feed("日本ok\r\nline2  W".encode())
    assert_screen_box(
        small,
        """
        ┌────────┐
        │日本ok  │
        │line2  W│
        └────────┘
        """,
    )

    wrapped = vt_factory(rows=2, cols=4)
    wrapped.feed(b"abcdef")
    assert_screen_box(
        wrapped,
        """
        ┌────┐
        │abcd│W
        │ef  │
        └────┘
        """,
        cursor=(1, 2),
    )

    with pytest.raises(ValueError, match="display width"):
        assert_screen_box(small, "┌────┐\n│short│\n└────┘")

    spoof_term = vt_factory(rows=1, cols=10, recorder=vt_recorder)
    spoof_term.feed(b"\x1b[31mhi")
    spoof_term.screen._rows[0].write_narrow(2, "\u202e", 0, None)
    with pytest.raises(AssertionError) as exc_info:
        assert_screen_box(spoof_term, "┌──────────┐\n│mismatch  │\n└──────────┘")
    msg = str(exc_info.value)
    assert "\\u202e" in msg
    assert "Flight Recorder:" in msg


def test_assert_screen_and_box_honor_profile_ambiguous_width() -> None:
    """``assert_screen_box`` and ``assert_screen`` measure ``EA=A`` via ``Profile``."""
    cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = Terminal(rows=1, cols=4, profile=cjk)
    term.feed_str("A±B")
    boxed = format_screen_box(term)
    assert boxed == "┌────┐\n│A±B│\n└────┘"
    assert_screen_box(term, boxed)
    assert_screen_box(term.snapshot(), boxed)

    with pytest.raises(AssertionError) as exc_info:
        assert_screen(term.snapshot(), "AΩX")
    assert "│AΩX│" in str(exc_info.value)


def test_cross_engine_and_tmux_33a_to_38_parity() -> None:
    """Pure ``Terminal`` and ``tmux 3.3a`` capture match byte-for-byte."""
    t_pure = Terminal(rows=4, cols=20)
    t_pure.feed(b"\x1b[?1049h\x1b[H\x1b[6 q\x1b[?1004h\x1b[1;32mDEPLOY OK\x1b[0m")

    meta_33a = TmuxPaneMetadata(
        cols=20,
        rows=4,
        cursor_x=9,
        cursor_y=0,
        cursor_visible=True,
        alternate_on=True,
        alternate_saved_x=None,
        alternate_saved_y=None,
        scroll_region_upper=0,
        scroll_region_lower=3,
        insert_flag=False,
        origin_flag=False,
        wrap_flag=True,
        keypad_cursor_flag=False,
        bracketed_paste_flag=False,
        mouse_standard_flag=False,
        mouse_button_flag=False,
        mouse_any_flag=False,
        mouse_sgr_flag=False,
        focus_events_flag=True,
        private_modes=frozenset({7, 25, 1004, 1049}),
        pane_tabs=None,
        history_size=0,
        history_limit=2000,
        synchronized=False,
        output_generation=None,
        cursor_shape=None,
        cursor_blinking=None,
        keypad_flag=False,
        modify_other_keys=0,
    )
    cap_33a = decode_tmux_capture(
        ["\x1b[1;32mDEPLOY OK\x1b[0m", "", "", ""],
        metadata=meta_33a,
        profile=tmux_profile("3.3a"),
    )
    s_pure = serialize_vt_snapshot(t_pure)
    s_33a = serialize_vt_snapshot(cap_33a)
    assert s_pure == s_33a
    assert "FOCUS_EVENT" in s_pure
    assert "\x1b" not in s_pure
    assert "r0[0..9]: bold fg=green" in s_pure

    assert "shape=BAR" in serialize_vt_snapshot(
        t_pure,
        include_cursor_shape=True,
    )
    assert "shape=" not in serialize_vt_snapshot(
        cap_33a,
        include_cursor_shape=True,
    )


@pytest.mark.parametrize("clear_display", [False, True])
def test_scrubbing_does_not_pull_top_rows_into_viewport(clear_display: bool) -> None:
    """The boxed rows stay in their captured positions even when a path wraps."""
    term = Terminal(rows=3, cols=36)
    if clear_display:
        term.feed(b"older I\r\nolder II\r\nolder III\r\nolder IV\x1b[2J\x1b[H")
    term.feed(
        b"Summary: \x1b[1;31m1 failed\x1b[0m\r\n"
        b"Log: \x1b[36m/private/var/folders/zz/abcdef123456/sync.log\x1b[0m\r\n"
        b"Done"
    )
    snap = term.committed
    assert snap.history[-1].text == "Summary: 1 failed"
    assert not snap.history[-1].wrapped
    expected = (
        "size=36x3 cursor=(2,4,vis=True) alt=False modes=[]\n"
        "┌────────────────────────────────────┐\n"
        "│Log: /private/var/folders/zz/abcdef1│W\n"
        "│23456/sync.log                      │\n"
        "│Done                                │\n"
        "└────────────────────────────────────┘\n"
        "styles:\n"
        "  r0[5..36]: fg=cyan\n"
        "  r1[0..14]: fg=cyan"
    )
    # A match here would mean the scrubber joined the two viewport rows.
    scrubs = [(r"/private/var/folders/[^\s]+/sync\.log", "<TMP>")]
    assert serialize_vt_snapshot(snap) == expected
    assert serialize_vt_snapshot(vt_screen(term, scrubbers=scrubs)) == expected
    assert serialize_vt_snapshot(term.screen, scrubbers=scrubs) == expected

    term.feed(b"\x1b[?2026h\x1b[2J\x1b[Hnext")
    assert serialize_vt_snapshot(term, scrubbers=scrubs) == expected
    assert term.snapshot().lines == ("next", "", "")
    term.feed(b"\x1b[?2026l")
    assert term.committed.lines == ("next", "", "")
    assert serialize_vt_snapshot(snap, scrubbers=scrubs) == expected


def test_scrubbing_after_ed2_does_not_restore_the_preceding_wrap() -> None:
    """ED2 leaves only the newly printed text in a scrubbed viewport."""
    term = Terminal(rows=2, cols=20)
    term.feed(b"wrapped_head_0123456TAIL\r\nnext")
    assert term.history[-1].wrapped
    term.feed(b"\x1b[2J\x1b[HFresh pid=912")
    frame = serialize_vt_snapshot(term, scrubbers=[(r"pid=\d+", "pid=<PID>")])
    assert "wrapped_head" not in frame
    assert "│Fresh pid=<PID>     │" in frame


def test_scrubber_does_not_match_wrapped_history_prefix() -> None:
    """A pattern sees the visible part of a wrapped line."""
    term = Terminal(rows=2, cols=5)
    term.feed(b"\x1b[31mabcdefg\x1b[0m\r\nDone")
    frame = term.committed
    assert (frame.history[-1].text, frame.history[-1].wrapped) == ("abcde", True)
    assert serialize_vt_snapshot(term, scrubbers=[(r"abcdefg", "*")]) == (
        "size=5x2 cursor=(1,4,vis=True) alt=False modes=[]\n"
        "┌─────┐\n"
        "│fg   │\n"
        "│Done │\n"
        "└─────┘\n"
        "styles:\n"
        "  r0[0..2]: fg=red"
    )


def test_scrubber_clips_replacement_to_its_row() -> None:
    """A replacement keeps the next physical row and its cursor."""
    term = Terminal(rows=2, cols=5)
    term.feed(b"x\r\nDone")
    assert serialize_vt_snapshot(term, scrubbers=[(r"x", "long replacement")]) == (
        "size=5x2 cursor=(1,4,vis=True) alt=False modes=[]\n"
        "┌─────┐\n"
        "│long │\n"
        "│Done │\n"
        "└─────┘"
    )


def test_noop_scrubber_preserves_wide_cursor_and_erase_style() -> None:
    """A nonmatching scrubber preserves a wide-cell cursor and BCE spans."""
    term = Terminal(rows=3, cols=5)
    term.feed("a123日".encode() + b"\x1b[3;1H\x1b[44m\x1b[2K\x1b[0m\x1b[2;2H")
    frame = term.committed
    assert frame[2].text == ""
    assert serialize_vt_snapshot(frame, scrubbers=[(r"zzz", "never")]) == (
        "size=5x3 cursor=(1,1,vis=True) alt=False modes=[]\n"
        "┌─────┐\n"
        "│a123 │W\n"
        "│日   │\n"
        "│     │\n"
        "└─────┘\n"
        "styles:\n"
        "  r2[0..5]: bg=blue"
    )


@pytest.mark.parametrize("switch", [b"", b"\x1b[?1049h", b"\x1b[?7l"])
def test_scrubber_preserves_indentation(switch: bytes) -> None:
    """Shorter replacements preserve the spaces before the matched value."""
    term = Terminal(rows=1, cols=18)
    term.feed(switch + b"    Log: /tmp/log")
    alt = switch == b"\x1b[?1049h"
    modes = "!DECAWM" if switch == b"\x1b[?7l" else ""
    assert serialize_vt_snapshot(term, scrubbers=[(r"/tmp/log", "<LOG>")]) == (
        f"size=18x1 cursor=(0,14,vis=True) alt={alt} modes=[{modes}]\n"
        "┌──────────────────┐\n"
        "│    Log: <LOG>    │\n"
        "└──────────────────┘"
    )


def test_scrubbed_region_keeps_clipped_wide_cell_column() -> None:
    """Clipping a wide glyph leaves its in-region cell as a blank."""
    term = Terminal(rows=1, cols=5)
    term.feed("日\x1b[31mx".encode())
    assert serialize_vt_snapshot(
        vt_screen(term, region=(0, 1, 1, 4), scrubbers=[(r"x", "Y")])
    ) == ("size=3x1 region=True\n┌───┐\n│ Y │\n└───┘\nstyles:\n  r0[1..2]: fg=red")


def test_region_keeps_columns_at_both_clipped_wide_edges() -> None:
    """Keep a clipped wide cell's column and style at either edge."""
    wide = Terminal(rows=1, cols=3)
    wide.feed_str("\x1b[32m界\x1b[31mX")
    plain = Terminal(rows=1, cols=3)
    plain.feed(b" \x1b[31mX")
    crop = (0, 1, 1, 3)
    assert serialize_vt_snapshot(vt_screen(wide, region=crop)) == (
        "size=2x1 region=True\n"
        "┌──┐\n"
        "│ X│\n"
        "└──┘\n"
        "styles:\n"
        "  r0[0..1]: fg=green\n"
        "  r0[1..2]: fg=red"
    )
    assert "│X │\n└──┘\nstyles:\n  r0[0..1]: fg=red" in serialize_vt_snapshot(
        vt_screen(plain, region=crop)
    )
    assert serialize_vt_snapshot(wide.committed[:, :1]) == (
        "size=1x1 region=True\n┌─┐\n│ │\n└─┘\nstyles:\n  r0[0..1]: fg=green"
    )


def test_region_uses_stored_widths_and_glyph_boundaries() -> None:
    """Keep cells written with different width and grapheme settings."""
    profile = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = Terminal(rows=1, cols=4, profile=profile)
    term.feed_str("Ω\x1b[31mX")
    expected = (
        "size=4x1 region=True\n┌────┐\n│ΩX │\n└────┘\nstyles:\n  r0[2..3]: fg=red"
    )
    frame = term.committed
    full_crop = vt_screen(term, region=(0, 1, 0, 4))
    assert serialize_vt_snapshot(full_crop) == expected
    assert serialize_vt_snapshot(frame[:, :]) == expected

    term.feed_str("\x1b[2J\x1b[H\x1b[?2027l\x1b[31m🇺\x1b[32m🇬\x1b[0mX\x1b[?2027h")
    assert "r0[0..1]: fg=red\n  r0[1..2]: fg=green" in serialize_vt_snapshot(
        term.committed[:, :]
    )
    assert serialize_vt_snapshot(frame[:, :]) == expected


def test_region_scrubbing_part_of_a_glyph_remeasures_it() -> None:
    """Use the replacement footprint when a regex edits a glyph in place."""
    term = Terminal(rows=1, cols=4)
    term.feed_str("✈️\x1b[31mX")
    rendered = serialize_vt_snapshot(term.committed[:, :], scrubbers=[("\ufe0f", "")])
    assert rendered == (
        "size=4x1 region=True\n┌────┐\n│✈X  │\n└────┘\nstyles:\n  r0[1..2]: fg=red"
    )


@pytest.mark.parametrize("original", ["✈️a", "a✈️"])
def test_region_scrubbers_preserve_glyphs_inside_match(original: str) -> None:
    """Preserve stored glyphs in a regex match's unchanged prefix or suffix."""
    term = Terminal(rows=1, cols=6)
    term.feed_str(f"\x1b[?2027l{original}\x1b[31mX\x1b[?2027h")
    replacement = original.replace("a", "b")
    expected = (
        f"size=6x1 region=True\n┌──────┐\n│{replacement}X   │\n└──────┘\n"
        "styles:\n  r0[2..3]: fg=red"
    )
    for rule in [("a", "b"), (original, replacement)]:
        assert serialize_vt_snapshot(term.committed[:, :], scrubbers=[rule]) == expected


def test_vt_screen_scrubs_fixed_field_with_explicit_padding() -> None:
    """Mask the token and padding inside one field to preserve the divider."""
    expected = (
        "size=16x2 cursor=(1,15,vis=True) alt=True modes=[]\n"
        "┌────────────────┐\n"
        "│┌──────────────┐│\n"
        "││ pid=<PID>  OK││\n"
        "└────────────────┘\n"
        "styles:\n"
        "  r1[2..13]: fg=cyan"
    )
    scrubbers = [(r"pid=\d+ +", "pid=<PID>  ")]
    for field in ("pid=9      ", "pid=48291  "):
        term = Terminal(rows=2, cols=16)
        term.feed_str(f"\x1b[?1049h┌──────────────┐\r\n│ \x1b[36m{field}\x1b[0mOK│")
        assert serialize_vt_snapshot(vt_screen(term, scrubbers=scrubbers)) == expected


def test_temp_path_snapshots_with_caller_geometry(tmp_path: pathlib.Path) -> None:
    """Run a linear command with an explicit temporary root and viewport."""
    temp_root = tmp_path / "case[1]"
    temp_root.mkdir()
    script = (
        "import sys, tempfile\n"
        "with tempfile.TemporaryDirectory(prefix='run-') as run:\n"
        r"    line = f'Log: \x1b[36m{run}\x1b[0m\r\nDone'"
        "\n"
        "    sys.stdout.buffer.write(line.encode())"
    )
    output = subprocess.check_output(
        [sys.executable, "-c", script],
        env={**os.environ, "TMPDIR": str(temp_root)},
        timeout=10,
    )
    stdout = strip(output)
    path = pathlib.Path(stdout.splitlines()[0].removeprefix("Log: "))
    assert path.parent == temp_root
    temp_path = re.compile(re.escape(str(temp_root / "run-")) + r"[^\r\n]+")
    assert temp_path.sub("<TMP>", stdout) == "Log: <TMP>\nDone"

    cols = max(80, len(str(temp_root).encode()) + 32)
    term = Terminal(rows=2, cols=cols)
    term.feed(output)
    frame = vt_screen(term, scrubbers=[(temp_path, "<TMP>")])
    assert serialize_vt_snapshot(frame) == (
        f"size={cols}x2 cursor=(1,4,vis=True) alt=False modes=[]\n"
        f"┌{'─' * cols}┐\n"
        f"│{'Log: <TMP>':<{cols}}│\n"
        f"│{'Done':<{cols}}│\n"
        f"└{'─' * cols}┘\n"
        "styles:\n"
        "  r0[5..10]: fg=cyan"
    )


@pytest.mark.parametrize(
    ("source", "pattern", "replacement", "glyph"),
    [
        ("©!", "!", "\ufe0f", "©️"),
        ("👩🏻", "🏻", "🏼", "👩🏼"),
        ("👩 ", " ", "\u200d💻", "👩‍💻"),
        ("9️⃣", "9", "3", "3️⃣"),
        ("🇺!🇸", "!", "", "🇺🇸"),
    ],
)
def test_scrubbed_grapheme_uses_actual_cluster_width(
    source: str, pattern: str, replacement: str, glyph: str
) -> None:
    """A changed code point can join unchanged neighbors in a glyph."""
    term = Terminal(rows=1, cols=8)
    term.feed_str(f"\x1b[36m{source}\x1b[31mQ")
    expected = (
        "size=8x1 cursor=(0,3,vis=True) alt=False modes=[]\n"
        "┌────────┐\n"
        f"│{glyph}Q     │\n"
        "└────────┘\n"
        "styles:\n"
        "  r0[0..2]: fg=cyan\n"
        "  r0[2..3]: fg=red"
    )
    oracle = Terminal(rows=1, cols=8)
    oracle.feed_str(f"\x1b[36m{glyph}\x1b[31mQ")
    assert serialize_vt_snapshot(oracle) == expected
    actual = serialize_vt_snapshot(term, scrubbers=[(pattern, replacement)])
    assert actual == expected
    previous = expected.replace("Q", "R")
    changes = format_vt_diff_lines(actual, previous)
    assert changes[0] == "row 0 cols 2..3: 'R' -> 'Q'"
    assert "  │  ^     │" in changes


def test_explicit_region_uses_frame_profile() -> None:
    """Slicing an active profile keeps its ambiguous-width behavior."""
    profile = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = Terminal(rows=1, cols=6, profile=profile)
    term.feed(b"\x1b[32mAxB")
    expected_box = "┌──────┐\n│AΩB  │\n└──────┘\nstyles:\n  r0[0..4]: fg=green"
    scrubbers = [(r"x", "Ω")]
    for view in (term, term.committed, term.screen):
        assert serialize_vt_snapshot(view, scrubbers=scrubbers).endswith(expected_box)
        assert (
            serialize_vt_snapshot(
                vt_screen(view, region=(0, 1, 0, 6), scrubbers=scrubbers)
            )
            == "size=6x1 region=True\n" + expected_box
        )


def test_explicit_region_uses_frame_grapheme_mode() -> None:
    """An explicit crop measures replacements with its frame's ?2027 mode."""
    term = Terminal(rows=1, cols=6)
    term.feed_str("\x1b[?2027l\x1b[32mAxB")
    expected_box = "┌──────┐\n│A©️B   │\n└──────┘\nstyles:\n  r0[0..3]: fg=green"
    scrubbers = [(r"x", "©️")]
    assert serialize_vt_snapshot(term.committed, scrubbers=scrubbers).endswith(
        expected_box
    )
    assert (
        serialize_vt_snapshot(
            vt_screen(term.committed, region=(0, 1, 0, 6), scrubbers=scrubbers)
        )
        == "size=6x1 region=True\n" + expected_box
    )


def test_detached_region_uses_default_width_for_inserted_text() -> None:
    """A RegionView keeps its cells and measures new glyphs with default width."""
    profile = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = Terminal(rows=1, cols=6, profile=profile)
    term.feed(b"\x1b[32mAxB")
    region = term.committed[:, :]
    expected = (
        "size=6x1 region=True\n"
        "┌──────┐\n"
        "│AΩB   │\n"
        "└──────┘\n"
        "styles:\n"
        "  r0[0..3]: fg=green"
    )
    scrubbers = [(r"x", "Ω")]
    assert serialize_vt_snapshot(region, scrubbers=scrubbers) == expected
    assert (
        serialize_vt_snapshot(
            vt_screen(region, region=(0, 1, 0, 6), scrubbers=scrubbers)
        )
        == expected
    )


def test_detached_region_keeps_existing_profile_widths() -> None:
    """Replacing ASCII leaves a neighboring captured ambiguous glyph wide."""
    profile = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = Terminal(rows=1, cols=6, profile=profile)
    term.feed_str("\x1b[32mΩxB")
    assert serialize_vt_snapshot(term.committed[:, :], scrubbers=[(r"x", "Y")]) == (
        "size=6x1 region=True\n"
        "┌──────┐\n"
        "│ΩYB  │\n"
        "└──────┘\n"
        "styles:\n"
        "  r0[0..4]: fg=green"
    )


@pytest.mark.parametrize("suffix", [b"\x1b[1;8H", b"     "])
def test_inserting_at_row_end_preserves_cursor_distance(suffix: bytes) -> None:
    """Keep the distance after the edited prefix for both kinds of blank cells."""
    term = Terminal(rows=1, cols=10)
    term.feed(b"ab" + suffix)
    assert serialize_vt_snapshot(term) == (
        "size=10x1 cursor=(0,7,vis=True) alt=False modes=[]\n"
        "┌──────────┐\n"
        "│ab        │\n"
        "└──────────┘"
    )
    assert serialize_vt_snapshot(term, scrubbers=[(r"(?<=ab)", "X")]) == (
        "size=10x1 cursor=(0,8,vis=True) alt=False modes=[]\n"
        "┌──────────┐\n"
        "│abX       │\n"
        "└──────────┘"
    )


def test_insertion_at_text_end_moves_cursor_with_its_cell() -> None:
    """An insertion before the first unwritten cell moves its cursor."""
    term = Terminal(rows=1, cols=5)
    term.feed(b"ab")
    assert serialize_vt_snapshot(term, scrubbers=[(r"$", "X")]) == (
        "size=5x1 cursor=(0,3,vis=True) alt=False modes=[]\n┌─────┐\n│abX  │\n└─────┘"
    )


def test_insertion_before_wide_glyph_keeps_cursor_on_its_tail() -> None:
    """An insertion shifts both columns of a captured wide glyph."""
    term = Terminal(rows=1, cols=8)
    term.feed_str("\x1b[36m日\x1b[31mA\x1b[0m\x1b[1;2H")
    assert serialize_vt_snapshot(term, scrubbers=[(r"(?=日)", "X")]) == (
        "size=8x1 cursor=(0,2,vis=True) alt=False modes=[]\n"
        "┌────────┐\n"
        "│X日A    │\n"
        "└────────┘\n"
        "styles:\n"
        "  r0[1..3]: fg=cyan\n"
        "  r0[3..4]: fg=red"
    )


def test_insertion_clips_wide_glyph_and_pending_wrap_cursor() -> None:
    """A displaced margin glyph clips without creating a wrapped row."""
    term = Terminal(rows=1, cols=4)
    term.feed_str("ab\x1b[36m日")
    assert term.cursor.pending_wrap and term.cursor.col == 3
    assert serialize_vt_snapshot(term, scrubbers=[(r"(?=日)", "X")]) == (
        "size=4x1 cursor=(0,3,vis=True) alt=False modes=[]\n┌────┐\n│abX │\n└────┘"
    )


def test_reported_log_preserves_four_space_indent() -> None:
    """Shortening the log path preserves the leading blanks."""
    term = Terminal(rows=1, cols=80)
    term.feed(b"    Full debug log: /tmp/pytest-of-runner/pytest-12/sync.log")
    row = "    Full debug log: <LOG>"
    expected = (
        "size=80x1 cursor=(0,25,vis=True) alt=False modes=[]\n"
        f"┌{'─' * 80}┐\n"
        f"│{row:<80}│\n"
        f"└{'─' * 80}┘"
    )
    assert (
        serialize_vt_snapshot(vt_screen(term, scrubbers=[(r"/tmp/\S+", "<LOG>")]))
        == expected
    )


@pytest.mark.parametrize("duration", [b"1.2s", b"10.2s", b"100.2s"])
def test_reported_duration_leaves_intercolumn_spacing(duration: bytes) -> None:
    """Duration placeholders preserve the reported two-space separators."""
    term = Terminal(rows=1, cols=60)
    term.feed(b"  - hung-repo  -> /work/hung-repo  (" + duration + b" elapsed)")
    row = "  - hung-repo  -> /work/hung-repo  (<DUR> elapsed)"
    expected = (
        "size=60x1 cursor=(0,50,vis=True) alt=False modes=[]\n"
        f"┌{'─' * 60}┐\n"
        f"│{row:<60}│\n"
        f"└{'─' * 60}┘"
    )
    assert serialize_vt_snapshot(term, scrubbers=[(r"\d+\.\ds", "<DUR>")]) == expected


@pytest.mark.parametrize("mode", [b"", b"\x1b[?1049h", b"\x1b[?7l"])
def test_growing_scrubber_leaves_two_spaces_adjacent_to_match(mode: bytes) -> None:
    """Growing a styled token preserves spaces immediately after the match."""
    term = Terminal(rows=1, cols=20)
    term.feed(mode + b"pid=\x1b[33m9\x1b[0m  ok")
    alt = mode == b"\x1b[?1049h"
    modes = "!DECAWM" if mode == b"\x1b[?7l" else ""
    expected = (
        f"size=20x1 cursor=(0,13,vis=True) alt={alt} modes=[{modes}]\n"
        "┌────────────────────┐\n"
        "│pid=<PID>  ok       │\n"
        "└────────────────────┘\n"
        "styles:\n"
        "  r0[4..9]: fg=yellow"
    )
    assert (
        serialize_vt_snapshot(term, scrubbers=[(r"pid=\d+", "pid=<PID>")]) == expected
    )


@pytest.mark.parametrize(
    ("first", "second", "scrubbers", "row"),
    [
        (
            "│ path=/tmp/very/long/dir │ ok   │",
            "│ path=/tmp/a             │ ok   │",
            [(r"/tmp/[^ │]+ *", "<TMP> ")],
            "│ path=<TMP> │ ok   │",
        ),
        (
            "│path=/tmp/very/long/dir│",
            "│path=/tmp/a            │",
            [(r"/tmp/[^│ ]+ *", "<TMP>")],
            "│path=<TMP>│",
        ),
        (
            "├ pid=9      │ 0.1s     ┤",
            "├ pid=482910 │ 100.2s   ┤",
            [(r"pid=\d+ +", "pid=<PID> "), (r"\d+\.\ds +", "<DUR> ")],
            "├ pid=<PID> │ <DUR> ┤",
        ),
        (
            "│ /tmp/abcdef123/run-1   OK │",
            "│ /tmp/x/run-999999      OK │",
            [(r"/tmp/[^/]+", "<TMP>"), (r"run-\d+ +", "run-<ID> ")],
            "│ <TMP>/run-<ID> OK │",
        ),
    ],
    ids=["spaced-border", "flush-border", "two-fields", "composed-path"],
)
def test_scrubbers_use_the_padding_selected_by_the_caller(
    first: str, second: str, scrubbers: list[tuple[str, str]], row: str
) -> None:
    """Only the selected field padding participates in a composed replacement."""
    for source in (first, second):
        term = Terminal(rows=1, cols=40)
        term.feed_str("\x1b[?1049h" + source)
        expected = (
            f"size=40x1 cursor=(0,{len(row)},vis=True) alt=True modes=[]\n"
            f"┌{'─' * 40}┐\n│{row:<40}│\n└{'─' * 40}┘"
        )
        assert serialize_vt_snapshot(term, scrubbers=scrubbers) == expected


def test_tight_divider_uses_explicit_width() -> None:
    """A one-column placeholder fits a field that ends at its divider."""
    term = Terminal(rows=1, cols=7)
    term.feed_str("\x1b[?1049h│pid=\x1b[33m9\x1b[0m│")
    assert serialize_vt_snapshot(term, scrubbers=[(r"pid=\d+", "pid=?")]) == (
        "size=7x1 cursor=(0,6,vis=True) alt=True modes=[]\n"
        "┌───────┐\n"
        "││pid=?││\n"
        "└───────┘\n"
        "styles:\n"
        "  r0[5..6]: fg=yellow"
    )


def test_vt_screen_styles_region_sync_hold_cjk_and_errors() -> None:
    """``vt_screen()``, ``Screen``, ``RegionView``, ``?2026`` hold, and errors."""
    t1 = Terminal(rows=3, cols=16)
    t1.feed(
        b"\x1b[?7l\x1b[4:3;38;5;208;48;2;16;32;48m"
        b"\x1b]8;;https://libvt.git-pull.com\x1b\\LINK\x1b]8;;\x1b\\\x1b[0m"
    )
    styled = serialize_vt_snapshot(t1)
    assert "!DECAWM" in styled
    assert "underline=curly" in styled
    assert "fg=idx(208)" in styled
    assert "bg=#102030" in styled
    assert "link=https://libvt.git-pull.com" in styled
    assert "styles:" not in serialize_vt_snapshot(t1, include_styles=False)

    assert "│LINK" in serialize_vt_snapshot(t1.screen)

    region_str = serialize_vt_snapshot(vt_screen(t1, region=(0, 2, 0, 6)))
    assert "region=True" in region_str
    assert "│LINK  │" in region_str

    t_crop = Terminal(rows=2, cols=6)
    t_crop.feed(b"ABCDEF\r\nghijkl")
    live_outer = t_crop[:, 1:5]
    t_crop.resize(rows=2, cols=3, reflow=False)
    nested_str = serialize_vt_snapshot(vt_screen(live_outer, region=(0, 2, 1, 3)))
    assert "size=1x2 region=True" in nested_str
    assert "│C│\n│i│" in nested_str

    t_prev = Terminal(rows=2, cols=14)
    t_prev.feed(b"Menu: [A]  B")
    t_next = Terminal(rows=2, cols=14)
    t_next.feed(b"Menu:  A  [B]")
    assert "row 0 cols 6..13" in serialize_vt_snapshot(vt_screen(t_next, diff=t_prev))
    assert serialize_vt_snapshot(vt_screen(t_prev, diff=t_prev)) == "(unchanged)"

    term = Terminal(rows=2, cols=16)
    term.feed(b"FRAME_1")
    before = serialize_vt_snapshot(term)
    term.feed(b"\x1b[?2026h\x1b[2J\x1b[HTORN_HALF_FRAME")
    assert serialize_vt_snapshot(term) == before
    term.feed(b"\x1b[2J\x1b[HFRAME_2\x1b[?2026l")
    after = serialize_vt_snapshot(term)
    assert "FRAME_2" in after and after != before

    cjk_prof = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    t_old = Terminal(rows=1, cols=5, profile=cjk_prof)
    t_old.feed("AΩB".encode())
    t_new = Terminal(rows=1, cols=5, profile=cjk_prof)
    t_new.feed("AΩC".encode())
    diff_cjk = format_vt_diff_lines(
        serialize_vt_snapshot(t_new),
        serialize_vt_snapshot(t_old),
    )
    assert "row 0 cols 3..4: 'B' -> 'C'" in diff_cjk[0]
    assert "  │   ^ │" in diff_cjk

    t_ascii = Terminal(rows=1, cols=5, profile=cjk_prof)
    t_ascii.feed(b"A  B")
    diff_sym = format_vt_diff_lines(
        serialize_vt_snapshot(t_old),
        serialize_vt_snapshot(t_ascii),
    )
    assert "cols 1..3" in diff_sym[0]

    t_wide_cur = Terminal(rows=2, cols=16)
    t_wide_cur.feed("日本abc".encode() + b"\x1b[2D")
    assert "cursor=(0,5,vis=True)" in serialize_vt_snapshot(
        t_wide_cur,
        scrubbers=[(r"zzz", "y")],
    )

    t_1col = Terminal(rows=1, cols=1)
    t_1col.feed(b"x")
    assert "│ │" in serialize_vt_snapshot(t_1col, scrubbers=[(r"x", "日")])

    with pytest.raises(TypeError, match="Expected Terminal"):
        serialize_vt_snapshot(object())  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="Expected Terminal"):
        serialize_vt_snapshot(vt_screen(object()))  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="for diff"):
        serialize_vt_snapshot(vt_screen(t_prev, diff=object()))  # ty: ignore[invalid-argument-type]


def test_libvt_testing_serializer_runs_without_syrupy_or_pytest() -> None:
    """``libvt.testing`` helpers run without ``syrupy`` or ``pytest`` installed."""
    repo_src = str(pathlib.Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    script = (
        "import sys; "
        "sys.modules['syrupy'] = None; "
        "sys.modules['pytest'] = None; "
        "from libvt import Terminal; "
        "from libvt.testing import ("
        "format_vt_diff_lines, serialize_vt_snapshot, vt_screen); "
        "t1, t2 = Terminal(rows=1, cols=16), Terminal(rows=1, cols=16); "
        "t1.feed(b'pid=48210 \\x1b[1;32mPASS\\x1b[0m'); "
        "t2.feed(b'pid=9     \\x1b[1;31mFAIL\\x1b[0m'); "
        "sc = [(r'pid=\\d+ +', 'pid=<PID> ')]; "
        "s1 = serialize_vt_snapshot(vt_screen(t1, scrubbers=sc)); "
        "s2 = serialize_vt_snapshot(vt_screen(t2, scrubbers=sc)); "
        "diff = format_vt_diff_lines(s2, s1); "
        "assert \"row 0 cols 10..14: 'PASS' -> 'FAIL'\" in diff[0], diff"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("tmux") is None,
    reason="POSIX tmux binary required",
)
def test_live_tmux_server_vs_pure_terminal_snapshot_parity(
    tmp_path: pathlib.Path,
) -> None:
    """Real ``tmux`` daemon capture matches pure in-memory ``Terminal`` snapshot."""
    sock = tmp_path / "vt-testing.sock"
    payload = (
        b"\x1b[?1049h\x1b[2J\x1b[H\x1b[?1006h"
        b"\x1b[1;34mHeader\x1b[0m\r\nRow 2 " + "日本".encode()
    )
    hex_payload = payload.hex()
    py_cmd = (
        f"{sys.executable} -u -c "
        f"\"import sys; sys.stdout.buffer.write(bytes.fromhex('{hex_payload}')); "
        'sys.stdout.buffer.flush(); sys.stdin.read()"'
    )
    try:
        subprocess.run(
            [
                "tmux",
                "-S",
                str(sock),
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-x",
                "20",
                "-y",
                "4",
                "-s",
                "s",
                py_cmd,
            ],
            check=True,
        )
        ver_proc = subprocess.run(
            ["tmux", "-V"],
            capture_output=True,
            text=True,
            check=True,
        )
        ver_str = ver_proc.stdout.strip().removeprefix("tmux ").strip()
        cap_cmd = build_tmux_capture_command(
            "%0", tmux_version=ver_str, history_lines=0
        )
        for _ in range(40):
            proc = subprocess.run(
                ["tmux", "-S", str(sock), *cap_cmd.argv],
                capture_output=True,
                text=True,
                check=True,
            )
            cap_res = cap_cmd.parse(proc.stdout.splitlines())
            if "Row 2" in cap_res.snapshot.text:
                break
        else:
            pytest.fail("Live tmux pane did not render expected payload")

        pure = Terminal(rows=4, cols=20)
        pure.feed(payload)
        assert serialize_vt_snapshot(cap_res) == serialize_vt_snapshot(pure)
    finally:
        subprocess.run(
            ["tmux", "-S", str(sock), "kill-server"],
            capture_output=True,
            check=False,
        )


@pytest.mark.parametrize("limit", [0, 1, 8, 64, 65])
@pytest.mark.parametrize("chunk_size", [1, 7, 80])
def test_recorder_retains_exact_configured_tail(limit: int, chunk_size: int) -> None:
    """The same byte bound applies to one write, split writes and reuse."""
    data = bytes(range(80))
    recorder = FlightRecorder(max_bytes=limit)
    for end in range(0, len(data), chunk_size):
        recorder.record(data[end : end + chunk_size])
    assert recorder.total_bytes == len(data)
    assert recorder.tail(100) == data[len(data) - limit :]
    recorder.clear()
    recorder.record(b"x")
    assert (recorder.total_bytes, recorder.tail()) == (1, b"x" if limit else b"")


def test_recorder_rejects_negative_capacity() -> None:
    """Report an invalid retention bound at construction."""
    with pytest.raises(ValueError, match="max_bytes"):
        FlightRecorder(max_bytes=-1)
