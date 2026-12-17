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
from libvt.testing import diff, golden, serialize_vt_snapshot


@pytest.mark.parametrize(("reverse", "selector"), [(False, b"11"), (True, b"10")])
def test_resolved_golden_compares_the_background_of_blank_columns(
    reverse: bool, selector: bytes
) -> None:
    """Compare the painted background through the selected region's right edge."""
    term = libvt.Terminal(rows=2, cols=4)
    if reverse:
        term.feed(b"\x1b[?5h")
    osc = b"\x1b]" + selector + b";#"
    term.feed(osc + b"102030\x07\x1b[30;41mX\x1b[m")
    before = term.frame
    term.feed(osc + b"304050\x07")
    after = term.frame
    assert before.grid == after.grid
    assert before.appearance.colors(before[0, 1])[1] == (16, 32, 48)
    assert after.appearance.colors(after[0, 1])[1] == (48, 64, 80)

    left = golden(before, colors="resolved")
    right = golden(after, colors="resolved")
    changed = diff(left, right)
    assert "-style 0,1:4 bg=#102030" in changed
    assert "+style 0,1:4 bg=#304050" in changed
    assert "-style 1,0:4 bg=#102030" in changed
    assert "+style 1,0:4 bg=#304050" in changed
    assert golden(before) == golden(after)
    assert serialize_vt_snapshot(before) == serialize_vt_snapshot(after)
    assert golden(before[:1, :1], colors="resolved") == golden(
        after[:1, :1], colors="resolved"
    )
    cropped = golden(after[1:, 2:], colors="resolved").serialize()
    assert "style 0,0:2 bg=#304050" in cropped


@pytest.mark.parametrize(
    ("rendition", "changed"),
    [
        (b"4;58;5;19", True),
        (b"58;5;19", False),
        (b"4;58;2;16;33;50", False),
    ],
    ids=("indexed-underline", "inactive-underline", "fixed-underline"),
)
def test_resolved_golden_tracks_the_color_of_a_drawn_underline(
    rendition: bytes, *, changed: bool
) -> None:
    """Resolve the drawn underline against the palette captured by its frame."""
    term = libvt.Terminal(rows=1, cols=2)
    term.feed(b"\x1b]4;19;#102132\x07\x1b[" + rendition + b"mU")
    before = term.frame
    term.feed(b"\x1b]4;19;#abcdef\x07")
    after = term.frame

    assert before.grid == after.grid
    assert (before.to_html() != after.to_html()) == changed
    assert golden(before) == golden(after)
    assert serialize_vt_snapshot(before) == serialize_vt_snapshot(after)
    assert golden(before[:, 1:], colors="resolved") == golden(
        after[:, 1:], colors="resolved"
    )
    left, right = (golden(frame, colors="resolved") for frame in (before, after))
    assert (left != right) == changed
    if changed:
        assert "underline-rgb=#102132" in left.serialize()
        assert "underline-rgb=#abcdef" in right.serialize()


def test_syrupy_uses_the_box_format_for_a_terminal() -> None:
    """Direct terminal snapshots use the published cells and shared scrubbers."""
    from libvt.errors import ScreenMismatch
    from libvt.testing import assert_box, format_screen_box

    terminal = libvt.Terminal(rows=2, cols=24)
    terminal.feed_text("\x1b[1;32mC:/Temp/job/界\x1b[m")
    frame = terminal.frame
    terminal.feed(b"\x1b[?2026h\rpartial")
    rules = [(pathlib.PureWindowsPath("c:/Temp/job"), "<WORK>")]
    extension = VtSnapshotExtension.configure(scrubbers=rules)()

    box = serialize_vt_snapshot(frame, scrubbers=rules)
    assert "│<WORK>/界" in box
    assert extension.serialize(terminal) == box
    assert extension.serialize(frame) == golden(frame, scrubbers=rules).serialize()
    inline = format_screen_box(frame, scrubbers=rules)
    assert "│<WORK>/界" in inline
    assert_box(terminal, inline, scrubbers=rules)
    with pytest.raises(ScreenMismatch) as mismatch:
        assert_box(terminal, inline, cursor=(0, 0), scrubbers=rules)
    assert mismatch.value.actual is frame
    assert frame.lines[0] == "C:/Temp/job/界"


def test_syrupy_defaults_inherit_and_apply_to_nested_frames() -> None:
    """Inherit display defaults and allow one captured frame to override them."""
    from libvt.testing import vt_screen

    terminal = libvt.Terminal(rows=1, cols=20)
    terminal.feed_text("\x1b[5 q\x1b[31m界A\x1b[0m /tmp/run")
    frame = terminal.frame
    rules = [(pathlib.PurePosixPath("/tmp/run"), "<dir>")]
    configured = VtSnapshotExtension.configure(
        scrubbers=rules, include_styles=False, include_cursor_shape=False
    )
    assert configured.configure() is configured
    assert configured is VtSnapshotExtension.configure(
        scrubbers=rules, include_styles=False, include_cursor_shape=False
    )
    extension = configured()
    simple = extension.serialize(frame)
    assert "│界A <dir>" in simple
    assert not any(line.startswith("style ") for line in simple.splitlines())
    assert "cursor 0,9 visible" in simple.splitlines()
    assert simple in extension.serialize({"pane": frame})

    with_shape = configured.configure(include_cursor_shape=True)().serialize(frame)
    assert "cursor 0,9 bar visible" in with_shape.splitlines()
    assert "│界A <dir>" in with_shape and "fg=ansi:red" not in with_shape

    per_capture = vt_screen(frame, include_styles=True, include_cursor_shape=True)
    override = extension.serialize(per_capture)
    assert (
        "│界A <dir>" in override and "cursor 0,9 bar visible" in override.splitlines()
    )
    assert "fg=ansi:red" in override
    explicit = golden(frame)
    assert extension.serialize(explicit) == explicit.serialize()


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
    assert expected[0].startswith(("cursor:", "row "))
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
    assert (
        "cell 0,0 width=2 role=wide" in first
        and "cell 0,1 width=0 role=continuation" in first
    )
    assert "row 0 cols 2..3: 'A' -> 'B'" in format_vt_diff_lines(second, first)


def test_syrupy_keeps_one_row_format_for_direct_nested_and_scrubbed_frames() -> None:
    """A wide wrap spacer and written trailing blank survive all golden defaults."""
    from libvt.testing import assert_box, format_screen_box, vt_screen

    term = libvt.Terminal(rows=2, cols=4)
    term.feed_text("\x1b[1;32mabc界Z ")
    frame = term.frame
    extension = VtSnapshotExtension()
    picture = golden(frame).serialize()
    assert extension.serialize(term) == picture
    assert extension.serialize(frame) == picture
    assert extension.serialize(vt_screen(frame)) == picture
    assert serialize_vt_snapshot(term) == picture
    assert serialize_vt_snapshot(frame) == picture
    nested = extension.serialize({"pane": frame})
    assert picture in nested
    scrub = VtSnapshotExtension.configure(scrubbers=[("Z", "X")])()
    cleaned = scrub.serialize(frame)
    assert cleaned in scrub.serialize({"pane": frame}) and cleaned.endswith(
        picture.splitlines()[-1]
    )
    assert "unwritten " not in picture
    assert "│abc │↪" in picture and "│界Z │" in picture
    assert "row 1 used=4 written=4" in picture and "bold" in picture
    assert "│界X │" in cleaned
    box = format_screen_box(frame)
    assert_box(frame, box)
    assert "│abc │↪" in box and "│界Z │" in box
    assert "│界Z │" in serialize_vt_snapshot(frame)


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


@pytest.mark.parametrize(
    ("mode", "glyph", "col"),
    [(True, "👩‍🔧", 2), (False, "ᄀᄀ", 4)],
    ids=["stored-cluster", "stored-separate-cells"],
)
@pytest.mark.parametrize("boxed", [False, True], ids=["text", "box"])
def test_assertion_uses_stored_glyph_boundaries_after_mode_change(
    mode: bool, glyph: str, col: int, boxed: bool
) -> None:
    """Point to the changed cell even when the prefix was drawn in another mode."""
    from libvt.errors import ScreenMismatch
    from libvt.testing import assert_box, assert_screen, format_screen_box

    term = libvt.Terminal(rows=1, cols=8)
    enter, leave = ("h", "l") if mode else ("l", "h")
    term.feed_text(f"\x1b[?2027{enter}{glyph}X\x1b[?2027{leave}")
    assert term.frame[0, col].text == "X"
    if boxed:
        original = format_screen_box(term.frame)
        assert_box(term.frame, original)
        with pytest.raises(ScreenMismatch, match=rf"cell \(0, {col}\)"):
            assert_box(term.frame, original.replace("X", "Y"))
    else:
        assert_screen(term.frame, [f"{glyph}X"])
        with pytest.raises(
            ScreenMismatch, match=rf"row 0, column {col}: expected 'Y', actual 'X'"
        ):
            assert_screen(term.frame, [f"{glyph}Y"])


def test_box_requires_each_wrap_and_validates_the_expected_rectangle() -> None:
    """Preview a source wrap at any width and compare all physical box flags."""
    from libvt.errors import ScreenMismatch
    from libvt.testing import assert_box, format_screen_box

    term = libvt.Terminal(rows=2, cols=4)
    term.feed_text("abc界")
    for cols in (0, 2, 3):
        assert format_screen_box(term.frame, cols=cols).splitlines()[1].endswith("│↪")
    original = format_screen_box(term.frame)
    assert_box(term.frame, original)
    with pytest.raises(ScreenMismatch, match="wrap"):
        assert_box(term.frame, original.replace("│↪", "│"))
    with pytest.raises(ScreenMismatch):
        assert_box(term.frame, "┌──┐\n│ab│↪\n└──┘")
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
        "libvt.contrib.pytest",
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


def test_nested_golden_diff_names_cursor_and_styles_after_storage() -> None:
    """A reader of saved frames can report the changed cursor and style intervals."""
    old = libvt.Terminal(rows=1, cols=8)
    old.feed(b"\x1b[32mHi")
    new = libvt.Terminal(rows=1, cols=8)
    new.feed(b"\x1b[31mBye")
    writer = VtSnapshotExtension()
    saved = writer.serialize({"pane": old.frame})
    current = writer.serialize({"pane": new.frame})
    lines = list(VtSnapshotExtension().diff_lines(current, saved))
    assert lines[:3] == [
        "[pane] cursor: 0,2 block visible -> 0,3 block visible",
        "[pane] row 0 cols 0..3: 'Hi ' -> 'Bye'",
        "[pane] styles: r0[0..2]: fg=green -> r0[0..3]: fg=red",
    ]
    assert "libvt-frame 2 1x8" in saved and "fg=ansi:green bg=default" in saved


@pytest.mark.parametrize(
    ("replacement", "width"),
    [(None, 4), ("界", 2), ("語路海岸", 8)],
)
def test_versioned_goldens_keep_written_columns_after_substitution(
    replacement: str | None, width: int
) -> None:
    """Moving a written blank changes each golden at the projected column."""
    from libvt.testing import format_vt_diff_lines, vt_screen

    def build(col: int) -> libvt.Frame:
        term = libvt.Terminal(rows=1, cols=24)
        term.feed(b"/tmp" + f"\x1b[{col}G \x1b[13G!\x1b[H".encode())
        return term.frame

    old, new = build(8), build(9)
    assert old.lines == new.lines and old.cursor == new.cursor
    assert old[0].text_used == new[0].text_used == 13
    assert old[0, 7].written and not new[0, 7].written
    assert not old[0, 8].written and new[0, 8].written
    rules = (
        [(pathlib.PurePosixPath("/tmp"), replacement)]
        if replacement is not None
        else []
    )
    configured = VtSnapshotExtension.configure(scrubbers=rules)()
    previous, current = configured.serialize(old), configured.serialize(new)
    assert previous != current
    assert VtSnapshotExtension().serialize(vt_screen(old, scrubbers=rules)) == previous
    assert serialize_vt_snapshot(old, scrubbers=rules) == previous
    assert serialize_vt_snapshot(new, scrubbers=rules) == current
    if replacement is None:
        assert (
            previous == golden(old).serialize() and current == golden(new).serialize()
        )
        assert golden(old, mask=[re.compile("/tmp")]) != golden(
            new, mask=[re.compile("/tmp")]
        )
    assert f"unwritten 0,{width}:{width + 3}" in previous.splitlines()
    assert f"unwritten 0,{width}:{width + 4}" in current.splitlines()
    before = configured.serialize({"pane": [old]})
    after = configured.serialize({"pane": [new]})
    assert previous in before and current in after and before != after
    for line in (
        f"row 0 cols {width + 3}..{width + 4}: written -> unwritten",
        f"row 0 cols {width + 4}..{width + 5}: unwritten -> written",
    ):
        assert line in format_vt_diff_lines(current, previous)
        assert any(
            summary.endswith(line) for summary in configured.diff_lines(after, before)
        )
    assert configured.serialize(vt_screen(old, include_styles=True)) == previous
    assert previous != serialize_vt_snapshot(new, scrubbers=rules)


def test_golden_records_each_unwritten_interval_in_one_format() -> None:
    """Preserve the physical gaps before and after a wide glyph."""
    term = libvt.Terminal(rows=1, cols=8)
    term.feed(b"A\x1b[4G\x1b[32m\xe7\x95\x8c\x1b[0m\x1b[7GX\x1b[H")
    frame = term.frame
    assert frame.display_lines == ("A  界 X ",)
    for colors in ("tokens", "resolved"):
        text = golden(frame, colors=colors).serialize()
        lines = text.splitlines()
        start = lines.index("row 0 used=7 written=7")
        assert lines[start + 1 : start + 3] == [
            "unwritten 0,1:3",
            "unwritten 0,5:6",
        ]
    assert VtSnapshotExtension().serialize(frame) == golden(frame).serialize()


@pytest.mark.parametrize(
    "row_details",
    [
        "row 0 used=4 written=4 gaps=1:3",
        "row 0 used=4 written=4\nunwritten 0,1:3",
        "row 0 used=4 written=4\nwritten 0,0:1\nwritten 0,3:4",
    ],
    ids=("inline-gaps", "unwritten-intervals", "written-spans"),
)
@pytest.mark.parametrize("nested", [False, True], ids=("frame", "amber"))
def test_v1_golden_compares_earlier_intervals_and_rejects_moved_writing(
    row_details: str, *, nested: bool
) -> None:
    """Compare earlier snapshots without equating a gap and a written space."""
    from libvt.testing import Golden, diff

    old = (
        "libvt-frame 1 1x5\n"
        "┌─────┐\n"
        "│A  B │\n"
        "└─────┘\n"
        f"{row_details}\n"
        "cursor 0,0 block visible"
    )
    term = libvt.Terminal(rows=1, cols=5)
    term.feed(b"A\x1b[4GB\x1b[H")
    gap = term.frame
    term.feed(b"\x1b[2G \x1b[H")
    written = term.frame
    assert gap.display_lines == written.display_lines and gap.cursor == written.cursor
    assert not gap[0, 1].written and written[0, 1].written
    snapshot = VtSnapshotExtension()
    expected: object = Golden(old)
    actual: object = gap
    changed: object = written
    if nested:
        expected = {"pane": [expected]}
        actual = {"pane": [actual]}
        changed = {"pane": [changed]}
    expected_text = snapshot.serialize(expected)
    actual_text = snapshot.serialize(actual)
    assert snapshot.matches(serialized_data=actual_text, snapshot_data=expected_text)
    assert not snapshot.matches(
        serialized_data=snapshot.serialize(changed), snapshot_data=expected_text
    )
    assert Golden(old) == golden(gap)
    assert Golden(old).serialize() == golden(gap).serialize()
    assert diff(Golden(old), gap) == ""
    assert diff(Golden(old), written)
    if nested:
        assert not snapshot.matches(
            serialized_data=snapshot.serialize({"other": [gap]}),
            snapshot_data=expected_text,
        )


def test_v1_golden_preserves_unknown_cursor_fields_when_requested() -> None:
    """A position-only tmux capture carries no known cursor shape or visibility."""
    from libvt.contrib import tmux

    axes = {"cursor_x": 2, "cursor_y": 0}
    unknown = tmux.decode_capture(b"A\n", rows=1, cols=4).frame
    partial = tmux.decode_capture(b"A\n", rows=1, cols=4, metadata=axes).frame
    visible = tmux.decode_capture(
        b"A\n", rows=1, cols=4, metadata=axes | {"cursor_flag": 1}
    ).frame
    extension = VtSnapshotExtension()
    assert extension.serialize(unknown).endswith("\ncursor unknown")
    assert extension.serialize(partial).endswith(
        "\ncursor 0,2 unknown-shape unknown-visibility"
    )
    assert extension.serialize(visible).endswith("\ncursor 0,2 unknown-shape visible")
    assert "unknown-shape" not in VtSnapshotExtension.configure(
        include_cursor_shape=False
    )().serialize(partial)
    assert (
        len({golden(f, include_cursor=False) for f in (unknown, partial, visible)}) == 1
    )


def test_golden_crop_preserves_reported_cursor_fields() -> None:
    """Translate a reported position while preserving its unknown fields."""
    from libvt.contrib import tmux

    frame = tmux.decode_capture(
        b"A\n", rows=1, cols=4, metadata={"cursor_x": 2, "cursor_y": 0}
    ).frame
    unknown = tmux.decode_capture(b"A\n", rows=1, cols=4).frame
    assert (
        golden(frame[:, 1:][:, :2])
        .serialize()
        .endswith("\ncursor 0,1 unknown-shape unknown-visibility")
    )
    assert golden(frame[:, :2]).serialize().endswith("\ncursor absent")
    assert golden(unknown.viewport()[:, :2]).serialize().endswith("\ncursor unknown")


def test_an_ambiguous_old_snapshot_requires_review_even_for_typed_spaces() -> None:
    """The old writer used identical records for a jump and literal spaces."""
    from libvt.testing import format_vt_diff_lines

    old = (
        "libvt-frame 1 1x4\n┌────┐\n│A  B│\n└────┘\n"
        "row 0 used=4 written=4\ncursor 0,3 block visible"
    )
    terminal = libvt.Terminal(rows=1, cols=4)
    terminal.feed(b"A  B")
    extension = VtSnapshotExtension()
    typed = extension.serialize(terminal.frame)
    assert typed == old.replace("libvt-frame 1", "libvt-frame 2")
    assert "header: libvt-frame 1 1x4 -> libvt-frame 2 1x4" in list(
        extension.diff_lines(typed, old)
    )
    terminal.reset()
    terminal.feed(b"A\x1b[4GB")
    skipped = extension.serialize(terminal.frame)
    assert "unwritten 0,1:3" in skipped.splitlines()
    assert skipped != typed
    for received, saved in ((skipped, old), (old, skipped)):
        lines = format_vt_diff_lines(received, saved)
        assert lines == list(extension.diff_lines(received, saved))
        assert lines[0].startswith("header:")
        assert not any("written ->" in line for line in lines)
    assert "row 0 cols 1..3: written -> unwritten" in format_vt_diff_lines(
        skipped, typed
    )
