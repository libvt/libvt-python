"""Tests for ``libghostty-vt`` differential oracle and split-chunk determinism."""

from __future__ import annotations

import pytest

import libvt
from tests._ghostty_vt import (
    GhosttyVtSession,
    TraceStep,
    assert_prefix_determinism,
    load_optional_ghostty_vt,
    pack_ghostty_mode,
)

CANONICAL_TRACES: dict[str, tuple[int, int, tuple[TraceStep, ...]]] = {
    "tmux_popup_lifecycle": (
        6,
        24,
        (
            TraceStep(
                kind="write",
                data=(
                    b"\x1b[1;1Hshell$ ls -la\r\n"
                    b"total 16\r\n"
                    b"drwxr-xr-x  4 dev  staff\r\n"
                    b"\x1b[6;1H\x1b[7m[0] 0:zsh*\x1b[0m"
                ),
            ),
            TraceStep(kind="checkpoint"),
            TraceStep(
                kind="write",
                data=(
                    b"\x1b[?2026h"
                    b"\x1b[2;4H\x1b[38;5;39m\xe2\x94\x8c\xe2\x94\x80popup\xe2\x94\x80\xe2\x94\x90\x1b[0m"
                    b"\x1b[3;4H\xe2\x94\x82 ok!   \xe2\x94\x82"
                    b"\x1b[4;4H\xe2\x94\x94\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80\xe2\x94\x98"
                    b"\x1b[?2026l"
                ),
            ),
            TraceStep(kind="checkpoint"),
            TraceStep(
                kind="write",
                data=(
                    b"\x1b[?2026h"
                    b"\x1b[2;1Htotal 16                "
                    b"\x1b[3;1Hdrwxr-xr-x  4 dev  staff"
                    b"\x1b[4;1H                        "
                    b"\x1b[4;1H\x1b[6n\x1b[?2026l"
                ),
            ),
            TraceStep(kind="checkpoint"),
        ),
    ),
    "nvim_edit_scroll_exit": (
        5,
        20,
        (
            TraceStep(kind="write", data=b"prompt$ nvim a.py\r\nhistory-kept\r\n"),
            TraceStep(kind="checkpoint"),
            TraceStep(
                kind="write",
                data=(
                    b"\x1b7\x1b[?1049h\x1b[1;4r"
                    b"\x1b[1;1H1 def main():\r\n2     return 0\r\n3\r\n~"
                    b"\x1b[5;1H\x1b[7m NORMAL  a.py \x1b[0m"
                    b"\x1b[1;4r\x1b[1;1H\x1b[S"
                ),
            ),
            TraceStep(kind="checkpoint"),
            TraceStep(
                kind="write",
                data=b"\x1b[r\x1b[?1049l\x1b8done\r\n",
            ),
            TraceStep(kind="checkpoint"),
        ),
    ),
    "resize_mid_sync_wide": (
        4,
        12,
        (
            TraceStep(
                kind="write",
                data="0123456789日本\r\n🚀✨漢字!\r\n".encode(),
            ),
            TraceStep(kind="checkpoint"),
            TraceStep(kind="write", data=b"\x1b[?2026h\x1b[1;1Hredraw-mid"),
            TraceStep(kind="resize", rows=4, cols=8),
            TraceStep(kind="write", data="完\x1b[?2026l".encode()),
            TraceStep(kind="checkpoint"),
            TraceStep(kind="resize", rows=5, cols=16),
            TraceStep(kind="checkpoint"),
        ),
    ),
}


def test_ghostty_mode_packing_and_canonical_prefix_determinism() -> None:
    """Mode packing matches ``modes.h`` and canonical traces stay deterministic."""
    assert pack_ghostty_mode(2027, ansi=False) == 2027
    assert pack_ghostty_mode(2026, ansi=False) == 2026
    assert pack_ghostty_mode(4, ansi=True) == (4 | (1 << 15))
    assert pack_ghostty_mode(20, ansi=True) == (20 | (1 << 15))

    for name, (rows, cols, steps) in CANONICAL_TRACES.items():
        assert_prefix_determinism(steps, rows=rows, cols=cols)
        assert name != ""


@pytest.mark.ghostty
def test_differential_parity_against_libghostty_vt() -> None:
    """Compare ``libvt`` ``DEFAULT_PROFILE`` against compiled ``libghostty-vt`` 1.0."""
    library = load_optional_ghostty_vt()
    if library is None:
        pytest.skip("LIBGHOSTTY_VT_PATH is not set to a compiled libghostty-vt binary")

    for rows, cols, steps in CANONICAL_TRACES.values():
        vt = libvt.Terminal(rows=rows, cols=cols, scrollback=200)
        with GhosttyVtSession(library, rows=rows, cols=cols, scrollback=200) as gh:
            for step in steps:
                if step.kind == "write":
                    vt.feed(step.data)
                    gh.feed(step.data)
                elif step.kind == "resize":
                    vt.resize(rows=step.rows, cols=step.cols)
                    gh.resize(rows=step.rows, cols=step.cols)
                elif step.kind == "checkpoint":
                    gh_snap = gh.snapshot()
                    vt_lines = vt.lines
                    assert gh_snap.at_ground == vt.at_ground_state
                    assert gh_snap.alt_screen == (
                        vt.screens.active is vt.screens.alternate
                    )
                    assert gh_snap.lines == vt_lines
                    assert (gh_snap.cursor_row, gh_snap.cursor_col) == (
                        vt.cursor.row,
                        vt.cursor.col,
                    )
                    assert gh_snap.pending_wrap == vt.cursor.pending_wrap
                    assert gh_snap.replies == vt.drain_replies()


@pytest.mark.ghostty
def test_ghostty_keeps_written_spaces_separate_from_unused_cells() -> None:
    """A printed space survives text extraction and EL's erased cells stay empty."""
    library = load_optional_ghostty_vt()
    if library is None:
        pytest.skip("LIBGHOSTTY_VT_PATH is not set")
    for chunks in ((b"A  \r\nB\x1b[K",), tuple(bytes((b,)) for b in b"A  \r\nB\x1b[K")):
        with GhosttyVtSession(library, rows=3, cols=8) as session:
            for chunk in chunks:
                session.feed(chunk)
            frame = session.snapshot()
            assert frame.lines == ("A  ", "B", "")
            assert (frame.cursor_row, frame.cursor_col, frame.pending_wrap) == (
                1,
                1,
                False,
            )
