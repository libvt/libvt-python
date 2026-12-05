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
from libvt.modes import Mode
from libvt.recorder import FlightRecorder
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
    if view.rows < 2:
        msg = f"Expected at least 2 rows in the victory frame, got {view.rows}"
        raise ValueError(msg)
    if view.lines[-2] != VICTORY:
        msg = f"Expected {VICTORY!r} in the victory frame, got {view.lines[-2]!r}"
        raise ValueError(msg)
    message_cells = view[view.rows - 2][: len(VICTORY)]
    for cell in message_cells:
        if not cell.style.bold or cell.style.fg != AnsiColor.GREEN:
            msg = f"Victory message has the wrong style: {cell.style}"
            raise ValueError(msg)
    if (view.cursor.row, view.cursor.col) != (view.rows - 1, 2):
        msg = "Victory frame cursor moved away from the command prompt"
        raise ValueError(msg)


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
        if not isinstance(recorder, FlightRecorder):
            msg = "Recording requires a FlightRecorder"
            raise TypeError(msg)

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
            if (view.rows, view.cols) != (rows, cols):
                msg = f"Expected {cols}x{rows} at checkpoint {name!r}"
                raise ValueError(msg)
            if destination is not None:
                raw = recorder.tail(recorder.total_bytes)
                if len(raw) != recorder.total_bytes:
                    msg = "The recording buffer filled before the checkpoint"
                    raise ValueError(msg)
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
        if Mode.DECCKM not in arrival.modes:
            msg = "Expected DECCKM cursor-key mode to be enabled by the game"
            raise ValueError(msg)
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
        if arrival.lines[1] != "Lantern Quay" or arrival.cols != START_COLS:
            msg = "The saved arrival frame changed during the game"
            raise ValueError(msg)
        player.send_key("ctrl+d")
        status = await asyncio.wait_for(player.process.wait(), timeout=5)
        if status:
            msg = f"The game exited with status {status}"
            raise ChildProcessError(msg)

    if destination is not None:
        destination.write_text(
            json.dumps(frames, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return victory


def _is_frame(value: object) -> t.TypeGuard[Frame]:
    if not isinstance(value, dict):
        return False
    return (
        isinstance(value.get("name"), str)
        and isinstance(value.get("output"), str)
        and isinstance(value.get("screen"), str)
        and type(value.get("rows")) is int
        and value["rows"] > 0
        and type(value.get("cols")) is int
        and value["cols"] > 0
    )


def replay(source: pathlib.Path, chunk_size: int) -> Snapshot:
    """Feed the captured output in chunks, checking each recorded checkpoint."""
    if chunk_size < 1:
        message = "chunk size must be positive"
        raise ValueError(message)
    frames: object = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(frames, list) or not frames:
        msg = "A recording must contain at least one checkpoint"
        raise ValueError(msg)
    terminal = Terminal(rows=START_ROWS, cols=START_COLS)
    for number, frame in enumerate(frames, 1):
        if not _is_frame(frame):
            msg = f"Invalid checkpoint {number} in {source}"
            raise ValueError(msg)
        rows, cols = frame["rows"], frame["cols"]
        if (terminal.rows, terminal.cols) != (rows, cols):
            terminal.resize(rows=rows, cols=cols)
        chunk = base64.b64decode(frame["output"], validate=True)
        for offset in range(0, len(chunk), chunk_size):
            terminal.feed(chunk[offset : offset + chunk_size])
        if serialize_vt_snapshot(terminal.committed) != frame["screen"]:
            msg = f"Screen differs at checkpoint {frame['name']!r}"
            raise ValueError(msg)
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
        try:
            view = replay(args.replay, args.chunk_size)
        except (OSError, ValueError) as error:
            parser.exit(1, f"{parser.prog}: {error}\n")
    else:
        if sys.platform == "win32":
            parser.error("live play requires a POSIX PTY; use --replay")
        view = asyncio.run(play(args.record))
    sys.stdout.buffer.write((serialize_vt_snapshot(view) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
