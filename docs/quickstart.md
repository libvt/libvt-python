(quickstart)=

# Quickstart

Use {py:class}`~libvt.terminal.Terminal` to emulate saved output, or
{py:func}`~libvt.session.spawn` when a live child needs input and lifetime
tracking. For one-off buffer conversion or shell pipelines, start with
{doc}`one-shot helpers and the CLI <topics/cli>`.

## Install

Install `libvt` in a Python 3.12 or newer environment. For pytest and Syrupy
fixtures, install `'libvt[syrupy]'` (see the
{doc}`optional integrations guide <topics/integrations>`).

```console
$ python -m pip install libvt
```

## Keep what the application displayed

Start with `Terminal(rows, cols)`, feed bytes or text, and read immutable rows,
cells, styles, and the optional cursor from a published
{py:class}`~libvt.frame.Frame` (`term.frame`).

```python
import libvt as vt

term = vt.Terminal(rows=2, cols=8)
term.feed_text("\x1b[1;32m界!\x1b[m")
ready = term.frame
assert ready.lines == ("界!", "")
assert ready[0, 0].style.bold
assert ready[0, 0].width == 2
assert ready.cursor and ready.cursor.position == (0, 3)

term.feed(b"\r\x1b[2Kdone")
assert term.frame.lines == ("done", "")
assert ready.lines == ("界!", "")
```

The row, cell, and cursor use zero-based display coordinates, and `ready`
retains what was on screen before the second write. See the
{doc}`frame recipe <examples/terminal-basics/snapshots>` for a color repaint.

### Synchronized updates and device replies (optional)

When an application wraps a redraw in synchronized output (`?2026`),
`term.frame` stays at the previous committed publication until the hold ends,
while {py:meth}`~libvt.terminal.Terminal.working_frame` inspects the in-progress
grid. Device queries queue reply bytes for
{py:meth}`~libvt.terminal.Terminal.take_replies` in one-based coordinates:

```python
import libvt as vt

term = vt.Terminal(rows=2, cols=8)
term.feed_text("ready")
committed = term.frame

term.feed(b"\x1b[?2026h\r\x1b[2Kdone")
assert term.frame is committed
assert term.working_frame().lines == ("done", "")
term.feed(b"\x1b[?2026l\x1b[6n")
assert term.frame.lines == ("done", "")
assert term.take_replies() == b"\x1b[1;5R"
```

## Drive a program

```python
import sys

import libvt as vt

program = "print('ready'); word = input(); print('ACK:' + word[::-1])"
with vt.spawn([sys.executable, "-u", "-c", program], rows=5, cols=20) as child:
    child.wait_for("ready", timeout=15)
    with child.observe() as frames:
        child.send_line("pine")
        ack = frames.wait_for_appearance("ACK:enip", timeout=15)
    assert "ACK:enip" in ack.lines
    assert child.wait_exit(timeout=15) == 0
    assert "ACK:enip" in child.wait_eof(timeout=15).lines
```

Each `timeout` is a failure deadline. A wait returns as soon as its text
appears, so a passing run does not spend the 15 seconds. In pytest,
pass a deadline through the {fixture}`vt_timeout` fixture and set
`LIBVT_TIMEOUT_SCALE=3` to give a slow CI runner three times as long.

{py:meth}`~libvt.observation.Observer.wait_for_appearance` can recognize a publication even when the program
immediately paints over it. Exit status and final output have independent
waits. See {doc}`sessions and adapters <topics/hosting>` for input draining,
deadlines, async sessions and externally owned streams.

## Assert a physical screen

```python
from libvt import Terminal
from libvt.testing import assert_box

term = Terminal(rows=1, cols=4)
term.feed_text("\x1b[1;32m界!\x1b[m")
assert_box(term, "┌────┐\n│界! │\n└────┘", cursor=(0, 3))
```

Download and run the {ref}`Syrupy fixture test <save-a-snapshot-with-pytest>`
to save a styled wide cell and compare it on later runs. See
{doc}`Test a full-screen program <topics/full-screen-programs>` for curses,
readline, and fzf drivers, and {doc}`Replay a failed test <topics/failure-replay>`
to save and inspect the raw wire bytes behind a mismatch.
