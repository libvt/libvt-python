"""First-party FIRE vectors with byte inputs and hand-derived checkpoints."""

from __future__ import annotations

import typing as t

type Value = tuple[str, ...] | tuple[int, ...] | bytes | bool | str | int


class CellCheck(t.NamedTuple):
    """Expected public cell fields at one zero-based position."""

    row: int
    col: int
    expected: dict[str, Value]


class Step(t.NamedTuple):
    """One feed action followed by a named checkpoint."""

    name: str
    data: bytes
    expected: dict[str, Value]
    cells: tuple[CellCheck, ...] = ()


class FrameCase(t.NamedTuple):
    """A terminal viewport and a sequence of authored actions."""

    name: str
    steps: tuple[Step, ...]
    setup: bytes = b""
    size: tuple[int, int] = (4, 8)


def cell(row: int, col: int, /, **expected: Value) -> CellCheck:
    """Select cell fields by name."""
    return CellCheck(row, col, expected)


def step(
    name: str, data: bytes, /, *, cells: tuple[CellCheck, ...] = (), **expected: Value
) -> Step:
    """Name the action that produced the expected state."""
    return Step(name, data, expected, cells)


def frame(
    name: str,
    data: bytes,
    /,
    *,
    setup: bytes = b"",
    size: tuple[int, int] = (4, 8),
    cells: tuple[CellCheck, ...] = (),
    **expected: Value,
) -> FrameCase:
    """Declare a case with one post-action checkpoint."""
    return FrameCase(
        name, (step("exercise", data, cells=cells, **expected),), setup, size
    )


# ECMA-48 §8.3, DEC ANSI parser dispatch, Unicode 17 UAX #11 and #29,
# and the WHATWG UTF-8 decoder. Each partial input has its own checkpoint.
PARSING_CASES = (
    frame(
        "parser-utf8-two-byte-followed-by-ascii",
        "µ:a".encode(),
        rows=("µ:a", "", "", ""),
        cursor=(0, 3),
    ),
    frame(
        "parser-utf8-wide-han",
        "界+".encode(),
        rows=("界+", "", "", ""),
        cursor=(0, 3),
        cells=(cell(0, 0, width=2), cell(0, 1, width=0), cell(0, 2, text="+")),
    ),
    frame(
        "parser-utf8-four-byte-emoji",
        "🚀.".encode(),
        rows=("🚀.", "", "", ""),
        cursor=(0, 3),
        cells=(cell(0, 0, width=2), cell(0, 2, text=".")),
    ),
    frame(
        "parser-invalid-utf8-reprocesses-ascii",
        b"\xc2q",
        rows=("�q", "", "", ""),
        cursor=(0, 2),
    ),
    frame(
        "parser-invalid-utf8-reprocesses-escape",
        b"\xe2\x1b[2;2HQ",
        rows=("�", " Q", "", ""),
        cursor=(1, 2),
    ),
    FrameCase(
        "parser-incomplete-utf8-stays-pending",
        (
            step("prefix", b"\xe2\x82", rows=("", "", "", ""), cursor=(0, 0)),
            step("finish", b"\xac!", rows=("€!", "", "", ""), cursor=(0, 2)),
        ),
    ),
    frame(
        "parser-escape-restarts-incomplete-csi",
        b"a\x1b[2;\x1b[2;3HX",
        rows=("a", "  X", "", ""),
        cursor=(1, 3),
    ),
    frame("parser-can-cancels-csi", b"\x1b[3;\x18A", rows=("A", "", "", "")),
    frame("parser-sub-cancels-csi", b"\x1b[3;\x1aB", rows=("B", "", "", "")),
    frame(
        "parser-backspace-executes-during-csi",
        b"abc\x1b[\x08K",
        rows=("ab", "", "", ""),
        cursor=(0, 2),
    ),
    frame(
        "parser-nul-during-cup-keeps-parameters",
        b"\x1b[2;\x004HQ",
        rows=("", "   Q", "", ""),
        cursor=(1, 4),
    ),
    frame(
        "parser-unsupported-csi-does-not-print",
        b"k\x1b[999zq",
        rows=("kq", "", "", ""),
        replies=b"",
    ),
    frame(
        "parser-osc-bel-terminates-title",
        b"\x1b]2;orchard\x07R",
        title="orchard",
        rows=("R", "", "", ""),
    ),
    frame(
        "parser-osc-st-keeps-payload-semicolon",
        b"\x1b]2;rack;west\x1b\\R",
        title="rack;west",
        rows=("R", "", "", ""),
    ),
    FrameCase(
        "parser-incomplete-osc-st-keeps-old-title",
        (
            step("prefix", b"\x1b]2;new\x1b", title="old", rows=("", "", "", "")),
            step("finish", b"\\N", title="new", rows=("N", "", "", "")),
        ),
        setup=b"\x1b]2;old\x07",
    ),
    frame(
        "parser-can-cancels-osc-title",
        b"\x1b]2;abandoned\x18X",
        setup=b"\x1b]2;keep\x07",
        title="keep",
        rows=("X", "", "", ""),
    ),
    FrameCase(
        "parser-unknown-dcs-hides-payload-until-st",
        (
            step("prefix", b"\x1bP9zjunk", rows=("", "", "", "")),
            step("finish", b"\x1b\\D", rows=("D", "", "", ""), replies=b""),
        ),
    ),
    frame(
        "parser-unknown-apc-consumes-payload",
        b"\x1b_test\x1b\\P",
        rows=("P", "", "", ""),
    ),
    frame("parser-del-ignored-between-glyphs", b"z\x7fx", rows=("zx", "", "", "")),
    frame(
        "parser-combining-mark-stays-in-cell",
        "e\u0301!".encode(),
        rows=("e\u0301!", "", "", ""),
        cursor=(0, 2),
        cells=(cell(0, 0, text="e\u0301", width=1), cell(0, 1, text="!")),
    ),
    frame(
        "parser-zwj-grapheme-in-mode-2027",
        b"\x1b[?2027h" + "👩‍💻X".encode(),
        cursor=(0, 3),
        cells=(cell(0, 0, text="👩‍💻", width=2), cell(0, 2, text="X")),
    ),
    frame(
        "parser-empty-leading-cup-parameter",
        b"\x1b[;4HX",
        rows=("   X", "", "", ""),
        cursor=(0, 4),
    ),
    frame(
        "parser-dec-special-graphics-then-ascii",
        b"\x1b(0lqk\x1b(Bz",
        rows=("┌─┐z", "", "", ""),
        cursor=(0, 4),
    ),
)


# ECMA-48 §8.3 (movement and tabulation) and DEC/XTerm margin, origin,
# save-cursor, and autowrap behavior.
CURSOR_CASES = (
    frame("cursor-bs-overwrites-preceding-cell", b"ref\bX", rows=("reX", "", "", "")),
    frame(
        "cursor-bs-at-first-column-stays-in-row",
        b"\x1b[2;1H\bX",
        rows=("", "X", "", ""),
        cursor=(1, 1),
    ),
    frame("cursor-cr-keeps-row", b"\x1b[3;4H\r", cursor=(2, 0)),
    frame("cursor-lf-keeps-column", b"\x1b[2;4H\n", cursor=(2, 3)),
    frame("cursor-vt-keeps-column", b"\x1b[1;6H\v", cursor=(1, 5)),
    frame("cursor-nel-returns-to-left", b"\x1b[2;5H\x1bE", cursor=(2, 0)),
    frame("cursor-cuu-clamps-at-top", b"\x1b[3;5H\x1b[9A", cursor=(0, 4)),
    frame("cursor-cuf-clamps-at-right", b"\x1b[3;5H\x1b[9C", cursor=(2, 7)),
    frame("cursor-cub-clamps-at-left", b"\x1b[3;5H\x1b[9D", cursor=(2, 0)),
    frame("cursor-cud-clamps-at-bottom", b"\x1b[2;5H\x1b[9B", cursor=(3, 4)),
    frame("cursor-hvp-positions-both-axes", b"\x1b[3;6f", cursor=(2, 5)),
    frame("cursor-cha-keeps-row", b"\x1b[3;6H\x1b[2G", cursor=(2, 1)),
    frame("cursor-vpa-keeps-column", b"\x1b[4;6H\x1b[2d", cursor=(1, 5)),
    frame("cursor-hpr-is-relative", b"\x1b[3;2H\x1b[3a", cursor=(2, 4)),
    frame("cursor-vpr-is-relative", b"\x1b[2;6H\x1b[2e", cursor=(3, 5)),
    frame("cursor-cnl-selects-next-left", b"\x1b[1;6H\x1b[2E", cursor=(2, 0)),
    frame("cursor-cpl-selects-preceding-left", b"\x1b[4;6H\x1b[2F", cursor=(1, 0)),
    frame(
        "cursor-ht-finds-custom-stop",
        b"\x1b[1;4H\x1bH\r|\tX",
        rows=("|  X", "", "", ""),
        cursor=(0, 4),
    ),
    frame(
        "cursor-cbt-counts-back-from-right",
        b"\x1b[1;3H\x1bH\x1b[6G\x1bH\x1b[8G\x1b[2Z",
        cursor=(0, 2),
    ),
    frame("cursor-tbc-clears-custom-stop", b"\x1b[4G\x1bH\x1b[3g\r\t", cursor=(0, 7)),
    frame(
        "cursor-tbc-clears-only-current-stop",
        b"\x1b[3G\x1bH\x1b[6G\x1bH\x1b[3G\x1b[g\r\t",
        cursor=(0, 5),
    ),
    frame(
        "cursor-decom-offsets-cup-within-vertical-margins",
        b"\x1b[2;3r\x1b[?6h\x1b[2;3H",
        cursor=(2, 2),
    ),
    frame(
        "cursor-decom-reset-permits-page-coordinate",
        b"\x1b[2;3r\x1b[?6h\x1b[?6l\x1b[4;3H",
        cursor=(3, 2),
    ),
    frame(
        "cursor-decom-offsets-horizontal-and-vertical-margins",
        b"\x1b[2;4r\x1b[?69h\x1b[3;7s\x1b[?6h\x1b[2;2H",
        cursor=(2, 3),
    ),
    frame(
        "cursor-decstbm-alone-leaves-cup-page-relative",
        b"\x1b[2;3r\x1b[4;2H",
        cursor=(3, 1),
    ),
    frame(
        "cursor-scosc-restores-both-axes", b"\x1b[3;5H\x1b[s\x1b[H\x1b[u", cursor=(2, 4)
    ),
    FrameCase(
        "cursor-autowrap-defers-until-next-print",
        (
            step(
                "fill",
                b"branch",
                rows=("branch", "", "", ""),
                cursor=(0, 5),
                pending_wrap=True,
            ),
            step(
                "wrap",
                b"Z",
                rows=("branch", "Z", "", ""),
                cursor=(1, 1),
                pending_wrap=False,
            ),
        ),
        size=(4, 6),
    ),
    frame(
        "cursor-disabled-wrap-overwrites-right-edge",
        b"\x1b[?7lbranchZ",
        size=(4, 6),
        rows=("brancZ", "", "", ""),
        cursor=(0, 5),
        pending_wrap=False,
    ),
)

# ECMA-48 §8.3 (erasure, insertion, deletion, and scrolling). DEC margins
# constrain line edits. Unicode double cells must remain paired after edits.
_GRID = b"north\r\nlake\r\nfern\r\ndune"
_WORD = b"violet"

GRID_CASES = (
    frame(
        "grid-el-to-end-keeps-prefix",
        b"\x1b[3G\x1b[K",
        setup=_WORD,
        rows=("vi", "", "", ""),
        cursor=(0, 2),
    ),
    frame(
        "grid-el-to-start-keeps-suffix",
        b"\x1b[3G\x1b[1K",
        setup=_WORD,
        rows=("   let", "", "", ""),
        cursor=(0, 2),
    ),
    frame(
        "grid-el-full-line-keeps-neighbors",
        b"\x1b[2;3H\x1b[2K",
        setup=_GRID,
        rows=("north", "", "fern", "dune"),
        cursor=(1, 2),
    ),
    frame(
        "grid-ech-keeps-suffix-in-original-columns",
        b"\x1b[3G\x1b[2X",
        setup=_WORD,
        rows=("vi  et", "", "", ""),
        cursor=(0, 2),
    ),
    frame(
        "grid-ed-to-end-keeps-earlier-rows-and-prefix",
        b"\x1b[2;3H\x1b[J",
        setup=_GRID,
        rows=("north", "la", "", ""),
        cursor=(1, 2),
    ),
    frame(
        "grid-ed-to-start-keeps-later-rows-and-suffix",
        b"\x1b[2;2H\x1b[1J",
        setup=_GRID,
        rows=("", "  ke", "fern", "dune"),
        cursor=(1, 1),
    ),
    frame(
        "grid-ed-full-page-keeps-cursor",
        b"\x1b[2;3H\x1b[2J",
        setup=_GRID,
        rows=("", "", "", ""),
        cursor=(1, 2),
    ),
    frame(
        "grid-ed3-clears-history-only",
        b"\x1b[3J",
        size=(2, 8),
        setup=b"h0\r\nh1\r\nh2",
        rows=("h1", "h2"),
        history=(),
        cursor=(1, 2),
    ),
    frame(
        "grid-dch-shifts-tail-left",
        b"\x1b[3G\x1b[2P",
        setup=_WORD,
        rows=("viet", "", "", ""),
        cursor=(0, 2),
    ),
    frame(
        "grid-ich-shifts-tail-right",
        b"\x1b[3G\x1b[2@",
        setup=_WORD,
        rows=("vi  olet", "", "", ""),
        cursor=(0, 2),
    ),
    FrameCase(
        "grid-insert-mode-then-overwrite",
        (
            step("insert", b"\x1b[3G\x1b[4hX", rows=("viXolet", "", "", "")),
            step("overwrite", b"\x1b[4lY", rows=("viXYlet", "", "", "")),
        ),
        setup=_WORD,
    ),
    frame(
        "grid-il-moves-rows-inside-margins",
        b"\x1b[2;3r\x1b[2;3H\x1b[L",
        setup=_GRID,
        rows=("north", "", "lake", "dune"),
        cursor=(1, 0),
        history=(),
    ),
    frame(
        "grid-dl-moves-rows-inside-margins",
        b"\x1b[2;3r\x1b[2;3H\x1b[M",
        setup=_GRID,
        rows=("north", "fern", "", "dune"),
        cursor=(1, 0),
        history=(),
    ),
    frame(
        "grid-il-outside-scroll-region-keeps-rows",
        b"\x1b[2;3r\x1b[4;2H\x1b[L",
        setup=_GRID,
        rows=("north", "lake", "fern", "dune"),
    ),
    frame(
        "grid-su-moves-only-scroll-region",
        b"\x1b[2;3r\x1b[S",
        setup=_GRID,
        rows=("north", "fern", "", "dune"),
        history=(),
    ),
    frame(
        "grid-sd-moves-only-scroll-region",
        b"\x1b[2;3r\x1b[T",
        setup=_GRID,
        rows=("north", "", "lake", "dune"),
        history=(),
    ),
    frame(
        "grid-lf-scrolls-at-bottom-margin",
        b"\x1b[2;3r\x1b[3;3H\nZ",
        setup=_GRID,
        rows=("north", "fern", "  Z", "dune"),
        history=(),
        cursor=(2, 3),
    ),
    frame(
        "grid-ri-scrolls-at-top-margin",
        b"\x1b[2;3r\x1b[2;3H\x1bMZ",
        setup=_GRID,
        rows=("north", "  Z", "lake", "dune"),
        cursor=(1, 3),
    ),
    frame(
        "grid-lf-seals-history-at-viewport-edge",
        b"\r\nrope",
        setup=_GRID,
        rows=("lake", "fern", "dune", "rope"),
        history=("north",),
    ),
    frame(
        "grid-horizontal-margins-clip-region-scroll",
        b"\x1b[2;3r\x1b[?69h\x1b[3;5s\x1b[S",
        setup=b"AAxyzBB\r\nCCuvwDD\r\nEErstFF\r\nGGnopHH",
        rows=("AAxyzBB", "CCrstDD", "EE   FF", "GGnopHH"),
        history=(),
    ),
    frame(
        "grid-overwrite-wide-head-clears-tail",
        b"\rY",
        setup="界Z".encode(),
        rows=("Y Z", "", "", ""),
        cells=(cell(0, 1, text=" ", width=1),),
    ),
    frame(
        "grid-overwrite-wide-tail-clears-head",
        b"\x1b[2GX",
        setup="界Z".encode(),
        rows=(" XZ", "", "", ""),
        cells=(cell(0, 0, text=" ", width=1),),
    ),
    frame(
        "grid-wide-glyph-at-last-column-wraps-whole",
        "界Q".encode(),
        setup=b"abc",
        size=(2, 4),
        rows=("abc", "界Q"),
        cursor=(1, 3),
        wrapped=(0,),
    ),
    frame(
        "grid-rep-repeats-across-right-edge",
        b"\x1b[5b",
        setup=b"u",
        size=(2, 5),
        rows=("uuuuu", "u"),
        cursor=(1, 1),
        wrapped=(0,),
    ),
    frame(
        "grid-selective-erase-retains-protected-cell",
        b"\x1b[?2K",
        setup=b'\x1b[1"qA\x1b[0"qB',
        rows=("A", "", "", ""),
        cells=(cell(0, 0, protected=True), cell(0, 1, text=" ")),
    ),
    frame(
        "grid-normal-erase-clears-protected-cell",
        b"\x1b[2K",
        setup=b'\x1b[1"qA\x1b[0"qB',
        rows=("", "", "", ""),
        cells=(cell(0, 0, protected=False, text=" "),),
    ),
)
