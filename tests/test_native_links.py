"""The native engine applies OSC 8 hyperlinks itself, exactly as the pure path does.

These checks run when libvt-native is installed or LIBVT_NATIVE_ENGINE names a built
``_vtengine`` shared object.
Every case feeds one stream to a pure terminal and an engine terminal, compares the
published cells (hyperlinks by value and by object sharing), history, charge and
serial, and then asserts that the engine applied the linked bytes itself: no OSC hand
back, no detach.
"""

from __future__ import annotations

import gc
import itertools
from typing import TYPE_CHECKING, Any

import pytest

import libvt as vt
import libvt.terminal as terminal_module
from libvt.contrib import _native_engine
from libvt.observation import frame_bytes
from tests.implementation_contract import (
    NO_ENGINE,
    engine_library,
)

if TYPE_CHECKING:
    from libvt.contrib._native_engine import NativeBinding

LIBRARY = engine_library()
pytestmark = pytest.mark.skipif(LIBRARY is None, reason=NO_ENGINE)
STRATEGIES = pytest.mark.parametrize("strategy", ["cow", "copy"])
A, B = b"\x1b]8;;http://a.test/x\x07", b"\x1b]8;;http://b.test/y\x1b\\"
OFF = b"\x1b]8;;\x07"


def pair(
    strategy: str,
    rows: int = 6,
    cols: int = 40,
    scrollback: int = 0,
    limits: vt.Limits | None = None,
    *,
    aligned: bool = False,
) -> tuple[vt.Terminal, vt.Terminal, NativeBinding]:
    """Build a pure terminal and an engine terminal with one configuration."""
    assert LIBRARY is not None
    config = vt.Config(scrollback=scrollback, limits=limits or vt.Limits())
    if aligned:
        terminal_module._IDS = itertools.count(900)  # checkpoints embed the order
    pure = vt.Terminal(rows=rows, cols=cols, config=config)
    if aligned:
        terminal_module._IDS = itertools.count(900)
    native = vt.Terminal(rows=rows, cols=cols, config=config)
    pure._native = None
    binding = _native_engine.select(native, LIBRARY, strategy=strategy)
    assert binding is not None
    return pure, native, binding


def shape(frame: vt.Frame) -> list[object]:
    """Every cell with its link by value, plus which cells share one link object."""
    seen: dict[int, int] = {}
    rows: list[object] = []
    for source in (frame.history, frame.grid):
        for row in source:
            cells = []
            for c in row:
                link = c.hyperlink
                shared = None if link is None else seen.setdefault(id(link), len(seen))
                cells.append(
                    (
                        (c.text, c.width, c.role, c.written, c.protected, c._origin),
                        c.style,
                        link,
                        shared,
                    )
                )
            rows.append((row.wrapped, row.identity, cells))
    return rows


def same(pure: vt.Terminal, native: vt.Terminal) -> None:
    """Assert both terminals publish the same frame, history, charge and replies."""
    a, b = pure.frame, native.frame
    assert (a.cursor, a.revision.serial, a.scrolled_total, frame_bytes(a)) == (
        b.cursor,
        b.revision.serial,
        b.scrolled_total,
        frame_bytes(b),
    )
    assert shape(a) == shape(b)
    assert a.lines == b.lines
    assert pure.take_replies() == native.take_replies()


def feed(pure: vt.Terminal, native: vt.Terminal, *reads: bytes) -> None:
    """Feed each read to both terminals and compare after every one."""
    for read in reads:
        pure.feed(read)
        native.feed(read)
        same(pure, native)


def linked(frame: vt.Frame) -> int:
    """Count the cells in a frame, history included, that carry a hyperlink."""
    return sum(
        c.hyperlink is not None
        for rows in (frame.history, frame.grid)
        for r in rows
        for c in r
    )


def native_only(binding: NativeBinding, total: int, *, detaches: int = 0) -> None:
    """Assert the engine applied every byte and no OSC went to the host."""
    counters = binding.counters()
    assert counters["stops"]["osc_host"] == 0
    assert counters["bytes_applied"] == total
    assert counters["detaches"] == detaches


# Streams whose last write restores an unlinked pen over every linked cell.
NO_LINK_LEFT = (
    "cancelled_osc_keeps_the_link",
    "restore_clears_the_link",
    "restore_without_save",
)
LINK_CASES = {
    "bel": b"a" + A + b"link" + OFF + b" b\r\n",
    "string_terminator": B + b"link" + b"\x1b]8;;\x1b\\" + b"x",
    "closed_by_bare_osc": A + b"ab" + b"\x1b]8;\x07" + b"cd",
    "closed_by_empty_uri_and_id": A + b"ab\x1b]8;id=a;\x07cd",
    "id_parameter": b"\x1b]8;id=k1;http://x.test/id\x07ab" + OFF + b"cd",
    "id_among_other_parameters": b"\x1b]8;foo=bar:id=a:x=1;http://x/\x07ab",
    "empty_id": b"\x1b]8;id=;http://x/\x07ab" + OFF + b"cd",
    "changed_link": A + b"A" + B + b"B" + A + b"C" + A + b"D",
    "same_value_new_link": A + b"ab" + A + b"cd" + b"\x1b]8;id=1;u\x07e",
    "uri_with_semicolons": b"\x1b]8;;http://x/?a=1;b=2\x07ab",
    "non_ascii_uri": "\x1b]8;;http://x/é€\x07ab".encode(),
    "invalid_utf8_uri": b"\x1b]8;;http://x/\xff\xfe\x07ab",
    "leading_zeros_code": b"\x1b]008;;http://x/\x07ab",
    "cancelled_osc_keeps_the_link": A + b"a\x1b]8;;http://c/\x18b",
    "wrapping_and_scrolling": A + b"y" * 130 + b"\r\n" + b"line\r\n" * 9 + b"end",
    "repeat": A + b"ab\x1b[5bcd\x1b[3b" + OFF + b"\x1b[2bz",
    "wide": A + "中文 x".encode() + OFF + "中".encode(),
    "wide_at_the_margin": A + b"a" * 39 + "中文".encode() + b"z",
    "cluster": A + "éx\U0001f468‍\U0001f469y".encode(),
    "mark_after_the_link_closed": A + b"e" + OFF + "́".encode() + b"f",
    "mark_after_the_link_changed": A + b"e" + B + "́".encode(),
    "erase_line": A + b"abcdefghij" + OFF + b"\x1b[5G\x1b[K\x1b[2G\x1b[1K",
    "erase_chars": A + b"abcdefghij" + OFF + b"\x1b[3G\x1b[4X\x1b[2D\x1b[2X",
    "erase_display": A
    + b"abc\r\ndef\r\nghi"
    + OFF
    + b"\x1b[2;2H\x1b[1J\x1b[3;2H\x1b[J",
    "erase_all": A + b"abc\r\ndef\x1b[2J\x1b[Hnew",
    "save_and_restore": A + b"a\x1b7" + B + b"b\x1b8c\x1b[sd" + OFF + b"e\x1b[uf",
    "restore_clears_the_link": b"a\x1b7" + A + b"b\x1b8c",
    "restore_without_save": A + b"a\x1b8b" + B + b"\x1b8c",
}


@STRATEGIES
@pytest.mark.parametrize("name", list(LINK_CASES))
def test_linked_text_matches_pure_and_stays_native(strategy: str, name: str) -> None:
    """Linked bytes publish what pure publishes and never leave the engine."""
    stream = LINK_CASES[name]
    pure, native, binding = pair(strategy)
    feed(pure, native, stream)
    assert linked(pure.frame) == linked(native.frame)
    if name not in NO_LINK_LEFT:
        assert linked(native.frame) > 0
    counters = binding.counters()
    assert counters["stops"]["osc_host"] == 0
    assert counters["detaches"] == 0
    assert counters["bytes_applied"] == len(stream)


HEART, VS16 = "\u2764".encode(), "\ufe0f".encode()
WIDENING_JOINS = {
    "linked_base": b"ab" + A + HEART + VS16 + b"x",
    "link_closed_before_the_selector": b"ab" + A + HEART + OFF + VS16 + b"x",
    "unlinked_base_linked_pen": b"ab" + HEART + A + VS16 + b"x",
    "linked_base_other_pen": b"ab" + A + HEART + B + VS16 + b"x",
    "at_the_margin": b"x" * 10 + A + HEART + VS16 + b"yz",
    "mark_on_an_unlinked_base": b"e" + A + "\u0301".encode() + b"f",
}


@STRATEGIES
@pytest.mark.parametrize("name", list(WIDENING_JOINS))
def test_a_join_that_widens_a_linked_cell_keeps_that_cells_link(
    strategy: str, name: str
) -> None:
    """Clustering rewrites the cluster with the old cell's link, not the pen's."""
    pure, native, binding = pair(strategy, cols=12)
    feed(pure, native, b"\x1b[?2027h")  # Python's: the engine takes the mode on attach
    stream = WIDENING_JOINS[name]
    feed(pure, native, stream)
    counters = binding.counters()
    assert counters["stops"]["osc_host"] == 0
    assert counters["bytes_applied"] >= len(stream)
    if name != "mark_on_an_unlinked_base":
        assert counters["joins"] >= 1
        assert counters["scalars_wide"] >= 1
        wide = [c for r in native.frame.grid for c in r if c.width == 2]
        assert wide
        # The rewritten glyph keeps the old cell's link: none when the base had none.
        assert all(
            (c.hyperlink is None) == (name == "unlinked_base_linked_pen") for c in wide
        )


@STRATEGIES
def test_a_link_split_at_every_offset_continues_inside_the_engine(
    strategy: str,
) -> None:
    """A read may end anywhere, even inside the OSC, and the link still applies."""
    stream = A + b"ab" + b"\x1b]8;id=k:z=1;http://q.test/\x1b\\" + b"cd" + OFF + b"e"
    for cut in range(1, len(stream)):
        pure, native, binding = pair(strategy)
        feed(pure, native, stream[:cut], stream[cut:])
        native_only(binding, len(stream))
        assert linked(native.frame) == 4


@STRATEGIES
def test_a_handback_inside_linked_text_returns_to_the_engine(strategy: str) -> None:
    """Python takes the sequences the engine does not own, and the link carries over."""
    # A long rest of the read makes the engine re-enter after each hand back.
    pure, native, binding = pair(strategy, rows=2, cols=60)
    stream = (
        A
        + b"ab\x1b="
        + b"cd" * 100
        + b"\x1b[?1000h"
        + b"ef" * 100
        + B
        + b"gh"
        + b"\x1b[!p"
        + b"ij" * 100
        + b"\x1b]8;;http://c/\x07"
        + b"kl" * 100
        + b"\x1b>mn"
    )
    feed(pure, native, stream)
    counters = binding.counters()
    assert counters["stops"]["osc_host"] == 0
    assert counters["stops"]["esc"] >= 2 and counters["stops"]["csi_shape"] >= 1
    assert counters["attaches"] >= 4
    assert linked(native.frame) == linked(pure.frame) > 0
    feed(pure, native, b"mn", OFF + b"o")


@STRATEGIES
def test_python_operations_between_reads_keep_links_and_attach_again(
    strategy: str,
) -> None:
    """Resize and reset run in Python; linked rows and the pen link come back."""
    pure, native, binding = pair(strategy, rows=5, cols=30, scrollback=8)
    feed(pure, native, A + b"alpha " * 12 + b"\r\n" + b"beta\r\n" * 4 + b"tail")
    for term in (pure, native):
        term.resize(rows=5, cols=24)
    same(pure, native)
    feed(pure, native, b"more " + B + b"text\r\n", b"x" * 40)
    for term in (pure, native):
        term.resize(rows=5, cols=33)
    feed(pure, native, b"after" + OFF + b"clear")
    assert binding.counters()["attaches"] >= 3


@STRATEGIES
def test_links_scroll_into_history_and_held_frames_keep_them(strategy: str) -> None:
    """Archived rows and frames held by readers keep their links and charge."""
    pure, native, binding = pair(strategy, rows=4, cols=24, scrollback=12)
    held = []
    for line in range(40):
        link = b"\x1b]8;id=%d;http://h.test/%d\x07" % (line % 5, line)
        feed(pure, native, link + b"line %d link text" % line + OFF + b"\r\n")
        if line % 9 == 0:
            held.append((pure.frame, native.frame, shape(pure.frame)))
    for old_pure, old_native, before in held:
        assert shape(old_pure) == before == shape(old_native)
        assert frame_bytes(old_pure) == frame_bytes(old_native)
    assert len(native.frame.history) == 12
    native_only(binding, binding.counters()["bytes_applied"])
    assert binding.counters()["hist_pushed"] >= 30


@STRATEGIES
def test_checkpoint_bytes_are_identical_with_links(strategy: str) -> None:
    """Cuts inside linked text give the same checkpoint bytes in both modes."""
    stream = A + b"ab\x1b7" + B + "中é".encode() + b"\x1b8cd\x1b]8;id=q;u\x07\r\nxy"
    for cut in range(1, len(stream), 3):
        pure, native, binding = pair(
            strategy,
            rows=4,
            cols=12,
            scrollback=4,
            limits=vt.Limits(max_continuation_bytes=4096),
            aligned=True,
        )
        feed(pure, native, stream[:cut])
        assert pure.checkpoint()._data == native.checkpoint()._data, cut
        feed(pure, native, stream[cut:] + b"\n" * 6 + b"more")
        assert pure.checkpoint()._data == native.checkpoint()._data, cut
        assert binding.counters()["stops"]["osc_host"] == 0, cut


def test_an_oversized_or_malformed_osc_8_stays_a_hand_back() -> None:
    """An OSC 8 past the OSC budget is the host's, exactly as before."""
    limits = vt.Limits(max_osc_bytes=64)
    pure, native, binding = pair("cow", limits=limits)
    feed(pure, native, b"\x1b]8;;http://x/" + b"p" * 100 + b"\x07ab", A + b"cd")
    stops = binding.counters()["stops"]
    assert stops["string_limit"] >= 1
    assert stops["osc_host"] == 0
    pure, native, binding = pair("cow")
    long_code = b"\x1b]" + b"0" * 60 + b"8;;http://x/\x07ab"
    feed(pure, native, long_code)
    assert binding.counters()["stops"]["osc_host"] == 1


def churn(strategy: str) -> tuple[Any, int]:
    """Feed thousands of linked lines through a small archive, checking the bound."""
    _, native, binding = pair(strategy, rows=6, cols=40, scrollback=10)
    module = binding.module
    before = module.global_counters(False)["links_live"]
    # The archive frees whole chunks, so evicted rows may linger for one chunk.
    bound = 6 + 10 + 256 + 8

    def live() -> int:
        return module.global_counters(False)["links_live"] - before

    def lines(first: int, count: int) -> None:
        for n in range(first, first + count):
            native.feed(
                b"\x1b]8;id=%d;http://g.test/%d\x07link %d\x1b]8;;\x07\r\n" % (n, n, n)
            )

    lines(0, 3000)
    assert 0 < live() <= bound
    lines(3000, 12000)
    assert 0 < live() <= bound
    assert binding.counters()["stops"]["osc_host"] == 0
    native.feed(b"\x1b[2J\x1b[H" + b"\r\n" * 400)
    assert live() <= bound  # nothing but the chunk the archive has not freed yet
    return module, before


@STRATEGIES
def test_link_records_are_bounded_and_released(strategy: str) -> None:
    """Native link records follow the cells that hold them, and no table grows."""
    gc.collect()  # engines of earlier tests release their records first
    module, before = churn(strategy)
    gc.collect()
    assert module.global_counters(False)["links_live"] == before
