"""External callers shipped with the source distribution."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import runpy
import shutil
import subprocess
import sys
import typing as t

import pytest

from libvt import Terminal
from libvt.contrib import tmux
from libvt.testing import format_screen_box, serialize_vt_snapshot

_EXAMPLES = pathlib.Path(__file__).resolve().parents[1] / "examples"
_BEACON = _EXAMPLES / "last_beacon"


def test_downloaded_fixture_example_returns_none() -> None:
    """The player retains its Terminal and the test runner receives None."""
    script = _EXAMPLES.parent / "docs/examples/testing/pytest_fixtures.py"
    example = runpy.run_path(str(script))
    assert example["test_inline_status"](Terminal) is None
    assert example["demo_term"].frame.lines == ("OK  0 warnings", "ready")


def test_bundled_beacon_replays_all_five_original_checkpoints(
    tmp_path: pathlib.Path,
) -> None:
    """The original styled screens match bytewise and tolerate no false success."""
    script = _BEACON / "tour.py"
    source = _BEACON / "walkthrough.json"
    tour = runpy.run_path(str(script))
    exact = json.loads(source.read_text(encoding="utf-8"))
    for chunk in (1, 17):
        frame = tour["replay"](source, chunk)
        assert frame.size == (10, 45) and 1 in frame.modes
        assert serialize_vt_snapshot(frame) == exact[-1]["screen"]
        assert frame.cursor and frame.cursor.position == (9, 2)
    exact[1]["screen"] = exact[1]["screen"].replace("fg=ansi:cyan", "fg=ansi:red", 1)
    bad = tmp_path / "wrong.json"
    bad.write_text(json.dumps(exact), encoding="utf-8")
    with pytest.raises(ValueError, match="checkpoint 'key'"):
        tour["replay"](bad, 1)
    for record in (
        "[]",
        "{}",
        "[{}]",
        '[{"rows":true,"cols":2,"output":"","screen":"","name":"a"}]',
    ):
        bad.write_text(record, encoding="utf-8")
        with pytest.raises(ValueError, match="checkpoint"):
            tour["replay"](bad, 1)
    command = subprocess.run(
        [sys.executable, "-I", str(script), "--replay", "--chunk-size", "0"],
        capture_output=True,
        check=False,
    )
    assert (
        command.returncode == 2 and b"--chunk-size must be positive" in command.stderr
    )
    failures = [
        (1, b"lies", "at least 2 rows"),
        (3, b"\x1b[2;1Hwrong\x1b[3;3H", "Expected"),
        (3, b"\x1b[2;1H\x1b[1;31mThe beacon is lit!\x1b[3;3H", "wrong style"),
        (3, b"\x1b[2;1H\x1b[1;32mT\x1b[mhe beacon is lit!\x1b[3;3H", "wrong style"),
        (3, b"\x1b[2;1H\x1b[1;32mThe beacon is lit!\x1b[3;1H", "cursor moved"),
    ]
    for rows, data, error in failures:
        term = Terminal(rows=rows, cols=24)
        term.feed(data)
        with pytest.raises(ValueError, match=error):
            tour["assert_victory"](term.frame)


@pytest.mark.skipif(os.name != "posix", reason="Last Beacon uses a native POSIX PTY")
def test_live_beacon_records_the_bundled_screens(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """A new native playthrough reaches each of the original five styled checkpoints."""
    recorded = tmp_path / "live.json"
    args = [sys.executable, "-I", "-O", str(_BEACON / "tour.py")]
    fresh = subprocess.check_output(
        [*args, "--record", str(recorded)], timeout=vt_timeout(20)
    )
    assert b"The beacon is lit!" in fresh
    assert (
        subprocess.check_output(
            [*args, "--replay", str(recorded), "--chunk-size", "1"],
            timeout=vt_timeout(20),
        )
        == fresh
    )
    baseline = json.loads((_BEACON / "walkthrough.json").read_text(encoding="utf-8"))
    live = json.loads(recorded.read_text(encoding="utf-8"))
    assert [[step[k] for k in ("name", "rows", "cols", "screen")] for step in live] == [
        [step[k] for k in ("name", "rows", "cols", "screen")] for step in baseline
    ]


@pytest.mark.skipif(
    os.name != "posix" or not shutil.which("tmux"),
    reason="private native tmux required",
)
@pytest.mark.parametrize("flag", ["", "--no-focus-on-click", "--stale-origin"])
def test_tmux_example_reports_real_app_copy_mode_and_pointer(flag: str) -> None:
    """The guest checks both button edges after resize, including a stale click."""
    args = [
        sys.executable,
        "-I",
        "-O",
        str(_EXAMPLES / "tmux_screens.py"),
        "--timeout",
        "30",
    ]
    if flag:
        args.append(flag)
    result = subprocess.run(args, capture_output=True, timeout=120, check=False)
    assert b"app pane: ARCHIVE LIVE" in result.stdout, result.stderr.decode(
        "utf-8", errors="replace"
    )
    assert b"attached copy mode: Ledger entry 00" in result.stdout
    if flag == "--stale-origin":
        assert result.returncode == 1 and b"release row=2 col=11" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert b"Picker received press, release and key at (2, 3)" in result.stdout
        assert (b"stayed on archive" in result.stdout) == (
            flag == "--no-focus-on-click"
        )


def test_physical_boxes_keep_margin_styles_full_width_and_unknown_cursor() -> None:
    """Captured boxes preserve golden styling, a visible wrap and unknown cursor."""
    term = Terminal(rows=2, cols=4)
    term.feed("\x1b[?1h\x1b[1;31m界ab!".encode())
    original = term.frame
    assert format_screen_box(original) == "┌────┐\n│界ab│↪\n│!   │\n└────┘"
    assert serialize_vt_snapshot(original, include_cursor_shape=True) == (
        "libvt-frame 2 2x4\n"
        "┌────┐\n│界ab│↪\n│!   │\n└────┘\n"
        "cell 0,0 width=2 role=wide\n"
        "cell 0,1 width=0 role=continuation\n"
        "row 0 used=4 written=4\n"
        "style 0,0:4 fg=ansi:red bg=default bold\n"
        "row 1 used=1 written=1\n"
        "style 1,0:1 fg=ansi:red bg=default bold\n"
        "cursor 1,1 block visible"
    )
    crop = original[:, :1]
    assert serialize_vt_snapshot(crop).startswith("libvt-frame 2 2x1\n┌─┐\n│ │")
    assert "style " not in serialize_vt_snapshot(original, include_styles=False)
    imported = tmux.decode_capture(["app"], rows=1, cols=4).frame
    assert imported.cursor is None
    boxed = serialize_vt_snapshot(imported, include_cursor_shape=True)
    assert "cursor unknown" in boxed
    term.feed(b"\x1b[2J")
    assert "界ab" in format_screen_box(original)


def test_demo_editor_and_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The example's editor accepts split SS3/CSI commands and bracketed paste."""
    game = runpy.run_path(str(_BEACON / "game.py"))
    editor = game["Editor"]()
    commands = [cmd for b in b"\x1bOA\x1b[B" for cmd in editor.feed(bytes([b]))]
    assert commands == ["north", "south"]
    assert list(editor.feed(b"\x1b[200~take keyx\x1b[201~\x7f\r\x04")) == [
        "take key",
        "quit",
    ]
    monkeypatch.setattr(sys, "platform", "win32")
    with (
        pytest.raises(NotImplementedError, match="POSIX terminal"),
        game["raw_terminal"](),
    ):
        pass


def test_external_prompt_records_its_intentional_failure(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """A clean project records a row mismatch and replays its actual bytes."""
    script = tmp_path / "test_prompt.py"
    shutil.copyfile(_EXAMPLES / "replay_prompt.py", script)
    environment = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    args = [
        sys.executable,
        "-I",
        "-m",
        "pytest",
        "-q",
        "-p",
        "libvt.contrib.pytest",
        str(script),
        "--vt-replay-dir",
        str(tmp_path / "failure"),
    ]
    failed = subprocess.run(
        args,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        timeout=vt_timeout(20),
    )
    assert failed.returncode == 1
    assert b"row 0, column 4: expected padding, actual ' '" in failed.stdout
    (recording,) = (tmp_path / "failure").glob("*.vtr")
    raw = subprocess.check_output(
        [sys.executable, "-I", "-m", "libvt", "replay", str(recording)], cwd=tmp_path
    )
    assert raw.splitlines()[0] == b"   X "


@pytest.mark.skipif(os.name != "posix", reason="POSIX process liveness check")
def test_tmux_example_reaps_cancelled_pipe_command(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Cancellation drains both saturated pipes and reaps the example's helper."""
    command = runpy.run_path(str(_EXAMPLES / "tmux_screens.py"))["_run"]
    ready = tmp_path / "ready"
    child = """import os, pathlib, sys, time
for channel in (sys.stdout.buffer, sys.stderr.buffer):
    channel.write(b'x' * 270000)
    channel.flush()
path = pathlib.Path(sys.argv[1])
temp = path.with_suffix('.new')
temp.write_text(str(os.getpid()), encoding='ascii')
temp.replace(path)
time.sleep(30)
"""

    async def cancel() -> None:
        worker = asyncio.create_task(
            command(sys.executable, "-c", child, str(ready), env=dict(os.environ))
        )
        try:
            async with asyncio.timeout(vt_timeout(15)):
                while not ready.exists():
                    await asyncio.sleep(0.01)
            pid = int(ready.read_text(encoding="ascii"))
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(cancel())


@pytest.mark.skipif(os.name != "posix", reason="the mux launches POSIX PTYs")
def test_mux_clips_children_to_slots_and_routes_only_the_focused_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clipped child glyph and cursor cannot cross the fixed pane divider."""
    mux_class = runpy.run_path(str(_EXAMPLES.parent / "companions/mux.py"))[
        "Multiplexer"
    ]
    worker = r"""
import os
os.write(1, b"READY")
while (key := os.read(0, 1)) != b"!":
    if key == b"w":
        os.write(1, b"\x1b[4;28H\x1b[1;44m\x1b]8;;urn:wide\x1b\\" +
                 "界".encode() + b"\x1b]8;;\x1b\\\x1b[m\x1b[5;1HDONE\x1b[6;31H")
    elif key == b"h":
        os.write(1, b"\x1b[Hinside")
"""
    monkeypatch.setitem(mux_class.__init__.__globals__, "_WORKER", worker)
    with contextlib.ExitStack() as stack:
        mux = mux_class(stack)
        display = Terminal(rows=6, cols=57)
        for proc in mux.panes.values():
            proc.wait_for("READY", timeout=5)
        mux.draw(display.feed)
        for name, edge in (("right", 56), ("left", 27)):
            mux.select(name)
            proc = mux.panes[name]
            proc.resize(rows=6, cols=31)
            mux.send("w")
            source = proc.wait_for(
                lambda f: f.cursor is not None and f.cursor.position == (5, 30),
                timeout=5,
            )
            assert source[3, 27].text == "界" and source[3, 28].role == "continuation"
            frame = mux.draw(display.feed)
            cell = frame[3, edge]
            assert (cell.text, cell.width, cell.written) == (" ", 1, False)
            assert cell.style.bg == source[3, 27].style.bg
            assert not cell.style.bold and cell.hyperlink is None
            assert frame[3, 28].text == "│"
            assert frame.cursor and not frame.cursor.visible
            assert (display.frame.grid, display.frame.cursor) == (
                frame.grid,
                frame.cursor,
            )
            mux.send("h")
            proc.wait_for("inside", timeout=5)
            frame = mux.draw(display.feed)
            assert frame.cursor and frame.cursor.visible
            assert frame.cursor.position == (0, 6 if name == "left" else 35)
        mux.panes["left"].resize(rows=2, cols=12)
        frame = mux.draw(display.feed)
        assert frame[3, 27].style.bg is None and frame[4, 0].text == " "
        assert frame[3, 56].style.bg is not None and frame[4, 29].text == "D"
        assert (display.frame.grid, display.frame.cursor) == (frame.grid, frame.cursor)
        wires: list[bytes] = []
        mux.draw(wires.append)
        assert wires == [b""]


@pytest.mark.parametrize("color", [31, 32])
def test_failure_report_preserves_color_and_omits_links(color: int) -> None:
    """Hidden OSC 8 fields disappear even when visible text wraps at a wide glyph."""
    term = Terminal(rows=4, cols=12)
    frames = []
    for side, digits, ink in (("old", "1234", 31), ("new", "9876", color)):
        term.feed(
            (
                f"\x1b[H\x1b[2J\x1b]2;{side}title\x07"
                f"\x1b]8;id={side}id;https://example.invalid/{side}token\x07"
                f"\x1b[{ink}m{side}token{digits}界</pre><script>&"
                "\x1b[m\x1b]8;;\x07"
            ).encode()
        )
        frames.append(term.frame)
    before, after = frames
    rules = [(r"\w{3}token", "[token]")]
    masks = [r"\d+"]
    example = runpy.run_path(str(_EXAMPLES / "failure_report.py"))
    report = example["failure_report"](before, after, scrubbers=rules, mask=masks)
    for side, frame in zip(("old", "new"), frames, strict=True):
        link = frame[1, 1].hyperlink
        assert link and link.id == f"{side}id"
        assert frame.title == f"{side}title"
        assert side + "id" not in report
        assert side + "token" not in report
        assert frame.title not in report
    for forbidden in (
        "https:",
        "1234",
        "9876",
        "href=",
        "link=",
        "<script",
        "\x1b",
        "replay",
    ):
        assert forbidden not in report
    assert "│[token]···· │↪" in report
    assert "│界&lt;/pre&gt;&lt;scr│↪" in report
    assert "│ipt&gt;&amp;" in report
    assert "cell 0,11 width=0 role=spacer" in report
    assert "cell 1,1 width=0 role=continuation" in report
    assert "cursor 2,5 block visible" in report
    if color == 32:
        assert "- style 0,0:11 fg=ansi:red" in report
        assert "+ style 0,0:11 fg=ansi:green" in report
    else:
        assert "(unchanged)" in report


def test_failure_report_projects_both_screens_before_comparing() -> None:
    """Rules apply to both sides, even with single-pass inputs and split UTF-8."""
    example = runpy.run_path(str(_EXAMPLES / "failure_report.py"))
    term = Terminal(rows=2, cols=40)
    frames = []
    for side in ("old", "new"):
        wire = (
            f"\x1b[H\x1b[2J{side} public user42 key56 "
            f"\x1b]8;id=secret{side};https://secret.invalid/{side}\x07"
            "\x1b[8mhidden界e\u0301\x1b[m\x1b]8;;\x07!\r\n"
            "</pre><img src=x onerror=alert(1)>\u202e"
        ).encode()
        if side == "old":
            term.feed(wire)
        else:
            for value in wire:
                term.feed(bytes([value]))
        frames.append(term.frame)
    report = example["failure_report"](
        *frames, scrubbers=iter([(r"user\d+", "USER")]), mask=iter([r"key\d+"])
    )
    assert "hidden" not in report
    assert "界" not in report and "\u0301" not in report
    assert "secretold" not in report and "secretnew" not in report
    assert "secret.invalid" not in report
    assert "user42" not in report and "key56" not in report
    assert (
        'http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'\""
    ) in report
    for side, frame in zip(("old", "new"), frames, strict=True):
        assert f"{side} public USER ·····       \u3000 !" in report
        assert "hidden界e\u0301!" in frame.text
    assert "cell 0,28 width=2 role=wide" in report
    assert "cell 0,29 width=0 role=continuation" in report
    assert "&lt;/pre&gt;&lt;img" in report and "<img" not in report
    assert "\u202e" not in report
    assert "Review" in report and "before sharing" in report


def test_failure_report_rejects_oversized_viewports() -> None:
    """Reject either oversized input before rendering the comparison."""
    example = runpy.run_path(str(_EXAMPLES / "failure_report.py"))
    small = Terminal(rows=1, cols=1).frame
    large = Terminal(rows=129, cols=128).frame
    for before, after in ((small, large), (large, small)):
        with pytest.raises(ValueError, match="cells"):
            example["failure_report"](before, after, scrubbers=(), mask=())
    dense = Terminal(rows=64, cols=64)
    dense.feed(("e" + "\u0301" * 16 + "\x1b[4095b").encode())
    for before, after in ((small, dense.frame), (dense.frame, small)):
        with pytest.raises(ValueError, match="code points"):
            example["failure_report"](before, after, scrubbers=(), mask=())


def test_failure_report_shows_palette_changes_without_scrollback() -> None:
    """An indexed color can change while the glyph and its style stay the same."""
    example = runpy.run_path(str(_EXAMPLES / "failure_report.py"))
    term = Terminal(rows=1, cols=10)
    term.feed(b"private\r\n\x1b[38;5;19mA")
    before = term.frame
    term.feed(b"\x1b]4;19;#abcdef\x07")
    report = example["failure_report"](before, term.frame, scrubbers=(), mask=())
    assert before.history[0].text == "private"
    assert "private" not in report
    assert "- style 0,0:1 fg=index:19 bg=default #0000af" in report
    assert "+ style 0,0:1 fg=index:19 bg=default #abcdef" in report
