"""Tests for ``libvt.contrib.tmux`` capture reconstruction and ``-CC`` unescape."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import selectors
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

import libvt
from libvt.config import Profile, UnicodeBehavior
from libvt.contrib.tmux import (
    TMUX_METADATA_FORMAT,
    TmuxCaptureResult,
    TmuxCommandBlock,
    TmuxLineFlags,
    TmuxPaneMetadata,
    TmuxPaneSync,
    build_tmux_capture_command,
    decode_tmux_capture,
    parse_flagged_line,
    parse_tmux_version,
    tmux_profile,
    unescape_tmux_control_output,
)
from libvt.exc import ProtocolError
from libvt.input import PasteEvent
from libvt.modes import Mode
from libvt.style import AnsiColor, IndexedColor
from libvt.testing import serialize_vt_snapshot
from tests import new_tmux_socket_name


def _claim_tmux_batch(sync: TmuxPaneSync, command: str, number: int) -> None:
    marker = command.splitlines()[0].rsplit(" ", 1)[1].encode("ascii")
    assert (
        sync.handle_event(
            TmuxCommandBlock(
                timestamp=1, command_number=number, flags=1, lines=(marker,)
            )
        )
        is None
    )


def _ack_tmux_pause(sync: TmuxPaneSync, command: str, number: int) -> str | None:
    _claim_tmux_batch(sync, command, number)
    assert (
        sync.handle_event(
            TmuxCommandBlock(
                timestamp=1,
                command_number=number + 1,
                flags=1,
                lines=(f"{sync.pane_id} @1 2 8".encode("ascii"),),
            )
        )
        is None
    )
    pane_reply = (sync.pane_id.encode("ascii"),)
    pause = sync.handle_event(
        TmuxCommandBlock(
            timestamp=1,
            command_number=number + 2,
            flags=1,
            lines=pane_reply,
        )
    )
    assert pause is not None
    _claim_tmux_batch(sync, pause, number + 3)
    assert (
        sync.handle_event(
            TmuxCommandBlock(timestamp=1, command_number=number + 4, flags=1, lines=())
        )
        is None
    )
    return sync.handle_event(
        TmuxCommandBlock(
            timestamp=1,
            command_number=number + 5,
            flags=1,
            lines=pane_reply,
        )
    )


def test_control_mode_unescape_and_metadata_format_parsing() -> None:
    """``unescape_tmux_control_output`` and ``TmuxPaneMetadata`` handle tmux quirks."""
    assert not hasattr(libvt.Terminal, "from_tmux_capture")
    assert not hasattr(libvt.Snapshot, "from_tmux_capture")
    assert not hasattr(libvt.Profile, "tmux")
    assert (
        tmux_profile("3.8a", sixel=True, clipboard=True).identity.da1
        == b"\x1b[?1;2;4;52c"
    )
    assert tmux_profile("3.8a").identity.da1 == b"\x1b[?1;2c"
    tm_35 = libvt.Terminal(rows=2, cols=8, profile=tmux_profile("3.5"))
    tm_35.feed(b"\x1bP$q q\x1b\\")
    assert tm_35.drain_replies() == b""
    tm_36 = libvt.Terminal(rows=2, cols=8, profile=tmux_profile("3.6"))
    tm_36.feed(b"\x1bP$q q\x1b\\")
    assert tm_36.drain_replies() == b"\x1bP1$r1 q\x1b\\"

    assert unescape_tmux_control_output(r"\033[31mhi\134there\015\012") == (
        b"\x1b[31mhi\\there\r\n"
    )
    raw_utf8_line = b"caf\xc3\xa9\\012".decode("utf-8", errors="surrogateescape")
    assert unescape_tmux_control_output(raw_utf8_line) == b"caf\xc3\xa9\n"

    assert "#{bracket_paste_flag}" in TMUX_METADATA_FORMAT
    assert "#{mouse_all_flag}" in TMUX_METADATA_FORMAT
    assert "#{pane_private_modes}" in TMUX_METADATA_FORMAT
    assert "#{synchronized_output_flag}" in TMUX_METADATA_FORMAT
    raw_fmt = (
        "8\t3\t0\t2\t1\t0\t4294967295\t4294967295\t0\t2\t"
        "0\t0\t1\t0\t1\t0\t0\t1\t1\t1004,2004\t"
        "0,4\t0\t2000\t1\t7\t/tmp\ttitle"
    )
    parsed_meta = TmuxPaneMetadata.from_format_line(raw_fmt)
    assert (parsed_meta.alternate_saved_x, parsed_meta.alternate_saved_y) == (
        None,
        None,
    )
    assert (
        parsed_meta.bracketed_paste_flag,
        parsed_meta.mouse_any_flag,
        parsed_meta.focus_events_flag,
        parsed_meta.synchronized,
    ) == (True, True, True, True)

    sync_term = decode_tmux_capture(["HOLD_LIN", "", ""], metadata=raw_fmt).terminal
    sync_term.feed(b"\x1b[1;1HDIRTY")
    assert sync_term.committed[0].text == "HOLD_LIN"
    sync_term.feed(b"\x1b[?2026l")
    assert sync_term.committed[0].text == "DIRTYLIN"


def test_capture_reports_hidden_continuation_state() -> None:
    """Exact current cells still leave native input history unknown."""
    captured = decode_tmux_capture(b"\x1b[32mwatch #\n", rows=1, cols=16)
    assert captured.completeness.exact_cells
    assert captured.snapshot.lines == ("watch #",)
    assert {
        "preceding_graphic",
        "grapheme_continuation",
        "utf8_prefix",
    } <= captured.completeness.unexposed_fields


def test_capture_restores_mouse_state_from_unordered_metadata() -> None:
    """Capture metadata restores the effective tracking and coordinate modes."""
    meta = TmuxPaneMetadata(
        cols=8,
        rows=2,
        mouse_any_flag=True,
        private_modes=frozenset({1000, 1002, 1006, 1016}),
    )
    result = decode_tmux_capture(["ready", ""], metadata=meta)
    enabled = result.snapshot.modes

    assert Mode.MOUSE_ANY_EVENT in enabled
    assert Mode.MOUSE_VT200 not in enabled and Mode.MOUSE_BUTTON_EVENT not in enabled
    assert Mode.MOUSE_SGR_PIXELS in enabled and Mode.MOUSE_SGR not in enabled


def test_capture_decoder_acs_tabs_joined_wraps_and_prompt_zones() -> None:
    """``decode_tmux_capture`` reconstructs ACS, tabs, ``-J`` wraps, and zones."""
    cjk_meta = TmuxPaneMetadata(cols=4, rows=6, history_size=2)
    cjk_term = decode_tmux_capture(
        [
            "\x0elqqk\x0f",
            "\x1b[5:3mH1\x1b[0m",
            "ABCD",
            "EFGH",
            "ab  ",
            "中文",
            "abc ",
            "中文",
        ],
        metadata=cjk_meta,
        scrollback=2,
        joined_capture=[
            "\x0elqqk\x0f",
            "\x1b[5:3mH1\x1b[0m",
            "ABCDEFGH",
            "ab 中文",
            "abc 中文",
        ],
    ).terminal
    assert [r.text for r in cjk_term.history] == ["┌──┐", "H1"]
    assert cjk_term.history[1][0].style.overline is True
    assert cjk_term.history[1][0].style.blink is False
    assert (cjk_term[0].wrapped, cjk_term[2].wrapped, cjk_term[4].wrapped) == (
        True,
        True,
        True,
    )
    cjk_term.resize(rows=6, cols=10)
    assert cjk_term.lines == ("┌──┐", "H1", "ABCDEFGH", "ab 中文", "abc 中文", "")

    stripped_res = decode_tmux_capture(
        ["H0", "\tX"],
        metadata=TmuxPaneMetadata(cols=4, rows=3, history_size=1),
        joined_capture=["H0", "\tX"],
    )
    assert stripped_res.completeness.exact_wraps is False
    assert stripped_res.completeness.exact_cells is False
    assert {"pane_tabs", "capture_rows"} <= stripped_res.completeness.unexposed_fields
    assert [r.text for r in stripped_res.snapshot.history] == ["H0"]
    assert stripped_res.snapshot.lines == ("   X", "", "")

    calibrated_res = decode_tmux_capture(
        ["a\tb"],
        metadata=TmuxPaneMetadata(cols=8, rows=1, pane_tabs=(4,)),
    )
    assert calibrated_res.snapshot.lines == ("a   b",)
    assert calibrated_res.completeness.exact_cells is False
    assert "historical_tabstops" in calibrated_res.completeness.unexposed_fields
    assert "pane_tabs" not in calibrated_res.completeness.unexposed_fields

    pz_snap = decode_tmux_capture(
        ["P H0", "P H1", "- V0", "O V1", "- V2", "- V3", "- V4"],
        metadata=TmuxPaneMetadata(cols=4, rows=5, history_size=2),
        scrollback=1,
        flagged=True,
    ).snapshot
    assert [
        (z.abs_row, pz_snap.viewport_row(z.abs_row), z.kind.value)
        for z in pz_snap.prompt_zones
    ] == [
        (1, None, "A"),
        (3, 1, "C"),
    ]
    assert pz_snap.at_abs(pz_snap.prompt_zones[0].abs_row).text == "H1"
    assert pz_snap.at_abs(pz_snap.prompt_zones[1].abs_row).text == "V1"
    with pytest.raises(IndexError):
        pz_snap.at_abs(0)

    meta = TmuxPaneMetadata(
        cols=8,
        rows=3,
        cursor_x=8,
        cursor_y=2,
        wrap_flag=True,
        pane_tabs=(4, 8),
        output_generation=42,
    )
    captured = (
        "- HIST_0  \n"
        "X \x1b[31m\x0elqqk\x0f    \n"
        "WX ABCDEFGH\n"
        "X \x1b[44m\t\x1b[49m1234\n"
    )
    res = decode_tmux_capture(
        captured,
        metadata=meta,
        post_metadata=meta,
        flagged=True,
    )
    assert (
        res.completeness.exact_wraps,
        res.completeness.exact_generation_bracket,
    ) == (
        True,
        True,
    )
    assert TmuxLineFlags.WRAPPED in res.line_flags[2]
    assert [r.text for r in res.snapshot.history] == ["HIST_0"]
    assert (res.terminal[0].text, res.terminal[0, 0].style.fg) == (
        "┌──┐",
        AnsiColor.RED,
    )
    assert (res.terminal[1].wrapped, res.terminal[1, 0].style.fg) == (
        True,
        AnsiColor.RED,
    )
    assert (
        res.terminal[2].text,
        res.terminal[2, 0].style.bg,
        res.terminal[2, 4].style.bg,
    ) == ("    1234", AnsiColor.BLUE, None)
    assert (
        res.terminal.cursor.row,
        res.terminal.cursor.col,
        res.terminal.cursor.pending_wrap,
    ) == (2, 7, True)
    res.terminal.feed(b"\x1b[0m!\x0el\x0f")
    assert res.terminal[2].text == "!l"


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
def test_live_tmux_teardown_leaves_other_server_running() -> None:
    """One test can tear down its server while another still owns a live session."""
    first = ["tmux", "-L", new_tmux_socket_name(), "-f", "/dev/null"]
    other = ["tmux", "-L", new_tmux_socket_name(), "-f", "/dev/null"]
    try:
        subprocess.run(
            [*first, "new-session", "-d", "-s", "first", "sleep 30"], check=True
        )
        subprocess.run(
            [*other, "new-session", "-d", "-s", "other", "sleep 30"], check=True
        )
        subprocess.run([*first, "kill-server"], check=True)
        subprocess.run([*other, "has-session", "-t", "other"], check=True)
    finally:
        for server in (first, other):
            subprocess.run([*server, "kill-server"], capture_output=True, check=False)


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
def test_live_tmux_capture_pane_roundtrip() -> None:
    """Live ``tmux capture-pane`` reconstructs ACS, wraps, tabs, and modes."""
    sock = new_tmux_socket_name()
    try:
        subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-x",
                "10",
                "-y",
                "3",
                "sh",
                "-c",
                (
                    "printf '\\033[?1000h\\033(0lqqk\\033(B\\r\\n"
                    "1234567890WRAP\\r\\n\\t\\033[42mX\\033[0m'; sleep 30"
                ),
            ],
            check=True,
        )
        for _ in range(100):
            chk = subprocess.run(
                ["tmux", "-L", sock, "capture-pane", "-p"],
                check=True,
                capture_output=True,
                text=True,
            )
            if "X" in chk.stdout:
                break
            time.sleep(0.01)
        else:
            pytest.fail("timed out waiting for tmux pane output")
        meta_raw = subprocess.run(
            ["tmux", "-L", sock, "display-message", "-p", TMUX_METADATA_FORMAT],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.rstrip("\n")
        cap_raw = subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "capture-pane",
                "-S",
                "-",
                "-E",
                "-",
                "-e",
                "-p",
                "-N",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        joined_raw = subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "capture-pane",
                "-S",
                "-",
                "-E",
                "-",
                "-e",
                "-p",
                "-J",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        candidates = [
            decode_tmux_capture(
                cap_raw,
                metadata=meta_raw,
                flagged=False,
                joined_capture=joined_raw,
            ),
        ]
        flagged_proc = subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "capture-pane",
                "-S",
                "-",
                "-E",
                "-",
                "-F",
                "-e",
                "-p",
                "-N",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if flagged_proc.returncode == 0:
            candidates.append(
                decode_tmux_capture(
                    flagged_proc.stdout,
                    metadata=meta_raw,
                    flagged=True,
                ),
            )
        for live_res in candidates:
            assert live_res.completeness.exact_wraps is True
            assert live_res.terminal.modes.is_set(Mode.MOUSE_VT200) is True
            assert [r.text for r in live_res.snapshot.history] == ["┌──┐"]
            assert (live_res.terminal[0].text, live_res.terminal[0].wrapped) == (
                "1234567890",
                True,
            )
            assert (live_res.terminal[1].text, live_res.terminal[2].text) == (
                "WRAP",
                "        X",
            )
            assert live_res.terminal[2, 8].style.bg == AnsiColor.GREEN
    finally:
        subprocess.run(
            ["tmux", "-L", sock, "kill-server"],
            check=False,
            capture_output=True,
        )


@pytest.mark.parametrize("flagged", [False, True])
def test_raw_capture_coverage_needs_all_viewport_rows(flagged: bool) -> None:
    """Explicit empty rows count as evidence, including a single blank row."""
    mark = "- " if flagged else ""
    main = [f"{mark}OK", mark]
    full = decode_tmux_capture(main, rows=2, cols=2, flagged=flagged)
    assert full.snapshot.lines == ("OK", "")
    assert full.completeness.exact_cells
    partial = decode_tmux_capture(main[:1], rows=2, cols=2, flagged=flagged)
    assert partial.snapshot.lines == ("OK", "")
    assert not partial.completeness.exact_cells
    assert "capture_rows" in partial.completeness.unexposed_fields


@pytest.mark.parametrize("flagged", [False, True])
def test_raw_pair_needs_requested_history_and_active_rows(flagged: bool) -> None:
    """Equal lengths are insufficient when the requested history is absent."""
    mark = "- " if flagged else ""
    trimming = [mark, f"{mark}XY", mark]
    styles = [f"{mark}\x1b[41m  ", f"{mark}\x1b[49mXY", mark]
    meta = TmuxPaneMetadata(rows=2, cols=2, history_size=4)
    full = decode_tmux_capture(
        trimming,
        metadata=meta,
        untrimmed_capture=styles,
        history_lines=1,
        flagged=flagged,
        trim_trailing=True,
    )
    assert full.completeness.exact_cells
    assert full.snapshot.lines == ("XY", "")
    assert full.snapshot.history[0][0].style.bg is AnsiColor.RED
    partial = decode_tmux_capture(
        trimming[1:],
        metadata=meta,
        untrimmed_capture=styles[1:],
        history_lines=1,
        flagged=flagged,
        trim_trailing=True,
    )
    assert not partial.completeness.exact_cells
    assert not partial.completeness.exact_wraps
    assert "capture_rows" in partial.completeness.unexposed_fields


def test_raw_pair_needs_requested_saved_primary_rows() -> None:
    """Count actual saved rows before creating the fixed-size screen."""

    def capture(saved: list[str], raw_saved: list[str]) -> TmuxCaptureResult:
        return decode_tmux_capture(
            ["- A", "- "],
            metadata=TmuxPaneMetadata(rows=2, cols=2, alternate_on=True),
            flagged=True,
            trim_trailing=True,
            untrimmed_capture=["- A ", "- "],
            saved_primary_capture=saved,
            saved_primary_untrimmed_capture=raw_saved,
        )

    full = capture(["- ", "- "], ["- \x1b[42m  ", "- "])
    assert full.completeness.exact_cells
    assert full.terminal.screens.primary[0, 1].style.bg is AnsiColor.GREEN
    missing = capture(["- "], ["- \x1b[42m  "])
    assert not missing.completeness.exact_cells
    assert not missing.completeness.exact_wraps
    assert {
        "capture_rows",
        "saved_primary_screen",
    } <= missing.completeness.unexposed_fields


def test_trimmed_only_exposes_missing_trailing_cells() -> None:
    """The written extent gives no evidence about omitted colors."""
    result = decode_tmux_capture(b"\n", rows=1, cols=1, trim_trailing=True)
    assert result.snapshot.lines == ("",)
    assert result.snapshot[0, 0].style.bg is None
    assert not result.completeness.exact_cells
    assert "trailing_cells" in result.completeness.unexposed_fields


def test_legacy_untrimmed_keeps_color_and_reports_ambiguous_text() -> None:
    """Without -T, the same styled wire can represent written or erased spaces."""
    result = decode_tmux_capture(b"\x1b[41m        \n\x1b[49mOK\n", rows=2, cols=8)
    assert result.snapshot.lines == ("", "OK")
    assert result.snapshot[0, 7].style.bg is AnsiColor.RED
    assert result.snapshot[1, 7].style.bg is None
    assert not result.completeness.exact_cells
    assert "trailing_cells" in result.completeness.unexposed_fields


def test_matched_pair_preserves_empty_styled_cell_at_width_one() -> None:
    """A sole blank row retains both its empty text and its BCE style."""
    result = decode_tmux_capture(
        b"\n",
        rows=1,
        cols=1,
        trim_trailing=True,
        untrimmed_capture=b"\x1b[41m \n",
    )
    assert result.completeness.exact_cells
    assert result.snapshot.lines == ("",)
    assert serialize_vt_snapshot(result.snapshot) == (
        "size=1x1 cursor=(0,0,vis=True) alt=False modes=[]\n"
        "┌─┐\n│ │\n└─┘\nstyles:\n  r0[0..1]: bg=red"
    )


@pytest.mark.parametrize(
    "untrimmed",
    [b"\x1b[41mA \n", b"B\x1b[41m \n", b"AB\n", b"A\x1b[41m \n\n"],
)
def test_mismatched_companion_cannot_supply_trailing_style(untrimmed: bytes) -> None:
    """Reject wrong row counts, text, or prefix styles in a companion."""
    result = decode_tmux_capture(
        b"A\n",
        rows=1,
        cols=2,
        trim_trailing=True,
        untrimmed_capture=untrimmed,
    )
    assert result.snapshot.lines == ("A",)
    assert tuple(cell.style.bg for cell in result.snapshot[0]) == (None, None)
    assert not result.completeness.exact_cells
    assert "trailing_cells" in result.completeness.unexposed_fields


def test_paired_capture_carries_independent_sgr_across_wide_and_blank_rows() -> None:
    """Each command has its own SGR state, including a reset on the next row."""
    result = decode_tmux_capture(
        ["W abc", "X 日\x1b[44m  ", "- X"],
        untrimmed_capture=["W abc ", "X 日\x1b[44m  ", "- X\x1b[41m   "],
        metadata=TmuxPaneMetadata(rows=3, cols=4, cursor_x=1, cursor_y=2),
        flagged=True,
        trim_trailing=True,
    )
    assert result.snapshot.lines == ("abc", "日  ", "X")
    assert [row.wrapped for row in result.snapshot] == [True, False, False]
    assert (result.snapshot.cursor.row, result.snapshot.cursor.col) == (2, 1)
    assert result.snapshot[2, 0].style.bg is AnsiColor.BLUE
    assert result.snapshot[2, 3].style.bg is AnsiColor.RED
    assert result.completeness.exact_cells and result.completeness.exact_wraps


def test_paired_capture_preserves_alt_view_and_saved_primary() -> None:
    """Restore captured cell styles independently for history and both screens."""
    result = decode_tmux_capture(
        ["- ", "- ALT", "- "],
        untrimmed_capture=["- \x1b[41m        ", "- \x1b[49mALT\x1b[44m     ", "- "],
        saved_primary_capture=["- P  ", "- "],
        saved_primary_untrimmed_capture=["- P  \x1b[42m     ", "- \x1b[43m        "],
        metadata=TmuxPaneMetadata(
            rows=2, cols=8, alternate_on=True, alternate_saved_x=3, history_size=2
        ),
        history_lines=1,
        flagged=True,
        trim_trailing=True,
    )
    assert result.completeness.exact_cells and result.completeness.exact_wraps
    assert result.snapshot.active_is_alt
    assert result.snapshot.lines == ("ALT", "")
    assert result.snapshot[0, 7].style.bg is AnsiColor.BLUE
    assert result.snapshot[1, 7].style.bg is None
    result.terminal.feed(b"\x1b[?1049l")
    snap = result.terminal.snapshot()
    assert snap.lines == ("P  ", "")
    assert snap[0, 7].style.bg is AnsiColor.GREEN
    assert snap[1, 7].style.bg is AnsiColor.YELLOW
    assert snap.cursor.col == 3
    assert len(snap.history) == 1
    assert snap.history[0].text == ""
    assert snap.history[0][7].style.bg is AnsiColor.RED
    assert result.snapshot[0, 7].style.bg is AnsiColor.BLUE


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
def test_live_capture_preserves_erase_color_and_printed_spaces() -> None:
    """Capture written red spaces and a blue erasure in one pane."""
    with tempfile.TemporaryDirectory(prefix="libvt-bce-") as tmp:
        tmux = ["tmux", "-S", f"{tmp}/socket", "-f", "/dev/null"]
        version = subprocess.check_output(["tmux", "-V"], text=True).strip()
        try:
            subprocess.run(
                [
                    *tmux,
                    "new-session",
                    "-d",
                    "-x",
                    "8",
                    "-y",
                    "4",
                    "sh",
                    "-c",
                    (
                        "printf '\\033[41m        \\033[0m\\033[2;1H"
                        "\\033[44m\\033[K\\033[0m\\033[3;1HX'; sleep 30"
                    ),
                ],
                check=True,
                timeout=5,
            )
            cmd = build_tmux_capture_command("%0", tmux_version=version)
            for _ in range(100):
                wire = subprocess.check_output([*tmux, *cmd.argv], timeout=5)
                result = cmd.parse(wire, profile=tmux_profile(version))
                if result.snapshot.lines[2] == "X":
                    break
                time.sleep(0.01)
            else:
                pytest.fail("tmux pane did not finish writing the two rows")
            assert result.snapshot.lines[:3] == (
                " " * 8 if cmd.trim_trailing else "",
                "",
                "X",
            )
            assert (
                tuple(cell.style.bg for cell in result.snapshot[0])
                == (AnsiColor.RED,) * 8
            )
            assert (
                tuple(cell.style.bg for cell in result.snapshot[1])
                == (AnsiColor.BLUE,) * 8
            )
            assert result.completeness.exact_cells is cmd.trim_trailing

            lines = wire.split(b"\n")
            sections = ("CAPTURE", "UNTRIMMED") if cmd.trim_trailing else ("CAPTURE",)
            missing = {
                lines.index(f"{cmd.nonce}:{section}".encode()) + 2
                for section in sections
            }
            partial = cmd.parse(
                b"\n".join(
                    line for index, line in enumerate(lines) if index not in missing
                ),
                profile=tmux_profile(version),
            )
            assert "capture_rows" in partial.completeness.unexposed_fields
            assert not partial.completeness.exact_cells
            assert not partial.completeness.exact_wraps
        finally:
            subprocess.run(
                [*tmux, "kill-server"], capture_output=True, check=False, timeout=5
            )


def test_capture_overline_scoping_ntf_wraps_and_command_bundle() -> None:
    """``5:3`` is capture-only and ``-N -T -F`` / command bundles disambiguate wraps."""
    sgr_res = decode_tmux_capture(
        ["\x1b[0;1;5:3;38;5;3mA\x1b[0;38:5:3mB"],
        rows=1,
        cols=4,
        trim_trailing=True,
    )
    assert sgr_res.terminal[0, 0].style.overline is True
    assert sgr_res.terminal[0, 0].style.bold is True
    assert sgr_res.terminal[0, 0].style.fg == IndexedColor(3)
    assert sgr_res.terminal[0, 1].style.overline is False
    assert sgr_res.terminal[0, 1].style.blink is False
    assert sgr_res.terminal[0, 1].style.fg == IndexedColor(3)
    sgr_res.terminal.feed(b"\x1b[0m\x1b[5:3mZ")
    assert sgr_res.terminal[0, 0].style.overline is False
    assert sgr_res.terminal[0, 0].style.blink is False

    trunc_rgb = decode_tmux_capture(
        ["\x1b[38;2;1;5:3mA\x1b[999b\x1b[?1049h"],
        rows=1,
        cols=6,
    )
    assert trunc_rgb.terminal[0, 0].style.bold is True
    assert trunc_rgb.terminal[0, 0].style.overline is True
    assert trunc_rgb.terminal[0].text == "A"
    assert trunc_rgb.snapshot.active_is_alt is False

    meta4 = TmuxPaneMetadata(cols=4, rows=8)
    ntf_term = decode_tmux_capture(
        [
            "W abc",
            "X 中文",
            "W abc ",
            "X 中文",
            "W ab ",
            "X 中文",
            "- hi  ",
            "- ",
        ],
        metadata=meta4,
        flagged=True,
        trim_trailing=True,
    ).terminal
    ntf_term.resize(rows=8, cols=8)
    assert ntf_term.lines[:4] == ("abc中文", "abc 中文", "ab 中文", "hi  ")

    trail_term = decode_tmux_capture(
        ["- hi  ", "- "],
        metadata=TmuxPaneMetadata(cols=4, rows=2),
        flagged=True,
        trim_trailing=True,
    ).terminal
    trail_term.resize(rows=2, cols=3)
    assert (trail_term[0].text, trail_term[0].wrapped) == ("hi ", True)

    nt_joined = decode_tmux_capture(
        ["abcdefghi", "中      X"],
        metadata=TmuxPaneMetadata(cols=10, rows=2),
        trim_trailing=True,
        joined_capture=["abcdefghi中\tX"],
    ).terminal
    nt_joined.resize(rows=2, cols=20)
    assert nt_joined.lines == ("abcdefghi中      X", "")

    cmd_38 = build_tmux_capture_command("sess;", tmux_version="3.8a", nonce="NONCE_38")
    assert "sess\\;" in cmd_38.argv
    assert "-T" in cmd_38.argv
    assert "-F" in cmd_38.argv
    assert cmd_38.flagged is True
    assert cmd_38.trim_trailing is True
    assert cmd_38.has_joined is False

    cmd_37 = build_tmux_capture_command(
        "%1",
        tmux_version="3.7-openbsd",
        history_lines=25,
        nonce="NONCE_37",
    )
    assert cmd_37.flagged is True
    assert cmd_37.has_joined is False
    assert cmd_37.history_lines == 25
    assert cmd_37.argv[
        cmd_37.argv.index("capture-pane") + 1 : cmd_37.argv.index("capture-pane") + 3
    ] == ("-S", "-25")
    cmd_zero = build_tmux_capture_command("%1", history_lines=0, nonce="NONCE_Z0")
    assert cmd_zero.argv[
        cmd_zero.argv.index("capture-pane") + 1 : cmd_zero.argv.index("capture-pane")
        + 3
    ] == ("-S", "0")
    assert tmux_profile("tmux master").queries.decrqss_enabled is True

    cmd_36 = build_tmux_capture_command("%1", tmux_version="3.6", nonce="NONCE_36")
    assert "-T" in cmd_36.argv
    assert "-F" not in cmd_36.argv
    assert "-J" in cmd_36.argv
    assert cmd_36.flagged is False
    assert cmd_36.trim_trailing is True
    assert cmd_36.has_joined is True

    cmd_33 = build_tmux_capture_command("%1", tmux_version="3.3a", nonce="NONCE_33")
    assert "-T" not in cmd_33.argv
    assert cmd_33.trim_trailing is False
    assert cmd_33.has_joined is True

    with pytest.raises(ValueError, match="nonce"):
        build_tmux_capture_command("%0", nonce="bad#nonce")
    with pytest.raises(ValueError, match="nonce"):
        build_tmux_capture_command("%0", nonce="NONCE_38\n")
    with pytest.raises(ValueError, match="target"):
        build_tmux_capture_command("")
    with pytest.raises(ValueError, match="invalid tmux capture-pane -F"):
        parse_flagged_line("-\n rest")
    with pytest.raises(ValueError, match="invalid tmux version"):
        tmux_profile((True, 8))
    with pytest.raises(ValueError, match="invalid tmux version"):
        tmux_profile("9999.0")

    clamped_meta = TmuxPaneMetadata.from_format_line("2147483647\t2147483647")
    assert (clamped_meta.cols, clamped_meta.rows) == (10_000, 10_000)

    sp_wrap = decode_tmux_capture(
        ["ABCD", "    ", "XYZ "],
        rows=3,
        cols=4,
        trim_trailing=False,
        joined_capture=["ABCD  ", "XYZ"],
    )
    assert sp_wrap.completeness.exact_wraps is True
    assert [sp_wrap.terminal[i].wrapped for i in range(3)] == [True, False, False]
    sp_wrap.terminal.resize(rows=3, cols=8)
    assert sp_wrap.terminal.lines == ("ABCD", "XYZ", "")

    empty_mid = decode_tmux_capture(
        ["ABCD", "", "EF"],
        rows=3,
        cols=4,
        trim_trailing=True,
        joined_capture=["ABCD", "EF"],
    )
    assert empty_mid.completeness.exact_wraps is False
    assert [empty_mid.terminal[i].wrapped for i in range(3)] == [False, False, False]

    alt_short = decode_tmux_capture(
        ["P H0", "P H1", "- ALT0", "- ALT1", "- ALT2"],
        metadata=TmuxPaneMetadata(cols=4, rows=3, alternate_on=True, history_size=2),
        scrollback=1,
        flagged=True,
        saved_primary_capture=["- P0"],
    )
    assert [z.abs_row for z in alt_short.terminal._prompt_zones] == [1]
    alt_short.terminal.feed(b"\x1b[?1049l")
    assert [r.text for r in alt_short.terminal.history] == ["H1"]
    assert alt_short.terminal.lines == ("P0", "", "")

    pre_line = (
        "4\t2\t0\t1\t1\t0\t4294967295\t4294967295\t0\t1\t"
        "0\t0\t1\t0\t0\t0\t0\t0\t0\t\t\t0\t2000\t0\t9\t/tmp/dir\ninject\tt"
    )
    bundle_out = (
        f"NONCE_38:PRE:{pre_line}\r\n"
        "NONCE_38:CAPTURE\r\n"
        "W abc\r\n"
        "X 中文\r\n"
        "NONCE_38:UNTRIMMED\r\n"
        "W abc \r\n"
        "X 中文\r\n"
        "NONCE_38:SAVED\r\n"
        "\r\n"
        "NONCE_38:SAVED_UNTRIMMED\r\n"
        "\r\n"
        f"NONCE_38:POST:{pre_line}\r\n"
    )
    parsed_bundle = cmd_38.parse(bundle_out.encode("utf-8"))
    assert parsed_bundle.completeness.exact_generation_bracket is True
    parsed_bundle.terminal.resize(rows=2, cols=8)
    assert parsed_bundle.terminal.lines == ("abc中文", "")

    spoof_pre = "24" + pre_line[1:]
    spoof_bundle = (
        f"NONCE_36:PRE:{spoof_pre}\n"
        "NONCE_36:CAPTURE\n"
        "NONCE_36:POST:spoof\n"
        "row2\n"
        "NONCE_36:UNTRIMMED\n"
        "NONCE_36:POST:spoof\n"
        "row2\n"
        "NONCE_36:JOINED\n"
        "NONCE_36:POST:spoof\n"
        "row2\n"
        "NONCE_36:SAVED\n"
        "\n"
        "NONCE_36:SAVED_UNTRIMMED\n"
        "\n"
        "NONCE_36:SAVED_JOINED\n"
        "\n"
        f"NONCE_36:POST:{spoof_pre}\n"
    )
    spoof_res = cmd_36.parse(spoof_bundle)
    assert spoof_res.completeness.exact_generation_bracket is True
    assert spoof_res.completeness.exact_wraps is True
    assert spoof_res.terminal.lines == ("NONCE_36:POST:spoof", "row2")


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
def test_live_tmux_chained_bundle_overline_wraps_and_alt_screen() -> None:
    """Live ``tmux`` chained command bundle preserves wraps, ``5:3``, and ``-a``."""
    sock = new_tmux_socket_name()
    try:
        ver_out = subprocess.run(
            ["tmux", "-V"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-x",
                "4",
                "-y",
                "5",
                "sh",
                "-c",
                (
                    "printf '\\033[53mOV\\033[0m\\r\\n"
                    "abc\\344\\270\\255\\346\\226\\207\\r\\n"
                    "abc \\344\\270\\255\\346\\226\\207\\r\\n"
                    "ab \\344\\270\\255\\346\\226\\207\\r\\n"
                    "\\033[?1049h\\033[HALT!'; sleep 30"
                ),
            ],
            check=True,
        )
        for _ in range(100):
            chk = subprocess.run(
                ["tmux", "-L", sock, "capture-pane", "-p"],
                check=True,
                capture_output=True,
                text=True,
            )
            if "ALT!" in chk.stdout:
                break
            time.sleep(0.01)
        else:
            pytest.fail("timed out waiting for tmux alt-screen output")

        cmd = build_tmux_capture_command("%0", tmux_version=ver_out)
        raw_out = subprocess.run(
            ["tmux", "-L", sock, *cmd.argv],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        libtmux_lines = raw_out.split("\n")
        while libtmux_lines and libtmux_lines[-1] == "":
            libtmux_lines.pop()

        for payload in (raw_out, libtmux_lines):
            res = cmd.parse(payload)
            assert res.snapshot.active_is_alt is True
            assert res.terminal[0].text == "ALT!"
            res.terminal.feed(b"\x1b[?1049l")
            assert res.terminal.history[0][0].style.overline is True
            res.terminal.resize(rows=6, cols=8)
            assert res.terminal.lines[:4] == ("OV", "abc中文", "abc 中文", "ab 中文")
    finally:
        subprocess.run(
            ["tmux", "-L", sock, "kill-server"],
            check=False,
            capture_output=True,
        )


def test_tmux_control_parser_split_utf8_extended_output_and_live_sync() -> None:
    """``TmuxControlParser`` preserves split UTF-8 and ``TmuxPaneSync`` attaches."""
    from libvt.contrib.tmux import (
        TmuxAttachPhase,
        TmuxContinue,
        TmuxControlParser,
        TmuxExit,
        TmuxExtendedOutput,
        TmuxLayoutChange,
        TmuxOutput,
        TmuxPause,
        TmuxSubscriptionChanged,
    )

    parser = TmuxControlParser()
    wire = (
        b"\x1bP1000p%begin 1700 1 1\n"
        b"hello\n"
        b"%begin 999 999 0\n"
        b"%end 999 999 0\n"
        b"%end 1700 1 1\n"
        b"%output %0 A\xe4\xb8\n"
        b"%extended-output %0 42 : \xad\\033[32m!\033[0m\n"
        b"%pause %0\n"
        b"%continue %0\n"
        b"%layout-change @1 bb62,80x24,0,0,0 bb62,80x24,0,0,0 *\n"
        b"%subscription-changed sub1 $0 @1 0 %0 : val : 2\n"
        b"%exit server exited\n\x1b\\"
    )
    events = []
    for i in range(len(wire)):
        events.extend(parser.feed(wire[i : i + 1]))
    assert parser.at_line_boundary is True

    blk = events[0]
    assert isinstance(blk, TmuxCommandBlock)
    assert blk.is_error is False and blk.truncated is False
    assert blk.lines == (b"hello", b"%begin 999 999 0", b"%end 999 999 0")

    out1, out2 = events[1], events[2]
    assert isinstance(out1, TmuxOutput) and out1.pane_id == "%0"
    assert isinstance(out2, TmuxExtendedOutput) and out2.age_ms == 42
    term = libvt.Terminal(rows=2, cols=10)
    term.feed(out1.data)
    term.feed(out2.data)
    assert term[0].text == "A中!"
    assert term[0, 3].style.fg == AnsiColor.GREEN

    assert isinstance(events[3], TmuxPause) and events[3].pane_id == "%0"
    assert isinstance(events[4], TmuxContinue) and events[4].pane_id == "%0"
    assert isinstance(events[5], TmuxLayoutChange) and events[5].window_id == "@1"
    assert (
        isinstance(events[6], TmuxSubscriptionChanged)
        and events[6].name == "sub1"
        and events[6].value == "val : 2"
    )
    assert isinstance(events[7], TmuxExit) and events[7].reason == "server exited"

    # Non-byte Buffer (array('H')) and truncated partial octal tail safety:
    import array

    from libvt.exc import ProtocolError

    small_p = TmuxControlParser(max_line_bytes=64, max_block_bytes=64)
    u16_buf = array.array("H")
    u16_buf.frombytes(b"%exit ok!\n")
    assert small_p.feed(memoryview(u16_buf))[0] == TmuxExit(reason="ok!")
    trunc_line = b"%output %0 " + (b"x" * 51) + b"\\033\n"
    trunc_ev = small_p.feed(trunc_line)[0]
    assert isinstance(trunc_ev, TmuxOutput) and trunc_ev.data == (b"x" * 51)

    # TmuxPaneSync rejects non-ASCII pane digits and raises ProtocolError on %error:
    with pytest.raises(ValueError, match="ascii_digits"):
        TmuxPaneSync("%\u0660")
    err_sync = TmuxPaneSync("%99")
    command = err_sync.begin_attach()
    unrelated = TmuxCommandBlock(
        timestamp=1,
        command_number=1,
        flags=1,
        lines=(b"unknown command",),
        is_error=True,
    )
    assert err_sync.handle_event(unrelated) is None
    assert err_sync.phase == TmuxAttachPhase.PAUSING
    _claim_tmux_batch(err_sync, command, 2)
    with pytest.raises(ProtocolError, match="%99"):
        err_sync.handle_event(
            TmuxCommandBlock(
                timestamp=1,
                command_number=3,
                flags=1,
                lines=(b"can't find pane: %99",),
                is_error=True,
            ),
        )
    assert err_sync.phase == TmuxAttachPhase.FAILED


@pytest.mark.integration
def test_tmux_control_live_pane_sync_with_pending_escape() -> None:
    """Live ``tmux -C`` attachment captures in-flight escape bytes without a gap."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is not installed")

    from libvt.contrib.tmux import (
        TmuxAttachPhase,
        TmuxControlParser,
    )

    sock = new_tmux_socket_name()
    proc: subprocess.Popen[bytes] | None = None
    try:
        ver_out = subprocess.run(
            ["tmux", "-V"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-x",
                "12",
                "-y",
                "3",
                "sh",
                "-c",
                "printf 'PRE\\033[31'; sleep 0.25; printf 'mPOST'; sleep 30",
            ],
            check=True,
        )
        time.sleep(0.08)
        proc = subprocess.Popen(
            ["tmux", "-L", sock, "-C", "attach-session"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None
        cc_parser = TmuxControlParser()
        sync = TmuxPaneSync("%0", tmux_version=ver_out)
        # Send begin_attach() immediately; greeting %begin/%end is ignored via nonce:
        cmd1 = sync.begin_attach()
        assert sync.phase == TmuxAttachPhase.PAUSING
        proc.stdin.write(cmd1.encode("ascii") + b"\n")
        proc.stdin.flush()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            for ev in cc_parser.feed(line):
                nxt = sync.handle_event(ev)
                if nxt is not None:
                    proc.stdin.write(nxt.encode("ascii") + b"\n")
                    proc.stdin.flush()
            if (
                sync.phase == TmuxAttachPhase.LIVE
                and sync.terminal is not None
                and "PREPOST" in sync.terminal.text
            ):
                break
        assert sync.phase == TmuxAttachPhase.LIVE
        assert sync.terminal is not None
        assert sync.terminal[0].text == "PREPOST"
        assert sync.terminal[0, 3].style.fg == AnsiColor.RED
        assert sync.terminal.drain_replies() == b""
    finally:
        if proc is not None:
            proc.kill()
            proc.wait()
        subprocess.run(
            ["tmux", "-L", sock, "kill-server"],
            check=False,
            capture_output=True,
        )


@pytest.mark.integration
@pytest.mark.parametrize("stage", ["pause", "capture"])
@pytest.mark.parametrize("missing_first", [True, False])
def test_tmux_shared_client_command_error_leaves_other_pane_live(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    missing_first: bool,
) -> None:
    """Keep a removed pane's error on its own sync in either command order."""
    from libvt.contrib.tmux import (
        TmuxAttachPhase,
        TmuxControlParser,
        parse_tmux_version,
    )
    from libvt.exc import ProtocolError

    binary = shutil.which("tmux")
    if binary is None or os.name != "posix":
        pytest.skip("requires tmux with POSIX pipes")
    version = subprocess.check_output([binary, "-V"], text=True).strip()
    if parse_tmux_version(version) < (3, 2):
        pytest.skip("pause-based attach requires tmux 3.2")
    server = [binary, "-u", "-S", str(tmp_path / "s"), "-f", "/dev/null"]
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)

    def run(*args: str, check: bool = True) -> str:
        return subprocess.run(
            [*server, *args],
            capture_output=True,
            check=check,
            text=True,
            timeout=5,
        ).stdout.strip()

    pane_format = ("-d", "-P", "-F", "#{pane_id}")
    healthy = run(
        "new-session",
        *pane_format,
        "-x",
        "20",
        "-y",
        "7",
        "printf 'READY\\033[32m中\\033[0m'; sleep 30",
    )
    try:
        run("set-option", "-w", "window-size", "manual")
        run("resize-window", "-x", "20", "-y", "7")
        missing = run("split-window", *pane_format, "sleep 30")
        if stage == "pause":
            run("kill-pane", "-t", missing)
        ready_deadline = time.monotonic() + 5
        while "READY中" not in run("capture-pane", "-p", "-t", healthy):
            if time.monotonic() >= ready_deadline:
                pytest.fail(f"timed out waiting for tmux pane {healthy} output")
            time.sleep(0.02)
        run("set-hook", "-g", "after-display-message", "display-message -p hook")
        good, bad = (
            TmuxPaneSync(healthy, tmux_version=version),
            TmuxPaneSync(missing, tmux_version=version),
        )
        panes = (bad, good) if missing_first else (good, bad)
        parser = TmuxControlParser()
        errors: dict[str, str] = {}
        with subprocess.Popen(
            [*server, "-C", "attach-session"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as client:
            stdin, stdout = client.stdin, client.stdout
            assert stdin is not None and stdout is not None

            def send(command: str) -> None:
                stdin.write(command.encode() + b"\n")
                stdin.flush()

            try:
                for pane in panes:
                    send(pane.begin_attach())
                with selectors.DefaultSelector() as selector:
                    selector.register(stdout, selectors.EVENT_READ)
                    deadline = time.monotonic() + 5
                    while (
                        remaining := deadline - time.monotonic()
                    ) > 0 and selector.select(remaining):
                        data = os.read(stdout.fileno(), 65536)
                        if not data:
                            break
                        for event in parser.feed(data):
                            for pane in panes:
                                try:
                                    command = pane.handle_event(event)
                                except ProtocolError as exc:
                                    errors[pane.pane_id] = str(exc)
                                    continue
                                if command is not None:
                                    if (
                                        pane is bad
                                        and stage == "capture"
                                        and pane.phase == TmuxAttachPhase.CAPTURING
                                    ):
                                        run("kill-pane", "-t", missing)
                                    send(command)
                        if all(
                            pane.phase in (TmuxAttachPhase.FAILED, TmuxAttachPhase.LIVE)
                            for pane in panes
                        ):
                            break
            finally:
                client.kill()

        assert errors.keys() == {missing}
        assert errors[missing].startswith(f"tmux {stage} failed for {missing}")
        assert bad.phase is TmuxAttachPhase.FAILED and bad.terminal is None
        assert good.phase is TmuxAttachPhase.LIVE and good.terminal is not None
        assert good.terminal.lines == ("READY中", "", "", "", "", "", "")
        assert good.terminal[0, 5].style.fg == AnsiColor.GREEN
        assert (good.terminal.cursor.row, good.terminal.cursor.col) == (0, 7)
    finally:
        run("kill-server", check=False)


def test_tmux_metadata_cursor_keys_history_bounds_layout_resize_and_resync() -> None:
    """Extended metadata, ``history_lines``, ``%layout-change``, and ``resync``."""
    from libvt.contrib.tmux import (
        TmuxAttachPhase,
        TmuxContinue,
        TmuxLayoutChange,
        TmuxPause,
    )
    from libvt.screen import CursorShape
    from libvt.terminal import ResyncReason

    # 31-field TMUX_METADATA_FORMAT with cursor_shape, cursor_blinking, keypad_flag,
    # pane_key_mode, and tab-containing pane_title:
    ext_line = (
        "10\t4\t2\t1\t1\t0\t4294967295\t4294967295\t0\t3\t"
        "0\t0\t1\t0\t1\t0\t0\t0\t0\t\t\t50\t2000\t0\t12\t"
        "bar\t0\t1\tExt 2\t/work/repo\tmy\ttitle"
    )
    meta = TmuxPaneMetadata.from_format_line(ext_line)
    assert meta.cursor_shape == CursorShape.BAR
    assert meta.cursor_blinking is False
    assert meta.keypad_flag is True
    assert meta.modify_other_keys == 2
    assert meta.cwd == "/work/repo"
    assert meta.title == "my\ttitle"

    # Bounded history_lines=2 with history_size=50 and stripped bottom rows:
    bounded = decode_tmux_capture(
        ["H48", "H49", "V0", "V1"],
        metadata=meta,
        post_metadata=meta,
        history_lines=2,
    )
    assert bounded.metadata == meta
    assert bounded.post_metadata == meta
    assert "cursor_shape" not in bounded.completeness.unexposed_fields
    assert bounded.terminal.cursor.shape == CursorShape.BAR
    assert bounded.terminal.cursor.blinking is False
    assert bounded.terminal.modes.is_set(Mode.APPLICATION_KEYPAD)
    assert bounded.terminal.modify_other_keys == 2
    assert [r.text for r in bounded.snapshot.history] == ["H48", "H49"]
    assert bounded.snapshot.lines == ("V0", "V1", "", "")
    assert (bounded.snapshot.scrolled_total, bounded.snapshot.evicted_total) == (50, 48)
    assert bounded.snapshot.viewport(2).lines == ("H48", "H49", "V0", "V1")

    with pytest.raises(ValueError, match="history_lines"):
        decode_tmux_capture(["V0"], history_lines=-1)
    with pytest.raises(TypeError, match="history_lines"):
        build_tmux_capture_command("%0", history_lines=True)  # type: ignore[arg-type]

    # TmuxPaneSync: attach -> %layout-change V1/V2 -> %pause -> in-place resync.
    sync = TmuxPaneSync("%1", tmux_version="3.8a", history_lines=5)
    cmd1 = sync.begin_attach()
    cmd2 = _ack_tmux_pause(sync, cmd1, 1)
    assert cmd2 is not None and "-S -5" in cmd2
    _claim_tmux_batch(sync, cmd2, 7)
    nonce1 = cmd2.split(":PRE:", 1)[0].rsplit("'", 1)[1]
    pre1 = (
        "8\t2\t3\t0\t1\t0\t4294967295\t4294967295\t0\t1\t"
        "0\t0\t1\t0\t0\t0\t0\t0\t0\t\t\t0\t200\t0\t1\t"
        "block\t1\t0\tVT10x\t/tmp\tt1"
    )
    blocks1 = [
        [f"{nonce1}:PRE:{pre1}".encode()],
        [f"{nonce1}:CAPTURE".encode()],
        [b"- abc", b"- "],
        [f"{nonce1}:UNTRIMMED".encode()],
        [b"- abc     ", b"- "],
        [f"{nonce1}:SAVED".encode()],
        [b""],
        [f"{nonce1}:SAVED_UNTRIMMED".encode()],
        [b""],
        [f"{nonce1}:POST:{pre1}".encode()],
        [],
        [],
        [b"%1 @1 2 8"],
    ]
    for i, lines_b in enumerate(blocks1, start=8):
        assert (
            sync.handle_event(
                TmuxCommandBlock(
                    timestamp=1,
                    command_number=i,
                    flags=1,
                    lines=tuple(lines_b),
                )
            )
            is None
        )
    assert sync.phase == TmuxAttachPhase.LIVE
    live_term = sync.terminal
    assert live_term is not None
    assert (live_term.rows, live_term.cols) == (2, 8)

    # The visible layout already has the current dimensions.
    assert (
        sync.handle_event(
            TmuxLayoutChange(
                window_id="@1",
                layout="a1b2,20x5,0,0{9x5,0,0,0,10x5,10,0,1}",
                visible_layout="c3d4,8x2,0,0,1",
                raw_flags="*Z",
            )
        )
        is None
    )
    assert (live_term.rows, live_term.cols) == (2, 8)

    # Layout notifications for other panes do not request a baseline.
    assert (
        sync.handle_event(
            TmuxLayoutChange(
                window_id="@2", layout="d0d0,20x5,0,0,5", visible_layout=""
            )
        )
        is None
    )
    assert sync.phase == TmuxAttachPhase.LIVE

    # Inject guest OSC 10 color and OSC 7501 status before resync to prove no leak.
    live_term.feed(
        b"\x1b]10;#ff00aa\x07\x1b]7501;state=working:id=pre-resync:progress=75\x07"
    )
    assert live_term.appearance.fg_rgb == (0xFF, 0x00, 0xAA)
    assert live_term.program_status is not None
    assert live_term.program_status.id == "pre-resync"

    # Flow-control %pause -> %continue resyncs while preserving live_term identity:
    tok_before = live_term.sync_token()
    sync.handle_event(TmuxPause(pane_id="%1"))
    assert sync.phase == TmuxAttachPhase.PAUSED
    resync_cmd1 = sync.handle_event(TmuxContinue(pane_id="%1"))
    assert resync_cmd1 is not None and sync.phase == TmuxAttachPhase.PAUSING
    resync_cmd2 = _ack_tmux_pause(sync, resync_cmd1, 20)
    assert resync_cmd2 is not None and sync.phase == TmuxAttachPhase.CAPTURING
    _claim_tmux_batch(sync, resync_cmd2, 26)
    nonce2 = resync_cmd2.split(":PRE:", 1)[0].rsplit("'", 1)[1]
    pre2 = (
        "12\t3\t6\t0\t1\t0\t4294967295\t4294967295\t0\t2\t"
        "0\t0\t1\t0\t0\t0\t0\t0\t0\t\t\t0\t200\t0\t9\t"
        "underline\t0\t0\tVT10x\t/tmp\tt2"
    )
    blocks2 = [
        [f"{nonce2}:PRE:{pre2}".encode()],
        [f"{nonce2}:CAPTURE".encode()],
        [b"- RESYNC", b"- ROW2", b"- "],
        [f"{nonce2}:UNTRIMMED".encode()],
        [b"- RESYNC      ", b"- ROW2        ", b"- "],
        [f"{nonce2}:SAVED".encode()],
        [b""],
        [f"{nonce2}:SAVED_UNTRIMMED".encode()],
        [b""],
        [f"{nonce2}:POST:{pre2}".encode()],
        [b"!"],
        [],
        [b"%1 @1 3 12"],
    ]
    for i, lines_b in enumerate(blocks2, start=27):
        sync.handle_event(
            TmuxCommandBlock(
                timestamp=2,
                command_number=i,
                flags=1,
                lines=tuple(lines_b),
            )
        )
    assert sync.phase == TmuxAttachPhase.LIVE
    assert sync.terminal is live_term
    assert sync.capture_result is not None and sync.capture_result.terminal is live_term
    assert (live_term.rows, live_term.cols) == (3, 12)
    assert live_term.lines == ("RESYNC!", "ROW2", "")
    assert live_term.cursor.shape == CursorShape.UNDERLINE
    assert live_term.appearance.fg_rgb == live_term.profile.queries.fg_rgb
    assert live_term.program_status is None
    assert live_term.program_statuses == {}
    delta = live_term.changes_since(tok_before)
    assert delta.full_resync is True
    assert delta.resync_reason == ResyncReason.EPOCH_CHANGED

    saved = live_term.committed
    scope = sync.handle_event(
        TmuxLayoutChange(window_id="@1", layout="b992,12x3,0,0,0", visible_layout="")
    )
    assert scope is not None and "list-panes -s" in scope
    assert sync.phase is TmuxAttachPhase.CHECKING_SCOPE
    _claim_tmux_batch(sync, scope, 40)
    assert (
        sync.handle_event(
            TmuxCommandBlock(
                timestamp=2, command_number=41, flags=1, lines=(b"%0 @1 3 12",)
            )
        )
        is None
    )
    assert sync.phase is TmuxAttachPhase.OUT_OF_SCOPE
    assert sync.terminal is live_term and sync.terminal.committed == saved

    # Resync recovers the same handle, then a V2 layout change requests a new capture.
    recover_cmd1 = sync.resync()
    recover_cmd2 = _ack_tmux_pause(sync, recover_cmd1, 50)
    assert recover_cmd2 is not None and sync.phase == TmuxAttachPhase.CAPTURING
    _claim_tmux_batch(sync, recover_cmd2, 56)
    nonce3 = recover_cmd2.split(":PRE:", 1)[0].rsplit("'", 1)[1]
    for i, lines_b in enumerate(blocks2, start=57):
        sync.handle_event(
            TmuxCommandBlock(
                timestamp=3,
                command_number=i,
                flags=1,
                lines=tuple(
                    ln.replace(nonce2.encode("ascii"), nonce3.encode("ascii"))
                    for ln in lines_b
                ),
            )
        )
    assert sync.phase == TmuxAttachPhase.LIVE and sync.terminal is live_term

    # Compare a new V2 layout to the currently installed native frame.
    v2_layout = (
        '{"V":2,"L":{"t":"h","w":30,"h":6,"x":0,"y":0,"c":['
        '{"t":"p","w":14,"h":6,"x":0,"y":0,"i":0,"I":"%0"},'
        '{"t":"p","w":15,"h":6,"x":15,"y":0,"a":true,"i":1,"I":"%1"}]}}'
    )
    layout = TmuxLayoutChange(
        window_id="@1", layout=v2_layout, visible_layout=v2_layout
    )
    held = live_term.committed
    refresh = sync.handle_event(layout)
    assert refresh is not None and "list-panes -s" in refresh
    assert sync.phase == TmuxAttachPhase.PAUSING
    assert sync.terminal is live_term
    assert live_term.committed is held
    assert sync.handle_event(layout) is None


def test_tmux_attach_to_pane_outside_client_session() -> None:
    """A globally valid pane is reachable through its session's control client."""
    from libvt.contrib.tmux import TmuxAttachPhase

    sync = TmuxPaneSync("%8")
    command = sync.begin_attach()
    assert "list-panes -s" in command
    _claim_tmux_batch(sync, command, 1)
    assert (
        sync.handle_event(
            TmuxCommandBlock(
                timestamp=1, command_number=2, flags=1, lines=(b"%0 @0 3 12",)
            )
        )
        is None
    )
    assert (
        sync.handle_event(
            TmuxCommandBlock(timestamp=1, command_number=3, flags=1, lines=(b"%8",))
        )
        is None
    )
    assert sync.phase is TmuxAttachPhase.OUT_OF_SCOPE and sync.terminal is None


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
def test_live_tmux_capture_and_control_checkpoint_agreement() -> None:
    """Automatically adopt tmux's frame across a wrapped resize."""
    import os
    import select
    from collections.abc import Callable

    from libvt.contrib.tmux import (
        TmuxAttachPhase,
        TmuxControlParser,
    )
    from libvt.terminal import ResyncReason

    sock = new_tmux_socket_name()
    proc: subprocess.Popen[bytes] | None = None
    try:
        ver_out = subprocess.run(
            ["tmux", "-V"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-x",
                "4",
                "-y",
                "2",
                "sh",
                "-c",
                "printf '\\033[32mabc\\033[0m'; sleep 30",
            ],
            check=True,
        )
        for _ in range(100):
            chk = subprocess.run(
                ["tmux", "-L", sock, "capture-pane", "-p"],
                check=True,
                capture_output=True,
                text=True,
            )
            if "abc" in chk.stdout:
                break
            time.sleep(0.01)
        else:
            pytest.fail("timed out waiting for abc")

        subprocess.run(
            ["tmux", "-L", sock, "set", "-g", "status", "off"], check=True, timeout=5
        )
        subprocess.run(
            ["tmux", "-L", sock, "set", "-w", "window-size", "manual"],
            check=True,
            timeout=5,
        )
        proc = subprocess.Popen(
            ["tmux", "-L", sock, "-C", "attach-session"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None
        cc_parser = TmuxControlParser()
        sync = TmuxPaneSync("%0", tmux_version=ver_out)
        proc.stdin.write(sync.begin_attach().encode("ascii") + b"\n")
        proc.stdin.flush()

        def _pump_until(pred: Callable[[], bool], timeout: float = 3.0) -> None:
            assert (
                proc is not None and proc.stdin is not None and proc.stdout is not None
            )
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                ready, _, _ = select.select(
                    [proc.stdout], [], [], max(0.0, deadline - time.monotonic())
                )
                if not ready:
                    break
                data = os.read(proc.stdout.fileno(), 65536)
                if not data:
                    break
                for ev in cc_parser.feed(data):
                    nxt = sync.handle_event(ev)
                    if nxt is not None:
                        proc.stdin.write(nxt.encode("ascii") + b"\n")
                        proc.stdin.flush()
                if pred():
                    return
            pytest.fail("timed out waiting for tmux -C checkpoint")

        _pump_until(lambda: sync.phase == TmuxAttachPhase.LIVE)
        assert sync.terminal is not None
        orig_term = sync.terminal

        # Checkpoint 1: compare live-attached terminal against fresh capture bundle.
        cap_cmd = build_tmux_capture_command("%0", tmux_version=ver_out)
        cap1 = cap_cmd.parse(
            subprocess.run(
                ["tmux", "-L", sock, *cap_cmd.argv],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        assert sync.terminal.display_lines == cap1.snapshot.display_lines
        assert sync.terminal.cursor.row == cap1.snapshot.cursor.row
        assert sync.terminal.cursor.col == cap1.snapshot.cursor.col

        before_resize = orig_term.committed
        stamp = orig_term.sync_token()
        proc.stdin.write(b"resize-window -t @0 -x 2 -y 2\n")
        proc.stdin.flush()
        _pump_until(
            lambda: (
                sync.terminal is not None
                and sync.phase == TmuxAttachPhase.LIVE
                and (sync.terminal.rows, sync.terminal.cols) == (2, 2)
            )
        )

        assert sync.terminal is orig_term
        frame = orig_term.committed
        assert frame.lines == ("c", "")
        assert (frame.cursor.row, frame.cursor.col, frame.cursor.pending_wrap) == (
            0,
            1,
            False,
        )
        assert frame[0, 0].style.fg is AnsiColor.GREEN
        assert tuple((row.text, row.wrapped) for row in frame.history) == (
            ("ab", True),
        )
        assert before_resize.lines == ("abc", "")
        assert (
            orig_term.changes_since(stamp).resync_reason is ResyncReason.EPOCH_CHANGED
        )

        subprocess.run(
            [
                "tmux",
                "-L",
                sock,
                "run-shell",
                "-t",
                "%0",
                "true",
            ],
            check=True,
        )
        # Explicit resync preserves Terminal identity and zero passive query replies:
        sync.terminal.feed(b"\x1b[6n\x1b[c")
        assert sync.terminal.drain_replies() == b""
        proc.stdin.write(sync.resync().encode("ascii") + b"\n")
        proc.stdin.flush()
        _pump_until(lambda: sync.phase == TmuxAttachPhase.LIVE)
        assert sync.terminal is orig_term

        cap2 = cap_cmd.parse(
            subprocess.run(
                ["tmux", "-L", sock, *cap_cmd.argv],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        assert sync.terminal.display_lines == cap2.snapshot.display_lines
        assert (sync.terminal.rows, sync.terminal.cols) == (
            cap2.snapshot.rows,
            cap2.snapshot.cols,
        )
        assert sync.terminal.drain_replies() == b""
    finally:
        if proc is not None:
            proc.kill()
            proc.wait()
        subprocess.run(
            ["tmux", "-L", sock, "kill-server"],
            check=False,
            capture_output=True,
        )


@pytest.mark.parametrize(
    ("version", "spelling"),
    [
        ("  tmux 3.6b ", "3.6b"),
        ("tmux 3.8-rc3", "3.8-rc3"),
        ("next-3.9", "next-3.9"),
        ("master", "master"),
        ((3, 6), "3.6"),
    ],
)
def test_capture_query_uses_selected_version(
    version: tuple[int, int] | str, spelling: str
) -> None:
    """The selected native banner survives whole and split version queries."""
    command = build_tmux_capture_command(
        "%0", tmux_version=version, nonce="TEST_NATIVE", include_saved_primary=False
    )
    row = "- ok" if command.flagged else "ok"
    lines = ["TEST_NATIVE:PRE:8\t1\t0\t0", "TEST_NATIVE:CAPTURE", row]
    if command.trim_trailing:
        lines.extend(["TEST_NATIVE:UNTRIMMED", row])
    if command.has_joined:
        lines.extend(["TEST_NATIVE:JOINED", "ok"])
    lines.append("TEST_NATIVE:POST:8\t1\t0\t0")
    assert tmux_profile(version).identity.xtversion == f"tmux {spelling}"
    for result, banner in (
        (command.parse(lines), spelling),
        (command.parse(lines, profile=tmux_profile("3.5a")), "3.5a"),
    ):
        assert result.snapshot.lines == ("ok",)
        term = result.terminal
        for chunk in b"\x1b[>0q":
            term.feed(bytes((chunk,)))
        reply = b"\x1bP>|tmux " + banner.encode("ascii") + b"\x1b\\"
        assert term.drain_replies() == reply
        term.feed(b"\x1b[>0q")
        assert term.drain_replies() == reply


def test_older_tmux_attach_identifies_one_shot_capture() -> None:
    """An unsupported pause request leaves a compatible one-shot path."""
    old = libvt.Terminal(rows=4, cols=32, profile=tmux_profile("3.1c"))
    old.feed(b"\x1b[>0q")
    assert old.drain_replies() == b""
    sync = TmuxPaneSync("%0", tmux_version="tmux 3.1c")
    with pytest.raises(ProtocolError, match=r"3\.2.*build_tmux_capture_command"):
        sync.begin_attach()
    assert sync.phase.value == "unattached"
    assert "list-panes -s" in (TmuxPaneSync("%0", tmux_version="3.2a").begin_attach())


@pytest.mark.parametrize(
    ("version", "text", "z_col", "exact"),
    [
        ("3.1c", "✈️Z", 2, False),
        ("3.4", "✈️ Z", 3, False),
        ("3.4", "界Z", 2, True),
        ("3.4", "界️Z", 2, True),
        ("3.5", "✈️Z", 2, True),
        ("3.8", "✈️ Z", 3, True),
    ],
)
def test_capture_reports_unverified_presentation_widths(
    version: str, text: str, z_col: int, exact: bool
) -> None:
    """Preserve captured cells and qualify columns the older server can lose."""
    cmd = build_tmux_capture_command(
        "%0", tmux_version=version, nonce="WIDTH_120", include_saved_primary=False
    )
    meta = f"WIDTH_120:PRE:8\t1\t{z_col + 1}\t0"
    body = "\x1b[32m" + text
    row = ("- " if cmd.flagged else "") + body
    raw = [meta, "WIDTH_120:CAPTURE", row]
    if cmd.trim_trailing:
        raw.extend(["WIDTH_120:UNTRIMMED", row])
    if cmd.has_joined:
        raw.extend(["WIDTH_120:JOINED", body])
    result = cmd.parse([*raw, meta.replace(":PRE:", ":POST:")])
    assert result.completeness.exact_cells is exact
    assert ("grapheme_widths" in result.completeness.unexposed_fields) is not exact
    snap = result.snapshot
    assert snap[0, z_col].text == "Z"
    assert snap[0, z_col].style.fg == AnsiColor.GREEN
    assert (snap.cursor.row, snap.cursor.col, snap[0].wrapped) == (0, z_col + 1, False)
    result.terminal.feed(b"\rX")
    assert snap[0, 0].text != "X"


def test_capture_width_checks_only_printed_text_in_both_screens() -> None:
    """Inspect the saved primary, skip OSC payloads and retain one-column evidence."""
    meta = TmuxPaneMetadata(cols=4, rows=1, alternate_on=True)
    link = "\x1b]8;;https://example.org/✈️\x1b\\Z\x1b]8;;\x1b\\"
    exact = decode_tmux_capture([link], metadata=meta, tmux_version="3.4")
    assert exact.completeness.exact_cells
    for version, trusted in [(None, False), ("3.4", False), ("3.5", True)]:
        result = decode_tmux_capture(
            [link], metadata=meta, saved_primary_capture=["✈️Z"], tmux_version=version
        )
        assert result.completeness.exact_cells is trusted
        assert result.snapshot.lines == ("Z",)
    narrow = decode_tmux_capture(["✈️"], rows=1, cols=1, tmux_version="3.4")
    assert not narrow.completeness.exact_cells
    cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    phone = decode_tmux_capture(
        ["☎️ Z"], rows=1, cols=5, tmux_version="3.4", profile=cjk
    )
    assert phone.snapshot[0, 3].text == "Z"
    assert "grapheme_widths" in phone.completeness.unexposed_fields
    assert phone.terminal.profile is cjk


def test_tmux_control_buffers_accept_strided_and_empty_multidim_memoryviews() -> None:
    """Control-mode unescape and parser accept strided and empty multi-D views."""
    from libvt.contrib.tmux.control import TmuxControlParser, TmuxExit, TmuxOutput

    empty_2d = memoryview(b"abcd").cast("B", shape=(2, 2))[:0]
    empty_2d_u16 = memoryview(b"12345678").cast("H", shape=(2, 2))[:0]

    # Empty multi-D views return empty bytes/events across repeated calls.
    for empty_view in (empty_2d, empty_2d_u16):
        assert unescape_tmux_control_output(empty_view) == b""
        assert unescape_tmux_control_output(empty_view) == b""

    octal_payload = rb"\033[32mok\015\012"
    octal_backing = bytearray(len(octal_payload) * 2)
    octal_backing[::2] = octal_payload
    with memoryview(octal_backing) as octal_raw, octal_raw[::2] as octal_strided:
        assert unescape_tmux_control_output(octal_strided) == b"\x1b[32mok\r\n"
    octal_backing.append(0)

    octal_rev = memoryview(octal_payload[::-1])[::-1]
    assert unescape_tmux_control_output(octal_rev) == b"\x1b[32mok\r\n"
    octal_rev.release()

    octal_2d_buf = bytearray(rb"\033[32m")
    with (
        memoryview(octal_2d_buf) as octal_2d_raw,
        octal_2d_raw.cast("B", shape=(4, 2)) as octal_2d,
    ):
        assert unescape_tmux_control_output(octal_2d) == b"\x1b[32m"
    octal_2d_buf.append(0)

    parser = TmuxControlParser()
    for empty_view in (empty_2d, empty_2d_u16):
        assert parser.feed(empty_view) == []
        assert parser.feed(empty_view) == []

    output_line = rb"%output %1 \033[32mhi\012" + b"\n"
    line_backing = bytearray(len(output_line) * 2)
    line_backing[::2] = output_line
    with memoryview(line_backing) as line_raw, line_raw[::2] as line_strided:
        assert parser.feed(line_strided) == [
            TmuxOutput(pane_id="%1", data=b"\x1b[32mhi\n")
        ]
    line_backing.append(0)

    exit_line = b"%exit bye\n"
    exit_rev = memoryview(exit_line[::-1])[::-1]
    assert parser.feed(exit_rev) == [TmuxExit(reason="bye")]
    exit_rev.release()

    exit_2d_buf = bytearray(b"%exit ok!\n")
    with (
        memoryview(exit_2d_buf) as exit_2d_raw,
        exit_2d_raw.cast("B", shape=(2, 5)) as exit_2d,
    ):
        assert parser.feed(exit_2d) == [TmuxExit(reason="ok!")]
    exit_2d_buf.append(0)

    empty_2d.release()
    empty_2d_u16.release()


def test_capture_cleared_tabstops_and_missing_field() -> None:
    """Resume from a cleared ruler and from metadata that omits the ruler."""
    short = "18\t2\t0\t0"
    for line, stops, col in ((short + "\t" * 17, (), 17), (short, None, 8)):
        cap = decode_tmux_capture(["", ""], metadata=line)
        assert cap.metadata.pane_tabs == stops
        assert ("pane_tabs" in cap.completeness.unexposed_fields) == (stops is None)
        assert cap.completeness.exact_cells
        cap.terminal.feed(b"\tX")
        assert cap.terminal[0, col].text == "X"
        assert cap.snapshot[0, col].text == " "


@pytest.mark.parametrize(
    ("flag", "modes", "expected"),
    [
        ("", "", None),
        ("0", "2004", False),
        ("1", "", True),
        ("", "1004,2004", True),
        ("", "1004", False),
        ("", "1", None),
    ],
)
def test_capture_bracketed_paste_state(
    flag: str, modes: str, expected: bool | None
) -> None:
    """Prefer an explicit flag and report when the server exposed no mode."""
    fields = [""] * 21
    fields[:4] = ["18", "2", "0", "0"]
    fields[14], fields[19] = flag, modes
    cap = decode_tmux_capture([""], metadata="\t".join(fields))
    assert cap.metadata.bracketed_paste_flag is expected
    assert ("bracketed_paste_flag" in cap.completeness.unexposed_fields) == (
        expected is None
    )
    encoded = cap.terminal.encode(PasteEvent("edit"))
    assert encoded == (b"\x1b[200~edit\x1b[201~" if expected else b"edit")


def test_tmux_process_watch_rechecks_a_capture_once() -> None:
    """A matching process notice during capture does not publish the old frame."""
    from libvt.contrib.tmux import (
        TmuxAttachPhase,
        TmuxCommandBlock,
        TmuxContinue,
        TmuxOutput,
        TmuxPaneSync,
        TmuxPause,
        TmuxSubscriptionChanged,
    )
    from libvt.exc import ProtocolError
    from libvt.terminal import ResyncReason

    sync = TmuxPaneSync("%0", tmux_version="3.8")
    other = TmuxPaneSync("%0", tmux_version="3.8")
    command = sync.watch_process()
    name = command.split("'", 2)[1].split(":", 1)[0]
    other_name = other.watch_process().split("'", 2)[1].split(":", 1)[0]
    assert name != other_name
    assert command == f"refresh-client -B '{name}:%0:#{{pane_pid}},#{{pane_dead}}'"
    assert sync.watch_process() == command

    def update(
        value: str, *, label: str = name, pane: str = "%0"
    ) -> TmuxSubscriptionChanged:
        return TmuxSubscriptionChanged(
            name=label,
            session_id="$0",
            window_id="@0",
            window_index="0",
            pane_id=pane,
            value=value,
        )

    def block(*lines: bytes) -> TmuxCommandBlock:
        return TmuxCommandBlock(timestamp=1, command_number=1, flags=1, lines=lines)

    def begin_capture(locate: str) -> list[TmuxCommandBlock]:
        marker = locate.splitlines()[0].split()[-1].encode("ascii")
        assert sync.handle_event(block(marker)) is None
        assert sync.handle_event(block(b"%0 @0 2 8")) is None
        pause = sync.handle_event(block(b"%0"))
        assert pause is not None and ":pause" in pause
        marker = pause.splitlines()[0].split()[-1].encode("ascii")
        assert sync.handle_event(block(marker)) is None
        assert sync.handle_event(block(b"%pause %0")) is None
        capture = sync.handle_event(block(b"%0"))
        assert capture is not None
        marker = capture.splitlines()[0].split()[-1].encode("ascii")
        assert sync.handle_event(block(marker)) is None
        nonce = capture.split(":PRE:", 1)[0].rsplit("'", 1)[1]
        meta = (
            "8\t2\t3\t0\t1\t0\t4294967295\t4294967295\t0\t1\t"
            "0\t0\t1\t0\t0\t0\t0\t0\t0\t\t\t0\t200\t0\t1\t"
            "block\t1\t0\tVT10x\t/tmp\tpane"
        )
        return [
            block(f"{nonce}:PRE:{meta}".encode()),
            block(f"{nonce}:CAPTURE".encode()),
            block(b"- new", b"- "),
            block(f"{nonce}:UNTRIMMED".encode()),
            block(b"- new     ", b"-         "),
            block(f"{nonce}:SAVED".encode()),
            block(b""),
            block(f"{nonce}:SAVED_UNTRIMMED".encode()),
            block(b""),
            block(f"{nonce}:POST:{meta}".encode()),
            block(),
            block(),
            block(b"%0 @0 2 8"),
        ]

    assert sync.handle_event(update("12,0")) is None
    capture_blocks = begin_capture(sync.begin_attach())
    for reply in capture_blocks[:-1]:
        assert sync.handle_event(reply) is None
    assert sync.handle_event(update("13,0", label=other_name)) is None
    assert sync.handle_event(update("13,0", pane="%1")) is None
    assert sync.handle_event(update("13,invalid")) is None
    assert sync.handle_event(update("12,0")) is None
    assert sync.handle_event(update("14,0")) is None
    assert sync.phase is TmuxAttachPhase.CAPTURING
    assert sync.terminal is None

    retry = sync.handle_event(capture_blocks[-1])
    assert retry is not None and "list-panes -s" in retry
    assert sync.phase is TmuxAttachPhase.PAUSING
    assert sync.terminal is None

    capture_blocks = begin_capture(retry)
    assert sync.handle_event(update("14,0")) is None
    for reply in capture_blocks:
        assert sync.handle_event(reply) is None
    assert sync.phase is TmuxAttachPhase.LIVE
    term = sync.terminal
    assert term is not None
    assert term.committed.lines == ("new", "")
    assert sync.handle_event(TmuxOutput(pane_id="%0", data=b"!")) is None
    old = term.committed
    assert old.lines == ("new!", "")
    token = term.sync_token()
    assert sync.handle_event(update("15,0", label=other_name)) is None
    assert sync.handle_event(update("15,0", pane="%1")) is None
    assert sync.handle_event(update("15,invalid")) is None
    assert sync.handle_event(update("14,0")) is None
    assert sync.phase is TmuxAttachPhase.LIVE

    refresh = sync.handle_event(update("15,0"))
    assert refresh is not None and "list-panes -s" in refresh
    assert sync.phase is TmuxAttachPhase.PAUSING
    assert term.committed is old
    for reply in begin_capture(refresh):
        assert sync.handle_event(reply) is None
    assert sync.phase is TmuxAttachPhase.LIVE
    assert sync.terminal is term
    assert term.committed.lines == ("new", "")
    assert old.lines == ("new!", "")
    assert term.changes_since(token).resync_reason is ResyncReason.EPOCH_CHANGED

    assert sync.handle_event(TmuxPause(pane_id="%0")) is None
    assert sync.handle_event(update("15,1")) is None
    assert sync.phase is TmuxAttachPhase.PAUSED
    assert sync.handle_event(TmuxContinue(pane_id="%0")) is not None
    assert sync.phase is TmuxAttachPhase.PAUSING

    assert sync.unwatch_process() == f"refresh-client -B {name}"
    assert sync.unwatch_process() is None
    assert sync.watch_process() != command

    with pytest.raises(ProtocolError, match=r"3\.2"):
        TmuxPaneSync("%0", tmux_version="3.1c").watch_process()


@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="attached tmux requires a POSIX PTY")
@pytest.mark.parametrize(
    ("stale", "optimized", "no_focus"),
    [
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (False, False, True),
    ],
)
def test_attached_tmux_screen_example(
    stale: bool, optimized: bool, no_focus: bool
) -> None:
    """Exercise the guide against a real attached client and focus policies."""
    binary = shutil.which(os.environ.get("TMUX_BIN", "tmux"))
    if binary is None:
        pytest.skip("tmux binary not installed")
    version = subprocess.check_output([binary, "-V"], text=True, timeout=5).strip()
    if parse_tmux_version(version) < (3, 1):
        pytest.skip("The example requires tmux 3.1 or newer")
    probe_env = dict(os.environ)
    probe_env.pop("TMUX", None)
    probe_env.pop("TMUX_PANE", None)
    probe_env.pop("TMUX_TMPDIR", None)
    probe_socket = new_tmux_socket_name()
    try:
        commands = subprocess.check_output(
            [
                binary,
                "-L",
                probe_socket,
                "-f",
                "/dev/null",
                "list-commands",
                "capture-pane",
            ],
            env=probe_env,
            text=True,
            timeout=5,
        )
    finally:
        subprocess.run(
            [binary, "-L", probe_socket, "-f", "/dev/null", "kill-server"],
            env=probe_env,
            capture_output=True,
            timeout=5,
            check=False,
        )
    flags = commands.partition("[")[2].partition("]")[0]
    if "N" not in flags:
        pytest.skip("tmux capture-pane -N is unavailable")
    script = pathlib.Path(__file__).resolve().parents[1] / "examples/tmux_screens.py"
    args = [sys.executable, str(script), "--tmux", binary]
    if optimized:
        args.insert(1, "-O")
    if stale:
        args.append("--stale-origin")
    if no_focus:
        args.append("--no-focus-on-click")
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=30, check=False
    )
    if stale:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Picker reported release row=2 col=11" in result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "app pane: ARCHIVE LIVE" in result.stdout
        assert "attached copy mode: Ledger entry 00" in result.stdout
        assert "Picker received press, release and key at (2, 3)" in result.stdout
        assert ("mode capture at scroll offset: Ledger entry 00" in result.stdout) == (
            "M" in flags
        )
        assert (
            "focus after click: stayed on archive; transferred via select-pane"
            in result.stdout
        ) == no_focus


async def test_tmux_example_reaps_cancelled_command(tmp_path: pathlib.Path) -> None:
    """Drain full command pipes and reap the child when the caller cancels."""
    if sys.platform == "win32":
        pytest.skip("the tmux guide runs on a POSIX terminal")
    script_path = (
        pathlib.Path(__file__).resolve().parents[1] / "examples/tmux_screens.py"
    )
    spec = importlib.util.spec_from_file_location("_tmux_screens_example", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run_cmd = module._run

    ready = tmp_path / "ready"
    script = (
        "import os, pathlib, sys, time\n"
        "sys.stdout.buffer.write(b'O' * 262144)\n"
        "sys.stderr.buffer.write(b'E' * 262144)\n"
        "ready = pathlib.Path(sys.argv[1])\n"
        "pending = ready.with_suffix('.tmp')\n"
        "pending.write_text(str(os.getpid()))\n"
        "pending.rename(ready)\n"
        "time.sleep(30)\n"
    )
    task = asyncio.create_task(
        run_cmd(sys.executable, "-c", script, str(ready), env=dict(os.environ))
    )
    try:
        async with asyncio.timeout(4):
            while not ready.exists():
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(ready.read_text()), 0)
