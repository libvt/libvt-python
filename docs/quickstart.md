(quickstart)=

# Quickstart

Use {py:class}`~libvt.terminal.Terminal` to emulate saved output. Use
{py:func}`~libvt.session.spawn` when you also need a live child's input and lifetime.

## Install

From this edition's checkout or unpacked source distribution, install the
package in a Python 3.12 or newer environment. The optional Syrupy extra
also installs the fixtures in {py:mod}`libvt.contrib.pytest`. The
{doc}`optional integrations guide <topics/integrations>` covers native tmux,
explicit plugin loading and the C scanner.

```console
$ python -m pip install '.[syrupy]'
```

## Keep what the application displayed

```python
import libvt as vt

term = vt.Terminal(rows=2, cols=8)
term.feed_text("\x1b[1;32m界!\x1b[m")
ready = term.frame
assert ready.lines == ("界!", "")
assert ready[0, 0].style.bold
assert ready[0, 0].width == 2
assert ready.cursor and ready.cursor.position == (0, 3)

term.feed(b"\x1b[?2026h\r\x1b[2Kdone")
assert term.frame is ready
assert term.working_frame().lines == ("done", "")
term.feed(b"\x1b[?2026l\x1b[6n")
assert term.frame.lines == ("done", "")
assert term.take_replies() == b"\x1b[1;5R"
```

The row, cell and cursor use zero-based display coordinates. The wire reply
uses the terminal protocol's one-based coordinates. A published {py:class}`~libvt.frame.Frame` stays
readable after subsequent output. See the {doc}`frame recipe <examples/terminal-basics/snapshots>` for a repaint with color and styles.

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
appears, so a passing run does not spend the 15 seconds. The README example
uses 5 seconds for the same program, and neither value is tuned. In pytest,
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
to save a styled wide cell and compare it on later runs.
{doc}`Replay a failed test <topics/failure-replay>` shows how to save the
input leading up to a mismatch.
