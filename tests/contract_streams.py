"""The byte streams the implementation contract replays, and what each is for.

Three sources feed one corpus. The review's recorded cases
(``data/native_flavor_cases.json``) keep their per-case geometry, history size and
limits, with their reads joined and their resizes kept as steps. The portable
fixtures (``companions/fixtures`` and the one in this folder) keep their expected
rows, cursor and reply. Hand-written streams cover what the engine meets most often
and what it hands back: wide glyphs, links, protected cells, scroll margins, history
eviction, the alternate screen, titles, colours, device replies, resizes, invalid
UTF-8 and held updates.

A stream is bytes and resizes, never reads. The contract applies a read schedule to
the bytes between two resizes, so one stream is replayed under every way of
splitting it.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import typing as t

HERE = pathlib.Path(__file__).resolve().parent
ESC, CSI, OSC, ST, BEL = b"\x1b", b"\x1b[", b"\x1b]", b"\x1b\\", b"\x07"


@dataclasses.dataclass(frozen=True, slots=True)
class Resize:
    """A resize between two runs of bytes."""

    rows: int
    cols: int
    reflow: bool


@dataclasses.dataclass(frozen=True, slots=True)
class Fixture:
    """What a portable fixture promises about the last frame, whatever the reads."""

    lines: tuple[str, ...]
    widths: tuple[int, ...]
    cursor: tuple[int, int]
    bold_columns: tuple[int, ...]
    reply: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class Stream:
    """One replayable input with the terminal it runs on.

    ``reads`` holds the split a portable fixture specifies for itself.
    ``entry`` says whether the native engine should apply any byte of the stream
    under every read schedule. It is true when the stream opens with printable
    ASCII or a colour change, which the engine owns whatever the read size. A
    stream that opens with a sequence the engine hands back starts in Python, and
    the engine is offered the rest only when a read is at least 64 bytes a row, so
    no schedule can promise it any entry.
    """

    name: str
    rows: int
    cols: int
    steps: tuple[bytes | Resize, ...]
    scrollback: int = 40
    newline_mode: bool = False
    limits: tuple[tuple[str, int], ...] = ()
    fixture: Fixture | None = None
    reads: tuple[bytes, ...] = ()
    entry: bool = True

    @property
    def size(self) -> int:
        """Count the input bytes, resizes excluded."""
        return sum(len(step) for step in self.steps if isinstance(step, bytes))


_OWNED_START = re.compile(rb"[\x20-\x7e]|\x1b\[[0-9;:]*m")


def _opens_with_text(steps: t.Sequence[bytes | Resize]) -> bool:
    """Tell whether the stream opens with printable ASCII or a colour change.

    The engine applies both whatever the read size, so a stream that opens with one
    must reach the engine under every schedule.
    """
    first = next((s for s in steps if isinstance(s, bytes) and s), b"")
    return _OWNED_START.match(first) is not None


def _flavours() -> list[Stream]:
    """Turn the review's recorded cases into streams: reads joined, resizes kept."""
    path = HERE / "data" / "native_flavor_cases.json"
    out: list[Stream] = []
    for case in json.loads(path.read_text(encoding="utf-8")):
        steps: list[bytes | Resize] = []
        for op in case["ops"]:
            if op["op"] == "feed":
                data = bytes.fromhex(op["data"])
                last = steps[-1] if steps else None
                if isinstance(last, bytes):
                    steps[-1] = last + data
                else:
                    steps.append(data)
            elif op["op"] == "resize":
                steps.append(Resize(op["rows"], op["cols"], op["reflow"]))
        rows, cols = case["start"]
        out.append(
            Stream(
                f"flavour/{case['flavor']}-{case['seed']}-{case['idx']}",
                rows,
                cols,
                tuple(steps),
                scrollback=case["scrollback"],
                newline_mode=case["cfg"]["newline_mode"],
                limits=tuple(sorted(case["limits"].items())),
                entry=_opens_with_text(steps),
            )
        )
    return out


def _fixtures() -> list[Stream]:
    """Read the portable fixtures; their own read split is one more schedule."""
    out: list[Stream] = []
    paths = [
        *sorted((HERE.parent / "companions" / "fixtures").glob("*.json")),
        HERE / "styled-wide-cursor-reply-v1.json",
    ]
    for path in paths:
        case = json.loads(path.read_text(encoding="utf-8"))
        expect = case["expect"]
        reads = tuple(bytes.fromhex(h) for h in case["input_hex"])
        steps = (b"".join(reads),)
        out.append(
            Stream(
                f"fixture/{case['id'].split('/')[0]}",
                case["size"]["rows"],
                case["size"]["cols"],
                steps,
                scrollback=0,
                fixture=Fixture(
                    tuple(expect["lines"]),
                    tuple(expect["widths"]),
                    (expect["cursor"][0], expect["cursor"][1]),
                    tuple(expect["bold_columns"]),
                    bytes.fromhex(expect["reply_hex"]),
                ),
                reads=reads,
                entry=_opens_with_text(steps),
            )
        )
    return out


def _lines(count: int, fmt: bytes = b"line %03d of the history\r\n") -> bytes:
    return b"".join(fmt % n for n in range(count))


def _hand() -> list[Stream]:
    """Write the streams that name the behaviour they cover."""

    def hand(
        name: str, rows: int, cols: int, *steps: bytes | Resize, **options: t.Any
    ) -> Stream:
        entry = options.pop("entry", _opens_with_text(steps))
        return Stream(f"hand/{name}", rows, cols, tuple(steps), entry=entry, **options)

    rgb = b"".join(
        b"\x1b[38;2;%d;%d;%dm#" % (n * 7 % 256, n * 13 % 256, n * 29 % 256)
        + (b"\r\n" if n % 40 == 39 else b"")
        for n in range(150)
    )
    build = b"".join(
        b"\x1b[1m[%3d/30]\x1b[0m \x1b[32mcompile\x1b[0m src/module_%02d.c"
        b" \x1b[33mwarning:\x1b[0m unused variable\r\n"
        % (n, n % 17)
        + (b"progress %3d%%\r\x1b[K" % (n * 100 // 30) if n % 4 == 0 else b"")
        for n in range(30)
    )
    mixed = b"".join(
        b"%04d \x1b[3%dmcolour %d\x1b[0m and a tab\tstop" % (n, n % 8, n)
        + (CSI + b"2L" if n % 7 == 0 else b"")
        + (CSI + b"3@" if n % 11 == 0 else b"")
        + (ESC + b"M" if n % 13 == 0 else b"")
        + (OSC + b"0;title %d" % n + BEL if n % 17 == 0 else b"")
        + (CSI + b"?1049h" + b"alt" + CSI + b"?1049l" if n % 29 == 0 else b"")
        + b"\r\n"
        for n in range(260)
    )
    tui = (
        b"shell prompt$ ls\r\n"
        + CSI
        + b"?1049h"
        + CSI
        + b"2J"
        + CSI
        + b"H"
        + b"".join(
            CSI + b"%d;1H\x1b[7m %-38s \x1b[0m" % (row, b"menu entry %d" % row)
            for row in range(1, 9)
        )
        + CSI
        + b"4;1H"
        + CSI
        + b"1;36m>> selected \xe2\x94\x82\x1b[0m"
        + CSI
        + b"?25l"
        + b"".join(CSI + b"%d;%dHx" % (1 + k % 10, 3 + k * 3 % 30) for k in range(40))
        + CSI
        + b"?25h"
        + CSI
        + b"?1049l"
        + b"back at the prompt\r\n"
    )
    return [
        hand(
            "wide-glyphs",
            6,
            20,
            b"start\r\n",
            "漢字かな交じり文 wide\r\n".encode(),
            b"x" * 19 + "漢".encode() + b"\r\n",
            "é ä क्ष กำ\r\n".encode(),
            "👩‍💻 🇺🇸🇯🇵 ❤️ ✔︎ 👍🏽\r\n".encode(),
            CSI + b"1;2Hz" + CSI + b"1;1Hab" + CSI + b"2;3H\xe7\x95\x8c",
            CSI + b"3;1H" + CSI + b"1;7mreverse wide \xe7\x95\x8c" + CSI + b"0m",
        ),
        hand(
            "links",
            5,
            30,
            b"before " + OSC + b"8;;https://example.test/a" + ST + b"link-a",
            OSC + b"8;;" + ST + b" plain\r\n",
            OSC + b"8;id=k1;https://example.test/b" + BEL + b"multi\r\nline link",
            OSC + b"8;;" + BEL + b"\r\n",
            OSC + b"8;;https://example.test/c" + BEL + b"x" * 70,
            OSC + b"8;;" + BEL + b"\r\n",
            CSI + b"1;31m" + OSC + b"8;;https://example.test/d" + BEL + b"styled",
            CSI + b"0m" + OSC + b"8;;" + BEL + b" end\r\n",
        ),
        hand(
            "protected-cells",
            5,
            24,
            b"plain " + CSI + b'1"qPROTECTED' + CSI + b'0"q tail\r\n',
            b"line two " + CSI + b'1"qkeep' + CSI + b'0"q gone\r\n',
            b"third line is unprotected\r\n",
            CSI + b"2;1H" + CSI + b"?2K" + CSI + b"1;1H" + CSI + b"?0J",
            CSI + b"4;1H" + CSI + b'1"qfinal' + CSI + b'0"q after',
        ),
        hand(
            "scroll-margins",
            8,
            20,
            b"top line\r\n" + b"".join(b"row %d\r\n" % n for n in range(1, 6)),
            CSI + b"3;6r" + CSI + b"6;1H",
            b"".join(b"in-region %d\r\n" % n for n in range(8)),
            CSI + b"S" + CSI + b"T" + CSI + b"3;1H" + ESC + b"M" + CSI + b"2L",
            CSI + b"M" + CSI + b"2;1Hmargin edit" + CSI + b"r",
            CSI + b"8;1Hbottom\r\nscrolls the whole screen\r\n",
            CSI
            + b"?6h"
            + CSI
            + b"2;5r"
            + CSI
            + b"1;1Horigin"
            + CSI
            + b"?6l"
            + CSI
            + b"r",
        ),
        hand(
            "history-eviction",
            4,
            16,
            _lines(60),
            CSI + b"1;31m" + _lines(30, b"red line %03d \xe6\xbc\xa2\r\n"),
            CSI + b"0m" + CSI + b"2J" + _lines(20),
            CSI + b"3J" + _lines(15, b"after ED 3 %03d\r\n"),
            scrollback=12,
        ),
        hand(
            "history-off",
            4,
            16,
            _lines(30),
            scrollback=0,
        ),
        hand(
            "alternate-screen",
            6,
            24,
            b"primary one\r\nprimary two\r\n" + ESC + b"7" + CSI + b"?1049h",
            CSI + b"2J" + CSI + b"Halt text" + CSI + b"3;3Hmid",
            CSI + b"?1049l" + ESC + b"8back\r\n",
            CSI + b"?47h" + CSI + b"2J" + b"alt 47" + CSI + b"?47l",
            CSI + b"?1047h" + b"alt 1047" + CSI + b"?1047l",
            CSI + b"?1049h" + _lines(9),
        ),
        hand("repeat-prefixed", 2, 8, "A\u0600\x1b[bX".encode()),
        hand("repeat-alternate", 1, 2, "ABC\x1b[?1049hABCD\u0600\x1b[2b".encode()),
        hand("widen-at-margin", 1, 3, "AB♥\x1b[44m\ufe0f".encode()),
        hand("widen-colored", 2, 3, "AB\x1b[41m♥\x1b[0m\ufe0f".encode()),
        hand(
            "alternate-command",
            2,
            12,
            b"prompt" + CSI + b"?1049h" + OSC + b"133;C" + BEL,
            b"hello",
            b"!",
        ),
        hand(
            "command-without-zones",
            3,
            16,
            OSC + b"633;E;run" + BEL + OSC + b"633;C" + BEL,
            b"output",
            OSC + b"633;D;0" + BEL,
            limits=(("max_shell_marks", 0),),
        ),
        hand(
            "metadata-at-eof",
            4,
            20,
            b"begin" + OSC + b"2;build" + BEL + OSC + b"7;file:///work" + BEL,
            OSC + b"7501;state=working:id=ci:app=make" + BEL,
            ESC + b"_Ga=T,f=24,i=3,p=1,s=1,v=1,C=1;YWJj" + ST,
            CSI + b"?2026h" + OSC + b"133;C" + BEL + b"held\xe6\xbc",
            limits=(("max_continuation_bytes", 4096),),
        ),
        hand(
            "titles-and-prompt-marks",
            4,
            30,
            b"prompt" + OSC + b"0;first title" + BEL + b"\r\n",
            OSC + b"2;second; title with ; semicolons" + ST + OSC + b"1;icon" + BEL,
            OSC + b"0;" + "ünïcödé 漢字".encode() + BEL + OSC + b"2;" + BEL,
            OSC + b"2;" + b"long " * 40 + BEL,
            CSI + b"22;2t" + OSC + b"2;pushed" + BEL + CSI + b"23;2t",
            OSC + b"7;file://host.example/tmp/work%20dir" + BEL,
            OSC + b"133;A" + BEL + b"$ " + OSC + b"133;B" + BEL + b"ls\r\n",
            OSC + b"133;C" + BEL + b"output\r\n" + OSC + b"133;D;0" + BEL,
        ),
        hand(
            "sgr-and-colours",
            8,
            40,
            b"plain\r\n",
            CSI + b"1mbold" + CSI + b"2mdim" + CSI + b"3mitalic" + CSI + b"5mblink",
            CSI + b"7mrev" + CSI + b"8mhid" + CSI + b"9mstrike" + CSI + b"53mover",
            CSI + b"0m\r\n" + b"".join(CSI + b"%dm%d " % (30 + n, n) for n in range(8)),
            b"".join(CSI + b"%dm%d " % (90 + n, n) for n in range(8)) + b"\r\n",
            CSI + b"38;5;196mred256" + CSI + b"48;5;21mblue-bg" + CSI + b"0m",
            CSI + b"38;2;1;2;3mrgb" + CSI + b"38:2::9:8:7mcolon rgb" + CSI + b"0m",
            b"".join(CSI + b"4:%dmu%d" % (n, n) for n in range(6)),
            CSI + b"58;2;255;0;0m" + CSI + b"4mcoloured" + CSI + b"24m" + CSI + b"59m",
            CSI + b"44m" + CSI + b"K" + b"bg erase" + CSI + b"0m" + b"\r\n",
        ),
        hand(
            "erase-edit-tabs",
            6,
            30,
            b"0123456789012345678901234567\r\n" * 5,
            CSI + b"2;5H" + CSI + b"K" + CSI + b"3;5H" + CSI + b"1K",
            CSI + b"4;1H" + CSI + b"2K" + CSI + b"5;10H" + CSI + b"@@@" + CSI + b"3P",
            CSI + b"1;1H" + CSI + b"4X" + CSI + b"2;1H" + b"ab" + CSI + b"5b",
            CSI + b"3;1H\tone\ttwo" + ESC + b"H" + CSI + b"g" + CSI + b"3g" + b"\t\tx",
            CSI + b"6;1H" + CSI + b"2I" + b"fwd" + CSI + b"3Z" + b"back",
            CSI
            + b"B"
            + CSI
            + b"2A"
            + CSI
            + b"3C"
            + CSI
            + b"2D"
            + CSI
            + b"E"
            + CSI
            + b"F",
            CSI + b"5G" + CSI + b"2d" + CSI + b"4`" + CSI + b"1J" + CSI + b"0J",
        ),
        hand(
            "device-replies",
            4,
            20,
            b"query\r\n" + CSI + b"5n" + CSI + b"6n",
            CSI + b"2;7H" + CSI + b"6n" + CSI + b"c" + CSI + b">c" + CSI + b"=c",
            CSI + b"?25$p" + CSI + b"4$p" + CSI + b"?2026$p" + CSI + b">0q",
            CSI + b"18t" + CSI + b"14t" + CSI + b"16t" + CSI + b"?u" + CSI + b"?6n",
            OSC + b"10;?" + BEL + OSC + b"11;?" + ST + b"text between\r\n",
            ESC + b"P$qm" + ST + ESC + b"P$qr" + ST + CSI + b"1;2R",
        ),
        hand(
            "wrap-and-resize",
            5,
            12,
            b"a long first line that wraps twice over\r\nshort\r\n",
            b"y" * 30 + b"\r\n",
            Resize(5, 8, True),
            b"after narrowing " + b"z" * 20,
            Resize(3, 16, True),
            CSI + b"?7l" + b"no autowrap here, overwrites the last cell",
            (CSI + b"?7h\r\nwrap again ") * 2,
            Resize(6, 10, False),
            b"cropped " + b"w" * 25,
            Resize(4, 10, True),
        ),
        hand(
            "control-strings-and-utf8",
            6,
            30,
            b"start\r\n" + OSC + b"9999;unknown osc" + BEL + b"after osc\r\n",
            ESC
            + b"Pq#0;2;0;0;0#1;2;100;0;0#1~~@@vv@@~~@@~~$#0!10~-"
            + ST
            + b"sixel\r\n",
            ESC + b"_Gi=1,a=q;AAAA" + ST + ESC + b"X" + b"sos" + ST + ESC + b"^pm" + ST,
            b"bad \xff\xfe \xc3( \xc0\xaf \xe2\x82 \xed\xa0\x80 \xf0\x9f\x98 end\r\n",
            b"c0 \x00\x07\x08\x7f\x0b\x0c done\r\n",
            b"cancel " + CSI + b"12\x18" + b"CAN " + CSI + b"3\x1a" + b"SUB\r\n",
            CSI + b"1;2;3;4;5;6;7;8;9;10;11;12;13;14;15;16;17;18;19;20;21;22;23;24;25m",
            CSI + b"?" + b"1;" * 40 + b"h" + b"tail\r\n",
        ),
        hand(
            "charsets-and-resets",
            5,
            24,
            b"start\r\n" + ESC + b"(0" + b"lqqqk\r\nx   x\r\nmqqqj\r\n" + ESC + b"(B",
            b"\x0e" + b"lqk" + b"\x0f" + b" shift out and in\r\n",
            ESC + b"#8" + CSI + b"H" + b"\x1b7\x1b[3;3Hsaved" + ESC + b"8restored",
            CSI
            + b"!p"
            + b"after soft reset\r\n"
            + ESC
            + b"c"
            + b"after full reset\r\n",
        ),
        hand("build-log", 24, 80, build, scrollback=200),
        hand("tui-redraw", 12, 40, tui, scrollback=10),
        hand(
            "modes-and-cursor",
            5,
            24,
            b"modes\r\n" + CSI + b"?1h" + CSI + b"?1l" + CSI + b"?12h" + CSI + b"?25l",
            CSI + b"3 q" + CSI + b"?25h" + CSI + b"6 q" + CSI + b"0 q",
            CSI + b"?1000h" + CSI + b"?1002h" + CSI + b"?1006h" + CSI + b"?1004h",
            CSI + b"?2004h" + CSI + b"?2027h" + CSI + b"?2027l" + CSI + b"?7l",
            CSI + b"20h" + b"lnm\nnext\n" + CSI + b"20l" + ESC + b"=" + ESC + b">",
            CSI + b"4h" + b"insert " + CSI + b"4l" + b"replace\r\n",
            CSI + b"?1000l" + CSI + b"?1002l" + CSI + b"?1006l" + CSI + b"?1004l",
        ),
        hand(
            "synchronized-update",
            5,
            24,
            b"before hold\r\n" + CSI + b"?2026h" + b"held " + b"one\r\n",
            b"two " + CSI + b"31mred" + CSI + b"0m\r\n" + CSI + b"?2026l",
            b"between\r\n"
            + CSI
            + b"?2026h"
            + b"second hold"
            + CSI
            + b"?2026l"
            + b"end\r\n",
        ),
        hand("unique-rgb", 12, 40, rgb, scrollback=20),
        hand("long-mixed", 24, 80, mixed, scrollback=100),
    ]


def corpus() -> dict[str, Stream]:
    """Build every stream, keyed by name, in a fixed order."""
    streams = [*_flavours(), *_fixtures(), *_hand()]
    named = {s.name: s for s in streams}
    assert len(named) == len(streams), "stream names must be unique"
    return named
