"""Grapheme clusters keep their width, pen and anchor through wraps and resizes."""

from __future__ import annotations

import pytest

import libvt as vt
from libvt.contrib import tmux
from libvt.frame import CellPixels
from libvt.style import AnsiColor
from libvt.unicode import UnicodeBehavior, width

DEFAULT = vt.Config().profile.unicode


@pytest.mark.parametrize(
    ("text", "options", "expected"),
    [
        pytest.param("a️", DEFAULT, 1, id="ascii-ignores-vs16"),
        pytest.param("日︎", DEFAULT, 2, id="cjk-ignores-vs15"),
        pytest.param("❤️", DEFAULT, 2, id="heart-vs16-widens"),
        pytest.param("#️⃣", DEFAULT, 2, id="keycap-hash-vs16"),
        pytest.param("⌚︎", DEFAULT, 1, id="watch-vs15-narrows"),
        pytest.param("⌚︎️", DEFAULT, 1, id="watch-vs15-then-vs16"),
        pytest.param("⌚́︎", DEFAULT, 2, id="watch-mark-blocks-vs15"),
        pytest.param("⌚︎", tmux.PROFILE.unicode, 2, id="watch-vs15-tmux-wide"),
        pytest.param("क्ष", DEFAULT, 2, id="devanagari-conjunct"),
        pytest.param("কো", DEFAULT, 2, id="bengali-split-vowel"),
        pytest.param("؀1", DEFAULT, 1, id="arabic-prepend-digit"),
        pytest.param("각", DEFAULT, 2, id="hangul-jamo-lvt"),
    ],
)
def test_display_width_table(
    text: str, options: UnicodeBehavior, expected: int
) -> None:
    """Variation selectors, conjuncts, prepends and jamo set one cluster's columns."""
    assert width(text, options) == expected


@pytest.mark.parametrize(
    ("cols", "alternate", "split", "line"),
    [
        pytest.param(6, False, False, "é", id="same-size"),
        pytest.param(6, False, True, "é", id="same-size-split-accent"),
        pytest.param(6, True, False, "é", id="same-size-alternate"),
        pytest.param(6, True, True, "é", id="same-size-alternate-split"),
        pytest.param(8, False, False, "e", id="wider-ends-the-cluster"),
    ],
)
def test_same_size_resize_keeps_the_open_cluster(
    cols: int, alternate: bool, split: bool, line: str
) -> None:
    """Only a resize to a new width ends the cluster waiting for its next mark."""
    term = vt.Terminal(rows=2, cols=6, cell_pixels=CellPixels(8, 16))
    if alternate:
        term.feed(b"\x1b[?1049h")
    term.feed(b"\x1b[?2048h\x1b[31me")
    accent = "́".encode()
    if split:
        term.feed(accent[:1])
    before = term.frame
    term.take_replies()
    term.resize(rows=2, cols=cols)
    term.feed(accent[1:] if split else accent)
    frame = term.frame
    assert frame.lines == (line, "")
    assert frame[0, 0].style.fg == AnsiColor.RED
    assert frame.cursor is not None and frame.cursor.col == 1
    assert before.lines == ("e", "")
    assert term.take_replies() == f"\x1b[48;2;{cols};32;{cols * 8}t".encode()


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "bytewise"])
def test_vs16_keycap_at_the_right_margin_wraps_with_its_style(bytewise: bool) -> None:
    """A keycap that no longer fits wraps whole, keeping its pen, margins and insert."""
    payload = "\x1b[31mabc1\x1b[34m️⃣Z".encode()
    term = vt.Terminal(rows=3, cols=4)
    for start in range(len(payload)) if bytewise else (0,):
        term.feed(payload[start : start + 1] if bytewise else payload)
    frame = term.frame
    assert (frame[0].text, frame[0].wrapped) == ("abc", True)
    keycap = frame[1, 0]
    assert (keycap.text, keycap.width, keycap.style.fg) == (
        "1️⃣",
        2,
        AnsiColor.RED,
    )
    assert (frame[1, 2].text, frame[1, 2].style.fg) == ("Z", AnsiColor.BLUE)

    bounded = vt.Terminal(rows=4, cols=4)
    bounded.feed_text("\x1b[1;2rL0\r\nabc1️⃣Z")
    frame = bounded.frame
    assert (frame[0].text, frame[0].wrapped, frame[1, 0].text) == (
        "abc",
        True,
        "1️⃣",
    )

    insert = vt.Terminal(rows=3, cols=4)
    insert.feed_text("\x1b[2;1HXY\x1b[1;1H\x1b[4habc1️⃣")
    frame = insert.frame
    assert (frame[1, 0].text, frame[1, 2].text, frame[1, 3].text) == (
        "1️⃣",
        "X",
        "Y",
    )


def test_narrow_runs_wrap_and_no_autowrap_collapses_overflow() -> None:
    """Repeated narrow text wraps by columns, and ?7l keeps only the last column."""
    bmp = vt.Terminal(rows=3, cols=8)
    bmp.feed("\x1b[32mcafé\x1b[2b ─│┌┐".encode())
    frame = bmp.frame
    assert (frame[0].text, frame[0].wrapped, frame[1].text) == (
        "cafééé ─",
        True,
        "│┌┐",
    )

    term = vt.Terminal(rows=2, cols=4)
    term.feed("\x1b[?7lABC⚠️".encode())
    row = term.frame[0]
    assert sum(cell.width for cell in row) <= 4
    assert row[3].width == 1
    term.feed_text("\x1b[1;1H" + "ABCD" * 2_500 + "!")
    assert term.frame[0].text == "ABC!"


def test_wide_cluster_tail_inherits_pen_link_and_protection() -> None:
    """A base widened by VS16 shares its pen, link and protection with its tail."""
    term = vt.Terminal(rows=2, cols=8)
    term.feed(
        b"\x1b[31;44;4:3;53;58:2::0:255:0m"
        b'\x1b[1"q'
        b"\x1b]8;id=h1;https://example.com\x07"
        + "❤".encode()
        + b'\x1b[0m\x1b[0"q\x1b]8;;\x07'
        + "️".encode()
        + b"Z"
    )
    head, tail = term.frame[0, 0], term.frame[0, 1]
    assert (head.text, head.width, head.role, head.protected) == (
        "❤️",
        2,
        "wide",
        True,
    )
    assert (tail.role, tail.protected) == ("continuation", True)
    assert tail.style == head.style
    assert head.style.fg == AnsiColor.RED and head.style.overline
    assert head.hyperlink is not None and head.hyperlink.uri == "https://example.com"
    assert tail.hyperlink == head.hyperlink
    first, second = term.frame[0].runs
    assert (first.start, first.stop, first.text) == (0, 2, "❤️")
    assert (second.start, second.stop, second.text) == (2, 3, "Z")

    term.feed(b"\x1b[?2K")
    kept = term.frame
    assert (kept[0, 0].text, kept[0, 0].role) == ("❤️", "wide")
    assert kept[0, 1].role == "continuation" and kept[0, 2].text == " "

    term.reset()
    term.feed(b'\x1b[0"q' + "❤".encode() + b'\x1b[1"q' + "️".encode())
    term.feed(b"\x1b[?2K")
    assert term.frame.lines[0] == ""


def test_combining_flood_is_capped_and_cup_ends_the_cluster() -> None:
    """A run of combining marks stops at the cluster limit and cursor moves end it."""
    term = vt.Terminal(rows=2, cols=10)
    term.feed(("a" + "́" * 1_000).encode())
    assert len(term.frame[0, 0].text) == vt.Limits().max_grapheme_codepoints

    term.reset()
    term.feed(b"ab\x1b[1;1H" + "́".encode())
    assert (term.frame[0, 0].text, term.frame[0, 1].text) == ("a", "b")


@pytest.mark.parametrize(
    ("wire", "rows", "cols", "expected"),
    [
        pytest.param(
            "ABCD\r\x1b[4h❤️".encode(),
            2,
            6,
            ("❤️ABCD", ""),
            id="vs16-widens",
        ),
        pytest.param(
            "ABCD\r\x1b[4h1️⃣".encode(),
            2,
            8,
            ("1️⃣ABCD", ""),
            id="keycap-widens",
        ),
        pytest.param(
            "ABCD\r\x1b[4h🇺🇸".encode(),
            2,
            8,
            ("🇺🇸ABCD", ""),
            id="regional-indicators",
        ),
        pytest.param(
            "ABCD\r\x1b[4h⌛︎".encode(),
            2,
            8,
            ("⌛︎ABCD", ""),
            id="vs15-narrows",
        ),
        pytest.param(
            "12345\r\x1b[6G\x1b[4h❤️".encode(),
            2,
            6,
            ("12345", "❤️"),
            id="vs16-wraps-at-margin",
        ),
    ],
)
def test_insert_mode_adjusts_shifts_when_grapheme_width_changes(
    wire: bytes, rows: int, cols: int, expected: tuple[str, ...]
) -> None:
    """Extending or narrowing a cluster under IRM shifts existing suffix cells once."""
    splits: list[tuple[bytes, ...]] = [(wire,)]
    splits.extend((wire[:i], wire[i:]) for i in range(1, len(wire)))
    splits.append(tuple(bytes([b]) for b in wire))
    for chunks in splits:
        term = vt.Terminal(rows=rows, cols=cols)
        for chunk in chunks:
            term.feed(chunk)
        assert term.frame.lines == expected
