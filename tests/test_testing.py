"""Tests for the visual assertions, snapshots and scrubbers in ``libvt.testing``."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

import pytest

from libvt import Terminal
from libvt.config import Config, Profile, UnicodeBehavior
from libvt.errors import ScreenMismatch
from libvt.frame import Rect
from libvt.testing import (
    CursorExpectation,
    assert_box,
    assert_screen,
    diff,
    format_screen_box,
    format_vt_diff_lines,
    golden,
    serialize_vt_snapshot,
    vt_screen,
)

_CJK = Config(profile=Profile(unicode=UnicodeBehavior(ambiguous_width=2)))


def _term(
    rows: int,
    cols: int,
    text: str = "",
    *,
    cjk: bool = False,
    config: Config | None = None,
) -> Terminal:
    """Build a terminal and print ``text`` on it."""
    term = Terminal(rows=rows, cols=cols, config=config or (_CJK if cjk else Config()))
    term.feed_text(text)
    return term


def _diff(old: Terminal, new: Terminal) -> list[str]:
    """Compare two terminals the way a snapshot assertion does."""
    return format_vt_diff_lines(serialize_vt_snapshot(new), serialize_vt_snapshot(old))


class _Provider:
    """A path provider that spells itself differently each time it is asked."""

    def __init__(self, *names: str) -> None:
        self.names = iter(names)

    def __fspath__(self) -> str:
        return next(self.names)


def test_assertions_use_the_frames_ambiguous_width() -> None:
    """A frame that measures ambiguous characters as wide boxes and compares so."""
    term = _term(1, 4, "A±B", cjk=True)
    boxed = format_screen_box(term)
    assert boxed == "┌────┐\n│A±B│\n└────┘"
    assert_box(term, boxed)
    assert_box(term.frame, boxed)
    with pytest.raises(ScreenMismatch) as caught:
        assert_screen(term.frame, "AΩX")
    assert "│A±B│" in str(caught.value)

    wrapped = _term(2, 4, "AΩB!", cjk=True)
    assert_box(wrapped, "┌────┐\n│AΩB│↪\n│!   │\n└────┘")


def test_link_targets_escape_bidi_and_control_text() -> None:
    """A link target with a right-to-left override or control text is shown escaped."""
    term = _term(1, 10, "\x1b]8;;https://x/\u202eevil\u0085z\x1b\\LINK\x1b]8;;\x1b\\")
    shown = serialize_vt_snapshot(term)
    assert 'link=[null, "https://x/\\u202eevil\\u0085z"]' in shown
    assert "\u202e" not in shown
    assert "\u0085" not in shown
    with pytest.raises(ScreenMismatch) as caught:
        assert_box(term, "┌──────────┐\n│mismatch  │\n└──────────┘")
    message = str(caught.value)
    assert "\\u202e" in message
    assert "\u202e" not in message


@pytest.mark.parametrize(
    ("rows", "cols", "payload", "expected", "cursor", "diagnostic"),
    [
        (
            1,
            8,
            "\x1b[?2027l\u200d\u0301X",
            ["\u200d\u0301Y"],
            ...,
            "expected '\\u200d', actual 'X'",
        ),
        (1, 8, "ready>", ["ready> "], ..., "column 6: expected ' ', actual padding"),
        (1, 8, "ready> ", ["ready>"], ..., "column 6: expected padding, actual ' '"),
        (
            1,
            2,
            "OK",
            ["OK!"],
            ...,
            "column 2: expected '!', actual outside the viewport",
        ),
        (1, 2, "OK", ["OK", "extra"], ..., "row 1 beyond the viewport"),
        (
            2,
            6,
            "\x1b[41m\x1b[2K\r\nOK",
            [" ", "OK"],
            ...,
            "row 0, column 0: expected ' ', actual padding",
        ),
        (1, 6, "OK", ["OK"], (0, 5), "Cursor differs: expected (0, 5), actual (0, 2)"),
    ],
    ids=[
        "zero-width-join",
        "written-space-expected",
        "padding-expected",
        "outside-viewport",
        "extra-row",
        "erased-blank-is-padding",
        "cursor",
    ],
)
def test_assert_screen_names_the_exact_cell_or_boundary(
    rows: int,
    cols: int,
    payload: str,
    expected: list[str],
    cursor: CursorExpectation,
    diagnostic: str,
) -> None:
    """A mismatch names the stored cell, the row boundary or the cursor."""
    term = _term(rows, cols, payload)
    with pytest.raises(ScreenMismatch) as caught:
        assert_screen(term, expected, cursor=cursor)
    assert diagnostic in str(caught.value)


@pytest.mark.parametrize(
    ("cols", "actual", "expected", "cjk", "column", "shown_expected", "shown_actual"),
    [
        (6, "ab", "a\u0301b", False, 0, "'a\u0301'", "'a'"),
        (6, "a\u0301b", "ab", False, 0, "'a'", "'a\u0301'"),
        (4, "Ωa\u0301b", "Ωab", True, 2, "'a'", "'a\u0301'"),
        (5, "\x1b[?2027l🇺🇬z", "🇺🇸z", False, 1, "'🇸'", "'🇬'"),
        (6, "\x1b[?2027l©️a\x1b[?2027h", "©️b", False, 1, "'b'", "'a'"),
        (4, "日X ", "日X", False, 3, "padding", "' '"),
    ],
    ids=["combining", "extra-combining", "cjk-width", "flag", "variation", "wide"],
)
def test_screen_difference_uses_complete_glyphs_and_stored_columns(
    cols: int,
    actual: str,
    expected: str,
    cjk: bool,
    column: int,
    shown_expected: str,
    shown_actual: str,
) -> None:
    """The mismatch names whole glyphs at the physical column the cell occupies."""
    term = _term(1, cols, actual, cjk=cjk)
    with pytest.raises(ScreenMismatch) as error:
        assert_screen(term.frame, [expected])
    assert str(error.value).splitlines()[2] == (
        f"First difference at row 0, column {column}: "
        f"expected {shown_expected}, actual {shown_actual}"
    )

    # A wide glyph that wrapped leaves a padding column on the row above it.
    wrapped = _term(2, 4, "abc日")
    with pytest.raises(ScreenMismatch) as spacer:
        assert_screen(wrapped.frame, ["abcX", "日"])
    assert str(spacer.value).splitlines()[2] == (
        "First difference at row 0, column 3: expected 'X', actual padding"
    )


def test_assert_screen_preserves_leading_spaces_on_single_and_multilines() -> None:
    """Only triple-quoted blocks starting with a newline dedent common indentation."""
    single = _term(2, 6, "  hi")
    assert_screen(single, "  hi")
    assert_screen(single, "  hi\n")
    assert_screen(single, single.frame.text + "\n")

    spaces = _term(2, 6, "  ")
    assert_screen(spaces, "  ")
    assert_screen(spaces, "  \n")

    two_indented = _term(2, 10, "  hi\r\n  there")
    assert_screen(two_indented, "  hi\n  there")
    assert_screen(two_indented, two_indented.frame.text)

    triple = _term(2, 10, "hello\r\n  world")
    assert_screen(
        triple,
        """
        hello
          world
        """,
    )


@pytest.mark.parametrize("scrollback", [2000, 0], ids=["kept", "dropped"])
def test_scrubbing_ignores_history_rows_above_the_viewport(scrollback: int) -> None:
    """A match that needs a retained row never forms, kept or not."""
    config = Config(scrollback=scrollback)
    term = _term(2, 5, config=config)
    term.feed_text("\x1b[31mabcdefg\x1b[0m\r\nDone")
    if scrollback:
        history = term.frame.history[-1]
        assert (history.text, history.wrapped) == ("abcde", True)
    assert serialize_vt_snapshot(term, scrubbers=[(r"abcdefg", "*")]) == (
        "libvt-frame 2 2x5\n"
        "┌─────┐\n"
        "│fg   │\n"
        "│Done │\n"
        "└─────┘\n"
        "row 0 used=2 written=2\n"
        "style 0,0:2 fg=ansi:red bg=default\n"
        "row 1 used=4 written=4\n"
        "cursor 1,4 block visible"
    )

    # A cleared screen does not bring back the wrapped line scrolled above it.
    term = _term(2, 20, "wrapped_head_0123456TAIL\r\nnext", config=config)
    if scrollback:
        assert term.frame.history[-1].wrapped
    term.feed_text("\x1b[2J\x1b[HFresh pid=912")
    shown = serialize_vt_snapshot(term, scrubbers=[(r"pid=\d+", "pid=<PID>")])
    assert "wrapped_head" not in shown
    assert "│Fresh pid=<PID>     │" in shown


def test_scrubber_pattern_validation() -> None:
    """Invalid replacements, patterns and path spellings raise the documented errors."""

    class _EmptyPath:
        def __fspath__(self) -> str:
            return ""

    class _BytesPath:
        def __fspath__(self) -> bytes:
            return b"/tmp/raw"

    term = _term(1, 8)
    with pytest.raises(ValueError, match="must not be empty"):
        serialize_vt_snapshot(term, scrubbers=[(_EmptyPath(), "<TMP>")])
    with pytest.raises(TypeError, match="PathLike"):
        serialize_vt_snapshot(term, scrubbers=[(_BytesPath(), "<TMP>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="bytes pattern"):
        serialize_vt_snapshot(term, scrubbers=[(re.compile(b"raw"), "<B>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="scrubber pattern"):
        serialize_vt_snapshot(term, scrubbers=[(123, "<X>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="replacement must be text"):
        serialize_vt_snapshot(term, scrubbers=[("x", b"y")])  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("rows", "cols", "text", "scrubbers", "shown", "cursor"),
    [
        (2, 5, "x\r\nDone", [("x", "long replacement")], ["long ", "Done "], (1, 4)),
        (
            1,
            18,
            "    Log: /tmp/log",
            [(r"/tmp/log", "<LOG>")],
            ["    Log: <LOG>    "],
            (0, 14),
        ),
        (
            1,
            60,
            "  - hung-repo  -> /work/hung-repo  (100.2s elapsed)",
            [(r"\d+\.\ds", "<DUR>")],
            ["  - hung-repo  -> /work/hung-repo  (<DUR> elapsed)"],
            (0, 50),
        ),
        (
            1,
            20,
            "pid=\x1b[33m9\x1b[0m  ok",
            [(r"pid=\d+", "pid=<PID>")],
            ["pid=<PID>  ok       "],
            (0, 13),
        ),
        (1, 7, "│pid=\x1b[33m9\x1b[0m│", [(r"pid=\d+", "pid=?")], ["│pid=?│"], (0, 6)),
        (
            2,
            16,
            "┌──────────────┐\r\n│ \x1b[36mpid=9      \x1b[0mOK│",
            [(r"pid=\d+ +", "pid=<PID>  ")],
            ["┌──────────────┐", "│ pid=<PID>  OK│"],
            (1, 15),
        ),
        (
            2,
            16,
            "┌──────────────┐\r\n│ \x1b[36mpid=48291  \x1b[0mOK│",
            [(r"pid=\d+ +", "pid=<PID>  ")],
            ["┌──────────────┐", "│ pid=<PID>  OK│"],
            (1, 15),
        ),
        (
            1,
            40,
            "│ path=/tmp/very/long/dir │ ok   │",
            [(r"/tmp/[^ │]+ *", "<TMP> ")],
            ["│ path=<TMP> │ ok   │"],
            (0, 21),
        ),
        (
            1,
            40,
            "├ pid=482910 │ 100.2s   ┤",
            [(r"pid=\d+ +", "pid=<PID> "), (r"\d+\.\ds +", "<DUR> ")],
            ["├ pid=<PID> │ <DUR> ┤"],
            (0, 21),
        ),
        (
            1,
            40,
            "│ /tmp/abcdef123/run-1   OK │",
            [(r"/tmp/[^/]+", "<TMP>"), (r"run-\d+ +", "run-<ID> ")],
            ["│ <TMP>/run-<ID> OK │"],
            (0, 21),
        ),
    ],
    ids=[
        "clip",
        "indent",
        "intercolumn",
        "growing",
        "tight-divider",
        "fixed-field-short",
        "fixed-field-long",
        "border-padding",
        "two-fields",
        "composed-path",
    ],
)
def test_scrubber_padding_follows_the_callers_choice(
    rows: int,
    cols: int,
    text: str,
    scrubbers: list[tuple[str, str]],
    shown: list[str],
    cursor: tuple[int, int],
) -> None:
    """Only the padding the pattern selects changes; the rest keeps its spacing."""
    term = _term(rows, cols, "\x1b[?1049h" + text)
    lines = serialize_vt_snapshot(term, scrubbers=scrubbers).splitlines()
    assert lines[-1] == f"cursor {cursor[0]},{cursor[1]} block visible"
    assert lines[2 : 2 + rows] == [f"│{row:<{cols}}│" for row in shown]


@pytest.mark.parametrize(
    ("rows", "cols", "text", "pattern", "cursor", "shown", "tail"),
    [
        (1, 10, "ab\x1b[1;8H", r"(?<=ab)", (0, 8), ["abX       "], ""),
        (1, 10, "ab     ", r"(?<=ab)", (0, 8), ["abX       "], ""),
        (1, 5, "ab", r"$", (0, 3), ["abX  "], ""),
        (
            1,
            8,
            "\x1b[36m日\x1b[31mA\x1b[0m\x1b[1;2H",
            r"(?=日)",
            (0, 2),
            ["X日A    "],
            "",
        ),
        (1, 4, "ab\x1b[36m日", r"(?=日)", (0, 3), ["abX "], ""),
        (
            3,
            5,
            "a123日\x1b[3;1H\x1b[44m\x1b[2K\x1b[0m\x1b[2;2H",
            r"zzz",
            (1, 1),
            ["a123 ", "日   ", "     "],
            "style 2,0:5 fg=default bg=ansi:blue",
        ),
    ],
    ids=[
        "moved-cursor",
        "spaces",
        "text-end",
        "before-wide",
        "clipped-wide",
        "no-match",
    ],
)
def test_scrub_insertion_keeps_the_cursor_on_its_cell(
    rows: int,
    cols: int,
    text: str,
    pattern: str,
    cursor: tuple[int, int],
    shown: list[str],
    tail: str,
) -> None:
    """Text inserted before the cursor's cell moves the cursor with that cell."""
    term = _term(rows, cols, text)
    if text.endswith("日"):
        assert term.frame.cursor is not None
        assert term.frame.cursor.pending_wrap
        assert term.frame.cursor.col == cols - 1
    output = serialize_vt_snapshot(term, scrubbers=[(pattern, "X")])
    lines = output.splitlines()
    assert lines[-1] == f"cursor {cursor[0]},{cursor[1]} block visible"
    for line, row in zip(lines[2 : 2 + rows], shown, strict=True):
        assert line.startswith(f"│{row}│")
    if tail:
        assert lines[-2] == tail


@pytest.mark.parametrize("region", [None, (0, 1, 0, 12)], ids=["same-crop", "own-crop"])
def test_diff_uses_prepared_baseline_options(
    region: tuple[int, int, int, int] | None,
) -> None:
    """Shared options apply first, then the prepared baseline's own overrides."""
    term = _term(1, 16, "x pid=123 \x1b[31mOLD")
    before = term.frame
    term.feed_text("\r\x1b[2Ky pid=456 \x1b[32mNEW")
    crop = (0, 1, 2, 14)
    shared = [(r"pid=\d+", "pid=<PID>")]
    baseline_only = [("OLD", "PENDING")]
    baseline = vt_screen(
        before, region=region, scrubbers=baseline_only, include_styles=False
    )

    current = serialize_vt_snapshot(vt_screen(term, region=crop), scrubbers=shared)
    previous = serialize_vt_snapshot(
        vt_screen(before, region=region or crop, include_styles=False),
        scrubbers=[*shared, *baseline_only],
    )
    expected = "\n".join(format_vt_diff_lines(current, previous))
    view = vt_screen(term, diff=baseline, region=crop, scrubbers=shared)
    assert serialize_vt_snapshot(view) == expected

    # A baseline that already compares two frames cannot be compared again.
    with pytest.raises(ValueError, match="single frame"):
        serialize_vt_snapshot(vt_screen(term, diff=vt_screen(term, diff=before)))


@pytest.mark.integration
def test_serializer_imports_without_syrupy_or_pytest() -> None:
    """The snapshot serializer and diff run when neither syrupy nor pytest imports."""
    script = (
        "import sys\n"
        "sys.modules['syrupy'] = None\n"
        "sys.modules['pytest'] = None\n"
        "from libvt import Terminal\n"
        "from libvt.testing import ("
        "format_vt_diff_lines, serialize_vt_snapshot, vt_screen)\n"
        "t1, t2 = Terminal(rows=1, cols=16), Terminal(rows=1, cols=16)\n"
        "t1.feed(b'pid=48210 \\x1b[1;32mPASS\\x1b[0m')\n"
        "t2.feed(b'pid=9     \\x1b[1;31mFAIL\\x1b[0m')\n"
        "sc = [(r'pid=\\d+ +', 'pid=<PID> ')]\n"
        "s1 = serialize_vt_snapshot(vt_screen(t1, scrubbers=sc))\n"
        "s2 = serialize_vt_snapshot(vt_screen(t2, scrubbers=sc))\n"
        "diff = format_vt_diff_lines(s2, s1)\n"
        "assert \"row 0 cols 10..14: 'PASS' -> 'FAIL'\" in diff[0], diff\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", script],
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize(
    ("chunks", "closing"),
    [
        ((b"OLD\x1b[?2026h\rNEW",), (b"\x1b[?2026l",)),
        ((b"OLD\x1b[?", b"2026", b"h\rNE", b"W"), (b"\x1b[?20", b"26l")),
        (
            tuple(bytes([byte]) for byte in b"OLD\x1b[?2026h\rNEW"),
            tuple(bytes([byte]) for byte in b"\x1b[?2026l"),
        ),
    ],
    ids=["whole", "split-control", "one-byte"],
)
def test_terminal_assertions_read_the_published_frame(
    chunks: tuple[bytes, ...], closing: tuple[bytes, ...]
) -> None:
    """During a synchronized update every helper sees the last published frame."""
    term = _term(1, 6)
    for chunk in chunks:
        term.feed(chunk)

    old_box = "┌──────┐\n│OLD   │\n└──────┘"
    new_box = "┌──────┐\n│NEW   │\n└──────┘"
    header = "libvt-frame 2 1x6\n"
    footer = "\nrow 0 used=3 written=3\ncursor 0,3 block visible"
    held = term.working_frame()

    assert_screen(term, "OLD", cursor=(0, 3))
    assert_screen(term.frame, "OLD", cursor=(0, 3))
    assert_screen(held, "NEW", cursor=(0, 3))
    with pytest.raises(ScreenMismatch):
        assert_screen(term, "NEW")
    assert_box(term, old_box, cursor=(0, 3))
    assert_box(held, new_box, cursor=(0, 3))
    with pytest.raises(ScreenMismatch):
        assert_box(term, new_box)

    assert format_screen_box(term) == old_box
    assert format_screen_box(held) == new_box
    assert serialize_vt_snapshot(term) == header + old_box + footer
    assert serialize_vt_snapshot(vt_screen(term)) == header + old_box + footer
    assert serialize_vt_snapshot(held) == header + new_box + footer
    summary = serialize_vt_snapshot(vt_screen(held, diff=term)).splitlines()[0]
    assert summary == "row 0 cols 0..3: 'OLD' -> 'NEW'"

    for chunk in closing:
        term.feed(chunk)
    assert_screen(term, "NEW", cursor=(0, 3))
    assert_box(term.frame, new_box, cursor=(0, 3))
    assert serialize_vt_snapshot(vt_screen(term)) == header + new_box + footer


def test_a_diff_resolves_each_path_provider_once() -> None:
    """Both frames of a diff share the spelling a path provider gave once."""
    term = _term(1, 16, "/first")
    before = term.frame
    names = ("/first", "/second")
    unchanged = vt_screen(before, diff=before, scrubbers=[(_Provider(*names), "X")])
    assert serialize_vt_snapshot(unchanged) == "(unchanged)"
    view = vt_screen(term, diff=before, scrubbers=[(_Provider(*names), "X")])
    assert serialize_vt_snapshot(view) == "(unchanged)"
    assert serialize_vt_snapshot(view) == "(unchanged)"

    # A provider that is not a pure path matches only the spelling it supplies.
    for visible, expected in [
        (r"C:\Temp\run", "<P>"),
        (r"c:\Temp\run", r"c:\Temp\run"),
        ("C:/Temp/run", "C:/Temp/run"),
    ]:
        shown = serialize_vt_snapshot(
            _term(1, 20, visible), scrubbers=[(_Provider(r"C:\Temp\run"), "<P>")]
        )
        assert shown.splitlines()[2] == f"│{expected:20}│"


def _path(path: pathlib.PurePath) -> list[tuple[pathlib.PurePath, str]]:
    return [(path, "<TMP>")]


_WINDOWS = pathlib.PureWindowsPath(r"C:\Temp\run[0]")
_POSIX_URI = pathlib.PurePosixPath("/tmp/test_sync[jobs=2]/c++")
_POSIX_URI_TEXT = "file:///tmp/test_sync%5Bjobs%3D2%5D/c%2B%2B"


@pytest.mark.parametrize(
    ("scrubbers", "visible", "expected"),
    [
        (_path(_WINDOWS), r"C:\Temp\run[0]\log", "<TMP>/log"),
        (_path(_WINDOWS), r"c:\Temp/run[0]/log", "<TMP>/log"),
        (_path(pathlib.PureWindowsPath("C:run[0]")), "c:run[0]/log", "<TMP>/log"),
        (
            _path(pathlib.PureWindowsPath(r"\\srv\share\run[0]")),
            "//srv/share/run[0]/log",
            "<TMP>/log",
        ),
        (
            _path(pathlib.PureWindowsPath(r"\\srv\share\dir[0]")),
            r"\\srv\share\dir[0]\ok",
            "<TMP>/ok",
        ),
        (_path(_WINDOWS), "C:/temp/run[0]/log", "<TMP>/log"),
        (
            _path(pathlib.PureWindowsPath(r"C:\Users\runner\Temp\test[0]")),
            "file:///C:/Users/runner/Temp/test%5B0%5D/a.log",
            "file:///C:/Users/runner/Temp/test%5B0%5D/a.log",
        ),
        (
            _path(pathlib.PurePosixPath(r"/tmp/run[0]\c++")),
            r"/tmp/run[0]\c++/log",
            "<TMP>/log",
        ),
        (
            _path(pathlib.PurePosixPath(r"/tmp/run[0]\c++")),
            "/tmp/run[0]/c++/log",
            "/tmp/run[0]/c++/log",
        ),
        (
            _path(pathlib.PurePosixPath("/tmp/run")),
            "file:///tmp/run/log",
            "file:///tmp/run/log",
        ),
        (
            _path(pathlib.PurePosixPath("/tmp/run")),
            "https://x?q=/tmp/run",
            "https://x?q=/tmp/run",
        ),
        (_path(pathlib.PurePosixPath("/tmp/run")), "x:/tmp/run", "x:/tmp/run"),
        (_path(pathlib.PurePosixPath("x:/tmp/run")), "x:/tmp/run", "x:/tmp/run"),
        (_path(pathlib.PurePosixPath("file")), "file:", "file:"),
        (
            _path(pathlib.PurePosixPath("/x /x")),
            "https://h/x /x /x",
            "https://h/x <TMP>",
        ),
        (
            _path(pathlib.PurePosixPath("/tmp/run")),
            "/tmp/run https://host/日/tmp/run /tmp/run",
            "<TMP> https://host/日/tmp/run <TMP>",
        ),
        (
            [
                (_POSIX_URI, "<TMP>"),
                (r"\(\d+\)", "(<N>)"),
                (re.compile(r"pid=\d+"), "pid=<PID>"),
            ],
            f"{_POSIX_URI}/out(1).log pid=42 {_POSIX_URI_TEXT}/out",
            f"<TMP>/out(<N>).log pid=<PID> {_POSIX_URI_TEXT}/out",
        ),
        (
            [(_POSIX_URI, "<TMP>"), (re.escape(_POSIX_URI_TEXT), "<URI>")],
            f"{_POSIX_URI}/out {_POSIX_URI_TEXT}/out",
            "<TMP>/out <URI>/out",
        ),
    ],
    ids=[
        "windows-backslashes",
        "windows-mixed-separators",
        "windows-drive-relative",
        "unc-forward-slashes",
        "unc-backslashes",
        "windows-component-case",
        "windows-encoded-uri",
        "posix-backslash-in-name",
        "posix-slash-for-backslash",
        "file-uri",
        "uri-query",
        "one-letter-scheme",
        "posix-drive-like-path",
        "empty-file-uri",
        "literal-after-uri",
        "uri-span-with-wide-text",
        "encoded-uri-and-patterns",
        "explicit-uri-pattern",
    ],
)
def test_pathlike_scrubbers_match_literal_paths(
    scrubbers: list[tuple[pathlib.PurePath, str]], visible: str, expected: str
) -> None:
    """A path matches its literal spelling and never rewrites a URI around it."""
    cols = len(f"dir={visible}") + 8
    term = _term(1, cols, f"dir={visible}")
    row = f"dir={expected}"
    wide = row.count("日")
    lines = serialize_vt_snapshot(term, scrubbers=scrubbers).splitlines()
    assert lines[:4] == [
        f"libvt-frame 2 1x{cols}",
        "┌" + "─" * cols + "┐",
        f"│{row}" + " " * (cols - len(row) - wide) + "│",
        "└" + "─" * cols + "┘",
    ]
    assert lines[-1] == f"cursor 0,{len(row) + wide} block visible"


def test_golden_diff_preserves_unicode_separators_inside_cells() -> None:
    """Only a physical newline separates rows in a golden file."""
    before = _term(1, 6, "A\u2028X")
    after = _term(1, 6, "A\u2029X")
    changes = diff(before, after)
    assert "-│A\u2028X   │" in changes
    assert "+│A\u2029X   │" in changes


def test_format_vt_diff_lines_pairs_rows_and_reports_style_deltas() -> None:
    """Changed rows pair up, with column guides, style summaries and nested diffs."""
    old = _term(
        3, 24, "\x1b[32mCloning into alpha...\x1b[0m\r\nReceiving: 12%\r\nSyncing [0/2]"
    )
    new = _term(
        3,
        24,
        "\x1b[32m+ Synced alpha\x1b[0m\r\n"
        "\x1b[31mx Failed beta\x1b[0m\r\n"
        "Summary: 2 repos",
    )
    diff = _diff(old, new)
    assert diff[:5] == [
        "cursor: 2,13 block visible -> 2,16 block visible",
        "row 0 cols 0..21: 'Cloning into alpha...' -> '+ Synced alpha       '",
        "row 1 cols 0..14: 'Receiving: 12%' -> 'x Failed beta '",
        "row 2 cols 1..16: 'yncing [0/2]   ' -> 'ummary: 2 repos'",
        "styles: r0[0..21]: fg=green -> r0[0..14]: fg=green, r1[0..13]: fg=red",
    ]
    start = diff.index("- │Cloning into alpha...   │")
    assert diff[start : start + 9] == [
        "- │Cloning into alpha...   │",
        "+ │+ Synced alpha          │",
        "  │^^^^^^^^^^^^^ ^^^^^^^   │",
        "- │Receiving: 12%          │",
        "+ │x Failed beta           │",
        "  │^^^^ ^^^^^^^^^          │",
        "- │Syncing [0/2]           │",
        "+ │Summary: 2 repos        │",
        "  │ ^^^^^^^^^^^^^^^        │",
    ]
    colored = format_vt_diff_lines(
        serialize_vt_snapshot(new),
        serialize_vt_snapshot(old),
        color=True,
        snapshot_style_fn=lambda s: f"OLD<{s}>",
        received_style_fn=lambda s: f"NEW<{s}>",
    )
    assert "OLD<- │Cloning into alpha...   │>" in colored
    assert "NEW<+ │+ Synced alpha          │>" in colored

    # A row with no counterpart has no column guide.
    taller = _term(
        4, 24, "+ Synced alpha\r\nx Failed beta\r\nSummary: 2 repos\r\nDone."
    )
    tall = _diff(old, taller)
    added = tall.index("+ │Done.                   │")
    assert not tall[added + 1].lstrip(" ").startswith("│^")

    # Long style lists are shortened; an empty list reads as none.
    few = _term(5, 10, "\x1b[1mKEEP\x1b[0m\r\n\x1b[31mA\x1b[0m")
    many = _term(
        5,
        10,
        "\x1b[1mKEEP\x1b[0m\r\n\x1b[32mB\x1b[0m\r\n\x1b[33mC\x1b[0m\r\n"
        "\x1b[34mD\x1b[0m\r\n\x1b[35mE\x1b[0m",
    )
    assert (
        "styles: r1[0..1]: fg=red -> "
        "r1[0..1]: fg=green, r2[0..1]: fg=yellow, r3[0..1]: fg=blue (+1 more)"
    ) in _diff(few, many)
    plain, styled = _term(1, 10, "PLAIN"), _term(1, 10, "\x1b[32mPLAIN\x1b[0m")
    assert "styles: (none) -> r0[0..5]: fg=green" in _diff(plain, styled)

    # Rows are matched by position, even when the same text appears on another row.
    assert [
        line
        for line in _diff(_term(3, 5, "A\r\nB\r\nC"), _term(3, 5, "B\r\nC\r\nD"))
        if line.startswith("row ")
    ] == [
        "row 0 cols 0..1: 'A' -> 'B'",
        "row 1 cols 0..1: 'B' -> 'C'",
        "row 2 cols 0..1: 'C' -> 'D'",
    ]

    # Each frame is read with the width it was captured under.
    changed = _diff(_term(1, 5, "AΩB"), _term(1, 5, "AΩC", cjk=True))
    assert changed[:2] == [
        "cursor: 0,3 block visible -> 0,4 block visible",
        "row 0 cols 1..4: 'ΩB ' -> 'ΩC'",
    ]
    assert "  │ ^^^ │" in changed

    # Two frames measured the same way pair their own columns.
    cjk_old, cjk_new = _term(1, 5, "AΩB", cjk=True), _term(1, 5, "AΩC", cjk=True)
    assert _diff(cjk_old, cjk_new)[0] == "row 0 cols 3..4: 'B' -> 'C'"
    assert "  │   ^ │" in _diff(cjk_old, cjk_new)
    assert "cols 1..3" in _diff(_term(1, 5, "A  B", cjk=True), cjk_old)[0]

    # A line or paragraph separator inside a cell does not end the physical row.
    for separator in ("\u2028", "\u2029"):
        old_row, new_row = _term(1, 6, f"A{separator}X"), _term(1, 6, f"A{separator}Y")
        lines = _diff(old_row, new_row)
        assert lines[0] == "row 0 cols 2..3: 'X' -> 'Y'"
        assert f"- │A{separator}X   │" in lines
        windows = format_vt_diff_lines(
            serialize_vt_snapshot(new_row).replace("\n", "\r\n"),
            serialize_vt_snapshot(old_row).replace("\n", "\r\n"),
        )
        assert windows == lines

    # A wide glyph at the right edge can change only the wrap flag.
    assert _diff(_term(2, 3, "AB\r\n界"), _term(2, 3, "AB界")) == [
        "  libvt-frame 2 2x3",
        "  ┌───┐",
        "- │AB │",
        "+ │AB │↪",
        "  │界 │",
        "  └───┘",
        "- row 0 used=2 written=2",
        "+ cell 0,2 width=0 role=spacer",
        "+ row 0 used=3 written=3",
        "  cell 1,0 width=2 role=wide",
        "  cell 1,1 width=0 role=continuation",
    ]

    # A diff of two diffs compares their text, not their inner carets as rows.
    base = _term(2, 16, "[x] api   [ ] db\r\n1 selected")
    step1 = _term(2, 16, "[x] api   [x] db\r\n1 selected")
    step2 = _term(2, 16, "[ ] api   [x] db\r\n1 selected")
    first = serialize_vt_snapshot(vt_screen(step1, diff=base))
    second = serialize_vt_snapshot(vt_screen(step2, diff=base))
    nested = format_vt_diff_lines(second, first)
    assert not any(line.startswith("row ") for line in nested)
    caret = nested.index("+   │ ^         ^    │")
    assert nested[caret + 1] == "    │1 selected      │"
    prose_a = "dict({\n  'cfg': '''\n    styles:\n      theme: dark\n  ''',\n})"
    prose_b = prose_a.replace("dark", "light")
    assert not any(
        line.startswith("styles:") for line in format_vt_diff_lines(prose_b, prose_a)
    )


@pytest.mark.parametrize(
    ("cols", "text", "crop", "scrubbers", "expected"),
    [
        (
            40,
            "file:///host/old/tmp/run /tmp/run",
            (13, 35),
            [(r"^old", "longer"), (pathlib.PurePosixPath("/tmp/run"), "<P>")],
            "longer/tmp/run <P>    ",
        ),
        (
            22,
            "tag file:/tmp/run",
            (0, 8),
            [(r"^tag", ""), (pathlib.PurePosixPath("file"), "<P>")],
            " file   ",
        ),
        (
            24,
            "/parent/file:/tmp/run",
            (8, 21),
            [(re.compile("$"), ""), (pathlib.PurePosixPath("/tmp/run"), "<P>")],
            "file:<P>     ",
        ),
        (
            26,
            "/parent/file:/tmp/run ABC",
            (8, 25),
            [(r"ABC", "DEF"), (pathlib.PurePosixPath("/tmp/run"), "<P>")],
            "file:<P> DEF     ",
        ),
        (
            18,
            "form=/tmp/run",
            None,
            [(r"^form=", "file:"), (pathlib.PurePosixPath("/tmp/run"), "<P>")],
            "file:/tmp/run     ",
        ),
    ],
    ids=["hidden-prefix", "hidden-suffix", "crop", "unrelated-edit", "new-uri-text"],
)
def test_uri_context_survives_edits_and_width_changes(
    cols: int,
    text: str,
    crop: tuple[int, int] | None,
    scrubbers: list[tuple[str | re.Pattern[str] | pathlib.PurePath, str]],
    expected: str,
) -> None:
    """A path next to a link scheme stays literal after a crop, edit or width change."""
    frame = _term(1, cols, text).frame
    source = frame if crop is None else frame[0:1, crop[0] : crop[1]]
    shown = serialize_vt_snapshot(source, scrubbers=scrubbers).splitlines()[2]
    assert shown == f"│{expected}│"


def test_scrubbed_region_keeps_columns_at_clipped_wide_edges() -> None:
    """A clipped wide glyph keeps its column, its style and its stored width."""
    wide = _term(1, 3, "\x1b[32m界\x1b[31mX")
    plain = _term(1, 3, " \x1b[31mX")
    crop = (0, 1, 1, 3)
    assert serialize_vt_snapshot(vt_screen(wide, region=crop)) == (
        "libvt-frame 2 1x2\n"
        "┌──┐\n"
        "│ X│\n"
        "└──┘\n"
        "row 0 used=2 written=2\n"
        "unwritten 0,0:1\n"
        "style 0,0:1 fg=ansi:green bg=default\n"
        "style 0,1:2 fg=ansi:red bg=default\n"
        "cursor 0,1 block visible"
    )
    assert (
        "│X │\n└──┘\nrow 0 used=1 written=1\nstyle 0,0:1 fg=ansi:red bg=default"
    ) in serialize_vt_snapshot(vt_screen(plain, region=crop))
    assert serialize_vt_snapshot(wide.frame[:, :1]) == (
        "libvt-frame 2 1x1\n"
        "┌─┐\n"
        "│ │\n"
        "└─┘\n"
        "row 0 used=1 written=0\n"
        "style 0,0:1 fg=ansi:green bg=default\n"
        "cursor absent"
    )

    # The clipped cell stays a blank while a later match is replaced.
    clipped = _term(1, 5, "日\x1b[31mx")
    assert serialize_vt_snapshot(
        vt_screen(clipped, region=(0, 1, 1, 4), scrubbers=[(r"x", "Y")])
    ) == (
        "libvt-frame 2 1x3\n"
        "┌───┐\n"
        "│ Y │\n"
        "└───┘\n"
        "row 0 used=2 written=2\n"
        "unwritten 0,0:1\n"
        "style 0,1:2 fg=ansi:red bg=default\n"
        "cursor 0,2 block visible"
    )

    # Cells keep the widths they were written with, not those of a later mode.
    term = _term(1, 4, "Ω\x1b[31mX", cjk=True)
    expected = (
        "libvt-frame 2 1x4\n"
        "┌────┐\n"
        "│ΩX │\n"
        "└────┘\n"
        "cell 0,0 width=2 role=wide\n"
        "cell 0,1 width=0 role=continuation\n"
        "row 0 used=3 written=3\n"
        "style 0,2:3 fg=ansi:red bg=default\n"
        "cursor 0,3 block visible"
    )
    frame = term.frame
    assert serialize_vt_snapshot(vt_screen(term, region=(0, 1, 0, 4))) == expected
    term.feed_text("\x1b[2J\x1b[H\x1b[?2027l\x1b[31m🇺\x1b[32m🇬\x1b[0mX\x1b[?2027h")
    assert (
        "style 0,0:1 fg=ansi:red bg=default\nstyle 0,1:2 fg=ansi:green bg=default"
    ) in serialize_vt_snapshot(term.frame[:, :])
    assert serialize_vt_snapshot(frame[:, :]) == expected

    # Inserted text is measured with the frame's own profile, including
    # when the caller supplies a region cut from the frame.
    cjk = _term(1, 6, "\x1b[32mAxB", cjk=True)
    shown = serialize_vt_snapshot(cjk, scrubbers=[(r"x", "Ω")])
    assert shown == (
        "libvt-frame 2 1x6\n"
        "┌──────┐\n"
        "│AΩB  │\n"
        "└──────┘\n"
        "cell 0,1 width=2 role=wide\n"
        "cell 0,2 width=0 role=continuation\n"
        "row 0 used=4 written=4\n"
        "style 0,0:4 fg=ansi:green bg=default\n"
        "cursor 0,4 block visible"
    )
    stored = _term(1, 6, "\x1b[32mΩxB", cjk=True)
    assert serialize_vt_snapshot(stored.frame[:, :], scrubbers=[(r"x", "Y")]) == (
        "libvt-frame 2 1x6\n"
        "┌──────┐\n"
        "│ΩYB  │\n"
        "└──────┘\n"
        "cell 0,0 width=2 role=wide\n"
        "cell 0,1 width=0 role=continuation\n"
        "row 0 used=4 written=4\n"
        "style 0,0:4 fg=ansi:green bg=default\n"
        "cursor 0,4 block visible"
    )
    detached = serialize_vt_snapshot(cjk.frame[:, :], scrubbers=[(r"x", "Ω")])
    assert detached == shown


@pytest.mark.parametrize(
    ("prefix", "source", "rules", "glyph", "column", "map_"),
    [
        ("", "©!", [("!", "\ufe0f")], "©\ufe0f", 2, "[2,0,1,1,1,1,1,1]"),
        ("", "👩🏻", [("🏻", "🏼")], "👩🏼", 2, None),
        ("", "👩 ", [(" ", "\u200d💻")], "👩\u200d💻", 2, None),
        ("", "9\ufe0f⃣", [("9", "3")], "3\ufe0f⃣", 2, "[3,0,1,1,1,1,1,1]"),
        ("", "🇺!🇸", [("!", "")], "🇺🇸", 2, None),
        ("", "✈\ufe0f", [("\ufe0f", "")], "✈", 1, None),
        (
            "\x1b[?2027l",
            "✈\ufe0fa",
            [("a", "b")],
            "✈\ufe0fb",
            2,
            "[2,1,1,1,1,1,1,1]",
        ),
    ],
    ids=["variation", "skin-tone", "joiner", "keycap", "flag", "remeasure", "legacy"],
)
def test_scrubbed_text_is_measured_by_cluster_width(
    prefix: str,
    source: str,
    rules: list[tuple[str, str]],
    glyph: str,
    column: int,
    map_: str | None,
) -> None:
    """A changed code point that joins its neighbors is measured as one glyph."""
    typed = _term(1, 8, f"{prefix}\x1b[36m{glyph}\x1b[31mQ")
    expected = serialize_vt_snapshot(typed)
    lines = expected.splitlines()
    assert lines[0] == "libvt-frame 2 1x8"
    assert lines[2] == f"│{glyph}Q{' ' * (7 - column)}│"
    assert f"style 0,0:{column} fg=ansi:cyan bg=default" in lines
    assert f"style 0,{column}:{column + 1} fg=ansi:red bg=default" in lines
    assert lines[-1] == f"cursor 0,{column + 1} block visible"
    if prefix == "" and map_ is not None:
        assert "role=wide" in expected
    scrubbed = _term(1, 8, f"{prefix}\x1b[36m{source}\x1b[31mQ")
    actual = serialize_vt_snapshot(scrubbed, scrubbers=rules)
    assert actual == expected

    changes = format_vt_diff_lines(actual, expected.replace("Q", "R"))
    assert changes[0] == f"row 0 cols {column}..{column + 1}: 'R' -> 'Q'"
    assert "  │" + " " * column + "^" + " " * (7 - column) + "│" in changes


def test_vt_screen_tokens_region_and_diff_summary() -> None:
    """Style tokens, a region, a baseline summary and bad targets all print plainly."""
    term = _term(
        3,
        16,
        "\x1b[?7l\x1b[4:3;38;5;208;48;2;16;32;48m"
        "\x1b]8;;https://libvt.git-pull.com\x1b\\LINK\x1b]8;;\x1b\\\x1b[0m",
    )
    styled = serialize_vt_snapshot(term)
    for token in (
        "libvt-frame 2 3x16",
        "underline=3",
        "fg=index:208",
        "bg=#102030",
        'link=[null, "https://libvt.git-pull.com"]',
    ):
        assert token in styled
    assert "style " not in serialize_vt_snapshot(term, include_styles=False)
    assert "style " not in serialize_vt_snapshot(vt_screen(term, include_styles=False))

    cropped = serialize_vt_snapshot(vt_screen(term, region=(0, 2, 0, 6)))
    assert cropped.startswith("libvt-frame 2 2x6\n")
    assert "│LINK  │" in cropped

    previous = _term(2, 14, "Menu: [A]  B")
    following = _term(2, 14, "Menu:  A  [B]")
    summary = serialize_vt_snapshot(vt_screen(following, diff=previous))
    assert "row 0 cols 6..13" in summary
    assert serialize_vt_snapshot(vt_screen(previous, diff=previous)) == "(unchanged)"

    # A one-column screen cannot hold a wide replacement, so it shows a blank.
    narrow = _term(1, 1, "x")
    assert "│ │" in serialize_vt_snapshot(narrow, scrubbers=[(r"x", "日")])

    # A pattern that matches nothing leaves the cursor on its wide cell's column.
    moved = _term(2, 16, "日本abc\x1b[2D")
    unmatched = serialize_vt_snapshot(moved, scrubbers=[(r"zzz", "y")])
    assert unmatched.splitlines()[-1] == "cursor 0,5 block visible"

    with pytest.raises(TypeError, match="Expected Terminal"):
        serialize_vt_snapshot(object())  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="Expected Terminal"):
        serialize_vt_snapshot(vt_screen(object()))  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="for diff"):
        serialize_vt_snapshot(vt_screen(previous, diff=object()))  # ty: ignore[invalid-argument-type]


_URI_SCRUBBERS = [(pathlib.PurePosixPath("/tmp/run"), "<P>")]
_URI_TOP = "┌──────────┐"
_URI_BOTTOM = "└──────────┘"


@pytest.mark.parametrize("alternate", [False, True], ids=["primary", "alternate"])
@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_uri_context_uses_the_retained_frame(alternate: bool, split: bool) -> None:
    """A link split by a soft wrap or hidden by a crop still keeps its context."""

    def feed(term: Terminal, wire: bytes) -> None:
        for chunk in tuple(bytes([byte]) for byte in wire) if split else (wire,):
            term.feed(chunk)

    term = _term(2, 10)
    feed(term, (b"\x1b[?1049h" if alternate else b"") + b"\x1b[32mfile:///ab/tmp/run")
    frame = term.frame
    assert frame.lines == ("file:///ab", "/tmp/run")
    assert tuple(row.wrapped for row in frame) == (True, False)
    expected = [
        "libvt-frame 2 2x10",
        _URI_TOP,
        "│file:///ab│↪",
        "│/tmp/run  │",
        _URI_BOTTOM,
        "row 0 used=10 written=10",
        "style 0,0:10 fg=ansi:green bg=default",
        "row 1 used=8 written=8",
        "style 1,0:8 fg=ansi:green bg=default",
        "cursor 1,8 block visible",
    ]
    for source in (term, frame):
        shown = serialize_vt_snapshot(source, scrubbers=_URI_SCRUBBERS)
        assert shown.splitlines() == expected

    crop = (1, 2, 0, 10)
    for source in (term, frame, frame[0:2]):
        assert serialize_vt_snapshot(
            vt_screen(source, region=crop, scrubbers=_URI_SCRUBBERS)
        ).splitlines() == [
            "libvt-frame 2 1x10",
            _URI_TOP,
            "│/tmp/run  │",
            _URI_BOTTOM,
            "row 0 used=8 written=8",
            "style 0,0:8 fg=ansi:green bg=default",
            "cursor 0,8 block visible",
        ]
    # A frame cropped to the second row alone no longer sees the scheme.
    assert (
        serialize_vt_snapshot(frame[1:2], scrubbers=_URI_SCRUBBERS).splitlines()[2]
        == "│<P>       │"
    )
    term.feed(b"\x1b[2;1HX")
    assert frame.lines == ("file:///ab", "/tmp/run")
    assert (
        serialize_vt_snapshot(frame, scrubbers=_URI_SCRUBBERS).splitlines() == expected
    )

    # A horizontal crop still sees the scheme in the cells it hides.
    hidden = _term(1, 16)
    feed(hidden, b"\x1b[32mfile:///tmp/run")
    for target in (hidden.frame[0:1, 7:15], vt_screen(hidden, region=(0, 1, 7, 15))):
        assert serialize_vt_snapshot(target, scrubbers=_URI_SCRUBBERS).splitlines() == [
            "libvt-frame 2 1x8",
            "┌────────┐",
            "│/tmp/run│",
            "└────────┘",
            "row 0 used=8 written=8",
            "style 0,0:8 fg=ansi:green bg=default",
            "cursor absent",
        ]

    # A hard line break ends the link, so the next row is a separate match.
    broken = _term(2, 10)
    feed(broken, b"file:///ab\r\n/tmp/run")
    shown = serialize_vt_snapshot(
        vt_screen(broken, region=(1, 2, 0, 10), scrubbers=_URI_SCRUBBERS)
    )
    assert shown.splitlines()[2] == "│<P>       │"

    # The spacer a wide glyph leaves at the wrap contributes no character.
    spaced = _term(2, 10)
    feed(spaced, b"\x1b[32mfile:///x" + "界/tmp/run".encode() + b"\x1b[0m")
    assert spaced.frame[0].wrapped
    assert spaced.frame[0, 9].width == 0
    assert serialize_vt_snapshot(spaced, scrubbers=_URI_SCRUBBERS).splitlines()[
        2:4
    ] == [
        "│file:///x │↪",
        "│界/tmp/run│",
    ]

    # Rows of one column still join for link recognition.
    column = _term(9, 1, "file:///x")
    shown = serialize_vt_snapshot(
        vt_screen(column, region=(-1, 9, 0, 1)),
        scrubbers=[(pathlib.PurePosixPath("x"), "Y")],
    )
    assert shown.splitlines() == [
        "libvt-frame 2 1x1",
        "┌─┐",
        "│x│",
        "└─┘",
        "row 0 used=1 written=1",
        "cursor 0,0 block visible",
    ]


def test_unified_snapshot_mask_and_rect_region() -> None:
    """One snapshot format, mask= parity and Rect slicing apply uniformly."""
    from libvt.contrib.syrupy import VtSnapshotExtension

    term = _term(4, 6)
    term.feed_text("\x1b[6 q\x1b[32maaaa\r\nbb12bb\r\ncc34cc\r\n123456!")
    assert "↪" in serialize_vt_snapshot(term)
    for source in (term, term.frame):
        assert (
            VtSnapshotExtension().serialize(source)
            == serialize_vt_snapshot(source)
            == golden(source).serialize()
        )
    masked = VtSnapshotExtension.configure(mask=[r"\d+"])
    assert masked.configure(mask=[r"\d+"]) is masked
    assert masked.configure() is masked
    assert (
        masked().serialize(term)
        == serialize_vt_snapshot(term, mask=[r"\d+"])
        == serialize_vt_snapshot(vt_screen(term, mask=[r"\d+"]))
        == golden(term, mask=[r"\d+"]).serialize()
    )
    resolved = serialize_vt_snapshot(term, colors="resolved")
    assert resolved == golden(term, colors="resolved").serialize()
    assert "#00cd00" in resolved

    before = _term(2, 6, "bb12bb\r\nOK")
    after = _term(2, 6, "bb99bb\r\nOK")
    assert (
        serialize_vt_snapshot(vt_screen(after, diff=before, mask=[r"\d+"]))
        == "(unchanged)"
    )
    assert masked().serialize(vt_screen(after, diff=before)) == "(unchanged)"

    rect_crop = serialize_vt_snapshot(vt_screen(term, region=Rect(1, 2, 2, 3)))
    assert rect_crop == serialize_vt_snapshot(term.frame[1:3, 2:5])
    assert rect_crop != serialize_vt_snapshot(vt_screen(term, region=(1, 2, 2, 3)))
    clamped_crop = serialize_vt_snapshot(vt_screen(term, region=Rect(-1, 0, 2, 6)))
    assert clamped_crop == serialize_vt_snapshot(term.frame[0:1, 0:6])
    with pytest.raises(ValueError, match="nonnegative"):
        serialize_vt_snapshot(vt_screen(term, region=Rect(0, 0, -1, 4)))

    # A path mask on a cropped vt_screen shares the pre-crop wrapped URI context
    # with scrubbers=, preserving literal URIs split across rows.
    wrapped_uri = _term(2, 10, "file:///xx/tmp/run")
    row1 = Rect(1, 0, 1, 10)
    uri_rule = [pathlib.PurePosixPath("/tmp/run")]
    assert "│/tmp/run  │" in serialize_vt_snapshot(
        vt_screen(wrapped_uri, region=row1, scrubbers=[(uri_rule[0], "<P>")])
    )
    assert "│/tmp/run  │" in serialize_vt_snapshot(
        vt_screen(wrapped_uri, region=row1, mask=uri_rule)
    )
