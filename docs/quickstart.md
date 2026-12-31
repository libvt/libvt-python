(quickstart)=

# Quickstart

Use {py:class}`~libvt.terminal.Terminal` to parse ANSI output into a virtual
screen, or {py:func}`~libvt.session.spawn` to run and drive a CLI or TUI.
For one-shot text extraction or shell pipes, see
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
{doc}`frame recipe <examples/terminal-basics/snapshots>` for a color repaint,
or {doc}`protocols <topics/protocols>` and {doc}`publications <topics/publications>`
for synchronized updates (`?2026`) and device query replies.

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

Each `timeout` is a failure deadline — passing waits return immediately.
In pytest, pass deadlines through {fixture}`vt_timeout` and set
`LIBVT_TIMEOUT_SCALE=3` for slow CI runners.
{py:meth}`~libvt.observation.Observer.wait_for_appearance` can catch a message
in a published frame even after a later redraw replaces it. Text overwritten
before publication can escape the observer. See
{doc}`Wait for a transient repaint <topics/session-waits>` for both cases and
{doc}`sessions and adapters <topics/hosting>` for async sessions and external streams.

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
readline, mouse input, and fzf. See
{doc}`Replay a failed test <topics/failure-replay>` to save and inspect the raw
wire bytes behind a mismatch.
