"""The native engine builds ``Row.runs`` from packed columns, equal to pure Python.

Each check compares the engine's runs with the runs of a plain ``Row`` built from the
same public cells via the Python implementation in ``libvt.frame``.
Checks skip when no engine is meant to serve the run (no ``libvt-native``, or
``LIBVT_IMPLEMENTATION=python``) and fail when the engine should have loaded.
"""

from __future__ import annotations

import os
import random
import signal
import typing as t
from collections import abc

import pytest

import libvt as vt
from libvt import _packed
from libvt.frame import Row, Run

TIMEOUT = 60


@pytest.fixture(autouse=True)
def _deadline() -> abc.Iterator[None]:
    """Fail a check that runs past its deadline instead of hanging the suite."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def expire(signum: int, frame: object) -> t.NoReturn:
        msg = f"check exceeded {TIMEOUT}s"
        raise TimeoutError(msg)

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(TIMEOUT)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def native_terminal(
    rows: int = 24, cols: int = 80, config: vt.Config | None = None
) -> vt.Terminal:
    """Build a plain Terminal; skip only when no engine is meant to serve it."""
    from tests.implementation_contract import (
        NO_ENGINE,
        engine_library,
    )

    if os.environ.get("LIBVT_IMPLEMENTATION") == "python":
        pytest.skip("LIBVT_IMPLEMENTATION=python keeps the engine off in this run")
    if engine_library() is None:
        pytest.skip(NO_ENGINE)
    term = vt.Terminal(rows=rows, cols=cols, config=config or vt.Config())
    from libvt.contrib import _native_engine

    assert _native_engine._MODULES, "the engine did not load"
    return term


def counters() -> dict[str, int]:
    """Read the engine's executed row-handle counters."""
    from libvt.contrib import _native_engine

    module = next(iter(_native_engine._MODULES.values()))
    return module.handle_counters()


def packed(row: Row) -> _packed.PackedRow:
    """Narrow a published row to the PackedRow both modes return."""
    assert isinstance(row, _packed.PackedRow)
    return row


def plain_row(row: Row) -> Row:
    """Return a plain Row of the same cells: its ``runs`` is the Python algorithm."""
    return Row(tuple(row.cells), row.wrapped, row.identity)


def all_rows(term: vt.Terminal) -> list[Row]:
    """List the history rows and then the viewport rows of a terminal."""
    frame = term.frame
    return [*frame.history, *(frame[i] for i in range(frame.rows))]


def same_runs(row: Row) -> None:
    """Assert one row's runs, text and display text equal the Python results."""
    expected = plain_row(row).runs
    got = row.runs
    assert got == expected
    assert type(got) is tuple
    assert all(type(run) is Run for run in got)
    assert row.text == plain_row(row).text
    assert row.display_text == plain_row(row).display_text


def check_term(term: vt.Terminal) -> int:
    """Check every row of a terminal and return how many there were."""
    rows = all_rows(term)
    for row in rows:
        same_runs(row)
    return len(rows)


SGR = (
    "0",
    "1",
    "2",
    "3",
    "4",
    "4:3",
    "5",
    "7",
    "8",
    "9",
    "53",
    "31",
    "42",
    "91",
    "100",
    "38;5;200",
    "48;5;17",
    "38;2;10;200;30",
    "48;2;1;2;3",
    "58;2;9;9;9",
    "59",
    "39",
    "49",
)
GLYPHS = (
    "a",
    "b",
    " ",
    "~",
    "\u4e2d",
    "\u6587",
    "e\u0301",
    "\U0001f468\u200d\U0001f469\u200d\U0001f467",
    "\U0001f600",
    "\U0001f1fa\U0001f1f8",
    "\u00e9",
    "\u0e01\u0e33",
    "\ud7a0",
)
CONTROLS = (
    "\r\n",
    "\r",
    "\t",
    "\x1b[2K",
    "\x1b[K",
    "\x1b[1K",
    "\x1b[3C",
    "\x1b[2D",
    "\x1b[2X",
    "\x1b[2@",
    "\x1b[2P",
    "\x1b[2S",
    "\x1b[H",
    "\x1b[2;3H",
    "\x1b[1L",
    "\x1b[1M",
    "\x1b[4b",
    "\x1b]8;;\x07",
    "\x1b]8;id=a;http://example.test/a\x07",
    "\x1b]8;;http://example.test/b\x1b\\",
    "\x1b\x37",
    "\x1b\x38",
    "\x1b[?1049h",
    "\x1b[?1049l",
)


def program(rng: random.Random) -> bytes:
    """Draw a random byte program of glyphs, styles and cursor controls."""
    pieces: list[str] = []
    for _ in range(rng.randrange(1, 60)):
        pick = rng.random()
        if pick < 0.5:
            pieces.append(rng.choice(GLYPHS) * rng.randrange(1, 6))
        elif pick < 0.75:
            pieces.append(f"\x1b[{rng.choice(SGR)}m")
        else:
            pieces.append(rng.choice(CONTROLS))
    return "".join(pieces).encode()


def differential(cases: int, seed: int = 0) -> int:
    """Compare every row of pure and native terminals on random programs."""
    rng = random.Random(seed)
    total = 0
    for _ in range(cases):
        config = vt.Config(scrollback=rng.choice((0, 1, 3, 40)))
        rows, cols = rng.randrange(1, 8), rng.randrange(1, 24)
        data = program(rng)
        pure = vt.Terminal(rows=rows, cols=cols, config=config)
        pure._native = None
        native = vt.Terminal(rows=rows, cols=cols, config=config)
        cut = rng.randrange(len(data) + 1)
        for term in (pure, native):
            term.feed(data[:cut])
            term.feed(data[cut:])
        total += check_term(native)
        total += check_term(pure)
        a, b = pure.frame, native.frame
        assert a.lines == b.lines, data
        assert [r.runs for r in a.history] == [r.runs for r in b.history], data
        assert [a[i].runs for i in range(a.rows)] == [b[i].runs for i in range(b.rows)]
        assert [
            [(c.text, c.style, c.hyperlink, c.width) for c in a[i]]
            for i in range(a.rows)
        ] == [
            [(c.text, c.style, c.hyperlink, c.width) for c in b[i]]
            for i in range(b.rows)
        ]
    return total


def test_viewport_and_history_rows_equal_python() -> None:
    """Viewport and history rows build runs equal to the Python algorithm."""
    term = native_terminal(rows=4, cols=30, config=vt.Config(scrollback=20))
    before = counters()
    term.feed(
        b"".join(
            b"\x1b[3%dmrow %02d\x1b[0m plain \x1b[1;48;2;1;2;3mbold-rgb\x1b[0m\r\n"
            % (n % 8, n)
            for n in range(30)
        )
    )
    frame = term.frame
    assert len(frame.history) > 10
    assert check_term(term) >= 14
    delta = counters()
    assert delta["runs"] - before["runs"] >= 14
    assert delta["made"] > before["made"]


def test_hyperlinks_wide_glyphs_and_zwj_sequences() -> None:
    """Links, wide glyphs, ZWJ sequences and combining marks keep exact runs."""
    term = native_terminal(rows=5, cols=14, config=vt.Config(scrollback=5))
    term.feed(
        (
            "\x1b]8;id=x;http://e.test/a\x07link\x1b]8;;\x07 mid"
            "\x1b]8;;http://e.test/b\x07 \u4e2d\u6587 \x1b]8;;\x07\r\n"
            "\U0001f468\u200d\U0001f469\u200d\U0001f467 \u0e01\u0e33 e\u0301 "
            "\U0001f1fa\U0001f1f8\r\n\u4e2d" + "x" * 13 + "\u6587\r\n"
            "\x1b[1;31m\u4e2d\x1b[0m\x1b[2D\x1b[2@\r\n" + "\r\n" * 3
        ).encode()
    )
    frame = term.frame
    assert frame.history
    rows = all_rows(term)
    assert any(r.runs and any(run.hyperlink for run in r.runs) for r in rows)
    assert any(len(run.text) > 2 for r in rows for run in r.runs)
    check_term(term)


def test_randomized_differential_against_pure_python() -> None:
    """Random programs on pure and native terminals give equal rows."""
    native_terminal()
    cases = int(os.environ.get("LIBVT_RUNS_CASES", "300"))
    assert differential(cases, seed=11) > cases
