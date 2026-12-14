"""One scrubbing mechanism for wrapped paths, Windows spellings and macOS aliases."""

from __future__ import annotations

import pathlib
import re
import typing as t

import pytest

import libvt
from libvt.contrib.syrupy import VtSnapshotExtension
from libvt.testing import (
    assert_box,
    format_screen_box,
    golden,
    path_mask,
    serialize_vt_snapshot,
    vt_screen,
)

if t.TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from libvt.testing import ScrubberSpec

WINDOWS = pathlib.PureWindowsPath(
    r"C:\Users\runneradmin\AppData\Local\Temp\pytest-of-runneradmin\pytest-0\test_report0"
)
POSIX = pathlib.PurePosixPath("/tmp/pytest-of-runner/pytest-0/test_report0")
RULES: dict[str, Sequence[ScrubberSpec]] = {
    "windows": [(WINDOWS, "<TMP>")],
    "posix": [(POSIX, "<TMP>")],
}


def screen(text: str, *, rows: int = 24, cols: int = 80) -> libvt.Terminal:
    """Draw what a program printed on a fresh terminal."""
    term = libvt.Terminal(rows=rows, cols=cols)
    term.feed_text(text)
    return term


def report(path: pathlib.PurePath, separator: str, lead: str = "") -> libvt.Terminal:
    """Draw a command that prints a saved file, a line after it and a prompt."""
    return screen(f"{lead}saved {path}{separator}out.txt done\r\nnext line\r\n$ ")


def drawn() -> libvt.Terminal:
    """Draw what a program prints when it writes the scrubbed text itself."""
    return screen("saved <TMP>/out.txt done\r\nnext line\r\n$ ")


@pytest.mark.parametrize(
    ("original", "replacement", "cols"),
    [
        ("/private/tmp/file", "D", 17),
        ("/private/tmp/file", "界", 17),
        ("/private/tmp/abc", "D", 8),
        ("/tmp/abc", "ROOT", 8),
        ("/tmp/abc", "FOLDER", 10),
        ("/tmp/界", "HOME!", 8),
    ],
)
def test_scrubbed_cursor_tracks_the_insertion_point_at_the_margin(
    original: str, replacement: str, cols: int
) -> None:
    """A path ending on a margin leaves the cursor where direct output would."""
    from libvt import _presentation, testing

    rules = [(pathlib.PurePosixPath("/tmp"), replacement)]
    actual = screen(original, rows=3, cols=cols)
    expected = screen(
        replacement + original[original.index("/tmp") + 4 :], rows=3, cols=cols
    )
    assert golden(actual, scrubbers=rules).serialize() == golden(expected).serialize()
    prepared = testing._prepared(actual, None, _presentation.compile_rules(rules))
    assert prepared.cursor == expected.frame.cursor


def test_windows_path_wrapped_at_the_default_width_gives_the_posix_golden() -> None:
    """Rows below the path and the cursor move up with the line the scrub shortens."""
    windows = report(WINDOWS, "\\")
    assert windows.frame.rows == 24 and windows.frame.cols == 80
    assert windows.frame[0].wrapped
    expected = golden(drawn()).serialize()
    assert golden(windows, scrubbers=RULES["windows"]).serialize() == expected
    assert golden(report(POSIX, "/"), scrubbers=RULES["posix"]).serialize() == expected
    cursor = windows.frame.cursor
    assert cursor and cursor.position == (3, 2)
    assert "cursor 2,2 block visible" in expected


@pytest.mark.parametrize("lead", ["", "x", "x" * 7, "x" * 8, "x" * 33])
def test_the_golden_does_not_depend_on_where_the_path_wraps(lead: str) -> None:
    """The wrap can fall inside any word, separator or placeholder of the path."""
    plain = screen(f"{lead}saved <TMP>/out.txt done\r\nnext line\r\n$ ")
    rules = RULES["windows"]
    scrubbed = golden(report(WINDOWS, "\\", lead), scrubbers=rules)
    assert scrubbed == golden(plain)
    assert golden(report(POSIX, "/", lead), scrubbers=RULES["posix"]) == golden(plain)


def _entry_points() -> dict[
    str, Callable[[libvt.Terminal, Sequence[ScrubberSpec]], str]
]:
    return {
        "golden": lambda term, rules: golden(term, scrubbers=rules).serialize(),
        "serialize_vt_snapshot": lambda term, rules: serialize_vt_snapshot(
            term, scrubbers=rules
        ),
        "format_screen_box": lambda term, rules: format_screen_box(
            term, scrubbers=rules
        ),
        "vt_screen": lambda term, rules: serialize_vt_snapshot(
            vt_screen(term, scrubbers=rules)
        ),
        "syrupy": lambda term, rules: VtSnapshotExtension.configure(
            scrubbers=rules
        )().serialize(term.frame),
    }


@pytest.mark.parametrize("entry", list(_entry_points()))
def test_every_entry_point_scrubs_a_wrapped_path_the_same_way(entry: str) -> None:
    """Each way to present a frame uses the one scrubber."""
    render = _entry_points()[entry]
    assert render(report(WINDOWS, "\\"), RULES["windows"]) == render(
        report(POSIX, "/"), RULES["posix"]
    )
    assert render(report(WINDOWS, "\\"), RULES["windows"]) == render(drawn(), [])


def test_assert_box_accepts_the_box_of_either_operating_system() -> None:
    """A box written once matches a Windows path that wrapped onto a second row."""
    box = format_screen_box(report(POSIX, "/"), scrubbers=RULES["posix"])
    assert_box(report(WINDOWS, "\\"), box, scrubbers=RULES["windows"], cursor=(2, 2))
    assert_box(report(POSIX, "/"), box, scrubbers=RULES["posix"], cursor=(2, 2))


@pytest.mark.parametrize("height", [1, 2], ids=["first-row", "full"])
def test_scrubbing_keeps_the_second_column_of_a_wide_glyph(height: int) -> None:
    """The wrap marker can also be the second column of the preceding glyph."""
    suffix = "界\x1b[3G\x1b[44m日"
    before = screen("A" + suffix, rows=2, cols=3).frame[:height]
    after = screen("B" + suffix, rows=2, cols=3).frame[:height]
    assert before[0, 2].role == "spacer"
    assert after.lines == ("B界", "日")[:height]
    rules = [("A", "B")]
    assert format_screen_box(before, scrubbers=rules) == format_screen_box(after)
    assert golden(before, scrubbers=rules) == golden(after)
    assert serialize_vt_snapshot(before, scrubbers=rules) == serialize_vt_snapshot(
        after
    )
    assert before.lines == ("A界", "日")[:height]


@pytest.mark.parametrize(("remove", "expected"), [("A", "界\x1b[44m日"), ("日", "A界")])
def test_a_wrap_spacer_loses_its_background_away_from_the_wrap(
    remove: str, expected: str
) -> None:
    """Moving the glyph or removing the next row restores its second column."""
    before = screen("A界\x1b[3G\x1b[44m日", rows=2, cols=3)
    after = screen(expected, rows=2, cols=3)
    assert before.frame[0, 2].role == "spacer"
    rules = [(remove, "")]
    assert golden(before, scrubbers=rules) == golden(after)
    assert serialize_vt_snapshot(before, scrubbers=rules) == serialize_vt_snapshot(
        after
    )


def test_a_regular_expression_matches_across_a_soft_wrap() -> None:
    """A pattern sees the line the program printed, not its rows."""
    term = screen("job pid=12345 ok", cols=10)
    assert term.frame[0].wrapped
    assert golden(term, scrubbers=[(r"pid=\d+", "pid=<N>")]) == golden(
        screen("job pid=<N> ok", cols=10)
    )


def test_styles_stay_with_their_text_after_a_wrapped_line_collapses() -> None:
    """The placeholder takes the style of the text it replaced."""
    term = screen(
        f"\x1b[1;32m{WINDOWS}\x1b[m\\out.txt\r\n$ ",
    )
    assert term.frame[0].wrapped
    reference = screen("\x1b[1;32m<TMP>\x1b[m/out.txt\r\n$ ")
    assert golden(term, scrubbers=RULES["windows"]) == golden(reference)


class TestWindowsPaths:
    """Windows spellings of one directory scrub alike."""

    @pytest.mark.parametrize(
        "printed",
        [
            r"C:\Users\runneradmin\Work",
            r"c:\users\RUNNERADMIN\work",
            "C:/Users/runneradmin/Work",
            r"C:\Users\\runneradmin\\Work",
        ],
    )
    def test_case_drive_and_separators_are_not_significant(self, printed: str) -> None:
        """NTFS ignores case, and programs print either separator."""
        rule = [(pathlib.PureWindowsPath(r"C:\Users\runneradmin\Work"), "<W>")]
        assert golden(screen(f"in {printed} now"), scrubbers=rule) == golden(
            screen("in <W> now")
        )

    def test_separators_after_the_prefix_follow_the_placeholder(self) -> None:
        """A Windows tail reads like a POSIX one: backslashes become slashes."""
        rule = [(pathlib.PureWindowsPath(r"C:\work"), "<W>")]
        shown = screen(r"a C:\work\sub\deep\file.txt:12: b C:\work\\x\\y z")
        assert golden(shown, scrubbers=rule) == golden(
            screen("a <W>/sub/deep/file.txt:12: b <W>/x/y z")
        )

    def test_the_tail_stops_at_a_space(self) -> None:
        """Text after the path's word is not a path."""
        rule = [(pathlib.PureWindowsPath(r"C:\work"), "<W>")]
        shown = screen(r"C:\work\a.txt and C:\other\b")
        assert golden(shown, scrubbers=rule) == golden(
            screen(r"<W>/a.txt and C:\other\b")
        )

    def test_a_path_inside_a_file_uri_is_not_scrubbed(self) -> None:
        """A caller scrubs a URI with a rule written for its spelling."""
        rule = [(pathlib.PureWindowsPath(r"C:\work"), "<W>")]
        shown = screen(r"url=file:///C:/work/a log=C:\work\a")
        assert golden(shown, scrubbers=rule) == golden(
            screen(r"url=file:///C:/work/a log=<W>/a")
        )


class TestMacOsTemporaryAlias:
    """macOS lists /var, /tmp and /etc under /private; a program prints either."""

    VARIABLE = pathlib.PurePosixPath("/var/folders/ab/cd1234/T/pytest-0/test_x0")

    @pytest.mark.parametrize(
        "printed",
        [
            "/private/var/folders/ab/cd1234/T/pytest-0/test_x0",
            "/var/folders/ab/cd1234/T/pytest-0/test_x0",
        ],
    )
    def test_a_var_rule_matches_both_spellings(self, printed: str) -> None:
        """The test holds /var/...; the child's working directory is /private/var/..."""
        shown = screen(f"wrote {printed}/out.txt")
        assert golden(shown, scrubbers=[(self.VARIABLE, "<TMP>")]) == golden(
            screen("wrote <TMP>/out.txt")
        )

    def test_a_private_rule_matches_the_short_spelling(self) -> None:
        """A resolved path matches output that omits /private."""
        rule = [(pathlib.PurePosixPath("/private/tmp/job"), "<J>")]
        for printed in ("/tmp/job/x", "/private/tmp/job/x"):
            assert golden(screen(printed), scrubbers=rule) == golden(screen("<J>/x"))


class TestMasks:
    """A mask keeps the layout and uses the same matcher as a scrubber."""

    def test_a_path_mask_covers_a_path_wrapped_over_rows(self) -> None:
        """The cells of both rows are masked and the wrap marker stays."""
        term = report(WINDOWS, "\\")
        masked = golden(term, mask=[WINDOWS]).serialize().splitlines()
        first = 80 - len("saved ")
        assert masked[2] == "│saved " + "·" * first + "│↪"
        assert masked[3].startswith(
            "│" + "·" * (len(str(WINDOWS)) - first) + "\\out.txt done"
        )

    def test_a_mask_takes_a_path_in_either_spelling(self) -> None:
        """Paths and expressions share one list of rules."""
        term = screen("/tmp/a/x\r\nC:\\work\\a\\x")
        both = golden(
            term,
            mask=[
                pathlib.PurePosixPath("/tmp/a"),
                pathlib.PureWindowsPath("C:/work/a"),
                re.compile("x"),
            ],
        ).serialize()
        assert "│" + "·" * 6 + "/" + "·" in both
        assert "│" + "·" * 9 + "\\" + "·" in both

    def test_a_mask_spans_a_wrapped_wide_glyph(self) -> None:
        """A spacer between masked cells is masked with them."""
        term = screen("aaaa/tmp/界/x ok", cols=10)
        masked = golden(term, mask=[pathlib.PurePosixPath("/tmp/界/x")]).serialize()
        assert "│aaaa" + "·" * 6 + "│↪" in masked
        assert "│" + "·" * 4 + " ok" in masked

    def test_path_mask_still_works_and_warns(self) -> None:
        """The old helper keeps its result and points to the replacement."""
        with pytest.warns(DeprecationWarning, match="golden\\(mask="):
            pattern = path_mask(pathlib.PurePosixPath("/tmp/a"))
        term = screen("see /tmp/a/x")
        assert golden(term, mask=[pattern]) == golden(
            term, mask=[pathlib.PurePosixPath("/tmp/a")]
        )
