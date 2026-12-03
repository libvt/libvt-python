"""Tests for ``Screen`` blitting and ``tmux`` multi-pane window compositing."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time

import pytest

from libvt import Snapshot, Terminal
from libvt._grid import raw_width_bits
from libvt._ucd import WidthRole
from libvt.aio import open_pty
from libvt.contrib.tmux import (
    TmuxPaneMetadata,
    TmuxWindowCaptureResult,
    TmuxWindowLayout,
    TmuxWindowPane,
    build_tmux_window_capture_command,
    build_tmux_window_list_command,
    composite_tmux_window,
    decode_tmux_capture,
    parse_tmux_version,
    parse_tmux_window_layout,
    tmux_profile,
)
from libvt.screen import Screen
from libvt.style import (
    AnsiColor,
    Hyperlink,
    Style,
)
from libvt.testing import format_screen_box, serialize_vt_snapshot
from tests import new_tmux_socket_name


def _assert_screen_cell_invariants(
    target: Screen | Snapshot,
    *,
    allow_wrap: bool = True,
) -> None:
    """Assert packed wide-cell pairing and absence of leaked ``SPACER_HEAD`` cells."""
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


def test_sans_io_layout_parsing_and_sync_committed_handle() -> None:
    """``parse_tmux_window_layout`` and ``composite_tmux_window`` preserve `?2026`."""
    v1 = parse_tmux_window_layout(
        "b25f,13x3,0,0{6x3,0,0,0,6x3,7,0,1}",
        window_id="@9",
        active_pane_id="%1",
    )
    assert (v1.window_id, v1.width, v1.height) == ("@9", 13, 3)
    assert [(p.pane_id, p.left, p.active) for p in v1.panes] == [
        ("%0", 0, False),
        ("%1", 7, True),
    ]

    v2 = parse_tmux_window_layout(
        '{"V":2,"L":{"t":"h","w":13,"h":3,"x":0,"y":0,"c":['
        '{"t":"p","w":6,"h":3,"x":0,"y":0,"i":0,"I":"%0"},'
        '{"t":"p","w":6,"h":3,"x":7,"y":0,"a":true,"i":1,"I":"%1"},'
        '{"t":"p","w":5,"h":2,"x":2,"y":1,"i":2,"z":1,"I":"%2"},'
        '{"t":"p","w":5,"h":2,"x":4,"y":1,"i":3,"z":0,"I":"%3"}]}}'
    )
    assert [p.pane_id for p in v2.panes if p.floating] == ["%3", "%2"]

    # Handle exposing BOTH .terminal (under ?2026 hold) and .snapshot() (live torn
    # frame) must resolve via .terminal.committed so in-flight frames never tear.
    sync_term = Terminal(rows=3, cols=6)
    sync_term.feed(b"STABLE")
    sync_term.feed(b"\x1b[?2026h\rTORN!!")

    class _DualHandle:
        def __init__(self, term: Terminal) -> None:
            self.terminal = term

        def snapshot(self) -> Snapshot:
            return self.terminal.snapshot()

    right_scr = Screen(rows=3, cols=6)
    right_scr.put_text(0, 0, "R-SIDE")
    snap = composite_tmux_window(v1, {"%0": _DualHandle(sync_term), "%1": right_scr})
    assert snap[0].text == "STABLE│R-SIDE"

    # Once ?2026 ends, committed advances to the new frame.
    sync_term.feed(b"\x1b[?2026l")
    snap_after = composite_tmux_window(
        v1, {"%0": _DualHandle(sync_term), "%1": right_scr}
    )
    assert snap_after[0].text == "TORN!!│R-SIDE"

    # Style edge cases: fill=default (no-op) vs fill=terminal (clear), escaped #,
    # and invalid token transactional rollback.
    fmt_layout = TmuxWindowLayout(
        width=14,
        height=3,
        border_status="top",
        panes=(
            TmuxWindowPane(
                "%0",
                left=0,
                top=1,
                width=14,
                height=2,
                active=True,
                active_border_style="fg=green,bg=blue",
                border_format="#[fill=default]#[fg=yellow,bogus_tok]A#[fill=terminal]B",
            ),
        ),
    )
    fmt_snap = composite_tmux_window(fmt_layout, {"%0": Screen(rows=2, cols=14)})
    # Invalid `bogus_tok` rolled back `fg=yellow`; `fill=terminal` cleared bg=blue
    # across cols 2..12 while cols 0..1 kept active border `fg=green,bg=blue`.
    assert fmt_snap[0][0].style == Style(fg=AnsiColor.GREEN, bg=AnsiColor.BLUE)
    assert fmt_snap[0][2].style == Style(fg=AnsiColor.GREEN, bg=AnsiColor.BLUE)
    assert fmt_snap[0][4].style == Style(bg=None)

    list_cmd = build_tmux_window_list_command("@1", nonce="BAD_TEST_1")
    with pytest.raises(ValueError, match="missing tmux window list WIN header"):
        list_cmd.parse(["wrong"])

    cap_cmd = build_tmux_window_capture_command(v1, nonce="BAD_TEST_2")
    with pytest.raises(ValueError, match="missing tmux window capture WIN_POST footer"):
        cap_cmd.parse(["BAD_TEST_2:PANE_START:0"])

    cap_res = decode_tmux_capture(["CAP"], metadata=TmuxPaneMetadata(cols=6, rows=3))
    snap_from_cap = composite_tmux_window(v1, {"%0": cap_res, "%1": right_scr})
    assert snap_from_cap[0].text == "CAP   │R-SIDE"

    # Right-edge pending_wrap cursor visibility differs across tmux 3.7+:
    # tmux <= 3.6 keeps cursor visible at cols - 1; tmux >= 3.7 hides it.
    edge_right = Terminal(rows=3, cols=6)
    edge_right.feed(b"123456")
    assert edge_right.snapshot().cursor.pending_wrap is True
    snap_34 = composite_tmux_window(
        v1, {"%0": sync_term, "%1": edge_right}, tmux_version="3.4"
    )
    snap_38 = composite_tmux_window(
        v1, {"%0": sync_term, "%1": edge_right}, tmux_version="3.8a"
    )
    assert (snap_34.cursor.col, snap_34.cursor.visible) == (12, True)
    assert (snap_38.cursor.col, snap_38.cursor.visible) == (12, False)

    assert snap_34._profile == tmux_profile("3.4")
    assert snap_38._profile.identity.xtversion == "tmux 3.8a"
    override = tmux_profile("3.5a")
    explicit = composite_tmux_window(v1, {}, tmux_version="3.6b", profile=override)
    assert explicit._profile is override

    # V1 layouts omit active-pane flags; WIN_POST active pane ID must flag a
    # focus switch between layout discovery and capture as layout_stable=False.
    v1_active_0 = parse_tmux_window_layout(
        "b25f,13x3,0,0{6x3,0,0,0,6x3,7,0,1}",
        window_id="@0",
        active_pane_id="%0",
    )
    focus_cmd = build_tmux_window_capture_command(
        v1_active_0, tmux_version="3.4", nonce="FOCUS_NONCE"
    )
    assert focus_cmd.argv[-1].endswith("\t#{pane_id}")
    focus_res = focus_cmd.parse(
        [
            "FOCUS_NONCE:PANE_START:0",
            "FOCUS_NONCE_P0:PRE:6\t3\t3\t0",
            "FOCUS_NONCE_P0:CAPTURE",
            "L",
            "",
            "",
            "FOCUS_NONCE_P0:UNTRIMMED",
            "L     ",
            "",
            "",
            "FOCUS_NONCE_P0:JOINED",
            "L",
            "FOCUS_NONCE_P0:POST:6\t3\t3\t0",
            "FOCUS_NONCE:PANE_START:1",
            "FOCUS_NONCE_P1:PRE:6\t3\t3\t0",
            "FOCUS_NONCE_P1:CAPTURE",
            "R",
            "",
            "",
            "FOCUS_NONCE_P1:UNTRIMMED",
            "R     ",
            "",
            "",
            "FOCUS_NONCE_P1:JOINED",
            "R",
            "FOCUS_NONCE_P1:POST:6\t3\t3\t0",
            "FOCUS_NONCE:WIN_POST:@0\t13\t3\t0\tb25f,13x3,0,0{6x3,0,0,0,6x3,7,0,1}\t%1",
        ]
    )
    assert focus_res.layout_stable is False
    assert focus_res.panes["%0"].terminal.profile.identity.xtversion == "tmux 3.4"

    # Versioned border rules:
    # 1) tmux <= 3.5 sizes pane-border-status to wp->sx - 4 (vs wp->sx - 2 on 3.6+).
    # 2) tmux 3.7..3.7c resolves numbered border digits in z-index order (0/1 vs 2).
    bdr_panes = (
        TmuxWindowPane(
            "%0",
            index=0,
            left=0,
            top=1,
            width=18,
            height=8,
            active=False,
            border_style="fg=white",
            active_border_style="fg=green",
            border_format="#[align=right][x]",
        ),
        TmuxWindowPane(
            "%1",
            index=1,
            left=19,
            top=1,
            width=17,
            height=3,
            active=False,
            border_style="fg=white",
            active_border_style="fg=green",
            border_format="#[align=right][x]",
        ),
        TmuxWindowPane(
            "%2",
            index=2,
            left=19,
            top=5,
            width=17,
            height=4,
            active=True,
            border_style="fg=white",
            active_border_style="fg=green",
            border_format="#[align=right][x]",
        ),
    )
    st_layout = TmuxWindowLayout(
        width=36,
        height=9,
        border_status="top",
        border_lines="single",
        panes=bdr_panes,
    )
    snap_st_35 = composite_tmux_window(st_layout, {}, tmux_version="3.5")
    snap_st_36 = composite_tmux_window(st_layout, {}, tmux_version="3.6")
    assert snap_st_35[0].text[13:19] == "[x]──┬"
    assert snap_st_36[0].text[13:19] == "──[x]┬"
    assert snap_st_35[0].text[31:36] == "[x]──"
    assert snap_st_36[0].text[31:36] == "──[x]"

    num_panes = tuple(
        TmuxWindowPane(
            p.pane_id,
            index=p.index,
            left=p.left,
            top=p.top - 1 if p.top == 1 else p.top,
            width=p.width,
            height=p.height + 1 if p.top == 1 else p.height,
            active=p.active,
            border_style=p.border_style,
            active_border_style=p.active_border_style,
        )
        for p in bdr_panes
    )
    num_layout = TmuxWindowLayout(
        width=36,
        height=9,
        border_status="off",
        border_lines="number",
        panes=num_panes,
    )
    for ver_37 in ("3.7", "3.7a", "3.7c"):
        snap_num_37 = composite_tmux_window(num_layout, {}, tmux_version=ver_37)
        assert [snap_num_37[r][18].text for r in range(9)] == ["0"] * 9
        assert [snap_num_37[4][c].text for c in range(19, 36)] == ["1"] * 17
        assert snap_num_37[6][18].style == Style(fg=AnsiColor.GREEN)
        assert snap_num_37[4][20].style == Style(fg=AnsiColor.GREEN)
    for ver_other in ("3.6", "3.8"):
        snap_num_other = composite_tmux_window(num_layout, {}, tmux_version=ver_other)
        assert snap_num_other[6][18].text == "2"
        assert snap_num_other[4][20].text == "2"


def _tmux_version() -> str:
    return subprocess.run(
        ["tmux", "-V"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _start_tmux_session(
    sock: str,
    *,
    cols: int,
    rows: int,
    shell_cmd: str,
) -> None:
    subprocess.run(
        [
            "tmux",
            "-L",
            sock,
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "s",
            "-x",
            str(cols),
            "-y",
            str(rows),
            "sh",
            "-c",
            shell_cmd,
        ],
        check=True,
    )
    _run_tmux(sock, "set-option", "-g", "status", "off")
    _run_tmux(sock, "set-option", "-g", "window-size", "manual")


def _kill_tmux(sock: str) -> None:
    subprocess.run(
        ["tmux", "-L", sock, "kill-server"],
        check=False,
        capture_output=True,
    )


def _run_tmux(sock: str, *args: str) -> str:
    return subprocess.run(
        ["tmux", "-L", sock, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _wait_pane_text(sock: str, pane_id: str, needle: str, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = _run_tmux(sock, "capture-pane", "-J", "-p", "-t", pane_id)
        if needle in out:
            return
        time.sleep(0.01)
    pytest.fail(f"timed out waiting for {needle!r} in {pane_id}")


def _capture_window(
    sock: str,
    target: str = "@0",
    *,
    tmux_version: str = "3.8",
) -> TmuxWindowCaptureResult:
    list_cmd = build_tmux_window_list_command(target)
    layout = list_cmd.parse(_run_tmux(sock, *list_cmd.argv))
    cap_cmd = build_tmux_window_capture_command(layout, tmux_version=tmux_version)
    return cap_cmd.parse(_run_tmux(sock, *cap_cmd.argv))


async def _attach_and_capture_both(
    sock: str,
    *,
    rows: int,
    cols: int,
    sentinel: str,
    tmux_version: str,
    tmux_client_flags: tuple[str, ...] = (),
    term_env: str = "xterm-256color",
) -> tuple[TmuxWindowCaptureResult, Snapshot]:
    """Attach live ``tmux`` client in ``open_pty`` and capture window while attached."""
    env = {**os.environ, "TERM": term_env}
    async with open_pty(
        ("tmux", *tmux_client_flags, "-L", sock, "attach-session", "-t", "s", "-r"),
        rows=rows,
        cols=cols,
        env=env,
    ) as sess:
        await sess.wait_for(sentinel, timeout=3.0)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            gen_before = sess.terminal.committed.generation
            await asyncio.sleep(0.04)
            if (
                sess.terminal.committed.generation == gen_before
                and not sess.terminal._sync_hold_pending
            ):
                break
        win_res = await asyncio.to_thread(
            _capture_window,
            sock,
            tmux_version=tmux_version,
        )
        return win_res, sess.terminal.committed


def _assert_window_matches_pty(win_snap: Snapshot, pty_snap: Snapshot) -> None:
    """Assert cell grid, wraps, SGR ``styles:``, hyperlink URIs, and cursor match."""
    _assert_screen_cell_invariants(win_snap, allow_wrap=True)
    assert (win_snap.rows, win_snap.cols) == (pty_snap.rows, pty_snap.cols)
    assert [r.wrapped for r in win_snap] == [r.wrapped for r in pty_snap]
    assert format_screen_box(win_snap) == format_screen_box(pty_snap)

    win_body = serialize_vt_snapshot(win_snap).splitlines()[1:]
    pty_body = serialize_vt_snapshot(pty_snap).splitlines()[1:]
    assert win_body == pty_body

    for r in range(win_snap.rows):
        for c in range(win_snap.cols):
            wc = win_snap[r][c]
            pc = pty_snap[r][c]
            assert wc.width_role == pc.width_role, f"width_role mismatch at ({r}, {c})"
            assert (wc.text or " ") == (pc.text or " "), f"text mismatch at ({r}, {c})"
            assert wc.style == pc.style, f"style mismatch at ({r}, {c})"
            w_uri = None if wc.hyperlink is None else wc.hyperlink.uri
            p_uri = None if pc.hyperlink is None else pc.hyperlink.uri
            assert w_uri == p_uri, f"hyperlink URI mismatch at ({r}, {c})"

    assert (
        win_snap.cursor.row,
        win_snap.cursor.col,
        win_snap.cursor.visible,
    ) == (
        pty_snap.cursor.row,
        pty_snap.cursor.col,
        pty_snap.cursor.visible,
    )


_SKIP_LIVE_TMUX = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("tmux") is None,
    reason="POSIX PTY and tmux binary required",
)


@pytest.mark.integration
@_SKIP_LIVE_TMUX
async def test_live_tmux_pty_parity_three_pane_across_client_depths() -> None:
    """3-pane ``T``-junction matches unmodified ``tmux`` across 16/256/RGB clients."""
    sock = new_tmux_socket_name()
    w_cols, w_rows = 34, 10
    try:
        ver_out = _tmux_version()
        _start_tmux_session(sock, cols=w_cols, rows=w_rows, shell_cmd="sleep 60")
        _run_tmux(
            sock,
            "set-option",
            "-as",
            "terminal-features",
            ",xterm*:hyperlinks",
        )

        _run_tmux(
            sock,
            "split-window",
            "-h",
            "-t",
            "%0",
            "sh",
            "-c",
            (
                "printf '\\033[4;48;2;20;40;60;38;2;240;220;100mRIGHT-TOP\\033[0m\\r\\n"
                "漢字テスト P1_OK'; sleep 60"
            ),
        )
        _run_tmux(
            sock,
            "split-window",
            "-v",
            "-t",
            "%1",
            "sh",
            "-c",
            "printf '\\033[7;36mBOT-R\\033[0m end P2_OK'; sleep 60",
        )
        _run_tmux(
            sock,
            "respawn-pane",
            "-k",
            "-t",
            "%0",
            "sh",
            "-c",
            (
                "printf '\\033[1;38;5;208mTOP-L\\033[0m 日本語\\r\\n"
                "wrap_long_alpha_beta_gamma\\r\\n"
                "界\\033]8;id=lnk1;https://libvt.git-pull.com\\033\\\\"
                "DOCS\\033]8;;\\033\\\\ P0_OK'; sleep 60"
            ),
        )
        _wait_pane_text(sock, "%0", "P0_OK")
        _wait_pane_text(sock, "%1", "P1_OK")
        _wait_pane_text(sock, "%2", "P2_OK")

        # 1) Test default 16-color and `-2` 256-color clients on unmodified `theme`:
        # `capture-pane -e` preserves 24-bit RGB losslessly while non-RGB TTY clients
        # quantize 24-bit pane SGR, so exercise 16/256-color pane SGR here.
        _run_tmux(
            sock,
            "respawn-pane",
            "-k",
            "-t",
            "%1",
            "sh",
            "-c",
            (
                "printf '\\033[4;48;5;235;38;5;221mRIGHT-TOP\\033[0m\\r\\n"
                "漢字テスト P1_Q'; sleep 60"
            ),
        )
        _wait_pane_text(sock, "%1", "P1_Q")
        for client_flags in ((), ("-2",)):
            _run_tmux(sock, "select-pane", "-t", "%0")
            win_res_q, pty_snap_q = await _attach_and_capture_both(
                sock,
                rows=w_rows,
                cols=w_cols,
                sentinel="P1_Q",
                tmux_version=ver_out,
                tmux_client_flags=client_flags,
            )
            assert win_res_q.layout_stable is True
            _assert_window_matches_pty(win_res_q.snapshot, pty_snap_q)

        # 2) Test 24-bit RGB client (`-T RGB,hyperlinks`) with 24-bit RGB pane SGR +
        # unmodified 24-bit `theme detect` X11 border colors (`gray70` / `yellowgreen`).
        _run_tmux(
            sock,
            "set-option",
            "-as",
            "terminal-features",
            ",xterm*:RGB",
        )
        _run_tmux(
            sock,
            "respawn-pane",
            "-k",
            "-t",
            "%1",
            "sh",
            "-c",
            (
                "printf '\\033[4;48;2;20;40;60;38;2;240;220;100mRIGHT-TOP\\033[0m\\r\\n"
                "漢字テスト P1_R'; sleep 60"
            ),
        )
        _wait_pane_text(sock, "%1", "P1_R")
        for active_pane in ("%2", "%0"):
            _run_tmux(sock, "select-pane", "-t", active_pane)
            win_res, pty_snap = await _attach_and_capture_both(
                sock,
                rows=w_rows,
                cols=w_cols,
                sentinel="P1_R",
                tmux_version=ver_out,
                tmux_client_flags=("-T", "RGB,hyperlinks"),
            )
            assert win_res.layout_stable is True
            _assert_window_matches_pty(win_res.snapshot, pty_snap)

            doc_row = win_res.snapshot[3]
            doc_col = next(c for c, cell in enumerate(doc_row) if cell.text == "D")
            assert doc_col == 2
            if parse_tmux_version(ver_out) >= (3, 4):
                assert doc_row[doc_col].hyperlink == Hyperlink(
                    uri="https://libvt.git-pull.com",
                    id="lnk1",
                )
            else:
                assert doc_row[doc_col].hyperlink is None
            assert any(r.wrapped for r in win_res.panes["%0"].snapshot)
            assert not any(r.wrapped for r in win_res.snapshot)

            # 1-round-trip capture via parse_tmux_window_layout + include_layout=True.
            raw_wlayout = _run_tmux(
                sock, "display-message", "-p", "-t", "@0", "#{window_layout}"
            ).strip()
            seeded = parse_tmux_window_layout(raw_wlayout, window_id="@0")
            one_rt_cmd = build_tmux_window_capture_command(
                seeded,
                tmux_version=ver_out,
                include_layout=True,
            )
            one_rt_res = one_rt_cmd.parse(_run_tmux(sock, *one_rt_cmd.argv))
            assert one_rt_res.layout_stable is True
            assert format_screen_box(one_rt_res.snapshot) == format_screen_box(
                win_res.snapshot
            )
    finally:
        _kill_tmux(sock)


@pytest.mark.integration
@_SKIP_LIVE_TMUX
async def test_live_tmux_pty_parity_two_pane_splits_and_full_width_wrap() -> None:
    """2-pane half-colors, ``pending_wrap`` cursor, and full-width ``│W`` wrap."""
    sock = new_tmux_socket_name()
    w_cols, w_rows = 25, 8
    try:
        ver_out = _tmux_version()
        _start_tmux_session(
            sock,
            cols=w_cols,
            rows=w_rows,
            shell_cmd="printf 'ABCDEFGHIJKL'; sleep 60",
        )
        _run_tmux(
            sock,
            "split-window",
            "-h",
            "-t",
            "%0",
            "sh",
            "-c",
            "printf '123456789012'; sleep 60",
        )
        _run_tmux(sock, "select-layout", "even-horizontal")
        _wait_pane_text(sock, "%0", "ABCDEFGHIJKL")
        _wait_pane_text(sock, "%1", "123456789012")

        # %0 active: pending_wrap places cursor visibly on interior divider (col 12).
        _run_tmux(sock, "select-pane", "-t", "%0")
        win_left, pty_left = await _attach_and_capture_both(
            sock,
            rows=w_rows,
            cols=w_cols,
            sentinel="123456789012",
            tmux_version=ver_out,
            tmux_client_flags=("-2",),
        )
        _assert_window_matches_pty(win_left.snapshot, pty_left)
        assert (win_left.snapshot.cursor.col, win_left.snapshot.cursor.visible) == (
            12,
            True,
        )

        # Switching active pane between list_cmd and cap_cmd marks layout_stable=False
        # even on tmux < 3.8 where V1 window_layout omits active-pane flags.
        _run_tmux(sock, "select-pane", "-t", "%0")
        saved_list = build_tmux_window_list_command("@0")
        saved_layout = saved_list.parse(_run_tmux(sock, *saved_list.argv))
        _run_tmux(sock, "select-pane", "-t", "%1")
        stale_cap = build_tmux_window_capture_command(
            saved_layout, tmux_version=ver_out
        )
        stale_res = stale_cap.parse(_run_tmux(sock, *stale_cap.argv))
        assert stale_res.layout_stable is False

        # %1 active: pending_wrap at right window edge hides cursor on tmux >= 3.7
        # and keeps cursor visible at cols - 1 on tmux <= 3.6.
        _run_tmux(sock, "select-pane", "-t", "%1")
        win_right, pty_right = await _attach_and_capture_both(
            sock,
            rows=w_rows,
            cols=w_cols,
            sentinel="123456789012",
            tmux_version=ver_out,
            tmux_client_flags=("-2",),
        )
        _assert_window_matches_pty(win_right.snapshot, pty_right)
        assert win_right.snapshot.cursor.visible is (
            parse_tmux_version(ver_out) < (3, 7)
        )

        # Switch to even-vertical and write a >25-col soft-wrapping line into %0 to
        # verify full-width `│W` soft-wrap preservation across attached PTY!
        _run_tmux(sock, "select-layout", "even-vertical")
        _run_tmux(
            sock,
            "respawn-pane",
            "-k",
            "-t",
            "%0",
            "sh",
            "-c",
            "printf 'ABCDEFGHIJKLMNOPQRSTUVWXYZ_WRAP_END'; sleep 60",
        )
        _wait_pane_text(sock, "%0", "WRAP_END")
        for active_pane in ("%0", "%1"):
            _run_tmux(sock, "select-pane", "-t", active_pane)
            win_v, pty_v = await _attach_and_capture_both(
                sock,
                rows=w_rows,
                cols=w_cols,
                sentinel="WRAP_END",
                tmux_version=ver_out,
                tmux_client_flags=("-2",),
            )
            _assert_window_matches_pty(win_v.snapshot, pty_v)
            assert win_v.snapshot[0].wrapped is True
            assert pty_v[0].wrapped is True
    finally:
        _kill_tmux(sock)


@pytest.mark.integration
@_SKIP_LIVE_TMUX
async def test_live_tmux_pty_parity_zoomed_off_and_border_status_top() -> None:
    """Zoomed pane matches live ``tmux`` both with status ``off`` and ``top``."""
    sock = new_tmux_socket_name()
    w_cols, w_rows = 26, 7
    try:
        ver_out = _tmux_version()
        _start_tmux_session(
            sock,
            cols=w_cols,
            rows=w_rows,
            shell_cmd="printf 'UNZOOM_P0'; sleep 60",
        )
        _wait_pane_text(sock, "%0", "UNZOOM_P0")
        _run_tmux(
            sock,
            "split-window",
            "-h",
            "-t",
            "%0",
            "sh",
            "-c",
            (
                "printf '\\033]2;zoom-title\\033\\\\"
                "\\033[1;35mZOOM_ACTIVE_P1_LONG_WRAPPING_TEXT\\033[0m 日本'; sleep 60"
            ),
        )
        _wait_pane_text(sock, "%1", "ZOOM_ACTIVE_P1")
        _run_tmux(sock, "resize-pane", "-Z", "-t", "%1")

        # 1) Zoomed with pane-border-status off.
        win_zoom, pty_zoom = await _attach_and_capture_both(
            sock,
            rows=w_rows,
            cols=w_cols,
            sentinel="ZOOM_ACTIVE_P1",
            tmux_version=ver_out,
            tmux_client_flags=("-2",),
        )
        assert win_zoom.zoomed is True
        _assert_window_matches_pty(win_zoom.snapshot, pty_zoom)
        assert "UNZOOM_P0" not in "\n".join(win_zoom.snapshot.lines)

        # 2) Zoomed with pane-border-status top (row 0 draws zoomed status bar!).
        _run_tmux(sock, "set-window-option", "pane-border-status", "top")
        win_zoom_st, pty_zoom_st = await _attach_and_capture_both(
            sock,
            rows=w_rows,
            cols=w_cols,
            sentinel="ZOOM_ACTIVE_P1",
            tmux_version=ver_out,
            tmux_client_flags=("-2",),
        )
        assert win_zoom_st.zoomed is True
        _assert_window_matches_pty(win_zoom_st.snapshot, pty_zoom_st)
        assert "zoom-title" in win_zoom_st.snapshot[0].text
    finally:
        _kill_tmux(sock)


@pytest.mark.integration
@_SKIP_LIVE_TMUX
async def test_live_tmux_pty_parity_border_lines_and_border_status_top() -> None:
    """``pane-border-lines`` and ``pane-border-status top`` match live ``tmux``."""
    sock = new_tmux_socket_name()
    w_cols, w_rows = 36, 9
    try:
        ver_out = _tmux_version()
        _start_tmux_session(
            sock,
            cols=w_cols,
            rows=w_rows,
            shell_cmd="printf '\\033]2;alpha\\033\\\\BDR_P0'; sleep 60",
        )
        _run_tmux(
            sock,
            "split-window",
            "-h",
            "-t",
            "%0",
            "sh",
            "-c",
            "printf '\\033]2;beta\\033\\\\BDR_P1'; sleep 60",
        )
        _run_tmux(
            sock,
            "split-window",
            "-v",
            "-t",
            "%1",
            "sh",
            "-c",
            "printf '\\033]2;gamma\\033\\\\BDR_P2'; sleep 60",
        )
        _wait_pane_text(sock, "%0", "BDR_P0")
        _wait_pane_text(sock, "%1", "BDR_P1")
        _wait_pane_text(sock, "%2", "BDR_P2")

        for line_mode in ("heavy", "double", "simple", "number"):
            _run_tmux(sock, "set-window-option", "pane-border-lines", line_mode)
            win_res, pty_snap = await _attach_and_capture_both(
                sock,
                rows=w_rows,
                cols=w_cols,
                sentinel="BDR_P2",
                tmux_version=ver_out,
                tmux_client_flags=("-2",),
            )
            _assert_window_matches_pty(win_res.snapshot, pty_snap)

        _run_tmux(sock, "set-window-option", "pane-border-lines", "single")
        _run_tmux(sock, "set-window-option", "pane-border-status", "top")
        win_default_fmt, pty_default_fmt = await _attach_and_capture_both(
            sock,
            rows=w_rows,
            cols=w_cols,
            sentinel="BDR_P2",
            tmux_version=ver_out,
            tmux_client_flags=("-2",),
        )
        _assert_window_matches_pty(win_default_fmt.snapshot, pty_default_fmt)

        _run_tmux(
            sock,
            "set-window-option",
            "pane-border-format",
            (
                "#{?pane_active,#[reverse],}#[fg=yellow,bold]#P:#T#[default]"
                "#[align=right]#[range=user|close][x]#[norange]"
            ),
        )
        win_custom_fmt, pty_custom_fmt = await _attach_and_capture_both(
            sock,
            rows=w_rows,
            cols=w_cols,
            sentinel="BDR_P2",
            tmux_version=ver_out,
            tmux_client_flags=("-2",),
        )
        _assert_window_matches_pty(win_custom_fmt.snapshot, pty_custom_fmt)
    finally:
        _kill_tmux(sock)
