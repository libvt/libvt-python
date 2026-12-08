"""Two live terminal panes with focus, addressed input and pane-local CPRs."""

from __future__ import annotations

import argparse
import contextlib
import sys

import libvt
from libvt.backends import PosixPty
from libvt.contrib.tmux import Layout, compose
from libvt.frame import Rect, Size

_PANE_SIZE = Size(6, 28)

_WORKER = r"""
import os, sys
name=sys.argv[1]
row,col=((2,3) if name=="left" else (3,5))
os.write(1,f"\x1b[{row};{col}H\x1b[6n".encode())
reply=b""
while not reply.endswith(b"R"): reply+=os.read(0,1)
os.write(1,b"\x1b[2J\x1b[H"+name.encode()+b" CPR "+reply.hex().encode()+b"\r\nREADY")
while char:=os.read(0,1):
    if char==b"!": break
    os.write(1,b"\r\n"+name.encode()+b" ACK "+char)
"""


class Multiplexer:
    """Two independent terminal processes and a focused pane compositor."""

    def __init__(self, stack: contextlib.ExitStack) -> None:
        self.panes = {
            name: stack.enter_context(
                libvt.spawn(
                    [sys.executable, "-u", "-c", _WORKER, name],
                    rows=_PANE_SIZE.rows,
                    cols=_PANE_SIZE.cols,
                    backend=PosixPty(mode="raw"),
                )
            )
            for name in ("left", "right")
        }
        self.focus = "left"

    @property
    def frame(self) -> libvt.Frame:
        """Compose both pane frames with the focused pane cursor."""
        rows, cols = _PANE_SIZE
        right = cols + 1
        return compose(
            Layout(
                Size(rows, right + cols),
                (
                    ("left", Rect(0, 0, rows, cols)),
                    ("right", Rect(0, right, rows, cols)),
                ),
                self.focus,
            ),
            self.panes,
        )

    def select(self, name: str) -> None:
        """Change the pane that receives subsequent input."""
        if name not in self.panes:
            raise KeyError(name)
        self.focus = name

    def send(self, key: str) -> None:
        """Submit text to the focused pane."""
        self.panes[self.focus].send_text(key)


def main() -> None:
    """Run the two-pane child acknowledgment and focus demonstration."""
    p = argparse.ArgumentParser()
    p.add_argument("--interactive", action="store_true")
    args = p.parse_args()
    with contextlib.ExitStack() as stack:
        mux = Multiplexer(stack)
        for name, reply in (("left", b"\x1b[2;3R"), ("right", b"\x1b[3;5R")):
            frame = mux.panes[name].wait_for("READY", timeout=5)
            assert name + " CPR " + reply.hex() in frame.lines
        mux.send("a")
        mux.panes["left"].wait_for("left ACK a", timeout=5)
        mux.select("right")
        mux.send("b")
        mux.panes["right"].wait_for("right ACK b", timeout=5)
        composition = mux.frame
        assert composition.cursor is not None
        assert composition[0, _PANE_SIZE.cols].text == "│"
        assert composition.cursor.position.col > _PANE_SIZE.cols
        assert (
            "ACK b" not in mux.panes["left"].frame.text
            and "ACK a" not in mux.panes["right"].frame.text
        )
        sys.stdout.write("\n".join(composition.display_lines) + "\n")
        if args.interactive:
            sys.stdout.write(
                "Enter left or right to focus a pane, one letter to send, or quit.\n"
            )
            while (command := input("mux> ")) != "quit":
                if command in mux.panes:
                    mux.select(command)
                elif len(command) == 1:
                    with mux.panes[mux.focus].observe() as seen:
                        mux.send(command)
                        seen.wait_for(mux.focus + " ACK " + command, timeout=2)
                sys.stdout.write(mux.frame.text + "\n")
        for proc in mux.panes.values():
            proc.send_text("!")
            assert proc.wait_exit(timeout=5) == 0
            proc.wait_eof(timeout=5)


if __name__ == "__main__":
    main()
