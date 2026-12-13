"""Unicode 17 grapheme boundaries and display-column semantics."""

from __future__ import annotations

import hashlib
import pathlib

import libvt
from libvt.unicode import graphemes


def test_unicode17_grapheme_break_vectors() -> None:
    """Segment the versioned Unicode consortium example sequences."""
    path = pathlib.Path(__file__).parent / "fixtures" / "GraphemeBreakTest-17.0.0.txt"
    data = path.read_bytes()
    assert (
        hashlib.sha256(data).hexdigest()
        == "e2d134d2c52919bace503ebb6a551c1855fe1a1faec18478c78fff254a1793ec"
    )
    count = 0
    for line in data.decode().splitlines():
        items = line.partition("#")[0].strip()
        if not items:
            continue
        expected = [
            "".join(
                chr(int(hexpoint, 16))
                for hexpoint in cluster.split("\N{MULTIPLICATION SIGN}")
            )
            for cluster in items.strip("÷ ").split("÷")
        ]
        assert graphemes("".join(expected)) == expected, line
        count += 1
    assert count == 766


def test_emoji_cluster_and_cropped_wide_continuations() -> None:
    """A retained region preserves full clusters and blanks clipped edges."""
    term = libvt.Terminal(rows=1, cols=10)
    for ch in "界é👩‍💻":
        term.feed_text(ch)
    before = term.frame
    assert before[0, 2].text == "é" and before[0, 3].text == "👩‍💻"
    assert before[0, 1:3].display_text == " é"
    assert before[0, 3:4].display_text == " "
    assert before.find("e") == ()
    term.feed(b"\r\x1b[K")
    assert before.text == "界é👩‍💻"


def test_rep_consumes_a_pending_grapheme_prefix_once_across_reads() -> None:
    """Repeating the last glyph joins a prefix to the first repetition."""
    for wire, cols, expected in (
        ("A\u0600\x1b[bX", 8, "A\u0600AX"),
        ("ABC\x1b[?1049hABCD\u0600\x1b[2b", 2, "\u0600DD"),
    ):
        data = wire.encode()
        for size in range(1, len(data) + 1):
            term = libvt.Terminal(rows=1, cols=cols)
            for i in range(0, len(data), size):
                term.feed(data[i : i + size])
            assert term.frame.lines == (expected,), (wire, size)


def test_widening_retains_the_glyph_background_across_a_scroll() -> None:
    """A later color change cannot recolor the wrap spacer or exposed row."""
    for background, expected in (("", None), ("\x1b[41m", 1)):
        wire = f"AB{background}♥\x1b[44m\ufe0f".encode()
        for split in range(len(wire)):
            term = libvt.Terminal(rows=1, cols=3)
            term.feed(wire[:split])
            term.feed(wire[split:])
            frame = term.frame
            assert frame.lines == ("♥️",)
            assert frame.history[-1][-1].style.bg == expected
            assert all(cell.style.bg == expected for cell in frame[0])


def test_variation_width_and_prepend_across_submissions() -> None:
    """A new clustering mode keeps previous widths and isolates ignored scalars."""
    term = libvt.Terminal(rows=3, cols=5)
    term.feed_text("\x1b[?2027l✈️🇺\x1b[?2027h🇺🇬")
    assert [(term.frame[0, i].text, term.frame[0, i].width) for i in (0, 1, 2)] == [
        ("✈️", 1),
        ("🇺", 1),
        ("🇺🇬", 2),
    ]
    term.reset()
    term.feed_text("1\u200b️A\u0600")
    restored = libvt.Terminal.resume(term.checkpoint())
    restored.feed(b"7")
    assert restored.frame.lines == ("1A\u06007", "", "")
    restored = libvt.Terminal(rows=2, cols=1)
    restored.feed_text("界")
    assert restored.frame[0, 0].text == "\ufffd"
    restored = libvt.Terminal(rows=2, cols=3)
    restored.feed_text("\x1b[?7lab界")
    assert restored.frame.lines == ("ab\ufffd", "")


def test_incremental_cell_width_matches_queried_display_columns() -> None:
    """Combining marks and later spacing members affect the cursor differently."""
    from libvt.contrib import tmux

    cases = (
        ("🇦\u0308", 1),
        ("🇦🇧", 2),
        ("\u0600🇦", 1),
        ("कः", 2),
        ("क्त", 2),
        ("ស្ត្រី", 2),
        ("a🏿", 2),
        ("♥️", 2),
        ("⌚︎️", 1),
        ("⌚\u0308︎", 2),
    )
    for glyph, width in cases:
        term = libvt.Terminal(rows=1, cols=8)
        for value in glyph.encode():
            term.feed(bytes((value,)))
        picture = term.frame
        assert (picture[0, 0].text, picture[0, 0].width) == (glyph, width)
        assert picture.cursor and picture.cursor.position == (0, width)
        term.feed(b"\x1b[6n")
        assert term.take_replies() == f"\x1b[1;{width + 1}R".encode()
        if width == 2:
            assert picture[0, 1].role == "continuation"
    term = libvt.Terminal(config=libvt.Config(profile=tmux.PROFILE))
    term.feed_text("⌚︎")
    assert term.frame[0, 0].width == 2


def test_mode_switch_and_pinned_width_profile() -> None:
    """Only newly emitted cells pick up a changed grapheme mode."""
    import dataclasses

    import pytest

    from libvt.config import UnicodeBehavior

    with pytest.raises(ValueError, match="Unicode"):
        UnicodeBehavior(table_version="15.1")
    term = libvt.Terminal()
    term.feed_text("♥️\x1b[?2027la🏿\u06001\x1b[?2027h±")
    assert [(term.frame[0, x].text, term.frame[0, x].width) for x in (0, 2, 3, 4)] == [
        ("♥️", 2),
        ("a🏿", 1),
        ("1", 1),
        ("±", 1),
    ]
    config = libvt.Config()
    wide = libvt.Terminal(
        config=dataclasses.replace(
            config,
            profile=dataclasses.replace(
                config.profile, unicode=UnicodeBehavior(ambiguous_width=2)
            ),
        )
    )
    wide.feed_text("±\u0308\ufffd")
    assert wide.frame[0, 0].width == 2
    assert wide.frame[0, 2].text == "�" and wide.frame[0, 2].width == 1


def test_profile_can_widen_spacing_text_with_vs16(tmp_path: pathlib.Path) -> None:
    """Retain a forced variation width across checkpoint and subsequent input."""
    from libvt.config import UnicodeBehavior
    from libvt.recording import Checkpoint
    from libvt.unicode import width

    normal = libvt.Terminal(rows=1, cols=8)
    normal.feed_text("A\ufe0fXΩ")
    assert normal.frame[0, 0].width == 1 and normal.frame[0, 1].text == "X"
    options = UnicodeBehavior(vs16_always_wide=True)
    assert width("A\u0301\ufe0f", options) == 2
    assert width("\u0301\ufe0f", options) == 0
    term = libvt.Terminal(
        rows=1, cols=8, config=libvt.Config(profile=libvt.Profile(unicode=options))
    )
    term.feed_text("A\ufe0fXΩ")
    view = term.frame
    assert view[0, 0].width == 2 and view[0, 2].text == "X"
    path = tmp_path / "vs16.vtcp"
    term.checkpoint().save(path)
    restored = libvt.Terminal.resume(Checkpoint.load(path))
    restored.feed_text("B\ufe0fY")
    assert restored.frame[0, 4].width == 2 and restored.frame[0, 6].text == "Y"
    assert view[0, 6].text == " "
