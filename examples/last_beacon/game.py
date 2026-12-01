"""Play The Last Beacon, an original game written for libvt's examples."""

from __future__ import annotations

import argparse
import os
import select
import signal
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

TITLE = "THE LAST BEACON"
QUAY, HALL, CHART = "Lantern Quay", "Beacon Hall", "Chart Room"
ROOMS = {
    QUAY: ("The shore light has gone dark.", {"north": HALL, "east": CHART}),
    HALL: ("A brass lock holds the wick.", {"south": QUAY}),
    CHART: ("A chalk arrow points north from the quay.", {"west": QUAY}),
}
WIN = "The beacon is lit!"
HELP = "take key / north / light beacon / quit"
QUIT = {"quit", "exit"}


@dataclass
class Game:
    """Track the room, brass key, and the last action's result."""

    room: str = QUAY
    has_key: bool = False
    lit: bool = False
    message: str = "Find the brass key and light the beacon."

    def move(self, direction: str) -> None:
        """Move through an exit from the current room."""
        destination = ROOMS[self.room][1].get(direction)
        if destination is None:
            self.message = "There is no passage that way."
        else:
            self.room = destination
            self.message = f"You go {direction}."

    def act(self, command: str) -> None:
        """Apply a typed command or an arrow movement."""
        match " ".join(command.lower().split()).removeprefix("go "):
            case "north" | "south" | "east" | "west" as direction:
                self.move(direction)
            case "take key" if self.has_key:
                self.message = "You already carry the brass key."
            case "take key" if self.room == QUAY:
                self.has_key = True
                self.message = "You take the brass key."
            case "take key":
                self.message = "There is no brass key here."
            case "light beacon" if self.room != HALL:
                self.message = "The lamp is in Beacon Hall."
            case "light beacon" if not self.has_key:
                self.message = "You need the brass key."
            case "light beacon":
                self.lit = True
                self.message = WIN
            case "help":
                self.message = HELP
            case _:
                self.message = "Unknown command. Type help."

    def lines(self) -> tuple[str, ...]:
        """Return the room, exits, visible key, and inventory."""
        description, exits = ROOMS[self.room]
        key_here = self.room == QUAY and not self.has_key
        return (
            self.room,
            description,
            "Exits: " + ", ".join(exits),
            "On the stones: " + ("a brass key" if key_here else "nothing"),
            "Pack: " + ("brass key" if self.has_key else "empty"),
            "Beacon: " + ("lit" if self.lit else "dark"),
        )


class Editor:
    """Read ASCII commands, application arrows, and bracketed paste."""

    def __init__(self) -> None:
        self.text = ""
        self.escape = ""
        self.pasting = False

    def feed(self, data: bytes) -> Iterator[str]:
        """Yield each complete command while retaining a partly typed line."""
        for char in data.decode("ascii", errors="ignore"):
            if char == "\x1b":
                self.escape = char
            elif self.escape:
                self.escape += char
                if self.escape in {"\x1b[", "\x1bO"}:
                    continue
                if not "@" <= char <= "~" and len(self.escape) < 16:
                    continue
                sequence, self.escape = self.escape, ""
                match sequence:
                    case "\x1b[200~":
                        self.pasting = True
                    case "\x1b[201~":
                        self.pasting = False
                    case _ if not self.pasting and not self.text:
                        directions = {
                            "A": "north",
                            "B": "south",
                            "C": "east",
                            "D": "west",
                        }
                        if sequence[:-1] in {"\x1b[", "\x1bO"} and char in directions:
                            yield directions[char]
            elif self.pasting:
                if len(self.text) < 120 and (char.isprintable() or char.isspace()):
                    self.text += char if char.isprintable() else " "
            elif char in "\x03\x04":
                yield "quit"
            elif char in "\r\n":
                command, self.text = self.text.strip(), ""
                if command:
                    yield command
            elif char in "\b\x7f":
                self.text = self.text[:-1]
            elif char.isprintable() and len(self.text) < 120:
                self.text += char


def redraw(game: Game, draft: str, size: os.terminal_size) -> None:
    """Redraw the alternate screen with dimensions read by the child."""
    columns, rows = size
    columns, rows = columns or 80, rows or 24
    header = f"{TITLE}  |  {columns}x{rows}"
    lines = [("1;36", header), ("1;33", game.room)]
    lines.extend(("0", line) for line in game.lines()[1:])
    lines.append(("2", "Arrows move. Type help or quit."))
    display = [
        f"\x1b[{row};1H\x1b[{style}m{text[:columns]}\x1b[0m"
        for row, (style, text) in enumerate(lines[: max(0, rows - 2)], 1)
    ]
    if rows > 1:
        style = "1;32" if game.message == WIN else "0"
        display.append(
            f"\x1b[{rows - 1};1H\x1b[{style}m{game.message[:columns]}\x1b[0m"
        )
    prompt = ("> " + draft[-max(1, columns - 3) :])[:columns]
    display.append(f"\x1b[{rows};1H\x1b[1;36m{prompt}\x1b[0m")
    sys.stdout.write("\x1b[?2026h\x1b[H\x1b[2J" + "".join(display) + "\x1b[?2026l")
    sys.stdout.flush()


@contextmanager
def raw_terminal() -> Generator[None]:
    """Restore terminal modes and the primary screen on exit."""
    if sys.platform == "win32":
        message = "Full-screen play requires a POSIX terminal"
        raise NotImplementedError(message)

    import termios
    import tty

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    def stop(*_args: object) -> None:
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        tty.setraw(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?1h\x1b[?2004h")
        sys.stdout.flush()
        yield
    finally:
        try:
            sys.stdout.write("\x1b[?2026l\x1b[0m\x1b[?2004l\x1b[?1l\x1b[?1049l")
            sys.stdout.flush()
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
            signal.signal(signal.SIGTERM, previous)


def play() -> None:
    """Play on a local POSIX terminal with arrows and a command prompt."""
    game, editor = Game(), Editor()
    fd = sys.stdin.fileno()
    with raw_terminal():
        size = os.get_terminal_size(sys.stdout.fileno())
        redraw(game, editor.text, size)
        while True:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                data = os.read(fd, 4096)
                if not data:
                    return
                for command in editor.feed(data):
                    if command.lower() in QUIT:
                        return
                    game.act(command)
            current_size = os.get_terminal_size(sys.stdout.fileno())
            if ready or current_size != size:
                size = current_size
                redraw(game, editor.text, size)


def transcript() -> None:
    """Play by typing one command per line on any supported Python."""
    game = Game()
    sys.stdout.write(TITLE + "\n")
    while True:
        sys.stdout.write("\n".join((*game.lines(), game.message)) + "\n")
        sys.stdout.flush()
        try:
            command = input("> ").strip()
        except EOFError:
            return
        if command.lower() in QUIT:
            return
        game.act(command)


def main() -> None:
    """Use a full-screen POSIX terminal, with line input elsewhere."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transcript", action="store_true", help="use one command per line"
    )
    args = parser.parse_args()
    try:
        if (
            args.transcript
            or os.name != "posix"
            or not sys.stdin.isatty()
            or not sys.stdout.isatty()
        ):
            transcript()
        else:
            play()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
