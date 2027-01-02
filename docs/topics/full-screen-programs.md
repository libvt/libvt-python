(topics-testing-fzf)=

# Test a full-screen program

Start the program on a pseudo-terminal, wait for the screen that shows it is
ready, send input, wait for the screen it produces, then wait for the exit.
The recipes below run that handshake against a `readline` prompt, a
`curses` menu, a mouse-driven menu and, when it is installed, `fzf`. The
documentation suite runs each recipe.

## Wait before you send

A program reads keys only after it has set up its terminal. Keys that arrive
earlier can be lost or echoed twice. Wait for text the program draws once it is
ready, such as a prompt, and send after that. Then wait for the effect of the
keys and assert on it. Do not wait for a fixed time.

Each `timeout` is a failure deadline before {py:exc}`~libvt.errors.WaitTimeout` —
passing waits return as soon as their text appears. See {ref}`scale-wait-deadlines`
to lengthen every deadline on a slow machine.

## Complete a command with readline

`input()` reads through `readline` when a terminal is attached, so Tab
completion works in the child. Open an observer before sending keys to keep
the {doc}`published frames <session-waits>` that show the completion. Read the
result from the prompt's row. PyPy's `readline` draws its prompt one row lower
than CPython's.

```{doctest}
:skipif: __import__("sys").platform == "win32"

>>> import sys
>>> import libvt as vt
>>> child = '''
... import readline
... words = ["help", "hello", "history"]
... def complete(text, state):
...     hits = [word for word in words if word.startswith(text)]
...     return hits[state] if state < len(hits) else None
... readline.set_completer(complete)
... if "libedit" in (readline.__doc__ or ""):
...     readline.parse_and_bind("bind ^I rl_complete")
... else:
...     readline.parse_and_bind("tab: complete")
... print("RAN:" + input("cmd> "))
... '''
>>> with vt.spawn([sys.executable, "-c", child], rows=6, cols=40) as program:
...     prompt = program.wait_for("cmd> ", timeout=15)
...     with program.observe() as seen:
...         program.send_text("hell")
...         program.send_key("tab")
...         completed = seen.wait_for_appearance("hello", timeout=15)
...     program.send_key("enter")
...     status = program.wait_exit(timeout=15)
...     final = program.wait_eof(timeout=15)
>>> row = prompt.cursor.row
>>> completed.lines[row]
'cmd> hello'
>>> status, final.lines[row + 1]
(0, 'RAN:hello')
```

## Choose from a curses menu

`curses` draws on the alternate screen and highlights the current row with
reverse video. Read the highlight from the cell's style, not from the text.
Wait for the state you will assert: a program's output can arrive in several
reads, so the title is on the screen before the highlight is painted. When the
program exits, the terminal returns to the primary screen, so read its final
output with {py:meth}`~libvt.session.Session.wait_eof`.

```{doctest}
:skipif: __import__("sys").platform == "win32"

>>> import sys
>>> import libvt as vt
>>> child = '''
... import curses
... ITEMS = ["alpha", "beta", "gamma"]
... def main(stdscr):
...     curses.curs_set(0)
...     stdscr.keypad(True)
...     pick = 0
...     while True:
...         stdscr.erase()
...         stdscr.addstr(0, 0, "Pick one:")
...         for row, name in enumerate(ITEMS):
...             look = curses.A_REVERSE if row == pick else curses.A_NORMAL
...             stdscr.addstr(row + 1, 0, "  " + name, look)
...         stdscr.refresh()
...         key = stdscr.getch()
...         if key == curses.KEY_DOWN:
...             pick = min(pick + 1, len(ITEMS) - 1)
...         elif key in (10, 13, curses.KEY_ENTER):
...             return ITEMS[pick]
... print("CHOSE:" + curses.wrapper(main))
... '''
>>> with vt.spawn([sys.executable, "-c", child], rows=6, cols=30) as program:
...     menu = program.wait_for(lambda frame: frame[1, 2].style.reverse, timeout=15)
...     program.send_key("down")
...     moved = program.wait_for(
...         lambda frame: frame[2, 2].style.reverse and not frame[1, 2].style.reverse,
...         timeout=15,
...     )
...     program.send_key("enter")
...     status = program.wait_exit(timeout=15)
...     final = program.wait_eof(timeout=15)
>>> menu.lines[0], menu.buffer_kind, menu[1, 2].style.reverse
('Pick one:', 'alternate', True)
>>> moved.lines[2], moved[1, 2].style.reverse
('  beta', False)
>>> status, final.lines[0]
(0, 'CHOSE:beta')
```

## Click a label that appears twice

Both rows have an `[Open]` button. Wait for the menu's final `Ready` marker,
then use {py:meth}`~libvt.frame.Region.find_cells` on that frame. Keep only
matches on the Tokyo row. Fail before sending input if the row has no button
or more than one. The assertion shows the matching spans and menu rows.

The two wide characters in `東京` occupy four cells. The `e` and combining
accent occupy one. The button starts at display column 10, although Python
finds the opening bracket at string index 9. Pass the zero-based row and
column to {py:class}`~libvt.input.Mouse`. The POSIX child checks both reports
for the one-based column 11 and row 3.

```python
import asyncio
import sys

import pytest

from libvt import Frame
from libvt.frame import Position
from libvt.input import Mouse

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX tty")
MENU = r"""
import os
import sys
import tty

tty.setraw(0)
os.write(1, b"\x1b[?1000h\x1b[?1006h")
os.write(1, "Store\r\nParis     [Open]\r\n東京 cafe\u0301 [Open]\r\nReady".encode())
expected = b"\x1b[<0;11;3M\x1b[<0;11;3m"
received = sys.stdin.buffer.read(len(expected))
assert received == expected, received
os.write(1, b"\r\nOpened Tokyo")
"""
argv = [sys.executable, "-c", MENU]


def open_button(frame: Frame, prefix: str) -> Position:
    hits = [
        span
        for span in frame.find_cells("[Open]")
        if frame[span.row].text.startswith(prefix)
    ]
    assert len(hits) == 1, (prefix, hits, frame.lines)
    return Position(hits[0].row, hits[0].start)


def test_click(vt_spawn, vt_timeout):
    child = vt_spawn(argv, rows=6, cols=40)
    menu = child.wait_for("Ready", timeout=vt_timeout(5))
    point = open_button(menu, "東京 ")
    assert point == (2, 10)
    assert menu[point.row].text.index("[Open]") == 9
    with child.observe() as seen:
        child.send_event(Mouse("press", point, "left"))
        child.send_event(Mouse("release", point, "left"))
        seen.wait_for_appearance("Opened Tokyo", timeout=vt_timeout(5))
    assert child.wait_exit(timeout=vt_timeout(5)) == 0


def test_async_click(vt_async_spawn, vt_timeout):
    async def drive():
        async with vt_async_spawn(argv, rows=6, cols=40) as child:
            menu = await child.wait_for("Ready", timeout=vt_timeout(5))
            point = open_button(menu, "東京 ")
            async with child.observe() as seen:
                await child.send_event(Mouse("press", point, "left"))
                await child.send_event(Mouse("release", point, "left"))
                await seen.wait_for_appearance("Opened Tokyo", timeout=vt_timeout(5))
            assert await child.wait_exit(timeout=vt_timeout(5)) == 0

    asyncio.run(drive())
```

The menu stays still and keeps mouse tracking enabled until it receives
both events. Each {py:meth}`~libvt.session.Process.send_event` uses the modes
in effect when the session accepts that event. If the child disables tracking
after the press, the release sends no bytes. Wait for the application's
response to check which action it took. See the {doc}`input guide <input>` for
mouse coordinates and how to submit events.

## Filter a list with fzf

`fzf` is a separate program. Run this recipe only where it is installed; the
documentation suite skips it on a machine without `fzf`. The options keep the
screen free of color and box-drawing characters and make `fzf` use the whole
terminal.

```{doctest}
:skipif: __import__("sys").platform == "win32" or __import__("shutil").which("fzf") is None

>>> import shutil
>>> import sys
>>> import libvt as vt
>>> if sys.platform != "win32" and shutil.which("fzf"):
...     command = "printf 'apple\nbanana\ncherry\n' | fzf --height=100% --no-mouse --no-color --no-unicode"
...     with vt.spawn(["sh", "-c", command], rows=8, cols=40) as program:
...         listing = program.wait_for("banana", timeout=15)
...         program.send_text("che")
...         narrowed = program.wait_for(
...             lambda frame: any(line.startswith("> cherry") for line in frame.lines),
...             timeout=15,
...         )
...         program.send_key("enter")
...         assert program.wait_exit(timeout=15) == 0
...         assert "cherry" in program.wait_eof(timeout=15).lines
```

## Write the same test for pytest

{fixture}`vt_spawn` starts the child inside the test and
reaps it afterwards. With `--vt-replay-dir` a failed
{py:func}`~libvt.testing.assert_box` records the frame and crop it compared.
An ordinary assertion, including a Syrupy comparison, saves the session
through its last recorded output. Keep a mark in a recording to revisit
a brief acknowledgment. Pass each deadline through
{fixture}`vt_timeout` so one setting can lengthen them all. You can also send a
line and Enter separately, or call `send_line()` to type the text and press
Enter.

```python
import sys

import pytest

PROGRAM = """
import readline
print("RAN:" + input("cmd> "))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="readline needs a POSIX terminal")
def test_readline_prompt(vt_spawn, vt_timeout):
    program = vt_spawn([sys.executable, "-c", PROGRAM], rows=4, cols=30)
    program.wait_for("cmd> ", timeout=vt_timeout(5))
    program.send_text("go")
    program.send_key("enter")
    assert program.wait_exit(timeout=vt_timeout(5)) == 0
    assert "RAN:go" in program.wait_eof(timeout=vt_timeout(5)).lines
```

The fzf recipe as a pytest test skips itself when the program is missing:

```python
import shutil
import sys

import pytest

COMMAND = (
    "printf 'apple\nbanana\ncherry\n' | "
    "fzf --height=100% --no-mouse --no-color --no-unicode"
)


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("fzf") is None,
    reason="fzf is not installed",
)
def test_fzf_picks_a_line(vt_spawn, vt_timeout):
    program = vt_spawn(["sh", "-c", COMMAND], rows=8, cols=40)
    program.wait_for("banana", timeout=vt_timeout(5))
    program.send_text("che")
    program.wait_for(
        lambda frame: any(line.startswith("> cherry") for line in frame.lines),
        timeout=vt_timeout(5),
    )
    program.send_key("enter")
    assert program.wait_exit(timeout=vt_timeout(5)) == 0
    assert "cherry" in program.wait_eof(timeout=vt_timeout(5)).lines
```

## Drive the child from asyncio

{fixture}`vt_async_spawn` is the asynchronous twin of `vt_spawn`. It returns an
asynchronous context manager that yields an {py:class}`~libvt.aio.AsyncProcess`.
The fixture itself is a plain function, so the test needs no asynchronous pytest
plugin; run the coroutine with {py:func}`asyncio.run`, or with the plugin your
suite already uses. If the test leaves the context open, for example because it
was cancelled, teardown closes the child.

```python
import asyncio
import sys


def test_async_child(vt_async_spawn, vt_timeout):
    program = "print('ready'); print('ACK:' + input()[::-1])"

    async def drive():
        argv = [sys.executable, "-u", "-c", program]
        async with vt_async_spawn(argv, rows=4, cols=20) as child:
            await child.wait_for("ready", timeout=vt_timeout(5))
            async with child.observe() as seen:
                await child.send_line("pine")
                frame = await seen.wait_for_appearance(
                    "ACK:enip", timeout=vt_timeout(5)
                )
            assert "ACK:enip" in frame.lines
            assert await child.wait_exit(timeout=vt_timeout(5)) == 0

    asyncio.run(drive())
```

## Run a program under a private tmux server

{fixture}`vt_tmux` starts a tmux server that listens on a
socket in a temporary directory. The server reads no configuration file and does
not see the `TMUX` variable, so it never touches the tmux server you use
yourself. Teardown stops the server and deletes the directory, even when the
test failed. The test skips when `tmux` is not installed.
{py:meth}`~libvt.contrib.pytest.TmuxServer.connect` attaches the same control
client as {py:func}`libvt.contrib.tmux.connect`.

```python
import asyncio


def test_shell_in_a_private_tmux(vt_tmux, vt_timeout):
    pane = vt_tmux.new_session("demo", "sh", rows=8, cols=40)

    async def drive():
        async with vt_tmux.connect() as client:
            feed = await client.watch_pane(pane)
            async with client.control_pane(pane) as control, feed.observe() as seen:
                await control.send_line("printf 'VERIFIED-%s\\n' PANE")
                found = await seen.wait_for_appearance(
                    "VERIFIED-PANE", timeout=vt_timeout(5)
                )
                assert "VERIFIED-PANE" in found.text

    asyncio.run(drive())
```

(scale-wait-deadlines)=

## Lengthen every deadline on a slow machine

Set `LIBVT_TIMEOUT_SCALE` to a positive number and
{fixture}`vt_timeout` multiplies the seconds you give it by
that number. `LIBVT_TIMEOUT_SCALE=3 pytest` gives every
`timeout=vt_timeout(5)` fifteen seconds. Unset, empty, or `1` leaves
deadlines as written. A value that is not a positive, finite number raises
{py:exc}`ValueError` rather than silently turning every wait off.

The scale applies only to the deadlines you pass through `vt_timeout`. These
are not scaled:

- A wait that you call with a literal `timeout=`, as the doctests above do.
- The default of a wait that you call without a `timeout`, for example
  {py:meth}`~libvt.session.Session.wait_for` with its two seconds.
- `sync_timeout` on an attached stream.

The library core stays free of clocks and environment reads. The scale lives in
the pytest plugin, which is where a suite already chooses its deadlines.
