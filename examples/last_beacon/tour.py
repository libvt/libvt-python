"""Win The Last Beacon on a PTY or replay its captured screens offline."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import pathlib
import sys
import typing as t

from libvt import Limits, Snapshot, Terminal
from libvt.aio import open_pty
from libvt.style import AnsiColor
from libvt.testing import serialize_vt_snapshot

HERE = pathlib.Path(__file__).resolve().parent
RECORDING = HERE / "walkthrough.json"
START_ROWS, START_COLS = 14, 60
WIN_ROWS, WIN_COLS = 10, 45
VICTORY = "The beacon is lit!"


class Frame(t.TypedDict):
    """A viewport checkpoint and the bytes received since the last one."""

    name: str
    rows: int
    cols: int
    output: str
    screen: str


def assert_victory(view: Snapshot) -> None:
    """Check the message, style, and command prompt at the end of the game."""
    assert view.lines[-2] == VICTORY, view.lines
    ink = view[view.rows - 2, 0].style
    assert ink.bold and ink.fg == AnsiColor.GREEN, ink
    assert (view.cursor.row, view.cursor.col) == (view.rows - 1, 2)


async def play(destination: pathlib.Path | None) -> Snapshot:
    """Drive the real child and optionally save its output and size changes."""
    frames: list[Frame] = []
    offset = 0
    async with open_pty(
        (sys.executable, str(HERE / "game.py")),
        rows=START_ROWS,
        cols=START_COLS,
        limits=Limits(max_recorder_bytes=16 * 1024),
    ) as player:
        recorder = player.terminal.recorder
        assert recorder is not None

        async def capture(
            name: str, room: str, message: str, rows: int, cols: int
        ) -> Snapshot:
            nonlocal offset
            view = await player.wait_for(
                lambda screen: (
                    screen.lines[0] == f"THE LAST BEACON  |  {cols}x{rows}"
                    and screen.lines[1] == room
                    and screen.lines[-2] == message
                ),
                timeout=5,
            )
            assert (view.rows, view.cols) == (rows, cols)
            if destination is not None:
                raw = recorder.tail(recorder.total_bytes)
                assert len(raw) == recorder.total_bytes, "recording buffer overflowed"
                frames.append(
                    {
                        "name": name,
                        "rows": rows,
                        "cols": cols,
                        "output": base64.b64encode(raw[offset:]).decode("ascii"),
                        "screen": serialize_vt_snapshot(view),
                    }
                )
                offset = len(raw)
            return view

        arrival = await capture(
            "arrival",
            "Lantern Quay",
            "Find the brass key and light the beacon.",
            START_ROWS,
            START_COLS,
        )
        player.paste("take key")
        player.send_key("enter")
        await capture(
            "key", "Lantern Quay", "You take the brass key.", START_ROWS, START_COLS
        )

        player.send_key("up")
        await capture("hall", "Beacon Hall", "You go north.", START_ROWS, START_COLS)

        player.resize(rows=WIN_ROWS, cols=WIN_COLS)
        await capture("resize", "Beacon Hall", "You go north.", WIN_ROWS, WIN_COLS)

        player.paste("light beacon")
        player.send_key("enter")
        victory = await capture("win", "Beacon Hall", VICTORY, WIN_ROWS, WIN_COLS)
        assert_victory(victory)
        assert arrival.lines[1] == "Lantern Quay" and arrival.cols == START_COLS
        player.send_key("ctrl+d")
        assert await asyncio.wait_for(player.process.wait(), timeout=5) == 0

    if destination is not None:
        destination.write_text(
            json.dumps(frames, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return victory


def replay(source: pathlib.Path, chunk_size: int) -> Snapshot:
    """Feed the captured output in chunks, checking each recorded checkpoint."""
    if chunk_size < 1:
        message = "chunk size must be positive"
        raise ValueError(message)
    frames: list[Frame] = json.loads(source.read_text(encoding="utf-8"))
    terminal = Terminal(rows=START_ROWS, cols=START_COLS)
    for frame in frames:
        rows, cols = frame["rows"], frame["cols"]
        if (terminal.rows, terminal.cols) != (rows, cols):
            terminal.resize(rows=rows, cols=cols)
        chunk = base64.b64decode(frame["output"], validate=True)
        for offset in range(0, len(chunk), chunk_size):
            terminal.feed(chunk[offset : offset + chunk_size])
        assert serialize_vt_snapshot(terminal.committed) == frame["screen"], frame[
            "name"
        ]
    victory = terminal.committed
    assert_victory(victory)
    return victory


def main() -> None:
    """Run the live game, save a recording, or replay a recording."""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--record", type=pathlib.Path, help="save a live game to FILE")
    modes.add_argument(
        "--replay",
        nargs="?",
        const=RECORDING,
        type=pathlib.Path,
        metavar="FILE",
        help="replay FILE or the bundled recording",
    )
    parser.add_argument(
        "--chunk-size", type=int, default=17, help="bytes per replay feed"
    )
    args = parser.parse_args()
    if args.replay is not None:
        if args.chunk_size < 1:
            parser.error("--chunk-size must be positive")
        view = replay(args.replay, args.chunk_size)
    else:
        if sys.platform == "win32":
            parser.error("live play requires a POSIX PTY; use --replay")
        view = asyncio.run(play(args.record))
    sys.stdout.buffer.write((serialize_vt_snapshot(view) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
