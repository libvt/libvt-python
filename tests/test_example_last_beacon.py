"""Tests for the bundled ``examples/last_beacon`` interactive walkthrough."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import types

import pytest

from libvt import Terminal
from libvt.input import KeyEvent
from libvt.modes import Mode

_EXAMPLE_DIR = pathlib.Path(__file__).resolve().parents[1] / "examples" / "last_beacon"


def _load_example(name: str) -> types.ModuleType:
    module_name = f"_last_beacon_{name}"
    path = _EXAMPLE_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous
    return module


def test_last_beacon_replay_assert_victory_and_validation(
    tmp_path: pathlib.Path,
) -> None:
    """Exercise replay determinism, full-span victory checks, and schema rejection."""
    tour = _load_example("tour")
    bundled = _EXAMPLE_DIR / "walkthrough.json"

    snap_1 = tour.replay(bundled, chunk_size=1)
    snap_17 = tour.replay(bundled, chunk_size=17)
    assert snap_1.lines == snap_17.lines
    assert (snap_1.rows, snap_1.cols) == (10, 45)
    assert Mode.DECCKM in snap_1.modes

    # 1-row snapshot raises ValueError instead of uncaught IndexError.
    tiny = Terminal(rows=1, cols=20)
    tiny.feed(b"The beacon is lit!")
    with pytest.raises(ValueError, match="at least 2 rows"):
        tour.assert_victory(tiny.committed)

    # Wrong text, red style, partial-span style, and moved cursor all fail.
    bad_wrong = Terminal(rows=3, cols=24)
    bad_wrong.feed(b"\x1b[2;1H\x1b[1;32mNot lit!\x1b[0m\x1b[3;3H")
    with pytest.raises(ValueError, match="Expected 'The beacon is lit!'"):
        tour.assert_victory(bad_wrong.committed)

    bad_red = Terminal(rows=3, cols=24)
    bad_red.feed(b"\x1b[2;1H\x1b[1;31mThe beacon is lit!\x1b[0m\x1b[3;3H")
    with pytest.raises(ValueError, match="wrong style"):
        tour.assert_victory(bad_red.committed)

    bad_partial = Terminal(rows=3, cols=24)
    bad_partial.feed(b"\x1b[2;1H\x1b[1;32mT\x1b[0mhe beacon is lit!\x1b[3;3H")
    with pytest.raises(ValueError, match="wrong style"):
        tour.assert_victory(bad_partial.committed)

    bad_cursor = Terminal(rows=3, cols=24)
    bad_cursor.feed(b"\x1b[2;1H\x1b[1;32mThe beacon is lit!\x1b[0m\x1b[3;1H")
    with pytest.raises(ValueError, match="cursor moved"):
        tour.assert_victory(bad_cursor.committed)

    # Invalid chunk_size and malformed recordings are rejected cleanly.
    with pytest.raises(ValueError, match="positive"):
        tour.replay(bundled, chunk_size=0)

    for payload in (
        "[]",
        "{}",
        "[{}]",
        json.dumps(
            [{"name": "a", "rows": True, "cols": 10, "output": "", "screen": ""}]
        ),
        json.dumps(
            [{"name": "a", "rows": 2, "cols": 10, "output": "!!!", "screen": ""}]
        ),
    ):
        bad_file = tmp_path / "bad.json"
        bad_file.write_text(payload, encoding="utf-8")
        with pytest.raises(ValueError):  # noqa: PT011 - covers JSON/base64/schema errors
            tour.replay(bad_file, chunk_size=1)

    cli_bad_chunk = subprocess.run(
        [
            sys.executable,
            str(_EXAMPLE_DIR / "tour.py"),
            "--replay",
            "--chunk-size",
            "0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_bad_chunk.returncode == 2
    assert "--chunk-size must be positive" in cli_bad_chunk.stderr


def test_last_beacon_game_editor_and_win32_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise split-byte CSI/SS3/paste input and Windows raw_terminal guard."""
    game = _load_example("game")
    editor = game.Editor()

    # Split SS3 Up (\x1bOA) and CSI Down (\x1b[B) one byte at a time.
    commands: list[str] = []
    for byte in b"\x1bOA\x1b[B":
        commands.extend(editor.feed(bytes([byte])))
    assert commands == ["north", "south"]

    # Bracketed paste, backspace, enter, and Ctrl-D.
    pasted = list(editor.feed(b"\x1b[200~take keyx\x1b[201~\x7f\r\x04"))
    assert pasted == ["take key", "quit"]

    # Windows guard rejects raw_terminal() cleanly.
    monkeypatch.setattr(sys, "platform", "win32")
    with (
        pytest.raises(NotImplementedError, match="POSIX terminal"),
        game.raw_terminal(),
    ):
        pass


@pytest.mark.skipif(os.name != "posix", reason="live PTY tour requires POSIX")
def test_last_beacon_live_matches_bundled_walkthrough(tmp_path: pathlib.Path) -> None:
    """Verify live game.py matches bundled walkthrough.json and DECCKM encoding."""
    # Verify libvt encodes Up as SS3 (\x1bOA) when DECCKM is enabled.
    term = Terminal(rows=14, cols=60)
    term.feed(b"\x1b[?1h")
    assert term.encode(KeyEvent("up")) == b"\x1bOA"

    trace = tmp_path / "recorded.json"
    run = subprocess.run(
        [
            sys.executable,
            "-O",
            str(_EXAMPLE_DIR / "tour.py"),
            "--record",
            str(trace),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "The beacon is lit!" in run.stdout

    recorded = json.loads(trace.read_text(encoding="utf-8"))
    bundled = json.loads(
        (_EXAMPLE_DIR / "walkthrough.json").read_text(encoding="utf-8")
    )
    assert [(f["name"], f["rows"], f["cols"], f["screen"]) for f in recorded] == [
        (f["name"], f["rows"], f["cols"], f["screen"]) for f in bundled
    ]
