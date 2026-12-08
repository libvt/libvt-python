"""Raw diagnostic sinks record normalized accepted input and external resizes."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import typing as t

import pytest

import libvt
from libvt.recorder import (
    CompositeRecorder,
    FlightRecorder,
    TerminalRecorder,
    find_flight_recorder,
)
from libvt.status import ProgramStatus, StatusState
from libvt.terminal import Boundary


def test_raw_tail_and_external_resize() -> None:
    """Record one invocation per consumed span and accepted external resize."""
    calls: list[bytes | tuple[int, int, bool]] = []

    class Log:
        def on_feed(self, data: memoryview, /) -> None:
            assert data.format == "B" and data.ndim == 1 and data.contiguous
            calls.append(bytes(data))

        def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
            calls.append((rows, cols, reflow))

    ring = FlightRecorder(max_bytes=6)
    recorder = CompositeRecorder(CompositeRecorder(Log()), ring)
    assert isinstance(recorder, TerminalRecorder)
    assert find_flight_recorder(recorder) is ring
    term = libvt.Terminal(rows=2, cols=8, recorder=recorder)
    assert term.recorder is recorder
    term.feed(memoryview(b"N.O.W.")[::2])
    sequence = b"\x1b[?2026h"
    buffer = b"!mark" + sequence + b"held"
    end = term.feed_until(buffer, offset=1, stop=Boundary.SYNC_START)
    assert end.offset == 5 + len(sequence)
    term.feed(b"")
    term.feed_text("界")
    term.resize(rows=3, cols=9, reflow=False)
    term.feed(b"\x1b[?40h\x1b[?3h")
    assert calls == [
        b"NOW",
        b"mark" + sequence,
        "界".encode(),
        (3, 9, False),
        b"\x1b[?40h\x1b[?3h",
    ]
    assert ring.total_bytes == sum(
        len(item) for item in calls if isinstance(item, bytes)
    )
    assert ring.tail() == b"h\x1b[?3h" and ring.tail(3) == b"?3h"
    assert term.fork().recorder is None
    ring.clear()
    assert ring.tail() == b"" and ring.total_bytes == 0


def test_raw_tail_budget_and_buffer_shapes() -> None:
    """Count strided or multidimensional buffers within the retention limit."""
    for invalid in (-1, True):
        with pytest.raises(ValueError, match="max_bytes"):
            FlightRecorder(max_bytes=invalid)
    ring = FlightRecorder(max_bytes=0)
    ring.record(memoryview(b"a0b0")[::2])
    assert ring.total_bytes == 2 and ring.tail() == b""
    ring = FlightRecorder(max_bytes=3)
    ring.record(memoryview(b"abcd").cast("B", (2, 2)))
    assert ring.tail() == b"bcd" and ring.tail(0) == b""

    for fmt, data in (("B", b"abcd"), ("H", b"abcdefgh")):
        empty = memoryview(data).cast(fmt, shape=(2, 2))[:0]
        ring.record(empty)
        assert ring.total_bytes == 4


@pytest.mark.parametrize("capacity", [0, 1, 8, 64, 65])
@pytest.mark.parametrize("chunk_size", [1, 7, 80])
def test_each_write_obeys_tail_capacity(capacity: int, chunk_size: int) -> None:
    """Preserve the exact bounded suffix across chunking and subsequent reuse."""
    ring = FlightRecorder(max_bytes=capacity)
    raw = bytes(range(80))
    for start in range(0, len(raw), chunk_size):
        ring.record(raw[start : start + chunk_size])
    assert ring.tail(100) == raw[len(raw) - capacity :]
    assert ring.total_bytes == len(raw)
    ring.clear()
    ring.record(b"x")
    assert ring.tail() == (b"x" if capacity else b"")
    assert ring.total_bytes == 1


def test_pytest_flight_recorder_and_default_terminal(
    vt_terminal: libvt.Terminal, vt_recorder: FlightRecorder
) -> None:
    """Share a fresh bounded sink between the two installed pytest fixtures."""
    from libvt.recorder import format_flight_recorder

    assert isinstance(vt_recorder, FlightRecorder)
    assert vt_terminal.recorder is vt_recorder
    vt_terminal.feed(b"\x1b[32mOK")
    assert vt_recorder.tail() == b"\x1b[32mOK"
    trace = format_flight_recorder(vt_terminal)
    assert "cursor=(0, 2)" in trace and "parser=GROUND" in trace
    assert "recent_bytes (7/7B)" in trace and "SGR" in trace
    vt_terminal.feed(b"\x1b[")
    assert "parser=CSI" in format_flight_recorder(vt_terminal)
    assert "recent_bytes" not in format_flight_recorder(libvt.Terminal())


@pytest.mark.slow  # Check the report from a separate pytest session.
def test_plugin_adds_bounded_wire_output_on_failure(tmp_path: pathlib.Path) -> None:
    """Observe the diagnostic in a real external pytest run without an artifact flag."""
    test = tmp_path / "test_guest.py"
    test.write_text(
        "def test_guest(vt_terminal, vt_recorder):\n"
        "    assert vt_terminal.recorder is vt_recorder\n"
        "    vt_terminal.feed(b'A' * 512 + b'\\x1b[32mPROBE')\n"
        "    assert vt_terminal.frame[0, 0].text == 'no such cell'\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-q", str(test)],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=30,
    )
    stdout = result.stdout.decode("utf-8", "replace")
    assert result.returncode == 1
    assert "Flight Recorder:" in stdout and "parser=GROUND" in stdout
    assert "recent_bytes (256/522B)" in stdout and "SGR" in stdout
    assert list(tmp_path.glob("*.vtr")) == []


@pytest.mark.parametrize("state", [StatusState.WORKING, "working"])
def test_diagnostic_uses_public_status_spelling(
    state: StatusState | t.Literal["working"],
) -> None:
    """Render Rex progress for a public enum or string state."""
    from libvt.recorder import format_flight_recorder

    report = ProgramStatus("task", state, progress=41)
    term = libvt.Terminal()
    term.feed_text(
        f"\x1b]7501;state={report.value}:id={report.id}:progress={report.progress}\x07"
    )
    assert "program_status=working id='task' progress=41" in format_flight_recorder(
        term
    )


def test_caller_can_resize_each_buffer_after_the_call() -> None:
    """The recorder, codec, parser and tmux framer release a writable export."""
    from libvt import codec
    from libvt.contrib.tmux import ControlParser
    from libvt.parser import Parser, Print

    owned = bytearray(b"A.B.")
    ring = FlightRecorder(max_bytes=2)
    parser = Parser()
    term = libvt.Terminal(rows=1, cols=8, recorder=ring)
    with memoryview(owned) as entire, entire[::2] as pair:
        ring.record(pair)
        explanation = codec.explain(pair)
        parsed = parser.feed(pair)
        term.feed(pair)
        term.feed_until(pair)
    owned.extend(b"later")
    assert ring.tail() == b"AB" and ring.total_bytes == 6
    assert [item.text for item in parsed if isinstance(item, Print)] == ["AB"]
    assert explanation[0].stop == 2 and term.frame.text == "ABAB"
    record = bytearray(b"%output %1 AB\n")
    item = ControlParser().feed(record)[0]
    record.clear()
    assert item.data == b"AB"
