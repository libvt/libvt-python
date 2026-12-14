"""Write and continue checkpoints in separate interpreters.

The corpus includes splits inside a UTF-8 scalar, a string control and a
synchronized update. Each saved state must give the same bytes for all five
read schedules. Reuse the implementation tests' observations, except for
publication numbers and damage relative to a previous read. A restored
terminal starts its own publication sequence.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import pathlib
import random
import subprocess
import sys
import tempfile
import typing as t
import zlib

import libvt as vt
from libvt.contrib import accelerator
from libvt.recording import Checkpoint
from tests import contract_streams, implementation_contract as ic

SCHEDULES = ("whole", "1", "7", "64", "random:1")
CONTINUATION = "7"
MARKERS = (
    b"\x1b[?2026h",
    b"\x1b[?2026l",
    b"\x1b]",
    b"\x1bP",
    b"\x1b_",
    b"\x1b[",
    b"\xe6\xbc",
)
EARLIER = 150


def plan(
    stream: contract_streams.Stream,
) -> tuple[bytes, dict[int, list[contract_streams.Resize]]]:
    """Flatten a stream into its bytes and the resizes that happen at each offset."""
    data = bytearray()
    resizes: dict[int, list[contract_streams.Resize]] = {}
    for step in stream.steps:
        if isinstance(step, bytes):
            data += step
        else:
            resizes.setdefault(len(data), []).append(step)
    return bytes(data), resizes


def cuts(stream: contract_streams.Stream) -> list[int]:
    """Pick the cut offsets of one stream, fixed by its bytes alone."""
    data, _ = plan(stream)
    points = {0, len(data)}
    for marker in MARKERS:
        found = 0
        for _ in range(3):
            at = data.find(marker, found)
            if at < 0:
                break
            points.update(at + n for n in range(1, len(marker) + 3))
            found = at + 1
    rng = random.Random(zlib.crc32(stream.name.encode()))
    points.update(rng.randrange(len(data)) for _ in range(4) if data)
    return sorted(p for p in points if 0 <= p <= len(data))


def make(stream: contract_streams.Stream) -> vt.Terminal:
    """Build the terminal a stream runs on; continuation bytes are always allowed."""
    limits = vt.Limits(max_continuation_bytes=4096)
    limits = dataclasses.replace(limits, **dict(stream.limits))
    config = vt.Config(
        scrollback=stream.scrollback,
        limits=limits,
        newline_mode=stream.newline_mode,
    )
    return vt.Terminal(rows=stream.rows, cols=stream.cols, config=config)


def advance(
    term: vt.Terminal,
    stream: contract_streams.Stream,
    start: int,
    stop: int,
    schedule: str,
    *,
    end: bool = False,
) -> None:
    """Feed bytes ``[start, stop)`` under a read schedule, applying resizes en route.

    A resize at offset ``n`` happens before the byte at ``n``; one at ``stop`` waits
    unless ``end`` says the stream is over. A segment between two resizes is split on
    its own, so every cut is a read boundary.
    """
    data, resizes = plan(stream)
    marks = sorted({start, stop, *(n for n in resizes if start < n < stop)})
    for at, here in enumerate(marks):
        if here < stop or end:
            for resize in resizes.get(here, ()):
                term.resize(rows=resize.rows, cols=resize.cols, reflow=resize.reflow)
        if at + 1 < len(marks):
            there = marks[at + 1]
            for read in ic.split(data[here:there], schedule, f"{stream.name}|{here}"):
                term.feed(read)


def reach(stream: contract_streams.Stream, cut: int, schedule: str) -> vt.Terminal:
    """Feed a fresh terminal up to ``cut``; a resize at ``cut`` waits for the rest."""
    term = make(stream)
    advance(term, stream, 0, cut, schedule)
    return term


def finish(term: vt.Terminal, stream: contract_streams.Stream, cut: int) -> None:
    """Feed everything after ``cut``, applying a resize that sits at ``cut`` first."""
    data, _ = plan(stream)
    advance(term, stream, cut, len(data), CONTINUATION, end=True)


def observation(term: vt.Terminal, scratch: pathlib.Path) -> str:
    """Hash the same observable state before and after restoring a checkpoint."""
    record = ic.observe(
        term, term.take_replies(), scratch, middle=None, last=None, saved=False
    )
    for name in ("revision", "damage"):
        record.pop(name, None)
    text = json.dumps(record, sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(text.encode()).hexdigest()


class Results(t.TypedDict):
    """Keep only one payload per cut after comparing all read schedules."""

    active: bool
    applied: int
    pending: int
    held: int
    both: int
    checkpoints: dict[str, str]
    final: dict[str, str]


def work(earlier: int, saved: dict[str, str] | None, scratch: pathlib.Path) -> Results:
    """Save at fixed cuts, or resume another interpreter's files at those cuts."""
    vt.Terminal()
    for number in range(earlier):
        vt.Terminal(rows=2 + number % 5, cols=3 + number % 7).feed(b"history")
    output: Results = {
        "active": accelerator.status().active,
        "applied": 0,
        "pending": 0,
        "held": 0,
        "both": 0,
        "checkpoints": {},
        "final": {},
    }
    limits = vt.Limits(max_continuation_bytes=4096)
    for name, stream in contract_streams.corpus().items():
        for cut in cuts(stream):
            key = f"{name}|{cut}"
            if saved is None:
                original = reach(stream, cut, SCHEDULES[0])
                raw = original.checkpoint()._data
                output["checkpoints"][key] = base64.b64encode(raw).decode("ascii")
                for schedule in SCHEDULES:
                    term = (
                        original
                        if schedule == SCHEDULES[0]
                        else reach(stream, cut, schedule)
                    )
                    pending = not term.at_ground_state
                    held = term.sync_hold is not None
                    output["pending"] += int(pending)
                    output["held"] += int(held)
                    output["both"] += int(pending and held)
                    if term is not original:
                        assert term.checkpoint()._data == raw, (key, schedule)
            else:
                raw = base64.b64decode(saved[key])
                original = Checkpoint(raw, limits).restore()
            finish(original, stream, cut)
            output["final"][key] = observation(original, scratch)
    output["applied"] = accelerator.counters().get("bytes_applied", 0)
    return output


def run_worker(
    implementation: str,
    *,
    earlier: int = 0,
    saved: dict[str, str] | None = None,
) -> Results:
    """Choose the implementation before constructing the first terminal."""
    done = subprocess.run(
        [sys.executable, "-m", "tests.checkpoint_contract", str(earlier)],
        input=json.dumps(saved),
        capture_output=True,
        text=True,
        env={**os.environ, "LIBVT_IMPLEMENTATION": implementation},
        check=False,
        timeout=900,
    )
    assert done.returncode == 0, (implementation, done.stderr[-3000:])
    result: Results = json.loads(done.stdout)
    return result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        json.dump(
            work(int(sys.argv[1]), json.load(sys.stdin), pathlib.Path(folder)),
            sys.stdout,
        )
