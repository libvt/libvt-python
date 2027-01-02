"""Offline imported fidelity and a real private tmux control client."""

from __future__ import annotations

import asyncio
import pathlib
import shutil
import subprocess
import sys
import typing as t

import pytest

from libvt import Frame
from libvt.contrib import tmux


def test_pane_mode_reports_accept_subsequent_live_evidence() -> None:
    """A pane restores false mode flags and learns an omitted mode from live output."""
    from libvt import Config
    from libvt.contrib._tmux_client import _PaneTerminal

    for metadata, expected in (({}, "unknown"), ({"private_modes": ()}, "off")):
        captured = tmux.decode_capture("A", rows=1, cols=4, metadata=metadata)
        terminal = _PaneTerminal(rows=1, cols=4, config=Config(profile=tmux.PROFILE))
        terminal._restore_pane(captured)
        baseline = terminal.frame
        assert 7 not in baseline.modes
        assert ("wrap_flag" in baseline.fidelity.unavailable) == (expected == "unknown")
        terminal.feed(b"\x1b[?7l")
        assert 7 not in terminal.frame.modes
        assert "wrap_flag" not in terminal.frame.fidelity.unavailable
        terminal.feed(b"\x1b[?7h")
        assert 7 in terminal.frame.modes
        terminal.feed(b"\x1b[?1049h")
        alternate = terminal.frame
        assert alternate.buffer_kind == "alternate" and 7 in alternate.modes
        assert "wrap_flag" not in alternate.fidelity.unavailable


def test_decode_a_control_payload_without_its_record() -> None:
    """Decode a single addressed payload and release the caller's buffer by return."""
    decode = tmux.unescape_tmux_control_output
    escaped = rb"A\033[32m\377\015\012"
    expected = b"A\x1b[32m\xff\r\n"
    backing = bytearray(2 * len(escaped))
    backing[::2] = escaped
    with memoryview(backing) as parent, parent[::2] as view:
        assert decode(view) == expected
    backing.extend(b"x")
    assert decode(memoryview(escaped[::-1])[::-1]) == expected
    empty = memoryview(b"12345678").cast("H", shape=(2, 2))[:0]
    assert decode(empty) == decode(empty) == b""
    assert decode("é\udcff" + r"\012") == b"\xc3\xa9\xff\n"
    assert decode(rb"\400\09\03") == rb"\400\09\03"
    assert (
        tmux.ControlParser().feed(b"%output %2 " + escaped + b"\n")[0].data == expected
    )


def test_guarded_control_payload_preserves_a_split_string_terminator() -> None:
    """A string terminator in a command result belongs to that command."""
    wire = b"%begin 1 2 1\n\x1b\\text\n%end 1 2 1\n"
    for split in range(len(wire) + 1):
        parser = tmux.ControlParser()
        (reply,) = parser.feed(wire[:split]) + parser.feed(wire[split:])
        assert reply.data == b"\x1b\\text\n"
        assert parser.at_line_boundary


@pytest.mark.parametrize(
    "operation",
    [
        r"""
from libvt.contrib.tmux import ControlParser, unescape_tmux_control_output
assert unescape_tmux_control_output(rb"ok\015\012") == b"ok\r\n"
(record,) = ControlParser().feed(rb"%output %2 ok\015\012" + b"\n")
assert (record.pane_id, record.data) == ("%2", b"ok\r\n")
""",
        """
from libvt.contrib.tmux import parse_version, profile
assert parse_version("tmux 3.9a") == (3, 9)
assert profile("3.8a").identity.term == "tmux-256color"
""",
    ],
    ids=("control", "profile"),
)
def test_offline_tmux_operations_keep_the_emulator_and_live_client_cold(
    operation: str,
) -> None:
    """Pure control decoding and profile lookup leave capture and transport unloaded."""
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            operation
            + """
import sys
heavy = {
    "asyncio", "pty", "termios", "libvt.aio", "libvt.terminal", "libvt.parser",
    "libvt.grid", "libvt.contrib.tmux_capture", "libvt.contrib.tmux_commands",
    "libvt.contrib.tmux_window",
}
loaded = heavy.intersection(sys.modules)
assert not loaded, sorted(loaded)
""",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_truncated_control_record_discards_an_incomplete_escape() -> None:
    """An isolated payload keeps its suffix, while a cut record reports the loss."""
    prefix = rb"%output %2 ok\03"
    parser = tmux.ControlParser(max_line_bytes=len(prefix))
    assert parser.feed(prefix) == []
    (result,) = parser.feed(b"3[31m\n")
    assert (result.pane_id, result.data, result.truncated) == ("%2", b"ok", True)
    assert tmux.unescape_tmux_control_output(rb"ok\03") == rb"ok\03"
    assert parser.feed(b"%output %2 done\n")[0].data == b"done"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_attached_control_client_leaves_server_alive(tmp_path: pathlib.Path) -> None:
    """An addressed pane acknowledges input and survives control-client detach."""
    socket = tmp_path / "tmux.sock"

    def cmd(*args: str) -> str:
        return subprocess.check_output(["tmux", "-S", str(socket), *args], text=True)

    cmd("new-session", "-d", "-s", "owned", "-x", "48", "-y", "8", "sh")
    try:
        pane = cmd("display-message", "-p", "#{pane_id}").strip()

        async def interact() -> None:
            async with tmux.connect(socket=socket) as server:
                feed = await server.watch_pane(pane)
                async with (
                    server.control_pane(pane) as control,
                    feed.observe() as watcher,
                ):
                    await control.send_line("printf 'VERIFIED-%s\\n' PANE")
                    found = await watcher.wait_for_appearance(
                        "VERIFIED-PANE", timeout=5
                    )
                    assert "VERIFIED-PANE" in found.text

        asyncio.run(interact())
        assert cmd("has-session", "-t", "owned") == ""
    finally:
        cmd("kill-server")


def test_guard_identity_extended_output_and_truncation() -> None:
    """Guard-like reply text, command identity and the pane output age survive cuts."""
    p = tmux.ControlParser()
    wire = b"\x1bP1000p%begin 1234 6 1\n%end 1234 7 1\n%error 1234 6 1\n"
    wire += b"%extended-output %2 48 ignored : z\\033[m\n\x1b\\"
    records = [r for b in wire for r in p.feed(bytes([b]))]
    assert [r.kind for r in records] == ["error", "extended-output"]
    first, output = records
    assert (first.timestamp, first.command_number, first.flags, first.truncated) == (
        1234,
        6,
        1,
        False,
    )
    assert first.data == b"%end 1234 7 1\n"
    assert (output.pane_id, output.age_ms, output.data) == ("%2", 48, b"z\x1b[m")
    p = tmux.ControlParser(max_line_bytes=64, max_block_bytes=64)
    large = p.feed(
        b"%begin 1 1 1\n" + b"z" * 55 + b"\n" + b"q" * 30 + b"\n%end 1 1 1\n"
    )
    assert large[0].truncated and large[0].data == b"z" * 55 + b"\n"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_respawn_changes_pane_epoch_and_invalidates_detached_handles(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """A respawn starts another epoch and closes the old observation interval."""
    from libvt.errors import ClosedSession, ObservationGap

    socket = tmp_path / "respawn.sock"

    def cmd(*args: str) -> str:
        return subprocess.check_output(["tmux", "-S", str(socket), *args], text=True)

    cmd("new-session", "-d", "-s", "test", "printf 'OLD'; exec sleep 15")
    try:
        pane = cmd("display-message", "-p", "#{pane_id}").strip()

        async def run() -> None:
            async with tmux.connect(socket=socket) as server:
                source = await server.watch_pane(pane)
                before = await source.wait_for("OLD", timeout=vt_timeout(10))
                async with source.observe() as previous:
                    cmd("respawn-pane", "-k", "-t", pane, "printf 'NEW'; exec sleep 15")
                    async with asyncio.timeout(vt_timeout(10)):
                        while source.frame.revision.epoch == before.revision.epoch:
                            await asyncio.sleep(0.04)
                    after = await source.wait_for("NEW", timeout=vt_timeout(10))
                    assert after.text == "NEW" and before.text == "OLD"
                    assert before.revision.source == after.revision.source
                    assert after.revision.epoch > before.revision.epoch
                    assert (
                        after.fidelity == source.fidelity and after.input_state is None
                    )
                    with pytest.raises(ObservationGap, match="occupant") as gap:
                        await previous.wait_for("impossible", timeout=1)
                    assert gap.value.baseline is not None
                    assert gap.value.baseline.revision.epoch == after.revision.epoch
            with pytest.raises(ClosedSession):
                _ = source.frame

        asyncio.run(run())
    finally:
        cmd("kill-server")


def test_paired_capture_history_flags_and_unknown_input() -> None:
    """Paint bytes, written extents, line flags and metadata have separate sources."""
    cut = tmux.decode_capture(
        ["P old", "W abc", "X 界 ", "- X"],
        rows=3,
        cols=4,
        metadata={
            "history_size": 1,
            "cursor_x": 4,
            "cursor_y": 2,
            "output_generation": 23,
        },
        post_metadata={"output_generation": 23},
        flagged=True,
        trim_trailing=True,
        untrimmed_capture=["P old ", "W abc ", "X 界  ", "- X\x1b[41m   "],
    )
    assert cut.frame.lines == ("abc", "界 ", "X") and cut.frame.grid[0].wrapped
    assert [row.text for row in cut.frame.history] == ["old"]
    assert cut.frame[2, 3].style.bg == 1 and not cut.frame[2, 3].written
    assert (
        cut.frame.cursor
        and cut.frame.cursor.pending_wrap
        and cut.frame.cursor.position == (2, 3)
    )
    assert cut.frame.input_state is None
    assert (
        cut.fidelity.exact_cells
        and cut.fidelity.exact_wraps
        and cut.fidelity.single_generation
    )
    assert "utf8_prefix" in cut.fidelity.unavailable and cut.line_flags[0] == frozenset(
        "P"
    )
    bare = tmux.decode_capture("PX literal\n", rows=1, cols=12)
    assert bare.frame.text == "PX literal" and bare.frame.cursor is None
    different = tmux.decode_capture(
        ["A"], rows=1, cols=2, trim_trailing=True, untrimmed_capture=["B\x1b[41m "]
    )
    assert different.frame.text == "A" and different.frame[0, 1].style.bg is None
    assert not different.fidelity.exact_cells


def test_saved_primary_capture_and_acs_are_independent_from_active_pane() -> None:
    """A captured alternate and saved primary keep separate viewports and history."""
    cut = tmux.decode_capture(
        ["- H", "- ALT", "- "],
        rows=2,
        cols=4,
        metadata={
            "alternate_on": True,
            "history_size": 1,
            "alternate_saved_x": 1,
            "alternate_saved_y": 0,
        },
        flagged=True,
        saved_primary=tmux.SavedPrimaryCapture(capture=["- \x0elqqk\x0f", "- "]),
    )
    assert cut.frame.buffer_kind == "alternate" and cut.frame.text == "ALT"
    assert cut.frame.history == () and cut.primary is not None
    assert cut.primary.text == "┌──┐" and [r.text for r in cut.primary.history] == ["H"]
    assert cut.primary.cursor and cut.primary.cursor.position == (0, 1)


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_native_capture_supplies_history_styles_and_cursor(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """The native control path restores history, SGR and the sampled cursor."""
    import sys
    import time

    socket = tmp_path / "capture.sock"

    def cmd(*args: str) -> str:
        return subprocess.check_output(["tmux", "-S", str(socket), *args], text=True)

    cmd(
        "new-session",
        "-d",
        "-s",
        "capture",
        "-x",
        "12",
        "-y",
        "3",
        sys.executable,
        "-c",
        "import os,time\n"
        "os.write(1,b'\\x1b]133;A\\x07old\\r\\nsecond\\r\\n\\x1b]133;C\\x07"
        "\\x1b[31mRED\\x1b[m\\r\\nEND')\n"
        "time.sleep(15)",
    )
    try:
        pane = cmd("display-message", "-p", "#{pane_id}").strip()
        limit = time.monotonic() + vt_timeout(10)
        while "END" not in cmd("capture-pane", "-p", "-t", pane):
            assert time.monotonic() < limit
            time.sleep(0.02)

        async def run() -> None:
            async with tmux.connect(socket=socket) as server:
                source = await server.watch_pane(pane)
                frame = source.frame
                assert frame.lines == ("second", "RED", "END")
                assert [r.text for r in frame.history] == ["old"]
                if tmux.parse_version(cmd("-V")) >= (3, 7):
                    assert [
                        (z.kind.value, frame.at_abs(z.abs_row).text)
                        for z in frame.prompt_zones
                    ] == [("A", "old"), ("C", "RED")]
                else:
                    assert frame.prompt_zones == ()
                assert frame[1, 0].style.fg == 1 and frame[2, 0].style.fg is None
                assert frame.cursor and frame.cursor.position == (2, 3)
                assert "utf8_prefix" in frame.fidelity.unavailable
                assert source.fidelity == frame.fidelity and frame.input_state is None

        asyncio.run(run())
    finally:
        cmd("kill-server")


@pytest.mark.parametrize("active", [(), ("x",), ("y",), ("x", "y")])
@pytest.mark.parametrize("saved", [(), ("x",), ("y",), ("x", "y")])
def test_saved_cursor_fidelity_depends_on_its_own_axes(
    active: tuple[str, ...], saved: tuple[str, ...]
) -> None:
    """A known cursor in one screen supplies no missing axis for the other."""
    meta: dict[str, int] = {"rows": 2, "cols": 8, "alternate_on": 1}
    for axis in active:
        meta["cursor_" + axis] = 6 if axis == "x" else 1
    for axis in saved:
        meta["alternate_saved_" + axis] = 4 if axis == "x" else 0
    capture = tmux.decode_capture(
        ["- one", "- two"],
        metadata=meta,
        flagged=True,
        saved_primary=tmux.SavedPrimaryCapture(capture=["- amber", "- sky"]),
    )
    assert capture.primary is not None
    for frame, axes, position in (
        (capture.frame, active, (1, 6)),
        (capture.primary, saved, (0, 4)),
    ):
        assert (frame.cursor.position if frame.cursor else None) == (
            position if len(axes) == 2 else None
        )
        assert ("cursor_position" in frame.fidelity.unavailable) == (len(axes) != 2)


@pytest.mark.parametrize(("prefix", "edge"), [("AB", "AB "), ("A界\x1b[3G", "A界")])
def test_tiled_wrap_keeps_the_separator_at_its_own_column(
    prefix: str, edge: str
) -> None:
    """A pane's wrap margin becomes a normal column inside the window."""
    from libvt import Terminal
    from libvt.frame import Span
    from libvt.style import AnsiColor

    left = Terminal(rows=2, cols=3)
    left.feed_text(prefix + "\x1b[44m日")
    right = Terminal(rows=2, cols=3)
    right.feed_text("XYZ")
    layout = tmux.parse_layout("34ab,7x2,0,0{3x2,0,0,0,3x2,4,0,1}", active="%0")
    combined = tmux.compose(layout, {"%0": left, "%1": right})
    assert combined.lines[0] == combined.display_lines[0] == edge + "│XYZ"
    assert combined.find(edge + "│")[0].spans == (Span(0, 0, 4),)
    assert combined.find_cells("│")[0] == Span(0, 3, 4)
    assert not combined[0].wrapped and left.frame[0].wrapped
    assert left.frame[0, 2].role == "spacer"
    if edge == "A界":
        assert combined[0, 2].role == "continuation"
    else:
        assert combined[0, 2].role == "normal"
        assert combined[0, 2].style.bg is AnsiColor.BLUE


def test_window_layout_owns_borders_for_missing_and_published_panes() -> None:
    """T-junctions survive missing panes and the active source is sampled once."""
    from libvt import Terminal

    class Source:
        def __init__(self) -> None:
            self.reads = 0
            self.terminal = Terminal(rows=2, cols=6)
            self.terminal.feed(b"BEFORE\x1b[?2026h\rAFTER!")

        @property
        def frame(self) -> Frame:
            self.reads += 1
            return self.terminal.frame

    layout = tmux.parse_layout(
        "13x5,0,0{6x5,0,0,0,6x5,7,0[6x2,7,0,1,6x2,7,3,2]}",
        active="%2",
        window_id="@3",
        border_lines="double",
    )
    source = Source()
    picture = tmux.compose(layout, {"%1": source, "%2": source})
    assert layout.window_id == "@3" and source.reads == 1
    assert picture[2, :].display_text == "      ╠══════"
    assert picture[0, 6].style.fg == 7 and picture[2, 6].style.fg == 2
    assert picture[3].display_text == "      ║BEFORE"
    assert "missing_panes" in picture.fidelity.unavailable
    source.terminal.feed(b"\x1b[?2026l")
    assert picture[3].display_text.endswith("BEFORE")


def test_window_version_controls_margin_cursor_and_status_line() -> None:
    """An old server keeps the edge cursor visible and status lines occupy real rows."""
    from libvt import Terminal

    pane = Terminal(rows=2, cols=8)
    pane.feed(b"12345678")
    layout = tmux.parse_layout("8x2,0,0,9", active="%9", border_status="bottom")
    old = tmux.compose(layout, {"%9": pane}, tmux_version="tmux 3.4")
    new = tmux.compose(layout, {"%9": pane}, tmux_version=(3, 8))
    assert old.rows == new.rows == 3
    assert (
        old.cursor
        and new.cursor
        and old.cursor.position == new.cursor.position == (0, 7)
    )
    assert old.cursor.visible and not new.cursor.visible and not new.cursor.pending_wrap
    assert new[2].display_text == '──0 ""──'
    assert new[2, 2].style.reverse
    missing = tmux.compose(layout, {})
    assert missing.cursor and not missing.cursor.visible
    assert "active_pane_cursor" in missing.fidelity.unavailable
    unknown = tmux.decode_capture("text", rows=2, cols=8)
    assert tmux.compose(layout, {"%9": unknown}).cursor is None


def test_json_layout_orders_floating_panes_and_reports_active() -> None:
    """The native V2 root describes stacking and the focused pane."""
    import json

    from libvt import Terminal

    def leaf(name: int, x: int, width: int, **fields: int | bool) -> dict:
        return {
            "t": "p",
            "x": x,
            "y": 0,
            "w": width,
            "h": 1,
            "i": name,
            "I": f"%{name}",
            **fields,
        }

    tree = {
        "V": 2,
        "L": {
            "t": "h",
            "x": 0,
            "y": 0,
            "w": 9,
            "h": 1,
            "c": [leaf(5, 0, 9), leaf(6, 3, 3, z=2, a=True), leaf(7, 2, 4, z=1)],
        },
    }
    layout = tmux.parse_layout(json.dumps(tree))
    assert layout.active == "%6"
    assert [name for name, rect in layout.panes] == ["%5", "%7", "%6"]
    panes = {f"%{name}": Terminal(rows=1, cols=9) for name in (5, 6, 7)}
    for name, pane in panes.items():
        pane.feed(name[-1].encode() * 9)
    picture = tmux.compose(layout, panes)
    assert picture[0, 3:6].display_text == "777"
    assert picture[0, 8].text == "5"


@pytest.mark.parametrize(
    ("version", "label", "expected"),
    [
        ("3.4", "ABCDEFGHIJKLMN#[align=right][x]", "──ABCDEFGHIJKLM──"),
        ("3.4", "123456789012#[align=right]a界", "──123456789012 ──"),
        ("3.6", "12345界界界#[align=absolute-centre]A", "──12345界A界──── "),
        ("3.6", "ABCDEFGHIJKLMN#[align=right][x]", "──ABCDEFGHIJKLMN]"),
        ("3.8", "#[align=right]abcdefghijklmnopqrstuvwxyz", "──lmnopqrstuvwxyz"),
        ("3.4", "LEFTLONG#[align=centre]C#[align=right]r", "──LEFTLONG──C─r──"),
        (
            "3.6",
            "L123#[align=centre]abcdefghijklmnop#[align=right]7890",
            "──L123fghijkl7890",
        ),
        ("3.4", "ABCDEFGH界界界界#[align=right]xyz", "──ABCDEFGH界界───"),
        ("3.8", "ABCDEFGHIJKLM#[align=right]界界", "──ABCDEFGHIJKLM界"),
        (
            "3.4",
            "12345678901#[align=absolute-centre]MID#[align=right]R",
            "──12345MID901─R──",
        ),
    ],
)
def test_native_label_clipping_and_alignment(
    version: str, label: str, expected: str
) -> None:
    """A border reserves both ends and preserves only complete display cells."""
    from libvt.frame import Rect, Size

    layout = tmux.Layout(
        Size(5, 17),
        (("%0", Rect(1, 0, 4, 17)),),
        active="%0",
        border_status="top",
        borders=(("%0", tmux.PaneBorder(text=label)),),
    )
    frame = tmux.compose(layout, {}, tmux_version=version)
    assert frame.display_lines[0] == expected
    for col, cell in enumerate(frame.grid[0].cells):
        if cell.role == "continuation":
            assert col > 0 and frame[0, col - 1].width == 2
        if cell.width == 2:
            assert frame[0, col + 1].role == "continuation"


def test_capture_keeps_empty_semicolon_color_channels() -> None:
    """An omitted component is zero in an otherwise complete semicolon color."""
    capture = tmux.decode_capture(["\x1b[38;2;1;;3mX"], rows=1, cols=2)
    assert capture.frame[0, 0].style.fg == (1, 0, 3)


def test_capture_rendition_spelling_only_applies_to_graphic_cells() -> None:
    """Decode native 5:3 within SGR groups and retain independent palette fields."""
    from libvt import Terminal
    from libvt.style import Indexed

    capture = tmux.decode_capture(
        [
            "\x1b[0;1;5:3;38;5;3mA\x1b[0;38:5:3mB",
            "\x1b[38;2;1;5:3mC",
            "\x1b[0;48;2;1;5;3mD",
        ],
        rows=3,
        cols=4,
        trim_trailing=True,
    )
    a, b = capture.frame[0, 0].style, capture.frame[0, 1].style
    assert a.bold and a.overline and not a.blink and a.fg == Indexed(3)
    assert not b.overline and not b.blink and b.fg == Indexed(3)
    assert capture.frame[1, 0].style.bold and capture.frame[1, 0].style.overline
    assert capture.frame[2, 0].style.bg == (1, 5, 3)
    term = Terminal(rows=1, cols=2)
    term.feed(b"\x1b[5:3mZ")
    assert not term.frame[0, 0].style.overline


@pytest.mark.parametrize(
    ("release", "text", "exact", "z"),
    [
        ("3.1c", "✈️Z", False, 2),
        ("3.4", "✈️ Z", False, 3),
        ("3.4", "界Z", True, 2),
        ("3.4", "界️Z", True, 2),
        ("3.5", "✈️Z", True, 2),
        ("3.8", "✈️ Z", True, 3),
    ],
)
def test_capture_width_uses_printed_selectors_and_its_server_version(
    release: str,
    text: str,
    exact: bool,
    z: int,
) -> None:
    """An old server can report a selector after an already wide glyph exactly."""
    from libvt.style import AnsiColor

    cap = tmux.decode_capture(["\x1b[32m" + text], rows=1, cols=8, tmux_version=release)
    assert cap.fidelity.exact_cells is exact
    assert ("grapheme_widths" in cap.fidelity.unavailable) is not exact
    assert (cap.frame[0, z].text, cap.frame[0, z].style.fg) == ("Z", AnsiColor.GREEN)


def test_capture_modes_and_cursor_follow_individual_metadata_fields() -> None:
    """Collapse exclusive mouse reports; a native unsigned sentinel has no cursor."""
    cap = tmux.decode_capture(
        ["A"],
        rows=1,
        cols=8,
        metadata={
            "private_modes": (1000, 1002, 1006, 1016, 2004),
            "mouse_any_flag": 1,
            "bracketed_paste_flag": 0,
            "alternate_on": 1,
            "alternate_saved_x": 4294967295,
            "alternate_saved_y": 0,
            "cursor_x": 3,
            "cursor_y": 0,
        },
        saved_primary=tmux.SavedPrimaryCapture(capture=["BASE"]),
    )
    assert cap.frame.modes.intersection({1000, 1002, 1003, 1006, 1016, 2004}) == {
        1003,
        1016,
    }
    assert cap.frame.cursor and cap.frame.cursor.position == (0, 3)
    assert cap.primary and cap.primary.cursor is None
    assert "cursor_position" in cap.primary.fidelity.unavailable
    fields = [""] * 21
    fields[:4] = ["18", "2", "0", "0"]
    for paste, modes, known in (
        ("", "", "unknown"),
        ("0", "2004", "off"),
        ("1", "", "on"),
        ("", "1004,2004", "on"),
        ("", "1004", "off"),
        ("", "1", "unknown"),
    ):
        fields[14], fields[19] = paste, modes
        taken = tmux.decode_capture(["", ""], metadata="\t".join(fields))
        assert ("bracketed_paste_flag" in taken.fidelity.unavailable) == (
            known == "unknown"
        )
        assert (2004 in taken.frame.modes) == (known == "on")
        assert taken.frame.input_state is None


def test_capture_releases_source_buffers_on_success_and_failure() -> None:
    """A capture or command owns bytes by return, including individual strided rows."""
    from libvt import Limits
    from libvt.errors import LimitExceeded

    source = bytearray(b"W-X-Y-")
    with memoryview(source) as base, base[::2] as row:
        cut = tmux.decode_capture([row], rows=1, cols=3)
    source.extend(b"tail")
    assert cut.frame.text == "WXY"
    with pytest.raises(LimitExceeded):
        tmux.decode_capture(
            source, rows=1, cols=3, limits=Limits(max_checkpoint_bytes=2)
        )
    source.extend(b"again")
    take = tmux.capture_pane("%0", nonce="BUFFER_CASE")
    with pytest.raises(ValueError, match="incomplete"):
        take.parse(source)
    source.extend(b"released")


@pytest.mark.parametrize(
    ("field", "mode"),
    [
        ("keypad_cursor_flag", 1),
        ("origin_flag", 6),
        ("wrap_flag", 7),
        ("cursor_visible", 25),
        ("keypad_flag", 66),
        ("mouse_standard_flag", 1000),
        ("mouse_button_flag", 1002),
        ("mouse_any_flag", 1003),
        ("focus_events_flag", 1004),
        ("mouse_sgr_flag", 1006),
        ("bracketed_paste_flag", 2004),
        ("synchronized", 2026),
        ("insert_flag", 10004),
    ],
)
def test_imported_mode_distinguishes_unknown_off_and_on(field: str, mode: int) -> None:
    """Only a sampled Boolean or applicable private-mode list establishes a flag."""
    base = {"cursor_x": 0, "cursor_y": 0}

    def frame(value: str | int | None) -> Frame:
        return tmux.decode_capture(
            "A", rows=1, cols=3, metadata={**base, field: value}
        ).frame

    absent = tmux.decode_capture("A", rows=1, cols=3, metadata=base).frame
    for invalid in (None, "", "unknown", -1, "-1", 2):
        unknown = frame(invalid)
        assert field in unknown.fidelity.unavailable and mode not in unknown.modes
        assert unknown == absent
    off, on = frame(False), frame(True)
    assert absent != off and off != on
    assert field not in off.fidelity.unavailable and mode not in off.modes
    assert field not in on.fidelity.unavailable and mode in on.modes
    assert frame("0") == off and frame("1") == on


def test_private_mode_inventory_and_imported_snapshot_header() -> None:
    """Fidelity metadata distinguishes reported autowrap and cursor visibility."""
    from libvt.testing import serialize_vt_snapshot

    def capture(meta: dict[str, str | int | list[int] | tuple[int, ...]]) -> Frame:
        return tmux.decode_capture(
            "A", rows=1, cols=3, metadata={"cursor_x": 0, "cursor_y": 0, **meta}
        ).frame

    for invalid in ("", "unknown", "-1", "7,?", [7, -1]):
        source = capture({"private_modes": invalid})
        assert {
            "private_modes",
            "wrap_flag",
            "bracketed_paste_flag",
        } <= source.fidelity.unavailable
        assert 7 not in source.modes
    off = capture({"private_modes": ()})
    assert not {"wrap_flag", "bracketed_paste_flag"}.intersection(
        off.fidelity.unavailable
    )
    assert "insert_flag" in off.fidelity.unavailable
    assert 7 not in off.modes
    sampled = capture({"private_modes": "?7,2004", "bracketed_paste_flag": False})
    assert 7 in sampled.modes and 2004 not in sampled.modes
    assert not {"wrap_flag", "bracketed_paste_flag"}.intersection(
        sampled.fidelity.unavailable
    )
    unknown = capture({})
    assert {
        "wrap_flag",
        "alternate_on",
        "cursor_visible",
    } <= unknown.fidelity.unavailable
    assert unknown.buffer_kind == "primary" and unknown.cursor is not None
    assert "cursor 0,0 unknown-shape unknown-visibility" in serialize_vt_snapshot(
        unknown
    )
    known = capture({"wrap_flag": 0, "cursor_flag": 0, "alternate_on": 0})
    assert not {
        "wrap_flag",
        "alternate_on",
        "cursor_visible",
    }.intersection(known.fidelity.unavailable)
    assert 7 not in known.modes and known.buffer_kind == "primary"
    assert known.cursor is not None and not known.cursor.visible
    assert "cursor 0,0 unknown-shape hidden" in serialize_vt_snapshot(known)


def test_tmux_exports_and_pane_observer_aclose(
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Export tmux helpers cleanly and make PaneObserver cleanup idempotent."""
    from libvt.contrib._tmux_client import ControlClient, PaneObserver, _PaneTerminal
    from libvt.errors import ClosedSession

    assert tmux.TmuxServer.__name__ == "TmuxServer"
    assert tmux.SavedPrimaryCapture.__name__ == "SavedPrimaryCapture"

    class _FakeStdin:
        def __init__(
            self,
            eof: asyncio.Event,
            *,
            wait_closed_error: Exception | None = None,
        ) -> None:
            self.closed = 0
            self._eof = eof
            self._wait_closed_error = wait_closed_error

        def close(self) -> None:
            self.closed += 1
            self._eof.set()

        async def wait_closed(self) -> None:
            if self._wait_closed_error is not None:
                raise self._wait_closed_error

    class _FakeStdout:
        def __init__(self, lines: list[bytes], eof: asyncio.Event) -> None:
            self._buf = bytearray(b"".join(lines))
            self._eof = eof

        async def read(self, n: int = -1) -> bytes:
            if not self._buf:
                await self._eof.wait()
                return b""
            count = len(self._buf) if n < 0 else min(n, len(self._buf))
            chunk = bytes(self._buf[:count])
            del self._buf[:count]
            return chunk

    class _FakeProc:
        def __init__(
            self, lines: list[bytes], *, wait_closed_error: Exception | None = None
        ) -> None:
            eof = asyncio.Event()
            self.stdin = _FakeStdin(eof, wait_closed_error=wait_closed_error)
            self.stdout = _FakeStdout(lines, eof)
            self.waited = 0

        async def wait(self) -> int:
            self.waited += 1
            return 0

    async def exercise() -> None:
        proc = _FakeProc([])
        async with ControlClient(t.cast("t.Any", proc)) as client:
            pane = PaneObserver(client, "%9")
            pane._term = _PaneTerminal(rows=2, cols=8)
            client._panes["%9"] = pane
            async with pane:
                assert pane.frame.size == (2, 8)
            assert "%9" not in client._panes
            await pane.aclose()  # idempotent
            with pytest.raises(ClosedSession):
                _ = pane.frame
        assert proc.stdin.closed == 1 and proc.waited == 1

        died_proc = _FakeProc([b"%pane-died %11\n", b"%exit\n"])
        client2 = ControlClient(t.cast("t.Any", died_proc))
        dead_pane = PaneObserver(client2, "%11")
        dead_pane._term = _PaneTerminal(rows=2, cols=8)
        client2._panes["%11"] = dead_pane
        async with asyncio.timeout(vt_timeout(5)):
            while "%11" in client2._panes:
                await asyncio.sleep(0.005)
        assert not client2._closed
        await client2.aclose()
        with pytest.raises(ClosedSession):
            _ = dead_pane.frame

        broken_proc = _FakeProc(
            [b"%exit\n"], wait_closed_error=BrokenPipeError("broken pipe")
        )
        broken_client = ControlClient(t.cast("t.Any", broken_proc))
        bg_entered = asyncio.Event()
        bg_finished = False

        async def bg_task() -> None:
            nonlocal bg_finished
            bg_entered.set()
            await asyncio.sleep(0.02)
            bg_finished = True

        task = asyncio.create_task(bg_task())
        broken_client._tasks.add(task)
        task.add_done_callback(broken_client._tasks.discard)
        await bg_entered.wait()
        closer = asyncio.create_task(broken_client.aclose())
        await asyncio.sleep(0)
        closer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closer
        assert broken_proc.stdin.closed == 1 and broken_proc.waited == 1
        assert bg_finished

    asyncio.run(exercise())
