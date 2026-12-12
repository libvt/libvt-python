"""Replay reads, resizes, retained rows and checkpoints on both engines.

Each step must produce the same observations in Python and in the engine
installed with ``libvt-native`` or selected by ``LIBVT_NATIVE_ENGINE``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import libvt as vt
from libvt.frame import Row
from tests.implementation_contract import NO_ENGINE
from tests.test_native_engine import (
    LIBRARY,
    cells,
    history_same,
    pair_aligned,
)

pytestmark = pytest.mark.skipif(LIBRARY is None, reason=NO_ENGINE)

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "data" / "native_flavor_cases.json").read_text()
)


def label(case: dict[str, Any]) -> str:
    """Name a case by its flavor, seed and index in the review's generator."""
    return f"{case['flavor']}-{case['seed']}-{case['idx']}"


def step(term: vt.Terminal, held: list[Row], op: dict[str, Any]) -> object:
    """Apply one recorded step and describe its observable result."""
    try:
        kind = op["op"]
        if kind == "feed":
            term.feed(bytes.fromhex(op["data"]))
            return term.take_replies()
        if kind == "obs":
            frame = term.frame
            return cells(frame), frame.cursor
        if kind == "ckpt":
            return term.checkpoint()._data
        if kind == "hold":
            frame = term.frame
            held.extend([*frame.history, *frame.grid])
        elif kind == "holdrow":
            frame = term.frame
            held.extend([*frame.grid[:1], *frame.history[:1]])
        elif kind == "resize":
            term.resize(rows=op["rows"], cols=op["cols"], reflow=op["reflow"])
    except Exception as error:  # noqa: BLE001
        return type(error).__name__
    return None


@pytest.mark.parametrize("strategy", ["cow", "copy"])
@pytest.mark.parametrize("case", CASES, ids=label)
def test_a_recorded_case_ends_where_pure_python_ends(
    strategy: str, case: dict[str, Any]
) -> None:
    """Every step answers alike, and so do the picture, sharing and checkpoint."""
    rows, cols = case["start"]
    pure, native, _ = pair_aligned(
        strategy,
        rows,
        cols,
        case["scrollback"],
        vt.Limits(**case["limits"]),
        newline_mode=case["cfg"]["newline_mode"],
    )
    held: list[list[Row]] = [[], []]
    for number, op in enumerate(case["ops"]):
        a = step(pure, held[0], op)
        b = step(native, held[1], op)
        assert a == b, (number, op["op"])
    history_same(pure, native)

    def sharing(term: vt.Terminal, keep: list[Row]) -> list[int]:
        frame = term.frame
        seen: dict[int, int] = {}
        pool = [*keep, *frame.grid, *frame.history]
        return [seen.setdefault(id(row), len(seen)) for row in pool]

    assert sharing(pure, held[0]) == sharing(native, held[1])
    assert step(pure, [], {"op": "ckpt"}) == step(native, [], {"op": "ckpt"})
