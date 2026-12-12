"""Check versioned visual presentations separately from the width-preserving golden."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

import pytest

import libvt
from libvt.contrib.syrupy import VtSnapshotExtension
from libvt.testing import golden, serialize_vt_snapshot


def test_path_replacement_preserves_raw_frame_and_does_not_rewrite_uris() -> None:
    """Replace a literal OS path only where a filesystem spelling is displayed."""
    term = libvt.Terminal(rows=2, cols=45)
    term.feed_text("log=c:/Work/[tmp]/a\r\nurl=file:///C:/Work/[tmp]/a")
    saved = term.frame
    output = serialize_vt_snapshot(
        saved, scrubbers=[(pathlib.PureWindowsPath("C:/Work/[tmp]"), "<DIR>")]
    )
    assert "│log=<DIR>/a " in output
    assert "│url=file:///C:/Work/[tmp]/a " in output
    assert saved.lines == ("log=c:/Work/[tmp]/a", "url=file:///C:/Work/[tmp]/a")
    assert (
        "log=" + "·" * 13
        in golden(saved, mask=[re.compile(r"c:/Work/\[tmp\]")]).serialize()
    )


def test_prepared_baseline_and_syrupy_keep_a_styled_wide_transition() -> None:
    """Apply shared substitutions to both endpoints and retain the published value."""
    from libvt.testing import format_vt_diff_lines, vt_screen

    term = libvt.Terminal(rows=2, cols=20)
    term.feed_text("\x1b[32m界A\x1b[0m pid=37\r\nsteady")
    before = term.frame
    term.feed(b"\r\x1b[H\x1b[32m\xe7\x95\x8cB\x1b[0m pid=82")
    rules = [(r"pid=\d+", "pid=<PID>")]
    old = vt_screen(before, include_styles=False)
    step = vt_screen(term.frame, diff=old, scrubbers=rules)
    expected = format_vt_diff_lines(
        serialize_vt_snapshot(term.frame, scrubbers=rules),
        serialize_vt_snapshot(before, scrubbers=rules, include_styles=False),
    )
    assert expected[0].startswith("header:") or expected[0].startswith("row ")
    assert "row 0 cols 2..3: 'A' -> 'B'" in expected
    assert "pid=<PID>" in "\n".join(expected)
    assert VtSnapshotExtension().serialize(step) == "\n".join(expected)


def test_path_context_stops_at_the_supplied_rows() -> None:
    """An explicitly cropped frame can still see the earlier half of a wrapped URI."""
    from libvt.testing import vt_screen

    term = libvt.Terminal(rows=2, cols=10)
    term.feed(b"file:///xx/tmp/run")
    rules = [(pathlib.PurePosixPath("/tmp/run"), "<P>")]
    frame = term.frame
    crop = (1, 2, 0, 10)
    assert (
        serialize_vt_snapshot(
            vt_screen(frame, region=crop, scrubbers=rules)
        ).splitlines()[2]
        == "│/tmp/run  │"
    )
    assert (
        serialize_vt_snapshot(frame[1:2], scrubbers=rules).splitlines()[2]
        == "│<P>       │"
    )


def test_later_scrubber_can_read_text_shifted_beyond_the_viewport() -> None:
    """Apply replacements in order and clip at a complete display cell."""
    term = libvt.Terminal(rows=1, cols=20)
    term.feed(b"file:/a/old /tmp/run")
    rules = [("^old", "longest"), (pathlib.PurePosixPath("/tmp/run"), "<P>")]
    assert (
        serialize_vt_snapshot(term.frame[:, 8:], scrubbers=rules).splitlines()[2]
        == "│longest <P> │"
    )
    small = libvt.Terminal(rows=1, cols=1)
    small.feed(b"x")
    assert (
        serialize_vt_snapshot(small, scrubbers=[("x", "日")]).splitlines()[2] == "│ │"
    )


def test_variation_selectors_keep_the_stored_display_columns() -> None:
    """Record enough width information to highlight the cell following a variation."""
    from libvt.testing import format_vt_diff_lines

    term = libvt.Terminal(rows=1, cols=5)
    term.feed_text("©️A")
    first = serialize_vt_snapshot(term)
    term.feed(b"\bB")
    second = serialize_vt_snapshot(term)
    assert 'columns: {"0":[2,0,1,1,1]}' in first
    assert "row 0 cols 2..3: 'A' -> 'B'" in format_vt_diff_lines(second, first)


def test_failure_locates_stored_columns_after_mode_changes() -> None:
    """The width of an already printed glyph controls the next mismatch position."""
    from libvt.testing import assert_screen

    term = libvt.Terminal(rows=1, cols=4)
    term.feed_text("\x1b[?2027l©️Z\x1b[?2027h")
    with pytest.raises(AssertionError) as caught:
        assert_screen(term.frame, ["©️z"])
    assert "row 0, column 1: expected 'z', actual 'Z'" in str(caught.value)

    term.feed(b"\r\x1b[KOK  ")
    with pytest.raises(AssertionError) as edge:
        assert_screen(term.frame, ["OK  !"])
    assert "column 4: expected '!', actual outside the viewport" in str(edge.value)


def test_box_requires_each_wrap_and_validates_the_expected_rectangle() -> None:
    """Preview a source wrap at any width and compare all physical box flags."""
    from libvt.errors import ScreenMismatch
    from libvt.testing import assert_box, format_screen_box

    term = libvt.Terminal(rows=2, cols=4)
    term.feed_text("abc界")
    for cols in (0, 2, 3):
        assert format_screen_box(term.frame, cols=cols).splitlines()[1].endswith("│W")
    original = format_screen_box(term.frame)
    assert_box(term.frame, original)
    with pytest.raises(ScreenMismatch, match="wrap"):
        assert_box(term.frame, original.replace("│W", "│"))
    with pytest.raises(ScreenMismatch):
        assert_box(term.frame, "┌──┐\n│ab│W\n└──┘")
    for invalid in ("┌──┐\n└──┘", "┌─x┐\n│ab│\n└──┘", "┌──┐\n│abc│\n└──┘"):
        with pytest.raises(ValueError, match="box"):
            assert_box(term.frame, invalid)
    with pytest.raises(ScreenMismatch):
        assert_box(term.frame, original.replace("界  ", "e\u2028f "))


def test_text_assertion_keeps_explicit_physical_blank_rows_and_spaces() -> None:
    """A multiline literal has one framing newline and any remaining physical rows."""
    from libvt.errors import ScreenMismatch
    from libvt.testing import assert_screen

    term = libvt.Terminal(rows=2, cols=4)
    assert_screen(term, ["", ""])
    term.feed(b"X")
    assert_screen(term, ["X", ""])
    with pytest.raises(ScreenMismatch):
        assert_screen(term, " X")
    with pytest.raises(ScreenMismatch):
        assert_screen(term, "\n\n  X\n")
    term.reset()
    term.feed(b"\r\nX")
    assert_screen(term, "\n\n  X\n")
    term.reset()
    term.feed(b" X")
    assert_screen(term, " X")


def test_nested_saved_publication_and_plain_text_take_separate_diff_paths(
    tmp_path: pathlib.Path,
) -> None:
    """A wide-cell change retains its typed key in a different Amber reader."""
    from syrupy.data import Snapshot, SnapshotCollection

    from libvt.testing import vt_screen

    term = libvt.Terminal(rows=1, cols=8)
    term.feed_text("界A")
    extension = VtSnapshotExtension()
    path = str(tmp_path / "panes.ambr")
    collection = SnapshotCollection(location=path)
    old = extension.serialize(
        {"panes": [None, {True: vt_screen(term), "True": serialize_vt_snapshot(term)}]}
    )
    collection.add(Snapshot(name="panes", data=old))
    extension.write_snapshot_collection(snapshot_collection=collection)
    term.feed_text("\r界B")
    comparison = extension.serialize(
        {"panes": [None, {"True": serialize_vt_snapshot(term), True: vt_screen(term)}]}
    )
    reader = VtSnapshotExtension()
    disk = reader.read_snapshot_collection(path).get("panes")
    assert disk is not None and isinstance(disk.data, str)
    lines = list(reader.diff_lines(comparison, disk.data))
    assert "[panes][#1][True] row 0 cols 2..3: 'A' -> 'B'" in lines
    assert not any(line.startswith("[panes][#1]['True'] row") for line in lines)
    plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]
    assert sum("│界B " in line for line in plain) == 2


def test_default_scrubber_resolves_once_and_preserves_an_opaque_matcher() -> None:
    """Configured filters freeze an unhashable path and respect Amber matchers."""
    from libvt.testing import vt_screen

    class Folder:
        calls = 0

        def __fspath__(self) -> str:
            self.calls += 1
            return "/tmp/[case]"

    folder = Folder()
    extension = VtSnapshotExtension.configure(scrubbers=[(folder, "<work>")])
    assert extension is VtSnapshotExtension.configure(
        scrubbers=[(pathlib.PurePosixPath("/tmp/[case]"), "<work>")]
    )
    term = libvt.Terminal(rows=1, cols=23)
    term.feed_text("/tmp/[case]/live")
    results = extension().serialize(
        {"shown": vt_screen(term), "masked": term},
        matcher=lambda data, path, /: (
            "ordinary" if path and path[-1][0] == "masked" else data
        ),
    )
    assert "<work>/live" in results and "ordinary" in results
    assert "/tmp/[case]" not in results
    assert folder.calls == 1


@pytest.mark.slow  # Compare snapshots across pytest sessions.
def test_installed_golden_marks_the_entire_changed_glyph(
    tmp_path: pathlib.Path,
) -> None:
    """Compare two installed pytest runs and replay the changed styled cell."""
    from libvt.recording import Recording
    from libvt.style import AnsiColor

    script = tmp_path / "test_glyph.py"
    script.write_text(
        """import os
from libvt.testing import golden

def test_glyph(vt_factory, vt_snapshot):
    terminal = vt_factory(rows=1, cols=8)
    terminal.feed_text("│\\x1b[1;32m" + os.environ["VT_TEST_GLYPH"] + "\\x1b[m│")
    assert golden(terminal.frame) == vt_snapshot
""",
        encoding="utf-8",
    )
    args = [
        sys.executable,
        "-I",
        "-X",
        "utf8",
        "-m",
        "pytest",
        "-vv",
        "--color=no",
        "--tb=short",
        "-p",
        "syrupy",
        "-p",
        "libvt.pytest_plugin",
        "--vt-replay-dir=recordings",
        script.name,
    ]
    env = dict(
        os.environ,
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        NO_COLOR="1",
    )
    for glyph, write, exit_code in (
        ("界", True, 0),
        ("界", False, 0),
        ("海", False, 1),
    ):
        result = subprocess.run(
            [*args, *(["--snapshot-update"] if write else [])],
            cwd=tmp_path,
            env={**env, "VT_TEST_GLYPH": glyph},
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        assert result.returncode == exit_code, result.stdout + result.stderr
    assert "row 0 cols 1..3: '界' -> '海'" in result.stdout
    assert "│ ^^     │" in result.stdout
    (recording,) = (tmp_path / "recordings").glob("*.vtr")
    replay = Recording.load(recording).replay(chunk_size=1).frame
    cell = replay[0, 1]
    assert (cell.text, cell.width, cell.style.bold) == ("海", 2, True)
    assert cell.style.fg == AnsiColor.GREEN
    assert replay[0, 2].role == "continuation"


@pytest.mark.parametrize(
    ("first", "second", "hidden", "summary", "guide"),
    [
        ("│©️│", "│☀️│", None, "row 0 cols 1..3: '©️' -> '☀️'", "│ ^^     │"),
        ("│界│", "│A │", None, "row 0 cols 1..3: '界' -> 'A '", "│ ^^     │"),
        ("│界│", "│海│", "界", "row 0 cols 1..3: '··' -> '海'", "│ ^^     │"),
        ("A界X界", "A海X水", None, "row 0 cols 1..6: '界X界' -> '海X水'", "│ ^^ ^^  │"),
    ],
)
def test_saved_golden_compares_complete_physical_cells(
    first: str,
    second: str,
    hidden: str | None,
    summary: str,
    guide: str,
) -> None:
    """Stored wide roles also apply to variation sequences and display masks."""
    from libvt.testing import format_vt_diff_lines

    before = libvt.Terminal(rows=1, cols=8)
    before.feed_text(first)
    after = libvt.Terminal(rows=1, cols=8)
    after.feed_text(second)
    mask = (re.compile(hidden),) if hidden is not None else ()
    lines = format_vt_diff_lines(
        golden(after).serialize(), golden(before, mask=mask).serialize()
    )
    assert summary in lines
    assert "  " + guide in lines
