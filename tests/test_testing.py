"""Tests for ``libvt.testing`` utilities and ``libvt.pytest_plugin`` fixtures."""

from __future__ import annotations

import os
import pathlib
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
from libvt.terminal import FlightRecorder, Terminal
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


def test_cli_stream_scrollback_wrap_without_ctrl_l_history_bleed() -> None:
    """Recover 2-row macOS soft-wrap spill without resurrecting ``Ctrl-L`` history."""
    scrubs = [
        (r"pid=\d+", "pid=<PID>"),
        (r"/(?:private/var/folders|tmp)/\S+", "<TMP>"),
    ]
    t_linux = Terminal(rows=2, cols=28)
    t_linux.feed(b"pid=\x1b[33m912\x1b[0m /tmp/run-1\r\nready")
    t_macos = Terminal(rows=2, cols=28)
    t_macos.feed(b"pid=\x1b[33m104829\x1b[0m /private/var/folders/run-1\r\nready")
    out_linux = serialize_vt_snapshot(t_linux, scrubbers=scrubs)
    out_macos = serialize_vt_snapshot(t_macos, scrubbers=scrubs)
    assert out_linux == out_macos
    assert "r0[4..9]: fg=yellow" in out_linux

    t_macos_red = Terminal(rows=2, cols=28)
    t_macos_red.feed(b"pid=\x1b[31m104829\x1b[0m /private/var/folders/run-1\r\nready")
    assert serialize_vt_snapshot(t_macos_red, scrubbers=scrubs) != out_linux

    t_clear = Terminal(rows=4, cols=20)
    for i in range(5):
        t_clear.feed(f"old-history-{i}\r\n".encode())
    t_clear.feed(b"\x1b[2J\x1b[Hpid=912\r\nready")
    cleared_snap = serialize_vt_snapshot(t_clear, scrubbers=scrubs)
    assert "old-history" not in cleared_snap
    assert "cursor=(1,5,vis=True)" in cleared_snap


def test_2d_alt_screen_tui_slack_absorption_preserves_borders() -> None:
    """2D ``CSI H`` TUIs absorb token width delta without wrapping borders."""
    t_clock = Terminal(rows=3, cols=33)
    t_clock.feed(
        b"\x1b[?1049h\x1b[H"
        + "┌───────────────────────────────┐\r\n".encode()
        + "│Title               Clock 12:34│\r\n".encode()
        + "└───────────────────────────────┘".encode()
    )
    s_clock = serialize_vt_snapshot(t_clock, scrubbers=[(r"\d{2}:\d{2}", "<TIME>")])
    assert "│┌───────────────────────────────┐│" in s_clock
    assert "││Title              Clock <TIME>││" in s_clock

    t_pane_a = Terminal(rows=3, cols=30)
    t_pane_a.feed(
        b"\x1b[?1049h\x1b[H"
        + "┌──────────────┬─────────────┐\r\n".encode()
        + "│ pid=912      │ status: OK  │\r\n".encode()
        + "└──────────────┴─────────────┘".encode()
    )
    t_pane_b = Terminal(rows=3, cols=30)
    t_pane_b.feed(
        b"\x1b[?1049h\x1b[H"
        + "┌──────────────┬─────────────┐\r\n".encode()
        + "│ pid=104829   │ status: OK  │\r\n".encode()
        + "└──────────────┴─────────────┘".encode()
    )
    sa = serialize_vt_snapshot(t_pane_a, scrubbers=[(r"pid=\d+", "pid=<PID>")])
    sb = serialize_vt_snapshot(t_pane_b, scrubbers=[(r"pid=\d+", "pid=<PID>")])
    assert sa == sb

    t_unbordered_a = Terminal(rows=2, cols=26)
    t_unbordered_a.feed(b"\x1b[?1049h\x1b[H\x1b[1;36m[API]\x1b[0m  PID=2215012")
    t_unbordered_b = Terminal(rows=2, cols=26)
    t_unbordered_b.feed(b"\x1b[?1049h\x1b[H\x1b[1;36m[API]\x1b[0m  PID=412")
    s_unb_a = serialize_vt_snapshot(
        t_unbordered_a, scrubbers=[(r"PID=\d+", "PID=<PID>")]
    )
    s_unb_b = serialize_vt_snapshot(
        t_unbordered_b, scrubbers=[(r"PID=\d+", "PID=<PID>")]
    )
    assert s_unb_a == s_unb_b
    assert "│[API]  PID=<PID>          │" in s_unb_a


def test_2d_only_slack_preserves_primary_streams_and_bordered_2d_cells() -> None:
    """Primary streams keep surrounding spaces; 2D slack applies only inside boxes."""
    t_indent = Terminal(rows=1, cols=80)
    t_indent.feed(b"    Full debug log: /tmp/pytest-of-runner/pytest-12/sync.log")
    s_indent = serialize_vt_snapshot(
        vt_screen(t_indent, scrubbers=[(r"/tmp/\S+", "<LOG>")])
    )
    assert f"│    Full debug log: <LOG>{' ' * 55}│" in s_indent
    assert "cursor=(0,25,vis=True)" in s_indent

    retry_snaps: list[str] = []
    for dur in (b"0.1s", b"10.2s", b"100.2s"):
        t_retry = Terminal(rows=1, cols=60)
        t_retry.feed(b"  - hung-repo  (" + dur + b" elapsed)  [retry]")
        retry_snaps.append(
            serialize_vt_snapshot(
                vt_screen(t_retry, scrubbers=[(r"\d+\.\ds", "<DUR>")])
            )
        )
    assert retry_snaps[0] == retry_snaps[1] == retry_snaps[2]
    assert "│  - hung-repo  (<DUR> elapsed)  [retry]" in retry_snaps[0]

    path_scrub = [(r"/(?:private/var/folders|tmp)/\S+", "<TMP>")]
    t_short_log = Terminal(rows=2, cols=36)
    t_short_log.feed(b"Saved /tmp/a  -- see details")
    t_wrapped_log = Terminal(rows=2, cols=36)
    t_wrapped_log.feed(
        b"Saved /private/var/folders/zz/abcdef1234567890/a  -- see details"
    )
    s_short_log = serialize_vt_snapshot(vt_screen(t_short_log, scrubbers=path_scrub))
    s_wrapped_log = serialize_vt_snapshot(
        vt_screen(t_wrapped_log, scrubbers=path_scrub)
    )
    assert s_short_log == s_wrapped_log
    assert "│Saved <TMP>  -- see details         │" in s_short_log

    # Symmetric unbordered primary rows preserve double-space gaps regardless of delta.
    pid_scrub = [(r"pid=\d+", "pid=<PID>")]
    t_sym_short = Terminal(rows=1, cols=20)
    t_sym_short.feed(b"pid=42  OK")
    t_sym_long = Terminal(rows=1, cols=20)
    t_sym_long.feed(b"pid=123456  OK")
    s_sym_short = serialize_vt_snapshot(vt_screen(t_sym_short, scrubbers=pid_scrub))
    s_sym_long = serialize_vt_snapshot(vt_screen(t_sym_long, scrubbers=pid_scrub))
    assert s_sym_short == s_sym_long
    assert "│pid=<PID>  OK       │" in s_sym_short

    # Unbordered alt-screen full-width row preserves interior spacing.
    t_alt_full = Terminal(rows=1, cols=18)
    t_alt_full.feed(b"\x1b[?1049h\x1b[H[API]  PID=2215012")
    s_alt_full = serialize_vt_snapshot(
        vt_screen(t_alt_full, scrubbers=[(r"PID=\d+", "PID=<PID>")])
    )
    assert "│[API]  PID=<PID>  │" in s_alt_full
    assert "cursor=(0,16,vis=True)" in s_alt_full

    # Tight 1-space and 0-space bordered 2D cells and multi-scrubber 2D rows.
    worker_snaps: list[str] = []
    for pid_b in (b"9     ", b"48291 ", b"482910"):
        t_w = Terminal(rows=3, cols=25)
        t_w.feed(
            b"\x1b[?1049h\x1b[H"
            + "┌───────────────────────┐\r\n".encode()
            + b"\xe2\x94\x82 worker  pid="
            + pid_b
            + b" OK \xe2\x94\x82\r\n"
            + "└───────────────────────┘".encode()
        )
        worker_snaps.append(serialize_vt_snapshot(vt_screen(t_w, scrubbers=pid_scrub)))
    assert worker_snaps[0] == worker_snaps[1] == worker_snaps[2]

    t_tight_1_a = Terminal(rows=1, cols=34)
    t_tight_1_a.feed("\x1b[?1049h\x1b[H│ path=/tmp/very/long/dir │ ok   │".encode())
    t_tight_1_b = Terminal(rows=1, cols=34)
    t_tight_1_b.feed("\x1b[?1049h\x1b[H│ path=/tmp/a             │ ok   │".encode())
    assert serialize_vt_snapshot(
        vt_screen(t_tight_1_a, scrubbers=path_scrub)
    ) == serialize_vt_snapshot(vt_screen(t_tight_1_b, scrubbers=path_scrub))

    zero_margin_scrub = [(r"/tmp/[a-z/]+", "<TMP>")]
    t_tight_0_a = Terminal(rows=1, cols=25)
    t_tight_0_a.feed("\x1b[?1049h\x1b[H│path=/tmp/very/long/dir│".encode())
    t_tight_0_b = Terminal(rows=1, cols=25)
    t_tight_0_b.feed("\x1b[?1049h\x1b[H│path=/tmp/a            │".encode())
    assert serialize_vt_snapshot(
        vt_screen(t_tight_0_a, scrubbers=zero_margin_scrub)
    ) == serialize_vt_snapshot(vt_screen(t_tight_0_b, scrubbers=zero_margin_scrub))

    multi_scrub = [(r"pid=\d+", "pid=<PID>"), (r"\d+\.\ds", "<DUR>")]
    t_multi_a = Terminal(rows=1, cols=27)
    t_multi_a.feed("\x1b[?1049h\x1b[H├ pid=9      │ 0.1s     ┤".encode())
    t_multi_b = Terminal(rows=1, cols=27)
    t_multi_b.feed("\x1b[?1049h\x1b[H├ pid=482910 │ 100.2s   ┤".encode())
    assert serialize_vt_snapshot(
        vt_screen(t_multi_a, scrubbers=multi_scrub)
    ) == serialize_vt_snapshot(vt_screen(t_multi_b, scrubbers=multi_scrub))

    composed_scrub = [(r"/tmp/[^/]+", "<TMP>"), (r"run-\d+", "run-<ID>")]
    t_comp_a = Terminal(rows=1, cols=32)
    t_comp_a.feed("\x1b[?1049h\x1b[H│ /tmp/abcdef123/run-1   OK │".encode())
    t_comp_b = Terminal(rows=1, cols=32)
    t_comp_b.feed("\x1b[?1049h\x1b[H│ /tmp/x/run-999999      OK │".encode())
    assert serialize_vt_snapshot(
        vt_screen(t_comp_a, scrubbers=composed_scrub)
    ) == serialize_vt_snapshot(vt_screen(t_comp_b, scrubbers=composed_scrub))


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
        "t1, t2 = Terminal(rows=1, cols=18), Terminal(rows=1, cols=18); "
        "t1.feed('\\x1b[?1049h\\x1b[H│ pid=48210 \\x1b[1;32mPASS\\x1b[0m │'.encode()); "
        "t2.feed('\\x1b[?1049h\\x1b[H│ pid=9     \\x1b[1;31mFAIL\\x1b[0m │'.encode()); "
        "sc = [(r'pid=\\d+', 'pid=<PID>')]; "
        "s1 = serialize_vt_snapshot(vt_screen(t1, scrubbers=sc)); "
        "s2 = serialize_vt_snapshot(vt_screen(t2, scrubbers=sc)); "
        "diff = format_vt_diff_lines(s2, s1); "
        "assert \"row 0 cols 12..16: 'PASS' -> 'FAIL'\" in diff[0], diff"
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
