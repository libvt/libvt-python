"""Published values are the public types, whether or not an engine drives the terminal.

Most checks run against a terminal with the engine off and against one the engine has
attached to (skipped when no engine is installed); the rest compare the two side by
side. The engine's state sits in private attributes of the ordinary classes, so
``type(...)`` never tells the two apart.
"""

from __future__ import annotations

import copy
import dataclasses
import itertools
import pickle
import random
import typing as t

import pytest

import libvt as vt
import libvt.terminal as terminal_module
from libvt.errors import RequestExpired, WaitTimeout
from libvt.events import ClipboardRead
from libvt.frame import Cell, Frame, Match, Region, Row, Size, Span, _occurrences
from libvt.grid import Grid
from libvt.terminal import Boundary, HoldToken
from tests.test_native_engine import LIBRARY

IMPLEMENTATIONS = ["python", "native"]
LINES = b"".join(
    b"line %d \x1b[1mbold\x1b[0m \xe7\x95\x8c e\xcc\x81\r\n" % n for n in range(9)
)


def make(
    implementation: str, rows: int = 5, cols: int = 24, scrollback: int = 6
) -> vt.Terminal:
    """Build a terminal with the engine off, or one the engine has attached to."""
    term = vt.Terminal(rows=rows, cols=cols, config=vt.Config(scrollback=scrollback))
    if implementation == "python":
        term._native = None
        return term
    if LIBRARY is None:
        pytest.skip("no native engine installed")
    from libvt.contrib import _native_engine

    assert _native_engine.select(term, LIBRARY, strategy="cow") is not None
    return term


def attached(term: vt.Terminal) -> bool:
    """Whether the engine currently owns the terminal's viewport."""
    return term.__dict__.get("_eng") is not None


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_every_public_value_has_its_exact_type(implementation: str) -> None:
    """Terminal, Grid and Frame are never a subclass, attached or not."""
    term = make(implementation)
    term.feed(LINES)
    assert attached(term) == (implementation == "native")
    frame = term.frame
    assert type(term) is vt.Terminal and type(term._g) is Grid
    assert type(frame) is Frame
    assert type(frame.grid) is tuple and type(frame.history) is tuple
    assert frame.history and all(
        isinstance(r, Row) for r in (*frame.history, *frame.grid)
    )
    assert attached(term) == (implementation == "native")  # reading did not detach
    term.working_frame()  # takes the viewport back from the engine
    assert type(term) is vt.Terminal and type(term._g) is Grid
    term.feed(b"more\r\n")  # and the engine may attach again
    assert type(term) is vt.Terminal and type(term._g) is Grid
    assert type(term.frame) is Frame


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_a_frame_is_a_value_under_copy_pickle_and_replace(implementation: str) -> None:
    """Copies, pickles and replaces of a published frame are equal and hash alike."""
    term = make(implementation)
    term.feed(LINES)
    frame = term.frame
    twins = {
        "copy": copy.copy(frame),
        "deepcopy": copy.deepcopy(frame),
        "pickle": pickle.loads(pickle.dumps(frame)),  # our own value, round-tripped
        "replace": dataclasses.replace(frame),
    }
    for how, twin in twins.items():
        assert type(twin) is Frame, how
        assert twin == frame and frame == twin, how
        assert hash(twin) == hash(frame), how
        assert twin.lines == frame.lines and twin.history == frame.history, how
        assert isinstance(twin, Region) and isinstance(frame, Frame), how
    row = frame.grid[0]
    for how, same in {
        "copy": copy.copy(row),
        "deepcopy": copy.deepcopy(row),
        "pickle": pickle.loads(pickle.dumps(row)),
        "replace": dataclasses.replace(row),
    }.items():
        assert isinstance(same, Row), how
        assert same == row and hash(same) == hash(row), how
        assert same.text == row.text and same.identity == row.identity, how
        assert same.wrapped == row.wrapped, how


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_a_held_frame_reads_the_same_after_writes_a_resize_and_eviction(
    implementation: str,
) -> None:
    """A frame outlives what happens to the terminal after it was published."""
    term = make(implementation, rows=4, cols=16, scrollback=5)
    term.feed(LINES[:200])
    held = term.frame
    row = held.grid[1]
    expected = pickle.loads(pickle.dumps(held))  # equal cells, none of them shared
    lines, text = held.lines, [r.text for r in held.grid]
    term.feed(LINES * 3)  # scrolls far past the five archived rows
    term.resize(rows=3, cols=10)
    term.feed(b"\x1b[2J\x1b[Hafter the resize\r\n" * 4)
    assert held.lines == lines and [r.text for r in held.grid] == text
    assert held == expected and hash(held) == hash(expected)
    assert held.grid[1] is row and row.cells == expected.grid[1].cells
    assert held.history == expected.history
    assert term.frame != held


def counted(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count Cell constructions from now on."""
    made: list[int] = []
    real = Cell.__init__

    # The generated dataclass constructor may gain new keyword-only fields.
    def counting(self: Cell, *args: t.Any, **kwargs: t.Any) -> None:
        made.append(1)
        real(self, *args, **kwargs)

    monkeypatch.setattr(Cell, "__init__", counting)
    return made


@pytest.mark.parametrize("pen", [b"", b"\x1b[31m"], ids=["plain", "styled"])
def test_repainting_equal_text_publishes_new_origins_without_unpacking_rows(
    pen: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repaint can change what an observer sees even when both frames look alike."""
    term = make("python", rows=2, cols=80)
    paint = b"\x1b[H" + pen + b"x" * 79
    term.feed(paint)
    first = term.frame
    made = counted(monkeypatch)
    term.feed(paint)
    second = term.frame
    assert not made
    assert first == second
    assert second.revision.serial == first.revision.serial + 1
    assert second[0, 0]._origin != first[0, 0]._origin


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_reading_and_searching_text_builds_no_cell_objects(
    implementation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lines, row text and runs, find and a text wait never make a per-cell object."""
    term = make(implementation, rows=5, cols=12, scrollback=20)
    observer, appearing = term.observe(), term.observe()
    term.feed(b"plain \x1b[1mbold\x1b[0m \xe7\x95\x8c x\r\n" * 8)
    term.feed(b"wrapped across the margin of this narrow screen")
    frame = term.frame
    # One cluster per row, which only a plain Python terminal reads without a Cell.
    rich = make(implementation, rows=5, cols=24, scrollback=20)
    rich.feed(LINES)
    rich_frame = rich.frame
    made = counted(monkeypatch)

    def built(work: t.Callable[[], object]) -> int:
        made.clear()
        work()
        return len(made)

    def each_row(region: Frame, read: str) -> None:
        for row in (*region.history, *region.grid):
            assert getattr(row, read) is not None

    assert built(lambda: frame.lines) == 0
    assert built(lambda: each_row(frame, "text")) == 0
    assert built(lambda: each_row(frame, "runs")) == 0

    def styled_hit() -> None:
        assert frame.retained.find("bold")

    def physical_hits() -> None:
        assert frame.retained.find_cells("bold")
        assert frame.retained.find_cells("界")

    assert built(styled_hit) == 0
    assert built(physical_hits) == 0
    assert built(lambda: frame.find("no such text")) == 0  # a miss
    assert built(lambda: frame.find("界")) == 0  # a wide character
    assert built(lambda: frame.find("across the margin of")) == 0  # over a soft wrap
    assert built(lambda: frame.retained.find("plain")) == 0  # history rows
    assert built(lambda: frame.grid[0][1]) == 1  # the counter sees a real cell
    term.feed(b"\r\nfirst, a miss")
    term.feed(b"\r\nsecond: needle")
    assert built(lambda: observer.wait_for("needle", timeout=0)) == 0
    assert built(lambda: appearing.wait_for_appearance("needle", timeout=0)) == 0

    def miss() -> None:
        with pytest.raises(WaitTimeout):
            observer.wait_for("absent text", timeout=0)

    assert built(miss) == 0  # the timeout message reads row text, not cells
    # Rows with a cluster: the engine makes the cell behind each cluster or link it
    # reads for runs and for find, so those two are asserted for plain Python only.
    assert built(lambda: rich_frame.lines) == 0
    assert built(lambda: each_row(rich_frame, "text")) == 0
    if implementation == "python":
        assert built(lambda: each_row(rich_frame, "runs")) == 0
        assert built(lambda: rich_frame.find("e\u0301")) == 0
        assert built(lambda: rich_frame.find_cells("e\u0301")) == 0
        assert built(lambda: rich_frame.retained.find("界")) == 0


def cell_matches(region: Region, text: str, across_wraps: bool) -> tuple[Match, ...]:
    """Build the expected matches and glyph origins directly from public cells."""
    pieces = []
    boundaries = {0}
    columns: list[Span] = []
    sections = [0]
    i = 0
    for parts in region._logical_lines():
        for index, (row, stop) in enumerate(parts):
            for j, cell in enumerate(row.cells[:stop]):
                if not cell.width:
                    continue
                pieces.append(cell.text)
                columns.extend([Span(i, j, j + cell.width)] * len(cell.text))
                boundaries.add(len(columns))
            if index + 1 == len(parts):
                pieces.append("\n")
                columns.append(Span(i, stop, stop))
                boundaries.add(len(columns))
            elif not across_wraps:
                sections.append(len(columns))
            i += 1
    sections.append(len(columns))
    joined = "".join(pieces).rstrip("\n")
    out = []
    for start, stop in itertools.pairwise(sections):
        for n in _occurrences(joined, text, start, stop):
            end = n + len(text)
            if n not in boundaries or end not in boundaries:
                continue
            found: list[Span] = []
            for span in columns[n:end]:
                if found and found[-1].row == span.row and found[-1].stop >= span.start:
                    prev = found[-1]
                    found[-1] = Span(prev.row, prev.start, max(span.stop, prev.stop))
                else:
                    found.append(span)
            first = next((s for s in found if s.start < s.stop), found[0])
            row = region.grid[first.row]
            origin = row[first.start]._origin if first.start < first.stop else 0
            anchor = row.identity, row.columns.start + first.start
            out.append(
                Match(
                    text,
                    tuple(found),
                    region.revision,
                    _origin=origin,
                    _anchor=anchor,
                )
            )
    return tuple(out)


PIECES = ["a", "b", "ab", "x", " ", "é", "中", "中文", "\U0001f600", "́", "ij"]


def random_stream(rng: random.Random) -> bytes:
    """Text, wide and combining characters, cursor jumps, erases, edits and links."""
    parts: list[str] = []
    for _ in range(rng.randrange(5, 40)):
        kind = rng.random()
        if kind < 0.55:
            parts.append(rng.choice(PIECES) * rng.randrange(1, 6))
        elif kind < 0.65:
            parts.append("\r\n")
        elif kind < 0.72:
            parts.append(f"\x1b[{rng.randrange(1, 6)};{rng.randrange(1, 12)}H")
        elif kind < 0.78:
            parts.append(f"\x1b[{rng.randrange(1, 6)}C")
        elif kind < 0.86:
            parts.append(f"\x1b[{rng.choice([0, 1, 2])}{rng.choice('KJ')}")
        elif kind < 0.92:
            parts.append(f"\x1b[{rng.choice([0, 1, 4, 31, 44])}m")
        elif kind < 0.95:
            parts.append(f"\x1b]8;;http://e/{rng.randrange(3)}\x1b\\")
        else:
            parts.append(f"\x1b[{rng.randrange(1, 4)}{rng.choice('@P')}")
    return "".join(parts).encode()


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_find_matches_the_cell_based_search_on_random_screens(
    implementation: str,
) -> None:
    """Hits, spans and origins agree with the cells on whole and cropped frames."""
    hits = 0
    for seed in range(60):
        rng = random.Random(seed)
        rows, cols = rng.choice([(4, 12), (5, 8), (3, 20), (6, 6)])
        term = make(implementation, rows, cols, rng.choice([0, 3, 50]))
        stream = random_stream(rng)
        cut = rng.randrange(len(stream) + 1)
        term.feed(stream[:cut])
        term.feed(stream[cut:])
        frame = term.frame
        regions = [
            frame,
            frame.viewport(0),
            frame.retained,
            frame[1:rows, 1 : cols - 1],
        ]
        lines = [line for line in frame.lines if line]
        needles = {"a", "ab", " ", "\n", "x\n", "\nx", "c\na", "中", "é", "́", "a b"}
        for line in rng.sample(lines, min(3, len(lines))):
            a = rng.randrange(len(line))
            needles.add(line[a : a + rng.randrange(1, 6)])
        for needle in sorted(needles):
            for across in (True, False):
                for region in regions:
                    want = cell_matches(region, needle, across)
                    got = region.find(needle, across_wraps=across)
                    assert got == want, (seed, needle, across)
                    assert [m._origin for m in got] == [m._origin for m in want]
                    hits += bool(want)
    assert hits > 100  # the generator must exercise real matches


def aligned(monkeypatch: pytest.MonkeyPatch, **options: int) -> tuple[vt.Terminal, ...]:
    """Build a plain and an engine terminal with the same source id, so they compare."""
    twins = []
    for implementation in ("python", "native"):
        monkeypatch.setattr(terminal_module, "_IDS", itertools.count(700))
        twins.append(make(implementation, **options))
    return tuple(twins)


def test_stepping_to_a_boundary_takes_the_screen_back_from_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Byte-wise stepping runs in Python, so the engine hands the screen back first."""
    plain, term = aligned(monkeypatch)
    stream = b"abc\x1b[1;31mred\x1b[2;3Hxy\x1b[0m\r\nend\x1b[4;5Hz"
    for terminal in (plain, term):
        terminal.feed(b"warm up\r\n")
    assert attached(term)
    for terminal in (plain, term):
        offset = 0
        while offset < len(stream):
            step = terminal.feed_until(stream, offset=offset, stop=Boundary.GROUND)
            offset = step.offset
    assert not attached(term)
    assert term.frame == plain.frame and term.frame.lines == plain.frame.lines
    assert term.checkpoint()._data == plain.checkpoint()._data


class _Sink:
    """A raw input sink that keeps what it is given."""

    def __init__(self) -> None:
        self.fed = b""

    def on_feed(self, data: memoryview) -> None:
        self.fed += bytes(data)

    def on_resize(self, rows: int, cols: int, reflow: bool | None) -> None:
        pass


@pytest.mark.parametrize("path", ["feed", "feed_until"])
@pytest.mark.parametrize("host", ["handler", "sink"])
def test_a_handler_or_sink_set_after_the_engine_attached_sees_every_later_byte(
    host: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine applies bytes without events, so a host set later displaces it."""
    twins = aligned(monkeypatch)
    for terminal in twins:
        terminal.feed(b"warm up\r\n")
    assert attached(twins[1])
    seen: list[list[object]] = [[], []]
    sinks = [_Sink(), _Sink()]
    for terminal, events, sink in zip(twins, seen, sinks, strict=True):
        if host == "handler":
            terminal._on_event = events.append
        else:
            terminal._raw_recorder = sink
    tail = b"\x07bell\x1b[2K\x1b]0;a title\x07more\r\n"
    for terminal in twins:
        if path == "feed":
            terminal.feed(tail)
        else:
            terminal.feed_until(tail, stop=Boundary.SYNC_END)
    if host == "handler":
        assert seen[0] and seen[1] == seen[0]
    else:
        assert sinks[0].fed == tail and sinks[1].fed == tail
    assert twins[1].frame == twins[0].frame


def test_the_current_publication_reads_whole_while_the_engine_holds_the_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readers that bypass ``Terminal.frame`` still see what the engine has sealed."""
    plain, term = aligned(monkeypatch, rows=4, cols=16, scrollback=5)
    twins = (plain, term)
    for terminal in twins:
        terminal.feed(LINES[:60])
    first = [terminal.frame.revision for terminal in twins]
    for terminal in twins:
        terminal.feed(LINES[60:90])
    assert attached(term)
    assert term._serial == plain._serial
    for terminal in twins:
        terminal.feed(LINES[90:120])
    assert term.changes_since(first[1]).frame == plain.changes_since(first[0]).frame
    for terminal in twins:
        terminal.feed(LINES[120:150])
    assert term.open_view().frame == plain.open_view().frame
    for terminal in twins:
        terminal.feed(LINES[150:])
    assert term._frame == plain._frame
    # A new observer queues only what is published after it subscribes, so the
    # hub must first account for every publication the engine has already sealed.
    for terminal in twins:
        terminal.feed(LINES[:30])
    watchers = [terminal.observe() for terminal in twins]
    for terminal in twins:
        terminal.feed(LINES[30:60])
    firsts = [next(watcher).revision.serial for watcher in watchers]
    assert firsts[0] == firsts[1]


def record_frame(term: vt.Terminal) -> None:
    """Capture the initial checkpoint by entering the recording context."""
    with term.record() as journal:
        assert journal.complete


GUARDED: dict[str, t.Callable[[vt.Terminal], object]] = {
    "finish": lambda term: term.finish(),
    "reset": lambda term: term.reset(),
    "resize": lambda term: term.resize(rows=4, cols=20),
    "prepare_resize": lambda term: term._prepare_resize(Size(4, 20), None, ...),
    "set_theme": lambda term: term.set_theme(vt.Theme(foreground=(1, 2, 3))),
    "working_frame": lambda term: term.working_frame(),
    "record": record_frame,
    "checkpoint": lambda term: term.checkpoint(),
    "fork": lambda term: term.fork(),
    "notify_process_exit": lambda term: term.notify_process_exit(),
    "expire_sync": lambda term: term.expire_sync(HoldToken(0, 0, 0)),  # not held
    "answer": lambda term: ClipboardRead("c", term._answer).decline(),
}


@pytest.mark.parametrize("operation", GUARDED)
def test_every_operation_that_reads_python_state_takes_it_back_first(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine hands the screen back before an operation reads the grids and pen.

    The open pen and link below live in the engine until then; an operation that read
    Python's own fields first would see an older screen than a plain terminal does.
    """
    twins = aligned(monkeypatch, rows=4, cols=16, scrollback=5)
    for terminal in twins:
        terminal.feed(
            LINES[:90] + b"\x1b[1;31m\x1b]8;;http://example.test\x1b\\open pen"
        )
    plain, term = twins
    assert attached(term) and not attached(plain)
    outcomes = []
    for terminal in twins:
        try:
            GUARDED[operation](terminal)
            outcomes.append(None)
        except RequestExpired as error:
            outcomes.append(type(error))
    assert outcomes[0] == outcomes[1]
    assert not attached(term), "the operation left the engine holding the screen"
    for terminal in twins if operation != "finish" else ():  # it ends the stream
        terminal.feed(b" and more\x1b[0m text\r\nsecond line")
    assert term.frame == plain.frame
    assert term.checkpoint()._data == plain.checkpoint()._data
