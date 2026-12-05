"""Tests for ``libvt._grid`` and ``libvt.screen`` rows, healing, reflow, and fuzz."""

from __future__ import annotations

import collections.abc
import copy
import cProfile
import gc
import pickle
import random
import sys
import time
import typing as t

import pytest

import libvt
from libvt._grid import _Row, make_cell_ext, pack_pen_base, raw_width_bits
from libvt._ucd import WidthRole
from libvt.config import DEFAULT_PROFILE, Profile, ScreenBehavior, UnicodeBehavior
from libvt.events import InBandResize
from libvt.modes import Mode
from libvt.profiles import GHOSTTY_PROFILE, XTERM_PROFILE
from libvt.screen import Cursor, Screen
from libvt.style import (
    AnsiColor,
    Color,
    Hyperlink,
    IndexedColor,
    RgbColor,
    Style,
    UnderlineStyle,
)
from libvt.terminal import ResyncReason
from libvt.testing import serialize_vt_snapshot
from libvt.views import RegionView, RowView, slice_grid


def _assert_grid_invariants(term: libvt.Terminal) -> None:
    """Assert cursor bounds and wide-cell head/tail/spacer_head invariants."""
    scr = term.screen
    declrmm = term.modes.is_set(Mode.DECLRMM)
    assert 0 <= scr.cursor.row < scr.rows
    assert 0 <= scr.cursor.col < scr.cols
    for r_idx, raw_row in enumerate(scr._rows):
        assert raw_row.cols == scr.cols
        assert 0 <= raw_row.text_used <= raw_row.used <= scr.cols
        if not raw_row.has_wide:
            continue
        for c_idx in range(scr.cols):
            role = WidthRole((raw_row.attr_at(c_idx) >> 60) & 0b11)
            if role == WidthRole.WIDE:
                assert c_idx + 1 < scr.cols, f"orphan WIDE at ({r_idx}, {c_idx})"
                tail_role = WidthRole((raw_row.attr_at(c_idx + 1) >> 60) & 0b11)
                assert tail_role == WidthRole.SPACER_TAIL
            elif role == WidthRole.SPACER_TAIL:
                assert c_idx > 0, f"orphan SPACER_TAIL at ({r_idx}, 0)"
                head_role = WidthRole((raw_row.attr_at(c_idx - 1) >> 60) & 0b11)
                assert head_role == WidthRole.WIDE
            elif role == WidthRole.SPACER_HEAD:
                assert c_idx == scr.cols - 1, (
                    f"interior SPACER_HEAD at ({r_idx}, {c_idx})"
                )
                assert raw_row.wrapped, f"unwrapped SPACER_HEAD at ({r_idx}, {c_idx})"
                if not declrmm and r_idx + 1 < scr.rows:
                    next_row = scr._rows[r_idx + 1]
                    next_role = WidthRole((next_row.attr_at(0) >> 60) & 0b11)
                    assert next_role == WidthRole.WIDE


class ResizeCase(t.NamedTuple):
    """Typed scenario for ``Terminal.resize()`` reflow and ``pending_wrap`` rules."""

    test_id: str
    init_rows: int
    init_cols: int
    profile: Profile
    pre_feed: bytes
    new_rows: int
    new_cols: int
    post_feed: bytes
    expected_lines: tuple[str, ...]
    expected_cursor: tuple[int, int, bool]


RESIZE_CASES: list[ResizeCase] = [
    ResizeCase(
        test_id="same-size-preserves-pending-wrap",
        init_rows=2,
        init_cols=4,
        profile=DEFAULT_PROFILE,
        pre_feed=b"\x1b[1;2rABCD",
        new_rows=2,
        new_cols=4,
        post_feed=b"E",
        expected_lines=("ABCD", "E"),
        expected_cursor=(1, 1, False),
    ),
    ResizeCase(
        test_id="reflow-widen-unwraps-pending-wrap",
        init_rows=2,
        init_cols=4,
        profile=DEFAULT_PROFILE,
        pre_feed=b"ABCD",
        new_rows=2,
        new_cols=8,
        post_feed=b"E",
        expected_lines=("ABCDE", ""),
        expected_cursor=(0, 5, False),
    ),
    ResizeCase(
        test_id="xterm-no-reflow-widen-retains-pending-wrap",
        init_rows=2,
        init_cols=4,
        profile=XTERM_PROFILE,
        pre_feed=b"ABCD",
        new_rows=2,
        new_cols=8,
        post_feed=b"E",
        expected_lines=("ABCD", "E"),
        expected_cursor=(1, 1, False),
    ),
    ResizeCase(
        test_id="reflow-widen-wide-glyph-at-right-margin",
        init_rows=2,
        init_cols=4,
        profile=DEFAULT_PROFILE,
        pre_feed="AB界".encode(),
        new_rows=2,
        new_cols=8,
        post_feed=b"E",
        expected_lines=("AB界E", ""),
        expected_cursor=(0, 5, False),
    ),
    ResizeCase(
        test_id="exact-fit-shrink-no-phantom-blank-row",
        init_rows=2,
        init_cols=8,
        profile=DEFAULT_PROFILE,
        pre_feed=b"ABCD",
        new_rows=2,
        new_cols=4,
        post_feed=b"E",
        expected_lines=("ABCD", "E"),
        expected_cursor=(1, 1, False),
    ),
    ResizeCase(
        test_id="alt-screen-resize-syncs-saved-primary-cursor",
        init_rows=2,
        init_cols=4,
        profile=DEFAULT_PROFILE,
        pre_feed=b"ABCDabc\x1b[?1049h",
        new_rows=2,
        new_cols=8,
        post_feed=b"\x1b[?1049lX",
        expected_lines=("ABCDabcX", ""),
        expected_cursor=(0, 8 - 1, True),
    ),
]


@pytest.mark.parametrize(
    "case",
    RESIZE_CASES,
    ids=[c.test_id for c in RESIZE_CASES],
)
def test_resize_pending_wrap_and_reflow_cases(case: ResizeCase) -> None:
    """``resize()`` preserves ``pending_wrap``, wide cells, and profile reflow."""
    term = libvt.Terminal(
        rows=case.init_rows,
        cols=case.init_cols,
        scrollback=10,
        profile=case.profile,
    )
    term.feed(case.pre_feed)
    term.resize(rows=case.new_rows, cols=case.new_cols)
    term.feed(case.post_feed)
    assert term.lines == case.expected_lines
    assert (
        term.cursor.row,
        term.cursor.col,
        term.cursor.pending_wrap,
    ) == case.expected_cursor


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize(
    ("erase", "expected"),
    [
        pytest.param(b"\x1b[H\x1b[J", ("", ""), id="ed0-home"),
        pytest.param(b"\x1b[H\x1b[1J", (" jklmnop", "qr"), id="ed1-prefix"),
        pytest.param(b"\x1b[1J", ("", ""), id="ed1-lower"),
        pytest.param(b"\x1b[2J", ("", ""), id="ed2"),
        pytest.param(b"\x1b[H\x1b[K", ("", "qr"), id="el0-home"),
        pytest.param(b"\x1b[1;8H\x1b[1K", ("", "qr"), id="el1-full"),
        pytest.param(b"\x1b[H\x1b[2K", ("", "qr"), id="el2"),
    ],
)
def test_erase_severs_history_wrap(
    erase: bytes, expected: tuple[str, str], *, bytewise: bool
) -> None:
    """Erasing the incoming continuation seals the preceding scrollback row."""
    term = libvt.Terminal(rows=2, cols=8)
    term.feed(b"abcdefghijklmnopqr")
    old_history = term.screen.history
    assert [(row.text, row.wrapped) for row in old_history] == [("abcdefgh", True)]

    if bytewise:
        for byte in erase[:-1]:
            term.feed(bytes((byte,)))
            assert term.screen.history[-1].wrapped
        term.feed(erase[-1:])
    else:
        term.feed(erase)

    assert term.lines == expected
    assert [(row.text, row.wrapped) for row in term.screen.history] == [
        ("abcdefgh", False)
    ]
    assert old_history[-1].wrapped
    if erase == b"\x1b[2J":
        term.feed(b"\x1b[HFresh")
        assert serialize_vt_snapshot(term, scrubbers=[(r"Fresh", "OK")]) == (
            "size=8x2 cursor=(0,2,vis=True) alt=False modes=[]\n"
            "┌────────┐\n│OK      │\n│        │\n└────────┘"
        )
        term.resize(rows=2, cols=16, reflow=True)
        assert term.lines == ("Fresh", "")
        assert (term.cursor.row, term.cursor.col) == (0, 5)


@pytest.mark.parametrize(
    "erase",
    [
        b"\x1b[1;2H\x1b[J",
        b"\x1b[J",
        b"\x1b[1;2H\x1b[K",
        b"\x1b[1;2H\x1b[1K",
        b"\x1b[2K",
        b"\x1b[H\x1b[X",
        b"\x1b[?1049h\x1b[2J\x1b[?1049l",
    ],
    ids=[
        "ed0-right",
        "ed0-lower",
        "el0-right",
        "el1-prefix",
        "el2-lower",
        "ech",
        "alt",
    ],
)
def test_erase_elsewhere_preserves_history_wrap(erase: bytes) -> None:
    """An erase outside the incoming boundary leaves scrollback intact."""
    term = libvt.Terminal(rows=2, cols=8)
    term.feed(b"abcdefghijklmnopqr")
    history = term.snapshot()._history
    term.feed(erase)
    assert term.snapshot()._history is history
    assert term.screen.history[-1].wrapped


def test_erase_wrap_honors_host_and_scroll_clear() -> None:
    """Ghostty retains the link, and scroll clear moves the linked rows together."""
    ghostty = libvt.Terminal(rows=2, cols=8, profile=GHOSTTY_PROFILE)
    ghostty.feed(b"abcdefghijklmnopqr\x1b[2J\x1b[HFresh")
    assert ghostty.screen.history[-1].wrapped
    ghostty.resize(rows=2, cols=16)
    assert ghostty.lines == ("abcdefghFresh", "")
    assert (ghostty.cursor.row, ghostty.cursor.col) == (0, 13)

    alignment = libvt.Terminal(rows=2, cols=8, profile=GHOSTTY_PROFILE)
    alignment.feed(b"abcdefghijklmnopqr\x1b#8")
    assert alignment.history[-1].wrapped
    alignment.resize(rows=2, cols=16)
    assert alignment.lines == ("abcdefghEEEEEEEE", "EEEEEEEE")
    assert (alignment.cursor.row, alignment.cursor.col) == (0, 8)

    profile = Profile(screen=ScreenBehavior(ed2_scrolls_primary_to_history=True))
    scroll = libvt.Terminal(rows=2, cols=8, profile=profile)
    scroll.feed(b"abcdefghijklmnopqr\x1b[2J\x1b[HFresh")
    assert [(row.text, row.wrapped) for row in scroll.screen.history] == [
        ("abcdefgh", True),
        ("ijklmnop", True),
        ("qr", False),
    ]
    assert scroll.lines == ("Fresh", "")


def test_erase_history_wrap_one_column_respects_phantom_cursor() -> None:
    """A phantom-column EL0 preserves the link until a physical erase."""
    profile = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=True))
    term = libvt.Terminal(rows=2, cols=1, profile=profile)
    term.feed(b"ABC\x1b[HB\x1b[K")
    assert term.cursor.pending_wrap
    assert term.lines == ("B", "C")
    assert term.screen.history[-1].wrapped

    term.feed(b"\x1b[H\x1b[KX")
    assert not term.screen.history[-1].wrapped
    term.resize(rows=2, cols=4)
    assert term.lines == ("X", "C")


@pytest.mark.parametrize(
    ("erase", "cols"),
    [(b"\x1b[2J", 8), (b"\x1b[1;2H\x1b[K", 10)],
    ids=["whole-display", "wide-tail-after-crop-resize"],
)
def test_erase_history_wrap_seals_wide_padding_and_keeps_bce(
    erase: bytes, cols: int
) -> None:
    """A row relieved of its wrap keeps the background of its retired padding."""
    term = libvt.Terminal(rows=2, cols=8)
    term.feed_str("\x1b[44mabcdefg界ijklmnopq")
    old_history = term.screen.history
    assert old_history[-1][7].width_role is WidthRole.SPACER_HEAD
    assert old_history[-1][7].style.bg is AnsiColor.BLUE
    assert term[0][0].text == "界"
    assert term[0][1].width_role is WidthRole.SPACER_TAIL
    term.resize(rows=2, cols=cols, reflow=False)
    term.feed(b"\x1b[41m" + erase)
    assert not term.screen.history[-1].wrapped
    assert term.screen.history[-1].text == "abcdefg"
    assert term.screen.history[-1][7].width_role is WidthRole.NARROW
    assert term.screen.history[-1][7].style.bg is AnsiColor.BLUE
    assert term[0].text == ("" if cols == 8 else " ")
    assert term[0][1].style.bg is AnsiColor.RED
    assert term.screen._rows[0].used == cols
    assert term.screen._rows[0].text_used == (0 if cols == 8 else 1)
    assert old_history[-1].wrapped
    assert old_history[-1][7].width_role is WidthRole.SPACER_HEAD


def test_selective_erase_keeps_history_wrap_into_protected_wide_cell() -> None:
    """A protected grapheme at the continuation's origin keeps its padding."""
    term = libvt.Terminal(rows=2, cols=8)
    term.feed_str('abcdefg\x1b[1"q界\x1b[0"qijklmnopq')
    history = term.snapshot()._history
    term.feed(b"\x1b[1;2H\x1b[?K\x1b[?2J")
    assert term.snapshot()._history is history
    assert term[0][0].text == "界"
    assert term[0][0].protected
    assert term.screen.history[-1][7].width_role is WidthRole.SPACER_HEAD


@pytest.mark.parametrize(
    "erase",
    [b"\x1b[2;2H\x1b[?K", b"\x1b[1;8H\x1b[?K"],
    ids=["target-wide-tail", "preceding-padding"],
)
def test_selective_erase_keeps_protected_wide_cell_across_visible_rows(
    erase: bytes,
) -> None:
    """Selective erase must honor protection when healing across a row boundary."""
    term = libvt.Terminal(rows=3, cols=8)
    term.feed_str('abcdefg\x1b[1"q界\x1b[0"qxyz')
    assert term.screen[0][7].width_role is WidthRole.SPACER_HEAD
    term.feed(erase)
    assert term.screen[1][0].text == "界"
    assert term.screen[1][0].protected
    assert term.screen[1][1].width_role is WidthRole.SPACER_TAIL


@pytest.mark.parametrize("hard_lines", [511, 512], ids=["sealed-block", "tail"])
def test_erase_history_wrap_cow_and_held_frame(hard_lines: int) -> None:
    """Publish the changed history row with the held frame and reuse older blocks."""
    term = libvt.Terminal(rows=2, cols=8, scrollback=300)
    term.feed(b"q\r\n" * hard_lines + b"abcdefghijklmnopqr")
    old = term.committed
    old_token = term.sync_token()
    working_token = term.sync_token(view="working")
    assert len(old.history) == 300
    assert old.history[-1].wrapped

    term.feed(b"\x1b[?2026h\x1b[2J")
    assert term.committed.history[-1].wrapped
    assert not term.changes_since(old_token).has_changes
    working = term.changes_since(working_token, view="working")
    assert working.resync_reason is ResyncReason.EPOCH_CHANGED
    assert not working.new_history[-1].wrapped

    term.feed(b"\x1b[?2026l")
    delta = term.changes_since(old_token)
    assert delta.resync_reason is ResyncReason.EPOCH_CHANGED
    assert delta.snapshot.lines == ("", "")
    assert not delta.history_cleared
    assert delta.history_evicted == delta.viewport_scroll_up == 0
    assert len(delta.new_history) == 300
    assert (delta.new_history[-1].text, delta.new_history[-1].wrapped) == (
        "abcdefgh",
        False,
    )
    before = old._history
    after = delta.snapshot._history
    assert after.head_offset == before.head_offset
    assert after.blocks[0] is before.blocks[0]
    assert (after.blocks[-1] is before.blocks[-1]) is bool(before.tail)
    assert old.history[-1].wrapped
    term.feed(b"\x1b[2J")
    assert not term.changes_since(delta.token).full_resync


@pytest.mark.parametrize(
    ("frame", "expected_cursor", "expected_cols"),
    [
        pytest.param(
            b"\x1b[H"
            + b"row0 " * 14
            + b"\x1b[0K\r\n"
            + b"row1 " * 14
            + b"\x1b[1K\x1b[2J",
            (1, 70),
            80,
            id="ed2-redraw",
        ),
        pytest.param(
            b"\x1b[H" + b"row0 " * 14 + b"\r\n" + b"row1 " * 14 + b"\x1b[H\x1b[J",
            (0, 0),
            80,
            id="ed0-home",
        ),
        pytest.param(
            b"\x1b[H" + b"row0 " * 14 + b"\r\n" + b"row1 " * 14 + b"\x1b[24;80H\x1b[1J",
            (23, 79),
            80,
            id="ed1-bottom",
        ),
        pytest.param(
            b"\x1b[?1049h\x1b[H" + b"row0 " * 14 + b"\x1b[22J",
            (0, 70),
            80,
            id="ed22-alt",
        ),
        pytest.param(
            b"\x1b[?40h\x1b[H" + b"row0 " * 14 + b"\x1b[?3l",
            (0, 0),
            80,
            id="deccolm-80",
        ),
        pytest.param(
            b"\x1b[?40h\x1b[H" + b"row0 " * 14 + b"\x1b[?3h",
            (0, 0),
            132,
            id="deccolm-132",
        ),
    ],
)
def test_full_display_erase_checks_incoming_wrap_only_at_boundary(
    frame: bytes,
    expected_cursor: tuple[int, int],
    expected_cols: int,
) -> None:
    """Full-row display erases and DECCOLM check incoming wraps once per span."""
    repeats = 400
    term = libvt.Terminal(rows=24, cols=80)
    with cProfile.Profile() as profile:
        term.feed(frame * repeats)

    sever_calls = sum(
        entry.callcount
        for entry in profile.getstats()
        if not isinstance(entry.code, str)
        and entry.code.co_name == "_sever_incoming_wrap"
    )
    assert sever_calls == repeats
    assert term.cols == expected_cols
    assert term.lines == ("",) * 24
    assert (term.cursor.row, term.cursor.col) == expected_cursor
    assert all(not row.wrapped for row in term.screen._rows)
    _assert_grid_invariants(term)


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
@pytest.mark.parametrize(
    ("seq", "expected_cols"),
    [(b"\x1b[?40h\x1b[?3h", 132), (b"\x1b[?40h\x1b[?3l", 80)],
    ids=["deccolm-132", "deccolm-80"],
)
def test_deccolm_severs_history_wrap_and_honors_profile(
    *,
    bytewise: bool,
    seq: bytes,
    expected_cols: int,
) -> None:
    """``DECCOLM`` clears sever scrollback wraps unless the profile keeps them."""
    stream = b"a" * 200 + seq
    for profile, expected_history_wrapped in (
        (DEFAULT_PROFILE, False),
        (GHOSTTY_PROFILE, True),
    ):
        term = libvt.Terminal(rows=2, cols=80, profile=profile)
        if bytewise:
            for byte in stream:
                term.feed(bytes((byte,)))
        else:
            term.feed(stream)
        _assert_grid_invariants(term)
        assert term.cols == expected_cols
        assert term.lines == ("", "")
        assert (term.cursor.row, term.cursor.col) == (0, 0)
        assert [r.wrapped for r in term.screen._rows] == [False, False]
        assert term.history[-1].text == "a" * 80
        assert term.history[-1].wrapped is expected_history_wrapped


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
def test_erase_display_preserves_and_severs_visible_wrap_boundaries(
    *,
    bytewise: bool,
) -> None:
    """``ED 0``, ``ED 1``, and ``ED 3`` keep surviving wraps and sever erased ones."""

    def _run(
        data: bytes,
        *,
        rows: int = 3,
        cols: int = 8,
        profile: Profile = DEFAULT_PROFILE,
    ) -> libvt.Terminal:
        term = libvt.Terminal(rows=rows, cols=cols, profile=profile)
        if bytewise:
            for byte in data:
                term.feed(bytes((byte,)))
        else:
            term.feed(data)
        _assert_grid_invariants(term)
        return term

    # ED 0 from row 1 col 0 severs surviving row 0 wrap.
    t_ed0_col0 = _run(b"abcdefghijklmnopqr\x1b[2;1H\x1b[J")
    assert t_ed0_col0.lines == ("abcdefgh", "", "")
    assert [r.wrapped for r in t_ed0_col0.screen._rows] == [False, False, False]
    assert (t_ed0_col0.cursor.row, t_ed0_col0.cursor.col) == (1, 0)

    # ED 0 from row 1 col 3 keeps row 0 -> row 1 wrap and severs row 1 -> row 2 wrap.
    t_ed0_mid = _run(b"abcdefghijklmnopqrstuv\x1b[2;4H\x1b[J")
    assert t_ed0_mid.lines == ("abcdefgh", "ijk", "")
    assert [r.wrapped for r in t_ed0_mid.screen._rows] == [True, False, False]
    assert t_ed0_mid.unwrapped_text == "abcdefghijk"
    assert (t_ed0_mid.cursor.row, t_ed0_mid.cursor.col) == (1, 3)

    # ED 0 with phantom pending wrap leaves row 0 intact but severs its wrap into row 1.
    phantom_prof = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=True))
    t_ed0_phantom = _run(
        b"abcdefghijklmnopqr\x1b[1;8HX\x1b[J",
        profile=phantom_prof,
    )
    assert t_ed0_phantom.lines == ("abcdefgX", "", "")
    assert [r.wrapped for r in t_ed0_phantom.screen._rows] == [False, False, False]
    assert (
        t_ed0_phantom.cursor.row,
        t_ed0_phantom.cursor.col,
        t_ed0_phantom.cursor.pending_wrap,
    ) == (0, 7, True)

    # ED 1 from row 1 col 2 clears row 0 and preserves row 1 -> row 2 wrap.
    t_ed1_mid = _run(b"abcdefghijklmnopqrstuv\x1b[2;3H\x1b[1J")
    assert t_ed1_mid.lines == ("", "   lmnop", "qrstuv")
    assert [r.wrapped for r in t_ed1_mid.screen._rows] == [False, True, False]
    assert (t_ed1_mid.cursor.row, t_ed1_mid.cursor.col) == (1, 2)

    # ED 1 from row 1 col 7 clears rows 0..1 completely and severs row 1 -> row 2 wrap.
    t_ed1_eol = _run(b"abcdefghijklmnopqrstuv\x1b[2;8H\x1b[1J")
    assert t_ed1_eol.lines == ("", "", "qrstuv")
    assert [r.wrapped for r in t_ed1_eol.screen._rows] == [False, False, False]
    assert (t_ed1_eol.cursor.row, t_ed1_eol.cursor.col) == (1, 7)

    # ED 1 from bottom-right clears all rows and severs the incoming history wrap.
    t_ed1_full = _run(b"abcdefghijklmnopqrstuvwxyz1234\x1b[3;8H\x1b[1J")
    assert t_ed1_full.lines == ("", "", "")
    assert [r.wrapped for r in t_ed1_full.screen._rows] == [False, False, False]
    assert [(r.text, r.wrapped) for r in t_ed1_full.history] == [("abcdefgh", False)]
    t_ed1_full.feed(b"\x1b[HFresh")
    t_ed1_full.resize(rows=3, cols=16, reflow=True)
    assert t_ed1_full.lines == ("Fresh", "", "")

    # ED 3 clears scrollback while leaving viewport rows and wraps intact.
    t_ed3 = _run(b"abcdefghijklmnopqr\x1b[3J", rows=2, cols=8)
    assert not t_ed3.history
    assert t_ed3.lines == ("ijklmnop", "qr")
    assert [r.wrapped for r in t_ed3.screen._rows] == [True, False]


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
def test_erase_display_wide_boundaries_bce_cols1_and_decsed(
    *,
    bytewise: bool,
) -> None:
    """Display erases preserve CJK boundaries, BCE, ``cols=1``, and ``DECSED``."""

    def _run(
        data: bytes,
        *,
        rows: int = 3,
        cols: int = 8,
        profile: Profile = DEFAULT_PROFILE,
    ) -> libvt.Terminal:
        term = libvt.Terminal(rows=rows, cols=cols, profile=profile)
        if bytewise:
            for byte in data:
                term.feed(bytes((byte,)))
        else:
            term.feed(data)
        _assert_grid_invariants(term)
        return term

    # CJK at cols-1 (SPACER_HEAD on row 0 -> WIDE on row 1) with ED 0 / ED 1.
    t_cjk_ed0 = _run("abcdefg界xyz\x1b[2;2H\x1b[J".encode())
    assert t_cjk_ed0.lines == ("abcdefg", " ", "")
    assert [r.wrapped for r in t_cjk_ed0.screen._rows] == [False, False, False]
    assert t_cjk_ed0[0][7].width_role is WidthRole.NARROW
    assert t_cjk_ed0[1][0].width_role is WidthRole.NARROW

    # Narrow wrap (no SPACER_HEAD) into wide cell at (1, 0..1): ED 0 / EL 0 at col 1
    # must sever row 0's wrap.
    t_narrow_wide_ed0 = _run("abcdefgh界xyz\x1b[2;2H\x1b[J".encode())
    assert t_narrow_wide_ed0.lines == ("abcdefgh", " ", "")
    assert not t_narrow_wide_ed0[0].wrapped
    assert [r.wrapped for r in t_narrow_wide_ed0.screen._rows] == [False, False, False]
    assert (t_narrow_wide_ed0.cursor.row, t_narrow_wide_ed0.cursor.col) == (1, 1)
    assert t_narrow_wide_ed0[0][7].width_role is WidthRole.NARROW
    assert t_narrow_wide_ed0[1][0].width_role is WidthRole.NARROW

    t_narrow_wide_el0 = _run("abcdefgh界xyz\x1b[2;2H\x1b[K".encode())
    assert t_narrow_wide_el0.lines == ("abcdefgh", " ", "")
    assert not t_narrow_wide_el0[0].wrapped
    assert [r.wrapped for r in t_narrow_wide_el0.screen._rows] == [False, False, False]
    assert (t_narrow_wide_el0.cursor.row, t_narrow_wide_el0.cursor.col) == (1, 1)
    assert t_narrow_wide_el0[0][7].width_role is WidthRole.NARROW
    assert t_narrow_wide_el0[1][0].width_role is WidthRole.NARROW

    t_cjk_ed1_r0 = _run("abcdefg界xyz\x1b[1;8H\x1b[1J".encode())
    assert t_cjk_ed1_r0.lines == ("", "  xyz", "")
    assert [r.wrapped for r in t_cjk_ed1_r0.screen._rows] == [False, False, False]
    assert t_cjk_ed1_r0[1][0].width_role is WidthRole.NARROW

    t_cjk_ed1_r1 = _run("abcdefg界xyz\x1b[2;1H\x1b[1J".encode())
    assert t_cjk_ed1_r1.lines == ("", "  xyz", "")
    assert [r.wrapped for r in t_cjk_ed1_r1.screen._rows] == [False, False, False]

    # Selective DECSED 0 / 1 / 2 keep protected cells and incoming wrap links.
    prot_wide_stream = '\x1b[1"qabc\x1b[0"qdefg\x1b[1"q界\x1b[0"qijklmnop'
    for seq, expected_row1_wrapped in (
        (b"\x1b[1;1H\x1b[?0J", False),
        (b"\x1b[3;4H\x1b[?1J", True),
        (b"\x1b[3;8H\x1b[?1J", False),
        (b"\x1b[?2J", False),
    ):
        t_sel = _run(prot_wide_stream.encode() + seq)
        assert t_sel[0].text == "abc"
        assert t_sel[0].wrapped
        assert t_sel[1].text == "界"
        assert t_sel[1][0].text == "界"
        assert t_sel[1][0].protected
        assert t_sel[1][1].width_role is WidthRole.SPACER_TAIL
        assert t_sel[1][2].text == " "
        assert t_sel[1].wrapped is expected_row1_wrapped
        assert t_sel[2].text == ""

    # Selective DECSED severs a protected predecessor's wrap when row 1 is erasable.
    prot_prev_stream = '\x1b[1"qabcdefgh\x1b[0"qijklmnop'
    for seq in (
        b"\x1b[1;1H\x1b[?0J",
        b"\x1b[2;8H\x1b[?1J",
        b"\x1b[3;4H\x1b[?1J",
        b"\x1b[?2J",
    ):
        t_sel_prev = _run(prot_prev_stream.encode() + seq)
        assert t_sel_prev.lines == ("abcdefgh", "", "")
        assert not t_sel_prev[0].wrapped
        assert [r.wrapped for r in t_sel_prev.screen._rows] == [False, False, False]

    # BCE on ED 2, ED 0, and ED 1 marks cleared full rows used==cols, text_used==0.
    t_bce = _run(b"abcdef\r\nghijkl\r\nmnopqr\x1b[41m\x1b[2J")
    assert t_bce.lines == ("", "", "")
    for row_idx in range(3):
        raw_row = t_bce.screen._rows[row_idx]
        assert (raw_row.used, raw_row.text_used, raw_row.wrapped) == (8, 0, False)
        assert all(t_bce[row_idx][c].style.bg is AnsiColor.RED for c in range(8))

    t_bce_ed0 = _run(b"abcdef\r\nghijkl\r\nmnopqr\x1b[42m\x1b[2;3H\x1b[0J")
    assert t_bce_ed0.lines == ("abcdef", "gh", "")
    assert (
        t_bce_ed0.screen._rows[2].used,
        t_bce_ed0.screen._rows[2].text_used,
        t_bce_ed0.screen._rows[2].wrapped,
    ) == (8, 0, False)
    assert all(t_bce_ed0[2][c].style.bg is AnsiColor.GREEN for c in range(8))

    t_bce_ed1 = _run(b"abcdef\r\nghijkl\r\nmnopqr\x1b[43m\x1b[2;3H\x1b[1J")
    assert t_bce_ed1.lines == ("", "   jkl", "mnopqr")
    assert (
        t_bce_ed1.screen._rows[0].used,
        t_bce_ed1.screen._rows[0].text_used,
        t_bce_ed1.screen._rows[0].wrapped,
    ) == (8, 0, False)
    assert all(t_bce_ed1[0][c].style.bg is AnsiColor.YELLOW for c in range(8))
    assert all(t_bce_ed1[1][c].style.bg is AnsiColor.YELLOW for c in range(3))
    assert all(t_bce_ed1[1][c].style.bg is None for c in range(3, 8))

    # One-column geometry across ED 0, ED 1, ED 2, and phantom pending wrap.
    t_c1_ed0 = _run(b"ABCD\x1b[2;1H\x1b[J", rows=3, cols=1)
    assert t_c1_ed0.lines == ("B", "", "")
    assert t_c1_ed0.history[-1].wrapped
    assert [r.wrapped for r in t_c1_ed0.screen._rows] == [False, False, False]

    t_c1_ed1 = _run(b"ABCD\x1b[2;1H\x1b[1J", rows=3, cols=1)
    assert t_c1_ed1.lines == ("", "", "D")
    assert not t_c1_ed1.history[-1].wrapped
    assert [r.wrapped for r in t_c1_ed1.screen._rows] == [False, False, False]

    t_c1_ed2 = _run(b"ABCD\x1b[2J", rows=3, cols=1)
    assert t_c1_ed2.lines == ("", "", "")
    assert not t_c1_ed2.history[-1].wrapped
    assert [r.wrapped for r in t_c1_ed2.screen._rows] == [False, False, False]

    phantom_prof = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=True))
    t_c1_phantom = _run(b"ABC\x1b[HB\x1b[J", rows=2, cols=1, profile=phantom_prof)
    assert t_c1_phantom.lines == ("B", "")
    assert t_c1_phantom.history[-1].wrapped
    assert [r.wrapped for r in t_c1_phantom.screen._rows] == [False, False]


@pytest.mark.parametrize(
    ("erase", "expected_cursor"),
    [
        (b"\x1b[H\x1b[J", (0, 0)),
        (b"\x1b[3;8H\x1b[1J", (2, 7)),
        (b"\x1b[2J", (2, 6)),
    ],
    ids=["ed0", "ed1", "ed2"],
)
def test_erase_display_cow_and_held_frame_isolation(
    erase: bytes,
    expected_cursor: tuple[int, int],
) -> None:
    """Full-display erases isolate prior snapshots and ``?2026`` held frames."""
    term = libvt.Terminal(rows=3, cols=8)
    term.feed(b"abcdefghijklmnopqrstuvwxyz1234")
    before_snap = term.snapshot()
    committed_token = term.sync_token()
    working_token = term.sync_token(view="working")
    before_runs: list[list[tuple[int, int, str, Color]]] = [
        [(0, 8, "ijklmnop", None)],
        [(0, 8, "qrstuvwx", None)],
        [(0, 6, "yz1234", None)],
    ]
    erased_runs: list[list[tuple[int, int, str, Color]]] = [
        [(0, 8, "        ", AnsiColor.BLUE)]
    ] * 3

    def _row_runs(
        frame: libvt.Snapshot,
    ) -> list[list[tuple[int, int, str, Color]]]:
        return [
            [(r.start_col, r.end_col, r.text, r.style.bg) for r in frame[i].runs]
            for i in range(frame.rows)
        ]

    assert before_snap.lines == ("ijklmnop", "qrstuvwx", "yz1234")
    assert (before_snap.cursor.row, before_snap.cursor.col) == (2, 6)
    assert [before_snap[i].wrapped for i in range(before_snap.rows)] == [
        True,
        True,
        False,
    ]
    assert before_snap.history[-1].wrapped
    assert _row_runs(before_snap) == before_runs

    term.feed(b"\x1b[?2026h\x1b[44m" + erase)
    # Committed frame remains frozen on the pre-hold snapshot.
    assert term.committed.lines == ("ijklmnop", "qrstuvwx", "yz1234")
    assert (term.committed.cursor.row, term.committed.cursor.col) == (2, 6)
    assert [term.committed[i].wrapped for i in range(term.committed.rows)] == [
        True,
        True,
        False,
    ]
    assert term.committed.history[-1].wrapped
    assert _row_runs(term.committed) == before_runs
    assert not term.changes_since(committed_token).has_changes

    # Working buffer reflects the erase, cursor, style spans, and delta immediately.
    live = term.snapshot()
    assert live.lines == ("", "", "")
    assert (live.cursor.row, live.cursor.col) == expected_cursor
    assert [live[i].wrapped for i in range(live.rows)] == [False, False, False]
    assert not live.history[-1].wrapped
    assert _row_runs(live) == erased_runs
    working_delta = term.changes_since(working_token, view="working")
    assert working_delta.has_changes
    assert working_delta.resync_reason is ResyncReason.EPOCH_CHANGED
    assert working_delta.dirty_rows == (0, 1, 2)
    assert working_delta.snapshot.lines == ("", "", "")
    assert (
        working_delta.snapshot.cursor.row,
        working_delta.snapshot.cursor.col,
    ) == expected_cursor
    assert [(r.text, r.wrapped) for r in working_delta.new_history] == [
        ("abcdefgh", False)
    ]

    term.feed(b"\x1b[?2026l")
    delta = term.changes_since(committed_token)
    assert delta.has_changes
    assert delta.resync_reason is ResyncReason.EPOCH_CHANGED
    assert delta.dirty_rows == (0, 1, 2)
    assert delta.snapshot.lines == ("", "", "")
    assert (delta.snapshot.cursor.row, delta.snapshot.cursor.col) == expected_cursor
    assert [(r.text, r.wrapped) for r in delta.new_history] == [("abcdefgh", False)]
    assert term.committed.lines == ("", "", "")
    assert (term.committed.cursor.row, term.committed.cursor.col) == expected_cursor
    assert [term.committed[i].wrapped for i in range(term.committed.rows)] == [
        False,
        False,
        False,
    ]
    assert not term.committed.history[-1].wrapped
    assert _row_runs(term.committed) == erased_runs

    # Earlier snapshot remains untouched (CoW isolation).
    assert before_snap.lines == ("ijklmnop", "qrstuvwx", "yz1234")
    assert (before_snap.cursor.row, before_snap.cursor.col) == (2, 6)
    assert [before_snap[i].wrapped for i in range(before_snap.rows)] == [
        True,
        True,
        False,
    ]
    assert before_snap.history[-1].wrapped
    assert _row_runs(before_snap) == before_runs


def test_reflow_keeps_blank_viewport_padding_after_a_hard_history_line() -> None:
    """A width change preserves existing bottom padding after a hard line break."""
    term = libvt.Terminal(rows=2, cols=8)
    term.feed(b"abcdefgh\r\nFresh\r\n\x1b[1;6H")
    assert term.lines == ("Fresh", "")
    assert not term.history[-1].wrapped

    term.resize(rows=2, cols=16)
    assert term.lines == ("Fresh", "")
    assert (term.cursor.row, term.cursor.col) == (0, 5)
    assert term.history[-1].text == "abcdefgh"


def test_reflow_joins_an_untouched_history_continuation() -> None:
    """Reflow still joins the viewport and history across a live soft wrap."""
    term = libvt.Terminal(rows=2, cols=8)
    term.feed(b"abcdefghijklmnopqr")
    assert term.history[-1].wrapped
    term.resize(rows=2, cols=16)
    assert term.lines == ("abcdefghijklmnop", "qr")
    assert (term.cursor.row, term.cursor.col) == (1, 2)
    assert not term.history


def test_resize_soft_wrap_join_alt_crop_and_inband_2048() -> None:
    """Primary soft wraps join on widen, alt crops, and ``?2048`` emits reply."""
    term = libvt.Terminal(rows=4, cols=10, scrollback=20, record_events=True)
    term.feed(b"\x1b[?2048h0123456789abcdefgh\r\nhard")
    assert (term[0].text, term[0].wrapped) == ("0123456789", True)

    term.resize(rows=4, cols=20)
    assert (term[0].text, term[0].wrapped, term[1].text) == (
        "0123456789abcdefgh",
        False,
        "hard",
    )
    assert term.drain_replies() == b"\x1b[48;4;20;64;160t"
    assert InBandResize(rows=4, cols=20) in term.drain_events()

    term.feed(b"\x1b[?1049h\x1b[H0123456789abcdefgh")
    term.resize(rows=4, cols=10)
    assert (term[0].text, term[0].wrapped) == ("0123456789", False)


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(
    ("active_alt", "resize_inactive"),
    [(False, False), (False, True), (True, True)],
    ids=["same-geometry", "resize-alternate", "resize-primary"],
)
def test_same_size_resize_keeps_pending_grapheme(
    split: bool, active_alt: bool, resize_inactive: bool
) -> None:
    """Keep the grapheme anchor while honoring the in-band resize mode."""
    term = libvt.Terminal(rows=2, cols=6, record_events=True)
    if active_alt:
        term.feed(b"\x1b[?1049h")
    inactive = term.screens.primary if active_alt else term.screens.alternate
    if resize_inactive:
        inactive.resize(rows=3, cols=7)
    term.feed(b"\x1b[?2048h\x1b[31me")
    accent = "\u0301".encode()
    if split:
        term.feed(accent[:1])
    before = term.committed
    term.drain_events()
    term.resize(rows=2, cols=6)
    assert (term.rows, term.cols) == (inactive.rows, inactive.cols) == (2, 6)
    term.feed(accent[1:] if split else accent)

    assert term.lines == ("e\u0301", "")
    assert term[0, 0].style.fg == AnsiColor.RED
    assert term.cursor == before.cursor
    assert before.lines == ("e", "")
    assert term.drain_replies() == b"\x1b[48;2;6;32;48t"
    assert term.drain_events() == (InBandResize(rows=2, cols=6),)

    term.resize(rows=2, cols=8)
    assert term.lines == ("e\u0301", "")
    assert term.cols == 8
    assert term.drain_replies() == b"\x1b[48;2;8;32;64t"
    assert term.drain_events() == (InBandResize(rows=2, cols=8),)


def test_resize_active_geometry_invalidates_grapheme_anchor() -> None:
    """Clear the grapheme anchor when the active grid changes geometry."""
    term = libvt.Terminal(rows=2, cols=6)
    term.feed(b"e")
    term.resize(rows=2, cols=8)
    term.feed_str("\u0301")
    assert (term.cols, term[0, 0].text, term.cursor.col) == (8, "e", 1)


def test_retained_live_row_follows_current_columns() -> None:
    """Keep full, sliced, and frozen row widths consistent after resizing."""
    term = libvt.Terminal(rows=2, cols=6)
    term.feed(b"b\x1b[31mana\x1b[0mna")
    live = term[0]
    part = live[1:5]
    tail = term.screen[0][4:6]
    frozen = term.committed[0]

    term.resize(rows=2, cols=3, reflow=False)
    assert len(live) == len(tuple(live)) == 3
    assert live == term[0]
    assert live[-1].text == "n"
    assert live.display_text == "ban"
    assert part == live[1:]
    assert (len(part), part.display_text, part[-1].text) == (2, "an", "n")
    assert [(run.start_col, run.end_col, run.style.fg) for run in part.runs] == [
        (1, 3, AnsiColor.RED),
    ]
    assert len(tail) == 0
    assert tail.display_text == ""
    with pytest.raises(IndexError):
        _ = live[3]
    with pytest.raises(IndexError):
        _ = part[-3]

    term.resize(rows=2, cols=8, reflow=False)
    assert len(live) == len(tuple(live)) == 8
    assert live.display_text == "ban     "
    assert live[7].text == " "
    assert part.display_text == "an  "
    assert tail.display_text == "  "
    assert (len(frozen), frozen.display_text) == (6, "banana")
    assert frozen[3].style.fg == AnsiColor.RED


def test_nested_region_slices_preserve_coordinates_and_styles() -> None:
    """A nested rectangle indexes cells relative to its parent crop."""
    term = libvt.Terminal(rows=3, cols=6)
    term.feed(b"A\x1b[31mBCD\x1b[0mEF\r\nghijkl\r\nmnopqr")
    frame = term.committed
    outer = frame[:, 1:5]
    inner = outer[:2, 1:-1]

    assert inner.display_lines == ("CD", "ij")
    assert inner[0, 0] == frame[0, 2]
    assert outer[-1, 1:3].display_lines == ("op",)
    assert outer[:2, -1].display_lines == ("E", "k")
    assert outer[1:2, 1:1].cols == 0
    assert outer[1:1, :].rows == 0
    assert inner.columns == inner[0].columns == range(2, 4)
    assert inner[0].full_row == frame[0]
    assert (inner[0].used, inner[0].text_used) == (2, 2)
    term.feed(b"\r\nnew")
    assert inner.display_lines == ("CD", "ij")
    with pytest.raises(ValueError, match="step=1"):
        _ = outer[:, ::2]

    term.feed(b"\x1b[44m\x1b[2K")
    background = term.screen[-1, 1:4][0]
    assert (background.used, background.text_used) == (3, 0)
    assert term.screen.profile is term.committed.profile is term.profile
    assert term.screen.is_alt == term.committed.active_is_alt


def test_row_from_live_region_clips_to_its_backing_width() -> None:
    """Keep a region's mutable row indexable after shrinking the grid."""
    term = libvt.Terminal(rows=2, cols=6)
    term.feed_str("ab界cd")
    region = term[:, :]
    row = region[0]
    tail = region[:1][0][1:]
    frozen = term.committed[:, :][0]

    term.resize(rows=2, cols=3, reflow=False)
    assert len(row) == len(tuple(row)) == len(term[0]) == 3
    assert row.display_text == "ab "
    assert row[-3].text == "a"
    assert row[2].text == row[-1].text == " "
    assert row[1:] == tail == term[0][1:]
    assert tail.display_text == "b "
    assert region[0, -1] == row[-1]
    assert region[:, -2].display_lines == ("b", " ")
    assert region.columns == row.columns == range(3)
    assert region.display_lines == ("ab ", "   ")
    dst = Screen(rows=2, cols=6)
    dst.put_text(0, 0, "XXXXXX")
    dst.blit(region)
    assert dst[0].text == "ab XXX"
    with pytest.raises(IndexError, match="col index 3 out of range for size 3"):
        _ = region[0, 3]
    with pytest.raises(IndexError):
        _ = row[3]
    with pytest.raises(IndexError):
        _ = row[-4]
    assert len(frozen) == 6
    assert frozen.display_text == "ab界cd"


def test_snapshot_region_shape_uses_frame_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading captured coordinates does not consult individual row widths."""
    term = libvt.Terminal(rows=2, cols=6)
    term.feed(b"one\r\ntwo\r\nthree")
    snapshot = term.committed

    def read_row_width(_row: _Row) -> int:
        pytest.fail("captured geometry read a backing row's width")

    with monkeypatch.context() as patch:
        patch.setattr(_Row, "cols", property(read_row_width))
        for region in (snapshot[:, :], snapshot.viewport(), snapshot.viewport(1)):
            assert region.columns == range(6)
            assert region[:, 1:4].cols == 3


@pytest.mark.parametrize("chunk_size", [0, 1])
def test_retained_live_region_and_nested_crops_track_scroll(chunk_size: int) -> None:
    """Retained live regions and nested crops follow viewport rows across scrolls."""

    def feed(term: libvt.Terminal, data: bytes) -> None:
        if chunk_size == 0:
            term.feed(data)
            return
        for idx in range(0, len(data), chunk_size):
            term.feed(data[idx : idx + chunk_size])

    # Scroll up across retained full region, direct row, and frozen snapshot.
    repro = libvt.Terminal(rows=3, cols=5)
    feed(repro, b"A\r\nB\r\nC")
    region, row, region_row, frozen = (
        repro[:],
        repro[0],
        repro[:][0],
        repro.committed[:],
    )
    feed(repro, b"\r\nD")
    assert region.lines == repro[:].lines == ("B", "C", "D")
    assert region.display_lines == repro[:].display_lines == ("B    ", "C    ", "D    ")
    assert region.text == repro[:].text == "B\nC\nD"
    assert row.text == region_row.text == "B"
    assert (repro.cursor.row, repro.cursor.col) == (2, 1)
    assert frozen.lines == ("A", "B", "C")

    # Styled rows with cropped outer region, nested live crop, scroll up/down, and blit.
    term = libvt.Terminal(rows=3, cols=6)
    feed(
        term,
        b"0\x1b[31mABCD\x1b[0m5\r\n1\x1b[1;32mEFGH\x1b[0m5\r\n2\x1b[34mIJKL\x1b[0m5",
    )
    outer = term[:, 1:5]
    outer_iter = list(outer)
    inner = outer[1:3, 1:-1]
    outer_row1 = outer[1]
    inner_row0 = inner[0]
    inner_full = inner_row0.full_row
    snap = term.committed
    frozen_outer = snap[:, 1:5]
    frozen_inner = frozen_outer[1:3, 1:-1]

    # Scroll up by 1 row with a styled new line.
    feed(term, b"\r\n3\x1b[35mMNOP\x1b[0m5")
    snap_with_hist = term.committed
    vp_offset = snap_with_hist.viewport(offset=1)
    vp_offset_crop = vp_offset[:, 1:5]
    assert len(snap_with_hist.history) == 1
    assert outer.lines == term[:, 1:5].lines == ("EFGH", "IJKL", "MNOP")
    assert [r.text for r in outer_iter] == ["EFGH", "IJKL", "MNOP"]
    assert inner.lines == term[1:3, 2:4].lines == ("JK", "NO")
    assert inner.display_lines == ("JK", "NO")
    assert outer.columns == range(1, 5)
    assert inner.columns == inner[0].columns == range(2, 4)
    assert outer_row1.text == "IJKL"
    assert outer_row1 == term[1][1:5]
    assert inner_row0.text == "JK"
    assert inner_row0 == term[1][2:4]
    assert inner_full.text == "2IJKL5"
    assert inner_full == term[1]
    assert [(r.start_col, r.end_col, r.style.fg) for r in outer[2].runs] == [
        (1, 5, AnsiColor.MAGENTA),
    ]
    assert [(r.start_col, r.end_col, r.style.fg) for r in inner[1].runs] == [
        (2, 4, AnsiColor.MAGENTA),
    ]
    assert inner[1, 0].text == "N"
    assert inner[1, 0].style.fg == AnsiColor.MAGENTA
    assert [r.text for r in reversed(inner)] == ["NO", "JK"]

    blitted = Screen(rows=3, cols=6)
    blitted.blit(outer)
    assert blitted.lines == ("EFGH", "IJKL", "MNOP")

    # Overlapping self-blit from a retained live RegionView after scrolling.
    self_term = libvt.Terminal(rows=3, cols=6)
    feed(self_term, b"ABCD12\r\nEFGH34\r\nIJKL56")
    self_src = self_term.screen[0:2, 0:4]
    feed(self_term, b"\r\nMNOP78")
    assert self_src.lines == ("EFGH", "IJKL")
    self_term.screen.blit(self_src, top=1, left=1)
    assert self_term.screen.lines == ("EFGH34", "IEFGH6", "MIJKL8")
    assert self_src.lines == ("EFGH", "IEFG")

    # Scroll down via SD (CSI 1 T) recycles bottom rows to top.
    feed(term, b"\x1b[1T")
    assert outer.lines == term[:, 1:5].lines == ("", "EFGH", "IJKL")
    assert [r.text for r in outer_iter] == ["", "EFGH", "IJKL"]
    assert inner.lines == term[1:3, 2:4].lines == ("FG", "JK")
    assert outer_row1.text == "EFGH"
    assert inner_row0.text == "FG"
    assert inner_full.text == "1EFGH5"
    assert [
        (r.start_col, r.end_col, r.style.bold, r.style.fg) for r in inner[0].runs
    ] == [(2, 4, True, AnsiColor.GREEN)]

    # Partial DECSTBM scroll region (rows 1..2) recycles inside margins.
    feed(term, b"\x1b[2;3r\x1b[1S")
    assert outer.lines == term[:, 1:5].lines == ("", "IJKL", "")
    assert inner.lines == term[1:3, 2:4].lines == ("JK", "")

    # Frozen snapshots and scrolled viewport(offset>0) stay isolated across all scrolls.
    vp0 = snap.viewport(offset=0)
    assert frozen_outer.lines == ("ABCD", "EFGH", "IJKL")
    assert frozen_inner.lines == ("FG", "JK")
    assert vp0.lines == ("0ABCD5", "1EFGH5", "2IJKL5")
    assert vp_offset.lines == ("0ABCD5", "1EFGH5", "2IJKL5")
    assert vp_offset_crop.lines == ("ABCD", "EFGH", "IJKL")
    assert vp_offset_crop[0, 0].style.fg == AnsiColor.RED
    assert vp_offset_crop[1, 0].style.bold is True
    assert vp_offset_crop[1, 0].style.fg == AnsiColor.GREEN
    assert frozen_outer[0, 0].style.fg == AnsiColor.RED
    assert frozen_inner[0, 0].style.bold is True
    assert frozen_inner[0, 0].style.fg == AnsiColor.GREEN


def test_retained_live_region_follows_reflow_and_resize_bounds() -> None:
    """Retained live regions follow reflow row replacement and clip on resize."""
    term = libvt.Terminal(rows=3, cols=6)
    term.feed(b"\x1b[32mhello world\x1b[0m\r\nnext")
    full = term[:]
    crop = term[:, 1:5]
    nested = crop[:2, 1:-1]
    bottom = term[2:3, 2:5]
    row0 = full[0]
    nested_row = nested[0]
    frozen = term.committed[:]
    frozen_nested = frozen[:, 1:5][:2, 1:-1]

    # Reflow narrower replaces every _Row in screen._rows.
    term.resize(rows=3, cols=4, reflow=True)
    assert full.rows == len(full) == 3
    assert full.cols == 4
    assert full.columns == range(4)
    assert full.lines == term[:].lines == ("o wo", "rld", "next")
    assert (
        [r.wrapped for r in full]
        == [r.wrapped for r in term[:]]
        == [
            True,
            False,
            False,
        ]
    )
    assert full.unwrapped_text == term.unwrapped_text == "o world\nnext"
    assert [(r.start_col, r.end_col, r.style.fg) for r in full[0].runs] == [
        (0, 4, AnsiColor.GREEN),
    ]
    assert crop.columns == range(1, 4)
    assert crop.lines == term[:, 1:5].lines == (" wo", "ld", "ext")
    assert crop.unwrapped_text == crop.text == " wo\nld\next"
    assert term.committed[:, 1:4].unwrapped_text == " wo\nld\next"
    assert nested.columns == range(2, 4)
    assert nested.lines == ("wo", "d")
    assert row0 == term[0]
    assert nested_row == term[0][2:4]
    assert nested_row.full_row == term[0]
    assert (term.cursor.row, term.cursor.col) == (2, 3)

    blitted = Screen(rows=3, cols=4)
    blitted.blit(full)
    assert blitted.lines == ("o wo", "rld", "next")

    # Reflow wider keeps selected rectangle bounds on the new rows.
    term.resize(rows=4, cols=10, reflow=True)
    assert full.rows == 3
    assert full.cols == 6
    assert full.columns == range(6)
    assert full.lines == term[:3, :6].lines == ("hello", "d", "next")
    assert full.display_lines == ("hello ", "d     ", "next  ")
    assert full.unwrapped_text == full.text == "hello\nd\nnext"
    assert crop.columns == range(1, 5)
    assert nested.columns == range(2, 4)

    # Non-reflow shrink below start coordinates (cols < start) clips cleanly to 0.
    term.resize(rows=1, cols=1, reflow=False)
    assert (bottom.rows, len(bottom), bottom.cols) == (0, 0, 0)
    assert (bottom.columns.start, bottom.columns.stop, bottom.columns.step) == (
        1,
        1,
        1,
    )
    assert bottom.lines == ()
    assert bottom.display_lines == ()
    assert bottom.text == ""
    assert bottom.unwrapped_text == ""
    assert list(bottom) == []
    with pytest.raises(IndexError, match="row index 0 out of range for size 0"):
        _ = bottom[0]
    with pytest.raises(IndexError, match="row index 0 out of range for size 0"):
        _ = bottom[0, 0]
    assert (crop.rows, crop.cols) == (1, 0)
    assert (crop.columns.start, crop.columns.stop, crop.columns.step) == (1, 1, 1)
    assert (nested.rows, nested.cols) == (1, 0)
    assert (nested.columns.start, nested.columns.stop, nested.columns.step) == (
        1,
        1,
        1,
    )
    assert nested.lines == ("",)
    assert nested.display_lines == ("",)
    assert nested.unwrapped_text == ""
    with pytest.raises(IndexError, match="col index 0 out of range for size 0"):
        _ = nested[0, 0]

    # Growing back restores selected coordinates on both outer and nested live crops.
    term.resize(rows=4, cols=6, reflow=False)
    term.feed(b"\x1b[1;1Habcdef\r\nABCDEF\r\n012345")
    assert (bottom.rows, bottom.cols, bottom.columns) == (1, 3, range(2, 5))
    assert bottom.lines == ("234",)
    assert bottom[0].full_row.text == "012345"
    assert (nested.rows, nested.cols, nested.columns) == (2, 2, range(2, 4))
    assert nested.lines == ("cd", "CD")
    assert nested.display_lines == ("cd", "CD")
    assert nested[0].full_row.text == "abcdef"
    assert nested[1].full_row.text == "ABCDEF"
    assert (crop.rows, crop.cols, crop.columns) == (3, 4, range(1, 5))
    assert crop.lines == ("bcde", "BCDE", "1234")

    # Frozen captures preserve original 6-col pre-reflow state.
    assert (frozen.rows, frozen.cols, frozen.columns) == (3, 6, range(6))
    assert frozen.lines == ("hello ", "world", "next")
    assert [r.wrapped for r in frozen] == [True, False, False]
    assert frozen.unwrapped_text == "hello world\nnext"
    assert frozen_nested.display_lines == ("ll", "rl")
    assert frozen[0, 0].style.fg == AnsiColor.GREEN


def test_retained_live_region_boundaries_1col_cjk_bce_alt_and_sync() -> None:
    """Live regions hold invariants at 1-col, wide edge, BCE, alt-screen, and ?2026."""
    # 1-column terminal scrolling and wrapping.
    t1 = libvt.Terminal(rows=3, cols=1)
    t1.feed(b"ABC")
    reg1 = t1[:]
    frozen1 = t1.committed[:]
    t1.feed(b"D")
    assert reg1.lines == t1[:].lines == ("B", "C", "D")
    assert [r.wrapped for r in reg1] == [True, True, False]
    assert reg1.unwrapped_text == "BCD"
    assert (t1.cursor.row, t1.cursor.col, t1.cursor.pending_wrap) == (2, 0, True)
    assert frozen1.lines == ("A", "B", "C")

    # CJK wide glyph at cols - 1 (SPACER_HEAD) split across UTF-8 byte boundaries.
    t_cjk = libvt.Terminal(rows=3, cols=5)
    cjk_payload = "abcd日\r\nXY".encode()
    for idx in range(len(cjk_payload)):
        t_cjk.feed(cjk_payload[idx : idx + 1])
    full_cjk = t_cjk[:]
    right_cjk = t_cjk[:, 3:5]
    frozen_cjk = t_cjk.committed[:]
    assert frozen_cjk[0, 4].width_role == WidthRole.SPACER_HEAD
    assert frozen_cjk[0].wrapped is True
    t_cjk.feed("\r\nZ本".encode())
    assert full_cjk.lines == t_cjk[:].lines == ("日", "XY", "Z本")
    assert full_cjk.display_lines == ("日   ", "XY   ", "Z本  ")
    assert right_cjk.display_lines == t_cjk[:, 3:5].display_lines == ("  ", "  ", "  ")
    assert full_cjk[2, 1].text == "本"
    assert frozen_cjk.lines == ("abcd", "日", "XY")
    assert frozen_cjk.unwrapped_text == "abcd日\nXY"
    assert frozen_cjk[0, 4].width_role == WidthRole.SPACER_HEAD

    # Wide CJK glyphs straddling live crop edges (SPACER_TAIL at start, WIDE at stop).
    t_edge = libvt.Terminal(rows=2, cols=6)
    t_edge.feed("a日本b\r\nx漢y字".encode())
    mid_edge = t_edge[:, 2:4]
    frozen_edge = t_edge.committed[:, 2:4]
    assert mid_edge.display_lines == ("  ", " y")
    assert mid_edge[0, 0].width_role == WidthRole.SPACER_TAIL
    assert mid_edge[0, 1].width_role == WidthRole.WIDE
    assert mid_edge[0, 1].text == "本"
    t_edge.feed("\r\n漢a本b".encode())
    assert mid_edge.display_lines == t_edge[:, 2:4].display_lines == (" y", "a ")
    assert mid_edge[0, 0].width_role == WidthRole.SPACER_TAIL
    assert mid_edge[0, 1].text == "y"
    assert mid_edge[1, 0].text == "a"
    assert mid_edge[1, 1].width_role == WidthRole.WIDE
    assert frozen_edge.display_lines == ("  ", " y")

    # Combining grapheme clusters (e\u0301) and ZWJ emoji under ?2027h across scrolls.
    t_graph = libvt.Terminal(rows=2, cols=6)
    t_graph.feed(b"\x1b[?2027h" + "ae\u0301👩‍💻z\r\n012345".encode())
    g_crop = t_graph[:, 1:4]
    g_split = t_graph[:, 3:5]
    g_frozen = t_graph.committed[:, 1:4]
    assert g_crop[0, 0].text == "e\u0301"
    assert g_crop[0, 1].text == "👩‍💻"
    assert g_crop[0, 1].width == 2
    assert g_split.display_lines == (" z", "34")
    t_graph.feed("\r\nX👩‍💻e\u0301Y".encode())
    assert g_crop[1, 0].text == "👩‍💻"
    assert g_crop[1, 1].width_role == WidthRole.SPACER_TAIL
    assert g_crop[1, 2].text == "e\u0301"
    assert g_crop[1].text == "👩‍💻e\u0301"
    assert g_crop[1].display_text == "👩‍💻e\u0301"
    assert g_split[1].display_text == "e\u0301Y"
    t_graph.feed("\r\nabc👩‍💻".encode())
    assert g_crop[1].display_text == "bc "
    assert g_crop[1, 2].text == "👩‍💻"
    assert g_split[1].display_text == "👩‍💻"
    assert g_frozen[0, 0].text == "e\u0301"
    assert g_frozen[0, 1].text == "👩‍💻"

    # BCE styled blank rows (used > 0, text_used == 0) scrolled through a live crop.
    t_bce = libvt.Terminal(rows=3, cols=5)
    t_bce.feed(b"\x1b[44m\x1b[2KA\r\n\x1b[42m\x1b[2KB\r\n\x1b[41m\x1b[2K")
    bce_crop = t_bce[:, 1:4]
    bce_row2 = bce_crop[2]
    bce_frozen = t_bce.committed[:, 1:4]
    t_bce.feed(b"\r\n\x1b[45m\x1b[2K")
    assert (bce_crop[1].used, bce_crop[1].text_used) == (3, 0)
    assert (bce_crop[2].used, bce_crop[2].text_used) == (3, 0)
    assert bce_crop[1].runs[0].style.bg == AnsiColor.RED
    assert bce_crop[2].runs[0].style.bg == AnsiColor.MAGENTA
    assert (bce_row2.used, bce_row2.text_used) == (3, 0)
    assert bce_row2.runs[0].style.bg == AnsiColor.MAGENTA
    assert bce_frozen[2].runs[0].style.bg == AnsiColor.RED

    # Synchronized output (?2026): live region tracks working screen; committed holds.
    t_sync = libvt.Terminal(rows=3, cols=5)
    t_sync.feed(b"A\r\nB\r\nC")
    live_sync = t_sync[:]
    held_frozen = t_sync.committed[:]
    t_sync.feed(b"\x1b[?2026h\r\nD")
    assert (
        live_sync.lines
        == t_sync[:].lines
        == t_sync.snapshot()[:].lines
        == (
            "B",
            "C",
            "D",
        )
    )
    assert t_sync.committed[:].lines == ("A", "B", "C")
    assert held_frozen.lines == ("A", "B", "C")
    t_sync.feed(b"\r\nE\x1b[?2026l")
    assert live_sync.lines == t_sync.committed[:].lines == ("C", "D", "E")
    assert held_frozen.lines == ("A", "B", "C")

    # Alternate screen (?1049h / ?1049l): primary and alt regions track own Screen.
    t_alt = libvt.Terminal(rows=2, cols=5)
    t_alt.feed(b"P1\r\nP2")
    prim_reg = t_alt[:]
    t_alt.feed(b"\x1b[?1049hA1\r\nA2")
    alt_reg = t_alt[:]
    t_alt.feed(b"\r\nA3")
    alt_frozen = t_alt.committed[:]
    assert alt_reg.lines == t_alt[:].lines == ("A2", "A3")
    assert prim_reg.lines == ("P1", "P2")
    t_alt.feed(b"\x1b[?1049l\r\nP3")
    assert prim_reg.lines == t_alt[:].lines == ("P2", "P3")
    assert alt_reg.lines == t_alt.screens.alternate[:].lines == ("", "")
    assert alt_frozen.lines == ("A2", "A3")


def test_live_region_inverted_slices_validation_and_row_shrink_recovery() -> None:
    """Empty slices, constructor validation, and vertically shrunk live rows."""
    term = libvt.Terminal(rows=3, cols=6)
    term.feed(b"0AAAAA\r\n1BBBBB\r\n2CCCCC")

    # Inverted empty slices produce canonical empty ranges across shrink & grow-back.
    inv_rows = term[3:1, :]
    inv_cols = term[:, 5:2]
    inv_both = term[3:1, 5:2]
    frozen_inv_rows = term.committed[3:1, :]
    frozen_inv_cols = term.committed[:, 5:2]

    assert (inv_rows.rows, len(inv_rows), inv_rows.cols, inv_rows.columns) == (
        0,
        0,
        6,
        range(6),
    )
    assert inv_rows.lines == ()
    assert inv_rows.text == ""
    assert inv_rows.unwrapped_text == ""
    assert list(inv_rows) == []

    assert (inv_cols.rows, len(inv_cols), inv_cols.cols) == (3, 3, 0)
    assert (inv_cols.columns.start, inv_cols.columns.stop, inv_cols.columns.step) == (
        5,
        5,
        1,
    )
    assert inv_cols.lines == ("", "", "")
    assert inv_cols.display_lines == ("", "", "")
    assert inv_cols.text == ""
    assert inv_cols.unwrapped_text == ""
    assert [len(r) for r in inv_cols] == [0, 0, 0]
    assert [(r.columns.start, r.columns.stop, r.columns.step) for r in inv_cols] == [
        (5, 5, 1),
    ] * 3

    assert (inv_both.rows, inv_both.cols) == (0, 0)
    assert (inv_both.columns.start, inv_both.columns.stop, inv_both.columns.step) == (
        5,
        5,
        1,
    )
    assert list(inv_both) == []
    assert (frozen_inv_rows.rows, frozen_inv_rows.cols) == (0, 6)
    assert (frozen_inv_cols.rows, frozen_inv_cols.cols) == (3, 0)
    assert (
        frozen_inv_cols.columns.start,
        frozen_inv_cols.columns.stop,
        frozen_inv_cols.columns.step,
    ) == (5, 5, 1)

    term.resize(rows=1, cols=2, reflow=False)
    assert (inv_rows.rows, inv_rows.cols, inv_rows.columns) == (0, 2, range(2))
    assert list(inv_rows) == []
    assert inv_rows.unwrapped_text == ""
    assert (inv_cols.rows, inv_cols.cols) == (1, 0)
    assert (inv_cols.columns.start, inv_cols.columns.stop, inv_cols.columns.step) == (
        2,
        2,
        1,
    )
    assert inv_cols.display_lines == ("",)
    assert [(r.columns.start, r.columns.stop, r.columns.step) for r in inv_cols] == [
        (2, 2, 1),
    ]
    assert (inv_both.rows, inv_both.cols) == (0, 0)
    assert (inv_both.columns.start, inv_both.columns.stop, inv_both.columns.step) == (
        2,
        2,
        1,
    )

    term.resize(rows=4, cols=6, reflow=False)
    assert (inv_rows.rows, inv_rows.cols, inv_rows.columns) == (0, 6, range(6))
    assert list(inv_rows) == []
    assert (inv_cols.rows, inv_cols.cols) == (3, 0)
    assert (inv_cols.columns.start, inv_cols.columns.stop, inv_cols.columns.step) == (
        5,
        5,
        1,
    )
    assert inv_cols.unwrapped_text == ""
    assert (inv_both.rows, inv_both.cols) == (0, 0)
    assert (inv_both.columns.start, inv_both.columns.stop, inv_both.columns.step) == (
        5,
        5,
        1,
    )

    # RegionView, RowView, and slice_grid constructor validation.
    with pytest.raises(ValueError, match="step=1"):
        RegionView((), range(0, 4, 2))
    with pytest.raises(ValueError, match="step=1"):
        RegionView((), range(4), screen=term.screen, row_range=range(0, 2, 2))
    with pytest.raises(ValueError, match="non-negative"):
        RegionView((), range(-1, 2))
    with pytest.raises(ValueError, match="non-negative"):
        RegionView((), range(-1))
    with pytest.raises(ValueError, match="non-negative"):
        RegionView((), range(2), screen=term.screen, row_range=range(-1, 1))
    with pytest.raises(ValueError, match="non-negative"):
        RegionView((), range(2), screen=term.screen, row_range=range(1, -1))
    with pytest.raises(ValueError, match="live=False"):
        RegionView((), range(2), screen=term.screen, live=False)
    with pytest.raises(ValueError, match="live=True"):
        RegionView((), range(2), live=True)
    with pytest.raises(ValueError, match="row_range"):
        RegionView((), range(2), row_range=range(1))
    for key in (slice(None), 0, (0, 0)):
        with pytest.raises(ValueError, match="live=False"):
            slice_grid(
                term.screen._rows, term.cols, key, screen=term.screen, live=False
            )
        with pytest.raises(ValueError, match="live=True"):
            slice_grid(term.committed._rows, term.cols, key, live=True)
        with pytest.raises(ValueError, match="row_range"):
            slice_grid(
                term.committed._rows,
                term.cols,
                key,
                row_range=range(len(term.committed._rows)),
            )
    with pytest.raises(ValueError, match="step=1"):
        slice_grid(term.committed._rows, term.cols, (0, 0), columns=range(0, 4, 2))
    with pytest.raises(ValueError, match="non-negative"):
        slice_grid(term.committed._rows, term.cols, (0, 0), columns=range(-1, 2))
    with pytest.raises(ValueError, match="step=1"):
        slice_grid(
            term.screen._rows[:2],
            term.cols,
            (0, 0),
            screen=term.screen,
            row_range=range(0, 4, 2),
        )
    with pytest.raises(ValueError, match="non-negative"):
        slice_grid(
            term.screen._rows[:2],
            term.cols,
            (0, 0),
            screen=term.screen,
            row_range=range(-1, 1),
        )
    with pytest.raises(ValueError, match="row_range length"):
        slice_grid(
            term.screen._rows,
            term.cols,
            (0, 0),
            screen=term.screen,
            row_range=range(1, 2),
        )
    with pytest.raises(ValueError, match="row_range length"):
        slice_grid(
            term.screen._rows,
            term.cols,
            2,
            screen=term.screen,
            row_range=range(1, 2),
        )
    with pytest.raises(ValueError, match="row_range length"):
        slice_grid(
            (),
            term.cols,
            slice(None),
            screen=term.screen,
            row_range=range(1, 3),
        )
    with pytest.raises(ValueError, match="row_idx"):
        RowView(term.screen._rows[0], screen=term.screen, row_idx=-1)
    with pytest.raises(ValueError, match="step=1"):
        RowView(term.screen._rows[0], range(0, 4, 2))
    with pytest.raises(ValueError, match="non-negative"):
        RowView(term.screen._rows[0], range(-1, 2))

    default_live = RegionView((), range(4), screen=term.screen)
    assert (default_live.rows, default_live.cols) == (4, 4)
    canon_empty = RegionView((), range(4, 1), screen=term.screen, row_range=range(3, 1))
    assert (canon_empty.rows, canon_empty.cols) == (0, 0)
    assert (
        canon_empty.columns.start,
        canon_empty.columns.stop,
        canon_empty.columns.step,
    ) == (4, 4, 1)
    frozen_canon_region = RegionView((), range(4, 1))
    assert (
        frozen_canon_region.columns.start,
        frozen_canon_region.columns.stop,
        frozen_canon_region.columns.step,
    ) == (4, 4, 1)
    frozen_canon_row = RowView(term.committed._rows[0], range(4, 1))
    assert (
        frozen_canon_row.columns.start,
        frozen_canon_row.columns.stop,
        frozen_canon_row.columns.step,
    ) == (4, 4, 1)
    empty_col_region = RegionView(term.committed._rows, range(0), parent_cols=0)
    assert empty_col_region.unwrapped_text == ""

    # Retained live RowView across vertical shrink -> scroll -> grow-back never aliases
    # a recycled _Row moved into screen._rows[0].
    rt = libvt.Terminal(rows=3, cols=6)
    rt.feed(b"0AAAAA\r\n1BBBBB\r\n2CCCCC")
    row2 = rt[2]
    row2_crop = rt[:, 1:5][2]
    row2_iter = list(rt[:, 1:5])[2]
    row2_full = row2_crop.full_row

    # Three scrolls rotate the original _Row back to row 2 (the cursor row), so
    # shrinking to 1 row moves that exact _Row into screen._rows[0].
    rt.feed(b"\r\n3DDDDD\r\n4EEEEE\r\n5FFFFF")
    assert row2.text == "5FFFFF"
    assert row2_crop.text == "FFFF"
    assert row2_iter.text == "FFFF"

    # Shrink first to exact boundary rows=2 (row_idx == len(rows)), then rows=1.
    rt.resize(rows=2, cols=6, reflow=False)
    assert row2.text == ""
    assert len(row2) == 0
    rt.resize(rows=1, cols=6, reflow=False)
    rt.feed(b"\r\x1b[2K\x1b[31mZ99999\x1b[0m")
    assert rt[0].text == "Z99999"

    for rv in (row2, row2_crop, row2_iter, row2_full):
        assert rv.text == ""
        assert rv.display_text == ""
        assert list(rv) == []
        assert rv.runs == ()
        assert (rv.columns.start, rv.columns.stop, rv.columns.step) == (0, 0, 1)
        assert rv.used == 0
        assert rv.text_used == 0
        assert rv.wrapped is False
        assert len(rv) == 0
        assert len(rv.full_row) == 0
        assert rv.full_row.text == ""
        with pytest.raises(IndexError, match="col index 0 out of range for size 0"):
            _ = rv[0]
        sub = rv[0:2]
        assert len(sub) == 0
        assert sub.text == ""
    assert row2 == row2_crop

    # Scroll while shrunk, then grow back to 3 rows: live RowViews resume row 2.
    rt.feed(b"\r\nY88888")
    rt.resize(rows=3, cols=6, reflow=False)
    rt.feed(b"\x1b[3;1H\x1b[32mG12345\x1b[0m")
    assert row2.text == "G12345"
    assert row2.display_text == "G12345"
    assert [c.text for c in row2] == list("G12345")
    assert row2.columns == range(6)
    assert (row2.used, row2.text_used) == (6, 6)
    assert [(r.start_col, r.end_col, r.text, r.style.fg) for r in row2.runs] == [
        (0, 6, "G12345", AnsiColor.GREEN),
    ]
    assert row2[0].text == "G"
    assert row2_crop.text == "1234"
    assert row2_crop.display_text == "1234"
    assert row2_crop.columns == range(1, 5)
    assert (row2_crop.used, row2_crop.text_used) == (4, 4)
    assert row2_crop.full_row.text == "G12345"
    assert row2_iter.text == "1234"
    assert row2_full.text == "G12345"


def test_row_wide_healing_decslrm_scroll_and_rle_history() -> None:
    """``SPACER_HEAD`` heals on edit, ``DECSLRM`` scrolls, and ``FrozenRow`` packs."""
    narrow_term = libvt.Terminal(rows=3, cols=4)
    narrow_term.feed("abc❤️".encode())
    assert narrow_term[0, 3].width_role == WidthRole.SPACER_HEAD
    narrow_term.feed(b"\x1b[2;1HZ")
    assert (narrow_term[0, 3].width_role, narrow_term[0].wrapped) == (
        WidthRole.NARROW,
        False,
    )
    assert (narrow_term[1, 0].text, narrow_term[1, 1].width_role) == (
        "Z",
        WidthRole.NARROW,
    )

    w2w = libvt.Terminal(rows=3, cols=4)
    w2w.feed_str("abc❤️\x1b[2;1H日")
    assert (w2w[0, 3].width_role, w2w[0].wrapped, w2w[1, 0].text) == (
        WidthRole.NARROW,
        False,
        "日",
    )

    # DECSLRM horizontal margin scroll_up / scroll_down + partial ECH text_used trim.
    scr_up = libvt.Terminal(rows=2, cols=6)
    scr_up.feed(b"\r\nCD\x1b[?69h\x1b[1;2s\x1b[1;1H\x1b[S")
    assert scr_up[0].text == "CD"

    scr_dn = libvt.Terminal(rows=2, cols=6)
    scr_dn.feed(b"AB\x1b[?69h\x1b[1;2s\x1b[1;1H\x1b[T")
    assert scr_dn[1].text == "AB"

    ech_t = libvt.Terminal(rows=2, cols=10)
    ech_t.feed(b"ABCD\x1b[3G\x1b[2X")
    assert ech_t[0].text == "AB"

    # Explicit spaces survive EL 0; RowView stays anchored; FrozenRow.used stays tight.
    term = libvt.Terminal(rows=3, cols=8, scrollback=20)
    term.feed(b"   \x1b[K")
    assert term.screen._rows[0].used == 3

    term.reset()
    term.feed("日本語\x1b[1;2H\x1b[1@".encode())
    _assert_grid_invariants(term)
    term.reset()
    term.feed("日本語\x1b[1;2H\x1b[2P".encode())
    _assert_grid_invariants(term)

    fr_t = libvt.Terminal(rows=2, cols=80, scrollback=8)
    top_view = fr_t[0]
    fr_t.feed(b"\x1b[31mA\x1b[0m\r\nB\r\nC")
    assert fr_t._screens.primary._history[0].used == 1
    assert top_view.text == "B"
    assert len(fr_t.history[0].runs) >= 1


def test_frozen_row_combining_wide_bce_and_256_block_cow_history() -> None:
    """``_Row.freeze()`` retains wide+combining+BCE cells and ``O(1)`` CoW history."""
    term = libvt.Terminal(rows=2, cols=8, scrollback=10)
    term.feed("e\u0301中\x1b[44m\x1b[K\r\n❤\ufe0f🇯🇵👋🏻Z\r\nv0\r\nv1".encode())
    snap = term.snapshot()
    assert isinstance(snap.history, collections.abc.Sequence)
    assert isinstance(term.history, collections.abc.Sequence)
    assert not isinstance(snap.history, tuple)

    h0 = snap.history[0]
    assert h0.text == "e\u0301中"
    assert (h0[0].text, h0[1].text, h0[1].width_role, h0[2].width_role) == (
        "e\u0301",
        "中",
        WidthRole.WIDE,
        WidthRole.SPACER_TAIL,
    )
    assert [r.text for r in h0.runs] == ["e\u0301中", "     "]
    assert h0.runs[1].style.bg == AnsiColor.BLUE
    assert (h0.runs[1].start_col, h0.runs[1].end_col) == (3, 8)

    h1 = snap.history[1]
    assert (h1[0].text, h1[2].text, h1[4].text, h1[6].text) == (
        "❤\ufe0f",
        "🇯🇵",
        "👋🏻",
        "Z",
    )

    bce_term = libvt.Terminal(rows=2, cols=8, scrollback=10)
    bce_term.feed("中\x1b[44m\x1b[K\r\n\n\n".encode())
    bce_runs = bce_term.snapshot().history[0].runs
    assert [(r.start_col, r.end_col, r.text, r.style.bg) for r in bce_runs] == [
        (0, 2, "中", None),
        (2, 8, "      ", AnsiColor.BLUE),
    ]

    ech_el = libvt.Terminal(rows=2, cols=10, scrollback=4)
    ech_el.feed(b"\x1b[41mAB\x1b[K\x1b[0m\x1b[3G\x1b[5X\x1b[8G\x1b[K\r\n\n\n")
    assert ech_el.snapshot().history[0]._row.used == 2
    assert [r.text for r in ech_el.snapshot().history[0].runs] == ["AB"]

    declrmm_sp = libvt.Terminal(rows=3, cols=6, scrollback=10)
    declrmm_sp.feed(
        b"\r\nA  \x1b[?69h\x1b[1;4s\x1b[1;1H\x1b[S\x1b[?69l\x1b[3;1H\r\n\r\n\r\n"
    )
    assert declrmm_sp.history[0].text == "A  "
    assert [r.text for r in declrmm_sp.history[0].runs] == ["A  "]
    declrmm_sp.resize(rows=3, cols=8)
    assert declrmm_sp.history[0].text == "A  "

    deep = libvt.Terminal(rows=2, cols=16, scrollback=50_000)
    deep.feed(b"".join(f"line-{i:05d}\r\n".encode() for i in range(50_002)))
    assert len(deep.history) == 50_000
    assert (deep.history[0].text, deep.history[-1].text) == (
        "line-00001",
        "line-50000",
    )
    assert deep.history[0] == deep.history[0]
    assert deep.history[255] in deep.history
    assert deep.history.index(deep.history[257]) == 257
    assert deep.history.count(deep.history[257]) == 1
    assert [r.text for r in deep.history[254:258]] == [
        "line-00255",
        "line-00256",
        "line-00257",
        "line-00258",
    ]
    assert [r.text for r in deep.history[-3:][::-1]] == [
        "line-50000",
        "line-49999",
        "line-49998",
    ]
    assert next(reversed(deep.history)).text == "line-50000"

    slow_budget = (
        5.0
        if (sys.gettrace() is not None or "__pypy__" in sys.builtin_module_names)
        else 0.5
    )
    snap_a = deep.snapshot()
    tok = deep.sync_token()
    t0 = time.perf_counter()
    for step in range(50):
        deep.feed(f"tail-{step:02d}\r\n".encode())
        s_deep = deep.snapshot()
        delta = deep.changes_since(tok)
        tok = delta.token
        assert delta.full_resync is False
        assert len(delta.new_history) == 1
        assert s_deep.history[-1].text == (
            "line-50001" if step == 0 else f"tail-{step - 1:02d}"
        )
    assert time.perf_counter() - t0 < slow_budget
    snap_b = deep.snapshot()
    assert snap_a._history.blocks[1] is snap_b._history.blocks[1]

    unwrapped_fr = deep._screens.primary._history[10]
    t_rz = time.perf_counter()
    deep.resize(rows=2, cols=20)
    assert time.perf_counter() - t_rz < slow_budget
    assert deep._screens.primary._history[10].text == unwrapped_fr.text
    assert deep._screens.primary._history[10].runs is unwrapped_fr.runs

    snap_rz = deep.snapshot()
    first_abs = snap_rz.evicted_total
    assert len(snap_rz.at_abs(first_abs)) == 20
    assert snap_rz.at_abs(first_abs) == snap_rz.history[0]
    assert snap_rz.at_abs(first_abs) in snap_rz.history
    assert snap_rz.history != snap_b.history

    t_20 = libvt.Terminal(rows=2, cols=20, scrollback=10)
    t_10 = libvt.Terminal(rows=2, cols=10, scrollback=10)
    for t_eq in (t_20, t_10):
        t_eq.feed(b"hello\r\nrow1\r\nrow2")
    t_10.resize(rows=2, cols=20)
    assert t_10.snapshot().history == t_20.snapshot().history

    t_nr = libvt.Terminal(rows=2, cols=6, scrollback=10)
    t_nr.feed_str("aaa中\r\nx\r\ny")
    t_nr.resize(rows=2, cols=4, reflow=False)
    nr_snap = t_nr.snapshot()
    assert nr_snap.history[0].text == "aaa中"
    assert nr_snap.history[0][3].width_role == WidthRole.WIDE
    assert nr_snap.history[0][4].width_role == WidthRole.SPACER_TAIL
    assert nr_snap.at_abs(0) == nr_snap.history[0]
    assert nr_snap.at_abs(0) in nr_snap.history
    assert nr_snap.history.index(nr_snap.at_abs(0)) == 0


def test_seeded_grid_and_reflow_invariants() -> None:
    """Seeded property fuzzing preserves wide-spacer and cursor bounds."""
    rng = random.Random(20261121)
    tokens: tuple[bytes, ...] = (
        b"abc",
        "日本".encode(),
        "🧑‍🌾".encode(),
        "🇯🇵".encode(),
        "❤\ufe0f".encode(),
        "a\u0301".encode(),
        b"\r",
        b"\n",
        b"\x08",
        b"\t",
        b"\x1b[A",
        b"\x1b[B",
        b"\x1b[C",
        b"\x1b[D",
        b"\x1b[2@",
        b"\x1b[2P",
        b"\x1b[2X",
        b"\x1b[K",
        b"\x1b[1K",
        b"\x1b[J",
        b"\x1b[L",
        b"\x1b[M",
        b"\x1b[2;5r",
        b"\x1b[r",
        b"\x1b[?69h\x1b[2;7s",
        b"\x1b[?69l",
        b"\x1b[?1049h",
        b"\x1b[?1049l",
    )

    for trial in range(80):
        term = libvt.Terminal(
            rows=rng.choice((4, 6, 8)),
            cols=rng.choice((6, 8, 12)),
            scrollback=30,
        )
        stream = b"".join(rng.choice(tokens) for _ in range(28))
        idx = 0
        while idx < len(stream):
            step = rng.randint(1, 11)
            term.feed(stream[idx : idx + step])
            idx += step
        _assert_grid_invariants(term)
        if trial % 4 == 0:
            term.resize(rows=rng.choice((3, 6, 9)), cols=rng.choice((5, 8, 14)))
            _assert_grid_invariants(term)


def test_decslrm_partial_scroll_preserves_interior_wide_glyphs() -> None:
    """``DECSLRM`` partial scroll keeps wide glyphs wholly inside ``[left, right]``."""
    term = libvt.Terminal(rows=3, cols=8)
    # Row 0: wide pairs straddling left=2 (cols 1..2) and right=5 (cols 5..6)
    # Row 1: wide pairs wholly inside [2..5] at (2, 3) and (4, 5)
    term.feed_str("A漢BB中C\r\n..日本ZZ")
    term.feed(b"\x1b[?69h\x1b[3;6s\x1b[1;3H\x1b[S")
    _assert_grid_invariants(term)
    assert term.lines[0] == "A 日本 C"
    assert term[0, 2].text == "日"
    assert term[0, 2].width_role == WidthRole.WIDE
    assert term[0, 3].width_role == WidthRole.SPACER_TAIL
    assert term[0, 4].text == "本"
    assert term[0, 4].width_role == WidthRole.WIDE
    assert term[0, 5].width_role == WidthRole.SPACER_TAIL
    assert term.lines[1] == "..    ZZ"

    # Scroll down (SD) also preserves wide glyphs at exact left/right boundaries.
    term.feed(b"\x1b[T")
    _assert_grid_invariants(term)
    assert term.lines[0] == "A      C"
    assert term.lines[1] == "..日本ZZ"
    assert term[1, 2].width_role == WidthRole.WIDE
    assert term[1, 4].width_role == WidthRole.WIDE

    # Full-width scroll_down onto bottom row clears orphan SPACER_HEAD / wrapped.
    sd_bot = libvt.Terminal(rows=3, cols=6)
    sd_bot.feed(b"\x1b[2;1HGHIJK" + "漢".encode() + b"\x1b[1;1H\x1b[1T\x1b[3;1H\n")
    _assert_grid_invariants(sd_bot)


def test_array_q_memoryview_and_moving_gc_stability() -> None:
    """``array('Q')`` rows and ``memoryview`` slices stay intact across GC cycles."""
    term = libvt.Terminal(rows=4, cols=16, scrollback=32)
    raw = bytearray(b"\x1b[1;31malpha\x1b[0m \xe6\x97\xa5\xe6\x9c\xac\r\nbeta\r\n")
    view = memoryview(raw)
    for step in range(8):
        term.feed(view[:])
        raw[7] = ord("A") + (step % 4)
        gc.collect()
    row_q = term.screen._rows[1]._ensure_attrs()
    q_view = memoryview(row_q)
    assert q_view.format == "Q" and len(q_view) == 16
    gc.collect()
    snap_before = term.snapshot()
    gc.collect()
    term.feed(b"\x1b[2J\x1b[1;1Hcleared")
    gc.collect()
    assert snap_before[1, 0].style.fg == AnsiColor.RED
    assert snap_before.history[0].text.endswith("日本")
    assert term[0].text == "cleared"
    _assert_grid_invariants(term)


def _assert_blit_cell_invariants(
    target: Screen | libvt.Snapshot,
    *,
    allow_wrap: bool = True,
) -> None:
    rows = target._rows
    cols = target.cols
    for r_idx, row in enumerate(rows):
        if not allow_wrap:
            assert row.wrapped is False, f"row {r_idx} unexpectedly marked wrapped"
        c = 0
        while c < cols:
            rb = raw_width_bits(row.attr_at(c))
            assert rb != int(WidthRole.SPACER_HEAD), (
                f"row {r_idx} col {c} leaked SPACER_HEAD"
            )
            if rb == int(WidthRole.WIDE):
                assert c + 1 < cols, f"row {r_idx} col {c} dangling WIDE at right edge"
                next_rb = raw_width_bits(row.attr_at(c + 1))
                assert next_rb == int(WidthRole.SPACER_TAIL), (
                    f"row {r_idx} col {c} WIDE not followed by SPACER_TAIL"
                )
                assert row.char_at(c + 1) == ""
                c += 2
            else:
                assert rb == int(WidthRole.NARROW), (
                    f"row {r_idx} col {c} orphaned SPACER_TAIL"
                )
                c += 1


def test_screen_blit_wide_clipping_hyperlinks_and_invariants() -> None:
    """``Screen.blit`` heals split wide glyphs, preserves links, and scopes wraps."""
    link = Hyperlink(uri="https://libvt.git-pull.com/guide", id="g1")
    rich_style = Style(
        fg=RgbColor(10, 200, 120),
        bg=IndexedColor(236),
        bold=True,
        underline=UnderlineStyle.CURLY,
        underline_color=RgbColor(255, 80, 40),
    )

    src_term = libvt.Terminal(rows=3, cols=5, scrollback=10)
    src_term.feed(b"HIST!\r\n")
    src_term.feed("A日本".encode())
    src_term.feed("\r\nABCD漢".encode())
    src_term.feed(
        b"\x1b]8;id=g1;https://libvt.git-pull.com/guide\x1b\\"
        b"\x1b[1;4:3;38;2;10;200;120;48;5;236;58;2;255;80;40m"
        b'\x1b[1"qOK!\x1b[0"q\x1b[0m\x1b]8;;\x1b\\'
    )
    src_snap = src_term.snapshot()
    assert src_snap[1].wrapped is True
    assert src_snap[1][4].width_role == WidthRole.SPACER_HEAD

    # Blit from FrozenRow via scrolled viewport(offset=1).
    scrolled_view = src_snap.viewport(offset=1)
    dst_hist = Screen(rows=2, cols=5)
    dst_hist.blit(scrolled_view, top=0, left=0, rows=2, cols=5)
    assert dst_hist[0].text == "HIST!"
    assert dst_hist[1].text == "A日本"

    # Shrunk non-reflow RegionView where physical row buffer was narrower is safe.
    wide_term = libvt.Terminal(rows=2, cols=4)
    wide_term.feed(b"XY")
    wide_term.resize(rows=2, cols=8, reflow=False)
    shrunk_reg = wide_term.snapshot()[0:2, 0:8]
    dst_shrunk = Screen(rows=2, cols=8)
    dst_shrunk.blit(shrunk_reg)
    assert dst_shrunk[0].text == "XY"

    # Narrow sub-row blit inside a wrapped Terminal row preserves outer wrapped flag
    # and right-margin SPACER_HEAD outside the blitted column span.
    wrap_dst_term = libvt.Terminal(rows=2, cols=5)
    wrap_dst_term.feed("ABCD漢X".encode())
    assert wrap_dst_term.screen[0].wrapped is True
    assert wrap_dst_term.screen[0][4].width_role == WidthRole.SPACER_HEAD
    patch = Screen(rows=1, cols=2)
    patch.put_text(0, 0, "12")
    wrap_dst_term.screen.blit(patch, top=0, left=1, rows=1, cols=2)
    assert wrap_dst_term.screen[0].wrapped is True
    assert wrap_dst_term.screen[0][4].width_role == WidthRole.SPACER_HEAD
    assert wrap_dst_term.screen[0].text == "A12D"

    # Full-width blit clears wrapped by default and preserves when preserve_wrap=True.
    dst_preserve = Screen(rows=3, cols=5)
    dst_preserve.blit(src_snap, preserve_wrap=True)
    assert dst_preserve[1].wrapped is True
    _assert_blit_cell_invariants(dst_preserve, allow_wrap=True)

    # Clipping through source WIDE/SPACER_TAIL pairs heals both sides cleanly.
    dst = Screen(rows=4, cols=8)
    dst.put_text(0, 0, "漢字漢字")
    dst.blit(src_term.screen, top=0, left=1, src_top=0, src_left=2, rows=1, cols=2)
    _assert_blit_cell_invariants(dst, allow_wrap=False)
    assert dst[0].text == "    漢字"
    assert src_term.screen[0].text == "A日本"

    dst2 = Screen(rows=5, cols=9)
    dst2.blit(src_snap, top=1, left=2)
    snap2 = dst2.snapshot()
    _assert_blit_cell_invariants(snap2, allow_wrap=False)
    assert snap2[1].text == "  A日本"
    assert snap2[2].text == "  ABCD"
    assert snap2[3].text == "  漢OK!"
    for col_off, ch in enumerate("OK!", start=4):
        cell = snap2[3][col_off]
        assert cell.text == ch
        assert cell.style == rich_style
        assert cell.hyperlink == link
        assert cell.protected is True

    region = src_snap[0:3, 1:5]
    dst3 = Screen(rows=3, cols=5)
    dst3.blit(region, top=-1, left=1)
    assert dst3[0].text == " BCD"
    assert dst3[1].text == "  OK!"
    assert dst3[1][3].hyperlink == link
    _assert_blit_cell_invariants(dst3, allow_wrap=False)

    dst3.blit(dst3, top=1, left=1, src_top=0, src_left=1, rows=2, cols=3)
    _assert_blit_cell_invariants(dst3, allow_wrap=False)
    assert dst3[1].text == " BCD!"
    assert dst3[2].text == "  OK"

    # Explicit trailing spaces survive blit across Screen, Snapshot, and RegionView,
    # and blitting unwritten cells to the right preserves written spaces on the left.
    sp_term = libvt.Terminal(rows=1, cols=8)
    sp_term.feed(b"OK ")
    sp_snap = sp_term.snapshot()
    sp_region = sp_snap[0:1, 0:6]
    for sp_src in (sp_term.screen, sp_snap, sp_region):
        sp_dst = Screen(rows=1, cols=8)
        sp_dst.blit(sp_src)
        assert sp_dst[0].text == "OK "
        assert sp_dst.snapshot()[0].text == "OK "

    keep_left = Screen(rows=1, cols=8)
    keep_left.put_text(0, 0, "X   ")
    assert keep_left[0].text == "X   "
    keep_left.blit(Screen(rows=1, cols=1), top=0, left=6, cols=1)
    assert keep_left[0].text == "X   "

    blank_scr = Screen(rows=1, cols=2)
    blank_snap = blank_scr.snapshot()
    blank_region = blank_snap[0:1, 0:2]
    for blank_src in (blank_scr, blank_snap, blank_region):
        for dst_left, copy_cols in ((4, 1), (5, 1), (4, 2)):
            split_dst = Screen(rows=1, cols=8)
            split_dst.put_text(0, 0, "OK  界")
            split_dst.blit(blank_src, top=0, left=dst_left, cols=copy_cols)
            _assert_blit_cell_invariants(split_dst, allow_wrap=False)
            assert split_dst[0].text == "OK  "
            assert split_dst.snapshot().lines == ("OK  ",)

    with pytest.raises(TypeError, match="Snapshot, Screen, or RegionView"):
        dst3.blit("not-a-screen")  # type: ignore[arg-type]


def test_screen_put_text_sixel_cluster_and_negative_col_invariants() -> None:
    """``Screen.put_text`` handles negative ``col``, SIXEL erase, and cluster reset."""
    term = libvt.Terminal(
        rows=4,
        cols=8,
        profile=Profile(screen=ScreenBehavior(sixel_erase_policy="whole_image")),
    )
    term.feed(b"\x1bPq#0;2;100;0;0#0~~~~~~\x1b\\")
    assert len(term.screen.placements) == 1
    term.screen.put_text(0, 0, "OVER")
    assert len(term.screen.placements) == 0

    # Terminal grapheme-cluster state resets when term.screen.put_text mutates cells:
    # feeding a bare combining acute accent afterwards does not attach to old cluster.
    term2 = libvt.Terminal(rows=2, cols=6)
    term2.feed(b"e")
    term2.screen.put_text(0, 0, "Z")
    term2.feed("\u0301".encode())
    assert term2.screen[0][0].text == "Z"

    # Negative col left-clips cleanly: wide glyph straddling col 0 becomes ' ',
    # and combining marks before col 0 do not attach onto col 0's existing cell.
    scr = Screen(rows=2, cols=6)
    scr.put_text(0, 0, "ABCDEF")
    assert scr.put_text(0, -1, "日X") == 2
    assert scr[0].text == " X" + "CDEF"
    _assert_blit_cell_invariants(scr, allow_wrap=False)

    scr2 = Screen(rows=1, cols=4)
    scr2.put_text(0, 0, "ABCD")
    assert scr2.put_text(0, 3, "日") == 0
    assert scr2[0].text == "ABCD"

    frozen = scr2.snapshot(
        cursor=Cursor(row=0, col=2, visible=False),
        title="win-title",
        cwd="/workspace",
        cwd_uri="file://host/workspace",
        modes=frozenset({Mode.DECAWM, Mode.BRACKETED_PASTE}),
        active_is_alt=True,
    )
    scr2.reset()
    assert frozen[0].text == "ABCD"
    assert frozen.cwd_uri == "file://host/workspace"
    assert frozen.active_is_alt is True

    # East Asian Ambiguous characters in SAFE_NARROW_BMP_RE (like 'Ω') must take
    # the 2-column path when UnicodeBehavior(ambiguous_width=2) is active.
    amb2 = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    amb_term = libvt.Terminal(rows=1, cols=6, profile=amb2)
    amb_term.feed("ΩX".encode())
    amb_scr = Screen(rows=1, cols=6)
    assert amb_scr.put_text(0, 0, "ΩX", profile=amb2) == 3
    assert amb_scr[0][2].text == "X"
    assert amb_scr[0].display_text == amb_term.screen[0].display_text

    # protected=True marks cells protected across both fast ASCII and grapheme
    # write paths so DECSEL (CSI ? 2 K) preserves only the protected labels.
    prot_term = libvt.Terminal(rows=1, cols=8)
    prot_term.screen.put_text(0, 0, "L", protected=True)
    prot_term.screen.put_text(0, 1, "u")
    prot_term.screen.put_text(0, 2, "日", protected=True)
    prot_term.screen.put_text(0, 4, "z")
    prot_term.feed(b"\x1b[?2K")
    assert prot_term.screen[0].text == "L 日"
    assert prot_term.screen[0][0].protected is True
    assert prot_term.screen[0][2].protected is True
    assert prot_term.screen[0][1].protected is False


def test_sever_dangling_wrap_on_erase_display_erase_line_decaln_and_edit() -> None:
    """Full-row non-selective erases and row-0 wide edits sever dangling wraps."""
    # ED 2 under DEFAULT_PROFILE clears in place and severs history[-1].wrapped
    # without mutating earlier CoW snapshots (both _tail and 256-row _blocks).
    for pad_rows in (0, 255):
        term = libvt.Terminal(rows=2, cols=16, scrollback=512)
        for idx in range(pad_rows):
            term.feed(f"hist-{idx:03d}\r\n".encode())
        term.feed(b"0123456789abcdefTAIL\r\nROW1")
        pre_snap = term.snapshot()
        assert pre_snap.history[-1].text == "0123456789abcdef"
        assert pre_snap.history[-1].wrapped is True

        rep_h = list(pre_snap.history)
        rep_v = [pre_snap[i] for i in range(pre_snap.rows)]
        tok = term.sync_token(view="working")

        term.feed(b"\x1b[2J\x1b[HFresh\r\nDone")
        post_snap = term.snapshot()
        assert pre_snap.history[-1].wrapped is True
        assert post_snap.history[-1].wrapped is False

        delta = term.changes_since(tok, view="working")
        delta.apply_rows(rep_h, rep_v)
        assert rep_h == list(post_snap.history)
        assert rep_v == [post_snap[i] for i in range(post_snap.rows)]

        term.resize(rows=2, cols=32, reflow=True)
        assert term.history[-1].text == "0123456789abcdef"
        assert term.lines == ("Fresh", "Done")
        _assert_grid_invariants(term)

    # ED 0 at (0, 0), ED 1 through cols-1, EL 2, EL 0 at col 0, EL 1 at cols-1, DECALN.
    for erase_seq, expected_row0 in (
        (b"\x1b[H\x1b[JFresh", "Fresh"),
        (b"\x1b[1;16H\x1b[1J\x1b[HFresh", "Fresh"),
        (b"\x1b[2;1H\x1b[1J\x1b[HFresh", "Fresh"),
        (b"\x1b[H\x1b[2KFresh", "Fresh"),
        (b"\x1b[H\x1b[KFresh", "Fresh"),
        (b"\x1b[1;16H\x1b[1K\x1b[HFresh", "Fresh"),
        (b"\x1b#8", "E" * 16),
    ):
        t_case = libvt.Terminal(rows=3, cols=16)
        t_case.feed(b"0123456789abcdefMID_0123456789abTAIL\r\nBOT")
        assert t_case.history[-1].wrapped is True
        assert t_case.screen[0].wrapped is True
        t_case.feed(erase_seq)
        assert t_case.history[-1].wrapped is False
        assert t_case.screen[0].wrapped is False
        assert t_case.lines[0] == expected_row0
        t_case.resize(rows=3, cols=32, reflow=True)
        all_lines = (*(r.text for r in t_case.history), *t_case.lines)
        assert "0123456789abcdef" in all_lines
        assert expected_row0 in all_lines
        assert f"0123456789abcdef{expected_row0}" not in all_lines

    # Wide SPACER_HEAD in history[-1] straddling onto row 0 heals on overwrite and ED 2.
    for action, expected_r0 in (
        (b"\x1b[HX", "X "),
        (b"\x1b[1;2HX", " X"),
        (b"\x1b[2J\x1b[HFresh", "Fresh"),
    ):
        t_wide = libvt.Terminal(rows=2, cols=5)
        t_wide.feed("ABCD日\r\nok".encode())
        pre_wide = t_wide.snapshot()
        assert pre_wide.history[-1].wrapped is True
        assert pre_wide.history[-1][4].width_role == WidthRole.SPACER_HEAD
        t_wide.feed(action)
        post_wide = t_wide.snapshot()
        assert pre_wide.history[-1][4].width_role == WidthRole.SPACER_HEAD
        assert post_wide.history[-1].wrapped is False
        assert post_wide.history[-1][4].width_role == WidthRole.NARROW
        assert t_wide.lines[0] == expected_r0.rstrip(" ")
        _assert_grid_invariants(t_wide)


def test_row_view_runs_fast_paths_match_frozen_row() -> None:
    """``RowView.runs`` fast paths on ``_Row`` match ``FrozenRow`` across slices."""
    t_default = libvt.Terminal(rows=1, cols=8)
    t_default.feed(b"hello")
    assert t_default.screen._rows[0]._attrs is None

    t_bce = libvt.Terminal(rows=1, cols=8)
    t_bce.feed(b"\x1b[42m\x1b[2J")
    assert t_bce.screen._rows[0]._attrs is None

    t_green = libvt.Terminal(rows=1, cols=8)
    t_green.feed(b"\x1b[32m" + b"A" * 8)
    assert t_green.screen._rows[0]._attrs is not None

    t_multi = libvt.Terminal(rows=1, cols=10)
    t_multi.feed(b"\x1b[31mAA\x1b[32mBBB\x1b[1;34mCC\x1b[0mDD")

    t_wide = libvt.Terminal(rows=2, cols=7)
    t_wide.feed("\x1b[32mA日本B日".encode())

    t_ext = libvt.Terminal(rows=1, cols=12)
    t_ext.feed(
        b'\x1b[32m\x1b[1"qPP\x1b[0"qUU'
        b"\x1b]8;;https://a.test\x07LL\x1b]8;;\x07"
        b"\x1b[58:2::10:20:30mCC\x1b[59mDD"
    )

    r_uniform_ext = _Row(6)
    p_ext = make_cell_ext(Style(fg=AnsiColor.GREEN), None, protected=True)
    r_uniform_ext.reset_blank(6, pack_pen_base(Style(fg=AnsiColor.GREEN)), p_ext)

    r_distinct_ext = _Row(6)
    e1 = make_cell_ext(Style(), Hyperlink(uri="https://x.test", id="1"))
    e2 = make_cell_ext(Style(), Hyperlink(uri="https://x.test", id="1"))
    r_distinct_ext.write_narrow(0, "a", 0, e1)
    r_distinct_ext.write_narrow(1, "b", 0, e2)
    r_distinct_ext.write_wide(2, "日", 0, e1)
    r_distinct_ext.write_narrow(4, "c", 0, None)

    rows = (
        t_default.screen._rows[0],
        t_bce.screen._rows[0],
        t_green.screen._rows[0],
        t_multi.screen._rows[0],
        t_wide.screen._rows[0],
        t_wide.screen._rows[1],
        t_ext.screen._rows[0],
        r_uniform_ext,
        r_distinct_ext,
    )
    for row in rows:
        frozen = row.freeze()
        for start in range(row.cols + 1):
            for stop in range(start, row.cols + 1):
                assert (
                    RowView(row, range(start, stop)).runs
                    == RowView(frozen, range(start, stop)).runs
                )
    # DECSCA protected cells coalesce with adjacent unprotected cells of equal style.
    assert t_ext.screen[0].runs[0].text == "PPUU"
    r_distinct_ext_runs = RowView(r_distinct_ext).runs
    assert len(r_distinct_ext_runs) == 2
    assert r_distinct_ext_runs[0].text == "ab日"


def test_row_and_region_views_reject_public_mutation_and_support_copy_pickle() -> None:
    """Read-only grid views reject public assignment/deletion and stay copyable."""
    term = libvt.Terminal(rows=2, cols=6)
    term.feed(b"hist0\r\nrow 1\r\nrow 2")
    snap = term.committed

    for row in (term.screen[0], snap[0]):
        assert not hasattr(row, "__dict__")
        with pytest.raises(AttributeError):
            row.text = "mutated"  # ty: ignore[invalid-assignment]
        with pytest.raises(AttributeError):
            del row.text  # ty: ignore[invalid-assignment]
        for attr in (
            "columns",
            "used",
            "text_used",
            "full_row",
            "wrapped",
            "text",
            "display_text",
            "runs",
            "extra_attr",
        ):
            with pytest.raises(AttributeError):
                setattr(row, attr, None)
            with pytest.raises(AttributeError):
                delattr(row, attr)

    frozen_row = snap[0]
    assert copy.copy(frozen_row) == frozen_row
    assert copy.deepcopy(frozen_row) == frozen_row
    assert pickle.loads(pickle.dumps(frozen_row)) == frozen_row

    for region in (term.screen[0:2, 0:4], snap[0:2, 0:4], snap.viewport(offset=1)):
        assert not hasattr(region, "__dict__")
        with pytest.raises(AttributeError):
            region.rows = 1  # ty: ignore[invalid-assignment]
        with pytest.raises(AttributeError):
            del region.rows  # ty: ignore[invalid-assignment]
        for attr in (
            "columns",
            "rows",
            "cols",
            "lines",
            "display_lines",
            "text",
            "unwrapped_text",
            "extra_attr",
        ):
            with pytest.raises(AttributeError):
                setattr(region, attr, None)
            with pytest.raises(AttributeError):
                delattr(region, attr)

    frozen_region = snap[0:2, 0:4]
    assert copy.copy(frozen_region).lines == frozen_region.lines
    assert copy.deepcopy(frozen_region).lines == frozen_region.lines
    assert pickle.loads(pickle.dumps(frozen_region)).lines == frozen_region.lines

    hist = snap.history
    missing_attr = "extra_attr"
    with pytest.raises(AttributeError):
        setattr(hist, missing_attr, None)
    with pytest.raises(AttributeError):
        delattr(hist, missing_attr)
    assert copy.copy(hist) == hist
    assert copy.deepcopy(hist) == hist
    assert pickle.loads(pickle.dumps(hist)) == hist

    cell = snap[0, 0]
    with pytest.raises(AttributeError):
        del cell.text  # ty: ignore[invalid-assignment]
    assert copy.copy(cell) == cell
    assert pickle.loads(pickle.dumps(cell)) == cell

    cur = snap.cursor
    with pytest.raises(AttributeError):
        del cur.col  # ty: ignore[invalid-assignment]
    assert copy.copy(cur) == cur
    assert pickle.loads(pickle.dumps(cur)) == cur
