"""Tests for ``libvt.terminal``, ``Profile`` quirks, ``?2026``, and deltas."""

from __future__ import annotations

import ast
import copy
import dataclasses
import inspect
import pickle
import random
import subprocess
import sys
import time
import typing as t

import pytest

import libvt
from libvt._ucd import WidthRole, display_width
from libvt.config import (
    DEFAULT_PROFILE,
    ColorScheme,
    DeccolmBehavior,
    Identity,
    InputBehavior,
    Policy,
    Profile,
    QueryBehavior,
    RisAltScreenBehavior,
    ScreenBehavior,
    SixelErasePolicy,
    UnicodeBehavior,
)
from libvt.contrib.tmux.capture import decode_tmux_capture
from libvt.contrib.tmux.profile import TMUX_PROFILE, tmux_profile
from libvt.events import Bell, Event, RenderHoldChanged, ScreenErased
from libvt.exc import ProtocolError
from libvt.modes import DecrpmValue, Mode, is_private_mode_supported
from libvt.profiles import (
    GHOSTTY_PROFILE,
    KITTY_PROFILE,
    LINUX_CONSOLE_PROFILE,
    XTERM_PROFILE,
)
from libvt.recorder import (
    CompositeRecorder,
    FlightRecorder,
    TerminalRecorder,
    find_flight_recorder,
)
from libvt.screen import CursorShape, RowView, Screen, ScrollRegion, format_rows_text
from libvt.snapshot import CellSpan
from libvt.style import AnsiColor, Hyperlink
from libvt.terminal import (
    Formatter,
    OutputFormat,
    ResyncReason,
    ScreenDelta,
    Snapshot,
    StopOn,
    SyncToken,
)
from libvt.testing import format_flight_recorder, serialize_vt_snapshot


class TmuxVersionCase(t.NamedTuple):
    """Typed version-parsing scenario for :func:`tmux_profile`."""

    test_id: str
    version: str
    rep_wraps: bool
    sixel_erase_policy: SixelErasePolicy


TMUX_VERSION_CASES: list[TmuxVersionCase] = [
    TmuxVersionCase("tmux-3.8a", "tmux 3.8a", False, "whole_image"),
    TmuxVersionCase("tmux-3.8-rc3", "tmux 3.8-rc3", False, "whole_image"),
    TmuxVersionCase("next-3.9", "next-3.9", True, "cell_mask"),
    TmuxVersionCase("release-3.9", "3.9", True, "cell_mask"),
]


@pytest.mark.parametrize(
    "case",
    TMUX_VERSION_CASES,
    ids=[c.test_id for c in TMUX_VERSION_CASES],
)
def test_tmux_profile_version_matrix(case: TmuxVersionCase) -> None:
    """``tmux_profile`` gates ``REP`` wrap and ``SIXEL`` erase policy by version."""
    prof = tmux_profile(case.version)
    assert prof.screen.rep_wraps is case.rep_wraps
    assert prof.screen.sixel_erase_policy == case.sixel_erase_policy
    term = libvt.Terminal(rows=2, cols=5, profile=prof)
    term.feed(b"1234X\x1b[2b")
    assert term.lines == (("1234X", "XX") if case.rep_wraps else ("1234X", ""))


def test_charsets_g0_g3_decsc_and_linux_console_profile() -> None:
    """``G0..G3`` DEC graphics, ``DECSC``/``DECRC``, and ``LINUX_CONSOLE_PROFILE``."""
    term = libvt.Terminal(rows=3, cols=16)
    term.feed(b"\x1b(0lqqqk\x1b7\x1b(B plain\x1b8x")
    assert term[0].text == "┌───┐│plain"

    term.reset()
    term.feed(b"\x1b)0\x0emqj\x0fa\x1b*0\x1bNl\x1b+0\x1bOkz")
    assert term[0].text == "└─┘a┌┐z"

    lt = libvt.Terminal(rows=2, cols=8, profile=LINUX_CONSOLE_PROFILE)
    lt.feed(b"\x0elqqk\x0f")
    assert lt[0].text == "┌──┐"


def test_csi_motions_selective_erase_ed3_ed2_and_decstr() -> None:
    """``CBT/CHT``, ``HPR/VPR``, ``DECSCA``, ``ED 2/3/22``, ``DECALN``, ``DECSTR``."""
    term = libvt.Terminal(rows=4, cols=24, scrollback=20)
    term.feed(b"\x1b[2Ia\x1b[2Zb")
    assert (term[0, 16].text, term[0, 8].text) == ("a", "b")

    term.reset()
    term.feed(b'\x1b[1"qSAFE\x1b[0"qWIPE\x1b[?2K\x1b[?2J')
    assert term[0].text == "SAFE"
    term.feed(b"\x1b[2J")
    assert term[0].text == ""

    term.reset()
    term.feed(b"first\r\nsecond\x1b[22J")
    assert (term.text, [r.text for r in term.history]) == ("", ["first", "second"])

    # HPR / VPR obey DECOM and are ignored quietly under TMUX_PROFILE.
    margin_t = libvt.Terminal(rows=4, cols=8)
    margin_t.feed(b"\x1b[?69h\x1b[2;3r\x1b[3;6s\x1b[2;3H\x1b[10a\x1b[10e")
    assert (margin_t.cursor.row, margin_t.cursor.col) == (3, 7)
    margin_t.feed(b"\x1b[?6h\x1b[1a\x1b[1e\x1b[99a\x1b[99e")
    assert (margin_t.cursor.row, margin_t.cursor.col) == (2, 5)

    tm_strict = libvt.Terminal(
        rows=2,
        cols=8,
        profile=TMUX_PROFILE,
        policy=Policy(strict=True),
    )
    tm_strict.feed(b"A\x1b[3aB\x1b[2eC\x1b[!p")
    assert tm_strict[0].text == "ABC"

    # DECALN resets margins/wraps; non-print clears REP; ?47/?1049 share DECRQM truth.
    aln_t = libvt.Terminal(rows=2, cols=4)
    aln_t.feed(b"ABCDEF\x1b[?69h\x1b[2;3s\x1b#8")
    assert (aln_t.lines, aln_t[0].wrapped) == (("EEEE", "EEEE"), False)
    aln_t.feed(b"\x1b[1;1HA\x1b[C\x1b[3b\x1b[?47h\x1b[?1049l\x1b[?47$p")
    assert aln_t.drain_replies() == b"\x1b[?47;2$y"

    # ED 3 preserves viewport & pending_wrap; alt ED 3 obeys profile flag.
    ed3_t = libvt.Terminal(rows=2, cols=4, scrollback=10, record_events=True)
    ed3_t.feed(b"old\r\nnew\r\nABCD")
    ed3_t.drain_events()
    ed3_t.feed(b"\x1b[3J\x1b[?3J\x1b[99J")
    assert (tuple(ed3_t.history), ed3_t.lines, ed3_t.cursor.pending_wrap) == (
        (),
        ("new", "ABCD"),
        True,
    )
    assert [e for e in ed3_t.drain_events() if isinstance(e, ScreenErased)] == []

    def_alt = libvt.Terminal(rows=2, cols=6, scrollback=10, profile=DEFAULT_PROFILE)
    def_alt.feed(b"h1\r\nh2\r\nv\x1b[?1049hALT\x1b[3J")
    assert [r.text for r in def_alt.history] == ["h1"]

    # TMUX_PROFILE ignores DECSTR and scrolls primary ED 2 / ED 0 at (0,0) to history.
    tm2 = libvt.Terminal(rows=4, cols=10, scrollback=20, profile=TMUX_PROFILE)
    tm2.feed(b"ROW_ONE\r\nROW_TWO\x1b[4;5H\x1b[44m\x1b[2J")
    assert [r.text for r in tm2.history] == ["ROW_ONE", "ROW_TWO"]
    assert (tm2[0, 0].style.bg, tm2.cursor.row, tm2.cursor.col) == (
        AnsiColor.BLUE,
        3,
        4,
    )
    tm2.feed(b"\x1b[0m\x1b[HHOME_ROW\x1b[H\x1b[J\x1b[?1049hALT_LINE\x1b[2J")
    assert [r.text for r in tm2.history] == [
        "ROW_ONE",
        "ROW_TWO",
        "HOME_ROW",
        "",
        "",
        "",
    ]
    assert tm2.history[3][0].style.bg == AnsiColor.BLUE


def test_right_margin_vs16_zwsp_bmp_slicing_and_no_autowrap_fast_path() -> None:
    """Right-margin ``VS16`` preserves SGR/margins/``IRM``, ``ZWSP`` breaks, ``?7l``."""
    payload = "\x1b[31mabc1\x1b[34m\ufe0f\u20e3Z"
    for per_byte in (False, True):
        term = libvt.Terminal(rows=3, cols=4)
        if per_byte:
            raw = payload.encode("utf-8")
            for idx in range(len(raw)):
                term.feed(raw[idx : idx + 1])
        else:
            term.feed_str(payload)
        assert (term[0].text, term[0].wrapped) == ("abc", True)
        assert (term[1, 0].text, term[1, 0].width, term[1, 0].style.fg) == (
            "1\ufe0f\u20e3",
            2,
            AnsiColor.RED,
        )
        assert (term[1, 2].text, term[1, 2].style.fg) == ("Z", AnsiColor.BLUE)

    bounded = libvt.Terminal(rows=4, cols=4)
    bounded.feed_str("\x1b[1;2rL0\r\nabc1\ufe0f\u20e3Z")
    assert (bounded[0].text, bounded[0].wrapped, bounded[1, 0].text) == (
        "abc",
        True,
        "1\ufe0f\u20e3",
    )

    irm = libvt.Terminal(rows=3, cols=4)
    irm.feed_str("\x1b[2;1HXY\x1b[1;1H\x1b[4habc1\ufe0f\u20e3")
    assert (irm[1, 0].text, irm[1, 2].text, irm[1, 3].text) == (
        "1\ufe0f\u20e3",
        "X",
        "Y",
    )

    zwsp = libvt.Terminal(rows=2, cols=6)
    zwsp.feed_str("1\u200b\ufe0fA")
    assert (zwsp[0, 0].width, zwsp[0, 1].text) == (1, "A")

    # Narrow-BMP slice fast path + split GCB_PREPEND + ?7l clamp & O(cols) collapse.
    bmp = libvt.Terminal(rows=3, cols=8)
    bmp.feed("\x1b[32mcafé\x1b[2b ─│┌┐".encode())
    assert (bmp[0].text, bmp[0].wrapped, bmp[1].text) == ("cafééé ─", True, "│┌┐")

    split = libvt.Terminal(rows=2, cols=8)
    split.feed("\u0600".encode())
    split.feed(b"1")
    assert split[0, 0].text == "\u06001"

    no_wrap = libvt.Terminal(rows=2, cols=4)
    no_wrap.feed("\x1b[?7lABC\u26a0\ufe0f".encode())
    assert (display_width(no_wrap[0].text) <= 4, no_wrap[0, 3].width) == (True, 1)

    t0 = time.monotonic()
    no_wrap.feed_str("\x1b[1;1H" + ("ABCD" * 2_500) + "!")
    assert time.monotonic() - t0 < 0.1
    assert no_wrap[0].text == "ABC!"


def test_tmux_phantom_column_reverse_wrap_and_il_dl() -> None:
    """``TMUX_PROFILE`` models phantom col ``cols``, reverse ``BS``, and ``IL/DL``."""
    xt = libvt.Terminal(rows=3, cols=5, profile=XTERM_PROFILE)
    xt.feed(b"12345\x1b[1DX")
    assert xt[0].text == "123X5"
    xt.reset()
    xt.feed(b"\x1b[?45habcdef\x08\x08Z")
    assert xt[0].text == "abcdZ"

    tm = libvt.Terminal(rows=3, cols=5, profile=TMUX_PROFILE)
    tm.feed(b"12345\x1b[1DX")
    assert tm[0].text == "1234X"
    tm.reset()
    tm.feed(b"abcdef\x08\x08Z")
    assert tm[0].text == "abcdZ"

    tm.reset()
    tm.feed(b"\x1b[7mHEAD!\x1b[K\x1b[0m")
    assert (tm[0].text, tm[0, 4].style.reverse, tm.cursor.pending_wrap) == (
        "HEAD!",
        True,
        True,
    )

    tm.reset()
    tm.feed(b"12345\r\nrow-2\x1b[1;1H12345\x1b[J\x1b[X\x1b[@\x1b[P\x1b[6n")
    assert (tm.lines, tm.cursor.pending_wrap, tm.drain_replies()) == (
        ("12345", "", ""),
        True,
        b"\x1b[1;6R",
    )

    tm.reset()
    tm.feed(b"12345\nX")
    assert tm.lines == ("12345", "", "X")
    tm.reset()
    tm.feed(b"\x1b[2;1H12345\x1bMX")
    assert tm.lines == ("", "X2345", "")
    tm.reset()
    tm.feed(b"12345\x1b7\x1b8X")
    assert tm[0].text == "1234X"

    tm.reset()
    tm.feed(b"abcde\r\n12345\x1b[2;4H\x1b[L\x1b[M")
    assert tm.cursor.col == 3


def test_sync_2026_cow_feed_until_and_expiry() -> None:
    """``?2026`` freezes pre-``BSU`` state across cuts, steps, and expires safely."""
    payload = b"B\x1b[?2026hC"
    for chunks in (
        [payload],
        [bytes([b]) for b in payload],
        [payload[:3], payload[3:]],
    ):
        term = libvt.Terminal(rows=2, cols=8)
        term.feed(b"A")
        assert term.committed[0].text == "A"
        for chunk in chunks:
            term.feed(chunk)
        held = term.committed
        assert (held[0].text, held.cursor.col) == ("AB", 2)
        assert Mode.SYNCHRONIZED_OUTPUT not in held.modes
        term.feed(b"\x1b[?2026l")
        assert term.committed[0].text == "ABC"

    term2 = libvt.Terminal(rows=3, cols=16, record_events=True)
    term2.feed(b"A\x1b[?2026h\x1b[2;3H\x1b[?25l\x1b]2;Next\x07\x1b[6n\x1b[?2026$p")
    held2 = term2.committed
    assert (held2.cursor.row, held2.cursor.col, held2.cursor.visible, held2.title) == (
        0,
        1,
        True,
        "",
    )
    assert term2.drain_replies() == b"\x1b[2;3R\x1b[?2026;1$y"

    cur_gen = term2.sync_generation
    assert term2.expire_synchronized_output(cur_gen - 1) is False
    assert term2.expire_synchronized_output(cur_gen) is True
    assert term2.committed.title == "Next"
    hold_events = [e for e in term2.drain_events() if isinstance(e, RenderHoldChanged)]
    assert hold_events[-1].expired is True

    # StopOn.GROUND waits for complete multi-byte UTF-8 scalar.
    utf8_term = libvt.Terminal(rows=2, cols=10)
    assert utf8_term.feed_until("日".encode()[:2], stop=StopOn.GROUND).stopped_on == (
        StopOn.EOF
    )
    part2 = utf8_term.feed_until("日A".encode()[2:], stop=StopOn.GROUND)
    assert (part2.stopped_on, part2.offset, utf8_term[0, 0].text) == (
        StopOn.GROUND,
        1,
        "日",
    )


def test_formatters_bce_xss_and_snapshot_immutability() -> None:
    """``Formatter`` preserves VT BCE, sanitizes HTML URIs, and freezes ``Snapshot``."""
    term = libvt.Terminal(rows=2, cols=20)
    term.feed(
        b"\x1b[42;31;4:3;9;53mHI\x1b[K\r\n"
        b"\x1b[0m\x1b]8;;https://example.com\x07ok\x1b]8;;\x07 "
        b"\x1b]8;;javascript:alert(1)\x07bad\x1b]8;;\x07",
    )
    snap = term.snapshot()
    assert snap.format(OutputFormat.PLAIN) == "HI\nok bad"
    assert snap[0, 19].style.bg == AnsiColor.GREEN

    rt = libvt.Terminal(rows=2, cols=20)
    rt.feed_str(snap.format(OutputFormat.VT))
    assert (rt[0].text, rt[0, 19].style.bg) == ("HI", AnsiColor.GREEN)

    html_out = snap.format(OutputFormat.HTML)
    assert 'href="https://example.com"' in html_out
    assert "javascript:" not in html_out
    assert "text-decoration-style:wavy" in html_out
    assert snap.to_dict()["rows"] == 2

    with pytest.raises(AttributeError):
        snap.title = "mutated"  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        t.cast("dict[str, object]", snap.program_statuses)["x"] = None

    strict_term = libvt.Terminal(rows=2, cols=10, policy=Policy(strict=True))
    with pytest.raises(ProtocolError):
        strict_term.feed(b"\x1b[999z")


def _replay_vt(
    snapshot: Snapshot, *, profile: Profile = DEFAULT_PROFILE
) -> libvt.Terminal:
    replay = libvt.Terminal(rows=snapshot.rows, cols=snapshot.cols, profile=profile)
    replay.feed_str(snapshot.format(OutputFormat.VT, profile=profile))
    return replay


@pytest.mark.parametrize(
    ("cols", "prefix", "lines"),
    [
        (3, "ABC", ("ABC", "D")),
        (3, "AB ", ("AB ", "D")),
        (1, "A", ("A", "D")),
        (4, "ab日", ("ab日", "D")),
        (4, "abc日", ("abc", "日D")),
    ],
)
def test_vt_format_resumes_pending_wrap(
    cols: int, prefix: str, lines: tuple[str, str]
) -> None:
    """Continue at the margin after replaying narrow or wide glyphs."""
    live = libvt.Terminal(rows=2, cols=cols)
    live.feed_str(prefix)
    snap = live.committed
    replay = _replay_vt(snap)
    assert replay.committed.lines == snap.lines

    live.feed(b"D")
    replay.feed(b"D")
    assert replay.committed.lines == live.committed.lines == lines
    assert replay.cursor == live.cursor
    assert replay.committed[0].wrapped is True


@pytest.mark.parametrize(
    ("cols", "prefix", "lines"),
    [(2, "a日", ("a", "日", "D")), (4, "abc日月", ("abc", "日月", "D"))],
)
def test_vt_format_resumes_wide_edge_after_spacer_head(
    cols: int, prefix: str, lines: tuple[str, str, str]
) -> None:
    """Keep the wide spacer when resuming after a second wide glyph."""
    live = libvt.Terminal(rows=3, cols=cols)
    live.feed_str(prefix)
    replay = _replay_vt(live.committed)
    assert replay[0, cols - 1].width_role is WidthRole.SPACER_HEAD
    assert replay[1, cols - 1].width_role is WidthRole.SPACER_TAIL

    live.feed(b"D")
    replay.feed(b"D")
    assert replay.committed.lines == live.committed.lines == lines
    assert replay.cursor == live.cursor
    assert replay.committed[0].wrapped and replay.committed[1].wrapped


def test_vt_format_resumes_protected_edge_inside_margins() -> None:
    """Preserve a shaped region, the edge glyph, and the active pen."""
    live = libvt.Terminal(rows=4, cols=8)
    live.feed(b"head\x1b[2;4r\x1b[?69h\x1b[2;5s\x1b[?6hab")
    live.feed_str('\x1b[32m\x1b[1"q日\x1b[31m\x1b[0"q\x1b[4h')
    replay = _replay_vt(live.committed)
    assert replay.committed.lines == live.committed.lines
    assert replay.cursor == live.cursor
    assert replay[1, 3] == live[1, 3]
    assert replay[1, 3].style.fg == AnsiColor.GREEN
    assert replay[1, 3].protected

    live.feed(b"D")
    replay.feed(b"D")
    assert replay.committed.lines == live.committed.lines == ("head", " ab日", " D", "")
    assert replay.cursor == live.cursor
    assert replay[2, 1].style.fg == AnsiColor.RED
    assert not replay[2, 1].protected


def test_vt_format_restores_character_protection() -> None:
    """Keep protected cells through DECSEL after replay."""
    live = libvt.Terminal(rows=1, cols=4)
    live.feed(b'\x1b[1"qA\x1b[0"qB')
    replay = _replay_vt(live.committed)
    assert replay.committed.lines == ("AB",)
    assert replay[0, 0].protected is True
    assert replay[0, 1].protected is False

    live.feed(b"\r\x1b[?2K")
    replay.feed(b"\r\x1b[?2K")
    assert replay.committed.lines == live.committed.lines == ("A",)


@pytest.mark.parametrize(
    ("prefix", "cols", "protected"),
    [
        ('\x1b[?2027l\x1b[1"q🇺\x1b[0"q🇬Z\x1b[?2027h', 3, "🇺"),
        ('\x1b[?2027h\x1b[1"q🇺🇬\x1b[0"q🇨Z\x1b[?2027l', 4, "🇺🇬"),
        ('\x1b[?2027l\x1b[1"q✈️\x1b[0"qZ\x1b[?2027h', 2, "✈️"),
        ('\x1b[?2027h\x1b[1"qA✈️\x1b[?2027l', 3, "A✈️"),
    ],
)
def test_vt_format_preserves_glyphs_written_in_an_earlier_mode(
    prefix: str, cols: int, protected: str
) -> None:
    """Keep stored glyph widths, boundaries, and protection after a mode change."""
    live = libvt.Terminal(rows=2, cols=cols)
    live.feed_str(prefix)
    frame = live.committed
    replay = _replay_vt(frame)
    assert list(replay[0]) == list(frame[0])
    assert replay.cursor == frame.cursor
    assert replay.committed.modes == frame.modes
    live.feed(b"\r\x1b[?2K")
    replay.feed(b"\r\x1b[?2K")
    assert replay.lines == live.lines == (protected, "")
    assert frame[0, 0].protected


def test_vt_format_keeps_a_glyph_boundary_across_soft_wrap() -> None:
    """Keep a legacy regional indicator separate from the following flag."""
    live = libvt.Terminal(rows=3, cols=2)
    live.feed_str("\x1b[?2027lA🇺\x1b[?2027h🇺🇬")
    frame = live.committed
    replay = _replay_vt(frame)
    assert frame[0].wrapped and replay[0].wrapped
    assert replay[0] == frame[0]
    assert replay[1] == frame[1]
    assert replay.cursor == frame.cursor
    replay.feed(b"Z")
    live.feed(b"Z")
    assert replay.lines == live.lines == ("A🇺", "🇺🇬", "Z")


@pytest.mark.parametrize("horizontal", [False, True])
def test_vt_format_restores_scroll_margins(horizontal: bool) -> None:
    """Keep origin-relative addressing within the captured margins."""
    live = libvt.Terminal(rows=4, cols=8)
    live.feed(b"head\x1b[2;3r")
    if horizontal:
        live.feed(b"\x1b[?69h\x1b[2;7s")
    live.feed(b"\x1b[?6hA")
    replay = _replay_vt(live.committed)
    assert replay.committed.lines == live.committed.lines
    assert replay.cursor == live.cursor

    suffix = b"\x1b[1;2HQ"
    live.feed(suffix)
    replay.feed(suffix)
    row = " AQ" if horizontal else "AQ"
    assert replay.committed.lines == live.committed.lines == ("head", row, "", "")
    assert replay.screen.scroll_region == live.screen.scroll_region


def test_vt_format_restores_active_pen() -> None:
    """Continue with the active SGR, OSC 8, and DECSCA pen."""
    live = libvt.Terminal(rows=1, cols=8)
    live.feed(b'\x1b[34mX\x1b[31m\x1b[1"q\x1b]8;id=link;https://example.com\x1b\\')
    replay = _replay_vt(live.committed)
    assert replay[0, 0] == live[0, 0]

    live.feed(b"Z")
    replay.feed(b"Z")
    assert replay[0, 1] == live[0, 1]
    assert replay[0, 1].style.fg == AnsiColor.RED
    assert replay[0, 1].hyperlink == Hyperlink(uri="https://example.com", id="link")
    assert replay[0, 1].protected


@pytest.mark.parametrize(
    "change",
    [b'\x1b[0"q', b"\x1b[32m", b"\x1b]8;;\x1b\\"],
)
def test_vt_format_freezes_pen_and_margins_during_sync(change: bytes) -> None:
    """Replay committed and live snapshots with their own pen and margins."""
    live = libvt.Terminal(rows=4, cols=6)
    live.feed(
        b'\x1b[2;4r\x1b[?6h\x1b[31m\x1b[1"q\x1b]8;;https://example.com\x1b\\A',
    )
    live.feed(b"\x1b[?2026h" + change)
    held = live.committed
    live.feed(b'\x1b[?6l\x1b[1;3r\x1b[32m\x1b[0"q\x1b]8;;\x1b\\B')
    assert live.committed is held
    current = live.snapshot()
    live.feed(b"\x1b[?2026l")
    assert live.committed.format(OutputFormat.VT) == current.format(OutputFormat.VT)
    live.feed(b"\x1b[2J")

    r_held = _replay_vt(held)
    r_work = _replay_vt(current)
    r_held.feed(b"Z")
    r_work.feed(b"Z")
    assert r_held.committed.lines == ("", "AZ", "", "")
    assert r_work.committed.lines == ("BZ", "A", "", "")
    assert r_held[1, 1].style.fg == AnsiColor.RED
    assert r_held[1, 1].protected
    assert r_held[1, 1].hyperlink == Hyperlink(uri="https://example.com")
    assert r_work[0, 1].style.fg == AnsiColor.GREEN
    assert not r_work[0, 1].protected
    assert r_work[0, 1].hyperlink is None
    assert r_held.screen.scroll_region == ScrollRegion(1, 3, 0, 5)
    assert r_work.screen.scroll_region == ScrollRegion(0, 2, 0, 5)


def test_vt_format_preserves_erased_background() -> None:
    """Keep a painted blank row erased and restore the active SGR pen."""
    live = libvt.Terminal(rows=1, cols=4)
    live.feed(b"\x1b[42m\x1b[2K\x1b[31m")
    replay = _replay_vt(live.committed)
    assert replay.committed[0].text == ""
    assert replay.committed[0].runs == live.committed[0].runs
    assert replay[0, 3].style.bg == AnsiColor.GREEN

    live.feed(b"Z")
    replay.feed(b"Z")
    assert replay[0, 0] == live[0, 0]
    assert replay[0, 0].style.fg == AnsiColor.RED


def test_vt_format_leaves_erased_edge_unwritten() -> None:
    """Keep BCE cells erased when EL retains phantom wrap at the margin."""
    live = libvt.Terminal(rows=2, cols=4, profile=TMUX_PROFILE)
    live.feed(b"ABCD\x1b[42m\x1b[2K")
    assert live.cursor.pending_wrap
    replay = _replay_vt(live.committed, profile=TMUX_PROFILE)
    assert replay.committed.lines == ("", "")
    assert replay.committed[0].runs == live.committed[0].runs
    assert replay.screen._rows[0].text_used == live.screen._rows[0].text_used == 0
    assert replay[0, 3].style.bg == AnsiColor.GREEN


def test_changes_since_watermarks_and_replica_equivalence() -> None:
    """``changes_since`` and ``apply_lines``/``apply_rows`` maintain exact replicas."""
    term = libvt.Terminal(rows=4, cols=6, scrollback=6, profile=TMUX_PROFILE)
    rep_lines_hist: list[str] = []
    rep_lines_view: list[str] = []
    rep_rows_hist: list[RowView] = []
    rep_rows_view: list[RowView] = []

    def _step(tok: SyncToken | None) -> ScreenDelta:
        delta = term.changes_since(tok)
        delta.apply_lines(rep_lines_hist, rep_lines_view)
        delta.apply_rows(rep_rows_hist, rep_rows_view)
        snap = delta.snapshot
        assert rep_lines_hist == [r.text for r in snap.history]
        assert rep_lines_view == list(snap.lines)
        assert [(r.text, r.wrapped) for r in rep_rows_view] == [
            (snap[i].text, snap[i].wrapped) for i in range(snap.rows)
        ]
        return delta

    d = _step(None)
    assert d.resync_reason == ResyncReason.INITIAL

    term.feed_str("abcde中\r\nLINE_2")
    d = _step(d.token)
    assert rep_rows_view[0].wrapped is True
    term.feed_str("\x1b[2;1H\x1b[P")
    d = _step(d.token)
    assert rep_rows_view[0].wrapped is False

    term.feed_str("\x1b[4;1H\r\nS1\r\nS2\r\nS3\r\nS4\r\nS5")
    d = _step(d.token)
    assert (d.resync_reason, d.viewport_scroll_up) == (ResyncReason.NONE, 5)

    term.feed_str("\x1b[1;3r\x1b[3;1H\nTOP_SC\x1b[r\x1b[3J\x1b[4;1H\r\nPOST_CLR")
    d = _step(d.token)
    assert d.history_cleared is True

    term.feed(b"\x1b]7501;state=working:id=build\x07")
    d = _step(d.token)
    assert d.metadata_changed is True
    term.feed(b"\x1b]7;file://remote-box.example/srv/app\x07")
    d = _step(d.token)
    assert (d.metadata_changed, d.snapshot.cwd_uri) == (
        True,
        "file://remote-box.example/srv/app",
    )

    c_tok = term.sync_token(view="committed")
    term.feed(b"\x1b[?2026h\x1b[1;1HTORN")
    assert term.changes_since(c_tok, view="committed").has_changes is False
    assert 0 in term.changes_since(c_tok, view="working").dirty_rows
    term.feed(b"\x1b[?2026l")
    d = _step(c_tok)

    stale_pre_alt = d.token
    term.feed(b"\x1b[?1049hALT\x1b[?1049l")
    d = _step(stale_pre_alt)
    assert d.resync_reason == ResyncReason.EPOCH_CHANGED

    stale_same_epoch = d.token
    f_tok = d.token
    for idx in range(10):
        term.feed(f"\r\nEV{idx}".encode("ascii"))
        f_tok = term.changes_since(f_tok).token
    assert term.changes_since(stale_same_epoch).resync_reason == (
        ResyncReason.HISTORY_EVICTED
    )

    # SyncToken is opaque per Terminal; mutating another Terminal never bumps it.
    other_term = libvt.Terminal(rows=2, cols=6)
    tok_before_other = term.sync_token()
    assert not dataclasses.is_dataclass(SyncToken)
    assert not hasattr(tok_before_other, "terminal_id")
    assert not hasattr(tok_before_other, "_terminal_id")
    assert not hasattr(tok_before_other, "modes")
    assert len(repr(tok_before_other)) < 80
    assert hash(tok_before_other) == hash(term.sync_token())
    assert copy.copy(tok_before_other) == tok_before_other
    assert copy.deepcopy(tok_before_other) == tok_before_other
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        roundtrip = pickle.loads(pickle.dumps(tok_before_other, protocol=proto))
        assert roundtrip == tok_before_other
        assert (
            other_term.changes_since(roundtrip).resync_reason
            == ResyncReason.TERMINAL_MISMATCH
        )
    with pytest.raises(TypeError):
        SyncToken()
    with pytest.raises(AttributeError):
        t.cast("t.Any", tok_before_other).extra = 1
    with pytest.raises(TypeError):
        term.changes_since(t.cast("t.Any", "bad"))
    other_term.feed_str("hello world")
    assert term.sync_token() == tok_before_other

    # Direct Screen / ModeState mutators preserve ?2026 holds and replica sync.
    direct_t = libvt.Terminal(rows=3, cols=6)
    direct_t.feed(b"HELLO")
    d0 = direct_t.changes_since(None)
    dh: list[RowView] = []
    dv: list[RowView] = []
    d0.apply_rows(dh, dv)
    direct_t.screen.reset()
    d1 = direct_t.changes_since(d0.token)
    d1.apply_rows(dh, dv)
    direct_t.feed(b"\x1b[2;1HWORLD")
    d2 = direct_t.changes_since(d1.token)
    d2.apply_rows(dh, dv)
    assert [r.text for r in dv] == list(d2.snapshot.lines)

    hold_t = libvt.Terminal(rows=2, cols=6)
    hold_t.feed(b"SAFE\x1b[?2026h")
    hold_t.screen.reset()
    assert hold_t.committed.text == "SAFE"

    # DCH / ICH / SD / IL under DECLRMM & non-reflow resize preserve row invariants.
    dch_lr = libvt.Terminal(rows=3, cols=6)
    dch_lr.feed(b"ABCDEFG\x1b[?69h\x1b[3;6s\x1b[1;1H")
    lr_tok = dch_lr.sync_token(view="working")
    dch_lr.feed(b"\x1b[P\x1b[@")
    lr_delta = dch_lr.changes_since(lr_tok, view="working")
    assert dch_lr.snapshot()[0].wrapped is True
    assert lr_delta.dirty_rows == ()

    sd_lr = libvt.Terminal(rows=4, cols=6)
    sd_lr.feed("ABCDE日12".encode() + b"\x1b[?69h\x1b[3;6s\x1b[1;1H\x1b[T\x1b[?69l")
    assert sd_lr[1].wrapped is False
    assert sd_lr[1, 5].width_role != WidthRole.SPACER_HEAD

    il_lr = libvt.Terminal(rows=3, cols=6)
    il_lr.feed("ABCDE日1234".encode() + b"\x1b[?69h\x1b[2;5s\x1b[2;2H\x1b[L")
    assert not (il_lr[0].wrapped and il_lr[0, 5].text == " ")

    ich_w = libvt.Terminal(rows=2, cols=6)
    ich_w.feed("ABC日".encode() + b"\x1b[?69h\x1b[2;4s\x1b[1;2H\x1b[@")
    ref_w = libvt.Terminal(rows=2, cols=6)
    ref_w.feed(b"A BC")
    assert ich_w.snapshot()[0].text == "A BC"
    assert ich_w.snapshot()[0] == ref_w.snapshot()[0]

    alt_rz = libvt.Terminal(rows=3, cols=4)
    alt_rz.feed(b"\x1b[?1049h" + "ABC日".encode())
    alt_rz.resize(rows=3, cols=6)
    alt_rz.feed(b"\x1b[1;5HXY")
    assert alt_rz[0, 3].width_role != WidthRole.SPACER_HEAD
    assert alt_rz[0].text == "ABC XY"

    # Seeded replica & _Row write-barrier fingerprint fuzzer.
    rng = random.Random(20261123)
    fuzz_tokens: tuple[bytes, ...] = (
        b"ABCD",
        "日本".encode(),
        b"a\xcc\x81",
        b"\r",
        b"\n",
        b"\x08",
        b"\x1b[1;1H",
        b"\x1b[2;3H",
        b"\x1b[A",
        b"\x1b[B",
        b"\x1b[C",
        b"\x1b[D",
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
        b"\x1b[1;3r",
        b"\x1b[2;4r",
        b"\x1b[r",
        b"\x1b[?69h\x1b[3;5s",
        b"\x1b[?69l",
        b"\x1b[31;44m",
        b"\x1b[0m",
        b"\x1b[?1049h",
        b"\x1b[?1049l",
        b"\x1b[?2026h",
        b"\x1b[?2026l",
    )
    for trial in range(50):
        ft = libvt.Terminal(rows=4, cols=6, scrollback=8)
        w_tok = ft.sync_token(view="working")
        c_tok2 = ft.sync_token(view="committed")
        w_hist: list[RowView] = []
        w_view: list[RowView] = [ft.snapshot()[i] for i in range(4)]
        c_hist: list[RowView] = []
        c_view: list[RowView] = [ft.committed[i] for i in range(4)]
        prev_fps = [r.debug_fingerprint() for r in ft.screen._rows]

        for step_i in range(24):
            if step_i == 12 and trial % 5 == 0:
                ft.resize(rows=rng.choice((3, 5)), cols=rng.choice((5, 8)))
            else:
                ft.feed(rng.choice(fuzz_tokens))

            cur_fps = [r.debug_fingerprint() for r in ft.screen._rows]
            dw = ft.changes_since(w_tok, view="working")
            if dw.resync_reason is ResyncReason.NONE and dw.viewport_scroll_up == 0:
                changed_idx = tuple(
                    i for i in range(ft.rows) if cur_fps[i] != prev_fps[i]
                )
                for ci in changed_idx:
                    assert ci in dw.dirty_rows
            dw.apply_rows(w_hist, w_view)
            ws = dw.snapshot
            assert w_hist == list(ws.history)
            assert w_view == [ws[i] for i in range(ws.rows)]
            w_tok = dw.token
            prev_fps = cur_fps

            dc = ft.changes_since(c_tok2, view="committed")
            dc.apply_rows(c_hist, c_view)
            cs = dc.snapshot
            assert c_hist == list(cs.history)
            assert c_view == [cs[i] for i in range(cs.rows)]
            c_tok2 = dc.token


def test_bce_strips_hyperlink_su_history_and_vt_formatter_roundtrip() -> None:
    """``BCE`` drops ``OSC 8``, ``SU`` scrolls to history, and ``VT`` round-trips."""
    bce_t = libvt.Terminal(rows=3, cols=8)
    bce_t.feed(
        b"\x1b]8;id=1;https://example.com\x07\x1b[42m"
        b"AB\x1b[K\r\n"
        b"CD\x1b[2X\r\n"
        b"EF\x1b[1;1H\x1b[1;2r\x1b[1L\x1b[r\x1b]8;;\x07"
    )
    assert bce_t[1, 0].hyperlink == Hyperlink(uri="https://example.com", id="1")
    for r_i, c_i in ((0, 0), (0, 5), (1, 2), (1, 3)):
        assert bce_t[r_i, c_i].style.bg == AnsiColor.GREEN
        assert bce_t[r_i, c_i].hyperlink is None

    su_t = libvt.Terminal(rows=3, cols=8, scrollback=10)
    su_t.feed(b"\x1b]133;A\x07rowA\r\nrowB\r\n\x1b]133;A\x07rowC\x1b[1;2r\x1b[1S")
    su_snap = su_t.snapshot()
    assert [r.text for r in su_snap.history] == ["rowA"]
    assert su_snap.lines == ("rowB", "", "rowC")
    assert [su_snap.at_abs(z.abs_row).text for z in su_snap.prompt_zones] == [
        "rowA",
        "rowC",
    ]
    # Huge Ps in SU clamps to region height rather than flooding scrollback.
    su_t.feed(b"\x1b[999S")
    assert len(su_t.history) == 3

    # Alt-screen SU and narrow-margin SU do not push to primary scrollback.
    su_t.feed(b"\x1b[r\x1b[?1049hALT1\r\nALT2\x1b[1S\x1b[?1049l")
    assert len(su_t.history) == 3

    # Formatter(OutputFormat.VT) round-trips IRM / DECOM / DECLRMM / ?7l / ?25l /
    # ?2027l / DECSCUSR and short wrapped=True rows from tmux -T.
    src_t = decode_tmux_capture(
        ["W ab", "- GH", "- "],
        rows=3,
        cols=6,
        flagged=True,
        trim_trailing=True,
        profile=DEFAULT_PROFILE,
    ).terminal
    assert src_t.screen._rows[0].used == 2
    src_t.feed(
        b"\x1b[2;3H\x1b[42m\x1b[2X\x1b[0m"
        b"\x1b[4h\x1b[?69h\x1b[2;5s\x1b[?6h\x1b[?7l\x1b[?25l\x1b[5 q\x1b[2;2H"
    )
    snap = src_t.snapshot()
    vt_out = snap.format(OutputFormat.VT)
    dst_t = libvt.Terminal(rows=3, cols=6)
    dst_t.feed_str(vt_out)
    dst_snap = dst_t.snapshot()
    assert dst_snap[0].wrapped is True
    assert dst_snap[0, 0].text == "a"
    assert dst_snap[0, 1].text == "b"
    assert dst_snap[1].text == "GH"
    assert dst_snap[1, 2].style.bg == AnsiColor.GREEN
    assert dst_snap.modes == snap.modes
    assert dst_snap.cursor == snap.cursor

    # ?2027l and ?25l across ?1049h round-trip through Formatter(OutputFormat.VT).
    flag_t = libvt.Terminal(rows=2, cols=8)
    flag_t.feed(b"\x1b[?25l\x1b[?1049h\x1b[?2027l" + "🇺🇸X".encode())
    flag_dst = libvt.Terminal(rows=2, cols=8)
    flag_dst.feed_str(flag_t.snapshot().format(OutputFormat.VT))
    assert flag_dst.cursor.visible is False
    assert (flag_dst[0, 1].text, flag_dst[0, 2].text) == ("🇸", "X")

    # Bottom-row wrapped=True from tmux capture preserves penultimate wrap & BCE.
    s_bot1 = decode_tmux_capture(
        ["W abcdef", "W "], rows=2, cols=6, flagged=True, trim_trailing=True
    ).snapshot
    d_bot1 = libvt.Terminal(rows=2, cols=6)
    d_bot1.feed_str(s_bot1.format(OutputFormat.VT))
    assert d_bot1[0].wrapped is True

    t_bot2 = decode_tmux_capture(
        ["- abcdef", "W ab"], rows=2, cols=6, flagged=True, trim_trailing=True
    ).terminal
    t_bot2.feed(b"\x1b[2;3H\x1b[42m\x1b[3X\x1b[0m")
    d_bot2 = libvt.Terminal(rows=2, cols=6)
    d_bot2.feed_str(t_bot2.snapshot().format(OutputFormat.VT))
    assert d_bot2[1, 2].style.bg == AnsiColor.GREEN


@pytest.mark.parametrize("mode", [47, 1047, 1049])
@pytest.mark.parametrize(
    ("cols", "primary", "incoming_cursor", "painted", "outgoing_cursor", "wrap"),
    [
        (6, "\x1b[2;3HA", (1, 3, False), ("", "   B", ""), (1, 4, False), False),
        (4, "\x1b[2;1Hab日", (1, 3, True), ("", "", "B"), (2, 1, False), True),
        (
            4,
            "\x1b[?7l\x1b[2;4HA",
            (1, 3, False),
            ("", "   B", ""),
            (1, 3, False),
            False,
        ),
        (1, "\x1b[2;1HA", (1, 0, True), ("", "", "B"), (2, 0, True), True),
    ],
)
def test_tmux_alternate_entry_preserves_active_cursor(
    mode: int,
    cols: int,
    primary: str,
    incoming_cursor: tuple[int, int, bool],
    painted: tuple[str, ...],
    outgoing_cursor: tuple[int, int, bool],
    wrap: bool,
) -> None:
    """Carry the native insertion point into an empty alternate screen."""
    term = libvt.Terminal(rows=3, cols=cols, profile=tmux_profile("3.4"))
    term.feed_str(primary)
    original = term.committed
    entry = f"\x1b[?{mode}h"
    term.feed_str(entry)
    entering = term.committed
    assert entering.active_is_alt and entering.lines == ("", "", "")
    assert (
        entering.cursor.row,
        entering.cursor.col,
        entering.cursor.pending_wrap,
    ) == incoming_cursor

    term.feed(b"\x1b[32mB\x1b[0m")
    term.feed_str(entry)
    rendered = term.committed
    assert rendered.lines == painted
    assert (
        rendered.cursor.row,
        rendered.cursor.col,
        rendered.cursor.pending_wrap,
    ) == outgoing_cursor
    assert rendered[1].wrapped is wrap
    row = outgoing_cursor[0]
    assert rendered[row, painted[row].index("B")].style.fg is AnsiColor.GREEN

    term.feed_str(f"\x1b[?{mode}l")
    assert not term.committed.active_is_alt
    assert tuple(term.committed.viewport()) == tuple(original.viewport())


@pytest.mark.parametrize("mode", [47, 1047, 1049])
def test_alternate_explicit_home_and_default_profile(mode: int) -> None:
    """An explicit CUP homes tmux, and the default profile enters at home."""
    for term in (
        libvt.Terminal(rows=3, cols=6, profile=tmux_profile()),
        libvt.Terminal(rows=3, cols=6),
    ):
        term.feed_str(f"\x1b[2;3HA\x1b[?{mode}h")
        if term.profile == tmux_profile():
            term.feed(b"\x1b[H")
        else:
            assert (term.cursor.row, term.cursor.col) == (0, 0)
        term.feed(b"B")
        assert term.committed.lines == ("B", "", "")


def test_profile_decstr_decsc_declrmm_and_top_margin_history() -> None:
    """``DEFAULT`` vs ``TMUX_PROFILE`` split ``DECSTR``, ``DECSC``, and ``?69``."""
    # 1. DECSTR on DEFAULT / XTERM resets only VT510 soft-reset state.
    for prof in (DEFAULT_PROFILE, XTERM_PROFILE):
        dt = libvt.Terminal(rows=4, cols=8, profile=prof)
        dt.feed(
            b"\x1b[?1000h\x1b[?1006h\x1b[?2004h\x1b[>1u"
            b"\x1b[4h\x1b[?7l\x1b[?25l\x1b[?69h\x1b[2;4r\x1b[2;6s\x1b[?6h"
            b"\x1b[31m\x1b]8;;https://example.com\x07\x1b[5 q\x1b)0\x0e"
            b"\x1b[2;2H\x1b7\x1b[!p"
        )
        assert dt.modes.is_set(Mode.MOUSE_VT200) is True
        assert dt.modes.is_set(Mode.MOUSE_SGR) is True
        assert dt.modes.is_set(Mode.BRACKETED_PASTE) is True
        assert int(dt.kitty_keyboard_flags) == (
            1 if prof.input.kitty_keyboard_enabled else 0
        )
        assert dt.modes.is_set(Mode.IRM) is False
        assert dt.modes.is_set(Mode.DECOM) is False
        assert dt.modes.is_set(Mode.DECAWM) is True
        assert dt.modes.is_set(Mode.DECTCEM) is True
        assert dt.modes.is_set(Mode.DECLRMM) is False
        assert dt.cursor.visible is True
        assert (dt.cursor.shape, dt.cursor.blinking) == (CursorShape.BLOCK, True)
        assert dt.screen.scroll_region == ScrollRegion(0, 3, 0, 7)
        dt.feed(b"l\x1b8")
        assert dt[dt.cursor.row, 0].style.fg is None
        assert (dt.cursor.row, dt.cursor.col) == (0, 0)

    # 2. _single_shift saved/restored by DECSC; DEFAULT shares primary slot with ?1049h
    #    while alt screen keeps its own DECSC slot; CSI 5;10 s with ?69 off is ignored.
    ss_t = libvt.Terminal(rows=4, cols=8, profile=DEFAULT_PROFILE)
    ss_t.feed(b"\x1b*0\x1bN\x1b7\x1b[2;2Hll\x1b8ll")
    assert (ss_t[1, 1].text, ss_t[1, 2].text) == ("┌", "l")
    assert (ss_t[0, 0].text, ss_t[0, 1].text) == ("┌", "l")

    def_sc = libvt.Terminal(rows=4, cols=8, profile=DEFAULT_PROFILE)
    def_sc.feed(b"\x1b[3;1H\x1b7\x1b[3;3H\x1b[5;10s\x1b8")
    assert (def_sc.cursor.row, def_sc.cursor.col) == (2, 0)
    def_sc.feed(b"\x1b[3;3H\x1b[?1049h\x1b[1;5H\x1b7\x1b[2;6H\x1b8\x1b[?1049l\x1b8")
    assert (def_sc.cursor.row, def_sc.cursor.col) == (2, 2)

    # 3. TMUX_PROFILE: separate DECSC vs ?1049h slots, ?69/?1048 off, CSI 5;10 s saves.
    tm_sc = libvt.Terminal(rows=4, cols=8, profile=TMUX_PROFILE)
    tm_sc.feed(
        b"\x1b[3;1H\x1b7\x1b[1;5H\x1b[?1048h\x1b[?1048$p\x1b[3;3H\x1b[?1049h\x1b[?1049l\x1b8"
    )
    assert tm_sc.drain_replies() == b"\x1b[?1048;0$y"
    assert (tm_sc.cursor.row, tm_sc.cursor.col) == (2, 0)
    tm_sc.feed(b"\x1b[?69h\x1b[?69$p\x1b[2;5H\x1b[5;10s\x1b[4;7H\x1b[u")
    assert tm_sc.modes.is_set(Mode.DECLRMM) is False
    assert tm_sc.drain_replies() == b"\x1b[?69;0$y"
    assert (tm_sc.cursor.row, tm_sc.cursor.col) == (1, 4)

    # Pending SS2 does not leak onto fresh alternate screen on ?1049h.
    ss_alt = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE)
    ss_alt.feed(b"\x1b*0\x1bN\x1b[?1049hl")
    assert ss_alt[0, 0].text == "l"

    # 4. TMUX_PROFILE top > 0 DECSTBM scrollback + ScreenDelta + PromptZone + gfx.
    tm_top = libvt.Terminal(rows=4, cols=8, scrollback=10, profile=TMUX_PROFILE)
    tok = tm_top.sync_token()
    rep_h: list[RowView] = []
    rep_v: list[RowView] = [tm_top.snapshot()[i] for i in range(4)]
    tm_top.feed(
        b"\x1b]133;A\x07HDR\r\n"
        b"\x1b]133;A\x07R1\r\n"
        b"R2\r\n"
        b"\x1b]133;A\x07FTR"
        b"\x1b[2;3r\x1b[3;1H\nNEW2"
    )
    delta = tm_top.changes_since(tok)
    delta.apply_rows(rep_h, rep_v)
    snap_top = delta.snapshot
    assert [r.text for r in snap_top.history] == ["R1"]
    assert snap_top.lines == ("HDR", "R2", "NEW2", "FTR")
    assert [r.text for r in rep_h] == ["R1"]
    assert [r.text for r in rep_v] == ["HDR", "R2", "NEW2", "FTR"]
    assert [snap_top.at_abs(z.abs_row).text for z in snap_top.prompt_zones] == [
        "HDR",
        "R1",
        "FTR",
    ]
    # DL inside top > 0 does not push to history.
    tm_top.feed(b"\x1b[2;1H\x1b[M")
    assert [r.text for r in tm_top.history] == ["R1"]
    assert tm_top.lines == ("HDR", "NEW2", "", "FTR")

    # Wrapped row evicted from top > 0 DECSTBM or ED 2 does not glue onto viewport[0],
    # and SIXEL inside top > 0 DECSTBM clips at top without covering HDR.
    tm_wrap = libvt.Terminal(rows=4, cols=8, scrollback=10, profile=TMUX_PROFILE)
    tm_wrap.feed(b"HEADER\r\n1234567890\r\nFOOTER\x1b[2;3r\x1b[3;1H\n")
    assert tm_wrap.history[-1].wrapped is False
    tm_wrap.resize(rows=4, cols=16, reflow=True)
    assert tm_wrap.lines[0] == "HEADER"

    tm_sx = libvt.Terminal(rows=4, cols=8, scrollback=10, profile=TMUX_PROFILE)
    tm_sx.feed(
        b'HEADER\r\nR1\r\nR2\r\nFOOTER\x1b[2;3r\x1b[3;1H\x1bP0;1;0q"1;1;16;48#0!16~\x1b\\'
    )
    sx_snap = tm_sx.snapshot()
    assert sx_snap.placements[0].occupies_abs(sx_snap.scrolled_total, 0) is False

    # DEFAULT_PROFILE keeps top > 0 DECSTBM scrolls out of history.
    def_top = libvt.Terminal(rows=4, cols=8, scrollback=10, profile=DEFAULT_PROFILE)
    def_top.feed(b"HDR\r\nR1\r\nR2\r\nFTR\x1b[2;3r\x1b[3;1H\nNEW2")
    assert list(def_top.history) == []
    assert def_top.lines == ("HDR", "R2", "NEW2", "FTR")


def test_osc_palette_dynamic_colors_decrqm_xtsmgraphics_and_notifications() -> None:
    """``OSC 4/104/10-12/112``, ``DECRQM``, ``XTSMGRAPHICS``, and ``OSC 9/99/777``."""
    term = libvt.Terminal(
        rows=4,
        cols=10,
        policy=Policy(strict=True),
        record_events=True,
    )
    # Default OSC 4 query + multi-pair set/query + selective/full OSC 104 reset.
    term.feed(b"\x1b]4;1;?\x07")
    assert term.drain_replies() == b"\x1b]4;1;rgb:cdcd/0000/0000\x07"

    term.feed(b"\x1b]4;1;#123456;2;rgb:aa/bb/cc;1;?;2;?\x1b\\")
    assert term.drain_replies() == (
        b"\x1b]4;1;rgb:1212/3434/5656\x1b\\\x1b]4;2;rgb:aaaa/bbbb/cccc\x1b\\"
    )
    term.feed(b"\x1b]104;1\x07\x1b]104;999\x07\x1b]4;1;?;2;?\x07")
    assert term.drain_replies() == (
        b"\x1b]4;1;rgb:cdcd/0000/0000\x07\x1b]4;2;rgb:aaaa/bbbb/cccc\x07"
    )

    # Semicolon-chained OSC 10;?;?;? + OSC 12 / OSC 112 + DECSTR palette reset.
    term.feed(b"\x1b]12;#abcdef\x07\x1b]10;?;?;?\x07")
    assert term.drain_replies() == (
        b"\x1b]10;rgb:e5e5/e5e5/e5e5\x07"
        b"\x1b]11;rgb:1e1e/1e1e/1e1e\x07"
        b"\x1b]12;rgb:abab/cdcd/efef\x07"
    )
    # DECSTR resets OSC 4 palette overrides while keeping OSC 10-12 dynamic colors.
    term.feed(b"\x1b[!p\x1b]4;2;?\x07\x1b]12;?\x07")
    assert term.drain_replies() == (
        b"\x1b]4;2;rgb:0000/cdcd/0000\x07\x1b]12;rgb:abab/cdcd/efef\x07"
    )
    term.feed(b"\x1b]112;extra\x07\x1b]12;?\x07\x1b]112\x07\x1b]12;?\x07")
    assert term.drain_replies() == (
        b"\x1b]12;rgb:abab/cdcd/efef\x07\x1b]12;rgb:e5e5/e5e5/e5e5\x07"
    )

    # DECRQM unknown modes return 0; stateful XTSMGRAPHICS replies ?Pi;0;...S.
    term.feed(
        b"\x1b[4$p\x1b[99$p\x1b[?2026$p\x1b[?9999$p"
        b"\x1b[>1$p\x1b[?1;2$p"
        b"\x1b[?1;1;0S\x1b[?2;3;800;600S\x1b[?2;1;0S\x1b[?3;1;0S\x1b[c"
    )
    assert term.drain_replies() == (
        b"\x1b[4;2$y"
        b"\x1b[99;0$y"
        b"\x1b[?2026;2$y"
        b"\x1b[?9999;0$y"
        b"\x1b[?1;0;256S"
        b"\x1b[?2;0;800;600S"
        b"\x1b[?2;0;800;600S"
        b"\x1b[?3;3S" + DEFAULT_PROFILE.identity.da1
    )

    # XTSMGRAPHICS set/max/reset clamping, Ps=1/2/3 codes, RIS/DECSTR, & Policy/Profile:
    xtsm_t = libvt.Terminal(
        rows=10,
        cols=20,
        limits=libvt.Limits(max_image_dimension=500),
    )
    xtsm_t.feed(
        b"\x1b[?1;3;2048S\x1b[?1;1S\x1b[?1;4;0S\x1b[?1;2;0S"
        b"\x1b[?2;3;900;700S\x1b[?2;4;0S\x1b[?2;2;0S"
        b"\x1b[?99;1;0S\x1b[?1;9;0S"
    )
    assert xtsm_t.drain_replies() == (
        b"\x1b[?1;0;1024S\x1b[?1;0;1024S\x1b[?1;0;1024S\x1b[?1;0;256S"
        b"\x1b[?2;0;500;500S\x1b[?2;0;500;500S\x1b[?2;0;160;160S"
        b"\x1b[?99;1S\x1b[?1;2S"
    )
    # DECSTR preserves XTSMGRAPHICS registers; RIS resets them:
    xtsm_t.feed(b"\x1b[?1;3;512S\x1b[?2;3;300;200S\x1b[!p\x1b[?1;1S\x1b[?2;1S")
    assert xtsm_t.drain_replies() == (
        b"\x1b[?1;0;512S\x1b[?2;0;300;200S\x1b[?1;0;512S\x1b[?2;0;300;200S"
    )
    xtsm_t.feed(b"\x1bc\x1b[?1;1S\x1b[?2;1S")
    assert xtsm_t.drain_replies() == b"\x1b[?1;0;256S\x1b[?2;0;160;160S"

    gh_xtsm = libvt.Terminal(rows=4, cols=10, profile=GHOSTTY_PROFILE)
    gh_xtsm.feed(b"\x1b[?1;1;0S\x1b[?2;1;0S")
    assert gh_xtsm.drain_replies() == b""
    tm_nosx = libvt.Terminal(rows=4, cols=10, profile=tmux_profile("3.8", sixel=False))
    tm_nosx.feed(b"\x1b[?1;1;0S")
    assert tm_nosx.drain_replies() == b""
    tm_sx = libvt.Terminal(rows=4, cols=10, profile=tmux_profile("3.8", sixel=True))
    tm_sx.feed(b"\x1b[?1;1;0S\x1b[?1;4;0S\x1b[?1;3;512S\x1b[?2;1;0S")
    assert (
        tm_sx.drain_replies() == b"\x1b[?1;0;1024S\x1b[?1;0;1024S\x1b[?1;3S\x1b[?2;3S"
    )
    no_gfx = libvt.Terminal(rows=4, cols=10, policy=Policy(track_graphics=False))
    no_gfx.feed(b"\x1b[?1;3;512S\x1b[?1;1;0S\x1b[?2;1;0S")
    assert no_gfx.drain_replies() == b"\x1b[?1;3S\x1b[?1;3S\x1b[?2;3S"

    # Policy(allow_color_queries=False) suppresses OSC 4 and OSC 10-12 replies.
    no_color = libvt.Terminal(rows=2, cols=8, policy=Policy(allow_color_queries=False))
    no_color.feed(b"\x1b]4;1;?\x07\x1b]10;?;?;?\x07")
    assert no_color.drain_replies() == b""

    # Partial OSC 4 / 10-12 stops at first malformed pair; OSC 104 / 110 / RIS resets.
    edge_t = libvt.Terminal(
        rows=2,
        cols=8,
        profile=libvt.Profile(queries=QueryBehavior(cursor_rgb=(1, 2, 3))),
        limits=libvt.Limits(max_reply_bytes=64),
    )
    edge_t.feed(
        b"\x1b]4;1;#112233;bad;#445566;2;#778899\x07"
        b"\x1b]4;2;#223344;3;notacolor;4;#778899\x07"
        b"\x1b]4;+1;#999999;256;#999999\x07"
        b"\x1b]4;1;?;2;?;3;?;4;?\x07"
    )
    capped_rep = edge_t.drain_replies()
    assert len(capped_rep) <= 64
    assert capped_rep.startswith(
        b"\x1b]4;1;rgb:1111/2222/3333\x07\x1b]4;2;rgb:2222/3333/4444\x07"
    )
    edge_t.feed(b"\x1b]4;3;?;4;?\x07")
    assert edge_t.drain_replies() == (
        b"\x1b]4;3;rgb:cdcd/cdcd/0000\x07\x1b]4;4;rgb:0000/0000/eeee\x07"
    )
    edge_t.feed(b"\x1b]104;;\x07\x1b]4;1;?\x07")
    assert edge_t.drain_replies() == b"\x1b]4;1;rgb:cdcd/0000/0000\x07"

    # 2000-pair OSC 4 query flood respects max_reply_bytes without dropping sets.
    flood = b"\x1b]4;" + b"1;?;" * 2_000 + b"5;#abcdef\x07"
    edge_t.feed(flood)
    assert len(edge_t.drain_replies()) <= 64
    edge_t.feed(b"\x1b]4;5;?\x07")
    assert edge_t.drain_replies() == b"\x1b]4;5;rgb:abab/cdcd/efef\x07"
    edge_t.feed(b"\x1b]104\x07\x1b]4;5;?\x07")
    assert edge_t.drain_replies() == b"\x1b]4;5;rgb:cdcd/0000/cdcd\x07"

    # Chained OSC 10 set/query stops past 12 or on bad spec; OSC 110/111 & RIS reset.
    edge_t2 = libvt.Terminal(
        rows=2,
        cols=8,
        profile=libvt.Profile(queries=QueryBehavior(cursor_rgb=(1, 2, 3))),
    )
    edge_t2.feed(b"\x1b]10;#112233;bad;#778899\x07\x1b]10;?;?;?;?\x07")
    assert edge_t2.drain_replies() == (
        b"\x1b]10;rgb:1111/2222/3333\x07"
        b"\x1b]11;rgb:1e1e/1e1e/1e1e\x07"
        b"\x1b]12;rgb:0101/0202/0303\x07"
    )
    edge_t2.feed(b"\x1b]110;extra\x07\x1b]10;?\x07\x1b]110\x07\x1b]10;?\x07")
    assert edge_t2.drain_replies() == (
        b"\x1b]10;rgb:1111/2222/3333\x07\x1b]10;rgb:e5e5/e5e5/e5e5\x07"
    )
    edge_t2.feed(b"\x1b]10;#112233;#445566;#778899\x07\x1bc\x1b]12;?\x07")
    assert edge_t2.drain_replies() == b"\x1b]12;rgb:0101/0202/0303\x07"

    # DEC_PRIVATE_MASK (32768) boundary: Ps >= 32768 never aliases DEC modes,
    # and Formatter(OutputFormat.VT) round-trips ?1007l.
    edge_t2.feed(b"\x1b[32769$p\x1b[33775$p\x1b[?32769$p\x1b[33817h\x1b[?1007l")
    assert edge_t2.screens.active_is_alt is False
    assert edge_t2.drain_replies() == b"\x1b[32769;0$y\x1b[33775;0$y\x1b[?32769;0$y"
    vt_1007 = edge_t2.snapshot().format(OutputFormat.VT)
    restored_1007 = libvt.Terminal(rows=2, cols=8)
    restored_1007.feed(vt_1007.encode())
    assert restored_1007.modes.is_set(Mode.ALTERNATE_SCROLL) is False
    edge_t2.feed(b"\x1b]7;file://localhost/%ff\x07")
    assert edge_t2.cwd != ""

    # ?2048 resize reports pixel height and width from Profile cell dimensions.
    term.feed(b"\x1b[?2048h")
    term.resize(rows=10, cols=40)
    assert term.drain_replies() == b"\x1b[48;10;40;160;320t"

    # OSC 9 (text), OSC 99, and OSC 777 emit Notification under Policy(strict=True).
    from libvt.events import Notification, NotificationSource

    term.drain_events()
    term.feed(
        b"\x1b]9;Desktop alert\x07"
        b"\x1b]99;i=1:d=0;Hello\x1b\\"
        b"\x1b]777;notify;Build;Done\x07"
    )
    assert term.drain_events() == (
        Notification(source=NotificationSource.OSC_9, body="Desktop alert"),
        Notification(
            source=NotificationSource.OSC_777,
            title="Build",
            body="Done",
        ),
    )


def test_profile_capability_groups_hashable_queries_and_ris_alt_screen() -> None:
    """Capability-grouped ``Profile`` presets hash cleanly and gate queries/``RIS``."""
    presets = {
        DEFAULT_PROFILE,
        GHOSTTY_PROFILE,
        KITTY_PROFILE,
        XTERM_PROFILE,
        LINUX_CONSOLE_PROFILE,
        TMUX_PROFILE,
    }
    assert len(presets) == 6
    assert GHOSTTY_PROFILE.identity.name == "ghostty"
    assert KITTY_PROFILE.identity.name == "kitty"

    # tmux pane query gates: XTGETTCAP and CSI ? u silent; DECRQSS answers.
    tm = libvt.Terminal(rows=3, cols=12, profile=TMUX_PROFILE)
    tm.feed(b"\x1bP+q544e\x1b\\\x1b[?u\x1b[>1u")
    assert tm.drain_replies() == b""
    assert int(tm.kitty_keyboard_flags) == 0
    tm.feed(b"\x1bP$q q\x1b\\")
    assert tm.drain_replies() == b"\x1bP1$r1 q\x1b\\"

    # RIS inside ?1049h: KEEP_ACTIVE_SCREEN keeps alternate screen & primary history.
    tm.feed(b"prim1\r\nprim2\r\nprim3\r\nprim4\x1b[?1049halt_dirty\x1bc")
    assert tm.screens.active_is_alt is True
    assert tm.text == ""
    assert [r.text for r in tm.history] == ["prim1"]
    tm.feed(b"\x1b[?1049l")
    assert tm.screens.active_is_alt is False
    assert tm.lines == ("prim2", "prim3", "prim4")

    # EXIT_TO_PRIMARY (default): RIS exits ?1049h and resets primary viewport.
    std = libvt.Terminal(rows=3, cols=12, profile=DEFAULT_PROFILE)
    std.feed(b"prim1\r\nprim2\r\nprim3\r\nprim4\x1b[?1049halt_dirty\x1bc")
    assert std.screens.active_is_alt is False
    assert std.lines == ("", "", "")

    # Gate modifyOtherKeys (?4m) and DECRQSS ($q) when disabled on Profile.
    locked = libvt.Terminal(
        rows=2,
        cols=8,
        profile=Profile(
            identity=Identity(da1=b"", xtversion=""),
            queries=QueryBehavior(decrqss_enabled=False),
            screen=ScreenBehavior(ris_alt_screen=RisAltScreenBehavior.EXIT_TO_PRIMARY),
            input=InputBehavior(modify_other_keys_enabled=False),
        ),
    )
    locked.feed(b"\x1b[c\x1b[>q\x1bP$qm\x1b\\\x1b[>4;2m\x1b[?4m")
    assert locked.drain_replies() == b""
    assert locked.modify_other_keys == 0

    # Non-wrapping REP measures full grapheme cluster width (VS16 & Prepend+EA=A).
    rep_t = libvt.Terminal(rows=2, cols=5, profile=TMUX_PROFILE)
    rep_t.feed_str("❤\ufe0f\x1b[5b")
    assert rep_t.lines == ("❤️❤️", "")
    rep_cjk = libvt.Terminal(
        rows=2,
        cols=5,
        profile=Profile(
            screen=ScreenBehavior(rep_wraps=False),
            unicode=UnicodeBehavior(ambiguous_width=2),
        ),
    )
    rep_cjk.feed_str("\u0600±\x1b[5b")
    assert rep_cjk.lines == ("\u0600±\u0600±", "")

    # Host preset fidelity and DA2 Ps == 0 guard.
    gh = libvt.Terminal(rows=2, cols=10, profile=GHOSTTY_PROFILE)
    gh.feed(b"\x1b[>q\x1b[>1c")
    assert gh.drain_replies() == b"\x1bP>|ghostty 1.4.0\x1b\\"

    kt = libvt.Terminal(rows=2, cols=10, profile=KITTY_PROFILE)
    kt.feed(b"\x1b[>4;2m\x1b[?4m")
    assert kt.modify_other_keys == 0
    assert kt.drain_replies() == b""

    xt = libvt.Terminal(rows=2, cols=10, profile=XTERM_PROFILE)
    xt.feed(b"\x1b[>1u\x1b[?u")
    assert int(xt.kitty_keyboard_flags) == 0
    assert xt.drain_replies() == b""

    lx = libvt.Terminal(rows=2, cols=10, profile=LINUX_CONSOLE_PROFILE)
    lx.feed(b"\x1b[?7l\x1b[!p\x1b[>c\x1b[>q")
    assert lx.modes.is_set(Mode.DECAWM) is False
    assert lx.drain_replies() == b""


def test_committed_appearance_sync_hold_set_theme_2031_and_decsnm() -> None:
    """``Snapshot.appearance`` holds across ``?2026`` and wires ``set_theme``/``?5``."""
    # Verify each appearance mutation freezes _held_snapshot even when it is the
    # sole mutation inside a ?2026h hold!
    iso_bg = libvt.Terminal(rows=2, cols=8)
    iso_bg.feed(b"hi\x1b[?2026h\x1b]11;#abcdef\x07")
    assert iso_bg.committed.appearance.bg_rgb == (0x1E, 0x1E, 0x1E)
    assert iso_bg.snapshot().appearance.bg_rgb == (0xAB, 0xCD, 0xEF)

    iso_theme = libvt.Terminal(rows=2, cols=8)
    iso_theme.feed(b"hi\x1b[?2026h")
    iso_theme.set_theme(scheme=ColorScheme.LIGHT)
    assert iso_theme.committed.appearance.scheme == ColorScheme.DARK
    assert iso_theme.snapshot().appearance.scheme == ColorScheme.LIGHT

    term = libvt.Terminal(rows=2, cols=10)
    tok0 = term.sync_token()

    # ?2026 hold freezes Snapshot.appearance across OSC 4, OSC 10-12, and ?5h!
    term.feed(b"hi\x1b[?2026h\x1b]4;1;#112233\x07\x1b]11;#abcdef\x07\x1b[?5h")
    held = term.committed.appearance
    live = term.snapshot().appearance
    assert held.bg_rgb == (0x1E, 0x1E, 0x1E)
    assert held.palette_overrides == ()
    assert held.reverse_video is False
    assert live.bg_rgb == (0xAB, 0xCD, 0xEF)
    assert live.palette_overrides == ((1, (0x11, 0x22, 0x33)),)
    assert live.reverse_video is True
    assert term.changes_since(term.sync_token()).has_changes is False

    term.feed(b"\x1b[?2026l")
    delta = term.changes_since(tok0)
    assert delta.appearance_changed is True
    assert delta.has_changes is True
    assert term.committed.appearance == live
    assert term.committed.to_dict()["appearance"]["reverse_video"] is True

    # Host set_theme() vs guest overrides + ?2031 CSI ? 997 ; Ps n notifications.
    term.feed(b"\x1b[?2031h")
    term.set_theme(
        scheme=ColorScheme.LIGHT,
        bg_rgb=(250, 250, 250),
        palette={1: (200, 10, 20), 2: (10, 180, 30)},
    )
    assert term.drain_replies() == b"\x1b[?997;2n"
    # Palette-only set_theme() still emits ?997;2n when ?2031 is active; no-op does not.
    term.set_theme(palette={1: (210, 10, 20), 2: (10, 180, 30)})
    assert term.drain_replies() == b"\x1b[?997;2n"
    term.set_theme(palette={1: (210, 10, 20), 2: (10, 180, 30)})
    assert term.drain_replies() == b""
    # Base xterm256 entries (e.g. index 0 == (0, 0, 0)) canonicalize away as no-ops,
    # and bool scheme is rejected with TypeError.
    tok_canon = term.sync_token()
    term.set_theme(palette={0: (0, 0, 0), 1: (210, 10, 20), 2: (10, 180, 30)})
    assert term.drain_replies() == b""
    assert term.changes_since(tok_canon).appearance_changed is False
    with pytest.raises(TypeError, match="ColorScheme"):
        term.set_theme(scheme=t.cast("t.Any", True))

    # Guest OSC 11 + OSC 4;1 still take precedence until OSC 111 / OSC 104 / RIS!
    assert term.appearance.bg_rgb == (0xAB, 0xCD, 0xEF)
    term.feed(b"\x1b]111\x07\x1b]104;1\x07\x1b]11;?\x07\x1b]4;1;?\x07\x1b[?996n")
    assert term.appearance.bg_rgb == (250, 250, 250)
    assert dict(term.appearance.palette_overrides)[1] == (210, 10, 20)
    replies = term.drain_replies()
    assert b"\x1b]11;rgb:fafa/fafa/fafa\x07" in replies
    assert b"\x1b]4;1;rgb:d2d2/0a0a/1414\x07" in replies
    assert b"\x1b[?997;2n" in replies

    # Formatter HTML and VT round-trip palette overrides, default RGB, and ?5 DECSCNM.
    term.feed(b"\x1b[31mR\x1b[0m\x1b[7mV\x1b[0m")
    snap_app = term.snapshot()
    html_app = snap_app.format(OutputFormat.HTML)
    assert (
        '<pre class="libvt-screen" '
        'style="color:rgb(250,250,250);background-color:rgb(229,229,229)">' in html_app
    )
    assert "\nhi<span " in html_app
    assert '<span style="color:rgb(210,10,20)">R</span>' in html_app
    assert (
        '<span style="color:rgb(229,229,229);'
        'background-color:rgb(250,250,250)">V</span>' in html_app
    )

    prof_html_t = libvt.Terminal(
        rows=1,
        cols=4,
        profile=Profile(
            queries=QueryBehavior(fg_rgb=(12, 34, 56), bg_rgb=(200, 210, 220)),
        ),
    )
    prof_html_t.feed(b"ok")
    assert (
        'style="color:rgb(12,34,56);background-color:rgb(200,210,220)"'
        in prof_html_t.snapshot().format(OutputFormat.HTML)
    )

    vt_app = snap_app.format(OutputFormat.VT)
    rt_app = libvt.Terminal(rows=2, cols=10)
    rt_app.feed_str(vt_app)
    assert rt_app.modes.is_set(Mode.DECSCNM) is True
    assert rt_app.appearance.bg_rgb == (250, 250, 250)
    assert dict(rt_app.appearance.palette_overrides)[1] == (210, 10, 20)

    # DECSTR preserves ?5 DECSCNM and host theme; only guest palette resets.
    term.feed(b"\x1b]4;3;#123456\x07")
    tok_pre_decstr = term.sync_token()
    term.feed(b"\x1b[!p")
    assert term.modes.is_set(Mode.DECSCNM) is True
    assert term.appearance.scheme == ColorScheme.LIGHT
    assert 3 not in dict(term.appearance.palette_overrides)
    assert term.changes_since(tok_pre_decstr).appearance_changed is True

    tok_noop_decstr = term.sync_token()
    term.feed(b"\x1b[!p")
    assert term.changes_since(tok_noop_decstr).appearance_changed is False

    # RIS resets ?5 DECSCNM while preserving host theme.
    term.feed(b"\x1bc")
    assert term.modes.is_set(Mode.DECSCNM) is False
    assert term.appearance.scheme == ColorScheme.LIGHT


@pytest.mark.parametrize("sgr", [b"48;2;22;179;205", b"38;2;22;179;205;7"])
def test_concealed_html_keeps_the_cell_background(sgr: bytes) -> None:
    """The painted cell contains the hidden, decorated linked glyph."""
    from xml.etree import ElementTree

    term = libvt.Terminal(rows=1, cols=4)
    before = term.committed
    term.feed(b"\x1b[" + sgr + b"mA\x1b[2;4;8m\x1b]8;;https://example.org/\x1b\\B")
    term.feed(b"\x1b]8;;\x1b\\\x1b[22;24;28mC")
    snap = term.committed
    assert (snap.lines, snap.cursor.col, snap[0].wrapped, before.lines) == (
        ("ABC",),
        3,
        False,
        ("",),
    )
    assert [cell.style.hidden for cell in snap[0]][:3] == [False, True, False]
    pre = ElementTree.fromstring(snap.format(OutputFormat.HTML))
    cell = next(node for node in pre if "".join(node.itertext()) == "B")
    assert cell.get("style") == "background-color:rgb(22,179,205)"
    hidden = next(
        node for node in cell.iter("span") if node.get("style") == "visibility:hidden"
    )
    assert "".join(hidden.itertext()) == "B"
    assert any(a.get("href") == "https://example.org/" for a in hidden.iter("a"))


def test_terminal_and_recorder_handle_strided_and_empty_multidim_views() -> None:
    """``Terminal`` and ``FlightRecorder`` accept strided and empty multi-D views."""
    empty_2d = memoryview(b"abcd").cast("B", shape=(2, 2))[:0]
    empty_2d_u16 = memoryview(b"12345678").cast("H", shape=(2, 2))[:0]

    recorder = FlightRecorder()
    term = libvt.Terminal(rows=1, cols=10, recorder=recorder)
    for empty_view in (empty_2d, empty_2d_u16):
        term.feed(empty_view)
        step = term.feed_until(empty_view)
        recorder.record(empty_view)
        assert (step.offset, step.stopped_on) == (0, StopOn.EOF)
        assert libvt.render(empty_view, rows=1, cols=8) == ""
        assert libvt.strip(empty_view) == ""
    assert (
        term.committed_generation,
        term.lines,
        recorder.total_bytes,
        recorder.tail(),
    ) == (
        0,
        ("",),
        0,
        b"",
    )

    payload = b"\x1b[?2026h\x1b[32mOK\x1b[?2026l!"
    backing = bytearray(len(payload) * 2)
    backing[::2] = payload[::-1]
    rev_strided = memoryview(backing)[::2][::-1]
    step = term.feed_until(rev_strided, stop=StopOn.SYNC_END)
    assert step.stopped_on == StopOn.SYNC_END
    assert step.offset == len(payload) - 1
    assert term.committed.lines == ("OK",)
    assert term.committed[0, 0].style.fg == AnsiColor.GREEN
    term.feed(rev_strided[step.offset :])
    assert (term.lines, recorder.tail()) == (("OK!",), payload)

    # Releasing a caller's 2-D input view during a callback still finishes parsing.
    view_2d = memoryview(b"\x07DONE").cast("B", shape=(5, 1))
    seen: list[type[Event]] = []

    def _release_on_bell(event: Event) -> None:
        seen.append(type(event))
        view_2d.release()

    cb_term = libvt.Terminal(rows=1, cols=8, on_event=_release_on_bell)
    cb_term.feed(view_2d)
    assert seen == [Bell]
    assert cb_term.lines == ("DONE",)

    rev_strided.release()
    empty_2d.release()
    empty_2d_u16.release()


@pytest.mark.parametrize(
    "control",
    [
        b"\x1b[2;2H",
        b"\x1b[31m\x1b[2;2H",
        b"\r\x1b[2;2H",
        b"\x1b]2;title\x07\x1b[2;2H",
        b"\x1bPq\x1b\\\x1b[2;2H",
    ],
)
@pytest.mark.parametrize(
    ("text", "repeated"), [("abc", "cc"), ("界", "界界"), ("e\u0301", "ee")]
)
def test_rep_keeps_the_last_ghostty_graphic(
    control: bytes, text: str, repeated: str
) -> None:
    """Ghostty repeats its last spacing character at the new cursor."""
    for profile in (GHOSTTY_PROFILE, XTERM_PROFILE):
        for split in (False, True):
            terminal = libvt.Terminal(rows=3, cols=8, profile=profile)
            before = terminal.committed
            data = text.encode() + control + b"\x1b[2b"
            for part in [bytes((b,)) for b in data] if split else [data]:
                terminal.feed(part)
            snap = terminal.committed
            ghostty = profile == GHOSTTY_PROFILE
            assert snap.lines == (text, " " + repeated if ghostty else "", "")
            width = (4 if text == "界" else 2) if ghostty else 0
            assert (snap.cursor.row, snap.cursor.col, snap[1].wrapped) == (
                1,
                1 + width,
                False,
            )
            if ghostty and b"31m" in control:
                assert [snap[1, col].style.fg for col in range(1, 1 + width)] == [
                    1
                ] * width
            assert before.lines == ("", "", "")


def test_rep_ghostty_soft_and_hard_reset() -> None:
    """A hard reset clears retained REP history. A soft reset keeps it."""
    for reset, expected in ((b"\x1b[!p", "abbb"), (b"\x1bc", "")):
        terminal = libvt.Terminal(rows=2, cols=8, profile=GHOSTTY_PROFILE)
        terminal.feed(b"ab" + reset + b"\x1b[2b")
        assert terminal.lines[0] == expected


@pytest.mark.parametrize("tab", [b"\t", b"\x1b[I", b"\x1b[2I"])
@pytest.mark.parametrize(("cols", "text"), [(1, "A"), (5, "123界")])
def test_forward_tab_preserves_pending_wrap(tab: bytes, cols: int, text: str) -> None:
    """A tab at the last column leaves the next printable on the next row."""
    for profile in (GHOSTTY_PROFILE, XTERM_PROFILE, TMUX_PROFILE):
        for split in (False, True):
            terminal = libvt.Terminal(rows=2, cols=cols, profile=profile)
            wire = b"\x1b[32m" + text.encode()
            for part in [bytes((b,)) for b in wire] if split else [wire]:
                terminal.feed(part)
            before = terminal.committed
            for part in [bytes((b,)) for b in tab] if split else [tab]:
                terminal.feed(part)
            assert (terminal.cursor.col, terminal.cursor.pending_wrap) == (
                cols - 1,
                True,
            )
            terminal.feed(b"\x1b[31mX")
            after = terminal.committed
            assert after.lines == (text, "X")
            assert (after.cursor.row, after.cursor.col) == (1, min(1, cols - 1))
            assert (after[0].wrapped, after[1].wrapped) == (True, False)
            assert [cell.style.fg for cell in after[0]] == [2] * cols
            assert (after[1, 0].style.fg, before.lines) == (1, (text, ""))


@pytest.mark.parametrize("tab", [b"\t", b"\x1b[I"])
def test_forward_tab_moves_before_the_margin(tab: bytes) -> None:
    """Moving to the tab stop does not arm a pending wrap."""
    terminal = libvt.Terminal(rows=2, cols=12, profile=GHOSTTY_PROFILE)
    terminal.feed(b"abc" + tab)
    assert (terminal.cursor.row, terminal.cursor.col, terminal.cursor.pending_wrap) == (
        0,
        8,
        False,
    )
    terminal.feed(b"X")
    assert terminal.lines == ("abc     X", "")


@pytest.mark.parametrize(
    ("profile", "keeps"),
    [(GHOSTTY_PROFILE, True), (XTERM_PROFILE, True), (TMUX_PROFILE, False)],
)
def test_backward_tab_uses_the_host_wrap_latch(profile: Profile, keeps: bool) -> None:
    """The host chooses whether a backward tab cancels deferred wrapping."""
    terminal = libvt.Terminal(rows=2, cols=12, profile=profile)
    terminal.feed(b"123456789abz\x1b[Z")
    assert (terminal.cursor.col, terminal.cursor.pending_wrap) == (8, keeps)
    terminal.feed(b"X")
    assert terminal.lines == (("123456789abz", "X") if keeps else ("12345678Xabz", ""))


def test_unwrapped_text_and_formatter_unwrap() -> None:
    """``unwrapped_text`` and ``Formatter(unwrap=True)`` join soft-wrapped chains."""
    # 1. ASCII mid-word wrap + styled/hyperlink HTML coalescing across wrap boundary.
    term = libvt.Terminal(rows=3, cols=8)
    term.feed(b"hello world")
    snap = term.committed
    assert term.text == "hello wo\nrld"
    assert term.unwrapped_text == "hello world"
    assert term.screen.unwrapped_text == "hello world"
    assert snap.unwrapped_text == "hello world"
    assert snap.format(OutputFormat.PLAIN) == "hello wo\nrld"
    assert snap.format(OutputFormat.PLAIN, unwrap=True) == "hello world"
    assert Formatter(OutputFormat.PLAIN, unwrap=True).format_snapshot(snap) == (
        "hello world"
    )
    assert snap.format(OutputFormat.HTML) == (
        '<pre class="libvt-screen">\nhello wo\nrld\n\n</pre>'
    )
    assert snap.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\nhello world\n\n</pre>'
    )

    styled = libvt.Terminal(rows=2, cols=8)
    styled.feed(
        b"\x1b[1;31m\x1b]8;;https://example.com\x07hello world\x1b]8;;\x07\x1b[0m",
    )
    assert styled.committed.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\n'
        '<a href="https://example.com">'
        '<span style="font-weight:bold;color:rgb(205,0,0)">hello world</span>'
        "</a>\n"
        "</pre>"
    )

    # 2. Wide CJK wrap with SPACER_HEAD (no phantom space on viewport or FrozenRow).
    cjk = libvt.Terminal(rows=2, cols=5, scrollback=10)
    cjk.feed("abcd中".encode())
    cjk_snap = cjk.committed
    assert cjk_snap[0, 4].width_role == WidthRole.SPACER_HEAD
    assert cjk.unwrapped_text == "abcd中"
    assert cjk.screen.unwrapped_text == "abcd中"
    assert cjk_snap.unwrapped_text == "abcd中"
    assert cjk_snap.format(OutputFormat.PLAIN, unwrap=True) == "abcd中"
    assert cjk_snap.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\nabcd中\n</pre>'
    )
    cjk.feed(b"\r\nrow2\r\nrow3")
    assert format_rows_text(cjk.screen._history.freeze(), unwrap=True) == "abcd中"

    # 3. CUP / cursor-jump gap before wrap.
    cup = libvt.Terminal(rows=2, cols=6)
    cup.feed(b"ab\x1b[6Gxy")
    cup_snap = cup.committed
    assert cup.unwrapped_text == "ab   xy"
    assert cup.screen.unwrapped_text == "ab   xy"
    assert cup_snap.unwrapped_text == "ab   xy"
    assert cup_snap.format(OutputFormat.PLAIN, unwrap=True) == "ab   xy"
    assert cup_snap.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\nab   xy\n</pre>'
    )

    # 4. Trimmed wrapped=True row from tmux capture-pane + written trailing spaces.
    cap_gap = decode_tmux_capture(
        ["W ab", "- GH"],
        rows=2,
        cols=6,
        flagged=True,
        trim_trailing=True,
    )
    assert cap_gap.snapshot.text == "ab\nGH"
    assert cap_gap.snapshot.unwrapped_text == "ab    GH"
    assert cap_gap.terminal.unwrapped_text == "ab    GH"
    assert cap_gap.terminal.screen.unwrapped_text == "ab    GH"
    assert cap_gap.snapshot.format(OutputFormat.PLAIN, unwrap=True) == "ab    GH"
    assert cap_gap.snapshot.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\nab    GH\n</pre>'
    )

    cap_trail = decode_tmux_capture(
        ["W ab", "- "],
        rows=2,
        cols=6,
        flagged=True,
        trim_trailing=True,
    )
    assert cap_trail.snapshot.unwrapped_text == "ab"
    assert cap_trail.snapshot.format(OutputFormat.PLAIN, unwrap=True) == "ab"
    assert cap_trail.snapshot.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\nab\n</pre>'
    )

    prompt_t = libvt.Terminal(rows=2, cols=8)
    prompt_t.feed(b"12345678prompt$ ")
    assert prompt_t.committed.unwrapped_text == "12345678prompt$ "
    assert prompt_t.committed.format(OutputFormat.PLAIN, unwrap=True) == (
        "12345678prompt$ "
    )

    # 5. Hard linebreak isolation.
    hard = libvt.Terminal(rows=3, cols=10)
    hard.feed(b"alpha\r\nbeta")
    hard_snap = hard.committed
    assert hard_snap.unwrapped_text == "alpha\nbeta"
    assert "alphabeta" not in hard_snap.unwrapped_text
    assert hard_snap.format(OutputFormat.PLAIN, unwrap=True) == "alpha\nbeta"
    assert hard_snap.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\nalpha\nbeta\n\n</pre>'
    )


def test_formatter_html_unwrap_bce_continuation_gap() -> None:
    """``Formatter(HTML, unwrap=True)`` keeps unwritten gap before BCE-only row."""
    cap_bce = decode_tmux_capture(
        ["W ab", "- \x1b[41m   \x1b[0m   "],
        rows=2,
        cols=6,
        flagged=True,
        trim_trailing=False,
    )
    snap = cap_bce.snapshot
    assert (snap._rows[0].wrapped, snap._rows[0].text_used, snap._rows[0].used) == (
        True,
        2,
        2,
    )
    assert (snap._rows[1].text_used, snap._rows[1].used) == (0, 3)
    assert snap.unwrapped_text == "ab"
    assert snap.format(OutputFormat.HTML, unwrap=True) == (
        '<pre class="libvt-screen">\n'
        'ab    <span style="background-color:rgb(205,0,0)">   </span>\n'
        "</pre>"
    )


def test_frozen_snapshot_retains_unwrapped_text_after_resize() -> None:
    """Unwrapping a frozen frame uses the wraps captured before reflow."""
    term = libvt.Terminal(rows=3, cols=1)
    term.feed(b"abc")
    frozen = term.committed
    assert frozen.text == "a\nb\nc"
    assert frozen.unwrapped_text == "abc"
    assert [row.wrapped for row in frozen] == [True, True, False]
    assert (frozen.cursor.row, frozen.cursor.col) == (2, 0)

    term.resize(rows=3, cols=5)
    term.feed(b"!")
    assert term.committed.unwrapped_text == "abc!"
    assert frozen.text == "a\nb\nc"
    assert frozen.unwrapped_text == "abc"


def test_region_view_unwrapped_text_and_render_unwrap() -> None:
    """``RegionView.unwrapped_text`` and ``libvt.render(unwrap=True)`` unwrap rows."""
    term = libvt.Terminal(rows=2, cols=8, scrollback=10)
    term.feed(b"hello world\r\nalpha\r\nbeta")
    snap = term.committed

    assert snap[0:2].unwrapped_text == "alpha\nbeta"
    scrolled = snap.viewport(offset=2)
    assert scrolled.unwrapped_text == "hello world"
    assert scrolled[0:2].unwrapped_text == "hello world"
    assert snap[0:0].unwrapped_text == ""

    sub_t = libvt.Terminal(rows=3, cols=8)
    sub_t.feed(b"hello world\r\nok")
    sub_snap = sub_t.committed
    assert sub_snap[0:2].unwrapped_text == "hello world"
    assert sub_snap[0:2, 0:4].unwrapped_text == "hell\nrld"
    assert sub_snap[0:2, 2:6].unwrapped_text == sub_snap[0:2, 2:6].text == "llo\nd"
    assert sub_t.screen[0:2, 2:6].unwrapped_text == "llo\nd"

    assert libvt.render(b"hello world\r\nok", rows=3, cols=8) == "hello wo\nrld\nok"
    assert (
        libvt.render(b"hello world\r\nok", rows=3, cols=8, unwrap=True)
        == "hello world\nok"
    )
    assert libvt.render("abcd中", rows=2, cols=5, unwrap=True) == "abcd中"


def test_viewport_unwrap_uses_current_width_after_no_reflow_resize() -> None:
    """Older history widths preserve live wraps in a full-width viewport."""
    term = libvt.Terminal(rows=3, cols=8, scrollback=10)
    term.feed(b"old\r\n\r\n\r\n")
    old = term.committed
    term.resize(rows=3, cols=4, reflow=False)
    term.feed(b"\x1b[Habcdef")
    snap = term.committed
    viewport = snap.viewport(1)

    assert old.cols == 8 and old.viewport(1).lines == ("old", "", "")
    assert viewport.cols == snap.cols == 4
    assert viewport.lines == ("old", "abcd", "ef")
    assert [row.wrapped for row in viewport] == [False, True, False]
    assert (snap.cursor.row, snap.cursor.col) == (1, 2)
    assert viewport.text == "old\nabcd\nef"
    assert viewport.unwrapped_text == "old\nabcdef"
    assert viewport[:].unwrapped_text == "old\nabcdef"
    assert viewport[1:].unwrapped_text == "abcdef"
    assert snap[:, :3].unwrapped_text == "abc\nef"
    assert snap[:, :3][:].unwrapped_text == "abc\nef"


def test_unwrapped_viewport_preserves_hidden_historical_wrap_margin() -> None:
    """A clipped history edge stays a line break beside a visible live wrap."""
    capture = decode_tmux_capture(
        ["W ab", "- C", "- ", "- ", "- ", "- "],
        rows=4,
        cols=8,
        flagged=True,
        trim_trailing=True,
    )
    term = capture.terminal
    original = term.committed.viewport(2)
    term.resize(rows=4, cols=4, reflow=False)
    term.feed(b"\x1b[Habcdef")
    region = term.committed.viewport(2)

    assert region.lines == ("ab", "C", "abcd", "ef")
    assert tuple(row.wrapped for row in region) == (True, False, True, False)
    assert region[:2].unwrapped_text == "ab\nC"
    assert region[2:].unwrapped_text == "abcdef"
    assert region.unwrapped_text == "ab\nC\nabcdef"
    assert original.unwrapped_text == "ab      C"


def test_terminal_slots_and_lazy_graphics_import() -> None:
    """``Terminal`` uses ``__slots__`` and lazy-loads ``libvt.graphics`` on demand."""
    term = libvt.Terminal(rows=2, cols=8)
    assert not hasattr(term, "__dict__")
    dyn_attr = "unexpected_dynamic_attr"
    with pytest.raises(AttributeError):
        setattr(term, dyn_attr, 123)

    sixel_script = (
        "import sys, libvt; "
        "t = libvt.Terminal(rows=4, cols=10); "
        "assert not hasattr(t, '__dict__'); "
        "t.feed(b'\\x1b[32mplain text\\x1b[0m\\r\\n'); "
        "_ = t.snapshot(); "
        "assert 'libvt.graphics' not in sys.modules, 'loaded prematurely'; "
        "t.feed(b'\\x1bPq\"1;1;8;16#0~\\x1b\\\\'); "
        "assert 'libvt.graphics' in sys.modules; "
        "assert len(t.placements) == 1"
    )
    kitty_script = (
        "import base64, sys, libvt; "
        "t = libvt.Terminal(rows=4, cols=10); "
        "assert 'libvt.graphics' not in sys.modules; "
        "raw = base64.b64encode(b'\\xff' * (8 * 16 * 3)); "
        "t.feed(b'\\x1b_Ga=T,f=24,s=8,v=16,i=5;' + raw + b'\\x1b\\\\'); "
        "assert 'libvt.graphics' in sys.modules; "
        "assert len(t.placements) == 1"
    )
    for snippet in (sixel_script, kitty_script):
        proc = subprocess.run(
            (sys.executable, "-c", snippet),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_terminal_replace_from_slot_completeness_and_no_guest_leak() -> None:
    """Every ``Terminal`` slot is categorized and guest state never leaks on resync."""
    all_slots = set(libvt.Terminal.__slots__)
    transferred = libvt.Terminal._REPLACE_TRANSFERRED_SLOTS
    preserved = libvt.Terminal._REPLACE_PRESERVED_SLOTS
    reset_slots = libvt.Terminal._REPLACE_RESET_SLOTS
    assert transferred.isdisjoint(preserved)
    assert transferred.isdisjoint(reset_slots)
    assert preserved.isdisjoint(reset_slots)
    assert (transferred | preserved | reset_slots) == all_slots

    # AST-verify Terminal.replace_from handles every transferred/reset slot and
    # never directly assigns to any preserved slot.
    src_code = inspect.getsource(libvt.Terminal.replace_from)
    dedented = "\n".join(ln.removeprefix("    ") for ln in src_code.splitlines())
    tree = ast.parse(dedented)
    written_self_attrs: set[str] = set()
    mutated_containers: set[str] = set()
    called_sync_pen = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tgt in targets:
                if (
                    isinstance(tgt, ast.Attribute)
                    and isinstance(tgt.value, ast.Name)
                    and tgt.value.id == "self"
                ):
                    written_self_attrs.add(tgt.attr)
                elif (
                    isinstance(tgt, ast.Attribute)
                    and isinstance(tgt.value, ast.Attribute)
                    and isinstance(tgt.value.value, ast.Name)
                    and tgt.value.value.id == "self"
                ):
                    mutated_containers.add(tgt.value.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
                and node.func.attr == "_sync_pen_cache"
            ):
                called_sync_pen = True
            elif (
                isinstance(node.func.value, ast.Attribute)
                and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == "self"
            ):
                mutated_containers.add(node.func.value.attr)
    assert called_sync_pen
    handled = written_self_attrs | mutated_containers | {"_pen_word", "_cell_ext"}
    assert (transferred | reset_slots) <= handled
    assert written_self_attrs.isdisjoint(preserved)

    # Runtime verification: host wiring/theme preserved; guest OSC 10 + 7501 cleared.
    seen_events: list[libvt.Event] = []
    rec = FlightRecorder()
    reply_wakes: list[int] = []

    def _wake() -> None:
        reply_wakes.append(1)

    dst = libvt.Terminal(
        rows=3,
        cols=12,
        on_event=seen_events.append,
        recorder=rec,
    )
    dst._on_reply_queued = _wake
    dst.set_theme(
        scheme=ColorScheme.LIGHT,
        fg_rgb=(10, 20, 30),
        bg_rgb=(240, 241, 242),
        palette={1: (11, 22, 33)},
    )
    dst.feed(
        b"\x1b]10;#ff0000\x07"
        b"\x1b]11;#00ff00\x07"
        b"\x1b]12;#0000ff\x07"
        b"\x1b]4;2;#abcdef\x07"
        b"\x1b]7501;state=working:id=job:progress=42\x07"
        b"\x1b]99;i=pending:d=0:p=title;half\x1b\\"
        b"\x1b]2;old-title\x07\x1b[22;0t"
        b"\x1b[?1;3;128S"
        b"stale"
    )
    dst.drain_replies()
    assert dst.appearance.fg_rgb == (0xFF, 0x00, 0x00)
    assert dst.program_status is not None and dst.program_status.id == "job"
    tok0 = dst.sync_token()
    tid0 = dst._terminal_id
    epoch0 = dst._epoch

    src = libvt.Terminal(rows=3, cols=12)
    src.feed(b"fresh")
    dst.replace_from(src)

    assert dst._terminal_id == tid0
    assert dst._on_event == seen_events.append
    assert dst.recorder is rec
    assert dst._on_reply_queued is _wake
    assert dst._epoch == epoch0 + 1
    assert dst.lines == ("fresh", "", "")
    assert dst.appearance.scheme == ColorScheme.LIGHT
    assert dst.appearance.fg_rgb == (10, 20, 30)
    assert dst.appearance.bg_rgb == (240, 241, 242)
    assert dict(dst.appearance.palette_overrides) == {1: (11, 22, 33)}
    assert dst.program_status is None
    assert dst.program_statuses == {}
    assert dst._pending_osc99 == {}
    assert dst._title_stack == []
    assert dst._icon_title_stack == []
    dst.feed(b"\x1b[?1;1;0S")
    assert dst.drain_replies() == b"\x1b[?1;0;256S"
    delta = dst.changes_since(tok0)
    assert delta.resync_reason == ResyncReason.EPOCH_CHANGED

    # Self-replace is a no-op; non-Terminal raises TypeError.
    epoch_after = dst._epoch
    dst.replace_from(dst)
    assert dst._epoch == epoch_after
    replace_fn = getattr(dst, "replace_" + "from")
    with pytest.raises(TypeError, match="Terminal"):
        replace_fn("not-a-terminal")


def test_terminal_recorder_protocol_strided_latin1_and_resize_without_monkeypatch() -> (
    None
):
    """Custom ``TerminalRecorder`` replays strided Latin-1 and resize cleanly."""

    class ReplayRecorder:
        """Minimal custom recorder implementing only ``TerminalRecorder``."""

        __slots__ = ("ops",)

        def __init__(self) -> None:
            self.ops: list[tuple[str, object]] = []

        def on_feed(self, data: memoryview, /) -> None:
            assert data.format == "B" and data.ndim == 1 and data.c_contiguous
            self.ops.append(("feed", bytes(data)))

        def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
            self.ops.append(("resize", (rows, cols, reflow)))

    rec = ReplayRecorder()
    assert isinstance(rec, TerminalRecorder)
    assert isinstance(FlightRecorder(), TerminalRecorder)

    term = libvt.Terminal(rows=3, cols=10, encoding="latin-1", recorder=rec)
    assert not hasattr(term, "__dict__")

    # Strided non-contiguous memoryview carrying Latin-1 (0xE9 = 'é') + SGR bytes.
    payload = b"\x1b[1mcaf\xe9\x1b[0m\r\n"
    interleaved = bytearray()
    for b in payload:
        interleaved.append(b)
        interleaved.append(0xFF)
    strided = memoryview(interleaved)[::2]
    assert not strided.c_contiguous
    term.feed(strided)

    # External resize is recorded; internal DECCOLM 132-col switch is NOT duplicated.
    term.resize(rows=4, cols=12, reflow=True)
    term.feed(b"\x1b[?40h\x1b[?3hwide")
    assert term.cols == 132

    # feed_until batches recorder dispatch into a single on_feed event.
    before_step_ops = len(rec.ops)
    step_raw = b"123\x1b[?2026h45\x1b[?2026l"
    step_interleaved = bytearray()
    for b in step_raw:
        step_interleaved.append(b)
        step_interleaved.append(0x00)
    step_strided = memoryview(step_interleaved)[::2]
    res = term.feed_until(step_strided, stop=StopOn.SYNC_END)
    assert res.stopped_on == StopOn.SYNC_END
    assert rec.ops[before_step_ops:] == [("feed", step_raw)]

    resize_ops = [op for op in rec.ops if op[0] == "resize"]
    assert resize_ops == [("resize", (4, 12, True))]

    # Diagnostic formatting works cleanly with non-FlightRecorder custom recorders.
    diag = format_flight_recorder(term)
    assert "Flight Recorder:" in diag
    assert "recent_bytes" not in diag

    # Replay recorded operations onto a fresh slotted Terminal -> exact match.
    replay = libvt.Terminal(rows=3, cols=10, encoding="latin-1")
    for kind, arg in rec.ops:
        if kind == "feed":
            assert isinstance(arg, bytes)
            replay.feed(arg)
        else:
            assert isinstance(arg, tuple)
            r, c, rf = arg
            replay.resize(rows=r, cols=c, reflow=rf)
    assert replay.rows == term.rows
    assert replay.cols == term.cols
    assert replay.snapshot().lines == term.snapshot().lines
    assert replay.cursor == term.cursor
    assert replay.modes.enabled_modes() == term.modes.enabled_modes()

    # FlightRecorder backward compatibility with record() on strided buffers.
    fr = FlightRecorder(max_bytes=128)
    fr.record(strided)
    assert fr.tail() == payload

    # FlightRecorder(max_bytes=0) counts bytes with zero retention; rejects invalid.
    zero_fr = FlightRecorder(max_bytes=0)
    zero_fr.record(b"abcdef")
    assert zero_fr.total_bytes == 6
    assert zero_fr.tail() == b""
    for bad in (-1, True, False):
        with pytest.raises(ValueError, match="max_bytes"):
            FlightRecorder(max_bytes=bad)

    # CompositeRecorder, find_flight_recorder, and _attach_recorder keep term.recorder.
    spy_ops: list[tuple[str, object]] = []

    class _Spy:
        def on_feed(self, data: memoryview, /) -> None:
            spy_ops.append(("feed", bytes(data)))

        def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
            spy_ops.append(("resize", (rows, cols, reflow)))

    flight = FlightRecorder(max_bytes=64)
    comp = CompositeRecorder(CompositeRecorder(flight), _Spy())
    assert len(comp.recorders) == 2
    assert find_flight_recorder(comp) is flight
    assert find_flight_recorder(_Spy()) is None
    comp_term = libvt.Terminal(rows=2, cols=8, recorder=comp)
    comp_term.feed(b"hi")
    assert "recent_bytes (2/2B): b'hi'" in format_flight_recorder(comp_term)

    aux_ops: list[bytes] = []

    class _Aux:
        def on_feed(self, data: memoryview, /) -> None:
            aux_ops.append(bytes(data))

        def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
            pass

    attached_term = libvt.Terminal(rows=2, cols=8, recorder=flight)
    attached_term._attach_recorder(_Aux())
    assert attached_term.recorder is flight
    attached_term.feed(b"xyz")
    assert aux_ops == [b"xyz"]
    assert flight.tail() == b"hixyz"


def test_private_mode_single_truth_matrix() -> None:
    """``DECRQM``, ``DECSET``, ``ModeState``, and ``XTSAVE`` share one support table."""
    profiles = (
        DEFAULT_PROFILE,
        TMUX_PROFILE,
        Profile(screen=ScreenBehavior(deccolm=DeccolmBehavior.CLEAR_ONLY)),
        Profile(screen=ScreenBehavior(cell_width_px=0, cell_height_px=0)),
    )
    gated = (
        (3, Mode.DECCOLM),
        (40, Mode.ALLOW_80_132),
        (95, Mode.DECNCSM),
        (69, Mode.DECLRMM),
        (1048, Mode.DECSC_1048),
        (1016, Mode.MOUSE_SGR_PIXELS),
    )
    for prof in profiles:
        term = libvt.Terminal(rows=4, cols=10, profile=prof)
        for code, mode in gated:
            supported = is_private_mode_supported(mode, prof)
            assert term._is_private_mode_supported(mode) is supported
            term.feed(f"\x1b[?{code}$p".encode("ascii"))
            reply = term.drain_replies()
            if not supported:
                expected_pm = (
                    int(DecrpmValue.PERMANENTLY_RESET)
                    if mode == Mode.DECCOLM
                    and prof.screen.deccolm == DeccolmBehavior.CLEAR_ONLY
                    else int(DecrpmValue.NOT_RECOGNIZED)
                )
                assert reply == f"\x1b[?{code};{expected_pm}$y".encode("ascii")
                term.modes.set_mode(mode, enabled=True)
                assert term.modes.is_set(mode) is False
                term.feed(f"\x1b[?{code}h".encode("ascii"))
                assert term.modes.is_set(mode) is False
            else:
                assert reply == f"\x1b[?{code};2$y".encode("ascii")


def test_strided_memoryview_buffer_and_snapshot_format_profile_default() -> None:
    """Non-contiguous buffers feed cleanly and ``Snapshot.format`` uses its profile."""
    strided = memoryview(b"Hxexlxlxo")[::2]
    assert not strided.c_contiguous
    term = libvt.Terminal(rows=1, cols=10)
    term.feed(strided)
    assert term.lines == ("Hello",)

    # Empty 2-D memoryview slice must not fail with TypeError on cast("B") or leak.
    empty_2d = memoryview(b"abcd").cast("B", shape=(2, 2))[:0]
    term.feed(empty_2d)
    term.feed(empty_2d)
    assert term.lines == ("Hello",)

    term2 = libvt.Terminal(rows=1, cols=10)
    step = term2.feed_until(memoryview(b"AxBx")[::2])
    assert (term2.lines, step.offset) == (("AB",), 2)

    buf = bytearray(b"\x1b[999z")
    strict = libvt.Terminal(rows=1, cols=10, policy=Policy(strict=True))
    with pytest.raises(ProtocolError):
        strict.feed(buf)
    buf.append(0x21)
    assert buf.endswith(b"!")

    custom = Profile(
        queries=QueryBehavior(fg_rgb=(12, 34, 56), bg_rgb=(200, 210, 220)),
    )
    ct = libvt.Terminal(rows=1, cols=6, profile=custom)
    ct.feed(b"hi")
    snap = ct.snapshot()
    assert "\x1b]10;" not in snap.format(OutputFormat.VT)
    assert "\x1b]11;" not in snap.format(OutputFormat.VT)
    vt_default = snap.format(OutputFormat.VT, profile=DEFAULT_PROFILE)
    assert "\x1b]10;rgb:0c0c/2222/3838\x1b\\" in vt_default
    assert "\x1b]11;rgb:c8c8/d2d2/dcdc\x1b\\" in vt_default


def test_snapshot_rejects_attribute_deletion_and_keeps_cached_frames_intact() -> None:
    """Reject attribute deletion on cached and held snapshots and sibling tokens."""
    term = libvt.Terminal(rows=1, cols=4)
    term.feed(b"A")
    frame = term.committed
    expected_box = (
        "size=4x1 cursor=(0,1,vis=True) alt=False modes=[]\n┌────┐\n│A   │\n└────┘"
    )
    expected_after_box = (
        "size=4x1 cursor=(0,1,vis=True) alt=False modes=[]\n┌────┐\n│B   │\n└────┘"
    )
    assert serialize_vt_snapshot(frame) == expected_box

    with pytest.raises(AttributeError, match="cannot delete 'cursor'"):
        del frame.cursor  # ty: ignore[invalid-assignment]
    assert term.committed is frame
    assert term.snapshot() is frame
    assert serialize_vt_snapshot(term) == expected_box
    assert frame.to_dict()["cursor"]["col"] == 1
    assert frame.format(OutputFormat.PLAIN) == "A"
    assert frame.unwrapped_text == "A"

    # Reject assignment and deletion across every slot, property, and unknown name.
    assert not hasattr(frame, "__dict__")
    assert not hasattr(frame, "_frozen")
    assert not dataclasses.is_dataclass(Snapshot)
    for attr in (
        *Snapshot.__slots__,
        "rows",
        "cols",
        "lines",
        "display_lines",
        "text",
        "unwrapped_text",
        "history",
        "profile",
        "scrolled_total",
        "evicted_total",
        "nonexistent_attr",
    ):
        with pytest.raises(AttributeError, match="Snapshot is immutable"):
            delattr(frame, attr)
        with pytest.raises(AttributeError, match="Snapshot is immutable"):
            setattr(frame, attr, None)
    assert term.committed is frame
    assert serialize_vt_snapshot(term) == expected_box
    assert frame.unwrapped_text == "A"

    # ?2026 synchronized hold keeps both held committed and live snapshots intact.
    term.feed(b"\x1b[?2026h\x1b[2J\x1b[HB")
    held = term.committed
    live = term.snapshot()
    assert held is not live
    for target, expected_line in ((held, "A"), (live, "B")):
        with pytest.raises(AttributeError, match="cannot delete 'cursor'"):
            del target.cursor  # ty: ignore[invalid-assignment]
        with pytest.raises(AttributeError, match="cannot assign 'cursor'"):
            target.cursor = target.cursor  # ty: ignore[invalid-assignment]
        assert target.lines == (expected_line,)
    assert term.committed is held
    assert term.snapshot() is live
    assert serialize_vt_snapshot(term) == expected_box

    term.feed(b"\x1b[?2026l")
    committed_after = term.committed
    with pytest.raises(AttributeError, match="cannot delete 'cursor'"):
        del committed_after.cursor  # ty: ignore[invalid-assignment]
    assert term.committed is committed_after
    assert serialize_vt_snapshot(term) == expected_after_box
    assert serialize_vt_snapshot(frame) == expected_box
    assert serialize_vt_snapshot(held) == expected_box

    # Subsequent mutations stay isolated from previously captured snapshots.
    term.feed(b"C")
    assert serialize_vt_snapshot(committed_after) == expected_after_box
    assert term.committed.lines == ("BC",)
    assert term.committed.cursor.col == 2

    # Sibling Screen.snapshot() caller shares Snapshot's immutability and CoW rules.
    scr = Screen(rows=1, cols=4)
    scr.put_text(0, 0, "S")
    scr_snap = scr.snapshot()
    with pytest.raises(AttributeError, match="cannot delete 'cursor'"):
        del scr_snap.cursor  # ty: ignore[invalid-assignment]
    scr.put_text(0, 0, "X")
    assert scr_snap.lines == ("S",)
    assert scr.lines == ("X",)

    # Sibling SyncToken and ScreenDelta reject deletion and preserve copy/pickle.
    tok = term.sync_token()
    with pytest.raises(AttributeError, match="cannot delete attribute '_state'"):
        del tok._state  # ty: ignore[invalid-assignment]
    assert copy.copy(tok) is tok
    assert copy.deepcopy(tok) is tok
    assert pickle.loads(pickle.dumps(tok)) == tok

    delta = term.changes_since(tok)
    with pytest.raises(AttributeError):
        del delta.snapshot  # ty: ignore[invalid-assignment]
    with pytest.raises(AttributeError):
        delattr(delta, "dirty_rows")
    assert delta.snapshot is term.snapshot()
    assert copy.copy(delta) == delta


@pytest.mark.parametrize("chunk_size", [0, 1])
def test_snapshot_find_cells_matches_complete_graphemes_and_overlaps(
    chunk_size: int,
) -> None:
    """Search the captured rows in order, with offsets at cell boundaries."""

    def feed(term: libvt.Terminal, data: bytes) -> None:
        if chunk_size == 0:
            term.feed(data)
            return
        for idx in range(0, len(data), chunk_size):
            term.feed(data[idx : idx + chunk_size])

    term = libvt.Terminal(rows=3, cols=12)
    feed(
        term,
        ("界界界\r\ne\u0301👩\u200d🚀\x1b[1;32mGo\x1b[0m Go\r\nGo").encode(),
    )
    snap = term.committed
    assert snap.lines == ("界界界", "e\u0301👩\u200d🚀Go Go", "Go")
    assert (snap.cursor.row, snap.cursor.col) == (2, 2)
    assert [snap[r].wrapped for r in range(snap.rows)] == [False, False, False]

    hits = snap.find_cells("界界")
    expected_go = (CellSpan(1, 3, 5), CellSpan(1, 6, 8), CellSpan(2, 0, 2))
    assert hits == (CellSpan(0, 0, 4), CellSpan(0, 2, 6))
    assert all(isinstance(hit, CellSpan) and not isinstance(hit, tuple) for hit in hits)
    assert snap.find_cells("Go") == expected_go
    assert snap.find_cells("e\u0301👩\u200d🚀") == (CellSpan(1, 0, 3),)

    # Slicing with a CellSpan preserves exact text and style spans.
    first_go = expected_go[0]
    sliced = snap[first_go.row, first_go.start : first_go.stop]
    assert sliced.text == "Go"
    assert [
        (r.start_col, r.end_col, r.style.bold, r.style.fg) for r in sliced[0].runs
    ] == [
        (3, 5, True, AnsiColor.GREEN),
    ]

    # CellSpan is frozen, hashable, copyable, and picklable; owned in libvt.snapshot.
    assert not hasattr(libvt.terminal, "CellSpan")
    assert copy.copy(first_go) == first_go
    assert copy.deepcopy(first_go) == first_go
    assert pickle.loads(pickle.dumps(first_go)) == first_go
    assert hash(first_go) == hash(CellSpan(1, 3, 5))
    with pytest.raises(AttributeError):
        first_go.start = 0  # ty: ignore[invalid-assignment]
    with pytest.raises(AttributeError):
        del first_go.start  # ty: ignore[invalid-assignment]

    for text in ("e", "\u0301", "é", "👩", "🚀", "界e", "missing"):
        assert snap.find_cells(text) == ()
    for text in ("", "Go\nGo", "Go\rGo"):
        with pytest.raises(ValueError, match="nonempty"):
            snap.find_cells(text)
    for bad in (b"", b"Go", None, 123):
        with pytest.raises(TypeError, match="text must be str"):
            snap.find_cells(bad)  # ty: ignore[invalid-argument-type]

    # CoW isolation: mutating the live terminal leaves captured spans intact.
    term.feed(b"\x1b[2J")
    assert term.committed.find_cells("Go") == ()
    assert snap.find_cells("Go") == expected_go

    # ?2027h vs ?2027l, VS16/VS15, Regional Indicator flags, and ambiguous_width=2.
    uni_term = libvt.Terminal(
        rows=2,
        cols=16,
        profile=Profile(unicode=UnicodeBehavior(ambiguous_width=2)),
    )
    feed(uni_term, "\x1b[?2027h🇺🇸❤️❤\ufe0eΩGo".encode())
    uni_snap = uni_term.committed
    assert uni_snap.find_cells("🇺🇸") == (CellSpan(0, 0, 2),)
    assert uni_snap.find_cells("🇺") == ()
    assert uni_snap.find_cells("❤️") == (CellSpan(0, 2, 4),)
    assert uni_snap.find_cells("❤\ufe0e") == (CellSpan(0, 4, 5),)
    assert uni_snap.find_cells("Ω") == (CellSpan(0, 5, 7),)
    assert uni_snap.find_cells("Go") == (CellSpan(0, 7, 9),)

    legacy_term = libvt.Terminal(rows=1, cols=16)
    feed(legacy_term, "\x1b[?2027le\u0301👩\u200d🚀Go".encode())
    legacy_snap = legacy_term.committed
    assert legacy_snap.find_cells("e\u0301") == (CellSpan(0, 0, 1),)
    assert legacy_snap.find_cells("👩") == (CellSpan(0, 1, 3),)
    assert legacy_snap.find_cells("🚀") == (CellSpan(0, 3, 5),)
    assert legacy_snap.find_cells("Go") == (CellSpan(0, 5, 7),)

    # Sibling Screen.snapshot() supports find_cells with CoW isolation.
    scr = Screen(rows=1, cols=12)
    scr.put_text(0, 0, "界Go")
    scr_snap = scr.snapshot()
    scr.put_text(0, 0, "   ")
    assert scr_snap.find_cells("Go") == (CellSpan(0, 2, 4),)
    assert scr.snapshot().find_cells("Go") == ()


def test_snapshot_find_cells_excludes_padding_sync_hold_bce_and_narrow_edges() -> None:
    """Search written extents across wraps, cols=1, BCE, ?2026 hold, and scrollback."""
    term = libvt.Terminal(rows=2, cols=4)
    term.feed("abc界 ".encode())
    snap = term.committed
    assert snap.lines == ("abc", "界 ")
    assert (snap[0].wrapped, snap[1].wrapped) == (True, False)
    assert snap[0, 3].width_role is WidthRole.SPACER_HEAD
    assert snap.find_cells("abc") == (CellSpan(0, 0, 3),)
    assert snap.find_cells("c") == (CellSpan(0, 2, 3),)
    assert snap.find_cells(" ") == (CellSpan(1, 2, 3),)
    assert snap.find_cells("界 ") == (CellSpan(1, 0, 3),)
    assert snap.find_cells("c界") == ()

    # Overwriting a wide glyph's SPACER_TAIL heals column 0 to a narrow space.
    heal = libvt.Terminal(rows=1, cols=4)
    heal.feed("界a\x1b[1;2Hx".encode())
    heal_snap = heal.committed
    assert heal_snap.lines == (" xa",)
    assert heal_snap.find_cells(" x") == (CellSpan(0, 0, 2),)
    assert heal_snap.find_cells("界") == ()

    # cols=1 positive hit and unplaceable wide replacement (U+FFFD).
    one_col = libvt.Terminal(rows=2, cols=1)
    one_col.feed("a\r\n界".encode())
    one_snap = one_col.committed
    assert one_snap.lines == ("a", "\ufffd")
    assert one_snap.find_cells("a") == (CellSpan(0, 0, 1),)
    assert one_snap.find_cells("\ufffd") == (CellSpan(1, 0, 1),)
    assert one_snap.find_cells("界") == ()

    # ?7l (no autowrap) wide glyph at cols - 1 writes U+FFFD at the last cell.
    nowrap = libvt.Terminal(rows=1, cols=3)
    nowrap.feed("\x1b[?7lab界".encode())
    nowrap_snap = nowrap.committed
    assert nowrap_snap.lines == ("ab\ufffd",)
    assert nowrap_snap.find_cells("\ufffd") == (CellSpan(0, 2, 3),)

    # Non-reflow shrink to cols=1 removes row-1 wide glyph cleanly.
    term.resize(rows=2, cols=1, reflow=False)
    shrunk = term.committed
    assert shrunk.find_cells("a") == (CellSpan(0, 0, 1),)
    assert shrunk.find_cells("界") == ()
    assert shrunk.find_cells(" ") == ()

    # BCE styled blank row (used > 0, text_used == 0) and trailing BCE padding.
    bce = libvt.Terminal(rows=2, cols=8)
    bce.feed(b"past\r\n\x1b[41m\x1b[2K\r\n\x1b[3GGo\x1b[41m\x1b[K")
    bce_snap = bce.committed
    assert bce_snap.history[0].text == "past"
    assert (bce_snap[0].used, bce_snap[0].text_used) == (8, 0)
    assert (bce_snap[1].used, bce_snap[1].text_used) == (8, 4)
    assert bce_snap.find_cells("past") == ()
    assert bce_snap.find_cells(" ") == (CellSpan(1, 0, 1), CellSpan(1, 1, 2))
    assert bce_snap.find_cells("  Go") == (CellSpan(1, 0, 4),)
    assert bce_snap.find_cells("Go ") == ()

    # ?2026 synchronized hold isolates committed vs working snapshots.
    sync = libvt.Terminal(rows=1, cols=12)
    sync.feed("界Old".encode())
    sync.feed("\x1b[?2026h\x1b[2K\r界New".encode())
    assert sync.committed.find_cells("Old") == (CellSpan(0, 2, 5),)
    assert sync.committed.find_cells("New") == ()
    assert sync.snapshot().find_cells("New") == (CellSpan(0, 2, 5),)
    assert sync.snapshot().find_cells("Old") == ()
    sync.feed(b"\x1b[?2026l")
    assert sync.committed.find_cells("New") == (CellSpan(0, 2, 5),)
    assert sync.committed.find_cells("Old") == ()
