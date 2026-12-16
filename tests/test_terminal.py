"""Terminal behavior: profiles, wire encoding, margins, wraps, erases and resizes."""

from __future__ import annotations

import functools
import random
import typing as t

import pytest

import libvt as vt
from libvt import Config, Policy, Profile, Terminal
from libvt.config import (
    Identity,
    InputBehavior,
    QueryBehavior,
    ScreenBehavior,
    UnicodeBehavior,
)
from libvt.contrib import tmux
from libvt.events import Bell, Erased, Event
from libvt.frame import Frame, Row
from libvt.profiles import DEFAULT, GHOSTTY, KITTY, LINUX_CONSOLE, XTERM
from libvt.recorder import FlightRecorder
from libvt.style import AnsiColor, Color, Hyperlink

TMUX = tmux.PROFILE


def make(
    rows: int,
    cols: int,
    profile: Profile = DEFAULT,
    *,
    scrollback: int = 100,
    encoding: t.Literal["utf-8", "latin-1"] = "utf-8",
) -> Terminal:
    """Build a terminal that behaves like the given host."""
    config = Config(profile=profile, scrollback=scrollback, encoding=encoding)
    return Terminal(rows=rows, cols=cols, config=config)


def test_feed_copies_its_input_before_callbacks_run() -> None:
    """A callback can release the caller's buffer, and odd shapes feed as bytes."""
    view = memoryview(b"\x07READY")
    seen: list[type[Event]] = []

    def release(event: Event) -> None:
        seen.append(type(event))
        view.release()

    terminal = Terminal(rows=1, cols=8, on_event=release)
    terminal.feed(view)
    frame = terminal.frame
    assert seen == [Bell]
    assert (frame.lines, frame.cursor and frame.cursor.col) == (("READY",), 5)

    recorder = FlightRecorder()
    shaped = Terminal(rows=1, cols=8, recorder=recorder)
    shaped.feed(memoryview(b"X").cast("B", ()))
    step = shaped.feed_until(memoryview(b"1234").cast("B", (2, 2)), offset=1)
    assert (step.offset, recorder.tail(), shaped.frame.lines) == (
        4,
        b"X234",
        ("X234",),
    )


def test_deccolm_needs_mode_40_and_resets_to_80_columns() -> None:
    """Without ?40 the column switch does nothing, and with it the screen clears."""
    term = make(5, 90)
    term.feed(b"TOP\x1b[2;4r\x1b[3;10HKEEP\x1b[?3h")
    frame = term.frame
    assert (frame.rows, frame.cols, 3 in frame.modes) == (5, 90, False)
    assert frame.lines[2] == "         KEEP"
    assert frame.cursor and (frame.cursor.row, frame.cursor.col) == (2, 13)
    # The margins are still in force, so a line feed on their last row keeps row 0.
    term.feed(b"\x1b[?3l\x1b[4;1H\n")
    assert term.frame.lines[:2] == ("TOP", "         KEEP")
    assert term.frame.cols == 90

    term.feed(b"\x1b[?40h")
    assert (term.frame.cols, 40 in term.frame.modes) == (90, True)
    term.feed(b"\x1b[?3h")
    frame = term.frame
    assert (frame.cols, 3 in frame.modes, frame.text) == (132, True, "")
    assert frame.cursor and (frame.cursor.row, frame.cursor.col) == (0, 0)
    # The margins are reset, so a line feed on the bottom row scrolls the whole screen.
    term.feed(b"top\x1b[5;1H\n")
    assert term.frame.lines[0] == ""

    term.feed(b"\x1b[?3l")
    assert (term.frame.cols, 3 in term.frame.modes) == (80, False)
    term.feed(b"\x1b[?3hWIDE\x1b[?40l\x1b[?3l")
    frame = term.frame
    assert (frame.cols, frame.lines[0]) == (132, "WIDE")

    keep = make(4, 80)
    keep.feed(b"\x1b[?40h\x1b[?95h\x1b[2;5HKEEP\x1b[?3h")
    frame = keep.frame
    assert (frame.cols, frame.lines[1]) == (132, "    KEEP")
    assert frame.cursor and (frame.cursor.row, frame.cursor.col) == (0, 0)

    always = Profile(screen=ScreenBehavior(column_change="always"))
    legacy = make(4, 100, always)
    legacy.feed(b"HELLO\x1b[?3h")
    assert (legacy.frame.cols, legacy.frame.text) == (132, "")
    legacy.feed(b"WIDE\x1b[?3l")
    assert (legacy.frame.cols, legacy.frame.text) == (80, "")


def test_feed_text_encodes_the_whole_string_with_the_entry_codec() -> None:
    """A switch inside the string does not change how the rest of it is encoded."""
    latin = make(2, 16, encoding="latin-1")
    latin.feed_text("café")
    assert latin.frame.lines[0] == "café"

    mid = make(2, 20, LINUX_CONSOLE)
    mid.feed_text("AB\x1b%@café")
    assert (mid.encoding, mid.frame.lines[0]) == ("latin-1", "ABcafÃ©")

    end = make(2, 20, LINUX_CONSOLE)
    end.feed_text("user@host\x1b%@")
    assert (end.encoding, end.frame.lines[0]) == ("latin-1", "user@host")

    split = make(2, 20, LINUX_CONSOLE)
    split.feed_text("HI\x1b%")
    split.feed_text("@café")
    assert (split.encoding, split.frame.lines[0]) == ("latin-1", "HIcafÃ©")


_HOSTS = (GHOSTTY, XTERM, TMUX)
# columns, text written, tab bytes, (column, pending wrap) after the tab, rows after
# an X, where the X landed, whether row 0 is soft-wrapped (None: not pinned), hosts.
_TAB_CASES = [
    pytest.param(
        1, "A", b"\t", (0, True), ("A", "X"), (1, 0), True, _HOSTS, id="tab-1"
    ),
    pytest.param(
        5, "123界", b"\t", (4, True), ("123界", "X"), (1, 0), True, _HOSTS, id="tab"
    ),
    pytest.param(
        5, "123界", b"\x1b[I", (4, True), ("123界", "X"), (1, 0), True, _HOSTS, id="cht"
    ),
    pytest.param(
        5,
        "123界",
        b"\x1b[2I",
        (4, True),
        ("123界", "X"),
        (1, 0),
        True,
        _HOSTS,
        id="cht2",
    ),
    pytest.param(
        12,
        "abc",
        b"\t",
        (8, False),
        ("abc     X", ""),
        (0, 8),
        False,
        (GHOSTTY,),
        id="stop",
    ),
    pytest.param(
        12,
        "abc",
        b"\x1b[I",
        (8, False),
        ("abc     X", ""),
        (0, 8),
        False,
        (GHOSTTY,),
        id="cht-stop",
    ),
    pytest.param(
        12,
        "123456789abz",
        b"\x1b[Z",
        (8, True),
        ("123456789abz", "X"),
        (1, 0),
        None,
        (DEFAULT, GHOSTTY, XTERM),
        id="cbt",
    ),
    pytest.param(
        12,
        "123456789abz",
        b"\x1b[Z",
        (8, False),
        ("12345678Xabz", ""),
        (0, 8),
        False,
        (TMUX,),
        id="cbt-cancels-wrap",
    ),
]


@pytest.mark.parametrize(
    ("cols", "text", "tab", "after_tab", "lines", "x_at", "wrapped", "hosts"),
    _TAB_CASES,
)
def test_horizontal_tabs_keep_pending_wrap_and_stop_at_margins(
    cols: int,
    text: str,
    tab: bytes,
    after_tab: tuple[int, bool],
    lines: tuple[str, str],
    x_at: tuple[int, int],
    wrapped: bool | None,
    hosts: tuple[Profile, ...],
) -> None:
    """Tab motion honors the host's wrap policy and stops at the margin."""
    for profile in hosts:
        for split in (False, True):
            terminal = make(2, cols, profile)
            wire = b"\x1b[32m" + text.encode()
            for part in [bytes((b,)) for b in wire] if split else [wire]:
                terminal.feed(part)
            for part in [bytes((b,)) for b in tab] if split else [tab]:
                terminal.feed(part)
            cursor = terminal.frame.cursor
            assert cursor and (cursor.col, cursor.pending_wrap) == after_tab
            terminal.feed(b"\x1b[31mX")
            after = terminal.frame
            assert after.lines == lines
            assert after.cursor and (after.cursor.row, after.cursor.col) == (
                x_at[0],
                min(x_at[1] + 1, cols - 1),
            )
            assert after[x_at].style.fg == AnsiColor.RED
            if wrapped is not None:
                assert after[0].wrapped is wrapped


def test_charset_shifts_and_linux_console_default() -> None:
    """G0 to G3 pick line drawing by shift or designation; Linux starts shifted."""
    g0 = make(3, 16)
    g0.feed(b"\x1b(0lqqqk\x1b7\x1b(B plain\x1b8x")
    assert g0.frame.lines[0] == "┌───┐│plain"

    shifted = make(3, 16)
    shifted.feed(b"\x1b)0\x0emqj\x0fa\x1b*0\x1bNl\x1b+0\x1bOkz")
    assert shifted.frame.lines[0] == "└─┘a┌┐z"

    console = make(2, 8, LINUX_CONSOLE)
    console.feed(b"\x0elqqk\x0f")
    assert console.frame.lines[0] == "┌──┐"


def test_rep_repeats_the_last_graphic_across_soft_reset_only() -> None:
    """Ghostty keeps the repeatable character through DECSTR but not through RIS."""
    for reset, expected in ((b"\x1b[!p", "abbb"), (b"\x1bc", "")):
        terminal = make(2, 8, GHOSTTY)
        terminal.feed(b"ab" + reset + b"\x1b[2b")
        assert terminal.frame.lines[0] == expected
    plain = make(2, 8)
    plain.feed(b"ab\x1b[!p\x1b[2b")
    assert plain.frame.lines[0] == "ab"


def test_su_archives_history_and_bce_erase_drops_the_link() -> None:
    """A color erase drops the link, and SU archives the top row of the region."""
    erased = make(3, 8)
    erased.feed(
        b"\x1b]8;id=1;https://example.com\x07\x1b[42m"
        b"AB\x1b[K\r\n"
        b"CD\x1b[2X\r\n"
        b"EF\x1b[1;1H\x1b[1;2r\x1b[1L\x1b[r\x1b]8;;\x07"
    )
    frame = erased.frame
    assert frame[1, 0].hyperlink == Hyperlink(uri="https://example.com", id="1")
    for row, col in ((0, 0), (0, 5), (1, 2), (1, 3)):
        assert frame[row, col].style.bg == AnsiColor.GREEN
        assert frame[row, col].hyperlink is None

    scrolled = make(3, 8, scrollback=10)
    scrolled.feed(b"\x1b]133;A\x07rowA\r\nrowB\r\n\x1b]133;A\x07rowC\x1b[1;2r\x1b[1S")
    frame = scrolled.frame
    assert [row.text for row in frame.history] == ["rowA"]
    assert frame.lines == ("rowB", "", "rowC")
    assert [frame.at_abs(z.abs_row).text for z in frame.prompt_zones] == [
        "rowA",
        "rowC",
    ]
    # A huge count clamps to the region height, and the alternate screen adds none.
    scrolled.feed(b"\x1b[999S")
    assert len(scrolled.frame.history) == 3
    scrolled.feed(b"\x1b[r\x1b[?1049hALT1\r\nALT2\x1b[1S\x1b[?1049l")
    assert len(scrolled.frame.history) == 3


def test_cursor_motions_selective_erase_and_ed_variants() -> None:
    """Tab motions, protected erase, relative moves, DECALN and the ED variants."""
    tabs = make(4, 24)
    tabs.feed(b"\x1b[2Ia\x1b[2Zb")
    assert (tabs.frame[0, 16].text, tabs.frame[0, 8].text) == ("a", "b")

    protected = make(4, 24)
    protected.feed(b'\x1b[1"qSAFE\x1b[0"qWIPE\x1b[?2K\x1b[?2J')
    assert protected.frame.lines[0] == "SAFE"
    protected.feed(b"\x1b[2J")
    assert protected.frame.lines[0] == ""

    saved = make(4, 24)
    saved.feed(b"first\r\nsecond\x1b[22J")
    frame = saved.frame
    assert (frame.text, [row.text for row in frame.history]) == (
        "",
        ["first", "second"],
    )

    # HPR and VPR clamp to the screen and honor origin mode; tmux skips them quietly.
    margins = make(4, 8)
    margins.feed(b"\x1b[?69h\x1b[2;3r\x1b[3;6s\x1b[2;3H\x1b[10a\x1b[10e")
    cursor = margins.frame.cursor
    assert cursor and (cursor.row, cursor.col) == (3, 7)
    margins.feed(b"\x1b[?6h\x1b[1a\x1b[1e\x1b[99a\x1b[99e")
    cursor = margins.frame.cursor
    assert cursor and (cursor.row, cursor.col) == (2, 5)
    strict = Terminal(
        rows=2,
        cols=8,
        config=Config(profile=TMUX, policy=Policy(strict=True)),
    )
    strict.feed(b"A\x1b[3aB\x1b[2eC\x1b[!p")
    assert strict.frame.lines[0] == "ABC"

    # DECALN resets margins and wraps, and ?47 shares its mode report with ?1049.
    align = make(2, 4)
    align.feed(b"ABCDEF\x1b[?69h\x1b[2;3s\x1b#8")
    assert (align.frame.lines, align.frame[0].wrapped) == (("EEEE", "EEEE"), False)
    align.feed(b"\x1b[1;1HA\x1b[C\x1b[3b\x1b[?47h\x1b[?1049l\x1b[?47$p")
    assert align.take_replies() == b"\x1b[?47;2$y"

    # ED 3 keeps the viewport and pending wrap, and erases nothing visible.
    events: list[Event] = []
    ed3 = Terminal(rows=2, cols=4, config=Config(scrollback=10), on_event=events.append)
    ed3.feed(b"old\r\nnew\r\nABCD")
    events.clear()
    ed3.feed(b"\x1b[3J\x1b[?3J\x1b[99J")
    frame = ed3.frame
    assert (frame.history, frame.lines) == ((), ("new", "ABCD"))
    assert frame.cursor and frame.cursor.pending_wrap
    assert [e for e in events if isinstance(e, Erased)] == []

    # ED 3 on the alternate screen clears the primary history only for xterm and tmux.
    for profile, kept in ((DEFAULT, ["h1"]), (XTERM, []), (TMUX, [])):
        alt = make(2, 6, profile, scrollback=10)
        alt.feed(b"h1\r\nh2\r\nv\x1b[?1049hALT\x1b[3J\x1b[?1049l")
        assert [row.text for row in alt.frame.history] == kept

    # tmux sends a cleared primary screen to history with its erase color.
    pane = make(4, 10, TMUX, scrollback=20)
    pane.feed(b"ROW_ONE\r\nROW_TWO\x1b[4;5H\x1b[44m\x1b[2J")
    frame = pane.frame
    assert [row.text for row in frame.history] == ["ROW_ONE", "ROW_TWO"]
    assert frame[0, 0].style.bg == AnsiColor.BLUE
    assert frame.cursor and (frame.cursor.row, frame.cursor.col) == (3, 4)
    pane.feed(b"\x1b[0m\x1b[HHOME_ROW\x1b[H\x1b[J\x1b[?1049hALT_LINE\x1b[2J")
    pane.feed(b"\x1b[?1049l")
    history = pane.frame.history
    assert [row.text for row in history] == [
        "ROW_ONE",
        "ROW_TWO",
        "HOME_ROW",
        "",
        "",
        "",
    ]
    assert history[3][0].style.bg == AnsiColor.BLUE


def test_profile_presets_hash_distinct_and_gate_their_replies() -> None:
    """Each preset hashes on its own, and its query, keyboard and reply gates hold."""
    presets = {DEFAULT, GHOSTTY, KITTY, XTERM, LINUX_CONSOLE, TMUX}
    assert len(presets) == 6
    assert (GHOSTTY.identity.name, KITTY.identity.name) == ("ghostty", "kitty")

    # A tmux pane ignores XTGETTCAP and the kitty keyboard, but answers DECRQSS.
    pane = make(3, 12, TMUX)
    pane.feed(b"\x1bP+q544e\x1b\\\x1b[?u\x1b[>1u")
    assert pane.take_replies() == b""
    assert pane.frame.input_state and pane.frame.input_state.keyboard_flags == 0
    pane.feed(b"\x1bP$q q\x1b\\")
    assert pane.take_replies() == b"\x1bP1$r1 q\x1b\\"

    locked = make(
        2,
        8,
        Profile(
            identity=Identity(da1=b"", version_reply=""),
            queries=QueryBehavior(decrqss=False),
            input=InputBehavior(modify_other_keys=False),
        ),
    )
    locked.feed(b"\x1b[c\x1b[>q\x1bP$qm\x1b\\\x1b[>4;2m\x1b[?4m")
    assert locked.take_replies() == b""
    assert locked.frame.input_state and locked.frame.input_state.modify_other_keys == 0

    # A repeated cluster is measured whole, including under a wide ambiguous width.
    heart = make(2, 5, TMUX)
    heart.feed_text("❤️\x1b[5b")
    assert heart.frame.lines == ("❤️❤️", "")
    wide = make(
        2,
        5,
        Profile(
            screen=ScreenBehavior(rep_wraps=False),
            unicode=UnicodeBehavior(ambiguous_width=2),
        ),
    )
    wide.feed_text("؀±\x1b[5b")
    assert wide.frame.lines == ("؀±؀±", "")

    ghostty = make(2, 10, GHOSTTY)
    ghostty.feed(b"\x1b[>q\x1b[>1c")
    assert ghostty.take_replies() == b"\x1bP>|ghostty 1.4.0\x1b\\"

    kitty = make(2, 10, KITTY)
    kitty.feed(b"\x1b[>4;2m\x1b[?4m")
    assert kitty.frame.input_state and kitty.frame.input_state.modify_other_keys == 0
    assert kitty.take_replies() == b""

    xterm = make(2, 10, XTERM)
    xterm.feed(b"\x1b[>1u\x1b[?u")
    assert xterm.frame.input_state and xterm.frame.input_state.keyboard_flags == 0
    assert xterm.take_replies() == b""

    console = make(2, 10, LINUX_CONSOLE)
    console.feed(b"\x1b[?7l\x1b[!p\x1b[>c\x1b[>q")
    assert 7 not in console.frame.modes
    assert console.take_replies() == b""


def test_decstr_decsc_and_margins_follow_the_profile() -> None:
    """DECSTR keeps mouse and paste modes; DECSC slots and ?69 differ by profile."""
    for profile in (DEFAULT, XTERM):
        terminal = make(4, 8, profile)
        terminal.feed(
            b"\x1b[?1000h\x1b[?1006h\x1b[?2004h\x1b[>1u"
            b"\x1b[4h\x1b[?7l\x1b[?25l\x1b[?69h\x1b[2;4r\x1b[2;6s\x1b[?6h"
            b"\x1b[31m\x1b]8;;https://example.com\x07\x1b[5 q\x1b)0\x0e"
            b"\x1b[2;2H\x1b7\x1b[!p"
        )
        frame = terminal.frame
        state = frame.input_state
        assert state
        assert (state.mouse_tracking, state.mouse_encoding, state.bracketed_paste) == (
            1000,
            1006,
            True,
        )
        assert state.keyboard_flags == (1 if profile.input.kitty_keyboard else 0)
        assert {6, 69, 10004}.isdisjoint(frame.modes)
        assert {7, 25} <= frame.modes
        assert frame.cursor and (frame.cursor.shape, frame.cursor.blinking) == (
            "block",
            True,
        )
        # The saved cursor is back home with the default pen; the margins are full.
        terminal.feed(b"l\x1b8")
        frame = terminal.frame
        assert frame.cursor and (frame.cursor.row, frame.cursor.col) == (0, 0)
        assert frame[2, 2].style.fg is None
        terminal.feed(b"\x1b[4;1H\n\n")
        assert terminal.frame.lines[0] == "  l"

    shift = make(4, 8)
    shift.feed(b"\x1b*0\x1bN\x1b7\x1b[2;2Hll\x1b8ll")
    frame = shift.frame
    assert (frame[1, 1].text, frame[1, 2].text) == ("┌", "l")
    assert (frame[0, 0].text, frame[0, 1].text) == ("┌", "l")

    shared = make(4, 8)
    shared.feed(b"\x1b[3;1H\x1b7\x1b[3;3H\x1b[5;10s\x1b8")
    cursor = shared.frame.cursor
    assert cursor and (cursor.row, cursor.col) == (2, 0)
    shared.feed(b"\x1b[3;3H\x1b[?1049h\x1b[1;5H\x1b7\x1b[2;6H\x1b8\x1b[?1049l\x1b8")
    cursor = shared.frame.cursor
    assert cursor and (cursor.row, cursor.col) == (2, 2)

    pane = make(4, 8, TMUX)
    pane.feed(
        b"\x1b[3;1H\x1b7\x1b[1;5H\x1b[?1048h\x1b[?1048$p"
        b"\x1b[3;3H\x1b[?1049h\x1b[?1049l\x1b8"
    )
    assert pane.take_replies() == b"\x1b[?1048;0$y"
    cursor = pane.frame.cursor
    assert cursor and (cursor.row, cursor.col) == (2, 0)
    pane.feed(b"\x1b[?69h\x1b[?69$p\x1b[2;5H\x1b[5;10s\x1b[4;7H\x1b[u")
    assert 69 not in pane.frame.modes
    assert pane.take_replies() == b"\x1b[?69;0$y"
    cursor = pane.frame.cursor
    assert cursor and (cursor.row, cursor.col) == (1, 4)

    # A pending single shift does not leak onto a fresh alternate screen.
    alt = make(2, 8)
    alt.feed(b"\x1b*0\x1bN\x1b[?1049hl")
    assert alt.frame[0, 0].text == "l"


def test_top_margin_scroll_reaches_history_only_under_tmux() -> None:
    """Rows scrolled off a region below a fixed header join history only under tmux."""
    pane = make(4, 8, TMUX, scrollback=10)
    before = pane.frame
    pane.feed(
        b"\x1b]133;A\x07HDR\r\n\x1b]133;A\x07R1\r\nR2\r\n\x1b]133;A\x07FTR"
        b"\x1b[2;3r\x1b[3;1H\nNEW2"
    )
    frame = pane.frame
    assert [row.text for row in frame.history] == ["R1"]
    assert frame.lines == ("HDR", "R2", "NEW2", "FTR")
    assert [frame.at_abs(z.abs_row).text for z in frame.prompt_zones] == [
        "HDR",
        "R1",
        "FTR",
    ]
    history = list(before.history)
    viewport = list(before.grid)
    frame.row_changes_since(before).apply_rows(history, viewport)
    assert [row.text for row in history] == ["R1"]
    assert [row.text for row in viewport] == ["HDR", "R2", "NEW2", "FTR"]
    # Deleting a line inside the region leaves the archive alone.
    pane.feed(b"\x1b[2;1H\x1b[M")
    assert [row.text for row in pane.frame.history] == ["R1"]
    assert pane.frame.lines == ("HDR", "NEW2", "", "FTR")

    # An archived row never glues onto the header after a reflow.
    wrap = make(4, 8, TMUX, scrollback=10)
    wrap.feed(b"HEADER\r\n1234567890\r\nFOOTER\x1b[2;3r\x1b[3;1H\n")
    assert wrap.frame.history[-1].wrapped is False
    wrap.resize(rows=4, cols=16, reflow=True)
    assert wrap.frame.lines[0] == "HEADER"

    plain = make(4, 8, scrollback=10)
    plain.feed(b"HDR\r\nR1\r\nR2\r\nFTR\x1b[2;3r\x1b[3;1H\nNEW2")
    assert plain.frame.history == ()
    assert plain.frame.lines == ("HDR", "R2", "NEW2", "FTR")


_PHANTOM = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=True))
_XTERM = vt.profiles.XTERM


def _wrap_term(
    rows: int, cols: int, *, profile: Profile | None = None, scrollback: int = 2000
) -> vt.Terminal:
    """Build a terminal with an optional profile and history capacity."""
    config = vt.Config(profile=profile or vt.profiles.DEFAULT, scrollback=scrollback)
    return vt.Terminal(rows=rows, cols=cols, config=config)


def _wrap_feed(term: vt.Terminal, data: bytes | str, *, bytewise: bool = False) -> None:
    """Feed the wire whole, or one byte at a time to exercise parser splits."""
    raw = data.encode() if isinstance(data, str) else data
    if bytewise:
        for index in range(len(raw)):
            term.feed(raw[index : index + 1])
    else:
        term.feed(raw)


def _wrap_cells_pair_up(frame: Frame) -> None:
    """Cursor stays inside the grid and wide cells, tails and spacers pair up."""
    assert frame.cursor is not None
    assert 0 <= frame.cursor.row < frame.rows
    assert 0 <= frame.cursor.col < frame.cols
    margins = 69 in frame.modes
    for r, row in enumerate(frame):
        assert len(row) == frame.cols
        for c, cell in enumerate(row):
            if cell.role == "wide":
                assert cell.width == 2
                assert c + 1 < frame.cols, f"orphan wide cell at ({r}, {c})"
                assert row[c + 1].role == "continuation" or (
                    c + 1 == frame.cols - 1
                    and row.wrapped
                    and row[c + 1].role == "spacer"
                )
            elif cell.role == "continuation":
                assert c > 0, f"orphan continuation at ({r}, 0)"
                assert row[c - 1].role == "wide"
            elif cell.role == "spacer":
                assert c == frame.cols - 1, f"interior spacer at ({r}, {c})"
                assert row.wrapped, f"unwrapped spacer at ({r}, {c})"
                if not margins and r + 1 < frame.rows:
                    assert frame[r + 1, 0].role == "wide"


def _wrap_shape(frame: Frame) -> list[tuple[str, bool]]:
    """Read each viewport row as its text and wrap flag."""
    return [(row.text, row.wrapped) for row in frame]


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize(
    ("wire", "cols"),
    [(b"\x1b[?40h\x1b[?3h", 132), (b"\x1b[?40h\x1b[?3l", 80)],
    ids=["deccolm-132", "deccolm-80"],
)
@pytest.mark.parametrize(
    ("profile", "wrapped"),
    [(DEFAULT, False), (GHOSTTY, True)],
    ids=["default", "ghostty"],
)
def test_deccolm_clear_obeys_the_archived_wrap_policy(
    wire: bytes, cols: int, profile: Profile, wrapped: bool, *, bytewise: bool
) -> None:
    """The profile decides whether clearing the display seals the archived row."""
    term = _wrap_term(2, 80, profile=profile)
    _wrap_feed(term, b"a" * 200 + wire, bytewise=bytewise)
    frame = term.frame
    _wrap_cells_pair_up(frame)
    assert frame.cols == cols
    assert frame.lines == ("", "")
    assert frame.cursor is not None and frame.cursor.position == (0, 0)
    assert [row.wrapped for row in frame] == [False, False]
    assert frame.history[-1].text == "a" * 80
    assert frame.history[-1].wrapped is wrapped


class _EraseCase(t.NamedTuple):
    """One display erase on a wrapped stream and the links that must remain."""

    wire: bytes
    lines: tuple[str, ...]
    wraps: tuple[bool, ...]
    cursor: tuple[int, int, bool]
    rows: int = 3
    profile: Profile | None = None
    history: tuple[tuple[str, bool], ...] = ()
    unwrapped: str | None = None
    reflowed: tuple[str, ...] | None = None


_ERASE_CASES = {
    "ed0-col0-severs-the-row-above": _EraseCase(
        b"abcdefghijklmnopqr\x1b[2;1H\x1b[J",
        ("abcdefgh", "", ""),
        (False, False, False),
        (1, 0, False),
    ),
    "ed0-mid-keeps-the-link-above": _EraseCase(
        b"abcdefghijklmnopqrstuv\x1b[2;4H\x1b[J",
        ("abcdefgh", "ijk", ""),
        (True, False, False),
        (1, 3, False),
        unwrapped="abcdefghijk",
    ),
    "ed0-phantom-severs-its-own-link": _EraseCase(
        b"abcdefghijklmnopqr\x1b[1;8HX\x1b[J",
        ("abcdefgX", "", ""),
        (False, False, False),
        (0, 7, True),
        profile=_PHANTOM,
    ),
    "ed1-mid-keeps-the-link-below": _EraseCase(
        b"abcdefghijklmnopqrstuv\x1b[2;3H\x1b[1J",
        ("", "   lmnop", "qrstuv"),
        (False, True, False),
        (1, 2, False),
    ),
    "ed1-end-severs-the-link-below": _EraseCase(
        b"abcdefghijklmnopqrstuv\x1b[2;8H\x1b[1J",
        ("", "", "qrstuv"),
        (False, False, False),
        (1, 7, False),
    ),
    "ed1-full-severs-history-then-reflows": _EraseCase(
        b"abcdefghijklmnopqrstuvwxyz1234\x1b[3;8H\x1b[1J",
        ("", "", ""),
        (False, False, False),
        (2, 7, False),
        history=(("abcdefgh", False),),
        reflowed=("Fresh", "", ""),
    ),
    "ed3-clears-history-only": _EraseCase(
        b"abcdefghijklmnopqr\x1b[3J",
        ("ijklmnop", "qr"),
        (True, False),
        (1, 2, False),
        rows=2,
    ),
}


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize("case", _ERASE_CASES.values(), ids=list(_ERASE_CASES))
def test_erase_display_and_line_keep_or_sever_wrap_links(
    case: _EraseCase, *, bytewise: bool
) -> None:
    """ED 0, 1 and 3 keep wraps that survive and sever the ones they erase."""
    term = _wrap_term(case.rows, 8, profile=case.profile)
    _wrap_feed(term, case.wire, bytewise=bytewise)
    frame = term.frame
    _wrap_cells_pair_up(frame)
    assert frame.lines == case.lines
    assert tuple(row.wrapped for row in frame) == case.wraps
    assert frame.cursor is not None
    assert (
        frame.cursor.row,
        frame.cursor.col,
        frame.cursor.pending_wrap,
    ) == case.cursor
    assert tuple((row.text, row.wrapped) for row in frame.history) == case.history
    if case.unwrapped is not None:
        assert frame.unwrapped_text == case.unwrapped
    if case.reflowed is not None:
        term.feed(b"\x1b[HFresh")
        term.resize(rows=case.rows, cols=16, reflow=True)
        assert term.frame.lines == case.reflowed


class _Resize(t.NamedTuple):
    """A mid-stream resize inside an erase scenario."""

    cols: int
    reflow: bool = False


class _WideCase(t.NamedTuple):
    """Feed steps, then the lines, wraps and cells that must result."""

    steps: tuple[str | _Resize, ...]
    check: t.Callable[[vt.Terminal], None] | None = None
    lines: tuple[str, ...] | None = None
    wraps: tuple[bool, ...] | None = None
    rows: int = 3
    cols: int = 8
    profile: Profile | None = None
    held: t.Callable[[Frame], None] | None = None


def _roles(*cells: tuple[int, int, str]) -> t.Callable[[vt.Terminal], None]:
    """Build a check of the width role of each (row, col, role) cell."""

    def check(term: vt.Terminal) -> None:
        for row, col, role in cells:
            assert term.frame[row, col].role == role, (row, col)

    return check


def _check_protected_wide(term: vt.Terminal, *, row1_wrapped: bool) -> None:
    """Check that a protected wide head and tail survive a selective erase."""
    frame = term.frame
    assert frame[0].text == "abc" and frame[0].wrapped
    assert frame[1].text == "界"
    assert frame[1, 0].text == "界" and frame[1, 0].protected
    assert frame[1, 1].role == "continuation"
    assert frame[1, 2].text == " "
    assert frame[1].wrapped is row1_wrapped
    assert frame[2].text == ""


def _check_protected_wide_across_rows(term: vt.Terminal) -> None:
    """Check that a selective erase keeps a protected glyph across rows."""
    frame = term.frame
    assert frame[1, 0].text == "界" and frame[1, 0].protected
    assert frame[1, 1].role == "continuation"


def _check_pen_filled(
    term: vt.Terminal, color: Color, *, full: tuple[int, ...], head: int = 0
) -> None:
    """Erased rows report a full used extent, no text, and the erase pen's color."""
    frame = term.frame
    for index in full:
        row = frame[index]
        assert (row.used, row.text_used, row.wrapped) == (8, 0, False)
        assert all(cell.style.bg is color for cell in row)
    if head:
        assert all(frame[1, col].style.bg is color for col in range(head))
        assert all(frame[1, col].style.bg is None for col in range(head, 8))


def _check_archived_wrap(term: vt.Terminal, *, wrapped: bool) -> None:
    """Check whether the last archived row keeps its soft-wrap link."""
    assert term.frame.history[-1].wrapped is wrapped


def _check_phantom_keeps_the_link(term: vt.Terminal) -> None:
    """Check that a phantom-column EL keeps the pending wrap and archived link."""
    frame = term.frame
    assert frame.cursor is not None and frame.cursor.pending_wrap
    assert frame.lines == ("B", "C")
    assert frame.history[-1].wrapped


def _check_spacer_held(frame: Frame) -> None:
    """Check that the frame published before the erase keeps the wrapped glyph."""
    spacer = frame.history[-1][7]
    assert spacer.role == "spacer" and spacer.style.bg is AnsiColor.BLUE
    assert frame.history[-1].wrapped
    assert frame[0, 0].text == "界" and frame[0, 1].role == "continuation"


def _check_padding_keeps_blue(term: vt.Terminal, *, extent: int, text: str) -> None:
    """Sealing a wrap keeps the archived padding blue; the viewport row takes red."""
    frame = term.frame
    last = frame.history[-1]
    assert not last.wrapped and last.text == "abcdefg"
    assert last[7].role == "normal" and last[7].style.bg is AnsiColor.BLUE
    assert frame[0].text == text
    assert frame[0, 1].style.bg is AnsiColor.RED
    assert (frame[0].used, frame[0].text_used) == (extent, len(text))


_PROTECTED_WIDE = '\x1b[1"qabc\x1b[0"qdefg\x1b[1"q界\x1b[0"qijklmnop'
_PROTECTED_PREVIOUS = '\x1b[1"qabcdefgh\x1b[0"qijklmnop'
_PROTECTED_ACROSS = 'abcdefg\x1b[1"q界\x1b[0"qxyz'
_BCE_ROWS = "abcdef\r\nghijkl\r\nmnopqr"
_SEAL = "\x1b[44mabcdefg界ijklmnopq"
_NO_WRAPS = (False, False, False)

_WIDE_CASES = {
    "cjk-spacer-ed0": _WideCase(
        ("abcdefg界xyz\x1b[2;2H\x1b[J",),
        _roles((0, 7, "normal"), (1, 0, "normal")),
        ("abcdefg", "", ""),
        _NO_WRAPS,
    ),
    "narrow-wrap-into-wide-ed0": _WideCase(
        ("abcdefgh界xyz\x1b[2;2H\x1b[J",),
        _roles((0, 7, "normal"), (1, 0, "normal")),
        ("abcdefgh", "", ""),
        _NO_WRAPS,
    ),
    "narrow-wrap-into-wide-el0": _WideCase(
        ("abcdefgh界xyz\x1b[2;2H\x1b[K",),
        _roles((0, 7, "normal"), (1, 0, "normal")),
        ("abcdefgh", "", ""),
        _NO_WRAPS,
    ),
    "cjk-spacer-ed1-row0": _WideCase(
        ("abcdefg界xyz\x1b[1;8H\x1b[1J",),
        _roles((1, 0, "normal")),
        ("", "  xyz", ""),
        _NO_WRAPS,
    ),
    "cjk-spacer-ed1-row1": _WideCase(
        ("abcdefg界xyz\x1b[2;1H\x1b[1J",),
        _roles((1, 0, "normal")),
        ("", "  xyz", ""),
        _NO_WRAPS,
    ),
    "decsed0-keeps-the-protected-glyph": _WideCase(
        (_PROTECTED_WIDE + "\x1b[1;1H\x1b[?0J",),
        functools.partial(_check_protected_wide, row1_wrapped=False),
    ),
    "decsed1-keeps-the-protected-glyph-and-link": _WideCase(
        (_PROTECTED_WIDE + "\x1b[3;4H\x1b[?1J",),
        functools.partial(_check_protected_wide, row1_wrapped=True),
    ),
    "decsed1-end-keeps-the-protected-glyph": _WideCase(
        (_PROTECTED_WIDE + "\x1b[3;8H\x1b[?1J",),
        functools.partial(_check_protected_wide, row1_wrapped=False),
    ),
    "decsed2-keeps-the-protected-glyph": _WideCase(
        (_PROTECTED_WIDE + "\x1b[?2J",),
        functools.partial(_check_protected_wide, row1_wrapped=False),
    ),
    "decsed0-severs-a-protected-predecessor": _WideCase(
        (_PROTECTED_PREVIOUS + "\x1b[1;1H\x1b[?0J",),
        None,
        ("abcdefgh", "", ""),
        _NO_WRAPS,
    ),
    "decsed1-severs-a-protected-predecessor": _WideCase(
        (_PROTECTED_PREVIOUS + "\x1b[2;8H\x1b[?1J",),
        None,
        ("abcdefgh", "", ""),
        _NO_WRAPS,
    ),
    "decsed2-severs-a-protected-predecessor": _WideCase(
        (_PROTECTED_PREVIOUS + "\x1b[?2J",),
        None,
        ("abcdefgh", "", ""),
        _NO_WRAPS,
    ),
    "selective-el-on-the-wide-tail": _WideCase(
        (_PROTECTED_ACROSS + "\x1b[2;2H\x1b[?K",),
        _check_protected_wide_across_rows,
    ),
    "selective-el-on-the-preceding-padding": _WideCase(
        (_PROTECTED_ACROSS + "\x1b[1;8H\x1b[?K",),
        _check_protected_wide_across_rows,
    ),
    "bce-ed2-fills-every-row": _WideCase(
        (_BCE_ROWS + "\x1b[41m\x1b[2J",),
        functools.partial(_check_pen_filled, color=AnsiColor.RED, full=(0, 1, 2)),
        ("", "", ""),
    ),
    "bce-ed0-fills-below-the-cursor": _WideCase(
        (_BCE_ROWS + "\x1b[42m\x1b[2;3H\x1b[0J",),
        functools.partial(_check_pen_filled, color=AnsiColor.GREEN, full=(2,)),
        ("abcdef", "gh", ""),
    ),
    "bce-ed1-fills-above-the-cursor": _WideCase(
        (_BCE_ROWS + "\x1b[43m\x1b[2;3H\x1b[1J",),
        functools.partial(_check_pen_filled, color=AnsiColor.YELLOW, full=(0,), head=3),
        ("", "   jkl", "mnopqr"),
    ),
    "one-column-ed0-keeps-the-archived-link": _WideCase(
        ("ABCD\x1b[2;1H\x1b[J",),
        functools.partial(_check_archived_wrap, wrapped=True),
        ("B", "", ""),
        _NO_WRAPS,
        cols=1,
    ),
    "one-column-ed1-severs-the-archived-link": _WideCase(
        ("ABCD\x1b[2;1H\x1b[1J",),
        functools.partial(_check_archived_wrap, wrapped=False),
        ("", "", "D"),
        _NO_WRAPS,
        cols=1,
    ),
    "one-column-ed2-severs-the-archived-link": _WideCase(
        ("ABCD\x1b[2J",),
        functools.partial(_check_archived_wrap, wrapped=False),
        ("", "", ""),
        _NO_WRAPS,
        cols=1,
    ),
    "one-column-phantom-ed0-keeps-the-archived-link": _WideCase(
        ("ABC\x1b[HB\x1b[J",),
        functools.partial(_check_archived_wrap, wrapped=True),
        ("B", ""),
        (False, False),
        rows=2,
        cols=1,
        profile=_PHANTOM,
    ),
    "one-column-phantom-el0-keeps-the-archived-link": _WideCase(
        ("ABC\x1b[HB\x1b[K",),
        _check_phantom_keeps_the_link,
        rows=2,
        cols=1,
        profile=_PHANTOM,
    ),
    "one-column-physical-el0-severs-then-reflows": _WideCase(
        ("ABC\x1b[HB\x1b[K\x1b[H\x1b[KX", _Resize(4, reflow=True)),
        functools.partial(_check_archived_wrap, wrapped=False),
        ("X", "C"),
        rows=2,
        cols=1,
        profile=_PHANTOM,
    ),
    "sealed-wrap-keeps-blue-padding-after-ed2": _WideCase(
        (_SEAL, _Resize(8), "\x1b[41m\x1b[2J"),
        functools.partial(_check_padding_keeps_blue, extent=8, text=""),
        rows=2,
        held=_check_spacer_held,
    ),
    "sealed-wrap-keeps-blue-padding-after-el0": _WideCase(
        (_SEAL, _Resize(10), "\x1b[41m\x1b[1;2H\x1b[K"),
        functools.partial(_check_padding_keeps_blue, extent=10, text=""),
        rows=2,
        held=_check_spacer_held,
    ),
    "decsed2-keeps-protected-wide-with-spacer": _WideCase(
        ('\x1b[1"q界\x1b[0"q\x1b[2G日\x1b[?2J',),
        _roles((0, 0, "wide"), (0, 1, "continuation")),
        ("界", ""),
        (False, False),
        rows=2,
        cols=2,
    ),
    "decsel0-keeps-protected-wide-with-spacer": _WideCase(
        ('\x1b[1"q界\x1b[0"q\x1b[2G日\x1b[1;2H\x1b[?0K',),
        _roles((0, 0, "wide"), (0, 1, "continuation")),
        ("界", ""),
        (False, False),
        rows=2,
        cols=2,
    ),
    "decsed2-keeps-both-protected-across-spacer": _WideCase(
        ('\x1b[1"q界\x1b[0"q\x1b[2G\x1b[1"q日\x1b[0"q\x1b[?2J',),
        _roles(
            (0, 0, "wide"), (0, 1, "spacer"), (1, 0, "wide"), (1, 1, "continuation")
        ),
        ("界", "日"),
        (True, False),
        rows=2,
        cols=2,
    ),
    "decsed2-keeps-protected-head-when-preceding-erased": _WideCase(
        ('界\x1b[2G\x1b[1"q日\x1b[0"q\x1b[?2J',),
        _roles((0, 0, "normal"), (1, 0, "wide"), (1, 1, "continuation")),
        ("", "日"),
        (True, False),
        rows=2,
        cols=2,
    ),
}


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize("case", _WIDE_CASES.values(), ids=list(_WIDE_CASES))
def test_erase_at_wide_edges_with_protection_bce_and_one_column(
    case: _WideCase, *, bytewise: bool
) -> None:
    """Erases heal wide glyphs at edges and honor DECSED, BCE and one column."""
    term = _wrap_term(case.rows, case.cols, profile=case.profile)
    held: Frame | None = None
    for step in case.steps:
        if isinstance(step, _Resize):
            term.resize(rows=case.rows, cols=step.cols, reflow=step.reflow)
        else:
            _wrap_feed(term, step, bytewise=bytewise)
        held = held or term.frame
    frame = term.frame
    _wrap_cells_pair_up(frame)
    if case.held is not None:
        assert held is not None
        case.held(held)
    if case.lines is not None:
        assert frame.lines == case.lines
    if case.wraps is not None:
        assert tuple(row.wrapped for row in frame) == case.wraps
    if case.check is not None:
        case.check(term)


class _ResizeCase(t.NamedTuple):
    """A terminal, a resize and the screen after more input."""

    rows: int
    cols: int
    wire: bytes
    new_rows: int
    new_cols: int
    post: bytes
    lines: tuple[str, ...]
    cursor: tuple[int, int, bool] | None = None
    profile: Profile | None = None
    wraps: tuple[bool, ...] | None = None
    history: tuple[str, ...] = ()


_RESIZE_CASES = {
    "same-size-preserves-pending-wrap": _ResizeCase(
        2, 4, b"\x1b[1;2rABCD", 2, 4, b"E", ("ABCD", "E"), (1, 1, False)
    ),
    "widen-unwraps-pending-wrap": _ResizeCase(
        2, 4, b"ABCD", 2, 8, b"E", ("ABCDE", ""), (0, 5, False)
    ),
    "xterm-no-reflow-widen-retains-pending-wrap": _ResizeCase(
        2, 4, b"ABCD", 2, 8, b"E", ("ABCD", "E"), (1, 1, False), profile=_XTERM
    ),
    "widen-with-a-wide-glyph-at-the-margin": _ResizeCase(
        2, 4, "AB界".encode(), 2, 8, b"E", ("AB界E", ""), (0, 5, False)
    ),
    "exact-fit-shrink-adds-no-blank-row": _ResizeCase(
        2, 8, b"ABCD", 2, 4, b"E", ("ABCD", "E"), (1, 1, False)
    ),
    "alternate-resize-syncs-the-saved-primary-cursor": _ResizeCase(
        2,
        4,
        b"ABCDabc\x1b[?1049h",
        2,
        8,
        b"\x1b[?1049lX",
        ("ABCDabcX", ""),
        (0, 7, True),
    ),
    "widen-joins-the-archived-continuation": _ResizeCase(
        2,
        8,
        b"abcdefghijklmnopqr",
        2,
        16,
        b"",
        ("abcdefghijklmnop", "qr"),
        (1, 2, False),
    ),
    "widen-keeps-padding-below-a-hard-history-line": _ResizeCase(
        2,
        8,
        b"abcdefgh\r\nFresh\r\n\x1b[1;6H",
        2,
        16,
        b"",
        ("Fresh", ""),
        (0, 5, False),
        history=("abcdefgh",),
    ),
    "widen-joins-a-soft-wrap-above-a-hard-line": _ResizeCase(
        4,
        10,
        b"0123456789abcdefgh\r\nhard",
        4,
        20,
        b"",
        ("0123456789abcdefgh", "hard", "", ""),
        wraps=(False, False, False, False),
    ),
    "alternate-screen-crops-without-reflow": _ResizeCase(
        4,
        20,
        b"\x1b[?1049h\x1b[H0123456789abcdefgh",
        4,
        10,
        b"",
        ("0123456789", "", "", ""),
        wraps=(False, False, False, False),
    ),
}


@pytest.mark.parametrize("case", _RESIZE_CASES.values(), ids=list(_RESIZE_CASES))
def test_resize_keeps_pending_wrap_and_reflows_by_profile(case: _ResizeCase) -> None:
    """A resize keeps pending wrap and wide glyphs, and reflows only when allowed."""
    term = _wrap_term(case.rows, case.cols, profile=case.profile, scrollback=10)
    term.feed(case.wire)
    term.resize(rows=case.new_rows, cols=case.new_cols)
    term.feed(case.post)
    frame = term.frame
    _wrap_cells_pair_up(frame)
    assert frame.lines == case.lines
    if case.cursor is not None:
        assert frame.cursor is not None
        assert (
            frame.cursor.row,
            frame.cursor.col,
            frame.cursor.pending_wrap,
        ) == case.cursor
    if case.wraps is not None:
        assert tuple(row.wrapped for row in frame) == case.wraps
    assert tuple(row.text for row in frame.history) == case.history
    if case.history:
        assert not frame.history[-1].wrapped


def test_decslrm_partial_scroll_keeps_wide_glyphs_whole() -> None:
    """Margin scrolls and edits never split a wide glyph or leave an orphan spacer."""
    term = _wrap_term(3, 8)
    term.feed_text("A漢BB中C\r\n..日本ZZ")
    term.feed(b"\x1b[?69h\x1b[3;6s\x1b[1;3H\x1b[S")
    frame = term.frame
    _wrap_cells_pair_up(frame)
    assert frame.lines[0] == "A 日本 C"
    assert frame.lines[1] == "..    ZZ"
    assert [frame[0, c].role for c in range(2, 6)] == [
        "wide",
        "continuation",
        "wide",
        "continuation",
    ]
    assert (frame[0, 2].text, frame[0, 4].text) == ("日", "本")

    term.feed(b"\x1b[T")
    frame = term.frame
    _wrap_cells_pair_up(frame)
    assert frame.lines[:2] == ("A      C", "..日本ZZ")
    assert (frame[1, 2].role, frame[1, 4].role) == ("wide", "wide")

    onto_bottom = _wrap_term(3, 6)
    onto_bottom.feed(b"\x1b[2;1HGHIJK" + "漢".encode() + b"\x1b[1;1H\x1b[1T\x1b[3;1H\n")
    _wrap_cells_pair_up(onto_bottom.frame)

    # DCH and ICH inside the margins leave a wrapped row's flag and damage alone.
    edited = _wrap_term(3, 6)
    edited.feed(b"ABCDEFG\x1b[?69h\x1b[3;6s\x1b[1;1H")
    before = edited.working_frame()
    edited.feed(b"\x1b[P\x1b[@")
    after = edited.working_frame()
    assert after[0].wrapped
    assert after.row_changes_since(before).dirty_rows == ()

    # SD that clears a wrapped wide glyph's row leaves no orphan spacer behind.
    scrolled = _wrap_term(4, 6)
    scrolled.feed("ABCDE日12".encode() + b"\x1b[?69h\x1b[3;6s\x1b[1;1H\x1b[T\x1b[?69l")
    assert not scrolled.frame[1].wrapped
    assert scrolled.frame[1, 5].role != "spacer"

    # IL with margins does not mark a row wrapped over a blank right edge.
    lines_in = _wrap_term(3, 6)
    lines_in.feed("ABCDE日1234".encode() + b"\x1b[?69h\x1b[2;5s\x1b[2;2H\x1b[L")
    assert not (lines_in.frame[0].wrapped and lines_in.frame[0, 5].text == " ")

    # ICH leaves an unwritten gap where a cursor advance would.
    inserted = _wrap_term(2, 6)
    inserted.feed("ABC日".encode() + b"\x1b[?69h\x1b[2;4s\x1b[1;2H\x1b[@")
    typed = _wrap_term(2, 6)
    typed.feed(b"A BC")
    assert inserted.frame[0].text == "A BC"
    gap = _wrap_term(2, 6)
    gap.feed(b"A\x1b[CBC")
    assert inserted.frame[0] == gap.frame[0]
    assert inserted.frame[0].display_text == typed.frame[0].display_text
    assert not inserted.frame[0, 1].written and typed.frame[0, 1].written
    assert inserted.frame[0] != typed.frame[0]

    # An alternate-screen resize crops without reflow and heals the cut glyph.
    alt = _wrap_term(3, 4)
    alt.feed(b"\x1b[?1049h" + "ABC日".encode())
    alt.resize(rows=3, cols=6)
    alt.feed(b"\x1b[1;5HXY")
    assert alt.frame[0, 3].role != "spacer"
    assert alt.frame[0].text == "ABC XY"
    _wrap_cells_pair_up(alt.frame)


_FUZZ_TOKENS: tuple[bytes, ...] = (
    b"abc",
    b"ABCD",
    "日本".encode(),
    "🧑‍🌾".encode(),
    "🇯🇵".encode(),
    "❤️".encode(),
    "á".encode(),
    b"\r",
    b"\n",
    b"\x08",
    b"\t",
    b"\x1b[A",
    b"\x1b[B",
    b"\x1b[C",
    b"\x1b[D",
    b"\x1b[1;1H",
    b"\x1b[2;3H",
    b"\x1b[@",
    b"\x1b[2@",
    b"\x1b[P",
    b"\x1b[2P",
    b"\x1b[2X",
    b"\x1b[K",
    b"\x1b[1K",
    b"\x1b[2K",
    b"\x1b[J",
    b"\x1b[2J",
    b"\x1b[3J",
    b"\x1b[L",
    b"\x1b[M",
    b"\x1b[S",
    b"\x1b[T",
    b"\x1b[2;5r",
    b"\x1b[r",
    b"\x1b[?69h\x1b[2;7s",
    b"\x1b[?69l",
    b"\x1b[31;44m",
    b"\x1b[0m",
    b"\x1b[?1049h",
    b"\x1b[?1049l",
    b"\x1b[?2026h",
    b"\x1b[?2026l",
)


def _wrap_signature(frame: Frame) -> tuple[object, ...]:
    """Everything a viewer sees: rows, cursor, and archived rows."""
    return (frame.cols, frame.grid, frame.cursor, frame.history, frame.buffer_kind)


def test_random_streams_keep_cells_and_replicas_consistent() -> None:
    """Seeded streams keep cells paired, feeds split or whole agree, replicas follow."""
    rng = random.Random(20261121)
    for trial in range(80):
        rows, cols = rng.choice((4, 6, 8)), rng.choice((6, 8, 12))
        split = _wrap_term(rows, cols, scrollback=30)
        whole = _wrap_term(rows, cols, scrollback=30)
        stream = b"".join(rng.choice(_FUZZ_TOKENS) for _ in range(28))
        seen = split.frame
        history: list[Row] = list(seen.history)
        viewport: list[Row] = list(seen.grid)
        start = 0
        while start < len(stream):
            step = rng.randint(1, 11)
            split.feed(stream[start : start + step])
            start += step
            frame = split.frame
            frame.row_changes_since(seen).apply_rows(history, viewport)
            seen = frame
            assert (tuple(history), tuple(viewport)) == (frame.history, frame.grid)
        whole.feed(stream)
        _wrap_cells_pair_up(split.working_frame())
        assert _wrap_signature(split.working_frame()) == _wrap_signature(
            whole.working_frame()
        )
        if trial % 4 == 0:
            new_rows, new_cols = rng.choice((3, 6, 9)), rng.choice((5, 8, 14))
            split.resize(rows=new_rows, cols=new_cols)
            _wrap_cells_pair_up(split.working_frame())
            frame = split.frame
            frame.row_changes_since(seen).apply_rows(history, viewport)
            assert (tuple(history), tuple(viewport)) == (frame.history, frame.grid)
