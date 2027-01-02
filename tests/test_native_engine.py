"""The optional native engine keeps every published observation exact.

These checks run when the ``libvt-native`` distribution is installed, using the engine
automatic activation finds, or when LIBVT_NATIVE_ENGINE names a built ``_vtengine``
shared object, which takes precedence. With neither the module is skipped, so the
compiler-free suite is unchanged.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Buffer, Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import libvt as vt
from libvt.config import Policy
from libvt.errors import ObservationGap
from libvt.frame import Position
from libvt.observation import Observer, frame_bytes
from libvt.recorder import FlightRecorder
from libvt.style import Style
from libvt.terminal import Boundary
from tests.implementation_contract import (
    NO_ENGINE,
    engine_library,
)

if TYPE_CHECKING:
    from typing import Literal

    from libvt.contrib._native_engine import NativeBinding

LIBRARY = engine_library()
pytestmark = pytest.mark.skipif(LIBRARY is None, reason=NO_ENGINE)

BEGIN, END = b"\x1b[?2026h", b"\x1b[?2026l"


def pair_with(
    strategy: str,
    limits: vt.Limits | None = None,
    policy: Policy | None = None,
    rows: int = 6,
    cols: int = 40,
    scrollback: int = 0,
    **options: object,
) -> tuple[vt.Terminal, vt.Terminal, NativeBinding]:
    """Build a pure and a native terminal with one configuration, and the binding."""
    from libvt.contrib import _native_engine

    assert LIBRARY is not None
    config = vt.Config(
        scrollback=scrollback,
        limits=limits or vt.Limits(),
        policy=policy or Policy(),
        **options,  # ty: ignore[invalid-argument-type]
    )
    pure = vt.Terminal(rows=rows, cols=cols, config=config)
    native = vt.Terminal(rows=rows, cols=cols, config=config)
    pure._native = None
    binding = _native_engine.select(native, LIBRARY, strategy=strategy)
    assert binding is not None
    return pure, native, binding


def pair(
    strategy: str, limits: vt.Limits | None = None
) -> tuple[vt.Terminal, vt.Terminal]:
    """Build a pure terminal and a native terminal with the same configuration."""
    pure, native, _ = pair_with(strategy, limits)
    return pure, native


def pair_aligned(
    strategy: str,
    rows: int,
    cols: int,
    scrollback: int,
    limits: vt.Limits | None = None,
    **options: object,
) -> tuple[vt.Terminal, vt.Terminal, NativeBinding]:
    """Make a pure and a native terminal in one creation order for checkpoints."""
    import itertools

    import libvt.terminal as terminal_module
    from libvt.contrib import _native_engine

    assert LIBRARY is not None
    config = vt.Config(
        scrollback=scrollback,
        limits=limits or vt.Limits(),
        **options,  # ty: ignore[invalid-argument-type]
    )
    terminal_module._IDS = itertools.count(700)
    pure = vt.Terminal(rows=rows, cols=cols, config=config)
    terminal_module._IDS = itertools.count(700)
    native = vt.Terminal(rows=rows, cols=cols, config=config)
    pure._native = None
    binding = _native_engine.select(native, LIBRARY, strategy=strategy)
    assert binding is not None
    return pure, native, binding


def checkpoint_encodings(term: vt.Terminal) -> tuple[bytes, bytes]:
    """Compare portable values and object sharing separately.

    Format two stores equal rows once. Format one distinguishes two equal rows
    from two references to the same row.
    """
    from libvt import recording

    saved = term.checkpoint()
    return saved._data, recording._encode(recording._state(term))


def drain_to_gap(observer: Observer) -> int:
    """Read until the observer reports its gap and return the last revision read."""

    def read_forever() -> None:
        observer.wait_for(lambda _: False, timeout=0.2)

    with pytest.raises(ObservationGap) as gap:
        read_forever()
    return gap.value.last_revision.serial


def cells(
    frame: vt.Frame,
) -> list[tuple[bool, int, list[tuple[str, bool, int, Style]]]]:
    """List every row's wrap, identity and cell values including glyph origins."""
    return [
        (r.wrapped, r.identity, [(c.text, c.written, c._origin, c.style) for c in r])
        for r in frame.grid
    ]


def same(pure: vt.Terminal, native: vt.Terminal) -> None:
    """Assert both terminals publish the same frame, charge and replies."""
    a, b = pure.frame, native.frame
    assert (a.cursor, a.revision.serial, a.scrolled_total) == (
        b.cursor,
        b.revision.serial,
        b.scrolled_total,
    )
    assert cells(a) == cells(b)
    assert a.lines == b.lines == tuple(row.text for row in b.grid)
    assert frame_bytes(a) == frame_bytes(b)
    assert pure.take_replies() == native.take_replies()


@pytest.mark.parametrize(("prefix", "shown"), [("A界", "A界"), ("AB", "AB ")])
def test_history_displays_a_wrap_spacer_once(prefix: str, shown: str) -> None:
    """Reading the row before decoding its cells must preserve its width."""
    pure, native, _ = pair_with("cow", rows=2, cols=3, scrollback=1)
    for term in (pure, native):
        for value in f"{prefix}\x1b[3G日\n".encode():
            term.feed(bytes([value]))
        (row,) = term.frame.history
        assert row.display_text == shown
        assert row.cells[-1].role == "spacer"
        assert row.display_text == shown


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_held_frame_survives_writes_resize_and_eviction(strategy: str) -> None:
    """A frame nobody has read stays exactly as sealed after later output."""
    _, native = pair(strategy)
    native.feed(b"kept\r\nrows")
    held = native.frame
    for n in range(40):
        native.feed(b"overwrite %d\r\n" % n)
    native.resize(rows=3, cols=10)
    native.feed(b"\x1b[2Jwiped")
    assert held.lines[:2] == ("kept", "rows")
    assert held.cursor is not None and held.cursor.position == Position(1, 4)
    assert held.revision.serial < native.frame.revision.serial


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_every_commit_inside_one_read_is_published(strategy: str) -> None:
    """Two synchronized commits in one read reach an observer as two publications."""
    pure, native = pair(strategy)
    read = b"base\r\n" + BEGIN + b"one" + END + b"\r\n" + BEGIN + b"two" + END + b"tail"
    seen = []
    for term in (pure, native):
        with term.observe(capacity=16) as observer:
            term.feed(b"warm")
            term.feed(read)
            frames = []
            while observer._queue:
                frame, size = observer._queue.popleft()
                frames.append((frame.revision.serial, size, frame.lines, frame.cursor))
            seen.append(frames)
    assert seen[0] == seen[1] and len(seen[0]) >= 3


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_observer_gap_counts_and_bytes_match_the_pure_path(strategy: str) -> None:
    """Capacity and byte budgets overflow at the same publication in both modes."""
    outcomes = []
    for term in pair(strategy):
        charge = frame_bytes(term.frame)
        for kwargs in ({"capacity": 2}, {"capacity": 64, "max_bytes": 2 * charge + 1}):
            observer = term.observe(**kwargs)
            for n in range(5):
                term.feed(b"%d" % n)
            outcomes.append((kwargs, drain_to_gap(observer)))
    half = len(outcomes) // 2
    assert outcomes[:half] == outcomes[half:]


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_queued_publication_charges_match_the_pure_path(strategy: str) -> None:
    """Both engines charge a publication for the rows it adds to the one before."""
    pure, native, _ = pair_with(strategy, rows=4, cols=20, scrollback=30)
    observers = [t.observe(capacity=500, max_bytes=10**9) for t in (pure, native)]
    steps: list[bytes | tuple[int, int]] = [
        b"".join(b"line %d\r\n" % n for n in range(45)),
        b"tick\r\n",
        b"two\r\nthree\r\n",
        b"\x1b[?1049hALT\r\nmore",
        b"alt\r\nscreen\r\nscroll\r\nup\r\n",
        b"\x1b[?1049lback\r\n",
        (3, 20),
        b"short\r\nrows\r\n",
        (3, 12),
        b"narrow\r\n",
        b"\x1b[3J",
        b"x\r\n",
        b"y\r\nz\r\n",
        b"\x1bc",
        b"after\r\n",
    ]
    charges: list[list[tuple[int, int]]] = [[], []]
    shared = False
    for step in steps:
        for term, observer, seen in zip(
            (pure, native), observers, charges, strict=True
        ):
            if isinstance(step, bytes):
                term.feed(step)
            else:
                term.resize(rows=step[0], cols=step[1])
            for frame, size in observer._queue:
                seen.append((frame.revision.serial, size))
                shared = shared or size < frame_bytes(frame)
            observer._queue.clear()
            observer._bytes = 0
    assert charges[0] == charges[1]
    assert len(charges[0]) >= len(steps)
    assert shared


@pytest.mark.parametrize("tail", [b"\xe2\x82", b"\x1b[3", b"\x1b]0;ti"])
@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_checkpoint_resumes_across_modes_inside_a_split_sequence(
    strategy: Literal["cow", "copy"], tail: bytes
) -> None:
    """A checkpoint taken mid-sequence resumes in either mode with the same result."""
    from libvt.contrib import accelerator

    assert LIBRARY is not None
    pure, native = pair(strategy, vt.Limits(max_continuation_bytes=64))
    for term in (pure, native):
        term.feed(b"hello " * 10 + tail)
    finish = {
        b"\xe2\x82": b"\xac end\x1b[6n",
        b"\x1b[3": b"1mred\x1b[6n",
        b"\x1b]0;ti": b"tle\x07ok\x1b[6n",
    }[tail]
    results = []
    for term in (pure, native):
        checkpoint = term.checkpoint()
        for mode in ("pure", "native"):
            resumed = vt.Terminal.resume(checkpoint)
            accelerator.select(
                resumed,
                LIBRARY if mode == "native" else None,
                mode="engine",
                strategy=strategy,
            )
            assert (resumed._native is not None) == (mode == "native")
            resumed.feed(finish)
            results.append(
                (cells(resumed.frame), resumed.take_replies(), resumed.frame.title)
            )
    assert all(r == results[0] for r in results)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_session_reads_with_and_without_a_waiter(
    strategy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both Session read paths give the same frames and reach the child's reply."""
    from libvt.contrib import _native_engine
    from libvt.testing import ScriptedTransport

    assert LIBRARY is not None
    binding = _native_engine.admit(LIBRARY, strategy, "strict")
    results = []
    for native in (False, True):
        monkeypatch.setattr(vt.Terminal, "_native", binding if native else None)
        peer = ScriptedTransport()
        with peer.open(rows=6, cols=40, config=vt.Config(scrollback=0)) as process:
            peer.feed(b"warm up line\r\nsecond\r\n")
            ready = process.wait_for("second", timeout=2)
            peer.feed(b"after the wait " * 6 + b"\x1b[6n")
            final = process.wait_for("after the wait", timeout=2)
            assert final.cursor is not None
            row, col = final.cursor.position
            reply = b"\x1b[%d;%dR" % (row + 1, col + 1)
            process.drain(timeout=2)
            assert peer.take_input(len(reply), timeout=2) == reply
            results.append((ready.lines, final.lines, final.cursor, frame_bytes(final)))
    assert results[0] == results[1]
    assert binding is not None and binding.counters()["bytes_applied"] > 0


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_terminal_subclass_keeps_its_class_and_overrides(strategy: str) -> None:
    """The engine never re-classes a subclass; it declines the terminal and says why."""
    from libvt.contrib import _native_engine

    assert LIBRARY is not None

    class Counting(vt.Terminal):
        fed = 0

        def feed(self, data: Buffer, /) -> None:
            self.fed += 1
            super().feed(data)

    term = Counting(rows=4, cols=20, config=vt.Config(scrollback=0))
    binding = _native_engine.select(term, LIBRARY, strategy=strategy)
    assert binding is not None
    for piece in (b"hello", b" world\r\n", b"\x1b[6n", b"tail"):
        term.feed(piece)
    counters = binding.counters()
    assert type(term) is Counting and term.fed == 4
    assert counters["refusals"]["terminal or grid subclass"] >= 1
    assert counters["attaches"] == 0
    assert term.frame.lines[:2] == ("hello world", "tail")


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_reverse_wrap_backspace_lands_on_the_last_column(strategy: str) -> None:
    """BS at column zero of a wrapped row moves to the last column of the row above."""
    seen = []
    for term in pair(strategy):
        term.resize(rows=4, cols=5)
        term.feed(b"\x1b[?45h")
        term.feed(b"abcdefg\r\x08")
        term.feed(b"X")
        frame = term.frame
        seen.append((frame.cursor, cells(frame)))
    assert seen[0] == seen[1]
    assert seen[1][1][0][2][4][0] == "X"


def test_geometry_beyond_the_engine_limit_is_refused_for_that_terminal_only() -> None:
    """A legal 5000-column terminal runs in Python; others still attach."""
    from libvt.contrib import _native_engine

    assert LIBRARY is not None
    binding = _native_engine.admit(LIBRARY, "cow", "strict")
    assert binding is not None
    wide = vt.Terminal(rows=1, cols=5000, config=vt.Config(scrollback=0))
    wide._native = binding
    wide.feed(b"a" * 4000)
    assert wide.frame.lines[0] == "a" * 4000
    small = vt.Terminal(rows=4, cols=20, config=vt.Config(scrollback=0))
    small._native = binding
    small.feed(b"hello\r\n")
    counters = binding.counters()
    assert counters["refusals"]["geometry beyond the engine's row or column limit"] >= 1
    assert counters["attaches"] >= 1 and binding.disabled is None


@pytest.mark.parametrize(
    "call",
    [
        "e.feed(b'a')",
        "e.apply(b'a')",
        "e.seal()",
        "e.drain()",
        "e.latest()",
        "e.state()",
        "e.rows()",
        "e.counters()",
        "e.stop",
        "e.serial",
        "e.digest",
    ],
)
def test_shim_methods_refuse_an_engine_that_was_never_initialised(call: str) -> None:
    """A bare or failed-init Engine raises instead of dereferencing NULL."""
    assert LIBRARY is not None
    code = (
        "import importlib.util as u, sys\n"
        "s = u.spec_from_file_location('_vtengine', sys.argv[1])\n"
        "m = u.module_from_spec(s); s.loader.exec_module(m)\n"
        "e = m.Engine.__new__(m.Engine)\n"
        "try:\n"
        f"    {call}\n"
        "except RuntimeError:\n"
        "    print('refused')\n"
    )
    done = subprocess.run(
        [sys.executable, "-s", "-c", code, LIBRARY],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0 and done.stdout.strip() == "refused", done


SGR_FORMS = [
    b"\x1b[m",
    b"\x1b[0m",
    b"\x1b[1;3;4;5;7;8;9m",
    b"\x1b[21m",
    b"\x1b[24m",
    b"\x1b[22m",
    b"\x1b[23;25;27;28;29m",
    b"\x1b[53m",
    b"\x1b[55m",
    b"\x1b[31m",
    b"\x1b[91;102m",
    b"\x1b[38;5;196m",
    b"\x1b[48;5;7m",
    b"\x1b[38;2;1;2;3m",
    b"\x1b[48;2;255;0;128m",
    b"\x1b[38:2::9:8:7m",
    b"\x1b[38:2:5:9:8:7m",
    b"\x1b[38:5:99m",
    b"\x1b[58:2::1:2:3m",
    b"\x1b[58;5;9m",
    b"\x1b[59m",
    b"\x1b[4:3m",
    b"\x1b[4:9m",
    b"\x1b[4:m",
    b"\x1b[4:1:2m",
    b"\x1b[1:2m",
    b"\x1b[38;2;1;2m",
    b"\x1b[38;2;999;0;0m",
    b"\x1b[38;5m",
    b"\x1b[38m",
    b"\x1b[;;1m",
    b"\x1b[001m",
    b"\x1b[123456789m",
    b"\x1b[39;49m",
]


def style_view(term: vt.Terminal) -> object:
    """Cells with styles, the pen and the charge: what a read can show."""
    frame = term.frame
    term._quiesce_native()  # the pen lives in the engine until Python takes it back
    return cells(frame), term._pen, frame_bytes(frame)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_every_sgr_spelling_maps_to_the_same_style_as_pure(strategy: str) -> None:
    """Colon, semicolon, extended, malformed and reset forms match pure."""
    pure, native, binding = pair_with(strategy, cols=60)
    for form in SGR_FORMS:
        piece = form + b"ab"
        pure.feed(piece)
        native.feed(piece)
        assert style_view(pure) == style_view(native), form
    assert binding.counters()["sgr_applied"] >= len(SGR_FORMS) - 2


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("cap", [1, 7, 4096])
def test_rep_stops_at_exactly_max_repeat(strategy: str, cap: int) -> None:
    """REP writes min(n, max_repeat) copies: under, at and over the cap."""
    limits = vt.Limits(max_repeat=cap)
    pure, native, binding = pair_with(strategy, limits, rows=4, cols=2200)
    for n in (cap - 1, cap, cap + 1, cap + 5000, 2**31 - 1):
        piece = b"\rQ\x1b[%db\x1b[H" % max(n, 0)
        pure.feed(piece)
        native.feed(piece)
        assert style_view(pure) == style_view(native), n
    assert binding.counters()["rep_applied"] >= 4


def test_osc_52_requests_stay_default_deny_and_go_to_python() -> None:
    """A clipboard read or write is never decided natively."""
    pure, native, binding = pair_with("cow")
    stream = (
        b"before\r\n\x1b]52;c;?\x07\x1b]52;c;aGVsbG8=\x1b\\after\x1b[6n\x1b]5522;x\x07"
    )
    for term in (pure, native):
        term.feed(stream)
    assert pure.take_replies() == native.take_replies()
    assert style_view(pure) == style_view(native)
    assert binding.counters()["stops"]["osc_host"] >= 1


@pytest.mark.parametrize("limit", [8])
@pytest.mark.parametrize(
    ("opener", "closer", "family"),
    [(b"]2;", b"\x07", "osc"), (b"Pz", b"\x1b\\", "dcs"), (b"_!", b"\x1b\\", "apc")],
)
def test_string_budgets_apply_at_exact_bytes(
    limit: int, opener: bytes, closer: bytes, family: str
) -> None:
    """A payload of limit-1, limit and limit+1 bytes ends the same way."""
    limits = vt.Limits(max_osc_bytes=limit, max_dcs_bytes=limit, max_apc_bytes=limit)
    for size in (limit - 1, limit, limit + 1):
        outcomes = []
        for native in (False, True):
            pure, nat, _ = pair_with("cow", limits, Policy(strict=True))
            term = nat if native else pure
            payload = (b"x" * size)[:size]
            try:
                term.feed(b"ok\x1b" + opener + payload + closer + b"after")
                outcome: object = "ok"
            except Exception as error:  # noqa: BLE001
                outcome = (type(error).__name__, str(error))
            outcomes.append(
                (outcome, term.frame.lines[0], term.__dict__["_parser"].offset)
            )
        assert outcomes[0] == outcomes[1], (family, size)


def test_concurrent_terminals_each_match_pure() -> None:
    """Several terminals fed from several threads end where their pure twins end."""
    assert LIBRARY is not None
    results = []

    def run(seed: int) -> None:
        pure, native, _ = pair_with("cow", rows=8, cols=30)
        piece = b"".join(
            b"\x1b[%d;%dm%d\x1b[K\x1b[2b\r\n" % (30 + (n + seed) % 8, 40 + n % 8, n)
            for n in range(300)
        )
        for at in range(0, len(piece), 97 + seed):
            pure.feed(piece[at : at + 97 + seed])
            native.feed(piece[at : at + 97 + seed])
        results.append(style_view(pure) == style_view(native))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [True] * 6


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_style_rollover_with_no_visible_change_publishes_nothing(
    strategy: str,
) -> None:
    """Renumbering pens when the style table fills is not a new picture."""
    pure, native, binding = pair_with(strategy, rows=1, cols=12)
    binding._style_cap = 8
    for term in (pure, native):
        for n in range(4):  # pens the row will not use take the low ids
            term.feed(b"\x1b[38;2;%d;1;2m" % (200 + n))
        term.feed(b"\x1b[31mab\x1b[0m")
    for n in range(
        40
    ):  # pen-only reads: each interns a style, and the table rolls over
        for term in (pure, native):
            term.feed(b"\x1b[38;2;%d;1;2m" % (10 + n))
        assert native._serial == pure._serial, n
    assert binding.counters()["styles_rolled"] >= 1
    assert native.frame == pure.frame


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_style_change_after_a_rollover_is_published(strategy: str) -> None:
    """Rows of two style tables are equal only where the styles their pens name are.

    After the table rolls over, the last publication still names pens of the old
    table. Erasing the same cells with another background writes no glyph and leaves
    the cursor where it was, so only the compared styles tell the picture changed.
    """
    pure, native, binding = pair_with(strategy, rows=1, cols=12)
    binding._style_cap = 8
    for term in (pure, native):
        for n in range(4):  # pens the row will not use take the low ids
            term.feed(b"\x1b[38;2;%d;1;2m" % (200 + n))
        term.feed(b"\x1b[41m\x1b[3X\x1b[0m")
    for n in range(40):
        for term in (pure, native):
            term.feed(b"\x1b[38;2;%d;1;2m" % (10 + n))
    assert binding.counters()["styles_rolled"] >= 1
    for term in (pure, native):
        term.feed(b"\x1b[42m\x1b[3X")
    assert native._serial == pure._serial
    assert native.frame == pure.frame
    assert native.frame.grid[0][0].style.bg == pure.frame.grid[0][0].style.bg


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_rows_a_rollover_renumbered_stay_the_rows_the_frame_shows(
    strategy: str,
) -> None:
    """A row renumbered to take new pens is the same row to the host.

    Python shares an unchanged row between the published frame and the viewport, and
    the object graph holds that row once. The engine renumbers a row it shares with a
    snapshot when a rollover moves its pens: the "cow" strategy copies the shared
    block, and "copy" replaces the frozen row it keeps beside the working row. Either
    copy must meet the same Python row, or the graph holds two objects for one
    picture.
    """
    pure, native, binding = pair_aligned(strategy, 3, 6, 8)
    binding._style_cap = 8
    for term in (pure, native):
        term.feed(b"\x1b[31mab\r\n\x1b[32mcd\r\n\x1b[34mef\x1b[0m")
        assert term.frame.grid[0].text.strip() == "ab"
    for n in range(40):  # pen-only reads: no new picture, and the table rolls over
        for term in (pure, native):
            term.feed(b"\x1b[38;2;%d;1;2m" % (10 + n))
    assert binding.counters()["styles_rolled"] >= 1
    assert checkpoint_encodings(pure) == checkpoint_encodings(native)


@pytest.mark.parametrize(
    "policy",
    [
        Policy(track_graphics=False),
        Policy(abort_dispatch_osc=True),
        Policy(allow_notifications=False),
    ],
)
def test_string_policies_decide_the_same_in_both_modes(policy: Policy) -> None:
    """Graphics tracking, aborted OSC dispatch and notifications agree."""
    pure, native, _ = pair_with("cow", policy=policy)
    stream = (
        b"a\x1b_Gi=1,a=q;AAAA\x1b\\b\x1b]2;t\x1b[0mc\x1b]9;note\x07d\x1b]2;u\x1b\\e"
    )
    for term in (pure, native):
        term.feed(stream)
    assert style_view(pure) == style_view(native)
    assert pure.frame.title == native.frame.title


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("phantom", [False, True])
def test_erase_extent_background_and_wrap_flags_match_pure(
    strategy: str, phantom: bool
) -> None:
    """ED, EL and ECH at edges, pending wrap and with a background colour match pure."""
    from libvt.config import Profile, ScreenBehavior

    profile = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=phantom))
    prefill = b"".join(bytes([48 + n]) * 14 + b"\r\n" for n in range(6))
    erases = [(b"J", m) for m in (b"", b"0", b"1", b"2", b"7")]
    erases += [(b"K", m) for m in (b"", b"0", b"1", b"2", b"9")]
    erases += [(b"X", m) for m in (b"", b"1", b"3", b"99")]
    checked = 0
    for final, mode in erases:
        for row in (1, 3, 5):
            for col in (1, 6, 12):
                for tail in (b"", b"x"):  # "x" at column 12 leaves a pending wrap
                    for pen in (b"", b"\x1b[44;1m"):
                        pure, native, _ = pair_with(
                            strategy, rows=5, cols=12, profile=profile
                        )
                        move = b"\x1b[%d;%dH" % (row, col) + (
                            tail if col == 12 else b""
                        )
                        for term in (pure, native):
                            term.feed(prefill)
                            term.feed(pen + move + b"\x1b[" + mode + final)
                        assert style_view(pure) == style_view(native), (
                            final,
                            mode,
                            row,
                            col,
                            tail,
                            pen,
                        )
                        checked += 1
    assert checked > 500


INVALID_UTF8 = [
    b"ab\xc3\xc3\r\nZ",
    b"ab\xc3\r\nZ",
    b"ab\xc3\n\x07Z",
    b"a\xe2\x82\r\nb",
    b"\xf0\x9f\x98x\r\ny",
    b"\xff\xfe\r\nZ",
    b"ab\x80\x81\x1b[31mq",
    b"ab\xc3\x1b[mQ",
    b"ab\xc0\xaf\x1b]2;t\x07z",
    b"\xed\xa0\x80\x08\x08Z",
    b"ab\xe4\xb8\r\nZ",
    b"ab\xc3\xc3\xc3\n\n\rZ",
    b"a\xc3\x08Z\xc3\t.",
    b"\xc3\r\nZ",
    b"ab\xc3\x00\x01Z",
    b"ab\xff\r\nZ",
    b"ab\x80\r\nQ",
]


def invalid_utf8_case(stream: bytes, strategy: str) -> None:
    """Every split of the stream, by feed and by feed_until, matches pure."""
    from libvt.terminal import Boundary

    for cut in range(len(stream) + 1):
        for how in ("feed", "until", "ground", "bytes", "cold"):
            pure, native, _ = pair_with(strategy)
            for term in (pure, native):
                if how != "cold":  # "cold" is the first input the terminal sees
                    term.feed(b"seed ")
                for piece in (stream[:cut], stream[cut:]):
                    if how == "bytes":
                        for at in range(len(piece)):
                            term.feed(piece[at : at + 1])
                    elif how in ("feed", "cold"):
                        term.feed(piece)
                    else:
                        stop = Boundary.SYNC_END | (
                            Boundary.GROUND if how == "ground" else Boundary(0)
                        )
                        at = 0
                        while at < len(piece):
                            step = term.feed_until(piece, offset=at, stop=stop)
                            if step.offset == at:
                                break
                            at = step.offset
            assert style_view(pure) == style_view(native), (stream, cut, how)
            assert pure._parser.offset == native._parser.offset
            assert pure._parser.state == native._parser.state


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("stream", INVALID_UTF8)
def test_invalid_utf8_at_the_handoff_matches_pure(strategy: str, stream: bytes) -> None:
    """A bad byte before a control keeps U+FFFD and the control's effect."""
    invalid_utf8_case(stream, strategy)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_attaching_to_a_rewritten_row_does_not_repeat_it(strategy: str) -> None:
    """Reattaching after a protected erase preserves the published identity."""
    _, term, _ = pair_aligned(strategy, 2, 8, 0)
    term.feed('\x1b[1"q中\x1b[0"q日\r'.encode())
    term.feed(b"\x1b[?2K")
    term.feed(b"\x1b[?1K")
    before = term.frame
    term.feed(b"\x1b")
    assert term.frame.lines == before.lines == ("中", "")
    assert term.frame.revision == before.revision
    assert term.frame[0].identity == before[0].identity


def test_observer_starts_after_the_last_unobserved_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seals just before registration belong to the initial frame."""
    from libvt import observation

    _, term, _ = pair_with("cow")
    term.feed(b"A")
    count = observation._count

    def checked(value: int, name: str, *, positive: bool = False) -> int:
        if name == "capacity":
            term.feed(b"B")
            term.feed(b"C")
        return count(value, name, positive=positive)

    monkeypatch.setattr(observation, "_count", checked)
    with term.observe() as reader:
        assert reader.initial.text == "ABC"
        term.feed(b"D")
        assert reader.wait_for("ABCD", timeout=0).text == "ABCD"


@pytest.mark.parametrize("native", [False, True])
def test_observer_attached_from_another_thread_loses_no_frame(
    native: bool,
    vt_timeout: Callable[[float], float],
) -> None:
    """Race two subscribers with the first write and verify every revision after it."""
    pure, accelerated, _ = pair_with("cow", rows=24, cols=80)
    term = accelerated if native else pure
    start = term.frame.revision.serial
    rounds = 64
    phase = threading.Barrier(3, timeout=vt_timeout(10))

    def read() -> list[tuple[int, ...]]:
        received = []
        for _ in range(rounds):
            phase.wait()
            with term.observe() as observer:
                phase.wait()
                phase.wait()
                serials = [observer.initial.revision.serial]
                while (frame := observer._poll()) is not None:
                    serials.append(frame.revision.serial)
                received.append(tuple(serials))
            phase.wait()
        return received

    with ThreadPoolExecutor(max_workers=2) as readers:
        streams = [readers.submit(read) for _ in range(2)]
        for _ in range(rounds):
            phase.wait()
            term.feed(b"x")
            phase.wait()
            term.feed(b"y")
            term.feed(b"z")
            phase.wait()
            phase.wait()

    # The first write can win the race. Two more are always owed to each
    # observer, so neither a gap nor an empty interval can pass unnoticed.
    for stream in streams:
        observations = stream.result()
        assert len(observations) == rounds
        for i, serials in enumerate(observations):
            before = start + 3 * i
            assert serials[0] in {before, before + 1}
            assert serials == tuple(range(serials[0], before + 4))


def test_restoring_python_from_another_thread_after_the_writer_stops_is_exact() -> None:
    """Restoring Python between feeds from another thread leaves a working terminal."""
    from libvt.contrib import accelerator

    assert LIBRARY is not None
    pure = vt.Terminal(rows=6, cols=40)
    accelerator.select(pure, None)
    term = vt.Terminal(rows=6, cols=40)
    accelerator.select(term, LIBRARY, mode="engine")
    for piece in (b"one\r\n" * 9, b"\x1b[31mtwo\x1b[0m"):
        pure.feed(piece)
        term.feed(piece)
    assert term._native is not None
    worker = threading.Thread(target=lambda: accelerator.select(term, None))
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive() and type(term) is vt.Terminal
    assert term._native is None
    for t_ in (pure, term):
        t_.feed(b"after\r\n")
    assert term.frame.lines == pure.frame.lines


def test_frame_reads_during_attach_and_detach_stay_consistent() -> None:
    """A thread reading term.frame while the writer attaches and detaches is safe."""
    _, native, binding = pair_with("cow", rows=6, cols=40)
    stop = threading.Event()
    failures: list[BaseException] = []

    def reader() -> None:
        try:
            while not stop.is_set():
                frame = native.frame
                if frame.lines != tuple(row.text for row in frame.grid):
                    failures.append(AssertionError("lines differ from rows"))
                    return
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    threads = [threading.Thread(target=reader) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        for n in range(400):
            native.feed(b"line %d\r\n" % n)  # attaches when detached
            native.feed(b"\x1b[c")  # hands back: detaches
            native.take_replies()
    finally:
        stop.set()
        for thread in threads:
            thread.join()
        sys.setswitchinterval(old)
    assert not failures, failures
    counters = binding.counters()
    assert counters["attaches"] > 100 and counters["detaches"] > 100


GROWTH = """
import gc, resource, sys, threading
import libvt as vt
from libvt.contrib import accelerator
lib = sys.argv[1]
def piece(base):
    one = b"\\x1b[38;2;%d;%d;%dmx"
    return b"".join(one % ((i >> 16) & 255, (i >> 8) & 255, i & 255)
                    for i in range(base, base + 4000)) + b"\\r\\n"
def growth(index):
    term = vt.Terminal(rows=10, cols=100, config=vt.Config(scrollback=0))
    accelerator.select(term, lib, mode="engine")
    samples = []
    for round_ in range(4):
        for base in range(0, 400_000, 4000):
            term.feed(piece(base))
        accelerator.select(term, None, mode="engine")
        accelerator.select(term, lib, mode="engine")
        gc.collect()
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        samples.append((rss, len(gc.get_objects())))
    return samples
threads = int(sys.argv[2])
results = []
if threads == 1:
    results.append(growth(0))
else:
    ts = [threading.Thread(target=lambda i=i: results.append(growth(i)))
          for i in range(threads)]
    [t.start() for t in ts]; [t.join() for t in ts]
for samples in results:
    (rss2, obj2), (rss3, obj3) = samples[1], samples[3]
    assert rss3 - rss2 < 6000 * threads, samples  # KiB: bounded after warm-up
    # A leak adds hundreds of thousands of objects a round; threads add noise.
    assert obj3 - obj2 < 6000 * threads, samples
mod = sys.modules["libvt.contrib._native_engine"]
module = next(iter(mod._MODULES.values()))
print("ok", module.global_counters()["live_bytes"])
"""


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.slow  # Stress style storage in a separate interpreter.
def test_style_tables_stay_bounded_across_400k_colors(
    threads: int, tmp_path: Path
) -> None:
    """400k distinct colors, then clear and restore: memory stops growing."""
    assert LIBRARY is not None
    script = tmp_path / "growth.py"
    script.write_text(GROWTH)
    done = subprocess.run(
        [sys.executable, "-s", str(script), LIBRARY, str(threads)],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert done.returncode == 0 and done.stdout.startswith("ok"), done.stderr[-800:]


def served(term: vt.Terminal) -> NativeBinding:
    """Return the binding selected on this terminal."""
    binding = term._native
    assert binding is not None
    return binding


def test_public_selector_serves_exactly_the_terminal_it_is_given() -> None:
    """accelerator.select(..., mode="engine") is per terminal and can be undone."""
    from libvt.contrib import accelerator

    assert LIBRARY is not None
    config = vt.Config(scrollback=0)
    first = vt.Terminal(rows=6, cols=40, config=config)
    second = vt.Terminal(rows=6, cols=40, config=config)
    accelerator.select(first, LIBRARY, mode="engine")
    for term in (first, second):
        term.feed(b"hello \x1b[31mred\x1b[0m\r\n" * 3)
    assert second.__dict__.get("_native") is None
    assert served(first).counters()["bytes_applied"] > 0
    accelerator.select(first, None, mode="engine")
    assert type(first) is vt.Terminal and first.__dict__.get("_native") is None
    first.feed(b"more\r\n")
    second.feed(b"more\r\n")
    assert first.frame.lines == second.frame.lines


def test_resetting_the_counters_keeps_the_live_link_count() -> None:
    """Freeing an older hyperlink cannot make a new count negative."""
    import gc

    _, native, binding = pair_with("cow")
    gc.collect()
    before = binding.counters()["links_live"]
    native.feed(b"\x1b]8;;https://example.test\aTitle\x1b]8;;\a")
    assert binding.counters(reset=True)["links_live"] == before + 1
    assert binding.counters()["links_live"] == before + 1
    del native
    gc.collect()
    assert binding.counters()["links_live"] == before


def test_reselecting_an_engine_uses_the_new_strategy(tmp_path: Path) -> None:
    """The next write uses the replacement even with a live engine and held row."""
    from libvt.contrib import accelerator

    assert LIBRARY is not None
    term = vt.Terminal(rows=3, cols=12)
    accelerator.select(term, LIBRARY, mode="engine", strategy="cow")
    term.feed(b"abc")
    held = term.frame
    first = served(term)
    with pytest.raises(RuntimeError):
        accelerator.select(term, tmp_path / "missing.so", mode="engine")
    assert served(term) is first
    accelerator.select(term, LIBRARY, mode="engine", strategy="copy")
    term.feed(b"xyz")
    assert held.lines[0] == "abc"
    assert term.frame.lines[0] == "abcxyz"
    # Copy freezes all six used columns. Copy-on-write copies only the old three.
    assert served(term).counters()["bytes_copied"] == 6 * 16


@pytest.mark.parametrize("how", ["thread", "context", "task"])
def test_restore_from_another_thread_context_or_task_works(how: str) -> None:
    """Undoing a selection elsewhere leaves a working terminal with no native state."""
    import asyncio
    import contextvars

    from libvt.contrib import accelerator

    assert LIBRARY is not None
    term = vt.Terminal(rows=6, cols=40, config=vt.Config(scrollback=0))
    accelerator.select(term, LIBRARY, mode="engine")
    term.feed(b"abc\x1b[3")  # leaves bytes pending inside the engine

    def undo() -> None:
        accelerator.select(term, None, mode="engine")

    if how == "thread":
        thread = threading.Thread(target=undo)
        thread.start()
        thread.join()
    elif how == "context":
        contextvars.copy_context().run(undo)
    else:

        async def task() -> None:
            await asyncio.create_task(asyncio.sleep(0))
            undo()

        asyncio.run(task())
    assert term.__dict__.get("_native") is None and term._eng is None
    assert "_native_engine" not in term.__dict__
    assert "_native_shape" not in term.__dict__
    term.feed(b"1mQ")
    pure = vt.Terminal(rows=6, cols=40, config=vt.Config(scrollback=0))
    accelerator.select(pure, None)
    pure.feed(b"abc\x1b[31mQ")
    assert cells(term.frame) == cells(pure.frame)


def test_public_selector_rejects_a_bad_mode_and_a_missing_engine(
    tmp_path: Path,
) -> None:
    """A wrong mode is a ValueError; a library that cannot load is a RuntimeError."""
    from libvt.contrib import accelerator

    term = vt.Terminal(rows=4, cols=20, config=vt.Config(scrollback=0))
    with pytest.raises(ValueError, match="mode"):
        accelerator.select(term, None, mode="other")  # ty: ignore[invalid-argument-type]
    with pytest.raises(RuntimeError):
        accelerator.select(term, tmp_path / "missing.so", mode="engine")
    assert term.__dict__.get("_native") is None


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_checkpoint_bytes_are_identical_in_both_modes(
    strategy: Literal["cow", "copy"], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cuts inside CSI, OSC and DCS give the same checkpoint bytes or refusal."""
    import itertools

    import libvt.terminal as terminal_module
    from libvt.contrib import accelerator
    from libvt.errors import CheckpointError

    assert LIBRARY is not None
    config = vt.Config(scrollback=0, limits=vt.Limits(max_continuation_bytes=4096))
    stream = (
        b"plain \x1b[1;38:2::9:8:7mstyled\x1b[0m\r\nline two "
        b"\x1b[2K\x1b[3b\x1b]2;a title\x07"
        b"\x1bPzdcs payload\x1b\\tail\x1b[44m\x1b[1J\x1b[5;3Hq\x1b[3"
    )

    def make(native: bool) -> vt.Terminal:
        # Checkpoint bytes embed the creation order.
        monkeypatch.setattr(terminal_module, "_IDS", itertools.count(500))
        term = vt.Terminal(rows=6, cols=20, config=config)
        accelerator.select(
            term, LIBRARY if native else None, mode="engine", strategy=strategy
        )
        assert (term._native is not None) == native
        return term

    def take(term: vt.Terminal) -> object:
        try:
            return term.checkpoint()._data
        except CheckpointError as error:
            return str(error)

    compared = 0
    for cut in range(1, len(stream)):
        pure, native = make(False), make(True)
        for term in (pure, native):
            term.feed(stream[:cut])
        assert take(pure) == take(native), cut
        compared += 1
        for term in (pure, native):
            term.feed(stream[cut:])
        assert take(pure) == take(native), cut
        compared += 1
    assert compared > 100


# A fuzzer case (seed 10, case 204 of a differential run): a held frame and the
# history hold the same native row, where Python keeps two objects. Steps: feed 0, a
# reflowing resize to 4x24, a frame read, feeds 1 and 2, a frame read, feeds 3 to 5.
HISTORY_SHARING = tuple(
    bytes.fromhex(piece)
    for piece in (
        (
            "303132333435363738393031323334353637383930313233343536373839081b5d383b"
            "3b687474703a2f2f652e746573742f61073031323334353637383908e4b8ade69687e4"
            "b8ade69687e4b8ade696871b5b32227168656c6c6f54686520717569636b2062726f77"
            "6eefbdb1efbdb1efbdb161cc88c3a9c3a91b5b32227165cc8165cc810d0a1b5d383b69"
            "643d313b687474703a2f2f652e746573742f621b5c1b5b33581b5b4b1b5b34396defbd"
            "b1efbdb1efbdb11b5b356e616161616161616161616161616161616161616161616161"
            "61616161616154686520717569636b2062726f776e1b5b34383b353b39396d0d0a0d0a"
            "303132333435363738390d0a0d0a0a1b5d383b69643d313b687474703a2f2f652e7465"
            "73742f621b5c"
        ),
        (
            "1b5b34383b353b3233366d0d0a0d0a1b5d383b69643d313b687474703a2f2f652e7465"
            "73742f621b5c1b284220201b5d383b3b687474703a2f2f652e746573742f61071b5b34"
            "346d1b5b3f366c1b5b30451b5b34383b353b37326d1b5b3f376c0a1b5d383b69643d31"
            "3b687474703a2f2f652e746573742f621b5c1b5b34501b5b312271e4b8ade4b8ad0909"
            "1b5b3134471b5b302271e4b8ade4b8ade4b8ad1b5b34383b353b3232376d1b5b322271"
            "61621b5b3222717a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a1b5b3f37681b5b4b1b5b"
            "3122711b5b3f3435686161616161616161616161616161616161616161616161616161"
            "616161610aed959c1b5b34383b353b39396d78781b5b3122710d0a0d0a1b5d383b3b68"
            "7474703a2f2f652e746573742f"
        ),
        (
            "61071b5b3f366861cc8861cc881b5b3f37686161616161616161616161616161616161"
            "6161616161616161616161616161616161616161616161616161616161616161616161"
            "61616161616161611b5b34383b353b386d0d0a0d0a1b5b3022711b5b32227154686520"
            "717569636b2062726f776e1b5b31401b5b3222711b5b3458"
        ),
        (
            "0968656c6c6f1b5b314b68656c6c6fe4b8ad0d0a0d0a65cc810d0a0d0a1b5d383b3b07"
            "1b5b35651b5b313b3133481b5b314b1b5b322271780a68656c6c6f68656c6c6f1b5d38"
            "3b3b687474703a2f2f652e746573742f610730313233343536373839f09f91a8e2808d"
            "f09f91a9"
        ),
        (
            "f09f91a8e2808df09f91a9f09f91a8e2808df09f91a91b5b302271c2b71b5b35383b32"
            "3b3139393b313b326d1b5d383b3b07781b5b343b3138481b5b4b7808e4b8ade696871b"
            "5b3f32356c1b5b312271"
        ),
        (
            "1b5b35383b323b3233333b313b326d1b5b3f32303236681b5b316de4b8ade69687e4b8"
            "ade69687e4b8ade6968709303132333435363738391b5b33383b323b3233303b313932"
            "3b39376d1b5b33401b381b5b34383b353b3132306d1b5b34346dc3a4cc88cc811b5b35"
            "383b323b3130313b313b326d1b5b312271202065cc8165cc811b5b3222717868656c6c"
            "6fed959ced959c1b5b33383b323b3131373b39373b3131336d0d1b5d383b3b071b5d38"
            "3b3b687474703a2f2f652e746573742f61070c1b5b35383b323b303b313b326d546865"
            "20717569636b2062726f776e1b5b313b34721b5b33383b323b3230353b3133343b3231"
            "326d1b5b33383b323b3230313b39333b37326de4b8ade696872020efbdb1efbdb1081b"
            "5b3f37681b5d383b3b071b5b34383b353b336dc2b71b5b3f37681b5b33383b323b3135"
            "343b3131353b3138336d"
        ),
    )
)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_every_row_copy_counts_the_cell_it_shares(strategy: str) -> None:
    """A Cell shared by row copies is released once per copy, never once too often.

    The shared Cell has a reference count. A copy that did not count it would free the
    Cell under the other copy, and the process would abort; the child process turns
    that into a failed assertion here. Each copy is released in a different order
    (checkpoint, collection, the terminal itself) before the child reports.
    """
    assert LIBRARY is not None
    code = (
        "import gc, sys\n"
        "import libvt as vt\n"
        "from libvt.contrib import accelerator\n"
        "out = []\n"
        "for native in (False, True):\n"
        "    term = vt.Terminal(rows=3, cols=5, config=vt.Config(scrollback=2))\n"
        "    if native:\n"
        "        accelerator.select(\n"
        "            term, sys.argv[1], mode='engine', strategy=sys.argv[2]\n"
        "        )\n"
        "    else:\n"
        "        term._native = None\n"
        "    term.feed('\u6587\U0001f468\u200d'.encode())\n"
        "    held = term.frame\n"
        "    term.feed(b'\\x1b[K')\n"
        "    term.feed(b'\\r\\n' * 5 + '\u6587\U0001f468\u200d'.encode())\n"
        "    out.append(term.frame.lines)\n"
        "    del held, term\n"
        "    gc.collect()\n"
        "print('same' if out[0] == out[1] else 'differ')\n"
    )
    done = subprocess.run(
        [sys.executable, "-s", "-c", code, LIBRARY, strategy],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0 and done.stdout.strip() == "same", done


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_checkpoint_bytes_match_when_a_held_frame_and_history_share_a_row(
    strategy: str,
) -> None:
    """A row in a held frame and in history is one object only where Python shares it.

    Python archives a row into a new object when its columns compress and keeps the
    row itself when they do not. The object graph holds each object once, so its bytes
    follow that sharing, and the engine's row objects must share the same way.
    """
    import itertools

    import libvt.terminal as terminal_module
    from libvt.contrib import accelerator

    assert LIBRARY is not None
    feeds = HISTORY_SHARING

    def run(native: bool) -> tuple[bytes, bytes]:
        terminal_module._IDS = itertools.count(700)
        term = vt.Terminal(rows=6, cols=6, config=vt.Config(scrollback=3))
        if native:
            accelerator.select(term, LIBRARY, mode="engine", strategy=strategy)  # ty: ignore[invalid-argument-type]
        else:
            term._native = None  # pure Python, whatever the process default is
        held = []

        def hold() -> None:
            frame = term.frame
            held.append((frame, [*frame.history, *frame.grid]))  # rows made, and alive

        term.feed(feeds[0])
        term.resize(rows=4, cols=24, reflow=True)
        hold()
        for n, piece in enumerate(feeds[1:], start=1):
            term.feed(piece)
            if n == 2:
                hold()
        return checkpoint_encodings(term)

    assert run(False) == run(True)


def archived(
    frame: vt.Frame,
) -> list[tuple[bool, int, str, list[tuple[str, int, int, Style]]]]:
    """List every archived row with wrap, identity, text and cell origins."""
    return [
        (
            r.wrapped,
            r.identity,
            r.text,
            [(c.text, c.width, c._origin, c.style) for c in r],
        )
        for r in frame.history
    ]


def history_same(pure: vt.Terminal, native: vt.Terminal) -> None:
    """Assert equal archives, evictions, frame charges and viewport pictures."""
    a, b = pure.frame, native.frame
    assert archived(a) == archived(b)
    assert (a.evicted_total, a.scrolled_total) == (b.evicted_total, b.scrolled_total)
    assert frame_bytes(a) == frame_bytes(b)
    assert cells(a) == cells(b)
    assert a.cursor == b.cursor


def scroll_text(count: int, width: int = 30, start: int = 0) -> bytes:
    """Return numbered lines of varying length, each ended by CR LF."""
    return b"".join(
        b"%05d " % n + b"y" * (n % width) + b"\r\n" for n in range(start, start + count)
    )


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    ("scrollback", "cap"),
    [
        (1, None),
        (2, None),
        (50, None),
        (50, 4 * (16 + 17 * 40)),
        (50, 4 * (16 + 17 * 40) + 1),
        (50, 4 * (16 + 17 * 40) - 1),
        (50, 10),
        (3, 0),
    ],
)
def test_history_rows_evictions_and_charge_match_python(
    strategy: str, scrollback: int, cap: int | None
) -> None:
    """Archived rows, the row and byte caps and every publication's charge are exact."""
    limits = vt.Limits() if cap is None else vt.Limits(max_scrollback_bytes=cap)
    pure, native, binding = pair_with(strategy, limits, scrollback=scrollback)
    for n in range(0, 80, 3):
        piece = scroll_text(3, start=n)
        pure.feed(piece)
        native.feed(piece)
        history_same(pure, native)
    assert binding.counters()["hist_pushed"] > 0
    assert type(native) is vt.Terminal  # the same class attached or not
    assert native.__dict__.get("_eng") is not None  # still attached after reads
    pure_ledger = [c for _, c in pure._pubs._charges.items()]
    native_ledger = [c for _, c in native._pubs._charges.items()]
    assert pure_ledger == native_ledger


def mixed_lines(count: int, start: int = 0) -> bytes:
    """Lines of the kinds an archive sees: tabs, colour runs, erases, UTF-8, wraps."""
    out = []
    for n in range(start, start + count):
        kind = (0, 1, 0, 3, 5, 1, 0, 3, 5, 2, 0, 4)[n % 12]
        if kind == 0:
            out.append(b"[%05d] CC\tfile%d.py\tsubsystem/ok\r\n" % (n, n))
        elif kind == 1:
            out.append(b"\x1b[31mred %d\x1b[0m plain \x1b[1;32mgreen\x1b[0m\r\n" % n)
        elif kind == 2:  # more pen runs than a compact row keeps
            out.append(
                b"".join(b"\x1b[%dmx" % (31 + i % 6) for i in range(40))
                + b"\x1b[0m\r\n"
            )
        elif kind == 3:
            out.append(b"short %d\x1b[44m\x1b[K\x1b[0m\r\n" % n)
        elif kind == 4:
            out.append("caf\u00e9 \u4e2d %d\r\n".encode() % n)
        else:
            out.append(b"w" * 95 + b"%d\r\n" % n)
    return b"".join(out)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.slow  # Retain frames across 2,400 lines of scrollback.
def test_frames_the_host_retains_keep_the_archive_compact_and_exact(
    strategy: str,
) -> None:
    """Held frames pin archived rows: stored compactly, each frame reads its own."""
    cols = 60
    pure, native, binding = pair_aligned(strategy, 12, cols, 1200)
    live0 = binding.counters()["live_bytes"]
    held_pure, held_native = [], []
    for n in range(0, 2400, 8):
        piece = mixed_lines(8, start=n)
        pure.feed(piece)
        native.feed(piece)
        frame = native.frame  # the host takes every publication and keeps a few
        if n % 640 == 0:
            held_pure.append(pure.frame)
            held_native.append(frame)
    counters = binding.counters()
    pushed = counters["hist_pushed"]
    assert pushed > 2400
    # The kept frames pin every archived row; full row blocks would take this much.
    full = pushed * (72 + 16 * cols)
    assert counters["live_bytes"] - live0 < full * 0.45
    assert counters.get("hist_compacted", 0) > pushed // 4
    for held, reference in zip(held_native, held_pure, strict=True):
        assert archived(held) == archived(reference)
        assert cells(held) == cells(reference)
        assert held.lines == reference.lines
    history_same(pure, native)
    assert checkpoint_encodings(native) == checkpoint_encodings(pure)


def unique_colours(start: int, count: int) -> bytes:
    """Text in a new truecolour foreground for every character, a line to a row."""
    out = []
    for n in range(start, start + count):
        out.append(b"\x1b[38;2;%d;%d;%dmx" % (n & 255, (n >> 8) & 255, (n * 7) & 255))
        if n % 30 == 29:
            out.append(b"\x1b[0m\r\n")
    return b"".join(out)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.slow  # Drive both engines through 24,000 distinct colors.
def test_a_full_style_table_rolls_over_without_changing_any_frame(
    strategy: str,
) -> None:
    """A full table moves to a fresh one; held frames keep theirs."""
    pure, native, binding = pair_aligned(strategy, 10, 40, 60)
    binding._style_cap = 1500  # the viewport holds up to 400 distinct styles
    live0 = binding.counters()["live_bytes"]
    held_pure, held_native = [], []
    for k in range(0, 24_000, 400):
        piece = unique_colours(k, 400) + (
            b"\x1b[44m\x1b[3;5H\x1b[K\x1b[0m" if k % 1200 == 0 else b""
        )
        pure.feed(piece)
        native.feed(piece)
        if k % 4800 == 0:
            held_pure.append(pure.frame)
            held_native.append(native.frame)
    counters = binding.counters()
    assert counters.get("styles_rolled", 0) >= 10
    assert counters["bytes_handed_back"] == 0
    for held, reference in zip(held_native, held_pure, strict=True):
        assert archived(held) == archived(reference)
        assert cells(held) == cells(reference)
    history_same(pure, native)
    assert checkpoint_encodings(native) == checkpoint_encodings(pure)
    # Tables are bounded by the rows that use them, not by the styles ever seen.
    assert counters["live_bytes"] - live0 < 4_000_000


@pytest.mark.parametrize("partial", [False, True])
def test_restore_immediately_after_attach(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """A restore can adopt the engine before its first read configures modes."""
    from libvt.contrib import accelerator

    _, term, binding = pair_with("cow")
    attach = binding._attach

    def attach_then_restore(owner: vt.Terminal) -> bool:
        assert attach(owner)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(accelerator.select, owner, None).result(timeout=5)
        return True

    monkeypatch.setattr(binding, "_attach", attach_then_restore)
    if partial:
        assert term.feed_until(b"!one", offset=1).offset == 4
    else:
        term.feed(b"one")
    assert term._native is None
    assert "_native_engine_sync" not in vars(term)
    assert term._parser.offset == 3
    assert term.frame.lines[0] == "one"


def _restore_on_engine_access(term: vt.Terminal, *methods: str) -> None:
    """Switch threads when the attached engine is about to serve a read."""
    from libvt.contrib import accelerator

    engine = term._eng
    assert engine is not None

    class RestoreOnRead:
        def __getattr__(self, name: str) -> object:
            if name in methods and term._native is not None:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(accelerator.select, term, None).result(timeout=5)
            return getattr(engine, name)

    vars(term)["_eng"] = RestoreOnRead()


def test_restore_during_feed_text_encoding_lookup() -> None:
    """Adoption can finish while feed_text is looking up the active codec."""
    pure, term = pair("cow")
    for target in (pure, term):
        target.feed(b"abc\x1b[31m")
    _restore_on_engine_access(term, "state")
    for target in (pure, term):
        target.feed_text("界")
    assert term._native is None
    assert term._parser.offset == pure._parser.offset
    assert term._parser.start == pure._parser.start
    same(pure, term)


@pytest.mark.parametrize(("prefix", "tail"), [(b"abc\x1b[", b"31"), (b"\xe7", b"\x95")])
def test_restore_before_a_warm_read_preserves_pending_input(
    prefix: bytes, tail: bytes
) -> None:
    """Adoption replays pending bytes at the offset the engine actually reached."""
    from libvt.errors import CheckpointError

    pure, term = pair("cow", vt.Limits(max_continuation_bytes=2))
    for target in (pure, term):
        if prefix == b"\xe7":
            target.feed(BEGIN)
        target.feed_until(prefix)
    _restore_on_engine_access(term, "feed", "apply")
    for target in (pure, term):
        target.feed(tail)
    assert term._native is None
    assert term._parser.offset == pure._parser.offset
    assert term._parser.start == pure._parser.start
    assert term._dirty == pure._dirty
    if tail == b"31":
        for target in (pure, term):
            with pytest.raises(CheckpointError, match=r"continuation \(4 bytes\)"):
                target.checkpoint()
    else:
        same(pure, term)


def test_restore_during_an_empty_held_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ground step at the buffer end has no bytes to keep the engine busy."""
    from libvt.contrib import _native_engine, accelerator
    from libvt.terminal import Boundary

    pure, term, binding = pair_with("cow")
    for target in (pure, term):
        target.feed(BEGIN)
        target.feed_until(b"x")
    commit = binding.commit

    def restore_then_commit(owner: vt.Terminal, engine: _native_engine._Engine) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(accelerator.select, owner, None).result(timeout=5)
        commit(owner, engine)

    monkeypatch.setattr(binding, "commit", restore_then_commit)
    for target in (pure, term):
        step = target.feed_until(b"!", offset=1, stop=Boundary.GROUND)
        assert step.offset == 1
        target.feed(b"y" + END)
    assert term._native is None
    same(pure, term)


def test_restore_after_selecting_an_observed_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An observer still sees the read when restore removes the native listeners."""
    from libvt.contrib import accelerator

    _, term, binding = pair_with("cow")
    term.feed(b"one")
    feed = binding.feed

    def restore_then_feed(owner: vt.Terminal, raw: bytes) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(accelerator.select, owner, None).result(timeout=5)
        feed(owner, raw)

    monkeypatch.setattr(binding, "feed", restore_then_feed)
    with term.observe() as seen:
        term.feed(b"two")
        assert seen.wait_for_appearance("onetwo", timeout=0).lines[0] == "onetwo"
    assert term._native is None
    assert term._parser.offset == 6


def _restore_before_apply(
    monkeypatch: pytest.MonkeyPatch, binding: NativeBinding
) -> None:
    """Switch to Python on another thread before the engine accepts a byte."""
    from libvt.contrib import accelerator

    run = binding._run

    def restore_then_run(
        owner: vt.Terminal, raw: bytes, *, seal: bool
    ) -> tuple[int, int]:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(accelerator.select, owner, None, mode="engine").result(
                timeout=5
            )
        return run(owner, raw, seal=seal)

    monkeypatch.setattr(binding, "_run", restore_then_run)


@pytest.mark.parametrize("partial", [False, True])
def test_restore_before_native_apply_keeps_each_byte_once(
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    """Restore after prefix selection and before the engine accepts any byte."""
    _, term, binding = pair_with("cow")
    _restore_before_apply(monkeypatch, binding)
    data = b"one" + BEGIN + b"two" + END
    if partial:
        step = term.feed_until(b"!" + data + b"tail", offset=1)
        assert step.offset == 1 + len(data)
    else:
        term.feed(data)
    assert term._native is None
    assert binding.counters()["bytes_applied"] == 0
    assert term._parser.offset == len(data)
    assert term.frame.lines[0] == "onetwo"


def test_restore_while_checking_the_feed_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore can clear the selection while feed_until checks its stop flags."""
    from libvt.contrib import accelerator
    from libvt.terminal import Boundary

    _, term, binding = pair_with("cow")
    term.feed(b"one")
    check = Boundary.__and__

    def restore_then_check(stop: Boundary, flag: Boundary) -> Boundary:
        if flag is Boundary.GROUND:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(accelerator.select, term, None).result(timeout=5)
        return check(stop, flag)

    monkeypatch.setattr(Boundary, "__and__", restore_then_check)
    step = term.feed_until(
        b"!two" + BEGIN + b"held", offset=1, stop=Boundary.SYNC_START
    )
    assert step.offset == 4 + len(BEGIN)
    assert term._native is None
    assert binding.counters()["bytes_applied"] == 3
    assert term._parser.offset == 6 + len(BEGIN)
    assert term.frame.lines[0] == "onetwo"


@pytest.mark.parametrize("boundary", [BEGIN, END])
def test_restore_waits_for_the_bytes_after_a_sync_boundary(
    monkeypatch: pytest.MonkeyPatch, boundary: bytes
) -> None:
    """Publishing a synchronized update can leave bytes in the same read."""
    from libvt.contrib import _native_engine, accelerator

    pure, term, binding = pair_with("cow")
    prefix = b"one" + (BEGIN if boundary == END else b"")
    for target in (pure, term):
        target.feed(prefix)
    apply_mode = binding._mode_token
    handles_sync = hasattr(term._eng, "seal_sync")
    monkeypatch.setattr(_native_engine, "_CLAIM_SECONDS", 0.0)

    def restore_after_mode(
        owner: vt.Terminal, engine: _native_engine._Engine, mode: int, enabled: bool
    ) -> None:
        apply_mode(owner, engine, mode, enabled)
        with ThreadPoolExecutor(max_workers=1) as pool:
            restore = pool.submit(accelerator.select, owner, None)
            with pytest.raises(RuntimeError, match="restore timed out"):
                restore.result(timeout=5)

    monkeypatch.setattr(binding, "_mode_token", restore_after_mode)
    for target in (pure, term):
        target.feed(boundary + b"two")
    if handles_sync:
        assert binding.counters()["bytes_applied"] == len(prefix) + len(boundary) + 3
    accelerator.select(term, None)
    for target in (pure, term):
        target.feed(END)
    assert term.frame.lines[0] == "onetwo"
    same(pure, term)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_restore_on_another_thread_waits_for_the_read_in_flight(
    strategy: str,
    vt_timeout: Callable[[float], float],
) -> None:
    """A read is never cut between its calls by a restore on another thread."""
    from libvt.contrib import accelerator

    pure, native, binding = pair_with(strategy)
    for term in (pure, native):
        term.feed(b"x")  # attach
    assert type(native) is vt.Terminal
    assert native.__dict__.get("_eng") is not None
    apply_token = binding._token
    seen: dict[str, object] = {}

    def token_then_look(term: vt.Terminal, engine: object) -> None:
        entered = threading.Event()

        def restore_target() -> None:
            entered.set()
            accelerator.select(native, None, mode="engine")

        thread = threading.Thread(target=restore_target)
        thread.start()
        assert entered.wait(vt_timeout(10))
        thread.join(0.3)
        seen["thread"] = thread
        seen["waited"] = thread.is_alive()
        apply_token(term, engine)  # ty: ignore[invalid-argument-type]

    binding._token = token_then_look  # ty: ignore[invalid-assignment]
    stream = b"abc\x1b]2;a title\x07def\r\n"
    for term in (pure, native):
        term.feed(stream)
    thread = seen["thread"]
    assert isinstance(thread, threading.Thread)
    thread.join(vt_timeout(10))
    assert seen["waited"] is True
    assert not thread.is_alive()
    assert (
        native.__dict__.get("_eng") is None
        and native.frame.title == pure.frame.title == "a title"
    )
    same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_restore_racing_a_writer_leaves_python_and_loses_no_byte(
    strategy: str,
) -> None:
    """select(term, None) during a feed on another thread loses no byte."""
    from libvt.contrib import accelerator

    chunks = [scroll_text(2, start=n) + b"\x1b]2;t%d\x07" % n for n in range(0, 600, 2)]
    for trial in range(16):
        pure, native, binding = pair_with(strategy, scrollback=50)
        errors: list[BaseException] = []
        midway = threading.Event()

        def write(
            native: vt.Terminal = native,
            midway: threading.Event = midway,
            errors: list[BaseException] = errors,
            at: int = 20 + trial * 7,
        ) -> None:
            try:
                for i, chunk in enumerate(chunks):
                    native.feed(chunk)
                    if i == at:
                        midway.set()
            except BaseException as error:  # noqa: BLE001
                errors.append(error)
                midway.set()

        writer = threading.Thread(target=write)
        writer.start()
        assert midway.wait(30)
        accelerator.select(native, None, mode="engine")
        writer.join(60)
        assert not writer.is_alive()
        assert not errors, errors
        assert type(native) is vt.Terminal
        assert native.__dict__.get("_eng") is None
        assert native.__dict__.get("_native") is None
        for chunk in chunks:
            pure.feed(chunk)
        history_same(pure, native)
        assert native.frame.title == pure.frame.title
        attached = binding.counters()["attaches"]
        for term in (pure, native):
            term.feed(b"tail\r\n")
        assert binding.counters()["attaches"] == attached
        history_same(pure, native)


def publications(term: vt.Terminal, observer: Observer) -> list[object]:
    """Everything an armed Observer was offered, in order."""
    return [
        (
            f.revision.serial,
            f.lines,
            f.cursor,
            f.modes,
            f.input_state,
            size,
            cells(f),
        )
        for f, size in observer._queue
    ]


def protection(term: vt.Terminal) -> list[list[bool]]:
    """List the DECSCA flag of every cell, which `same` does not compare."""
    frame = term.frame
    return [[c.protected for c in row] for row in (*frame.history, *frame.grid)]


REGION_STREAMS = {
    "protection": (
        b'\x1b[1"qAB\x1b[0"qCD\x1b[1"qEF\r\nGH\x1b[0"q'
        + b"x" * 22
        + b"\x1b[1;1H\x1b[?2K\x1b[?0J"
        b'\x1b[2;3H\x1b[?1K\x1b[?1J\x1b[3;1H\x1b[2"q\x1b[1"qZ\x1b7\x1b[0"q\x1b8Y\x1b[?2J'
    ),
    "protected-links": (
        b'\x1b]8;;http://e.test/a\x07\x1b[1"qlink\x1b]8;;\x07\x1b[0"qpl\x1b[1G\x1b[?2K'
        b"\x1b[?0K" + b"w" * 25
    ),
    "region-history": b"\x1b[1;4r" + b"".join(b"line %d\r\n" % n for n in range(12)),
    "region-no-history": b"\x1b[2;4r\x1b[4;1H"
    + b"".join(b"row %d\r\n" % n for n in range(9))
    + b"z" * 25,
    "origin": (
        b"\x1b[3;5r\x1b[?6h\x1b[1;1HA\x1b[9;9HB\x1b[2A\x1b[2d\x1b[6n\x1b[?6l\x1b[1;1HC"
        b"\x1b[?6h\x1b[r\x1b[1;1HD\x1b[?6l\x1b[20B\x1b[3B\n\n"
    ),
    "ansi-modes": (
        b"\x1b[7h\x1b[20hab\ncd\x1b[7l\x1b[1;7h\x1b[4l\x1b[20l\nef\x1b[99h\x1b[hgh"
    ),
    "wrapped-above-region": b"abcdefghijklmn\x1b[2;4r\x1b[4;1H\n\n" + b"w" * 14 + b"\n",
    # a selective erase over wide glyphs is Python's (Grid.erase re-pairs the halves)
    "wide-protected-handback": (
        '\x1b[1"q\u4e2d\u6587\x1b[0"q\u4e2d\x1b[1G\x1b[?2K\x1b[?1K'
        '\x1b[4;9H\x1b[1"q\u4e2d\u6587'
    ).encode(),
    "saved-state": (
        b'\x1b[?6h\x1b[2;5r\x1b[1"q\x1b7\x1b[0"qx\x1b[1;1H\x1b8y'
        b'\x1b[0"q\x1b[s\x1b[1"qz\x1b[u'
    ),
    # the restore changes origin mode, which the host's mode set must see: Python's
    "saved-origin-handback": (
        b'\x1b[?6h\x1b[2;5r\x1b[1"q\x1b7\x1b[?6l\x1b[0"qx\x1b[1;1H\x1b8y\x1b[?6lz'
    ),
}


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("name", sorted(REGION_STREAMS))
@pytest.mark.parametrize("size", [1, 5, 4096])
def test_protection_margins_origin_and_ansi_modes_stay_native_and_match_python(
    strategy: str, name: str, size: int
) -> None:
    """DECSCA, selective erase, DECSTBM, origin and CSI n h/l match Python."""
    pure, native, binding = pair_aligned(strategy, 6, 10, 3)
    stream = REGION_STREAMS[name]
    for at in range(0, len(stream), size):
        for term in (pure, native):
            term.feed(stream[at : at + size])
        same(pure, native)
        history_same(pure, native)
        assert protection(pure) == protection(native)
    counters = binding.counters()
    if not name.endswith("-handback"):
        assert counters["detaches"] == 0
        assert counters["bytes_handed_back"] == 0
    assert pure.checkpoint()._data == native.checkpoint()._data


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("text", ["\u00e9", "\u4e2d", "e\u0301", "A"])
def test_a_pending_wrap_after_a_widening_resize_sets_wrapped_as_python_does(
    strategy: str, text: str
) -> None:
    """Text over a pending wrap that outlived a resize keeps the soft-wrap flags."""
    pure, native, _ = pair_with(strategy, rows=4, cols=10, scrollback=5)
    for term in (pure, native):
        term.feed(b"A" * 10)
        term.resize(rows=4, cols=14, reflow=False)
        term.feed(text.encode())
        term.feed(b"B" * 30 + text.encode() * 3)
    assert [r.wrapped for r in native.frame.grid] == [
        r.wrapped for r in pure.frame.grid
    ]
    same(pure, native)
    history_same(pure, native)


@pytest.mark.parametrize(
    ("limits", "scrollback"),
    [
        (vt.Limits(max_repeat=2**32 + 3), 5),
        (vt.Limits(max_scrollback_bytes=2**64 + 5), 5),
        (vt.Limits(max_grapheme_codepoints=2**64 + 5), 5),
        (vt.Limits(), 2**64 + 5),
    ],
)
def test_limits_wider_than_the_engine_stay_in_python(
    limits: vt.Limits, scrollback: int
) -> None:
    """A limit the engine's integers would wrap is never handed to it."""
    pure, native, binding = pair_with("cow", limits, scrollback=scrollback)
    for term in (pure, native):
        term.feed(scroll_text(30) + b"x\x1b[40b")
    assert native.__dict__.get("_eng") is None
    assert binding.refusals["limits wider than the engine's integers"] >= 1
    same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("severs", [True, False])
@pytest.mark.parametrize(
    "erase",
    [
        b"\x1b[H\x1b[2J",
        b"\x1b[H\x1b[K",
        b"\x1b[H\x1b[1J",
        b"\x1b[H\x1b[3X",
        b"\x1b[2;1H\x1b[2K",
    ],
)
def test_erase_at_the_top_row_unwraps_the_last_archived_row(
    strategy: str, severs: bool, erase: bytes
) -> None:
    """ED, EL and ECH at row zero unwrap the last archived row as Python does."""
    from libvt.config import Profile, ScreenBehavior

    profile = Profile(screen=ScreenBehavior(erase_severs_history_wrap=severs))
    pure, native, binding = pair_with(strategy, scrollback=20, cols=10, profile=profile)
    soft = b"w" * 95  # wraps nine soft-wrapped rows, so history ends on a wrapped row
    for term in (pure, native):
        term.feed(soft)
    held_native = native.frame
    kept = archived(held_native)
    assert any(wrapped for wrapped, *_ in kept)
    for term in (pure, native):
        term.feed(erase)
    history_same(pure, native)
    assert archived(held_native) == kept
    if severs and erase != b"\x1b[2;1H\x1b[2K":
        assert binding.counters()["hist_replaced"] >= 0


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_history_ring_is_bounded_by_its_caps(strategy: str) -> None:
    """Compare live allocations at the same positions in the scrollback ring."""
    _, native, binding = pair_with(strategy, scrollback=100)
    # Each 4,000-row batch ends 160 rows further into a 256-row block.
    # Eight batches revisit all eight offsets, including partially used blocks.
    batches = [scroll_text(4000, start=4000 * n) for n in range(8)]
    for data in batches:
        native.feed(data)
    sizes = []
    for data in batches:
        native.feed(data)
        sizes.append(binding.counters()["live_bytes"])
    for _ in range(3):
        for data, base in zip(batches, sizes, strict=True):
            native.feed(data)
            assert binding.counters()["live_bytes"] <= base * 1.2 + 4096
    assert len(native.frame.history) == 100
    assert binding.counters()["hist_pushed"] > 100


def test_history_is_read_by_threads_while_the_engine_scrolls() -> None:
    """Reader threads see a consistent archive while another thread feeds."""
    _, native, _ = pair_with("cow", scrollback=64)
    stop = threading.Event()
    failures: list[str] = []

    def read() -> None:
        deadline = time.monotonic() + 10
        while not stop.is_set() and time.monotonic() < deadline:
            frame = native.frame
            rows = frame.history
            if (
                len(rows) > 64
                or frame.evicted_total + len(rows) != frame.scrolled_total
            ):
                failures.append("shape")
            ids = [r.identity for r in rows]
            if ids != sorted(ids) or len(set(ids)) != len(ids):
                failures.append("order")

    readers = [threading.Thread(target=read) for _ in range(3)]
    for thread in readers:
        thread.start()
    for n in range(300):
        native.feed(scroll_text(20, start=20 * n))
    stop.set()
    for thread in readers:
        thread.join(timeout=15)
    assert not failures and not any(t.is_alive() for t in readers)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("size", [1, 2, 3, 64])
@pytest.mark.parametrize("budget", [None, 6])
def test_device_status_reports_are_answered_inside_the_engine(
    strategy: str, size: int, budget: int | None
) -> None:
    """CSI 5 n and CSI 6 n queue Python's replies in order and never detach."""
    limits = vt.Limits() if budget is None else vt.Limits(max_reply_bytes=budget)
    pure, native, binding = pair_with(strategy, limits, cols=10)
    wire = (
        b"abc\x1b[6nx"
        + b"w" * 12
        + b"\x1b[06n\x1b[5n\x1b[6;3n\x1b[n\x1b[7n\x1b[?6n\r\n\x1b[6n"
    )
    for at in range(0, len(wire), size):
        piece = wire[at : at + size]
        pure.feed(piece)
        native.feed(piece)
        same(pure, native)
    counters = binding.counters()
    assert (
        counters["csi_finals"].get("n", 0) >= 1
    )  # the shapes Python owns still hand back
    assert counters["bytes_applied"] > 0


TEXTS = {
    "latin": "caf\u00e9 na\u00efve \u00fcber",
    "combining": "e\u0301\u0302\u0303x a\u0308\u0323",
    "cjk": "\u6f22\u5b57\u304b\u306a\uff21\uff22",
    "hangul": "\u1100\u1161\u11a8 \ud55c\uae00 \u1100\u1100\u1161\u1161\u11a8\u11a8",
    "zwj": "\U0001f468\u200d\U0001f469\u200d\U0001f467 \U0001f468\u200dx",
    "vs": "\u2764\ufe0f \u2764\ufe0e \u2764 \u2600\ufe0f\ufe0f \U0001f600\ufe0e",
    "flags": "\U0001f1fa\U0001f1f8\U0001f1ec\U0001f1e7\U0001f1fa x \U0001f1e9",
    "indic": "\u0915\u094d\u0937 \u0915\u094d \u0937\u093f",
    "prepend": "\u0600a \u0600\u0600b \u0600",
    "zero": "a\u200bb\u200c\u200dc \u00ad\u034f",
    "c1": "a\u0085b\u009bc",
    "emoji": "\U0001f44d\U0001f3fb \U0001f3fb \U0001f600\U0001f600",
    "zwj-then-text": (
        "e\u200d\u00e9 \u6f22\u200d\u6f22 a\u200d\U0001f600 "
        "\u00e9\u200d\u1100 x\u200d\u0301y \u00e9\u200d"
    ),
    "widen": "\u00e9\uff9f a\u0301\u3099 \u2764\ufe0f\u2764\ufe0f \u00b7\ufe0f",
    "narrow": "\u231a\ufe0e\U0001f600\ufe0e \u2614\ufe0e \u6f22\ufe0e",
}


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("name", sorted(TEXTS))
@pytest.mark.parametrize("size", [1, 2, 3, 5, 4096])
@pytest.mark.parametrize("mode", [b"", b"\x1b[?2027l"])
def test_text_clusters_and_widths_match_python_at_every_split(
    strategy: str, name: str, size: int, mode: bytes
) -> None:
    """Joins, widths, wraps at the right margin and scalar splits are exact."""
    pure, native, _ = pair_with(strategy, rows=4, cols=7, scrollback=20)
    wire = mode + (TEXTS[name] * 6).encode()
    for at in range(0, len(wire), size):
        piece = wire[at : at + size]
        pure.feed(piece)
        native.feed(piece)
        history_same(pure, native)
    assert pure.take_replies() == native.take_replies()


WIDE_BELOW_REGION = {
    # A wide glyph in the last column of the last row, under a scroll region: nothing
    # scrolls and no row follows, so Grid.put erases the spacer it wrote and clears the
    # row's wrapped flag (two columns).
    "spacer-erased": (3, 2, 0, (b"\x1b[1;2r\x1b[3;3H", "\u4e2d".encode())),
    # The same with three columns: the spacer stays and the row stays wrapped.
    "spacer-kept": (3, 3, 0, (b"\x1b[1;2r\x1b[3;3H", "\u4e2d".encode())),
    # A pending wrap onto the same row cuts a wide glyph whose continuation Python
    # blanks.
    "stale-continuation": (
        5,
        3,
        0,
        (b"\x1b[1;2r\x1b[5;1Hj", "\u4e2d".encode(), "\uff21".encode()),
    ),
    # A narrow glyph in the last column that a variation selector widens wraps onto its
    # own row with a spacer. The engine must hand it over before it blanks the old cell.
    "widened-in-place": (
        3,
        3,
        0,
        (b"\x1b[1;2r\x1b[3;3H", "\u2764".encode(), "\ufe0f".encode()),
    ),
    "generator-901-210": (
        24,
        3,
        20,
        (
            b"\x1b[23;1H\x1b[20;23r\x1b[23;2H\xf0\x9f\x98\x80\n\xe6\x97\xa5",
            b"\x1b[24;4H\xe2\x9d\xa4",
            b"\xef\xb8\x8f",
        ),
    ),
    "generator-801-1567": (
        8,
        2,
        5,
        (
            b"rgTA:!79aZmA",
            b"\x87\xb8\r\n\x1b7\x1b",
            b"\x1b[0;7r\x1b8iKf{",
            b"X](\xef\xbc\xa1",
        ),
    ),
    "generator-808-120": (
        7,
        2,
        2,
        (b"\x1b[0;", b"6r", b"\x1b[", b"7;3H\xed", b"\x95\x9c"),
    ),
    "generator-203-772": (
        9,
        3,
        0,
        (
            b"\x1b[9;3",
            b"Hxxx\x1b7\x1b",
            b"\x1b[2;5r\x1b8\x1b\x1b[1?K",
            b"*",
            b"j\xe2\x9d\xa4\xef\xb8\x8f\xef\xbc\xa1",
        ),
    ),
}


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("name", sorted(WIDE_BELOW_REGION))
def test_a_wide_glyph_below_the_region_lands_on_its_row_as_python_does(
    strategy: str, name: str
) -> None:
    """The row's wrapped flag, its spacer and any continuation it cuts are Python's.

    Below the bottom margin a wrap leaves the cursor on the row it wrapped from, so
    the glyph is written over that row's own cells. The engine hands the glyph to
    Python instead of writing a stale spacer, a stale continuation or a wrapped flag.
    """
    rows, cols, scrollback, chunks = WIDE_BELOW_REGION[name]
    pure, native, _ = pair_aligned(strategy, rows, cols, scrollback)
    for chunk in chunks:
        for term in (pure, native):
            term.feed(chunk)
        same(pure, native)
    assert pure.checkpoint()._data == native.checkpoint()._data


SPLIT_UNDER_HOLD = {
    # Bytes the engine keeps as the start of an unfinished sequence have dispatched no
    # action, so a hold that has seen only those leaves Terminal._dirty clear, as
    # Python does.
    "csi": (2, 5, 0, (b"\x1b8y\x1b[?", b"2026h\x1b[?202")),
    "region-then-csi": (24, 40, 20, (b"\x1b[17;19r", b"\x1b[?2026h\x1b[")),
    "csi-after-text": (4, 6, 0, (b"abc\x1b[?2026h", b"\x1b[?20")),
    "osc": (4, 6, 0, (b"\x1b[?2026h\x1b]0;ti", b"tl")),
    "utf8": (4, 6, 0, (b"\x1b[?2026h\xe4",)),
    "escape": (4, 6, 0, (b"\x1b[?2026h\x1b",)),
    # A sequence that completes under the hold is an action.
    "csi-completed": (4, 6, 0, (b"\x1b[?2026h\x1b[3", b"1m")),
    "region-split-twice": (
        6,
        6,
        3,
        (b"\x1b[1;3r\x1b[?2026h\x1b[", b"2;3r", b"x"),
    ),
}


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("name", sorted(SPLIT_UNDER_HOLD))
def test_checkpoint_bytes_match_when_a_sequence_is_split_inside_a_hold(
    strategy: str, name: str
) -> None:
    """The hold's dirty flag follows dispatched actions, not consumed bytes.

    The checkpoint writes ``Terminal._dirty``. After a read that ended inside an
    escape sequence the engine has consumed bytes but dispatched nothing; Python
    sets the flag only for a sequence that ended.
    """
    rows, cols, scrollback, chunks = SPLIT_UNDER_HOLD[name]
    limits = vt.Limits(max_continuation_bytes=65536)
    pure, native, _ = pair_aligned(strategy, rows, cols, scrollback, limits)
    for chunk in chunks:
        for term in (pure, native):
            term.feed(chunk)
    assert pure.checkpoint()._data == native.checkpoint()._data


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("cut", [1, 2, 3])
def test_a_scalar_cut_by_python_is_finished_natively_and_handed_back_exactly(
    strategy: str, cut: int
) -> None:
    """Python's decoder state moves into the engine at attach and back at adoption."""
    pure, native, binding = pair_with(strategy, rows=3, cols=10)
    glyph = "\U0001f600".encode()
    selected = native._native
    for term in (pure, native):
        native._native = None if term is native else selected  # Python parses this read
        term.feed(b"ab\x1b[?1000h" + glyph[:cut])  # and keeps a partial scalar
    native._native = selected
    attached = binding.attaches
    for term in (pure, native):
        term.feed(glyph[cut:] + b"x")
    assert binding.attaches == attached + 1
    assert "first byte is not native" not in binding.counters()["refusals"]
    same(pure, native)
    for term in (pure, native):
        term.feed(glyph[:cut])
        term.feed(
            b"\x1b[?1000l" + glyph[cut:]
        )  # a hand back while the engine holds a partial scalar
    same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_recording_started_after_the_engine_attached_sees_every_byte(
    strategy: str,
) -> None:
    """record() detaches, a feed may attach again, and the block must still journal."""
    pure, native, _ = pair_with(strategy)
    journals = []
    for term in (pure, native):
        term.feed(b"hello")
        recording = term.record()
        term.feed(b"x")  # attaches the engine between record() and the with block
        with recording:
            term.feed(b"abc")
        journals.append(recording)
    same(pure, native)
    assert len(journals[1]._actions) == len(journals[0]._actions) > 0


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_an_event_handler_set_after_the_engine_attached_gets_every_event(
    strategy: str,
) -> None:
    """A handler set on a live terminal gets every event; the engine never skips it."""
    pure, native, _ = pair_with(strategy)
    seen: list[list[object]] = [[], []]
    for term, sink in zip((pure, native), seen, strict=True):
        term.feed(b"ready\r\n")
        term._on_event = sink.append
        term.feed(b"\x07bell\x07\x1b[2K")
    assert [type(e).__name__ for e in seen[1]] == [type(e).__name__ for e in seen[0]]
    assert seen[0]


def title_same(pure: vt.Terminal, native: vt.Terminal) -> None:
    """Assert equal pictures, charges and replies, and equal titles."""
    same(pure, native)
    assert (pure.frame.title, pure.frame.icon_title) == (
        native.frame.title,
        native.frame.icon_title,
    )


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    "wire",
    [
        b"ab\x1b]2;title\x18cd",
        b"ab\x1b]2;title\x1acd",
        b"ab\x1bPzdata\x1acd\x1b\\ef",
        b"ab\x1b_Gx\x18cd",
        b"ab\x1b[12\x1a3m x",
        b"ab\x1b[12\x183m x",
        b"ab\x1b]0;a\x1b\x1acd",
    ],
)
@pytest.mark.parametrize("size", [1, 3, 64])
def test_can_and_sub_cancel_strings_and_sequences_like_python(
    strategy: str, wire: bytes, size: int
) -> None:
    """Both cancel bytes end an unfinished string or sequence, split anywhere."""
    pure, native, _ = pair_with(strategy)
    for at in range(0, len(wire), size):
        pure.feed(wire[at : at + size])
        native.feed(wire[at : at + size])
        title_same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    "wire",
    [
        b"x" * 10 + b"\x1b[D" + b"Y",
        b"x" * 10 + b"\x1b[2D" + b"Y",
        b"x" * 10 + b"\x1b[1K" + b"Z",
        b"x" * 10 + b"\x1b[1K" + b"\x1b[D" + b"Z",
        b"x" * 10 + b"\x1b[K" + b"Z",
        b"x" * 10 + b"\x1b[X" + b"Z",
        b"x" * 10 + b"\x1b[1J" + b"Z",
        b"x" * 9 + b"\x1b[1K" + b"Z",
        b"x" * 10 + b"\x1b7\r\x1b8Y",
        b"x" * 10 + b"\x1b[s\r\x1b[uY",
        b"x" * 10 + b"\x1b[2dY",
    ],
)
def test_pending_wrap_with_a_phantom_column_matches_python(
    strategy: str, wire: bytes
) -> None:
    """Cursor moves and erase to the cursor honour a pending wrap per the profile."""
    from libvt.config import Profile, ScreenBehavior

    profile = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=True))
    pure, native, _ = pair_with(strategy, rows=3, cols=10, profile=profile)
    for at in range(0, len(wire), 3):
        pure.feed(wire[at : at + 3])
        native.feed(wire[at : at + 3])
        same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_cursor_report_counts_the_phantom_column(strategy: str) -> None:
    """The report counts the extra column even inside an origin region."""
    from libvt.config import Profile, ScreenBehavior

    profile = Profile(screen=ScreenBehavior(pending_wrap_phantom_col=True))
    pure, native, _ = pair_with(strategy, rows=4, cols=4, profile=profile)
    for term in (pure, native):
        term.feed(b"\x1b[2;4r\x1b[?6habcd\x1b[6n")
        assert term.take_replies() == b"\x1b[1;5R"
        term.feed(b"\x1b[2d\x1b[6nX")
        assert term.take_replies() == b"\x1b[2;5R"
        assert term.frame.lines == ("", "abcd", "", "X")


def checkpoint_bytes(term: vt.Terminal) -> bytes:
    """Take the portable checkpoint and return its bytes."""
    return term.checkpoint()._data


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_held_frame_stays_exact_while_the_archive_recycles(strategy: str) -> None:
    """Rows a caller still holds are never reused for later archive rows."""
    pure, native, _ = pair_with(strategy, rows=4, cols=30, scrollback=100)
    held = []
    for n in range(12):
        for term in (pure, native):
            term.feed(scroll_text(300, start=300 * n))
        if n % 3 == 0:
            held.append((pure.frame, native.frame, native.frame.history))
    for term in (pure, native):
        term.feed(scroll_text(3000, start=5000))
    for frame_pure, frame_native, history in held:
        assert cells(frame_pure) == cells(frame_native)
        assert [r.text for r in frame_pure.history] == [r.text for r in history]
        assert [r.text for r in frame_pure.history] == [
            r.text for r in frame_native.history
        ]
    history_same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    "mode", [b"\x1b[?7h", b"\x1b[?25h", b"\x1b[?2004l", b"\x1b[?2004h"]
)
def test_a_title_and_a_mode_in_one_read_publish_the_title(
    strategy: str, mode: bytes
) -> None:
    """A mode token must not clear the metadata a title token left unpublished."""
    pure, native, _ = pair_aligned(strategy, 6, 40, 0)[:3]
    for term in (pure, native):
        term.feed(b"\x1b[?2004h")
    watchers = [pure.observe(capacity=8), native.observe(capacity=8)]
    for term in (pure, native):
        term.feed(b"\x1b]0;t\x07" + mode)
    assert pure.frame.title == native.frame.title == "t"
    assert pure._serial == native._serial
    assert [len(w._queue) for w in watchers] == [1, 1]
    assert checkpoint_bytes(pure) == checkpoint_bytes(native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    "control",
    [
        b"\x1b[6 q",
        b"\x1b]7;file:///work\x07",
        b"\x1b]10;#ff0000\x07",
        b"\x1b]9;4;1;50\x07",
    ],
)
def test_a_mode_keeps_the_metadata_of_a_split_control(
    strategy: str, control: bytes
) -> None:
    """A no-op mode after a hand-back still publishes the preceding change."""
    pure, native, _ = pair_with(strategy, rows=2, cols=4)
    for term in (pure, native):
        term.feed(control[:-1])
        before = term.frame
        with term.observe() as observer:
            term.feed(control[-1:] + b"\x1b[?25h")
            seen = observer.wait_for(
                lambda frame, prior=before: frame != prior, timeout=0
            )
        assert seen == term.frame
        assert term.frame != before
        assert term.frame.revision.serial == before.revision.serial + 1
    assert pure.frame == native.frame
    same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("warm", [True, False])
def test_a_read_that_raised_frees_the_gate_for_a_restore(
    strategy: str,
    warm: bool,
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: Callable[[float], float],
) -> None:
    """An exception in the middle of a read must not leave the engine busy for ever."""
    from libvt.contrib import accelerator

    _, native, binding = pair_with(strategy, rows=4, cols=20)
    if warm:
        native.feed(b"warm\r\n")  # attached before the read that raises

    def boom(*args: object) -> None:
        msg = "token handler failed"
        raise ValueError(msg)

    monkeypatch.setattr(binding, "_token", boom)
    with pytest.raises(ValueError, match="token handler failed"):
        native.feed(b"x\x1b]2;title\x07y")
    monkeypatch.undo()
    errors: list[BaseException] = []

    def restore() -> None:
        try:
            accelerator.select(native, None, mode="engine")
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    worker = threading.Thread(target=restore)
    worker.start()
    worker.join(vt_timeout(20))
    assert not worker.is_alive() and not errors, errors
    assert native.__dict__.get("_eng") is None and type(native) is vt.Terminal


@pytest.mark.parametrize(
    ("recorded", "warm", "entry"),
    [
        (True, True, "feed"),
        (True, True, "feed_until"),
        (True, True, "batches"),
        (False, False, "feed"),  # a warm read without a recorder takes the fast path
        (False, True, "feed_until"),
        (False, True, "batches"),
    ],
)
def test_a_read_interrupted_before_its_seal_frees_the_gate(
    recorded: bool,
    warm: bool,
    entry: str,
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: Callable[[float], float],
) -> None:
    """An interrupt after the engine applied a read must not hold its gate."""
    from libvt.contrib import _native_engine, accelerator

    recorder = FlightRecorder() if recorded else None
    term = vt.Terminal(recorder=recorder)
    assert LIBRARY is not None
    accelerator.select(term, LIBRARY, mode="engine")
    if warm:
        term.feed(b"warm")
    binding = served(term)
    seen = (b"warm" if warm else b"") + b"read"

    def interrupt(*args: object) -> None:
        # Stands in for Ctrl-C or a signal timeout that lands before the seal.
        raise KeyboardInterrupt

    reads: dict[str, Callable[[bytes], object]] = {
        "feed": term.feed,
        "feed_until": term.feed_until,
        "batches": lambda data: list(term._feed_batches(data)),
    }
    with monkeypatch.context() as patch:
        patch.setattr(binding, "commit", interrupt)
        with pytest.raises(KeyboardInterrupt):
            reads[entry](b"read")
    assert binding.counters()["bytes_applied"] == len(seen)  # the engine took the read
    monkeypatch.setattr(_native_engine, "_CLAIM_SECONDS", 0.3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(accelerator.select, term, None).result(timeout=vt_timeout(10))
    assert term.__dict__.get("_eng") is None and term._native is None
    term.feed(b"!")
    assert term.frame.lines[0] == (seen + b"!").decode()
    assert recorder is None or recorder.tail() == seen + b"!"


@pytest.mark.parametrize("exit_kind", ["throw", "close"])
def test_paused_batch_throw_does_not_abandon_a_later_read(
    exit_kind: Literal["throw", "close"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Throwing into or closing a paused read must not call _abandon_input."""
    from libvt.contrib import accelerator

    term = vt.Terminal()
    assert LIBRARY is not None
    accelerator.select(term, LIBRARY, mode="engine")
    calls: list[str] = []
    abandon = term._abandon_input

    def record() -> None:
        calls.append("abandon")
        abandon()

    monkeypatch.setattr(term, "_abandon_input", record)
    batches = term._feed_batches(BEGIN + b"one" + END + b"two")
    assert isinstance(batches, Generator)
    next(batches)
    assert term.frame.lines[0] == "one"
    if exit_kind == "throw":
        with pytest.raises(KeyboardInterrupt):
            batches.throw(KeyboardInterrupt)
    else:
        batches.close()
    assert calls == []


def test_resumed_batch_interrupt_frees_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: Callable[[float], float],
) -> None:
    """An interrupt after resuming from yield must still release the gate."""
    from libvt.contrib import _native_engine, accelerator

    term = vt.Terminal()
    assert LIBRARY is not None
    accelerator.select(term, LIBRARY, mode="engine")
    term.feed(b"warm\r\n")
    binding = served(term)
    calls: list[str] = []
    abandon = term._abandon_input

    def record() -> None:
        calls.append("abandon")
        abandon()

    def interrupt(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(term, "_abandon_input", record)
    batches = term._feed_batches(BEGIN + b"one" + END + b"x" * 2048)
    assert isinstance(batches, Generator)
    next(batches)
    assert term.frame.lines[1] == "one"
    with monkeypatch.context() as patch:
        patch.setattr(binding, "commit", interrupt)
        with pytest.raises(KeyboardInterrupt):
            next(batches)
    assert calls == ["abandon"]
    assert binding.counters()["bytes_applied"] >= len(b"warm\r\n") + 2048
    monkeypatch.setattr(_native_engine, "_CLAIM_SECONDS", 0.3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(accelerator.select, term, None).result(timeout=vt_timeout(10))
    assert term.__dict__.get("_eng") is None and term._native is None


def test_the_claim_waits_on_a_clock_and_a_failed_restore_keeps_the_engine(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: Callable[[float], float],
) -> None:
    """claim() gives up after its seconds; a failed restore changes nothing."""
    import time

    from libvt.contrib import _native_engine, accelerator

    pure, native, binding = pair_with("cow", rows=4, cols=20)
    for term in (pure, native):
        term.feed(b"warm\r\n")
    engine = native.__dict__["_eng"]
    assert (
        engine.feed(b"\x1b]2;t\x07") < 0
    )  # stops at a token: the read stays in flight
    monkeypatch.setattr(_native_engine, "_CLAIM_SECONDS", 0.3)
    result: list[BaseException] = []
    started = time.monotonic()

    def restore() -> None:
        try:
            accelerator.select(native, None, mode="engine")
        except BaseException as error:  # noqa: BLE001
            result.append(error)

    worker = threading.Thread(target=restore)
    worker.start()
    worker.join(vt_timeout(10))
    waited = time.monotonic() - started
    assert not worker.is_alive()
    assert len(result) == 1 and isinstance(result[0], RuntimeError), result
    # Upper bound stays below the 5.0 s default so a broken _CLAIM_SECONDS fails.
    assert 0.25 <= waited < 4.5
    # Nothing was adopted: the engine, the selection and the next read are still there.
    assert native.__dict__["_eng"] is engine and native.__dict__["_native"] is binding
    binding._token(native, engine)  # the host finishes the token, as the read would
    engine.seal()
    for term in (pure, native):
        term.feed(b"after\r\n")
    assert native.__dict__.get("_eng") is not None
    assert [r for r in native.frame.lines if r.strip()] == [
        r for r in pure.frame.lines if r.strip()
    ]


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_history_only_change_by_python_still_publishes_when_the_engine_finishes(
    strategy: str,
) -> None:
    """The baseline names the archive: a blank row scrolled by Python is a change."""
    pure, native, _ = pair_with(strategy, rows=3, cols=20, scrollback=10)
    for term in (pure, native):
        term.feed(b"\x1b[3;1H")  # cursor on the bottom row of a blank screen
    before = pure._serial
    assert before == native._serial
    for term in (pure, native):
        # Index is Python's: one blank row goes into history; the engine does the rest.
        term.feed(b"\x1bD" + b"\x1b[m" * 100)
    assert pure._serial == before + 1 == native._serial
    assert len(pure.frame.history) == len(native.frame.history) == 1
    same(pure, native)


_REFUSED_LOAD = """
import gc, os, sys
import libvt as vt
from libvt.contrib import _native_engine

term = vt.Terminal(rows=4, cols=20)
term.feed(b"\\x1b[31;42mrow\\r\\nrow2\\r\\nrow3")
lib, strategy = os.environ["LIBVT_NATIVE_ENGINE"], sys.argv[1]
binding = _native_engine.select(term, lib, strategy=strategy)
# The pen's bg-only style no longer fits once the rows are loaded.
binding._style_cap = 1
lines = [term._g.lines[y] for y in range(4)]
before = [sys.getrefcount(r) for r in lines]
# Attach: the load refuses after the engine took the row references.
term.feed(b"\\x1b[H")
assert binding.refusals["style table is full"] == 1
term.__dict__.pop("_native_engines")  # the engine releases what it owns
gc.collect()
after = [sys.getrefcount(r) for r in lines]
assert after == before, "a row reference was released twice"
"""


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_a_load_refused_for_the_pen_style_releases_each_row_reference_once(
    strategy: str,
) -> None:
    """vtp_load hands the host's row references back when it fails with VTP_ERR_STYLE.

    The shim releases them on that status, but the engine already owned them once the
    rows were installed. The second release freed live PackedRows, and the collector
    later crashed on a dangling list item. A subprocess keeps a regression from taking
    the suite down.
    """
    done = subprocess.run(
        [sys.executable, "-s", "-c", _REFUSED_LOAD, strategy],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={
            **os.environ,
            "LIBVT_IMPLEMENTATION": "python",
            "LIBVT_NATIVE_ENGINE": str(LIBRARY),
        },
    )
    assert done.returncode == 0, (done.returncode, done.stderr[-400:])


def test_engine_load_validates_inputs_and_preserves_state_on_failure() -> None:
    """Engine.load, load_history and baseline guard mutated inputs and retain styles."""
    import importlib.util
    import struct

    from libvt.contrib import _native_engine

    assert LIBRARY is not None
    _native_engine.admit(LIBRARY, "cow", "strict")
    spec = importlib.util.spec_from_file_location("_vtengine", LIBRARY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class ShrinkingBuffer:
        def __init__(self, owner: list[object]) -> None:
            self.owner = owner

        def __buffer__(self, flags: int) -> memoryview:
            del flags
            self.owner.clear()
            return memoryview(b"\x00" * 32)

    class DynamicLink:
        def __init__(self) -> None:
            self.calls = 0

        @property
        def uri(self) -> str:
            self.calls += 1
            return f"https://example.test/{self.calls}/" + ("x" * 40)

        @property
        def id(self) -> str:
            return f"id-{self.calls}-" + ("y" * 24)

    eng = mod.Engine(2, 2)
    rows: list[object] = []
    rows.extend([ShrinkingBuffer(rows), b"\x00" * 32])
    eng.load(
        rows,
        [False, False],
        [1, 2],
        [None, None],
        (0, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
        b"\x00\x00",
        0,
        0,
        (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
        [None, None],
        (0, 0, 0, 0),
        [None, None],
        [50, 50],
    )
    assert eng.feed(b"\x1b[31mhi") == 0

    # Pin dynamic link strings while C copies them across load/saved_load/set_link.
    link = DynamicLink()
    link_row = bytearray(32)
    struct.pack_into("<IIq", link_row, 0, 1 << 25, 0, 0)
    uri_len = len(f"https://example.test/{link.calls + 1}/" + ("x" * 40))
    id_len = len(f"id-{link.calls + 1}-" + ("y" * 24))
    ext = [[(0, "a", 0, True, False, 1, (0, 0, 0, 0), None, link)], None]
    eng.load(
        [bytes(link_row), b"\x00" * 32],
        [False, False],
        [3, 4],
        [None, None],
        (0, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
        b"\x00\x00",
        0,
        0,
        (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
        [None, None],
        (0, 0, 0, 0),
        ext,
        [48 + 1 + 1 + uri_len + id_len, 50],
    )
    eng.saved_load(True, 0, 0, False, False, (0, 0, 0, 0), DynamicLink())
    eng.set_link(DynamicLink())
    eng.set_link(None)

    # Bad container shapes or failed validation preserve the loaded style table.
    with pytest.raises(TypeError):
        eng.load(
            ("not", "a-list"),
            [False, False],
            [1, 2],
            [None, None],
            (0, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
            b"\x00\x00",
            0,
            0,
            (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
            [None, None],
            (0, 0, 0, 0),
            [None, None],
            [50, 50],
        )
    with pytest.raises(ValueError, match="load failed"):
        eng.load(
            [b"\x00" * 32, b"\x00" * 32],
            [False, False],
            [1, 2],
            [None, None],
            (99, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
            b"\x00\x00",
            0,
            0,
            (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
            [None, None],
            (0, 0, 0, 0),
            [None, None],
            [50, 50],
        )
    with pytest.raises(ValueError, match="row"):
        eng.load(
            [b"\x00" * 32, b"\x00" * 32],
            [False, False],
            [1, 2],
            [None, None],
            (0, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
            b"\x00\x00",
            0,
            0,
            (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
            [None, None],
            (0, 0, 0, 0),
            [None, None],
            [999, 50],
        )
    assert eng.feed(b"\x1b[32mok") == 0
    assert eng.drain()[0] >= 1

    # Overflowing row index in baseline cannot wrap into row 0.
    with pytest.raises(OverflowError):
        eng.baseline(
            [1 << 32],
            [b"\x00" * 32],
            [False],
            [1],
            [None],
            [50],
            [None],
            (0, 0, False, 0),
            True,
            False,
        )
    with pytest.raises(TypeError):
        eng.load_history(("bad",), [False], [1], [None], [None], [50], [None])
    # Non-tuple pen_key raises TypeError cleanly (not SystemError).
    with pytest.raises(TypeError):
        eng.load(
            [b"\x00" * 32, b"\x00" * 32],
            [False, False],
            [1, 2],
            [None, None],
            (0, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
            b"\x00\x00",
            0,
            0,
            (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
            [None, None],
            123,
            [None, None],
            [50, 50],
        )

    # Clearing row extensions and re-entering the engine inside a __buffer__ callback
    # neither causes use-after-free nor deadlocks on ENGINE_LOCK.
    sentinel_cell = object()
    dyn = DynamicLink()
    ext_row_bytes = bytearray(32)
    struct.pack_into("<IIq", ext_row_bytes, 0, 1 << 25, 0, 0)
    ext_charge = 48 + 1 + 1 + uri_len + id_len
    ext_rows: list[list[tuple[object, ...]] | None] = [
        [(0, "a", 0, True, False, 1, (0, 0, 0, 0), sentinel_cell, dyn)],
        None,
    ]

    class ClearingReentrantBuffer:
        def __init__(self, payload: bytes) -> None:
            self._payload = bytearray(payload)

        def __buffer__(self, flags: int) -> memoryview:
            ext_rows.clear()
            _ = eng.drain()
            return memoryview(self._payload)

    eng.load(
        [bytes(ext_row_bytes), ClearingReentrantBuffer(b"\x00" * 32)],
        [False, False],
        [5, 6],
        [None, None],
        (0, 0, False, 0, 0, -1, 0, 0, 0, 0, 0),
        b"\x00\x00",
        0,
        0,
        (1024, 1024, 1024, 1024, 10, 1024, 32, 0),
        [None, None],
        (0, 0, 0, 0),
        ext_rows,
        [ext_charge, 50],
    )
    ext_rows_base: list[list[tuple[object, ...]] | None] = [
        [(0, "b", 0, True, False, 1, (0, 0, 0, 0), object(), DynamicLink())],
    ]

    class ReentrantBaselineBuffer:
        def __init__(self, payload: bytes) -> None:
            self._payload = bytearray(payload)

        def __buffer__(self, flags: int) -> memoryview:
            ext_rows_base.clear()
            _ = eng.drain()
            return memoryview(self._payload)

    eng.baseline(
        [0],
        [ReentrantBaselineBuffer(bytes(ext_row_bytes))],
        [False],
        [7],
        [None],
        [ext_charge],
        ext_rows_base,
        (0, 0, False, 0),
        True,
        False,
    )
    eng.load_history(
        [ReentrantBaselineBuffer(b"\x00" * 32)],
        [False],
        [8],
        [None],
        [None],
        [50],
        [None],
    )


def test_native_and_python_frames_support_ansi_mode_membership() -> None:
    """Native-backed and pure-Python frames both expose AnsiMode via ModeSet."""
    from libvt.modes import AnsiMode, DecMode, ModeSet

    pure, native = pair("cow")
    for term in (pure, native):
        term.feed(b"\x1b[4hhello")
        assert isinstance(term.frame.modes, ModeSet)
        assert AnsiMode.INSERT in term.frame.modes
        assert 4 not in term.frame.modes
        assert DecMode.AUTOWRAP in term.frame.modes
    same(pure, native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("tmux_ver", ["3.8a", "master"])
def test_tmux_profile_admits_native_and_matches_handbacks(
    strategy: str, tmux_ver: str
) -> None:
    """Tmux profiles run ordinary sequences in C and match Python on hand-backs."""
    from libvt.contrib import tmux

    prof = tmux.profile(tmux_ver)
    pure, native, binding = pair_aligned(strategy, 4, 16, 20, profile=prof)
    payload = b"\x1b[32mhello tmux!\x1b[0m\r\nline2\x1b[2;4H" * 6
    payload = payload[:220]
    for term in (pure, native):
        term.feed(payload)
    same(pure, native)
    counters = binding.counters()
    assert counters["bytes_applied"] == len(payload)
    assert counters["detaches"] == 0

    edge_sequences = (
        b"row1\r\nrow2\r\n\x1b[1;1H\x1b[0J",
        b"rowA\r\nrowB\r\n\x1b[2;2H\x1b[0J",
        b"primary\r\nline2\x1b[2J",
        b"X" * 16 + b"\x1b[0J",
        b"\x1b[2;3H\x1b[3aY\x1b[2eZ",
        b"\x1b[1;14HA\x1b[6b",
        b"\x1b[?1049halt1\r\nalt2\x1b[2J\x1b[?1049l",
    )
    for seq in edge_sequences:
        for term in (pure, native):
            term.feed(seq)
        same(pure, native)
    assert checkpoint_encodings(pure) == checkpoint_encodings(native)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_short_mixed_control_reads_cooldown_avoids_attach_thrashing(
    strategy: str,
) -> None:
    """Repeated short reads mixing text with handed-back controls avoid thrashing."""
    pure, native, binding = pair_with(strategy, rows=6, cols=40)
    for i in range(200):
        chunk = f"row-{i:03d}\x1b[1L".encode()
        pure.feed(chunk)
        native.feed(chunk)
    same(pure, native)
    counters = binding.counters()
    assert counters["attaches"] <= 10
    assert counters["refusals"]["short read during hand-back cooldown"] > 0


@pytest.mark.parametrize(
    "chunk", [b"x\x1b[1Lok", b"\x1b[3;1H\x1b[1L" + b"x" * 48 + b"\r\n"]
)
def test_short_recorded_reads_after_a_native_prefix(chunk: bytes) -> None:
    """A warm engine still charges for reattaching after a line edit."""
    from libvt.contrib import accelerator

    recorder = FlightRecorder(max_bytes=64)
    pure = vt.Terminal(rows=24, cols=80)
    native = vt.Terminal(rows=24, cols=80, recorder=recorder)
    assert LIBRARY is not None
    accelerator.select(pure, None)
    accelerator.select(native, LIBRARY)
    for term in (pure, native):
        term.feed(b"hello")
    binding = served(native)
    assert binding.counters()["bytes_applied"] == 5
    for _ in range(128):
        pure.feed(chunk)
        native.feed(chunk)
    same(pure, native)
    assert binding.counters()["attaches"] <= 6
    assert recorder.total_bytes == 5 + 128 * len(chunk)
    assert recorder.tail() == (chunk * 128)[-64:]


def test_unhashable_terminal_subclass_skips_cooldown_cleanly() -> None:
    """An unhashable Terminal subclass is refused without TypeError in actions()."""
    from libvt.contrib import _native_engine

    class UnhashableTerminal(vt.Terminal):
        def __eq__(self, other: object) -> bool:
            return self is other

    assert LIBRARY is not None
    binding = _native_engine.admit(LIBRARY, "cow", "strict")
    assert binding is not None
    term = UnhashableTerminal(rows=4, cols=20)
    term._native = binding
    term.feed(b"subclass\r\nok")
    assert term.frame.lines[:2] == ("subclass", "ok")
    assert binding.counters()["refusals"]["terminal or grid subclass"] >= 1


def test_default_fixture_records_native_input_once(
    vt_terminal: vt.Terminal,
    vt_recorder: FlightRecorder,
    pytestconfig: pytest.Config,
) -> None:
    """Keep the raw tail across attachment, later reads and a partial step."""
    from libvt.contrib import accelerator

    assert LIBRARY is not None
    accelerator.select(vt_terminal, LIBRARY, mode="engine")
    binding = served(vt_terminal)
    vt_terminal.feed(b"one")
    vt_terminal.feed(b"two")
    step = vt_terminal.feed_until(
        b"!three" + BEGIN + b"held", offset=1, stop=Boundary.SYNC_START
    )
    assert step.offset == 6 + len(BEGIN)
    assert vt_recorder.tail() == b"onetwothree" + BEGIN
    assert vt_recorder.total_bytes == 11 + len(BEGIN)
    expected = 0 if pytestconfig.getoption("--vt-replay-dir") else 11
    assert binding.counters()["bytes_applied"] == expected


@pytest.mark.parametrize(
    "kind", ["subclass", "instance", "class", "buffer", "descriptor", "resize"]
)
def test_custom_flight_recorder_stays_in_python(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """A customized recorder can run user code and must keep Python dispatch."""
    from libvt.contrib import accelerator

    class Custom(FlightRecorder):
        pass

    recorder = Custom() if kind == "subclass" else FlightRecorder()
    term = vt.Terminal(recorder=recorder)
    assert LIBRARY is not None
    accelerator.select(term, LIBRARY, mode="engine")
    term.feed(b"start")
    binding = served(term)
    expected = 0 if kind == "subclass" else 5
    assert binding.counters()["bytes_applied"] == expected
    original = recorder.on_feed

    def record(data: memoryview) -> None:
        assert term._eng is None
        original(data)

    class Hook:
        def __get__(
            self, instance: FlightRecorder | None, owner: type[FlightRecorder]
        ) -> Callable[[memoryview], None]:
            assert instance is recorder
            return record

    class Input:
        def __buffer__(self, flags: int) -> memoryview:
            monkeypatch.setattr(recorder, "on_feed", record)
            return memoryview(b"first")

    if kind == "instance":
        monkeypatch.setattr(recorder, "on_feed", record)
    elif kind == "class":
        monkeypatch.setattr(FlightRecorder, "on_feed", staticmethod(record))
    elif kind == "descriptor":
        monkeypatch.setattr(FlightRecorder, "on_feed", Hook())
    elif kind == "resize":
        monkeypatch.setattr(recorder, "on_resize", recorder.on_resize)

    term.feed(Input() if kind == "buffer" else b"first")
    term.feed_until(b"next")
    assert recorder.tail() == b"startfirstnext"
    assert binding.counters()["bytes_applied"] == expected


@pytest.mark.parametrize("partial", [False, True])
def test_restore_before_native_apply_keeps_one_raw_read(
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    """Restore Python between prefix selection and applying a recorded read."""
    from libvt.contrib import accelerator

    recorder = FlightRecorder()
    term = vt.Terminal(recorder=recorder)
    assert LIBRARY is not None
    accelerator.select(term, LIBRARY, mode="engine")
    term.feed(b"before")
    binding = served(term)
    assert binding.counters()["bytes_applied"] == 6
    _restore_before_apply(monkeypatch, binding)
    expected = b"beforeafter"
    with term.observe() as seen:
        if partial:
            step = term.feed_until(
                b"!after" + BEGIN + b"suffix", offset=1, stop=Boundary.SYNC_START
            )
            assert step.offset == 6 + len(BEGIN)
            expected += BEGIN
        else:
            term.feed(b"after")
        assert (
            seen.wait_for_appearance("beforeafter", timeout=0).lines[0] == "beforeafter"
        )
    assert term._native is None
    assert term.frame.lines[0] == "beforeafter"
    assert recorder.total_bytes == len(expected)
    assert recorder.tail() == expected


def test_restore_claimed_before_recorded_feed(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: Callable[[float], float],
) -> None:
    """Python must adopt the grid before writing a read to it."""
    from libvt.contrib import accelerator

    recorder = FlightRecorder(max_bytes=5)
    term = vt.Terminal(recorder=recorder)
    assert LIBRARY is not None
    accelerator.select(term, LIBRARY)
    term.feed(b"one")
    binding = served(term)
    detach = binding._detach
    claimed = threading.Event()
    resume = threading.Event()
    writer = threading.current_thread()

    def pause_restore(owner: vt.Terminal) -> None:
        if threading.current_thread() is not writer:
            claimed.set()
            assert resume.wait(vt_timeout(25))
        detach(owner)

    monkeypatch.setattr(binding, "_detach", pause_restore)
    with ThreadPoolExecutor(max_workers=1) as pool:
        restore = pool.submit(accelerator.select, term, None)
        try:
            assert claimed.wait(vt_timeout(10))
            term.feed(b"two")
        finally:
            resume.set()
        restore.result(timeout=vt_timeout(10))
    term.feed(b"!")
    assert term.frame.lines[0] == "onetwo!"
    assert term._parser.offset == recorder.total_bytes == 7
    assert recorder.tail() == b"etwo!"


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("pattern", ["fixed", "vary", "adjacent", "unicode"])
def test_dense_edits_do_not_attach_for_every_line(strategy: str, pattern: str) -> None:
    """Varying the line count keeps the hand-back cost bounded."""
    pure, native, binding = pair_with(strategy, rows=24, cols=80)
    if pattern == "unicode":
        data = ("é".encode() * 8 + b"\x1b[1L") * 128
    elif pattern == "adjacent":
        data = b"x\x1b[1L" * 512
    else:
        vary = pattern == "vary"
        data = b"".join(
            b"\x1b[3;1H"
            + f"\x1b[{i + 1 if vary else 1}L".encode()
            + b"x" * 48
            + b"\r\n"
            for i in range(128)
        )
    pure.feed(data)
    native.feed(data)
    same(pure, native)
    assert pure._parser.offset == native._parser.offset == len(data)
    assert 0 < binding.counters()["attaches"] <= 12


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    "tail",
    [
        b"L" * 6400,
        "é".encode() * 3200,
        (b"\x1b[32mLOG " + b"x" * 50 + b"\x1b[m\r\n") * 100,
        (b"\x1b[2;5H" + b"a" * 51 + b"\x1b[2K") * 100,
    ],
    ids=["plain", "unicode", "sgr", "cursor"],
)
def test_sparse_edits_keep_the_printable_or_styled_tail(
    strategy: str, tail: bytes
) -> None:
    """The last short control can precede a long, cheap native span."""
    pure, native, binding = pair_with(strategy, rows=24, cols=80)
    data = (b"\x1b[3;1H\x1b[1L" + b"z" * 48 + b"\r\n") * 8 + tail
    pure.feed(data)
    native.feed(data)
    same(pure, native)
    assert binding.counters()["bytes_applied"] >= len(tail)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    "control", [b"\x1b[1L", b"\x1bM"], ids=["insert", "reverse-index"]
)
@pytest.mark.parametrize(
    "middle",
    [
        b"x" * 1400,
        "é".encode() * 64,
        b"\r\n" * 64,
        b"\x1b[38;2;20;132;10m" * 9,
        (b"\x1b[33m" + b"x" * 30 + b"\x1b[m\r\n") * 32,
        (b"\x1b[1;1H" + b"x" * 70 + b"\x1b[K\r\n") * 16,
    ],
    ids=["plain", "unicode", "newlines", "rgb", "sgr", "cursor"],
)
def test_edit_retries_stop_before_a_useful_native_span(
    strategy: str, control: bytes, middle: bytes
) -> None:
    """A second cluster of edits must not hide useful work between clusters."""
    pure, native, binding = pair_with(strategy, rows=24, cols=80)
    cluster = (b"x" * 12 + control) * 3
    tail = b"a" * 4096
    data = cluster + middle + cluster + tail
    pure.feed(data)
    native.feed(data)
    same(pure, native)
    assert binding.counters()["bytes_applied"] >= len(middle) + len(tail)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    ("unsupported", "supported"),
    [(b"100000000000000m", b"32m"), (b"99999999999m", b"00000000032m"), (b"7n", b"6n")],
    ids=["shorter-style", "same-width-style", "status"],
)
def test_retry_distinguishes_params_of_queries_and_styles(
    strategy: str, unsupported: bytes, supported: bytes
) -> None:
    """The parameter decides whether a status request or style can run natively."""
    pure, native, binding = pair_with(strategy, rows=24, cols=80)
    prefix = (b"x" * 48 + b"\x1b[" + unsupported + b"\r\n") * 8
    tail = (b"\x1b[" + supported + b"LOG " + b"z" * 50 + b"\x1b[m\r\n") * 100
    pure.feed(prefix + tail)
    native.feed(prefix + tail)
    same(pure, native)
    assert binding.counters()["bytes_applied"] >= len(tail)


@pytest.mark.parametrize("strategy", ["cow", "copy"])
def test_invalid_bytes_keep_native_printable_spans(strategy: str) -> None:
    """A decoder hand-back does not predict an expensive editing control."""
    pure, native, binding = pair_with(strategy, rows=24, cols=80)
    data = (b"x" * 48 + b"\xff\r\n") * 128
    pure.feed(data)
    native.feed(data)
    same(pure, native)
    assert binding.counters()["bytes_applied"] >= len(data) // 2


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize(
    ("command", "counter"),
    [
        (b"\x1b[K", "erase_applied"),
        (b"\x1b[1;2K", "erase_applied"),
        (b"\x1b[J", "erase_applied"),
        (b"\x1b[?2J", "erase_applied"),
        (b"\x1b[8X", "erase_applied"),
        (b"\x1b[400b", "rep_applied"),
    ],
)
def test_dense_edits_keep_native_erases_and_repeats(
    strategy: str, command: bytes, counter: str
) -> None:
    """Even a three-byte command can touch the entire screen."""
    pure, native, binding = pair_with(strategy, rows=24, cols=80)
    data = (b"a\x1b[1L" + b"x" * 18 + command + b"\r\n") * 16 + b"x" * 4096
    pure.feed(data)
    native.feed(data)
    same(pure, native)
    assert binding.counters()[counter] == 16


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("control", [b"\x1b[?12l", b"\x1b[1L"])
@pytest.mark.parametrize("rows", [24, 52])
def test_repeated_controls_keep_native_screen_erases(
    strategy: str, control: bytes, rows: int
) -> None:
    """The same control can bracket an entire screen of erase-line commands."""
    pure, native, binding = pair_with(strategy, rows=rows, cols=132)
    erase = b"\x1b[K\r\n" * rows
    data = b"\x1b(B\x1b[m" + (control + erase) * 2 + control + b"x" * 4096
    pure.feed(data)
    native.feed(data)
    same(pure, native)
    assert binding.counters()["erase_applied"] == 2 * rows
