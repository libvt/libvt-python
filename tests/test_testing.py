"""Tests for ``libvt.testing`` utilities and ``libvt.pytest_plugin`` fixtures."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

from libvt._replay import (
    _MAX_BYTES,
    _MAX_CELLS,
    _MAX_EVENTS,
    _format_replay,
    _read_artifact,
    _ReplayCapture,
    _verify_capture,
)
from libvt.config import Profile, UnicodeBehavior
from libvt.contrib.tmux.capture import (
    TmuxPaneMetadata,
    build_tmux_capture_command,
    decode_tmux_capture,
)
from libvt.contrib.tmux.profile import tmux_profile
from libvt.exc import ScreenAssertionError
from libvt.parser import Parser
from libvt.pytest_plugin import TerminalFactory
from libvt.terminal import FlightRecorder, Terminal, strip
from libvt.testing import (
    _segment_expected,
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


@pytest.mark.parametrize(
    ("original", "column_map"),
    [("✈️a", "[2,1,1,1,1,1]"), ("a✈️", "[1,2,1,1,1,1]")],
)
def test_region_scrubbers_preserve_glyphs_inside_match(
    original: str, column_map: str
) -> None:
    """Preserve stored glyphs in a regex match's unchanged prefix or suffix."""
    term = Terminal(rows=1, cols=6)
    term.feed_str(f"\x1b[?2027l{original}\x1b[31mX\x1b[?2027h")
    replacement = original.replace("a", "b")
    expected = (
        f"size=6x1 region=True\n┌──────┐\n│{replacement}X   │\n└──────┘\n"
        f'styles:\n  r0[2..3]: fg=red\ncolumns: {{"0":{column_map}}}'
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
    ("source", "pattern", "replacement", "glyph", "column_map"),
    [
        ("©!", "!", "\ufe0f", "©️", "[2,0,1,1,1,1,1,1]"),
        ("👩🏻", "🏻", "🏼", "👩🏼", None),
        ("👩 ", " ", "\u200d💻", "👩‍💻", None),
        ("9️⃣", "9", "3", "3️⃣", "[3,0,1,1,1,1,1,1]"),
        ("🇺!🇸", "!", "", "🇺🇸", None),
    ],
)
def test_scrubbed_grapheme_uses_actual_cluster_width(
    source: str,
    pattern: str,
    replacement: str,
    glyph: str,
    column_map: str | None,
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
    if column_map is not None:
        expected += f'\ncolumns: {{"0":{column_map}}}'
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
    expected_box = (
        "┌──────┐\n│A©️B   │\n└──────┘\nstyles:\n  r0[0..3]: fg=green\n"
        'columns: {"0":[1,2,1,1,1,1]}'
    )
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


@pytest.mark.parametrize("baseline_region", [None, (0, 1, 0, 12)])
def test_diff_uses_prepared_baseline_options(
    baseline_region: tuple[int, int, int, int] | None,
) -> None:
    """Apply shared options before the prepared baseline's overrides."""
    term = Terminal(rows=1, cols=16)
    term.feed(b"x pid=123 \x1b[31mOLD")
    before = term.committed
    term.feed(b"\r\x1b[2Ky pid=456 \x1b[32mNEW")
    region = (0, 1, 2, 14)
    shared = [(r"pid=\d+", "pid=<PID>")]
    baseline_only = [("OLD", "PENDING")]
    baseline = vt_screen(
        before, region=baseline_region, scrubbers=baseline_only, include_styles=False
    )

    current = serialize_vt_snapshot(vt_screen(term, region=region), scrubbers=shared)
    previous = serialize_vt_snapshot(
        vt_screen(before, region=baseline_region or region, include_styles=False),
        scrubbers=[*shared, *baseline_only],
    )
    expected = "\n".join(
        format_vt_diff_lines(current, previous, color=False, context_lines=2)
    )
    assert (
        serialize_vt_snapshot(
            vt_screen(term, diff=baseline, region=region, scrubbers=shared)
        )
        == expected
    )


def test_diff_rejects_a_step_as_baseline() -> None:
    """Compare frames with frames and reject a baseline that already diffs two."""
    term = Terminal(rows=1, cols=8)
    baseline = vt_screen(term, diff=term.committed)
    with pytest.raises(ValueError, match="single frame"):
        serialize_vt_snapshot(vt_screen(term, diff=baseline))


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


def test_format_vt_diff_lines_multirow_pairing_style_deltas_and_diff_guard() -> None:
    """``format_vt_diff_lines`` pairs changed row runs, styles, and ``diff=`` boxes."""
    t_old = Terminal(rows=3, cols=24)
    t_old.feed(
        b"\x1b[32mCloning into alpha...\x1b[0m\r\nReceiving: 12%\r\nSyncing [0/2]"
    )
    t_new = Terminal(rows=3, cols=24)
    t_new.feed(
        b"\x1b[32m+ Synced alpha\x1b[0m\r\n"
        b"\x1b[31mx Failed beta\x1b[0m\r\n"
        b"Summary: 2 repos"
    )

    diff = format_vt_diff_lines(
        serialize_vt_snapshot(t_new),
        serialize_vt_snapshot(t_old),
    )
    expected_hdr = (
        "header: size=24x3 cursor=(2,13,vis=True) alt=False modes=[] -> "
        "size=24x3 cursor=(2,16,vis=True) alt=False modes=[]"
    )
    assert diff[:5] == [
        expected_hdr,
        "row 0 cols 0..21: 'Cloning into alpha...' -> '+ Synced alpha       '",
        "row 1 cols 0..14: 'Receiving: 12%' -> 'x Failed beta '",
        "row 2 cols 1..16: 'yncing [0/2]   ' -> 'ummary: 2 repos'",
        "styles: r0[0..21]: fg=green -> r0[0..14]: fg=green, r1[0..13]: fg=red",
    ]

    r0_idx = diff.index("- │Cloning into alpha...   │")
    assert diff[r0_idx : r0_idx + 9] == [
        "- │Cloning into alpha...   │",
        "+ │+ Synced alpha          │",
        "  │^^^^^^^^^^^^^ ^^^^^^^   │",
        "- │Receiving: 12%          │",
        "+ │x Failed beta           │",
        "  │^^^^ ^^^^^^^^^          │",
        "- │Syncing [0/2]           │",
        "+ │Summary: 2 repos        │",
        "  │ ^^^^^^^^^^^^^^^        │",
    ]

    colored = format_vt_diff_lines(
        serialize_vt_snapshot(t_new),
        serialize_vt_snapshot(t_old),
        color=True,
        snapshot_style_fn=lambda s: f"OLD<{s}>",
        received_style_fn=lambda s: f"NEW<{s}>",
    )
    c0_idx = colored.index("OLD<- │Cloning into alpha...   │>")
    assert colored[c0_idx : c0_idx + 6] == [
        "OLD<- │Cloning into alpha...   │>",
        "NEW<+ │+ Synced alpha          │>",
        "OLD<- │Receiving: 12%          │>",
        "NEW<+ │x Failed beta           │>",
        "OLD<- │Syncing [0/2]           │>",
        "NEW<+ │Summary: 2 repos        │>",
    ]

    t_tall = Terminal(rows=4, cols=24)
    t_tall.feed(
        b"\x1b[32m+ Synced alpha\x1b[0m\r\n"
        b"\x1b[31mx Failed beta\x1b[0m\r\n"
        b"Summary: 2 repos\r\n"
        b"Done."
    )
    diff_tall = format_vt_diff_lines(
        serialize_vt_snapshot(t_tall),
        serialize_vt_snapshot(t_old),
    )
    tall_idx = diff_tall.index("+ │Done.                   │")
    assert not diff_tall[tall_idx + 1].lstrip(" ").startswith("│^")

    t_many_a = Terminal(rows=5, cols=10)
    t_many_a.feed(b"\x1b[1mKEEP\x1b[0m\r\n\x1b[31mA\x1b[0m")
    t_many_b = Terminal(rows=5, cols=10)
    t_many_b.feed(
        b"\x1b[1mKEEP\x1b[0m\r\n"
        b"\x1b[32mB\x1b[0m\r\n"
        b"\x1b[33mC\x1b[0m\r\n"
        b"\x1b[34mD\x1b[0m\r\n"
        b"\x1b[35mE\x1b[0m"
    )
    diff_many = format_vt_diff_lines(
        serialize_vt_snapshot(t_many_b),
        serialize_vt_snapshot(t_many_a),
    )
    styles_ln = next(ln for ln in diff_many if ln.startswith("styles: "))
    assert styles_ln == (
        "styles: r1[0..1]: fg=red -> "
        "r1[0..1]: fg=green, r2[0..1]: fg=yellow, r3[0..1]: fg=blue (+1 more)"
    )

    t_plain = Terminal(rows=1, cols=10)
    t_plain.feed(b"PLAIN")
    t_styled = Terminal(rows=1, cols=10)
    t_styled.feed(b"\x1b[32mPLAIN\x1b[0m")
    assert "styles: (none) -> r0[0..5]: fg=green" in format_vt_diff_lines(
        serialize_vt_snapshot(t_styled),
        serialize_vt_snapshot(t_plain),
    )
    assert "styles: r0[0..5]: fg=green -> (none)" in format_vt_diff_lines(
        serialize_vt_snapshot(t_plain),
        serialize_vt_snapshot(t_styled),
    )
    boxed = "┌─┐\n│A│\n│B│\n└─┘\nstyles:\n"
    reordered_a = boxed + "  r0[0..1]: fg=red\n  r1[0..1]: fg=blue"
    reordered_b = boxed + "  r1[0..1]: fg=blue\n  r0[0..1]: fg=red"
    assert (
        "styles: r0[0..1]: fg=red, r1[0..1]: fg=blue -> "
        "r1[0..1]: fg=blue, r0[0..1]: fg=red"
    ) in format_vt_diff_lines(reordered_b, reordered_a)

    # Guard against already-diffed (diff=) VT strings.
    base = Terminal(rows=2, cols=16)
    base.feed(b"[x] api   [ ] db\r\n1 selected")
    step1 = Terminal(rows=2, cols=16)
    step1.feed(b"[x] api   [x] db\r\n1 selected")
    step2 = Terminal(rows=2, cols=16)
    step2.feed(b"[ ] api   [x] db\r\n1 selected")
    d1 = serialize_vt_snapshot(vt_screen(step1, diff=base))
    d2 = serialize_vt_snapshot(vt_screen(step2, diff=base))
    adj_diff = format_vt_diff_lines(d2, d1)
    assert not any(ln.startswith("row ") for ln in adj_diff)
    plus_caret_idx = adj_diff.index("+   │ ^         ^    │")
    assert adj_diff[plus_caret_idx + 1] == "    │1 selected      │"


def test_format_vt_diff_lines_uses_viewport_row_indices() -> None:
    """Identical text on different rows cannot hide changes in place."""
    old = Terminal(rows=3, cols=5)
    old.feed(b"A\r\nB\r\nC")
    new = Terminal(rows=3, cols=5)
    new.feed(b"B\r\nC\r\nD")

    assert format_vt_diff_lines(
        serialize_vt_snapshot(new), serialize_vt_snapshot(old)
    ) == [
        "row 0 cols 0..1: 'A' -> 'B'",
        "row 1 cols 0..1: 'B' -> 'C'",
        "row 2 cols 0..1: 'C' -> 'D'",
        "  size=5x3 cursor=(2,1,vis=True) alt=False modes=[]",
        "  ┌─────┐",
        "- │A    │",
        "+ │B    │",
        "  │^    │",
        "- │B    │",
        "+ │C    │",
        "  │^    │",
        "- │C    │",
        "+ │D    │",
        "  │^    │",
        "  └─────┘",
    ]


def test_format_vt_diff_lines_uses_each_frames_display_width() -> None:
    """The same code point can occupy different columns in each frame."""
    old = Terminal(rows=1, cols=5)
    old.feed("AΩB".encode())
    cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    new = Terminal(rows=1, cols=5, profile=cjk)
    new.feed("AΩC".encode())

    assert format_vt_diff_lines(
        serialize_vt_snapshot(new), serialize_vt_snapshot(old)
    ) == [
        (
            "header: size=5x1 cursor=(0,3,vis=True) alt=False modes=[] -> "
            "size=5x1 cursor=(0,4,vis=True) alt=False modes=[]"
        ),
        "row 0 cols 2..4: 'B ' -> 'C'",
        "- size=5x1 cursor=(0,3,vis=True) alt=False modes=[]",
        "+ size=5x1 cursor=(0,4,vis=True) alt=False modes=[]",
        "  ┌─────┐",
        "- │AΩB  │",
        "+ │AΩC │",
        "  │  ^^ │",
        "  └─────┘",
    ]


def test_diff_respects_variation_width_when_ambiguous_width_also_fits() -> None:
    """Cell positions disambiguate widening by a selector and by a profile."""
    profile = Profile(unicode=UnicodeBehavior(vs16_always_wide=True))
    old = Terminal(rows=1, cols=5, profile=profile)
    old.feed("A\N{VARIATION SELECTOR-16}XΩ".encode())
    new = Terminal(rows=1, cols=5, profile=profile)
    new.feed("A\N{VARIATION SELECTOR-16}YΩ".encode())
    assert old.committed[0, 0].width == 2
    assert old.committed[0, 2].text == "X"

    before, after = serialize_vt_snapshot(old), serialize_vt_snapshot(new)
    changed = format_vt_diff_lines(after, before)
    assert changed[0] == "row 0 cols 2..3: 'X' -> 'Y'"
    assert "  │  ^  │" in changed
    assert serialize_vt_snapshot(vt_screen(new, diff=old)).splitlines()[0] == changed[0]
    assert before.endswith('columns: {"0":[2,0,1,1,1]}')

    legacy = format_vt_diff_lines(
        after.partition("\ncolumns: ")[0], before.partition("\ncolumns: ")[0]
    )
    assert not any(line.startswith("row ") or "^" in line for line in legacy)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"], ids=("LS", "PS"))
def test_vt_frame_with_unicode_separator_keeps_physical_row(separator: str) -> None:
    """Unicode separators inside a screen cell do not end the stored row."""
    old = Terminal(rows=1, cols=6)
    old.feed_str(f"A{separator}X")
    new = Terminal(rows=1, cols=6)
    new.feed_str(f"A{separator}Y")
    assert old.committed[0, 1].text == separator

    lines = format_vt_diff_lines(serialize_vt_snapshot(new), serialize_vt_snapshot(old))
    assert lines[0] == "row 0 cols 2..3: 'X' -> 'Y'"
    assert f"- │A{separator}X   │" in lines
    assert "  │  ^   │" in lines
    assert (
        format_vt_diff_lines(
            serialize_vt_snapshot(new).replace("\n", "\r\n"),
            serialize_vt_snapshot(old).replace("\n", "\r\n"),
        )
        == lines
    )


def test_format_vt_diff_lines_preserves_wrap_only_change() -> None:
    """A wide character at the right edge can change only the wrap flag."""
    old = Terminal(rows=2, cols=3)
    old.feed("AB\r\n界".encode())
    new = Terminal(rows=2, cols=3)
    new.feed("AB界".encode())

    assert format_vt_diff_lines(
        serialize_vt_snapshot(new), serialize_vt_snapshot(old)
    ) == [
        "  size=3x2 cursor=(1,2,vis=True) alt=False modes=[]",
        "  ┌───┐",
        "- │AB │",
        "+ │AB │W",
        "  │界 │",
        "  └───┘",
    ]


def test_format_vt_diff_lines_nested_diff_boxes_and_strict_styles() -> None:
    """Diffing ``vt_screen(..., diff=...)`` ignores inner ``^`` carets as rows."""
    base = Terminal(rows=2, cols=16)
    base.feed(b"[x] api   [ ] db\r\n1 selected")
    step1 = Terminal(rows=2, cols=16)
    step1.feed(b"[x] api   [x] db\r\n2 selected")
    step2 = Terminal(rows=2, cols=16)
    step2.feed(b"[ ] api   [x] db\r\n1 selected")

    d1 = serialize_vt_snapshot(vt_screen(step1, diff=base))
    d2 = serialize_vt_snapshot(vt_screen(step2, diff=base))
    meta_diff = format_vt_diff_lines(d2, d1)
    assert not any(ln.startswith("row ") and "^" in ln for ln in meta_diff)

    step1_r0 = Terminal(rows=2, cols=16)
    step1_r0.feed(b"[x] api   [x] db\r\n1 selected")
    d1_r0 = serialize_vt_snapshot(vt_screen(step1_r0, diff=base))
    adj_diff = format_vt_diff_lines(d2, d1_r0)
    assert not any(ln.startswith("row ") for ln in adj_diff)
    plus_caret_idx = adj_diff.index("+   │ ^         ^    │")
    assert adj_diff[plus_caret_idx + 1] == "    │1 selected      │"

    compact_d1 = "\n".join(
        format_vt_diff_lines(
            serialize_vt_snapshot(step1_r0),
            serialize_vt_snapshot(base),
            context_lines=0,
        )
    )
    compact_d2 = "\n".join(
        format_vt_diff_lines(
            serialize_vt_snapshot(step2),
            serialize_vt_snapshot(base),
            context_lines=0,
        )
    )
    compact_adj = format_vt_diff_lines(compact_d2, compact_d1)
    assert compact_adj[-1] == "+   │ ^         ^    │"

    non_vt_a = "dict({\n  'cfg': '''\n    styles:\n      theme: dark\n  ''',\n})"
    non_vt_b = "dict({\n  'cfg': '''\n    styles:\n      theme: light\n  ''',\n})"
    assert not any(
        ln.startswith("styles:") for ln in format_vt_diff_lines(non_vt_b, non_vt_a)
    )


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
        for _ in range(100):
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


def test_pathlike_literal_scrubbers_and_validation(
    tmp_path: pathlib.Path,
) -> None:
    """``os.PathLike`` scrubbers escape literal paths without URI magic."""
    win_tmp = pathlib.PureWindowsPath(r"C:\Users\runner\Temp\test[0]")
    win_uri = "file:///C:/Users/runner/Temp/test%5B0%5D"

    t_win = Terminal(rows=4, cols=60)
    t_win.feed_str(
        "raw=C:\\Users\\runner\\Temp\\test[0]\\a.log\r\n"
        "low=c:/Users/runner/Temp/test[0]/a.log\r\n"
        "mix=C:\\Users/runner/Temp\\test[0]\\a.log\r\n"
        f"uri={win_uri}/a.log"
    )
    out_literal_only = serialize_vt_snapshot(t_win, scrubbers=[(win_tmp, "<TMP>")])
    assert r"│raw=<TMP>\a.log" in out_literal_only
    assert "│low=<TMP>/a.log" in out_literal_only
    assert r"│mix=<TMP>\a.log" in out_literal_only
    # Percent-encoded [0] in file:// URI stays untouched without explicit as_uri() rule.
    assert "test%5B0%5D" in out_literal_only

    out_with_uri = serialize_vt_snapshot(
        t_win,
        scrubbers=[
            (re.escape(win_uri), "file://<TMP>"),
            (win_tmp, "<TMP>"),
        ],
    )
    assert "│uri=file://<TMP>/a.log" in out_with_uri

    unc_tmp = pathlib.PureWindowsPath(r"\\srv\share\dir[0]")
    t_unc = Terminal(rows=1, cols=40)
    t_unc.feed_str(r"unc=\\srv\share\dir[0]\ok")
    assert r"│unc=<UNC>\ok" in serialize_vt_snapshot(
        t_unc, scrubbers=[(unc_tmp, "<UNC>")]
    )

    meta_dir = tmp_path / "test_sync[jobs=2]" / "c++"
    meta_uri = meta_dir.as_uri()
    literal = f"dir={meta_dir}/out(1).log pid=42"
    uri = f"uri={meta_uri}/out"
    t_posix = Terminal(rows=2, cols=max(len(line.encode()) for line in (literal, uri)))
    t_posix.feed_str(f"{literal}\r\n{uri}")
    out_posix = serialize_vt_snapshot(
        vt_screen(
            t_posix,
            scrubbers=[
                (re.escape(meta_uri), "file://<WORK>"),
                (meta_dir, "<WORK>"),
                (r"\(\d+\)", "(<N>)"),
                (re.compile(r"pid=\d+"), "pid=<PID>"),
            ],
        )
    )
    assert "│dir=<WORK>/out(<N>).log pid=<PID>" in out_posix
    assert "│uri=file://<WORK>/out" in out_posix

    class _EmptyPath:
        def __fspath__(self) -> str:
            return ""

    class _BytesPath:
        def __fspath__(self) -> bytes:
            return b"/tmp/raw"

    with pytest.raises(ValueError, match="must not be empty"):
        serialize_vt_snapshot(t_posix, scrubbers=[(_EmptyPath(), "<TMP>")])
    with pytest.raises(TypeError, match="PathLike"):
        serialize_vt_snapshot(t_posix, scrubbers=[(_BytesPath(), "<TMP>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="bytes pattern"):
        serialize_vt_snapshot(t_posix, scrubbers=[(re.compile(b"raw"), "<B>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="scrubber"):
        serialize_vt_snapshot(t_posix, scrubbers=[(123, "<X>")])  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("path", "visible", "expected"),
    [
        (
            pathlib.PureWindowsPath(r"C:\Temp\run[0]"),
            r"C:\Temp\run[0]\log",
            r"<TMP>\log",
        ),
        (
            pathlib.PureWindowsPath(r"C:\Temp\run[0]"),
            r"c:\Temp/run[0]/log",
            "<TMP>/log",
        ),
        (pathlib.PureWindowsPath("C:run[0]"), "c:run[0]/log", "<TMP>/log"),
        (
            pathlib.PureWindowsPath(r"\\srv\share\run[0]"),
            "//srv/share/run[0]/log",
            "<TMP>/log",
        ),
        (
            pathlib.PureWindowsPath(r"C:\Temp\run[0]"),
            "C:/temp/run[0]/log",
            "C:/temp/run[0]/log",
        ),
        (
            pathlib.PurePosixPath(r"/tmp/run[0]\c++"),
            r"/tmp/run[0]\c++/log",
            "<TMP>/log",
        ),
        (
            pathlib.PurePosixPath(r"/tmp/run[0]\c++"),
            "/tmp/run[0]/c++/log",
            "/tmp/run[0]/c++/log",
        ),
        (
            pathlib.PurePosixPath("/tmp/run"),
            "file:///tmp/run/log",
            "file:///tmp/run/log",
        ),
        (pathlib.PurePosixPath("/tmp/run"), "file:/tmp/run", "file:/tmp/run"),
        (
            pathlib.PurePosixPath("/tmp/run"),
            "https://x?q=/tmp/run",
            "https://x?q=/tmp/run",
        ),
        (pathlib.PurePosixPath("/tmp/run"), "x:/tmp/run", "x:/tmp/run"),
        (pathlib.PurePosixPath("/tmp/run"), "X:one/tmp/run", "X:one/tmp/run"),
        (pathlib.PureWindowsPath("X:/tmp"), "z:one/x:/tmp", "z:one/x:/tmp"),
        (pathlib.PurePosixPath("file"), "file:", "file:"),
        (pathlib.PurePosixPath("/tmp/a:b"), "/tmp/a:b", "<TMP>"),
        (pathlib.PurePosixPath("file=/tmp"), "file=/tmp", "<TMP>"),
        (pathlib.PurePosixPath("dir=file:/tmp"), "dir=file:/tmp", "dir=file:/tmp"),
    ],
)
def test_pathlike_scrubbers_match_literal_paths(
    path: pathlib.PurePath, visible: str, expected: str
) -> None:
    """Match literal path spellings with Windows separator and drive variants."""
    term = Terminal(rows=1, cols=32)
    term.feed_str(f"dir={visible}")
    rendered = serialize_vt_snapshot(term, scrubbers=[(path, "<TMP>")])
    row = f"dir={expected}"
    assert rendered.splitlines() == [
        f"size=32x1 cursor=(0,{len(row)},vis=True) alt=False modes=[]",
        "┌" + "─" * 32 + "┐",
        f"│{row:<32}│",
        "└" + "─" * 32 + "┘",
    ]


def test_pathlike_scrubbers_leave_uri_encoding_to_caller(
    tmp_path: pathlib.Path,
) -> None:
    """Scrub a real ``tmp_path`` and let a caller-supplied regex match its URI."""
    path = tmp_path / "run[0]" / "c++"
    uri = path.as_uri()
    lines = [f"dir={path}/out(1).log pid=42", f"uri={uri}/out"]
    term = Terminal(rows=2, cols=2 * max(map(len, lines)))
    term.feed_str("\r\n".join(lines))
    view = vt_screen(
        term,
        scrubbers=[
            (path, "<TMP>"),
            (r"\(\d+\)", "(<N>)"),
            (re.compile(r"pid=\d+"), "pid=<PID>"),
        ],
    )
    rendered = serialize_vt_snapshot(view)
    assert "│dir=<TMP>/out(<N>).log pid=<PID>" in rendered
    assert f"│uri={uri}/out" in rendered
    explicit = serialize_vt_snapshot(view, scrubbers=[(re.escape(uri), "<URI>")])
    assert "│uri=<URI>/out" in explicit
    assert term.text == "\n".join(lines)


def test_path_scrubbers_skip_uri_spans() -> None:
    """Leave the URI intact between two matches, including its displayed Unicode."""
    path = pathlib.PurePosixPath("/tmp/run")
    uri = "https://host/日/tmp/run"
    term = Terminal(rows=1, cols=48)
    term.feed_str(f"{path} {uri} {path}")
    frame = term.snapshot()
    view = vt_screen(frame, scrubbers=[(path, "X")])
    plain = serialize_vt_snapshot(view)
    assert plain.splitlines() == [
        "size=48x1 cursor=(0,27,vis=True) alt=False modes=[]",
        "┌" + "─" * 48 + "┐",
        "│X https://host/日/tmp/run X" + " " * 21 + "│",
        "└" + "─" * 48 + "┘",
    ]
    explicit = serialize_vt_snapshot(view, scrubbers=[(re.escape(uri), "URI")])
    assert explicit.splitlines() == [
        "size=48x1 cursor=(0,7,vis=True) alt=False modes=[]",
        "┌" + "─" * 48 + "┐",
        "│X URI X" + " " * 41 + "│",
        "└" + "─" * 48 + "┘",
    ]


_URI_SCRUBBERS = ((pathlib.PurePosixPath("/tmp/run"), "<P>"),)
_URI_TOP = "┌──────────┐"
_URI_BOTTOM = "└──────────┘"


@pytest.mark.parametrize("alternate", [False, True], ids=["primary", "alternate"])
@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_wrapped_uri_uses_the_retained_frame(alternate: bool, split: bool) -> None:
    """Keep styled URI cells in both buffers and in crops of the original frame."""
    term = Terminal(rows=2, cols=10)
    wire = (b"\x1b[?1049h" if alternate else b"") + b"\x1b[32mfile:///ab/tmp/run\x1b[0m"
    for chunk in tuple(bytes([byte]) for byte in wire) if split else (wire,):
        term.feed(chunk)
    frame = term.snapshot()
    assert frame.lines == ("file:///ab", "/tmp/run")
    assert tuple(row.wrapped for row in frame) == (True, False)
    assert (frame.cursor.row, frame.cursor.col) == (1, 8)

    box = [_URI_TOP, "│file:///ab│W", "│/tmp/run  │", _URI_BOTTOM]
    expected = [
        f"size=10x2 cursor=(1,8,vis=True) alt={alternate} modes=[]",
        *box,
        "styles:",
        "  r0[0..10]: fg=green",
        "  r1[0..8]: fg=green",
    ]
    for source in (term, term.screen, frame):
        assert (
            serialize_vt_snapshot(source, scrubbers=_URI_SCRUBBERS).splitlines()
            == expected
        )

    crop = (1, 2, 0, 10)
    expected_crop = [
        "size=10x1 region=True",
        _URI_TOP,
        "│/tmp/run  │",
        _URI_BOTTOM,
        "styles:",
        "  r0[0..8]: fg=green",
    ]
    for source in (term, term.screen, frame, frame[0:2]):
        assert (
            serialize_vt_snapshot(
                vt_screen(source, region=crop, scrubbers=_URI_SCRUBBERS)
            ).splitlines()
            == expected_crop
        )

    assert serialize_vt_snapshot(frame[0:2], scrubbers=_URI_SCRUBBERS).splitlines()[
        2:4
    ] == [
        "│file:///ab│",
        "│/tmp/run  │",
    ]
    assert (
        serialize_vt_snapshot(frame[1:2], scrubbers=_URI_SCRUBBERS).splitlines()[2]
        == "│<P>       │"
    )

    explicit = vt_screen(
        frame,
        region=crop,
        scrubbers=[*_URI_SCRUBBERS, (re.compile(r"^/tmp/run$"), "<URI>")],
    )
    assert serialize_vt_snapshot(explicit).splitlines()[2:] == [
        "│<URI>     │",
        _URI_BOTTOM,
        "styles:",
        "  r0[0..5]: fg=green",
    ]
    term.feed(b"\x1b[2;1HX")
    assert frame.lines == ("file:///ab", "/tmp/run")
    assert frame.cursor.col == 8
    assert (
        serialize_vt_snapshot(frame, scrubbers=_URI_SCRUBBERS).splitlines() == expected
    )


def test_horizontal_crop_uses_captured_uri_prefix() -> None:
    """A horizontal region can still see the URI prefix in its backing row."""
    term = Terminal(rows=1, cols=16)
    term.feed(b"\x1b[32mfile:///tmp/run")
    frame = term.snapshot()
    for target in (frame[0:1, 7:15], vt_screen(frame, region=(0, 1, 7, 15))):
        assert serialize_vt_snapshot(target, scrubbers=_URI_SCRUBBERS).splitlines() == [
            "size=8x1 region=True",
            "┌────────┐",
            "│/tmp/run│",
            "└────────┘",
            "styles:",
            "  r0[0..8]: fg=green",
        ]


def test_uri_stops_at_a_hard_row_boundary() -> None:
    """A hard line break starts a separate path match."""
    term = Terminal(rows=2, cols=10)
    term.feed(b"file:///ab\r\n/tmp/run")
    assert not term.snapshot()[0].wrapped
    result = serialize_vt_snapshot(
        vt_screen(term, region=(1, 2, 0, 10), scrubbers=_URI_SCRUBBERS)
    )
    assert result.splitlines() == [
        "size=10x1 region=True",
        _URI_TOP,
        "│<P>       │",
        _URI_BOTTOM,
    ]


@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_wide_wrap_spacer_keeps_its_uri_context(split: bool) -> None:
    """A wide wrap spacer contributes no character to the URI."""
    term = Terminal(rows=2, cols=10)
    wire = b"\x1b[32mfile:///x" + "界/tmp/run".encode() + b"\x1b[0m"
    for chunk in tuple(bytes([byte]) for byte in wire) if split else (wire,):
        term.feed(chunk)
    frame = term.snapshot()
    assert frame[0].wrapped
    assert frame[0, 9].width == 0 and frame[1, 0].width == 2
    assert frame.cursor.pending_wrap
    assert serialize_vt_snapshot(frame, scrubbers=_URI_SCRUBBERS).splitlines() == [
        "size=10x2 cursor=(1,9,vis=True) alt=False modes=[]",
        _URI_TOP,
        "│file:///x │W",
        "│界/tmp/run│",
        _URI_BOTTOM,
        "styles:",
        "  r0[0..10]: fg=green",
        "  r1[0..10]: fg=green",
    ]


def test_one_column_uri_keeps_the_last_cell() -> None:
    """A captured wrap can join one-column rows for URI recognition."""
    term = Terminal(rows=9, cols=1)
    term.feed(b"file:///x")
    region = vt_screen(term, region=(-1, 9, 0, 1))
    assert serialize_vt_snapshot(
        region, scrubbers=[(pathlib.PurePosixPath("x"), "Y")]
    ).splitlines() == ["size=1x1 region=True", "┌─┐", "│x│", "└─┘"]


@pytest.mark.parametrize(
    ("visible", "expected"),
    [
        (r"C:\Temp\run", "<P>"),
        (r"c:\Temp\run", r"c:\Temp\run"),
        ("C:/Temp/run", "C:/Temp/run"),
    ],
)
def test_generic_path_provider_matches_its_exact_drive_spelling(
    visible: str, expected: str
) -> None:
    """Generic path providers match the exact spelling they supply."""

    class CurrentPath:
        def __fspath__(self) -> str:
            return r"C:\Temp\run"

    term = Terminal(rows=1, cols=20)
    term.feed_str(visible)
    actual = serialize_vt_snapshot(term, scrubbers=[(CurrentPath(), "<P>")])
    assert actual.splitlines()[2] == f"│{expected:20}│"


def test_posix_drive_like_path_respects_a_one_letter_uri_scheme() -> None:
    """A POSIX spelling with a slash uses the captured URI boundary."""
    term = Terminal(rows=1, cols=16)
    visible = "x:/tmp/run"
    term.feed_str(visible)
    rule = (pathlib.PurePosixPath(visible), "X")
    result = serialize_vt_snapshot(term, scrubbers=[rule])
    assert result.splitlines()[2] == f"│{visible:16}│"


def test_empty_file_uri_is_not_a_literal_path() -> None:
    """The URI guard recognizes an empty URI path."""
    term = Terminal(rows=1, cols=8)
    term.feed(b"file:")
    result = serialize_vt_snapshot(
        term, scrubbers=[(pathlib.PurePosixPath("file"), "X")]
    )
    assert result.splitlines()[2] == "│file:   │"


def test_literal_after_a_uri_remains_a_match() -> None:
    """A rejected overlap leaves later literal matches available."""
    term = Terminal(rows=1, cols=24)
    term.feed(b"https://h/x /x /x")
    result = serialize_vt_snapshot(
        term, scrubbers=[(pathlib.PurePosixPath("/x /x"), "X")]
    )
    assert result.splitlines()[2] == f"│{'https://h/x X':24}│"


def test_crop_does_not_create_a_uri_boundary() -> None:
    """An unchanged regex edit leaves a cropped token boundary intact."""
    term = Terminal(rows=1, cols=24)
    term.feed(b"/parent/file:/tmp/run")
    crop = term.snapshot()[0:1, 8:21]
    result = serialize_vt_snapshot(
        crop, scrubbers=[(re.compile("$"), ""), *_URI_SCRUBBERS]
    )
    assert result.splitlines()[2] == f"│{'file:<P>':13}│"


def test_cropped_token_boundary_survives_an_unrelated_edit() -> None:
    """An unrelated regex replacement preserves the captured scheme boundary."""
    term = Terminal(rows=1, cols=26)
    term.feed(b"/parent/file:/tmp/run ABC")
    source = term.snapshot()[0:1, 8:25]
    rendered = serialize_vt_snapshot(
        source, scrubbers=[(r"ABC", "DEF"), (pathlib.PurePosixPath("/tmp/run"), "<P>")]
    )
    assert rendered.splitlines()[2] == "│file:<P> DEF     │"


def test_new_uri_text_after_a_regex_stays_literal() -> None:
    """A path rule respects URI text introduced by an earlier regex."""
    term = Terminal(rows=1, cols=18)
    term.feed(b"form=/tmp/run")
    rendered = serialize_vt_snapshot(
        term,
        scrubbers=[(r"^form=", "file:"), (pathlib.PurePosixPath("/tmp/run"), "<P>")],
    )
    assert rendered.splitlines()[2] == "│file:/tmp/run     │"


def test_hidden_uri_prefix_survives_a_width_change() -> None:
    """Track original cells when a replacement shifts the candidate columns."""
    term = Terminal(rows=1, cols=40)
    term.feed(b"file:///host/old/tmp/run /tmp/run")
    source = term.snapshot()[0:1, 13:35]
    rendered = serialize_vt_snapshot(
        source,
        scrubbers=[(r"^old", "longer"), (pathlib.PurePosixPath("/tmp/run"), "<P>")],
    )
    assert rendered.splitlines()[2] == f"│{'longer/tmp/run <P>':22}│"


def test_hidden_uri_suffix_keeps_the_scheme_after_a_width_change() -> None:
    """The backing row still identifies a scheme whose colon is outside the crop."""
    term = Terminal(rows=1, cols=22)
    term.feed(b"tag file:/tmp/run")
    source = term.snapshot()[0:1, 0:8]
    rendered = serialize_vt_snapshot(
        source, scrubbers=[(r"^tag", ""), (pathlib.PurePosixPath("file"), "<P>")]
    )
    assert rendered.splitlines()[2] == "│ file   │"


def test_path_view_equality_uses_the_matcher() -> None:
    """Matching drive spellings share a view, while path components retain case."""
    term = Terminal(rows=1, cols=16)
    term.feed_str("C:/Temp/job")
    path = pathlib.PureWindowsPath("C:/Temp")
    view = vt_screen(term, scrubbers=[(path, "X")])
    drive = vt_screen(term, scrubbers=[(pathlib.PureWindowsPath("c:/Temp"), "X")])
    component = vt_screen(term, scrubbers=[(pathlib.PureWindowsPath("C:/temp"), "X")])
    assert view.scrubbers[0][0] is path
    assert view == drive
    assert len({view, drive, component}) == 2
    assert "│X/job           │" in serialize_vt_snapshot(view)
    assert "│C:/Temp/job     │" in serialize_vt_snapshot(component)


def test_a_diff_resolves_each_path_provider_once() -> None:
    """Both frames in a diff share the same spelling from a path provider."""

    class CurrentPath:
        def __init__(self) -> None:
            self.names = iter(("/first", "/second"))

        def __fspath__(self) -> str:
            return next(self.names)

    term = Terminal(rows=1, cols=16)
    term.feed_str("/first")
    snap = term.snapshot()
    assert (
        serialize_vt_snapshot(
            vt_screen(snap, diff=snap), scrubbers=[(CurrentPath(), "X")]
        )
        == "(unchanged)"
    )
    view = vt_screen(term, diff=snap, scrubbers=[(CurrentPath(), "X")])
    assert serialize_vt_snapshot(view) == "(unchanged)"
    assert serialize_vt_snapshot(view) == "(unchanged)"


def test_scrubber_pattern_validation() -> None:
    """Reject empty or non-text path spellings and invalid pattern types."""

    class _EmptyPath:
        def __fspath__(self) -> str:
            return ""

    class _BytesPath:
        def __fspath__(self) -> bytes:
            return b"/tmp/raw"

    term = Terminal(rows=1, cols=8)
    with pytest.raises(ValueError, match="must not be empty"):
        serialize_vt_snapshot(term, scrubbers=[(_EmptyPath(), "<TMP>")])
    with pytest.raises(TypeError, match="PathLike"):
        serialize_vt_snapshot(term, scrubbers=[(_BytesPath(), "<TMP>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="bytes pattern"):
        serialize_vt_snapshot(term, scrubbers=[(re.compile(b"raw"), "<B>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="scrubber"):
        serialize_vt_snapshot(term, scrubbers=[(123, "<X>")])  # ty: ignore[invalid-argument-type]


def test_supports_vt_target_boundary_screen_profile_and_strided_buffers() -> None:
    """``testing`` stays ``contrib``-free and handles ``Screen.profile`` + strides."""
    import asyncio

    from libvt.aio import AsyncTerminalStream
    from libvt.contrib.tmux.control import (
        TmuxControlParser,
        unescape_tmux_control_output,
    )
    from libvt.testing import SupportsVtTarget, _extract_target

    class _ObjWithRequiredArgSnapshot:
        def snapshot(self, path: str) -> str:
            return path

    assert _extract_target(_ObjWithRequiredArgSnapshot()) is None
    assert _extract_target(Terminal) is None
    assert _extract_target(SupportsVtTarget) is None

    async def _check_stream_target() -> None:
        stream = AsyncTerminalStream(asyncio.StreamReader(), rows=1, cols=8)
        assert isinstance(stream, SupportsVtTarget)
        stream.terminal.feed(b"live")
        assert "│live    │" in serialize_vt_snapshot(stream)

    asyncio.run(_check_stream_target())

    cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    term = Terminal(rows=1, cols=4, profile=cjk)
    term.feed_str("A±B")
    assert term.screen.profile == cjk
    assert term.screen.is_alt is False
    assert serialize_vt_snapshot(term.screen) == serialize_vt_snapshot(term)

    strided = memoryview(b"hXeYlZlWo")[::2]
    rec = FlightRecorder()
    t_buf = Terminal(rows=1, cols=10, recorder=rec)
    t_buf.feed(strided)
    assert t_buf.text == "hello"
    assert rec.tail() == b"hello"
    t_step = Terminal(rows=1, cols=10)
    step = t_step.feed_until(strided)
    assert step.offset == 5 and t_step.text == "hello"
    from libvt.parser import Print

    act = Parser().feed(strided)[0]
    assert isinstance(act, Print) and act.text == "hello"
    assert unescape_tmux_control_output(strided) == b"hello"
    ctrl_ev = TmuxControlParser().feed(memoryview(b"%XeYxZiWtW\n")[::2])
    assert len(ctrl_ev) == 1


@pytest.mark.parametrize(
    ("open_chunks", "close_chunks"),
    [
        ((b"OLD\x1b[?2026h\rNEW",), (b"\x1b[?2026l",)),
        (
            (b"OLD\x1b[?", b"2026", b"h\rNE", b"W"),
            (b"\x1b[?20", b"26l"),
        ),
        (
            tuple(bytes([byte]) for byte in b"OLD\x1b[?2026h\rNEW"),
            tuple(bytes([byte]) for byte in b"\x1b[?2026l"),
        ),
    ],
    ids=["whole", "split-control", "one-byte"],
)
def test_testing_helpers_working_and_committed_frames_during_sync_output(
    open_chunks: tuple[bytes, ...],
    close_chunks: tuple[bytes, ...],
) -> None:
    """Assertion helpers read working frames while serializers read committed frames."""
    term = Terminal(rows=1, cols=6)
    for chunk in open_chunks:
        term.feed(chunk)

    expected_old_box = "┌──────┐\n│OLD   │\n└──────┘"
    expected_new_box = "┌──────┐\n│NEW   │\n└──────┘"
    expected_old_snap = (
        "size=6x1 cursor=(0,3,vis=True) alt=False modes=[]\n" + expected_old_box
    )
    expected_new_snap = (
        "size=6x1 cursor=(0,3,vis=True) alt=False modes=[]\n" + expected_new_box
    )

    assert_screen(term, "NEW", cursor=(0, 3))
    assert_screen(term.snapshot(), "NEW", cursor=(0, 3))
    assert_screen(term.committed, "OLD", cursor=(0, 3))
    with pytest.raises(ScreenAssertionError):
        assert_screen(term, "OLD")
    with pytest.raises(ScreenAssertionError):
        assert_screen(term.committed, "NEW")

    assert_screen_box(term, expected_new_box, cursor=(0, 3))
    assert_screen_box(term.snapshot(), expected_new_box, cursor=(0, 3))
    assert_screen_box(term.committed, expected_old_box, cursor=(0, 3))
    with pytest.raises(ScreenAssertionError):
        assert_screen_box(term, expected_old_box)
    with pytest.raises(ScreenAssertionError):
        assert_screen_box(term.committed, expected_new_box)

    assert format_screen_box(term) == expected_new_box
    assert format_screen_box(term.snapshot()) == expected_new_box
    assert format_screen_box(term.committed) == expected_old_box

    assert serialize_vt_snapshot(term) == expected_old_snap
    assert serialize_vt_snapshot(vt_screen(term)) == expected_old_snap
    assert serialize_vt_snapshot(term.committed) == expected_old_snap
    assert serialize_vt_snapshot(vt_screen(term.committed)) == expected_old_snap
    assert serialize_vt_snapshot(term.snapshot()) == expected_new_snap
    assert serialize_vt_snapshot(vt_screen(term.snapshot())) == expected_new_snap
    assert (
        "row 0 cols 0..3: 'OLD' -> 'NEW'"
        in serialize_vt_snapshot(vt_screen(term.snapshot(), diff=term)).splitlines()[0]
    )

    for chunk in close_chunks:
        term.feed(chunk)

    assert_screen(term, "NEW", cursor=(0, 3))
    assert_screen(term.committed, "NEW", cursor=(0, 3))
    assert_screen_box(term.committed, expected_new_box, cursor=(0, 3))
    assert format_screen_box(term.committed) == expected_new_box
    assert serialize_vt_snapshot(term) == expected_new_snap
    assert serialize_vt_snapshot(vt_screen(term)) == expected_new_snap


def test_serialize_retained_live_region_across_scroll_and_reflow() -> None:
    """Boxed serializers read live coordinates from retained regions after scrolls."""
    term = Terminal(rows=3, cols=6)
    term.feed(b"\x1b[31mA0000\x1b[0m\r\n\x1b[32mB1111\x1b[0m\r\n\x1b[34mC2222\x1b[0m")
    live_full = term[:]
    live_crop = term[:, 1:5]
    frozen_full = term.committed[:]
    frozen_crop = term.committed[:, 1:5]

    term.feed(b"\r\n\x1b[35mD3333\x1b[0m")
    assert serialize_vt_snapshot(live_full) == serialize_vt_snapshot(term[:])
    assert serialize_vt_snapshot(live_full) == (
        "size=6x3 region=True\n"
        "┌──────┐\n"
        "│B1111 │\n"
        "│C2222 │\n"
        "│D3333 │\n"
        "└──────┘\n"
        "styles:\n"
        "  r0[0..5]: fg=green\n"
        "  r1[0..5]: fg=blue\n"
        "  r2[0..5]: fg=magenta"
    )
    assert serialize_vt_snapshot(
        vt_screen(live_crop, region=(0, 2, 1, 3))
    ) == serialize_vt_snapshot(vt_screen(term.screen, region=(0, 2, 2, 4)))
    assert "│11│\n│22│" in serialize_vt_snapshot(
        vt_screen(live_crop, region=(0, 2, 1, 3))
    )
    assert "│A0000 │" in serialize_vt_snapshot(frozen_full)
    assert "│0000│" in serialize_vt_snapshot(frozen_crop)
    assert "row 0 cols 0..4" in serialize_vt_snapshot(
        vt_screen(live_crop, diff=frozen_crop)
    )

    # Reflow shrink updates serialized retained live regions; assertions track ?2026.
    term.resize(rows=2, cols=4, reflow=True)
    assert serialize_vt_snapshot(live_full) == serialize_vt_snapshot(term[:])
    assert serialize_vt_snapshot(live_crop) == serialize_vt_snapshot(term[:, 1:5])

    term.feed(b"\x1b[?2026h\r\nWAIT")
    assert_screen(term.committed, "D333\n3", cursor=(1, 1))
    assert_screen_box(
        term.committed,
        """
        ┌────┐
        │D333│W
        │3   │
        └────┘
        """,
        cursor=(1, 1),
    )
    assert "│WAIT│" in serialize_vt_snapshot(live_full)
    term.feed(b"\x1b[?2026l")
    assert_screen(term.committed, "3\nWAIT", cursor=(1, 3))
    assert term.committed.cursor.pending_wrap is True

    # Wide CJK crop-edge clipping, inverted empty slice, and shrunk cols < start.
    cjk_term = Terminal(rows=2, cols=6)
    cjk_term.feed("a日本b\r\nx漢y字".encode())
    cjk_mid = cjk_term[:, 2:4]
    cjk_inv = cjk_term[2:1, :]
    cjk_term.feed("\r\n漢a本b".encode())
    assert serialize_vt_snapshot(cjk_mid) == (
        "size=2x2 region=True\n┌──┐\n│ y│\n│a │\n└──┘"
    )
    assert serialize_vt_snapshot(cjk_inv) == (
        "size=6x0 region=True\n┌──────┐\n└──────┘"
    )
    cjk_term.resize(rows=1, cols=1, reflow=False)
    assert serialize_vt_snapshot(cjk_mid) == "size=0x1 region=True\n┌┐\n││\n└┘"


@pytest.mark.parametrize(
    ("cols", "actual", "expected", "cjk", "column", "shown_expected", "shown_actual"),
    [
        (6, "ab", "a\u0301b", False, 0, "'a\u0301'", "'a'"),
        (6, "a\u0301b", "ab", False, 0, "'a'", "'a\u0301'"),
        (1, "a", "a\u0301", False, 0, "'a\u0301'", "'a'"),
        (1, "a\u0301", "a", False, 0, "'a'", "'a\u0301'"),
        (4, "Ωab", "Ωa\u0301b", True, 2, "'a\u0301'", "'a'"),
        (4, "Ωa\u0301b", "Ωab", True, 2, "'a'", "'a\u0301'"),
        (5, "\x1b[?2027l🇺🇬z", "🇺🇸z", False, 1, "'🇸'", "'🇬'"),
        (5, "\x1b[?2027l🇺🇸a\u0301", "🇺🇸a", False, 2, "'a'", "'a\u0301'"),
        (6, "\x1b[?2027l©️a\x1b[?2027h", "©️b", False, 1, "'b'", "'a'"),
        (4, "日X ", "日X", False, 3, "padding", "' '"),
        (4, "日X", "日X ", False, 3, "' '", "padding"),
        (2, "日", "日 ", False, 2, "' '", "outside the viewport"),
    ],
)
def test_screen_difference_uses_complete_glyphs_and_stored_columns(
    cols: int,
    actual: str,
    expected: str,
    cjk: bool,
    column: int,
    shown_expected: str,
    shown_actual: str,
) -> None:
    """Locate the difference at the captured cell's physical column."""
    term = Terminal(
        rows=1,
        cols=cols,
        profile=Profile(unicode=UnicodeBehavior(ambiguous_width=2 if cjk else 1)),
    )
    term.feed_str(actual)
    snap = term.snapshot()
    with pytest.raises(ScreenAssertionError) as error:
        assert_screen(snap, [expected])
    assert str(error.value).splitlines()[2] == (
        f"First difference at row 0, column {column}: "
        f"expected {shown_expected}, actual {shown_actual}"
    )


def test_screen_difference_uses_padding_column_before_wide_wrap() -> None:
    """A wide-wrap spacer leaves room for the expected last cell in the preview."""
    term = Terminal(rows=2, cols=4)
    term.feed_str("abc日")
    snap = term.snapshot()
    assert snap[0].wrapped
    assert snap[0:2, 2:4].lines == ("c", "")
    with pytest.raises(ScreenAssertionError) as error:
        assert_screen(snap, ["abcX", "日"])
    assert str(error.value).splitlines()[2] == (
        "First difference at row 0, column 3: expected 'X', actual padding"
    )


def test_pytest_failure_replays_ordered_resize_and_written_space(
    tmp_path: pathlib.Path,
) -> None:
    """Replay a failing assertion from outside the original working directory."""
    script = tmp_path / "test_example.py"
    example = pathlib.Path(__file__).resolve().parents[1] / "examples/replay_prompt.py"
    shutil.copyfile(example, script)
    outdir = tmp_path / "artifacts"
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            str(config),
            f"--vt-replay-dir={outdir}",
            str(script),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "row 0, column 4" in result.stdout, result.stdout
    assert "actual ' '" in result.stdout
    (artifact,) = outdir.glob("*.json")
    record = json.loads(artifact.read_text(encoding="utf-8"))
    assert record["expected"] == ["   X"]
    assert record["actual"] == ["   X ", ""]
    assert record["encoding"] == "utf-8"
    assert record["events"][:5] == [
        ["resize", 2, 4, False],
        ["feed", "1b5b313b37"],
        ["feed", "4858"],
        ["resize", 2, 8, False],
        ["feed", "1b5b313b354820"],
    ]
    replay_cwd = tmp_path / "elsewhere"
    replay_cwd.mkdir()
    replay_args = [
        sys.executable,
        "-m",
        "libvt",
        "replay",
        "--chunk-size",
        "1",
        str(artifact),
    ]
    offline = subprocess.run(
        replay_args,
        cwd=replay_cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert offline.returncode == 0, offline.stderr
    assert "'   X '" in offline.stdout

    record["events"] = [event for event in record["events"] if event[0] != "resize"]
    artifact.write_text(json.dumps(record), encoding="utf-8")
    without_resize = subprocess.run(
        replay_args,
        cwd=replay_cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert without_resize.returncode == 1
    assert "differs from the artifact" in without_resize.stdout


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX terminal")
def test_pytest_replays_a_real_pty_failure(tmp_path: pathlib.Path) -> None:
    """Capture startup output, a resize, and the child's acknowledgement."""
    script = tmp_path / "test_child.py"
    script.write_text(
        "import os\n"
        "import sys\n"
        "import pytest\n"
        "from libvt.testing import assert_screen\n"
        "@pytest.mark.asyncio\n"
        "async def test_child(vt_pty, tmp_path):\n"
        "    root = tmp_path / 'child'\n"
        "    root.mkdir()\n"
        "    code = (\n"
        "        'import os, tempfile; '\n"
        "        'assert tempfile.gettempdir() == os.environ[\"TMPDIR\"]; '\n"
        "        \"print('Ready'); print('Taken: ' + input())\"\n"
        "    )\n"
        "    env = {**os.environ, 'TMPDIR': str(root)}\n"
        "    async with vt_pty([sys.executable, '-u', '-c', code], "
        "rows=4, cols=16, env=env) as session:\n"
        "        await session.wait_for('Ready', timeout=5)\n"
        "        session.resize(rows=5, cols=20)\n"
        "        session.paste('lime')\n"
        "        session.send_key('enter')\n"
        "        await session.wait_for('Taken: lime', timeout=5)\n"
        "        assert_screen(session.terminal, ['wrong'])\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "artifacts"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            f"--vt-replay-dir={outdir}",
            str(script),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1 and "actual 'R'" in result.stdout, result.stdout
    (path,) = outdir.glob("*.json")
    artifact = json.loads(path.read_text(encoding="utf-8"))
    assert (artifact["rows"], artifact["cols"]) == (4, 16)
    assert artifact["incomplete"] is None
    assert artifact["expected"] == ["wrong"]
    resized = next(
        i for i, event in enumerate(artifact["events"]) if event[0] == "resize"
    )
    before = b"".join(bytes.fromhex(data) for _, data in artifact["events"][:resized])
    after = b"".join(
        bytes.fromhex(data) for _, data in artifact["events"][resized + 1 :]
    )
    assert b"Ready" in before and b"Taken: lime" in after
    replay = subprocess.run(
        [sys.executable, "-m", "libvt", "replay", "--chunk-size", "1", str(path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "'Taken: lime'" in replay.stdout and "actual 'R'" in replay.stdout


def test_pytest_replay_fallback_and_incomplete_capture(tmp_path: pathlib.Path) -> None:
    """Keep actual rows for plain failures and explain incomplete replay."""
    script = tmp_path / "test_example.py"
    script.write_text(
        "from libvt.config import Profile, UnicodeBehavior\n"
        "from libvt.testing import assert_screen\n"
        "def test_plain(vt_terminal):\n"
        "    vt_terminal.feed(b'actual')\n"
        "    assert vt_terminal.lines[0] == 'expected'\n"
        "def test_unsupported(vt_factory):\n"
        "    profile = Profile(unicode=UnicodeBehavior(ambiguous_width=2))\n"
        "    term = vt_factory(rows=1, cols=8, profile=profile)\n"
        "    term.feed(b'actual ')\n"
        "    assert_screen(term, ['actual'])\n"
        "def test_truncated(vt_terminal):\n"
        "    for _ in range(10_001):\n"
        "        vt_terminal.feed(b'\\x00')\n"
        "    vt_terminal.feed(b'late')\n"
        "    assert_screen(vt_terminal, ['early'])\n"
        "def test_snapshot(vt_terminal):\n"
        "    vt_terminal.feed(b'original')\n"
        "    snap = vt_terminal.committed\n"
        "    vt_terminal.feed(b' later')\n"
        "    assert_screen(snap, ['expected'])\n"
        "def test_pass(vt_terminal):\n"
        "    vt_terminal.feed(b'ok')\n"
        "    assert_screen(vt_terminal, ['ok'])\n",
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    outdir = tmp_path / "artifacts"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    pytest_args = [sys.executable, "-m", "pytest", "-q", str(script)]
    for options in ([], [f"--vt-replay-dir={outdir}"]):
        result = subprocess.run(
            [*pytest_args, *options],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        assert "4 failed, 1 passed" in result.stdout, result.stdout
        if not options:
            assert not outdir.exists()
    artifacts = {
        record["actual"][0]: (record, path)
        for path in outdir.glob("*.json")
        if (record := json.loads(path.read_text(encoding="utf-8")))
    }
    assert set(artifacts) == {"actual", "actual ", "late", "original later"}
    assert artifacts["actual"][0]["expected"] is None
    assert artifacts["original later"][0]["expected"] is None
    assert artifacts["actual "][0]["expected"] == ["actual"]
    assert "default profile" in artifacts["actual "][0]["incomplete"]
    record, path = artifacts["late"]
    assert "byte or event limit" in record["incomplete"]
    assert record["expected"] == ["early"]
    assert len(record["events"]) == 10_000
    offline = subprocess.run(
        [sys.executable, "-m", "libvt", "replay", str(path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert offline.returncode == 1, offline.stderr
    assert "Replay unavailable" in offline.stdout
    assert "row 0: 'late'" in offline.stdout
    assert "expected 'e', actual 'l'" in offline.stdout


@pytest.mark.parametrize(
    ("cols", "payload", "expected", "diagnostic"),
    [
        (8, "\x1b[?2027le\u0301Y", ["XY"], "column 0: expected 'X', actual 'e\u0301'"),
        (8, "ready>", ["ready> "], "column 6: expected ' ', actual padding"),
        (8, "ready> ", ["ready>"], "column 6: expected padding, actual ' '"),
        (8, "日X", ["日Y"], "column 2: expected 'Y', actual 'X'"),
        (2, "OK", ["OK!"], "column 2: expected '!', actual outside the viewport"),
        (2, "OK", ["OK", "extra"], "row 1 beyond the viewport"),
    ],
)
def test_assert_screen_identifies_exact_cell_or_boundary(
    cols: int, payload: str, expected: list[str], diagnostic: str
) -> None:
    """Describe the stored cell or exact viewport boundary on mismatch."""
    term = Terminal(rows=1, cols=cols)
    term.feed(payload.encode())
    with pytest.raises(AssertionError) as caught:
        assert_screen(term, expected)
    assert diagnostic in str(caught.value)


def _record_failure(
    tmp_path: pathlib.Path,
    body: str,
    *,
    plugins: tuple[str, ...] = ("libvt.pytest_plugin",),
) -> tuple[pathlib.Path, str]:
    root = tmp_path / "owned"
    root.mkdir(parents=True, exist_ok=True)
    script = root / "test_example.py"
    script.write_text(body, encoding="utf-8")
    config = root / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    out = root / "replay"
    plugin_args: list[str] = []
    for plugin in plugins:
        plugin_args.extend(("-p", plugin))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *plugin_args,
            "-q",
            "-c",
            str(config),
            f"--vt-replay-dir={out}",
            str(script),
        ],
        cwd=root,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    (path,) = out.glob("*.json")
    assert str(path) in result.stdout
    return path, result.stdout


def _replay(path: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "libvt", "replay", "--chunk-size", "1", str(path)],
        cwd=path.parent,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )


def test_replay_rejects_style_only_change(tmp_path: pathlib.Path) -> None:
    """Verify that an unchanged line can still differ in style."""
    path, _stdout = _record_failure(
        tmp_path,
        "from libvt.testing import assert_screen\n"
        "def test_example(vt_factory):\n"
        "    term = vt_factory(rows=2, cols=6)\n"
        "    term.feed(b'\\x1b[31mQ')\n"
        "    assert_screen(term, ['wrong'])\n",
    )
    original = json.loads(path.read_text(encoding="utf-8"))
    assert original["actual"] == ["Q", ""]
    assert original["events"] == [["feed", "1b5b33316d51"]]
    match = _replay(path)
    assert match.returncode == 0, match.stdout + match.stderr
    original["events"][0] = ["feed", "1b5b33326d51"]
    path.write_text(json.dumps(original), encoding="utf-8")
    result = _replay(path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "differs from the artifact" in result.stdout


def test_replay_preserves_exact_assertion_prefix(tmp_path: pathlib.Path) -> None:
    """Capture the frame before failure cleanup mutates the terminal."""
    path, _stdout = _record_failure(
        tmp_path,
        "from libvt.testing import assert_screen\n"
        "def test_example(vt_factory):\n"
        "    term = vt_factory(rows=2, cols=6)\n"
        "    term.feed(b'before')\n"
        "    try:\n"
        "        assert_screen(term, ['before\u0301'])\n"
        "    finally:\n"
        "        term.feed(b'late')\n",
    )
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["actual"] == ["before", ""]
    assert record["events"] == [["feed", "6265666f7265"]]
    assert record["expected"] == ["before\u0301"]
    difference = "First difference at row 0, column 5: expected 'e\u0301', actual 'e'"
    assert record["difference"] == difference
    replay = _replay(path)
    assert replay.returncode == 0, replay.stderr
    assert difference in replay.stdout


def test_replay_requires_only_bytes_consumed_by_feed_until(
    tmp_path: pathlib.Path,
) -> None:
    """Capture the reported input slice and keep the fixture's raw recorder."""
    path, _stdout = _record_failure(
        tmp_path,
        "from libvt.terminal import StopOn\n"
        "from libvt.testing import assert_screen\n"
        "def test_example(vt_factory, vt_recorder):\n"
        "    term = vt_factory(rows=2, cols=8, recorder=vt_recorder)\n"
        "    assert term.recorder is vt_recorder\n"
        "    data = b'ignored\\x1b[?2026hframe\\x1b[?2026lunused'\n"
        "    step = term.feed_until(data, offset=7, stop=StopOn.SYNC_END)\n"
        "    assert data[step.offset:] == b'unused'\n"
        "    assert_screen(term, ['wrong'])\n",
    )
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["actual"] == ["frame", ""]
    capture = b"".join(
        bytes.fromhex(data) for kind, data in record["events"] if kind == "feed"
    )
    assert capture == b"\x1b[?2026hframe\x1b[?2026l"
    assert _replay(path).returncode == 0


def test_replay_distinguishes_wire_resize_from_external_resize(
    tmp_path: pathlib.Path,
) -> None:
    """Replay DECCOLM from its bytes and record the external resize separately."""
    path, _stdout = _record_failure(
        tmp_path,
        "from libvt.testing import assert_screen\n"
        "def test_example(vt_factory, vt_recorder):\n"
        "    term = vt_factory(rows=2, cols=8, recorder=vt_recorder)\n"
        "    assert term.recorder is vt_recorder\n"
        "    term.feed(b'\\x1b[?40h\\x1b[?3hX')\n"
        "    assert term.cols == 132\n"
        "    term.resize(rows=2, cols=6, reflow=False)\n"
        "    assert_screen(term, ['wrong'])\n",
    )
    artifact = json.loads(path.read_text(encoding="utf-8"))
    assert artifact["actual"] == ["X", ""]
    assert artifact["events"] == [
        ["feed", "1b5b3f3430681b5b3f336858"],
        ["resize", 2, 6, False],
    ]
    assert _replay(path).returncode == 0


def test_replay_slotted_terminal_strided_buffers_and_deccolm(
    tmp_path: pathlib.Path,
) -> None:
    """Slotted Terminal, strided feeds, DECCOLM, and FlightRecorder coexist."""
    path, stdout = _record_failure(
        tmp_path,
        "from libvt.terminal import StopOn\n"
        "from libvt.testing import assert_screen\n"
        "def test_example(vt_terminal, vt_recorder):\n"
        "    assert not hasattr(vt_terminal, '__dict__')\n"
        "    assert vt_terminal.recorder is vt_recorder\n"
        "    raw1 = b'\\x1b[?40h\\x1b[?3hAB'\n"
        "    b1 = bytearray(len(raw1) * 2)\n"
        "    b1[::2] = raw1[::-1]\n"
        "    strided_rev = memoryview(b1)[::2][::-1]\n"
        "    vt_terminal.feed(strided_rev)\n"
        "    assert vt_terminal.cols == 132\n"
        "    vt_terminal.resize(rows=2, cols=8, reflow=False)\n"
        "    raw2 = b'skip\\x1b[?2026hCD\\x1b[?2026lrest'\n"
        "    b2 = bytearray(len(raw2) * 2)\n"
        "    b2[::2] = raw2\n"
        "    strided2 = memoryview(b2)[::2]\n"
        "    step = vt_terminal.feed_until(strided2, offset=4, stop=StopOn.SYNC_END)\n"
        "    assert bytes(strided2[step.offset:]) == b'rest'\n"
        "    assert vt_recorder.tail().endswith(b'\\x1b[?2026hCD\\x1b[?2026l')\n"
        "    assert_screen(vt_terminal, ['wrong'])\n",
    )
    assert "recent_bytes (" in stdout
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["incomplete"] is None
    assert record["encoding"] == "utf-8"
    assert record["actual"] == ["ABCD", ""]
    assert record["events"] == [
        ["feed", b"\x1b[?40h\x1b[?3hAB".hex()],
        ["resize", 2, 8, False],
        ["feed", b"\x1b[?2026hCD\x1b[?2026l".hex()],
    ]
    replay = _replay(path)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert "'ABCD'" in replay.stdout


def test_replay_latin1_encoding_roundtrip(tmp_path: pathlib.Path) -> None:
    """Record and replay ``encoding='latin-1'`` and reject invalid encodings."""
    path, _stdout = _record_failure(
        tmp_path,
        "from libvt.testing import assert_screen\n"
        "def test_latin1(vt_factory):\n"
        "    term = vt_factory(rows=2, cols=8, encoding='latin-1')\n"
        "    assert not hasattr(term, '__dict__')\n"
        "    term.feed(b'caf\\xe9')\n"
        "    assert_screen(term, ['cafe'])\n",
    )
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["incomplete"] is None
    assert record["encoding"] == "latin-1"
    assert record["actual"] == ["café", ""]
    assert record["events"] == [["feed", b"caf\xe9".hex()]]
    replay = _replay(path)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert "'café'" in replay.stdout

    record["encoding"] = "ascii"
    path.write_text(json.dumps(record), encoding="utf-8")
    invalid = _replay(path)
    assert invalid.returncode == 2
    assert "Invalid encoding" in invalid.stderr


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX terminal")
def test_replay_pty_slotted_and_latin1(tmp_path: pathlib.Path) -> None:
    """``vt_pty`` attaches replay onto slotted ``Terminal`` with latin-1 encoding."""
    path, stdout = _record_failure(
        tmp_path,
        "import sys\n"
        "import pytest\n"
        "from libvt.testing import assert_screen\n"
        "@pytest.mark.asyncio\n"
        "async def test_pty_replay(vt_pty):\n"
        "    code = (\n"
        "        \"import sys; sys.stdout.buffer.write(b'caf\\\\xe9\\\\n'); \"\n"
        "        \"sys.stdout.buffer.flush(); print('got:' + input())\"\n"
        "    )\n"
        "    argv = [sys.executable, '-u', '-c', code]\n"
        "    async with vt_pty(argv, rows=4, cols=16, encoding='latin-1') as session:\n"
        "        assert not hasattr(session.terminal, '__dict__')\n"
        "        await session.wait_for('café', timeout=5)\n"
        "        session.resize(rows=5, cols=20)\n"
        "        session.paste('ok')\n"
        "        session.send_key('enter')\n"
        "        await session.wait_for('got:ok', timeout=5)\n"
        "        assert_screen(session.terminal, ['wrong'])\n",
        plugins=("pytest_asyncio.plugin", "libvt.pytest_plugin"),
    )
    assert "recent_bytes (" in stdout
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["incomplete"] is None
    assert record["encoding"] == "latin-1"
    assert (record["rows"], record["cols"]) == (4, 16)
    assert any(ev[0] == "resize" and ev[1:3] == [5, 20] for ev in record["events"])
    replay = _replay(path)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert "'café'" in replay.stdout and "'got:ok'" in replay.stdout


def test_segment_expected_legacy_mode_cursor_diff_and_bce_blank() -> None:
    """Legacy ?2027l segmentation keeps CLUSTER_NONE, cursor diffs, and BCE blanks."""
    assert _segment_expected("") == []
    assert _segment_expected("e\u0301x", mode_2027=False) == ["e\u0301", "x"]
    assert _segment_expected("\u200d\u0301", mode_2027=False) == ["\u200d", "\u0301"]
    assert _segment_expected("👨\u200d🏻", mode_2027=False) == ["👨", "\u200d", "🏻"]

    # Cursor-only mismatch reports explicit cursor difference.
    cur_term = Terminal(rows=1, cols=6)
    cur_term.feed(b"OK")
    with pytest.raises(ScreenAssertionError) as cur_err:
        assert_screen(cur_term, ["OK"], cursor=(0, 5))
    assert "Cursor differs: expected (0, 5), actual (0, 2)" in str(cur_err.value)

    # Legacy ?2027l combining mark in expected text reports the full legacy glyph.
    leg_term = Terminal(rows=1, cols=8)
    leg_term.feed("\x1b[?2027l\u200d\u0301X".encode())
    with pytest.raises(ScreenAssertionError) as leg_err:
        assert_screen(leg_term, ["\u200d\u0301Y"])
    assert "expected '\\u200d', actual 'X'" in str(leg_err.value)

    # BCE styled blank row (used > 0, text_used == 0) stays unwritten padding.
    bce_term = Terminal(rows=2, cols=6)
    bce_term.feed(b"\x1b[41m\x1b[2K\r\nOK")
    assert (bce_term.screen[0].used, bce_term.screen[0].text_used) == (6, 0)
    with pytest.raises(ScreenAssertionError) as bce_err:
        assert_screen(bce_term, [" ", "OK"])
    assert "First difference at row 0, column 0: expected ' ', actual padding" in str(
        bce_err.value
    )


def test_replay_worker_thread_box_assertion_and_stash_release(
    tmp_path: pathlib.Path,
) -> None:
    """Capture worker-thread and boxed assertion frames and release item stash."""
    root = tmp_path / "worker"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "conftest.py").write_text(
        "import json, pathlib\n"
        "from libvt.pytest_plugin import _replay_assertions, _replay_terminals\n"
        "def pytest_sessionfinish(session, exitstatus):\n"
        "    leaked = [\n"
        "        item.name\n"
        "        for item in session.items\n"
        "        if (_replay_terminals in item.stash\n"
        "            or _replay_assertions in item.stash)\n"
        "    ]\n"
        "    (pathlib.Path(session.config.rootpath) / 'stash_check.json').write_text(\n"
        "        json.dumps({'count': len(session.items), 'leaked': leaked}),\n"
        "        encoding='utf-8',\n"
        "    )\n",
        encoding="utf-8",
    )
    script = root / "test_worker_cases.py"
    script.write_text(
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from libvt.testing import assert_screen, assert_screen_box\n"
        "def test_worker(vt_factory):\n"
        "    term = vt_factory(rows=1, cols=6)\n"
        "    term.feed(b'before')\n"
        "    with ThreadPoolExecutor(max_workers=1) as workers:\n"
        "        try:\n"
        "            workers.submit(assert_screen, term, 'wanted').result()\n"
        "        finally:\n"
        "            term.feed(b'\\rlate!!')\n"
        "def test_box_assertion(vt_factory):\n"
        "    term = vt_factory(rows=1, cols=6)\n"
        "    term.feed(b'boxed!')\n"
        "    try:\n"
        "        assert_screen_box(term, '┌──────┐\\n│other!│\\n└──────┘')\n"
        "    finally:\n"
        "        term.feed(b'\\rafter!')\n"
        "def test_pass_cleans_stash(vt_terminal):\n"
        "    vt_terminal.feed(b'ok')\n"
        "    assert_screen(vt_terminal, ['ok'])\n",
        encoding="utf-8",
    )
    outdir = root / "replays"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "libvt.pytest_plugin",
            "-q",
            "-c",
            str(root / "pytest.ini"),
            f"--vt-replay-dir={outdir}",
            str(script),
        ],
        cwd=root,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "2 failed, 1 passed" in result.stdout, result.stdout
    stash_report = json.loads((root / "stash_check.json").read_text(encoding="utf-8"))
    assert stash_report == {"count": 3, "leaked": []}

    by_actual = {
        rec["actual"][0]: (rec, p)
        for p in outdir.glob("*.json")
        if (rec := json.loads(p.read_text(encoding="utf-8")))
    }
    assert set(by_actual) == {"before", "boxed!"}

    worker_rec, worker_path = by_actual["before"]
    assert worker_rec["incomplete"] is None
    assert worker_rec["expected"] == ["wanted"]
    assert worker_rec["difference"] == (
        "First difference at row 0, column 0: expected 'w', actual 'b'"
    )
    assert worker_rec["events"] == [["feed", b"before".hex()]]

    box_rec, box_path = by_actual["boxed!"]
    assert box_rec["incomplete"] is None
    assert box_rec["expected"] is None
    assert box_rec["events"] == [["feed", b"boxed!".hex()]]

    # Whole-feed CLI replay (no --chunk-size) matches --chunk-size 1 and stdin '-'.
    whole = subprocess.run(
        [sys.executable, "-m", "libvt", "replay", str(worker_path)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    chunked = _replay(worker_path)
    stdin_run = subprocess.run(
        [sys.executable, "-m", "libvt", "replay", "-"],
        input=worker_path.read_text(encoding="utf-8"),
        cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert whole.returncode == chunked.returncode == stdin_run.returncode == 0
    assert whole.stdout == chunked.stdout == stdin_run.stdout
    assert _replay(box_path).returncode == 0


def test_replay_bce_blank_and_sync_2026_held_frame(tmp_path: pathlib.Path) -> None:
    """Replay preserves BCE styled blanks (used>0, text_used==0) and open ?2026."""
    bce_path, _ = _record_failure(
        tmp_path / "bce",
        "from libvt.testing import assert_screen\n"
        "def test_bce(vt_factory):\n"
        "    term = vt_factory(rows=1, cols=6)\n"
        "    term.feed(b'\\x1b[41m\\x1b[2K')\n"
        "    assert_screen(term, [' '])\n",
    )
    bce_rec = json.loads(bce_path.read_text(encoding="utf-8"))
    assert bce_rec["incomplete"] is None
    assert bce_rec["actual"] == [""]
    assert "bg=red" in bce_rec["frame"]
    assert _replay(bce_path).returncode == 0
    bce_rec["events"] = [["feed", b"\x1b[42m\x1b[2K".hex()]]
    bce_path.write_text(json.dumps(bce_rec), encoding="utf-8")
    bce_diff = _replay(bce_path)
    assert bce_diff.returncode == 1
    assert "differs from the artifact" in bce_diff.stdout

    sync_path, _ = _record_failure(
        tmp_path / "sync",
        "from libvt.testing import assert_screen\n"
        "def test_sync_held(vt_factory):\n"
        "    term = vt_factory(rows=1, cols=6)\n"
        "    term.feed(b'OLD\\x1b[?2026h\\rNEW')\n"
        "    assert_screen(term, ['OLD'])\n",
    )
    sync_rec = json.loads(sync_path.read_text(encoding="utf-8"))
    assert sync_rec["incomplete"] is None
    assert sync_rec["actual"] == ["NEW"]
    assert sync_rec["expected"] == ["OLD"]
    whole = subprocess.run(
        [sys.executable, "-m", "libvt", "replay", str(sync_path)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    chunked = _replay(sync_path)
    assert whole.returncode == chunked.returncode == 0
    assert whole.stdout == chunked.stdout
    assert "row 0: 'NEW'" in whole.stdout


def test_replay_direct_validation_limits_unwritable_dir_and_on_event(
    tmp_path: pathlib.Path,
) -> None:
    """Validate replay artifact schema, limits, divergence, on_event, and OSError."""
    # Oversized geometry / scrollback, byte limit, resize limit, and divergence.
    big_geom = _ReplayCapture(500, 500, 0, supported=True)
    assert big_geom.incomplete is not None and "geometry" in big_geom.incomplete

    big_scroll = _ReplayCapture(2, 4, _MAX_CELLS + 1, supported=True)
    assert big_scroll.incomplete is not None

    cap = _ReplayCapture(1, 6, 0, supported=True)
    cap.on_feed(memoryview(b""))
    assert cap.events == []
    cap.on_feed(memoryview(b"A" * (_MAX_BYTES + 1)))
    assert cap.incomplete is not None and "byte or event limit" in cap.incomplete

    cap_resize = _ReplayCapture(1, 6, 0, supported=True)
    cap_resize.on_resize(500, 500, True)
    assert cap_resize.incomplete is not None and "geometry" in cap_resize.incomplete

    # _verify_capture flags mismatch when state changed outside feed/resize (reset).
    term = Terminal(rows=1, cols=6)
    div_cap = _ReplayCapture(1, 6, 0, supported=True)
    term._attach_recorder(div_cap)
    term.feed(b"hello")
    term.reset()
    art = div_cap.artifact(term.snapshot())
    _verify_capture(art)
    assert art["incomplete"] is not None
    assert "does not reproduce" in art["incomplete"]

    # Build a valid baseline artifact and test strict schema validation.
    ok_term = Terminal(rows=1, cols=6)
    ok_cap = _ReplayCapture(1, 6, 0, supported=True)
    ok_term._attach_recorder(ok_cap)
    ok_term.feed(b"AB")
    valid = ok_cap.artifact(ok_term.snapshot())
    formatted, matched = _format_replay(json.dumps(valid).encode("utf-8"), None)
    assert matched is True and "row 0: 'AB'" in formatted

    with pytest.raises(json.JSONDecodeError):
        _read_artifact(b"{bad json")
    with pytest.raises(UnicodeDecodeError):
        _read_artifact(b"\x80\x81")

    bad_mutations: list[tuple[dict[str, object], str]] = [
        ({"version": 2}, "Invalid libvt replay artifact"),
        ({"version": True}, "Invalid libvt replay artifact"),
        ({"expected": "not-a-list"}, "Invalid expected rows"),
        ({"expected": [123]}, "Invalid expected rows"),
        ({"actual": [123]}, "Invalid rows, cursor, viewport"),
        ({"difference": 123}, "Invalid rows, cursor, viewport"),
        ({"incomplete": 123}, "Invalid rows, cursor, viewport"),
        ({"rows": True, "incomplete": "partial"}, "Invalid rows, cursor, viewport"),
        ({"cols": False, "incomplete": "partial"}, "Invalid rows, cursor, viewport"),
        (
            {"scrollback": True, "incomplete": "partial"},
            "Invalid rows, cursor, viewport",
        ),
        ({"rows": 0, "incomplete": "partial"}, "Invalid rows, cursor, viewport"),
        ({"cols": -1, "incomplete": "partial"}, "Invalid rows, cursor, viewport"),
        ({"scrollback": -1, "incomplete": "partial"}, "Invalid rows, cursor, viewport"),
        (
            {"viewport": [0, 6], "actual": [], "incomplete": "partial"},
            "Invalid rows, cursor, viewport",
        ),
        (
            {"viewport": [1, -5], "incomplete": "partial"},
            "Invalid rows, cursor, viewport",
        ),
        (
            {"cursor": [-1, 0], "incomplete": "partial"},
            "Invalid rows, cursor, viewport",
        ),
        ({"cursor": [0, 6], "incomplete": "partial"}, "Invalid rows, cursor, viewport"),
        (
            {"cursor": [True, 0], "incomplete": "partial"},
            "Invalid rows, cursor, viewport",
        ),
        ({"events": [["feed", "zz"]], "incomplete": "partial"}, "Invalid replay event"),
        ({"events": [["feed", "4"]], "incomplete": "partial"}, "Invalid replay event"),
        (
            {"events": [["feed", "41 42"]], "incomplete": "partial"},
            "Invalid replay event",
        ),
        ({"events": [["feed", "41 42"]]}, "Invalid replay event"),
        ({"events": [["resize", 0, 4, True]]}, "Invalid replay event"),
        ({"events": [["unknown", "41"]]}, "Invalid replay event"),
        ({"events": [["feed", "00"]] * (_MAX_EVENTS + 1)}, "event count"),
        ({"events": [["feed", "00" * (_MAX_BYTES + 1)]]}, "byte limit"),
        ({"rows": 500, "cols": 500, "viewport": [1, 6]}, "capture limits"),
        ({"scrollback": _MAX_CELLS + 1}, "capture limits"),
    ]
    for patch, expected_msg in bad_mutations:
        mutated = {**valid, **patch}
        with pytest.raises(ValueError, match=expected_msg):
            _read_artifact(json.dumps(mutated).encode("utf-8"))

    # CLI returns exit 2 on invalid stdin JSON.
    bad_stdin = subprocess.run(
        [sys.executable, "-m", "libvt", "replay", "-"],
        input="{not-json",
        cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert bad_stdin.returncode == 2

    # on_event marks capture incomplete without dropping actual rows.
    ev_path, _ = _record_failure(
        tmp_path / "on_event",
        "from libvt.testing import assert_screen\n"
        "def test_on_event(vt_factory):\n"
        "    term = vt_factory(rows=1, cols=6, on_event=lambda ev: None)\n"
        "    term.feed(b'bell\\x07')\n"
        "    assert_screen(term, ['quiet'])\n",
    )
    ev_rec = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev_rec["incomplete"] is not None
    assert "no event callback" in ev_rec["incomplete"]
    assert ev_rec["actual"] == ["bell"]

    # Unwritable --vt-replay-dir (regular file) reports OSError without crashing pytest.
    unwritable = tmp_path / "not_a_dir"
    unwritable.write_text("file", encoding="utf-8")
    err_root = tmp_path / "unwritable_case"
    err_root.mkdir()
    (err_root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    err_script = err_root / "test_fail.py"
    err_script.write_text(
        "from libvt.testing import assert_screen\n"
        "def test_fail(vt_factory):\n"
        "    term = vt_factory(rows=1, cols=6)\n"
        "    term.feed(b'hi')\n"
        "    assert_screen(term, ['bye'])\n",
        encoding="utf-8",
    )
    unwritable_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "libvt.pytest_plugin",
            "-q",
            "-c",
            str(err_root / "pytest.ini"),
            f"--vt-replay-dir={unwritable}",
            str(err_script),
        ],
        cwd=err_root,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert unwritable_run.returncode == 1
    assert "Could not write replay:" in unwritable_run.stdout

    # Relative --vt-replay-dir stays anchored to pytest invocation dir across chdir.
    inv_root = tmp_path / "chdir_inv"
    inv_root.mkdir()
    (inv_root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    chdir_script = inv_root / "test_chdir.py"
    chdir_script.write_text(
        "from libvt.testing import assert_screen\n"
        "def test_chdir(vt_factory, monkeypatch, tmp_path):\n"
        "    monkeypatch.chdir(tmp_path)\n"
        "    term = vt_factory(rows=1, cols=6)\n"
        "    term.feed(b'moved')\n"
        "    assert_screen(term, ['wrong'])\n",
        encoding="utf-8",
    )
    chdir_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "libvt.pytest_plugin",
            "-q",
            "-c",
            str(inv_root / "pytest.ini"),
            "--vt-replay-dir=.vt-replays",
            str(chdir_script),
        ],
        cwd=inv_root,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert chdir_run.returncode == 1, chdir_run.stdout + chdir_run.stderr
    (anchored,) = (inv_root / ".vt-replays").glob("*.json")
    assert json.loads(anchored.read_text(encoding="utf-8"))["actual"] == ["moved"]

    # bool/negative scrollback emits valid incomplete JSON readable by _format_replay.
    for bad_sb in (False, True, -1):
        bad_cap = _ReplayCapture(1, 6, bad_sb, supported=True)
        assert bad_cap.incomplete is not None
        assert "replay bounds" in bad_cap.incomplete
        bad_art = bad_cap.artifact(ok_term.snapshot())
        bad_text, bad_matched = _format_replay(
            json.dumps(bad_art).encode("utf-8"), None
        )
        assert bad_matched is False
        assert "Replay unavailable" in bad_text
