"""Rows of an engine frame are lazy handles on immutable native rows.

Each check compares handle rows with a pure-Python twin fed the same bytes. A
handle pins its native row, so a held frame stays readable after the engine moves
on, recycles rows, evicts history or rolls its style table over; packed bytes
exist only once an API needs them.
"""

from __future__ import annotations

import threading
import time
import typing as t
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import libvt as vt
from libvt import _packed
from libvt.frame import Frame, Row, Run
from libvt.style import Style
from tests.test_native_runs import (
    native_terminal,
    packed,
)

DEADLINE = 20.0


def twin(rows: int, cols: int, scrollback: int) -> vt.Terminal:
    """Return a terminal pinned to pure Python."""
    pure = vt.Terminal(rows=rows, cols=cols, config=vt.Config(scrollback=scrollback))
    pure._native = None
    return pure


def read(frame: Frame) -> list[object]:
    """Read lazily first (runs, text, metrics), then the cells, of every row."""
    out: list[object] = []
    for row in (*frame.history, *frame.grid):
        lazy = (
            row.wrapped,
            row.identity,
            row._retained_bytes,
            row.text,
            row.display_text,
            row.used,
            row.text_used,
            row.runs,
        )
        out.append((lazy, row.cells))
    return [out, frame.lines, frame.cursor]


SCROLL = b"".join(
    b"\x1b[3%dmrow %03d \xe4\xb8\xad\x1b[0m\r\n" % (n % 8, n) for n in range(60)
)


def test_held_frames_survive_eviction_recycling_and_rollover() -> None:
    """A frame read late equals the same frame read at once, after eviction."""
    term = native_terminal(rows=4, cols=24, config=vt.Config(scrollback=10))
    pure = twin(4, 24, 10)
    term.feed(SCROLL[:200])
    pure.feed(SCROLL[:200])
    early, early_pure = term.frame, pure.frame
    assert (
        sum(
            isinstance(r, _packed.PackedRow) and r._native is not None
            for r in early.grid
        )
        >= 2
    )
    snapshot = read(early_pure)
    for start in range(200, len(SCROLL), 90):  # history evicts, viewport rows recycle
        term.feed(SCROLL[start : start + 90])
        pure.feed(SCROLL[start : start + 90])
    for n in range(0, 20_000, 700):  # the style table rolls over under a held frame
        burst = b"".join(
            b"\x1b[38;2;%d;%d;%dmx" % (k % 251, k % 241, k % 233)
            for k in range(n, n + 700)
        )
        term.feed(burst + b"\r\n")
        pure.feed(burst + b"\r\n")
    assert read(early) == snapshot == read(early_pure)
    assert read(term.frame) == read(pure.frame)


def test_equality_and_hash_between_handle_rows_and_pure_rows() -> None:
    """A handle row equals and hashes like the pure row of the same cells."""
    term = native_terminal(rows=3, cols=16)
    pure = twin(3, 16, 0)
    data = (
        b"\x1b]8;id=a;http://e.test/\x07link\x1b]8;;\x07 \xe4\xb8\xad "
        b"\x1b[1;31mred\x1b[0m e\xcc\x81\r\nplain"
    )
    term.feed(data)
    pure.feed(data)
    handles = [packed(r) for r in term.frame.grid if packed(r)._native is not None]
    assert handles
    for mine, theirs in zip(term.frame.grid, pure.frame.grid, strict=True):
        plain = Row(tuple(mine.cells), mine.wrapped, mine.identity)
        assert mine == theirs == plain and theirs == mine and plain == mine
        assert hash(mine) == hash(plain) == hash(theirs)
        assert mine != Row(tuple(mine.cells), not mine.wrapped, mine.identity)
    assert type(handles[0]) is type(pure.frame.grid[0]) is _packed.PackedRow


def test_crop_reflow_and_checkpoint_from_handles() -> None:
    """Crops, a reflowing resize and a checkpoint resume read as in pure Python."""
    term = native_terminal(rows=4, cols=12, config=vt.Config(scrollback=20))
    pure = twin(4, 12, 20)
    data = (
        b"alpha \xe4\xb8\xad\xe6\x96\x87 beta gamma delta epsilon\r\n"
        b"\x1b[32mzeta\x1b[0m eta theta\r\n"
    )
    term.feed(data)
    pure.feed(data)
    held, held_pure = term.frame, pure.frame
    region, region_pure = held[0:3, 2:9], held_pure[0:3, 2:9]
    assert region.lines == region_pure.lines and region.grid == region_pure.grid
    assert [r.runs for r in region.grid] == [r.runs for r in region_pure.grid]
    assert held[1, 1:7].display_text == held_pure[1, 1:7].display_text
    for size in ((3, 7), (6, 20), (2, 5)):
        term.resize(rows=size[0], cols=size[1], reflow=True)
        pure.resize(rows=size[0], cols=size[1], reflow=True)
        assert read(term.frame) == read(pure.frame)
    assert read(held) == read(held_pure)
    resumed = vt.Terminal.resume(term.checkpoint())
    assert read(resumed.frame) == read(term.frame)
    pure_resumed = vt.Terminal.resume(pure.checkpoint())
    assert read(pure_resumed.frame) == read(resumed.frame)


def test_native_runs_and_styles_use_the_python_constructors() -> None:
    """The shim must honor the initialization rules of the public value types."""
    term = native_terminal(rows=1, cols=40)
    term.feed(b"\x1b[1;38;5;201mfirst")
    row = packed(term.frame[0])
    assert row._native is not None and row._packed is None
    with (
        patch.object(
            Style, "__init__", autospec=True, side_effect=Style.__init__
        ) as pen,
        patch.object(Run, "__init__", autospec=True, side_effect=Run.__init__) as run,
    ):
        runs = row.runs
    assert pen.called and run.called
    assert runs[0].text == "first" and runs[0].style.bold
    assert row.runs is runs and row._packed is None


def test_overlapping_first_reads_keep_the_same_native_row() -> None:
    """The row factory can yield to a second reader before either row is cached."""
    term = native_terminal(rows=1, cols=40)
    term.feed(b"first")
    frame = term.frame
    factory = _packed.PackedRow._from_native
    gate = threading.Barrier(2, timeout=DEADLINE)

    def make(
        handle: _packed._RowHandle, wrapped: bool, identity: int
    ) -> _packed.PackedRow:
        gate.wait()
        return factory(handle, wrapped, identity)

    with (
        patch.object(_packed.PackedRow, "_from_native", side_effect=make) as wrap,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        left, right = pool.map(lambda f: f.grid[0], (frame, frame))
    assert wrap.call_count == 2
    assert left is right is frame[0]
    assert left.text == "first"


def test_concurrent_readers_of_one_row_and_a_lazy_cache() -> None:
    """Threads reading shared rows while the engine writes agree, by a deadline."""
    term = native_terminal(rows=6, cols=40, config=vt.Config(scrollback=50))
    for n in range(30):
        term.feed(b"\x1b[3%dmline %02d \xe4\xb8\xad\x1b[0m tail\r\n" % (n % 8, n))
    frame = term.frame
    rows = (*frame.history, *frame.grid)
    expected = [(r.text, r.display_text, r.runs, r.cells, r.used) for r in rows]
    fresh = [(r.text, r.display_text, r.runs, r.cells, r.used) for r in twin_rows(term)]
    assert expected == fresh
    deadline = time.monotonic() + DEADLINE
    failures: list[object] = []
    stop = threading.Event()

    def reader(offset: int) -> None:
        try:
            while not stop.is_set() and time.monotonic() < deadline:
                for i in range(len(rows)):
                    r = rows[(i + offset) % len(rows)]
                    got = (r.text, r.display_text, r.runs, r.cells, r.used)
                    if got != expected[(i + offset) % len(rows)]:
                        failures.append(i)
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    def writer() -> None:
        n = 0
        while not stop.is_set() and time.monotonic() < deadline:
            term.feed(b"w %d\r\n" % n)
            term.frame.grid[0].runs  # noqa: B018
            n += 1

    threads = [threading.Thread(target=reader, args=(k * 7,)) for k in range(4)] + [
        threading.Thread(target=writer)
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.3)
    stop.set()
    for thread in threads:
        thread.join(max(0.1, deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads), (
        "reader threads missed the deadline"
    )
    assert not failures, failures


def twin_rows(term: vt.Terminal) -> t.Iterator[Row]:
    """Yield pure rows equal to the engine terminal's rows, rebuilt from their cells."""
    for row in (*term.frame.history, *term.frame.grid):
        yield Row(tuple(row.cells), row.wrapped, row.identity)
