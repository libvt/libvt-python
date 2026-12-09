"""Two live terminal panes with focus, addressed input and pane-local CPRs."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import sys
from collections import abc

import libvt
from libvt.backends import PosixPty
from libvt.frame import Position, Rect, Revision, Size
from libvt.surface import Surface, diff_vt

_PANE_SIZE = Size(6, 28)
_SLOT = Rect(0, 0, *_PANE_SIZE)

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
    if char==b"~":
        cols=os.get_terminal_size().columns
        os.write(1,(f"\x1b[4;{cols-3}H\x1b[1;44m界\x1b[m"
                    f"\x1b[5;1H{name} ACK ~\x1b[6;{cols}H").encode())
        continue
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
        rows, cols = _PANE_SIZE
        self.size = Size(rows, 2 * cols + 1)
        self._surface = Surface(*self.size)
        divider = libvt.Terminal(rows=rows, cols=1)
        divider.feed_text("\r\n".join("│" for _ in range(rows)))
        self._surface.blit(
            dataclasses.replace(divider.frame, cursor=None), Position(0, cols)
        )
        self._background = self._surface.to_frame()
        self._composed: tuple[str, Revision, Revision] | None = None
        self._drawn: libvt.Frame | None = None

    @property
    def frame(self) -> libvt.Frame:
        """Compose both pane frames with the focused pane cursor."""
        left, right = self.panes["left"].frame, self.panes["right"].frame
        state = self.focus, left.revision, right.revision
        if self._composed != state:
            self._surface.blit(self._background)
            panes = (("left", left, 0), ("right", right, _PANE_SIZE.cols + 1))
            for name, frame, col in sorted(
                panes, key=lambda pane: pane[0] == self.focus
            ):
                if name != self.focus:
                    frame = dataclasses.replace(frame, cursor=None)
                self._surface.blit(frame, Position(0, col), src_rect=_SLOT)
            self._composed = state
        return self._surface.to_frame()

    def draw(self, emit: abc.Callable[[bytes], None]) -> libvt.Frame:
        """Write one VT patch and remember the frame accepted by the display."""
        frame = self.frame
        emit(diff_vt(self._drawn, frame))
        self._drawn = frame
        return frame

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
        display = libvt.Terminal(rows=mux.size.rows, cols=mux.size.cols)

        def paint(wire: bytes) -> None:
            display.feed(wire)
            if args.interactive:
                sys.stdout.buffer.write(wire)
                sys.stdout.buffer.flush()

        mux.draw(paint)
        mux.send("a")
        mux.panes["left"].wait_for("left ACK a", timeout=5)
        mux.draw(paint)
        mux.select("right")
        mux.send("b")
        mux.panes["right"].wait_for("right ACK b", timeout=5)
        composition = mux.draw(paint)
        assert display.frame.grid == composition.grid
        assert display.frame.cursor == composition.cursor
        assert composition.cursor is not None
        assert composition[0, _PANE_SIZE.cols].text == "│"
        assert composition.cursor.position.col > _PANE_SIZE.cols
        assert (
            "ACK b" not in mux.panes["left"].frame.text
            and "ACK a" not in mux.panes["right"].frame.text
        )
        if not args.interactive:
            mux.select("left")
            pane = mux.panes["left"]
            cols = _PANE_SIZE.cols + 3
            pane.resize(rows=_PANE_SIZE.rows, cols=cols)
            mux.send("~")
            source = pane.wait_for(
                lambda f: (
                    f.cursor is not None
                    and f.cursor.position == (5, cols - 1)
                    and "left ACK ~" in f.lines
                ),
                timeout=5,
            )
            frame = mux.draw(paint)
            assert source[3, _PANE_SIZE.cols - 1].text == "界"
            edge = frame[3, _PANE_SIZE.cols - 1]
            assert (
                edge.text == " "
                and edge.style.bg == source[3, _PANE_SIZE.cols - 1].style.bg
            )
            assert (
                frame[3, _PANE_SIZE.cols].text == "│"
                and frame.cursor
                and not frame.cursor.visible
            )
            assert (
                display.frame.grid == frame.grid
                and display.frame.cursor == frame.cursor
            )
            sys.stdout.write("\n".join(display.frame.display_lines) + "\n")
        if args.interactive:
            prompt = (
                f"\x1b[{mux.size.rows + 1};1H\x1b[2Kmux [left/right, letter, quit]> "
            )
            while (command := input(prompt)) != "quit":
                if command in mux.panes:
                    mux.select(command)
                elif len(command) == 1:
                    with mux.panes[mux.focus].observe() as seen:
                        mux.send(command)
                        seen.wait_for(mux.focus + " ACK " + command, timeout=2)
                mux.draw(paint)
        for proc in mux.panes.values():
            proc.send_text("!")
            assert proc.wait_exit(timeout=5) == 0
            proc.wait_eof(timeout=5)


if __name__ == "__main__":
    main()
