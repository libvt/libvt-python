"""Replay the contract corpus under one implementation and describe what it leaves.

``test_implementation_contract.py`` runs this module as a worker in a fresh
interpreter for each implementation (``python`` and ``native``), because the
engine is chosen once per process and its counters belong to the process. The
worker feeds every stream of ``contract_streams`` under every read schedule and
returns, per run, a public observation record and the engine counters the run
moved. The parent compares the records and checks that the engine ran.

The record reads public state only: ``Terminal.frame``, ``Frame.lines`` and
``history``, ``Row.text``, ``runs`` and ``cells``, the cursor, the replies,
``Frame.to_vt`` and a saved checkpoint. Types are recorded by name, because an
``IntEnum`` or ``NamedTuple`` equals the plain value it wraps.

Run ``python -m tests.implementation_contract report`` to print how much of each
schedule the engine applied itself.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import functools
import hashlib
import importlib
import importlib.util
import json
import os
import pathlib
import random
import subprocess
import sys
import tempfile
import traceback
import typing as t
import zlib

if t.TYPE_CHECKING:
    from libvt.frame import Frame, Row

from tests import contract_streams

HERE = pathlib.Path(__file__).resolve().parent
SKIP_PREFIX = "no native engine installed"
NO_ENGINE = (
    f"{SKIP_PREFIX} (install bundled libvt, libvt-native or set LIBVT_NATIVE_ENGINE)"
)
NO_PACKAGE = f"{SKIP_PREFIX} (install bundled libvt or libvt-native)"
SCHEDULES = ("whole", "1", "2", "7", "64", "4096", "random:1")
FIXTURE_SCHEDULE = "given"
READERS = ("bare", "each", "recorded")
IMPLEMENTATIONS = ("python", "native")
PROBE = b"\r\nprobe \x1b[1;32m\xe6\xbc\xa2\x1b[0m \xf0\x9f\x91\x8d\x1b[6n"
RANDOM_SIZES = (1, 2, 3, 5, 7, 13, 31, 64, 200, 1024)
COUNTED = (
    "native_calls",
    "bytes_applied",
    "bytes_handed_back",
    "attaches",
    "detaches",
    "publications",
    "tokens",
)


def engine_library() -> str | None:
    """Find the engine file the way automatic activation does.

    ``LIBVT_NATIVE_ENGINE`` overrides. Otherwise check the bundled
    ``libvt._vtengine`` extension first, then ``libvt_native._vtengine``,
    found without loading the extension. CPython on a supported host is the
    only interpreter that has one.
    """
    override = os.environ.get("LIBVT_NATIVE_ENGINE")
    if override:
        return override
    if sys.implementation.name != "cpython":
        return None
    bundled = importlib.util.find_spec("libvt._vtengine")
    if bundled is not None and bundled.origin is not None:
        from libvt._implementation import _cpu_supported

        if not _cpu_supported():
            return None
        return str(pathlib.Path(bundled.origin).resolve())
    if importlib.util.find_spec("libvt_native") is None:
        return None
    if not importlib.import_module("libvt_native").cpu_supported():
        return None
    shim = importlib.util.find_spec("libvt_native._vtengine")
    if shim is None or shim.origin is None:
        return None
    return str(pathlib.Path(shim.origin).resolve())


def schedules_for(stream: contract_streams.Stream) -> tuple[str, ...]:
    """List the schedules a stream replays under; a fixture adds its own split."""
    return (*SCHEDULES, FIXTURE_SCHEDULE) if stream.reads else SCHEDULES


def split(data: bytes, schedule: str, key: str) -> list[bytes]:
    """Cut input into reads: whole, fixed sizes, or seeded random sizes."""
    if not data or schedule == "whole":
        return [data] if data else []
    if schedule.startswith("random:"):
        rng = random.Random(zlib.crc32(f"{key}|{schedule}".encode()))
        reads, at = [], 0
        while at < len(data):
            size = RANDOM_SIZES[int(rng.random() * len(RANDOM_SIZES))]
            reads.append(data[at : at + size])
            at += size
        return reads
    size = int(schedule)
    return [data[at : at + size] for at in range(0, len(data), size)]


# ------------------------------------------------------------------ the record


def _tag(value: object) -> str:
    return f"{type(value).__qualname__}:{value!r}"


class _Interner:
    """Number each distinct style description and collect the types a read met.

    A style is described by its own type and the type and value of every field, so
    ``Style(underline=1)`` and ``Style(underline=UnderlineStyle.SINGLE)``, which
    compare equal, get different numbers. Two objects with the same description get
    the same number: object identity is not part of the contract.
    """

    def __init__(self) -> None:
        self.styles: list[list[str]] = []
        self.by_description: dict[tuple[str, ...], int] = {}
        self.by_id: dict[int, int] = {}
        self.keep: list[object] = []  # holds ids stable while the read runs
        self.types: set[str] = set()

    def style(self, style: object) -> int:
        """Return the table number of a style description."""
        number = self.by_id.get(id(style))
        if number is None:
            assert dataclasses.is_dataclass(style)
            description = (
                type(style).__qualname__,
                *(_tag(getattr(style, f.name)) for f in dataclasses.fields(style)),
            )
            number = self.by_description.get(description)
            if number is None:
                number = self.by_description[description] = len(self.styles)
                self.styles.append(list(description))
            self.by_id[id(style)] = number
            self.keep.append(style)
        return number

    def link(self, link: object) -> list[str] | None:
        """Describe a hyperlink, or None."""
        if link is None:
            return None
        assert dataclasses.is_dataclass(link)
        self.types.add(type(link).__qualname__)
        return [_tag(getattr(link, f.name)) for f in dataclasses.fields(link)]


def _lazy(row: Row, seen: _Interner) -> dict[str, t.Any]:
    """Read what the engine can answer without building a cell."""
    seen.types.add(type(row).__qualname__)
    runs = []
    for r in row.runs:
        seen.types.add(type(r).__qualname__)
        runs.append(
            [r.start, r.stop, r.text, seen.style(r.style), seen.link(r.hyperlink)]
        )
    return {
        "wrapped": row.wrapped,
        "identity": row.identity,
        "used": row.used,
        "text_used": row.text_used,
        "text": row.text,
        "display": row.display_text,
        "runs": runs,
    }


def _cells(row: Row, seen: _Interner) -> list[list[t.Any]]:
    """Read every cell, merging neighbours that are identical, with a repeat count."""
    out: list[list[t.Any]] = []
    for cell in row.cells:
        seen.types.add(type(cell).__qualname__)
        item: list[t.Any] = [
            cell.text,
            cell.width,
            cell.role,
            cell.written,
            cell.protected,
            seen.style(cell.style),
            seen.link(cell.hyperlink),
        ]
        if out and out[-1][:-1] == item:
            out[-1][-1] += 1
        else:
            out.append([*item, 1])
    return out


def expand(cells: list[list[t.Any]]) -> list[list[t.Any]]:
    """Undo the run-length merge of ``_cells`` into one entry per column."""
    return [item[:-1] for item in cells for _ in range(item[-1])]


def _changes(frame: Frame, previous: Frame | None) -> list[t.Any]:
    c = frame.row_changes_since(previous)
    return [
        list(c.dirty_rows),
        c.scroll_rows,
        len(c.new_history),
        c.history_evicted,
        c.history_cleared,
        c.cursor_changed,
        c.modes_changed,
        c.appearance_changed,
        c.metadata_changed,
        c.graphics_changed,
        c.reason,
    ]


def observe(
    term: t.Any,
    replies: bytes,
    scratch: pathlib.Path,
    *,
    middle: Frame | None,
    last: Frame | None,
    saved: bool,
) -> dict[str, t.Any]:
    """Describe a terminal through public state only; lazy reads come before cells.

    ``saved`` adds the checkpoint bytes and a restored copy's continuation. They cost
    more than all the other fields together, so a run that reads after every read skips
    them and leaves them to the run that reads once.
    """
    frame = term.frame
    seen = _Interner()
    history = [_lazy(r, seen) for r in frame.history]
    grid = [_lazy(r, seen) for r in frame.grid]
    record: dict[str, t.Any] = {
        "size": [frame.rows, frame.size.cols],
        "lines": list(frame.lines),
        "display_lines": list(frame.display_lines),
        "unwrapped": frame.unwrapped_text,
        "retained": list(frame.retained.lines),
        "cursor": [
            list(frame.cursor.position) if frame.cursor else None,
            frame.cursor.visible if frame.cursor else None,
            frame.cursor.shape if frame.cursor else None,
            frame.cursor.blinking if frame.cursor else None,
            frame.cursor.pending_wrap if frame.cursor else None,
        ],
        "revision": [frame.revision.epoch, frame.revision.serial, frame.revision.view],
        "totals": [frame.scrolled_total, frame.evicted_total],
        "meta": {
            "title": frame.title,
            "icon_title": frame.icon_title,
            "window_name": frame.window_name,
            "buffer_kind": frame.buffer_kind,
            "modes": sorted(frame.modes),
            "cwd": repr(frame.cwd),
            "cell_pixels": repr(frame.cell_pixels),
            "fidelity": repr(frame.fidelity),
            "input_state": repr(frame.input_state),
            "graphics": repr(frame.graphics),
            "prompt_zones": repr(frame.prompt_zones),
            "shell": repr(frame.shell),
            "statuses": repr(frame.statuses),
        },
        "replies": replies.hex(),
        "damage": [
            _changes(frame, middle) if middle is not None else None,
            _changes(frame, last) if last is not None else None,
            _changes(frame, None),
        ],
    }
    for row, lazy in zip((*frame.history, *frame.grid), (*history, *grid), strict=True):
        lazy["cells"] = _cells(row, seen)
    record["history"] = history
    record["grid"] = grid
    record["styles"] = seen.styles
    record["types"] = {
        "frame": type(frame).__qualname__,
        "cursor": type(frame.cursor).__qualname__,
        "revision": type(frame.revision).__qualname__,
        "rows_runs_cells_links": sorted(seen.types),
    }
    record["vt"] = hashlib.sha256(frame.to_vt()).hexdigest()
    if not saved:
        return record
    checkpoint = term.checkpoint()
    target = scratch / "checkpoint.bin"
    checkpoint.save(target)
    record["checkpoint"] = hashlib.sha256(target.read_bytes()).hexdigest()
    resumed = checkpoint.restore()
    resumed.feed(PROBE)
    after = resumed.frame
    record["resumed"] = [
        list(after.lines),
        list(after.cursor.position) if after.cursor else None,
        resumed.take_replies().hex(),
    ]
    return record


# ------------------------------------------------------------------- the worker


def _engine_state(accelerator: t.Any) -> dict[str, t.Any]:
    import dataclasses

    counts = accelerator.counters()
    if not counts.active:
        return {}
    state = dataclasses.asdict(counts)
    handles = state.pop("handles", {})
    state.update({f"runs_handle_{k}": v for k, v in handles.items()})
    return state


def _moved(before: dict[str, t.Any], after: dict[str, t.Any]) -> dict[str, t.Any]:
    """Report what the engine's process-wide counters gained during one run."""
    if not after:
        return {}
    out: dict[str, t.Any] = {key: after[key] - before[key] for key in COUNTED}
    out["stops"] = {
        k: v - before["stops"][k]
        for k, v in after["stops"].items()
        if v - before["stops"][k]
    }
    out["refusals"] = {
        k: v - before["refusals"].get(k, 0)
        for k, v in after["refusals"].items()
        if v - before["refusals"].get(k, 0)
    }
    out["disabled"] = after["disabled"]
    return out


def replay(
    stream: contract_streams.Stream,
    schedule: str,
    reader: str,
    scratch: pathlib.Path,
) -> dict[str, t.Any]:
    """Feed one stream under one schedule and return its record and engine counters.

    ``bare`` reads only the final frame. ``each`` reads every publication and
    drains replies. ``recorded`` repeats those reads with a journal attached.
    """
    import libvt as vt
    from libvt.contrib import accelerator

    config = vt.Config(
        scrollback=stream.scrollback,
        limits=vt.Limits(**dict(stream.limits)),
        newline_mode=stream.newline_mode,
    )
    term = vt.Terminal(rows=stream.rows, cols=stream.cols, config=config)
    before = _engine_state(accelerator)
    replies = b""
    digest = hashlib.sha256()
    reads = 0
    middle: Frame | None = None
    last: Frame | None = None
    previous: Frame | None = None
    halfway = stream.size // 2
    fed = 0

    def look() -> None:
        nonlocal replies, last, previous
        frame = term.frame
        digest.update(
            repr(
                (
                    frame.revision.serial,
                    frame.cursor,
                    frame.lines,
                    len(frame.history),
                    frame.scrolled_total,
                    frame.title,
                    frame.cwd,
                    frame.shell,
                    frame.statuses,
                    frame.graphics,
                    frame.prompt_zones,
                )
            ).encode()
        )
        replies += term.take_replies()
        previous, last = last, frame

    with term.record() if reader == "recorded" else contextlib.nullcontext() as journal:
        for step in stream.steps:
            if isinstance(step, contract_streams.Resize):
                term.resize(rows=step.rows, cols=step.cols, reflow=step.reflow)
                if reader != "bare":
                    look()
                continue
            chunks = (
                list(stream.reads)
                if schedule == FIXTURE_SCHEDULE
                else split(step, schedule, stream.name)
            )
            for chunk in chunks:
                term.feed(chunk)
                reads += 1
                fed += len(chunk)
                if reader != "bare":
                    look()
                    if middle is None and fed >= halfway:
                        middle = last
        moved = _moved(before, _engine_state(accelerator))
        replies += term.take_replies()
        record = observe(
            term, replies, scratch, middle=middle, last=previous, saved=reader == "bare"
        )
        term.finish()
        replies = b""
        look()
        record["eof_replies"] = replies.hex()
        if journal is not None:
            assert journal.complete
    return {
        "fed": stream.size,
        "reads": reads,
        "engine": moved,
        "publications": digest.hexdigest(),
        "record": record,
    }


def _status(accelerator: t.Any) -> dict[str, t.Any]:
    s = accelerator.status()
    return {
        "requested": s.requested,
        "active": s.active,
        "reason": s.reason,
        "library": s.library,
    }


def work(only: list[str] | None, schedules: list[str] | None) -> dict[str, t.Any]:
    """Replay the corpus in this interpreter and return every run, keyed by id."""
    import libvt as vt
    from libvt.contrib import accelerator

    override = os.environ.get("LIBVT_NATIVE_ENGINE")
    if override and os.environ.get("LIBVT_IMPLEMENTATION") == "native":
        from libvt.contrib import _native_engine

        _native_engine.install(override)
    vt.Terminal()  # the first construction chooses the implementation
    corpus = contract_streams.corpus()
    results: dict[str, t.Any] = {}
    with tempfile.TemporaryDirectory() as folder:
        scratch = pathlib.Path(folder)
        for name, stream in corpus.items():
            if only is not None and name not in only:
                continue
            for schedule in schedules_for(stream) if schedules is None else schedules:
                if schedule == FIXTURE_SCHEDULE and not stream.reads:
                    continue
                for reader in READERS:
                    try:
                        run = replay(stream, schedule, reader, scratch)
                    except Exception:  # noqa: BLE001
                        run = {"error": traceback.format_exc()[-3000:]}
                    results[f"{name}|{schedule}|{reader}"] = run
    return {
        "status": _status(accelerator),
        "python": sys.version.split()[0],
        "results": results,
    }


# ------------------------------------------------------------- the parent side


@dataclasses.dataclass(frozen=True, slots=True)
class Matrix:
    """Every run of one implementation: its status line and its results by id."""

    implementation: str
    status: dict[str, t.Any]
    results: dict[str, t.Any]


def run_worker(
    implementation: str,
    *,
    only: list[str] | None = None,
    schedules: list[str] | None = None,
) -> Matrix:
    """Replay the corpus in a fresh interpreter under one ``LIBVT_IMPLEMENTATION``."""
    env = {**os.environ, "LIBVT_IMPLEMENTATION": implementation}
    command = [sys.executable, "-m", "tests.implementation_contract", "work"]
    if only is not None:
        command += ["--only", ",".join(only)]
    if schedules is not None:
        command += ["--schedules", ",".join(schedules)]
    done = subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=env,
        timeout=900,
        check=False,
        cwd=HERE.parent,
    )
    if done.returncode != 0:
        msg = f"{implementation} worker exited {done.returncode}: {done.stderr[-3000:]}"
        raise RuntimeError(msg)
    payload = json.loads(done.stdout)
    return Matrix(implementation, payload["status"], payload["results"])


@functools.cache
def both() -> dict[str, Matrix]:
    """Run the python and native workers side by side, once per process."""
    names = ["python", *(["native"] if engine_library() else [])]
    with concurrent.futures.ThreadPoolExecutor(len(names)) as pool:
        return dict(zip(names, pool.map(run_worker, names), strict=True))


def first_difference(a: object, b: object, path: str = "") -> str | None:
    """Name the first place two records differ, with both values."""
    if type(a) is not type(b):
        return f"{path}: {type(a).__name__} {a!r:.80} != {type(b).__name__} {b!r:.80}"
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(a.keys() | b.keys()):
            if key not in a or key not in b:
                return f"{path}.{key}: present in only one"
            if (found := first_difference(a[key], b[key], f"{path}.{key}")) is not None:
                return found
        return None
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path}: length {len(a)} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            if (found := first_difference(x, y, f"{path}[{i}]")) is not None:
                return found
        return None
    return None if a == b else f"{path}: {a!r:.120} != {b!r:.120}"


def difference(key: str, python: Matrix, native: Matrix) -> str | None:
    """Say how the python and native runs of one id differ, or None when they agree."""
    a, b = python.results[key], native.results[key]
    for who, run in (("python", a), ("native", b)):
        if "error" in run:
            return f"{who} run raised: {run['error']}"
    if a["reads"] != b["reads"]:
        return f"read counts differ: {a['reads']} != {b['reads']}"
    if a["publications"] != b["publications"]:
        return "the publications seen after each read differ"
    where = first_difference(a["record"], b["record"])
    return None if where is None else f"records differ at {where}"


def silent(native: Matrix, schedule: str) -> list[str]:
    """List the runs where the engine should have taken bytes and took none."""
    corpus = contract_streams.corpus()
    out = []
    for key, run in native.results.items():
        name, which, reader = key.split("|")
        if reader == "recorded" or which != schedule or not corpus[name].entry:
            continue
        if run.get("engine", {}).get("bytes_applied", 0) <= 0:
            out.append(f"{name} ({reader})")
    return out


def coverage(matrix: Matrix) -> dict[str, dict[str, t.Any]]:
    """Total each schedule's bytes fed and applied by the engine, with the extremes.

    The totals cover every stream. The lowest and highest share cover the streams
    that start with text, because the engine refuses some of the others outright.
    """
    table: dict[str, dict[str, t.Any]] = {}
    corpus = contract_streams.corpus()
    for key, run in matrix.results.items():
        name, schedule, reader = key.split("|")
        if "engine" not in run:
            continue
        row = table.setdefault(
            f"{schedule}|{reader}",
            {
                "fed": 0,
                "applied": 0,
                "low": (2.0, ""),
                "high": (-1.0, ""),
                "streams": 0,
            },
        )
        applied = run["engine"].get("bytes_applied", 0)
        row["fed"] += run["fed"]
        row["applied"] += applied
        row["streams"] += 1
        if corpus[name].entry and run["fed"]:
            share = applied / run["fed"]
            row["low"] = min(row["low"], (share, name))
            row["high"] = max(row["high"], (share, name))
    return table


TABLE_HEADER = (
    "schedule  streams  bytes fed  applied  share   lowest stream, share"
    "   highest stream, share"
)


def spread(matrix: Matrix, count: int = 5) -> list[str]:
    """List the streams whose share moves most between schedules, widest first."""
    shares: dict[str, dict[str, float]] = {}
    for key, run in matrix.results.items():
        name, schedule, reader = key.split("|")
        if reader == "bare" and run["fed"]:
            applied = run["engine"].get("bytes_applied", 0)
            shares.setdefault(name, {})[schedule] = applied / run["fed"]
    ranked = sorted(
        shares.items(), key=lambda kv: min(kv[1].values()) - max(kv[1].values())
    )
    return [
        f"{name}: {min(v.values()):.0%} ({min(v, key=lambda k: v[k])})"
        f" to {max(v.values()):.0%} ({max(v, key=lambda k: v[k])})"
        for name, v in ranked[:count]
    ]


def report() -> str:
    """Print the engine's share of each schedule, from a fresh native run."""
    matrix = run_worker("native")
    table = coverage(matrix)
    lines = [TABLE_HEADER]
    for schedule in [*SCHEDULES, FIXTURE_SCHEDULE]:
        row = table.get(f"{schedule}|bare")
        if row is None:
            continue
        low, high = row["low"], row["high"]
        lines.append(
            f"{schedule:<9} {row['streams']:>7} {row['fed']:>10} {row['applied']:>8}"
            f" {row['applied'] / row['fed']:>6.1%}   {low[1]} {low[0]:.0%}"
            f"   {high[1]} {high[0]:.0%}"
        )
    lines += ["", "widest spread between schedules, per stream:", *spread(matrix)]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Run as a worker (``work``) or print the coverage table (``report``)."""
    if argv[:1] == ["report"]:
        sys.stdout.write(report() + "\n")
        return 0
    if argv[:1] == ["work"]:
        options = dict(zip(argv[1::2], argv[2::2], strict=False))
        only = options["--only"].split(",") if "--only" in options else None
        chosen = options["--schedules"].split(",") if "--schedules" in options else None
        sys.stdout.write(json.dumps(work(only, chosen)))
        return 0
    sys.stderr.write("usage: implementation_contract.py work|report\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
