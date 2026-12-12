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
from libvt.testing import (
    CursorExpectation,
    assert_box,
    assert_screen,
    diff,
    format_screen_box,
    format_vt_diff_lines,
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
    assert_box(wrapped, "┌────┐\n│AΩB│W\n│!   │\n└────┘")


def test_link_targets_escape_bidi_and_control_text() -> None:
    """A link target with a right-to-left override or control text is shown escaped."""
    term = _term(1, 10, "\x1b]8;;https://x/\u202eevil\u0085z\x1b\\LINK\x1b]8;;\x1b\\")
    shown = serialize_vt_snapshot(term)
    assert "link=https://x/\\u202eevil\\u0085z" in shown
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
        "size=5x2 cursor=(1,4,vis=True) alt=False modes=[]\n"
        "┌─────┐\n"
        "│fg   │\n"
        "│Done │\n"
        "└─────┘\n"
        "styles:\n"
        "  r0[0..2]: fg=red"
    )

    # Rows that wrap inside the viewport stay separate for a text pattern, with
    # or without older rows cleared from the screen first.
    scrubbers = [(r"/private/var/folders/[^\s]+/sync\.log", "<TMP>")]
    for clear_display in (False, True):
        term = _term(3, 36, config=config)
        if clear_display:
            term.feed_text("older I\r\nolder II\r\nolder III\r\nolder IV\x1b[2J\x1b[H")
        term.feed_text(
            "Summary: \x1b[1;31m1 failed\x1b[0m\r\n"
            "Log: \x1b[36m/private/var/folders/zz/abcdef123456/sync.log\x1b[0m\r\n"
            "Done"
        )
        unscrubbed = serialize_vt_snapshot(term)
        assert "│Log: /private/var/folders/zz/abcdef1│W" in unscrubbed
        assert serialize_vt_snapshot(term, scrubbers=scrubbers) == unscrubbed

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
    assert f"cursor=({cursor[0]},{cursor[1]},vis=True)" in lines[0]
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
            "styles:\n  r2[0..5]: bg=blue",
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
    assert f"cursor=({cursor[0]},{cursor[1]},vis=True)" in lines[0]
    for line, row in zip(lines[2 : 2 + rows], shown, strict=True):
        assert line.startswith(f"│{row}│")
    assert output.endswith(tail)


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
    header = "size=6x1 cursor=(0,3,vis=True) alt=False modes=[]\n"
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
    assert serialize_vt_snapshot(term) == header + old_box
    assert serialize_vt_snapshot(vt_screen(term)) == header + old_box
    assert serialize_vt_snapshot(held) == header + new_box
    summary = serialize_vt_snapshot(vt_screen(held, diff=term)).splitlines()[0]
    assert summary == "row 0 cols 0..3: 'OLD' -> 'NEW'"

    for chunk in closing:
        term.feed(chunk)
    assert_screen(term, "NEW", cursor=(0, 3))
    assert_box(term.frame, new_box, cursor=(0, 3))
    assert serialize_vt_snapshot(vt_screen(term)) == header + new_box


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
        (_path(_WINDOWS), r"C:\Temp\run[0]\log", r"<TMP>\log"),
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
            r"<TMP>\ok",
        ),
        (_path(_WINDOWS), "C:/temp/run[0]/log", "C:/temp/run[0]/log"),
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
    assert serialize_vt_snapshot(term, scrubbers=scrubbers).splitlines() == [
        f"size={cols}x1 cursor=(0,{len(row) + wide},vis=True) alt=False modes=[]",
        "┌" + "─" * cols + "┐",
        f"│{row}" + " " * (cols - len(row) - wide) + "│",
        "└" + "─" * cols + "┘",
    ]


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
        (
            "header: size=24x3 cursor=(2,13,vis=True) alt=False modes=[] -> "
            "size=24x3 cursor=(2,16,vis=True) alt=False modes=[]"
        ),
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
        (
            "header: size=5x1 cursor=(0,3,vis=True) alt=False modes=[] -> "
            "size=5x1 cursor=(0,4,vis=True) alt=False modes=[]"
        ),
        "row 0 cols 2..4: 'B ' -> 'C'",
    ]
    assert "  │  ^^ │" in changed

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
        "  size=3x2 cursor=(1,2,vis=True) alt=False modes=[]",
        "  ┌───┐",
        "- │AB │",
        "+ │AB │W",
        "  │界 │",
        "  └───┘",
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
        "size=2x1 region=True\n"
        "┌──┐\n"
        "│ X│\n"
        "└──┘\n"
        "styles:\n"
        "  r0[0..1]: fg=green\n"
        "  r0[1..2]: fg=red"
    )
    assert "│X │\n└──┘\nstyles:\n  r0[0..1]: fg=red" in serialize_vt_snapshot(
        vt_screen(plain, region=crop)
    )
    assert serialize_vt_snapshot(wide.frame[:, :1]) == (
        "size=1x1 region=True\n┌─┐\n│ │\n└─┘\nstyles:\n  r0[0..1]: fg=green"
    )

    # The clipped cell stays a blank while a later match is replaced.
    clipped = _term(1, 5, "日\x1b[31mx")
    assert serialize_vt_snapshot(
        vt_screen(clipped, region=(0, 1, 1, 4), scrubbers=[(r"x", "Y")])
    ) == ("size=3x1 region=True\n┌───┐\n│ Y │\n└───┘\nstyles:\n  r0[1..2]: fg=red")

    # Cells keep the widths they were written with, not those of a later mode.
    term = _term(1, 4, "Ω\x1b[31mX", cjk=True)
    expected = (
        "size=4x1 region=True\n┌────┐\n│ΩX │\n└────┘\nstyles:\n  r0[2..3]: fg=red"
    )
    frame = term.frame
    assert serialize_vt_snapshot(vt_screen(term, region=(0, 1, 0, 4))) == expected
    term.feed_text("\x1b[2J\x1b[H\x1b[?2027l\x1b[31m🇺\x1b[32m🇬\x1b[0mX\x1b[?2027h")
    assert "r0[0..1]: fg=red\n  r0[1..2]: fg=green" in serialize_vt_snapshot(
        term.frame[:, :]
    )
    assert serialize_vt_snapshot(frame[:, :]) == expected

    # Inserted text is measured with the frame's own profile, including
    # when the caller supplies a region cut from the frame.
    cjk = _term(1, 6, "\x1b[32mAxB", cjk=True)
    shown = serialize_vt_snapshot(cjk, scrubbers=[(r"x", "Ω")])
    assert shown.endswith("┌──────┐\n│AΩB  │\n└──────┘\nstyles:\n  r0[0..4]: fg=green")
    stored = _term(1, 6, "\x1b[32mΩxB", cjk=True)
    assert serialize_vt_snapshot(stored.frame[:, :], scrubbers=[(r"x", "Y")]) == (
        "size=6x1 region=True\n┌──────┐\n│ΩYB  │\n└──────┘\n"
        "styles:\n  r0[0..4]: fg=green"
    )
    detached = serialize_vt_snapshot(cjk.frame[:, :], scrubbers=[(r"x", "Ω")])
    assert detached == (
        "size=6x1 region=True\n┌──────┐\n│AΩB  │\n└──────┘\n"
        "styles:\n  r0[0..4]: fg=green"
    )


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
    expected = (
        f"size=8x1 cursor=(0,{column + 1},vis=True) alt=False modes=[]\n"
        "┌────────┐\n"
        f"│{glyph}Q{' ' * (7 - column)}│\n"
        "└────────┘\n"
        "styles:\n"
        f"  r0[0..{column}]: fg=cyan\n"
        f"  r0[{column}..{column + 1}]: fg=red"
    )
    if map_ is not None:
        expected += f'\ncolumns: {{"0":{map_}}}'
    typed = _term(1, 8, f"{prefix}\x1b[36m{glyph}\x1b[31mQ")
    assert serialize_vt_snapshot(typed) == expected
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
        "!DECAWM",
        "underline=curly",
        "fg=idx(208)",
        "bg=#102030",
        "link=https://libvt.git-pull.com",
    ):
        assert token in styled
    assert "styles:" not in serialize_vt_snapshot(term, include_styles=False)
    assert "styles:" not in serialize_vt_snapshot(vt_screen(term, include_styles=False))

    cropped = serialize_vt_snapshot(vt_screen(term, region=(0, 2, 0, 6)))
    assert "region=True" in cropped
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
    assert "cursor=(0,5,vis=True)" in unmatched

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
        f"size=10x2 cursor=(1,8,vis=True) alt={alternate} modes=[]",
        _URI_TOP,
        "│file:///ab│W",
        "│/tmp/run  │",
        _URI_BOTTOM,
        "styles:",
        "  r0[0..10]: fg=green",
        "  r1[0..8]: fg=green",
    ]
    for source in (term, frame):
        shown = serialize_vt_snapshot(source, scrubbers=_URI_SCRUBBERS)
        assert shown.splitlines() == expected

    crop = (1, 2, 0, 10)
    for source in (term, frame, frame[0:2]):
        assert serialize_vt_snapshot(
            vt_screen(source, region=crop, scrubbers=_URI_SCRUBBERS)
        ).splitlines() == [
            "size=10x1 region=True",
            _URI_TOP,
            "│/tmp/run  │",
            _URI_BOTTOM,
            "styles:",
            "  r0[0..8]: fg=green",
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
            "size=8x1 region=True",
            "┌────────┐",
            "│/tmp/run│",
            "└────────┘",
            "styles:",
            "  r0[0..8]: fg=green",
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
        "│file:///x │W",
        "│界/tmp/run│",
    ]

    # Rows of one column still join for link recognition.
    column = _term(9, 1, "file:///x")
    shown = serialize_vt_snapshot(
        vt_screen(column, region=(-1, 9, 0, 1)),
        scrubbers=[(pathlib.PurePosixPath("x"), "Y")],
    )
    assert shown.splitlines() == ["size=1x1 region=True", "┌─┐", "│x│", "└─┘"]
