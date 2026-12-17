"""tmux pane profiles, captured pane text, control-mode records and live panes."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import pathlib
import shutil
import subprocess
import time
from collections.abc import Iterator

import pytest

from libvt import Config, Profile, Terminal, spawn
from libvt.config import UnicodeBehavior
from libvt.contrib import tmux
from libvt.errors import ProtocolError
from libvt.frame import Frame
from libvt.profiles import XTERM
from libvt.style import AnsiColor
from libvt.testing import serialize_vt_snapshot


def test_capture_reports_hidden_continuation_state() -> None:
    """Exact current cells still leave native input history unknown."""
    captured = tmux.decode_capture(b"\x1b[32mwatch #\n", rows=1, cols=16)
    assert captured.fidelity.exact_cells
    assert captured.frame.lines == ("watch #",)
    assert {
        "preceding_graphic",
        "grapheme_continuation",
        "utf8_prefix",
    } <= captured.fidelity.unavailable


@pytest.mark.parametrize("mode", [47, 1047, 1049])
@pytest.mark.parametrize(
    ("version", "cols", "primary", "typed", "entered_at", "painted", "ends_at"),
    [
        pytest.param(
            "3.4",
            6,
            "\x1b[2;3HA",
            "",
            (1, 3),
            ("", "   B", ""),
            (1, 4),
            id="tmux-enters-at-the-active-cursor",
        ),
        pytest.param(
            "3.4",
            4,
            "\x1b[?7l\x1b[2;4HA",
            "",
            (1, 3),
            ("", "   B", ""),
            (1, 3),
            id="tmux-enters-at-the-last-column",
        ),
        pytest.param(
            "3.4",
            6,
            "\x1b[2;3HA",
            "\x1b[H",
            (1, 3),
            ("B", "", ""),
            (0, 1),
            id="tmux-explicit-home",
        ),
        pytest.param(
            None,
            6,
            "\x1b[2;3HA",
            "",
            (0, 0),
            ("B", "", ""),
            (0, 1),
            id="default-enters-at-home",
        ),
    ],
)
def test_alternate_entry_cursor_follows_the_profile(
    mode: int,
    version: str | None,
    cols: int,
    primary: str,
    typed: str,
    entered_at: tuple[int, int],
    painted: tuple[str, ...],
    ends_at: tuple[int, int],
) -> None:
    """A tmux pane enters the alternate screen where its cursor was.

    The default profile enters at the top left corner. Leaving restores the
    primary screen untouched.
    """
    config = Config(profile=tmux.profile(version)) if version else Config()
    term = Terminal(rows=3, cols=cols, config=config)
    term.feed_text(primary)
    original = term.frame
    entry = f"\x1b[?{mode}h"
    term.feed_text(entry)
    entering = term.frame
    assert entering.buffer_kind == "alternate"
    assert entering.lines == ("", "", "")
    assert entering.cursor is not None
    assert entering.cursor.position == entered_at

    term.feed_text(typed + "\x1b[32mB\x1b[0m")
    term.feed_text(entry)
    rendered = term.frame
    assert rendered.lines == painted
    assert rendered.cursor is not None
    assert rendered.cursor.position == ends_at
    row = ends_at[0]
    assert rendered[row, painted[row].index("B")].style.fg == AnsiColor.GREEN

    term.feed_text(f"\x1b[?{mode}l")
    assert term.frame.buffer_kind == "primary"
    assert term.frame.grid == original.grid


@pytest.mark.parametrize(
    ("sequence", "cursor_row", "pending", "lines"),
    [
        (b"", 0, True, ("12345", "X", "")),
        (b"\x1b[@", 0, True, ("12345", "X", "")),
        (b"\x1b[P", 0, True, ("12345", "X", "")),
        (b"\x1b[2d", 1, True, ("12345", "", "X")),
        (b"\x1b[B", 1, False, ("12345", "    X", "")),
        (b"\x1b7\x1b8", 0, False, ("1234X", "", "")),
        (b"\x1b[s\x1b[u", 0, False, ("1234X", "", "")),
        (b"\x1b[?1049h\x1b[?1049l", 0, False, ("1234X", "", "")),
    ],
    ids=["position", "insert", "delete", "vpa", "down", "dec", "ansi", "alternate"],
)
def test_tmux_pane_reports_and_edits_the_phantom_column(
    sequence: bytes, cursor_row: int, pending: bool, lines: tuple[str, ...]
) -> None:
    """The cursor reports the extra column until motion or restore cancels it."""
    wire = b"12345" + sequence + b"\x1b[6n"
    for split in (False, True):
        pane = Terminal(rows=3, cols=5, config=Config(profile=tmux.PROFILE))
        if split:
            for byte in wire:
                pane.feed(bytes([byte]))
        else:
            pane.feed(wire)
        cursor = pane.frame.cursor
        assert cursor is not None and cursor.position == (cursor_row, 4)
        assert cursor.pending_wrap is pending
        assert (
            pane.take_replies()
            == f"\x1b[{cursor_row + 1};{6 if pending else 5}R".encode()
        )
        pane.feed(b"X")
        assert pane.frame.lines == lines


@pytest.mark.parametrize("mode", [47, 1047, 1049])
def test_tmux_alternate_entry_keeps_the_phantom_column(mode: int) -> None:
    """An alternate buffer starts blank at the pane's pending wrap."""
    pane = Terminal(rows=3, cols=4, config=Config(profile=tmux.PROFILE))
    pane.feed_text(f"\x1b[2;1Hab日\x1b[?{mode}h\x1b[6n")
    before = pane.frame
    assert before.cursor is not None and before.cursor.pending_wrap
    assert before.cursor.position == (1, 3)
    assert pane.take_replies() == b"\x1b[2;5R"
    pane.feed(b"X")
    assert pane.frame.lines == ("", "", "X")
    assert before.lines == ("", "", "")


def test_tmux_phantom_column_reverse_wrap_and_line_edits() -> None:
    """A tmux pane keeps its cursor past the last column; xterm backs onto it."""
    xterm = Terminal(rows=3, cols=5, config=Config(profile=XTERM))
    xterm.feed(b"12345\x1b[1DX")
    assert xterm.frame[0].text == "123X5"
    xterm.reset()
    xterm.feed(b"\x1b[?45habcdef\x08\x08Z")
    assert xterm.frame[0].text == "abcdZ"

    pane = Terminal(rows=3, cols=5, config=Config(profile=tmux.PROFILE))
    pane.feed(b"12345\x1b[1DX")
    assert pane.frame[0].text == "1234X"
    pane.reset()
    pane.feed(b"12345\x1b[2DX")
    assert pane.frame[0].text == "123X5"
    pane.reset()
    pane.feed(b"abcdef\x08\x08Z")
    assert pane.frame[0].text == "abcdZ"

    pane.reset()
    pane.feed(b"\x1b[7mHEAD!\x1b[K\x1b[0m")
    frame = pane.frame
    assert frame[0].text == "HEAD!" and frame[0, 4].style.reverse
    assert frame.cursor is not None and frame.cursor.pending_wrap

    pane.reset()
    pane.feed(b"abcde\r\n12345\x1b[2;4H\x1b[L\x1b[M")
    assert pane.frame.cursor is not None and pane.frame.cursor.col == 3


@pytest.mark.parametrize(
    ("version", "rep_wraps", "erase_policy"),
    [
        pytest.param("tmux 3.8a", False, "whole_image", id="tmux-3.8a"),
        pytest.param("tmux 3.8-rc3", False, "whole_image", id="tmux-3.8-rc3"),
        pytest.param("next-3.9", True, "cell_mask", id="next-3.9"),
        pytest.param("3.9", True, "cell_mask", id="release-3.9"),
    ],
)
def test_tmux_version_gates_rep_wrap_and_sixel_erase(
    version: str, rep_wraps: bool, erase_policy: str
) -> None:
    """Every spelling of a tmux version selects REP wrapping and SIXEL erasing."""
    profile = tmux.profile(version)
    assert profile.screen.rep_wraps is rep_wraps
    assert profile.screen.sixel_erase_policy == erase_policy
    term = Terminal(rows=2, cols=5, config=Config(profile=profile))
    term.feed(b"1234X\x1b[2b")
    assert term.frame.lines == (("1234X", "XX") if rep_wraps else ("1234X", ""))


@pytest.mark.parametrize("release", ["3.3a", "3.8a"])
def test_decoded_tmux_capture_serializes_like_the_terminal_that_drew_it(
    release: str,
) -> None:
    """A capture of an alternate screen reads the same as the screen it came from."""
    drawn = Terminal(rows=4, cols=20)
    drawn.feed(b"\x1b[?1049h\x1b[H\x1b[6 q\x1b[?1004h\x1b[1;32mDEPLOY OK\x1b[0m")
    captured = tmux.decode_capture(
        ["\x1b[1;32mDEPLOY OK\x1b[0m", "", "", ""],
        metadata={
            "cols": 20,
            "rows": 4,
            "cursor_x": 9,
            "cursor_y": 0,
            "cursor_visible": True,
            "alternate_on": True,
            "wrap_flag": True,
            "focus_events_flag": True,
        },
        profile=tmux.profile(release),
    )
    pure = serialize_vt_snapshot(drawn.frame, include_cursor_shape=False)
    assert serialize_vt_snapshot(captured.frame, include_cursor_shape=False) == pure
    assert 1004 in drawn.frame.modes and 1004 in captured.frame.modes
    assert "\x1b" not in pure
    assert "style 0,0:9 fg=ansi:green bg=default bold" in pure

    assert "0,9 bar visible" in serialize_vt_snapshot(
        drawn.frame, include_cursor_shape=True
    )
    assert "0,9 unknown-shape visible" in serialize_vt_snapshot(
        captured.frame, include_cursor_shape=True
    )


def test_joined_capture_restores_wraps_and_tabs() -> None:
    """A joined capture shows which rows wrap, and a ruler decides what a tab spans."""
    wrapped = tmux.decode_capture(
        ["ABCD", "EFGH", "ab  ", "中文", "abc ", "中文"],
        rows=6,
        cols=4,
        joined_capture=["ABCDEFGH", "ab 中文", "abc 中文"],
    )
    frame = wrapped.frame
    assert [row.wrapped for row in frame] == [True, False, True, False, True, False]
    assert frame.unwrapped_text == "ABCDEFGH\nab 中文\nabc 中文"
    assert wrapped.fidelity.exact_wraps

    stripped = tmux.decode_capture(
        ["H0", "\tX"],
        metadata={"cols": 4, "rows": 3, "history_size": 1},
        joined_capture=["H0", "\tX"],
    )
    assert not stripped.fidelity.exact_wraps
    assert not stripped.fidelity.exact_cells
    assert {"pane_tabs", "capture_rows"} <= stripped.fidelity.unavailable
    assert [row.text for row in stripped.frame.history] == ["H0"]
    assert stripped.frame.lines == ("   X", "", "")

    calibrated = tmux.decode_capture(
        ["a\tb"], metadata={"cols": 8, "rows": 1, "pane_tabs": (4,)}
    )
    assert calibrated.frame.lines == ("a   b",)
    assert not calibrated.fidelity.exact_cells
    assert "historical_tabstops" in calibrated.fidelity.unavailable
    assert "pane_tabs" not in calibrated.fidelity.unavailable

    cleared = tmux.decode_capture(
        ["a\tb"], metadata={"cols": 8, "rows": 1, "pane_tabs": ()}
    )
    assert cleared.frame.lines == ("a      b",)
    assert "pane_tabs" not in cleared.fidelity.unavailable


def test_capture_width_checks_both_screens_and_skips_link_targets() -> None:
    """Only printed text is width-checked, on the saved primary screen as well."""
    meta = {"cols": 4, "rows": 1, "alternate_on": True}
    link = "\x1b]8;;https://example.org/✈️\x1b\\Z\x1b]8;;\x1b\\"
    exact = tmux.decode_capture([link], metadata=meta, tmux_version="3.4")
    assert exact.fidelity.exact_cells
    for version, trusted in [(None, False), ("3.4", False), ("3.5", True)]:
        result = tmux.decode_capture(
            [link],
            metadata=meta,
            saved_primary=tmux.SavedPrimaryCapture(capture=["✈️Z"]),
            tmux_version=version,
        )
        assert result.fidelity.exact_cells is trusted
        assert result.frame.lines == ("Z",)
    narrow = tmux.decode_capture(["✈️"], rows=1, cols=1, tmux_version="3.4")
    assert not narrow.fidelity.exact_cells
    cjk = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
    phone = tmux.decode_capture(
        ["☎️ Z"], rows=1, cols=5, tmux_version="3.4", profile=cjk
    )
    assert phone.frame[0, 3].text == "Z"
    assert "grapheme_widths" in phone.fidelity.unavailable


def test_profile_identity_follows_the_tmux_version() -> None:
    """Device attributes, DECRQSS and the version reply depend on the release."""
    assert (
        tmux.profile("3.8a", sixel=True, clipboard=True).identity.da1
        == b"\x1b[?1;2;4;52c"
    )
    assert tmux.profile("3.8a").identity.da1 == b"\x1b[?1;2c"

    def replies(version: str, query: bytes) -> bytes:
        term = Terminal(rows=2, cols=8, config=Config(profile=tmux.profile(version)))
        term.feed(query)
        return term.take_replies()

    assert replies("3.5", b"\x1bP$q q\x1b\\") == b""
    assert replies("3.6", b"\x1bP$q q\x1b\\") == b"\x1bP1$r1 q\x1b\\"
    for version, spelled in [
        ("3.8a", "tmux 3.8a"),
        ("tmux 3.8-rc3", "tmux 3.8-rc3"),
        ("next-3.9", "tmux next-3.9"),
    ]:
        assert replies(version, b"\x1b[>q") == f"\x1bP>|{spelled}\x1b\\".encode()
    for bad in ("3", "bogus", "1000.1"):
        with pytest.raises(ValueError, match="invalid tmux version"):
            tmux.profile(bad)


@dataclasses.dataclass(frozen=True)
class _LiveTmux:
    """A tmux server on a private socket that no other test or user shares."""

    socket: pathlib.Path
    env: dict[str, str]

    @property
    def argv(self) -> list[str]:
        """The command prefix that addresses only this server."""
        return ["tmux", "-2", "-f", "/dev/null", "-S", str(self.socket)]

    def __call__(self, *args: str) -> bytes:
        """Run one tmux command against the private server."""
        return subprocess.run(
            [*self.argv, *args],
            check=True,
            capture_output=True,
            env=self.env,
            timeout=10,
        ).stdout

    @property
    def version(self) -> str:
        """The release the installed tmux reports."""
        return self("-V").decode().strip()

    def wait_for_pane(self, pane: str, text: str) -> None:
        """Wait until the pane has drawn the given text."""
        deadline = time.monotonic() + 5
        while text.encode() not in self("capture-pane", "-J", "-p", "-t", pane):
            if time.monotonic() >= deadline:
                pytest.fail(f"pane {pane} never showed {text!r}")
            time.sleep(0.01)


@pytest.fixture
def live_tmux(tmp_path: pathlib.Path) -> Iterator[_LiveTmux]:
    """Provide a private tmux server and stop it when the test ends."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux unavailable")
    env = {k: v for k, v in os.environ.items() if k not in {"TMUX", "TMUX_PANE"}}
    server = _LiveTmux(tmp_path / "tmux.sock", env)
    try:
        yield server
    finally:
        subprocess.run(
            [*server.argv, "kill-server"],
            capture_output=True,
            check=False,
            env=env,
            timeout=10,
        )


@pytest.mark.integration
def test_live_capture_matches_the_native_pane(live_tmux: _LiveTmux) -> None:
    """A real tmux pane keeps line-drawing history, wraps, tabs and cell colors."""
    version = live_tmux.version
    trimmed = tmux.parse_version(version) >= (3, 4)
    live_tmux(
        "new-session",
        "-d",
        "-x",
        "10",
        "-y",
        "3",
        "printf '\\033[?1000h\\033(0lqqk\\033(B\\r\\n1234567890WRAP\\r\\n"
        "\\t\\033[42mX\\033[0m'; sleep 30",
    )
    live_tmux(
        "new-window",
        "-d",
        "printf '\\033[41m        \\033[0m\\033[2;1H\\033[44m\\033[K\\033[0m"
        "\\033[3;1HX'; sleep 30",
    )
    live_tmux(
        "new-window",
        "-d",
        "printf '\\033[53mOV\\033[0m\\r\\nabc\\r\\n\\033[?1049h\\033[HALT!'; sleep 30",
    )
    for pane, text in (("%0", "X"), ("%1", "X"), ("%2", "ALT!")):
        live_tmux.wait_for_pane(pane, text)

    def capture(pane: str) -> tmux.PaneCapture:
        plan = tmux.capture_pane(pane, tmux_version=version)
        return plan.parse(live_tmux(*plan.argv))

    drawn = capture("%0")
    assert drawn.frame.lines == ("1234567890", "WRAP", "        X")
    assert [row.wrapped for row in drawn.frame.grid] == [True, False, False]
    assert [row.text for row in drawn.frame.history] == ["┌──┐"]
    assert 1000 in drawn.frame.modes
    assert drawn.frame[2, 8].style.bg == AnsiColor.GREEN
    assert drawn.fidelity.exact_wraps

    colors = capture("%1")
    assert colors.frame.lines == (" " * 8 if trimmed else "", "", "X")
    assert [cell.style.bg for cell in colors.frame.grid[0].cells[:8]] == [
        AnsiColor.RED
    ] * 8
    assert [cell.style.bg for cell in colors.frame.grid[1].cells] == [
        AnsiColor.BLUE
    ] * 10
    assert colors.fidelity.exact_cells is trimmed

    alternate = capture("%2")
    assert alternate.frame.buffer_kind == "alternate"
    assert alternate.frame.lines[0] == "ALT!"
    assert alternate.primary is not None
    assert alternate.primary.lines[:2] == ("OV", "abc")
    assert alternate.primary[0, 0].style.overline


@pytest.mark.integration
def test_watch_pane_validates_id_and_version(live_tmux: _LiveTmux) -> None:
    """A malformed pane id or a tmux older than 3.2 is refused with a hint."""
    live_tmux("new-session", "-d", "-x", "20", "-y", "4", "sleep 30")

    async def exercise() -> None:
        async with tmux.connect(socket=live_tmux.socket) as server:
            for bad in ("0", "%", "%x", "%\u0660", "%0;kill-server"):
                with pytest.raises(ValueError, match="numeric pane ID"):
                    await server.watch_pane(bad)
                with pytest.raises(ValueError, match="numeric pane ID"):
                    async with server.control_pane(bad):
                        pass
            server._version = "tmux 3.1c"
            with pytest.raises(ProtocolError, match=r"3\.2.*capture_pane"):
                await server.watch_pane("%0")
            server._version = "3.2a"
            assert (await server.watch_pane("%0")).frame.size == (4, 20)

    asyncio.run(exercise())


def test_trailing_cells_need_a_matching_untrimmed_companion() -> None:
    """Only an untrimmed row that agrees with the trimmed one can supply colors."""
    wrong = [b"\x1b[41mA \n", b"B\x1b[41m \n", b"AB\n", b"A\x1b[41m \n\n"]
    for untrimmed in wrong:
        capture = tmux.decode_capture(
            b"A\n", rows=1, cols=2, trim_trailing=True, untrimmed_capture=untrimmed
        )
        assert capture.frame.lines == ("A",)
        assert [cell.style.bg for cell in capture.frame.grid[0].cells] == [None, None]
        assert not capture.fidelity.exact_cells
        assert "trailing_cells" in capture.fidelity.unavailable

    trimmed_only = tmux.decode_capture(b"\n", rows=1, cols=1, trim_trailing=True)
    assert trimmed_only.frame.lines == ("",)
    assert trimmed_only.frame[0, 0].style.bg is None
    assert not trimmed_only.fidelity.exact_cells
    assert "trailing_cells" in trimmed_only.fidelity.unavailable

    legacy = tmux.decode_capture(b"\x1b[41m        \n\x1b[49mOK\n", rows=2, cols=8)
    assert legacy.frame.lines == ("", "OK")
    assert legacy.frame[0, 7].style.bg == AnsiColor.RED
    assert legacy.frame[1, 7].style.bg is None
    assert not legacy.fidelity.exact_cells
    assert "trailing_cells" in legacy.fidelity.unavailable

    paired = tmux.decode_capture(
        b"\n", rows=1, cols=1, trim_trailing=True, untrimmed_capture=b"\x1b[41m \n"
    )
    assert paired.fidelity.exact_cells
    assert paired.frame.lines == ("",)
    assert paired.frame[0, 0].style.bg == AnsiColor.RED


def test_untrimmed_companions_color_both_screens_and_history() -> None:
    """Each screen and the history take their trailing colors from their own rows."""
    capture = tmux.decode_capture(
        ["- ", "- ALT", "- "],
        untrimmed_capture=["- \x1b[41m        ", "- \x1b[49mALT\x1b[44m     ", "- "],
        saved_primary=tmux.SavedPrimaryCapture(
            capture=["- P  ", "- "],
            untrimmed=["- P  \x1b[42m     ", "- \x1b[43m        "],
        ),
        metadata={
            "rows": 2,
            "cols": 8,
            "alternate_on": True,
            "alternate_saved_x": 3,
            "alternate_saved_y": 0,
            "history_size": 2,
        },
        history_lines=1,
        flagged=True,
        trim_trailing=True,
    )
    assert capture.fidelity.exact_cells and capture.fidelity.exact_wraps
    alt = capture.frame
    assert alt.buffer_kind == "alternate"
    assert alt.lines == ("ALT", "")
    assert alt[0, 7].style.bg == AnsiColor.BLUE
    assert alt[1, 7].style.bg is None
    saved = capture.primary
    assert saved is not None
    assert saved.lines == ("P  ", "")
    assert saved[0, 7].style.bg == AnsiColor.GREEN
    assert saved[1, 7].style.bg == AnsiColor.YELLOW
    assert saved.cursor is not None and saved.cursor.position == (0, 3)
    assert len(saved.history) == 1
    assert saved.history[0].text == ""
    assert saved.history[0][7].style.bg == AnsiColor.RED


@pytest.mark.parametrize("flagged", [False, True])
def test_capture_is_exact_only_with_every_requested_row(flagged: bool) -> None:
    """Equal row counts do not help when the requested history rows are missing."""
    mark = "- " if flagged else ""
    trimming = [mark, f"{mark}XY", mark]
    styles = [f"{mark}\x1b[41m  ", f"{mark}\x1b[49mXY", mark]
    meta = {"rows": 2, "cols": 2, "history_size": 4}

    def decode(rows: list[str], raw: list[str]) -> tmux.PaneCapture:
        return tmux.decode_capture(
            rows,
            metadata=meta,
            untrimmed_capture=raw,
            history_lines=1,
            flagged=flagged,
            trim_trailing=True,
        )

    full = decode(trimming, styles)
    assert full.fidelity.exact_cells
    assert full.frame.lines == ("XY", "")
    assert full.frame.history[0][0].style.bg == AnsiColor.RED
    partial = decode(trimming[1:], styles[1:])
    assert not partial.fidelity.exact_cells
    assert not partial.fidelity.exact_wraps
    assert "capture_rows" in partial.fidelity.unavailable


def test_control_parser_reports_every_notification() -> None:
    """Records survive byte-at-a-time delivery, split UTF-8 and strided views."""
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
    parser = tmux.ControlParser()
    events = [event for i in range(len(wire)) for event in parser.feed(wire[i : i + 1])]
    assert parser.at_line_boundary
    backing = bytearray(2 * len(wire))
    backing[::2] = wire
    with memoryview(backing) as parent, parent[::2] as strided:
        assert tmux.ControlParser().feed(strided) == events

    reply, first, second, pause, resume, layout, subscription, leave = events
    assert (reply.kind, reply.command_number, reply.flags) == ("reply", 1, 1)
    assert reply.data == b"hello\n%begin 999 999 0\n%end 999 999 0\n"
    assert (first.kind, first.pane_id) == ("output", "%0")
    assert (second.kind, second.age_ms) == ("extended-output", 42)
    terminal = Terminal(rows=2, cols=10)
    terminal.feed(first.data)
    terminal.feed(second.data)
    assert terminal.frame.lines[0] == "A中!"
    assert terminal.frame[0, 3].style.fg == AnsiColor.GREEN
    assert (pause.kind, pause.pane_id) == ("pause", "%0")
    assert (resume.kind, resume.pane_id) == ("continue", "%0")
    assert (layout.kind, layout.data.startswith(b"@1 bb62")) == ("layout-change", True)
    assert (subscription.kind, subscription.pane_id) == ("subscription-changed", "%0")
    assert subscription.data.endswith(b": val : 2")
    assert (leave.kind, leave.data) == ("exit", b"server exited")

    small = tmux.ControlParser(max_line_bytes=64, max_block_bytes=64)
    (cut,) = small.feed(b"%output %0 " + b"x" * 51 + b"\\033\n")
    assert cut.truncated and cut.data == b"x" * 51


@pytest.mark.parametrize("shape", ["default", "block", "", "unavailable"])
def test_cursor_shape_from_tmux_can_be_exported(shape: str) -> None:
    """An unknown style gets a usable cursor without inventing capture evidence."""
    meta = {"cursor_x": 2, "cursor_y": 0, "cursor_shape": shape}
    source = tmux.decode_capture(["OK"], rows=1, cols=8, metadata=meta)
    frame = source.frame
    assert frame.cursor and frame.cursor.shape == "block"
    assert ("cursor_shape" in source.fidelity.unavailable) == (
        shape in ("", "unavailable")
    )
    assert 'data-cursor-shape="block"' in frame.to_html()
    copy = Terminal(rows=1, cols=8, config=Config(profile=tmux.PROFILE))
    copy.feed(frame.to_vt())
    assert copy.frame.cursor == frame.cursor and copy.frame.text == "OK"


@pytest.mark.parametrize("source", ["flagged", "paired", "joined"])
@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_export_a_capture_with_a_wide_glyph_after_the_margin(
    source: str, *, split: bool
) -> None:
    """A captured wrap spacer has the same extent and rendition as a live one."""
    if source == "joined":
        capture = tmux.decode_capture(
            ["AB ", "日X"], rows=2, cols=3, joined_capture=["AB日X"]
        )
    else:
        capture = tmux.decode_capture(
            ["W AB", "- 日X"],
            rows=2,
            cols=3,
            flagged=True,
            trim_trailing=source == "paired",
            untrimmed_capture=["W AB ", "- 日X"] if source == "paired" else None,
        )
    frame = capture.frame
    assert frame[0].wrapped and frame[0, 2].role == "spacer"
    assert frame.logical_text == "AB日X"
    replica = Terminal(rows=2, cols=3, config=Config(profile=tmux.PROFILE))
    wire = frame.to_vt()
    for chunk in (wire[i : i + 1] for i in range(len(wire))) if split else (wire,):
        replica.feed(chunk)
    assert replica.frame.logical_text == "AB日X"
    assert replica.frame.grid == frame.grid


def test_capture_metadata_restores_cursor_keypad_and_history() -> None:
    """A 31-field metadata line sets the cursor, modes, labels and history bound."""
    line = (
        "10\t4\t2\t1\t1\t0\t4294967295\t4294967295\t0\t3\t"
        "0\t0\t1\t0\t1\t0\t0\t0\t0\t\t\t50\t2000\t0\t12\t"
        "bar\t0\t1\tExt 2\t/work/repo\tmy\ttitle"
    )
    capture = tmux.decode_capture(
        ["H48", "H49", "V0", "V1"],
        metadata=line,
        post_metadata=line,
        history_lines=2,
    )
    default = tmux.decode_capture(
        ["V0", "V1"], metadata=line.replace("bar", "default")
    ).frame
    assert default.cursor and default.cursor.shape == "block"
    assert default.to_html() and default.to_vt()
    frame: Frame = capture.frame
    assert "cursor_shape" not in capture.fidelity.unavailable
    assert capture.fidelity.single_generation
    assert capture.metadata["modify_other_keys"] == 2
    assert frame.cursor is not None
    assert frame.cursor.shape == "bar" and not frame.cursor.blinking
    assert 66 in frame.modes
    assert frame.title == "my\ttitle"
    assert frame.cwd is not None and frame.cwd.spelling == "/work/repo"
    assert [row.text for row in frame.history] == ["H48", "H49"]
    assert frame.lines == ("V0", "V1", "", "")
    assert (frame.scrolled_total, frame.evicted_total) == (50, 48)
    assert frame.viewport(2).lines == ("H48", "H49", "V0", "V1")

    with pytest.raises(ValueError, match="history"):
        tmux.decode_capture(["V0"], history_lines=-1)
    with pytest.raises(TypeError, match="history_lines"):
        tmux.capture_pane("%0", history_lines=True)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("mode", "value"),
    [("VT10x", 0), ("Ext 1", 1), ("Ext 2", 2), (1, 1), ("", None), ("future", None)],
)
def test_restored_pane_reports_only_known_keyboard_modes(
    mode: int | str, value: int | None
) -> None:
    """A mode report resumes from the observed keyboard level."""
    from libvt.contrib._tmux_client import _PaneTerminal

    pane = tmux.decode_capture(
        ["X"], rows=1, cols=2, metadata={"modify_other_keys": mode}
    )
    assert pane.frame.input_state is None
    assert ("modify_other_keys" in pane.fidelity.unavailable) == (value is None)
    if value is not None:
        assert pane.metadata["modify_other_keys"] == value
    terminal = _PaneTerminal(rows=1, cols=2, config=Config(profile=tmux.profile()))
    terminal._restore_pane(pane)
    terminal.feed(b"\x1b[?4m")
    assert terminal.take_replies() == f"\x1b[>4;{value or 0}m".encode()


def _live_cell(frame: Frame, row: int, col: int) -> tuple[object, ...]:
    """Compare the link target, since a client numbers its own links."""
    cell = frame[row, col]
    link = None if cell.hyperlink is None else cell.hyperlink.uri
    return (cell.text, cell.width, cell.role, cell.style, link)


def _live_assert_same_picture(window: Frame, client: Frame) -> None:
    """Compare a composed window with what an attached client drew."""
    assert window.size == client.size
    assert [row.display_text for row in window.grid] == [
        row.display_text for row in client.grid
    ]
    assert [row.wrapped for row in window.grid] == [row.wrapped for row in client.grid]
    for row in range(window.size.rows):
        for col in range(window.size.cols):
            assert _live_cell(window, row, col) == _live_cell(client, row, col), (
                f"cell ({row}, {col}) differs"
            )
    assert window.cursor is not None and client.cursor is not None
    assert window.cursor.position == client.cursor.position
    assert window.cursor.visible == client.cursor.visible


@pytest.mark.integration
@pytest.mark.parametrize("rgb", [False, True], ids=["256", "rgb"])
def test_composed_window_matches_the_attached_client(
    live_tmux: _LiveTmux, rgb: bool
) -> None:
    """A three-pane window, composed from captures, matches a real tmux client."""
    version = live_tmux.version
    live_tmux(
        "new-session",
        "-d",
        "-s",
        "s",
        "-x",
        "34",
        "-y",
        "10",
        "printf '\\033[1;38;5;208mTOP-L\\033[0m 日本語\\r\\n"
        "wrap_long_alpha_beta_gamma\\r\\n"
        "界\\033]8;id=lnk1;https://libvt.git-pull.com\\033\\\\"
        "DOCS\\033]8;;\\033\\\\ P0_OK'; sleep 60",
    )
    live_tmux("set-option", "-g", "status", "off")
    live_tmux("set-option", "-as", "terminal-features", ",xterm*:hyperlinks")
    live_tmux(
        "split-window",
        "-h",
        "-t",
        "%0",
        "printf '\\033[4;48;5;235;38;5;221mRIGHT-TOP\\033[0m\\r\\n"
        "漢字テスト P1_OK'; sleep 60",
    )
    live_tmux(
        "split-window",
        "-v",
        "-t",
        "%1",
        "printf '\\033[7;36mBOT-R\\033[0m end P2_OK'; sleep 60",
    )
    for pane, text in (("%0", "P0_OK"), ("%1", "P1_OK"), ("%2", "P2_OK")):
        live_tmux.wait_for_pane(pane, text)
    live_tmux("select-pane", "-t", "%0")

    def window_frame() -> Frame:
        listing = tmux.list_window("@0")
        layout = listing.parse(live_tmux(*listing.argv))
        plan = tmux.capture_window(layout, tmux_version=version)
        composed = plan.parse(live_tmux(*plan.argv))
        assert composed.layout_stable
        return composed.frame

    env = {**live_tmux.env, "TERM": "xterm-256color", "LC_ALL": "C.UTF-8"}
    argv = live_tmux.argv
    if rgb:
        if tmux.parse_version(version) < (3, 4):
            pytest.skip("explicit client features require tmux 3.4")
        argv.extend(("-T", "RGB,hyperlinks"))
    argv.extend(("attach-session", "-t", "s", "-r"))
    with spawn(argv, rows=10, cols=34, env=env) as client:
        client.wait_for("P0_OK", timeout=5)
        picture = window_frame()
        assert picture.lines[0].endswith("│RIGHT-TOP")
        assert picture.lines[6].endswith("│BOT-R end P2_OK")
        # tmux 3.8 writes literal spaces to clear the rest of a pane row.
        expected = list(picture.lines)
        if tmux.parse_version(version) >= (3, 8):
            expected[0] += " " * 7
            expected[6] += " "
        client.wait_for(lambda frame: frame.lines == tuple(expected), timeout=5)
        _live_assert_same_picture(picture, client.frame)
        # The split can land before or after pane 0 prints, so its long line
        # may wrap: find the hyperlink row by its text, not its index.
        row = next(
            i for i, line in enumerate(picture.lines) if line.startswith("界DOCS")
        )
        link = picture[row, 2].hyperlink
        assert link is not None and link.uri == "https://libvt.git-pull.com"
        if tmux.parse_version(version) >= (3, 4):
            assert link.id == "lnk1"
        assert not picture.grid[0].wrapped

        live_tmux("resize-pane", "-Z", "-t", "%0")
        zoomed = window_frame()
        assert zoomed.lines[1] == "wrap_long_alpha_beta_gamma"
        expected = list(zoomed.lines)
        if tmux.parse_version(version) >= (3, 8):
            expected[1] += " " * 8
        client.wait_for(lambda frame: frame.lines == tuple(expected), timeout=5)
        _live_assert_same_picture(zoomed, client.frame)
