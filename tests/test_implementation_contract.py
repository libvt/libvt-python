"""Pure Python and the native engine leave the same public state.

Every stream in ``contract_streams`` is fed to a terminal in a fresh interpreter
under ``LIBVT_IMPLEMENTATION=python`` and under ``native``, once per read schedule:
whole, 1, 2, 7, 64 and 4,096 bytes, a seeded random split, and a fixture's own
split. Each run returns a public observation record (see
``implementation_contract``) and the engine counters it moved. The two records must
be equal. Only unrecorded native runs use the engine. Those must apply
bytes where the stream starts with text.

How much of a stream the engine applies itself depends on the read size. These
tests record that share and never fail on it; they fail on a different record, or
on a native run that applied nothing where it should have applied something.
"""

from __future__ import annotations

import dataclasses
import pathlib

import pytest

import libvt as vt
from tests import contract_streams, implementation_contract as ic

pytestmark = pytest.mark.slow  # Replay all read schedules once per interpreter.
CORPUS = contract_streams.corpus()
RUNS = [(n, s) for n, stream in CORPUS.items() for s in ic.schedules_for(stream)]
FIXTURES = [n for n, stream in CORPUS.items() if stream.fixture is not None]
needs_engine = pytest.mark.skipif(ic.engine_library() is None, reason=ic.NO_ENGINE)


@pytest.fixture(scope="module")
def matrices() -> dict[str, ic.Matrix]:
    """Replay the corpus under python and, when an engine is installed, native."""
    return ic.both()


@pytest.fixture(scope="module", params=ic.IMPLEMENTATIONS)
def implementation(
    request: pytest.FixtureRequest, matrices: dict[str, ic.Matrix]
) -> ic.Matrix:
    """One implementation's replay of the corpus; native skips without an engine."""
    if request.param not in matrices:
        pytest.skip(ic.NO_ENGINE)
    return matrices[request.param]


def test_the_implementation_is_the_one_requested(implementation: ic.Matrix) -> None:
    """Python leaves the engine unloaded; native runs the installed one, undisabled."""
    status = implementation.status
    assert not [k for k, run in implementation.results.items() if "error" in run]
    if implementation.implementation == "python":
        assert status["active"] is False, status
        assert all(run["engine"] == {} for run in implementation.results.values())
        return
    assert status["active"] is True, status["reason"]
    library = ic.engine_library()
    assert library is not None
    assert pathlib.Path(status["library"]).resolve() == pathlib.Path(library).resolve()
    assert {r["engine"]["disabled"] for r in implementation.results.values()} == {None}


@needs_engine
@pytest.mark.parametrize(("name", "schedule"), RUNS, ids=[f"{n}|{s}" for n, s in RUNS])
def test_python_and_native_leave_the_same_record(
    matrices: dict[str, ic.Matrix], name: str, schedule: str
) -> None:
    """Rows, runs, cells, cursor, replies, checkpoint and damage agree at the end.

    Read only at the end, after each read and after each read while recording.
    """
    for reader in ic.READERS:
        key = f"{name}|{schedule}|{reader}"
        found = ic.difference(key, matrices["python"], matrices["native"])
        assert found is None, f"{key}: {found}"
    for matrix in matrices.values():
        live = matrix.results[f"{name}|{schedule}|each"]
        recorded = matrix.results[f"{name}|{schedule}|recorded"]
        if matrix.implementation == "native":
            assert recorded["engine"]["native_calls"] == 0
            assert recorded["engine"]["bytes_applied"] == 0
        assert live["publications"] == recorded["publications"]
        assert live["record"] == recorded["record"]


@needs_engine
@pytest.mark.parametrize("schedule", [*ic.SCHEDULES, ic.FIXTURE_SCHEDULE])
def test_the_native_run_proves_entry_for_every_stream_that_starts_with_text(
    matrices: dict[str, ic.Matrix], schedule: str
) -> None:
    """The counters show the engine applied bytes; a silent fallback fails here."""
    native = matrices["native"]
    assert native.status["active"] is True, native.status["reason"]
    quiet = ic.silent(native, schedule)
    assert not quiet, f"the engine applied no byte in {len(quiet)} runs: {quiet[:5]}"


@pytest.mark.parametrize("name", FIXTURES)
def test_a_portable_fixture_holds_under_every_schedule(
    implementation: ic.Matrix, name: str
) -> None:
    """Lines, cursor, first-row widths, bold cells and reply match the fixture."""
    stream = CORPUS[name]
    expect = stream.fixture
    assert expect is not None
    bold = 1 + [f.name for f in dataclasses.fields(vt.Style)].index("bold")
    for schedule in ic.schedules_for(stream):
        record = implementation.results[f"{name}|{schedule}|bare"]["record"]
        cells = ic.expand(record["grid"][0]["cells"])
        where = f"{name} under {implementation.implementation}, {schedule}"
        assert tuple(record["lines"]) == expect.lines, where
        assert tuple(record["cursor"][0]) == expect.cursor, where
        assert tuple(c[1] for c in cells)[: len(expect.widths)] == expect.widths, where
        assert (
            tuple(
                i
                for i, c in enumerate(cells)
                if c[1] and record["styles"][c[5]][bold] == "bool:True"
            )
            == expect.bold_columns
        ), where
        assert bytes.fromhex(record["replies"]) == expect.reply, where
