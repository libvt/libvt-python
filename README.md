# libvt

Run a terminal program from Python and assert the frame it published.
Use Python 3.12 or newer. Install from a checkout with `python -m pip install .`.

A terminal publishes immutable frames. Read a row with `frame[row]` and a
cell with `frame[row, col]`. Positions start at zero. A wide character
occupies two columns. The [retained-frame example](docs/topics/packed-cells.md)
follows a linked glyph through scrollback eviction and resize.

~~~python
import libvt as vt

term = vt.Terminal(rows=2, cols=8)
term.feed("界!".encode())
assert term.frame.lines == ("界!", "")
assert term.frame[0, 0].width == 2
assert term.frame.cursor.position == (0, 3)
~~~

A process is a session that owns a terminal. Read `child.frame` to keep its
latest publication. Native sessions use a POSIX PTY or Windows ConPTY.
`libvt.aio.open_pty` requires POSIX.

This process waits for the application to reverse its input. An
observer opened before the send sees commits in order, including a redraw that
a later read of `.frame` could miss.

~~~python
import sys

import libvt as vt

program = "print('ready'); word=input(); print('ACK:'+word[::-1])"
with vt.spawn([sys.executable, "-u", "-c", program], rows=5, cols=20) as child:
    child.wait_for("ready", timeout=5)
    with child.observe() as seen:
        child.send_line("pine")
        frame = seen.wait_for_appearance("ACK:enip", timeout=5)
    assert "ACK:enip" in frame.lines
    assert child.wait_exit(timeout=5) == 0
    assert "ACK:enip" in child.wait_eof(timeout=5).lines
~~~

A wait returns when the text appears. The timeout limits how long a failing
test waits. See [Test a full-screen program](docs/topics/full-screen-programs.md)
for curses, readline and fzf examples.

Install with `python -m pip install '.[syrupy]'` to use the pytest fixtures.
Use `vt_spawn` for a child process, `vt_async_spawn` for asyncio or `vt_tmux`
for a private tmux server. Set `LIBVT_TIMEOUT_SCALE=3` to triple every
deadline you write as `vt_timeout(seconds)` on a slow CI runner.

`vt_snapshot` stores a deterministic representation of a frame. Keep the returned publication
when choosing a crop for a visual assertion.

~~~python
def test_styled_wide(vt_factory, vt_snapshot):
    from libvt.testing import assert_box

    term = vt_factory(rows=1, cols=4)
    term.feed_text("\x1b[1;32m界!\x1b[0m")
    assert_box(term, "┌────┐\n│界! │\n└────┘", cursor=(0, 3))
    assert term.frame == vt_snapshot
~~~

Create the snapshot with `pytest --snapshot-update`. Run `pytest` to compare
it. Add `--vt-replay-dir=failures` to retain the raw emulator actions of a
failed test. Inspect the recording with `python -m libvt replay FILE`.

Use `libvt.testing.golden` for explicit comparisons and masks. The
[optional integration guide](docs/topics/integrations.md) covers pytest,
Syrupy, tmux and the printable-run scanner. A live tmux connection needs
the `tmux` program. The base wheel can decode a saved pane capture.

Start with the [quickstart](docs/quickstart.md). The [guides](docs/topics/index.md)
cover emulation, process ownership and testing. See the [migration notes](docs/migration.md)
when upgrading. Python and the independent Node port both read the
[wire fixture](tests/styled-wide-cursor-reply-v1.json).
The [project constitution](CONSTITUTION.md) sets the design and review criteria.

Build the documentation with `python -m sphinx -W -b html docs docs/_build/html`.
Serve the directory with `python -m http.server --directory docs/_build/html`.
The front page runs a terminal walkthrough. Open `examples/index.html` to find
a recipe, read its complete Python source and inspect its recorded screen.
