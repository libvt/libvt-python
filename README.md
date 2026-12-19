<div align="center">
  <h1>libvt</h1>
  <p><strong>Run a terminal program from Python and assert the frame it published.</strong></p>
  <p>
    <a href="https://libvt.git-pull.com/">
      <picture>
        <source srcset="https://raw.githubusercontent.com/libvt/libvt-python/master/docs/_static/brand/logo.svg" type="image/svg+xml">
        <img src="https://raw.githubusercontent.com/libvt/libvt-python/master/docs/_static/brand/logo-512.png" alt="libvt logo" width="128" height="128">
      </picture>
    </a>
  </p>
  <p>
    <a href="https://github.com/libvt/libvt-python/actions/workflows/tests.yml"><img src="https://github.com/libvt/libvt-python/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
    <a href="https://pypi.org/project/libvt/"><img src="https://img.shields.io/pypi/v/libvt?label=libvt" alt="libvt"></a>
    <a href="https://libvt.git-pull.com/"><img src="https://img.shields.io/badge/docs-libvt.git--pull.com-0b7285" alt="libvt.git-pull.com"></a>
    <a href="https://github.com/libvt/libvt-python/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License"></a>
  </p>
</div>

Use Python 3.12 or newer. Install with `python -m pip install libvt` (or
`uv add libvt`).

| Package | What it installs |
| --- | --- |
| `libvt` | Core terminal emulator, parser, sessions, and optional bundled `_vtengine` on CPython platform wheels (zero runtime dependencies) |
| `libvt[pytest]` | Pytest fixtures (`vt_terminal`, `vt_factory`, `vt_spawn`, `vt_async_spawn`, `vt_tmux`, `vt_timeout`) |
| `libvt[syrupy]` | Syrupy `vt_snapshot` Amber extension plus the pytest fixtures |

## Choose your starting point

| If you want to… | Start with | Guide |
| --- | --- | --- |
| Extract text or render one buffer | `render()`, `strip()`, `python -m libvt` | [One-shot helpers & CLI](https://libvt.git-pull.com/topics/cli/) |
| Emulate saved bytes cleanly | `Terminal(rows, cols)`, `term.frame` | [Quickstart](https://libvt.git-pull.com/quickstart/) |
| Drive a live child process | `spawn()`, `run()`, `observe()` | [Drive a native child](https://libvt.git-pull.com/topics/native-child/) |
| Wire `asyncio` streams or raw PTYs | `aio.spawn()`, `aio.attach()`, `aio.open_pty()` | [Attach asyncio streams](https://libvt.git-pull.com/topics/attached-streams/) |
| Assert screens or Syrupy snapshots | `assert_screen`, `assert_box`, `vt_snapshot` | [Test a terminal screen](https://libvt.git-pull.com/topics/testing/) |
| Decode or follow `tmux` panes | `libvt.contrib.tmux` | [Capture a tmux pane](https://libvt.git-pull.com/topics/tmux-pane/) |
| Inspect VT streams or replay failures | `explain`, `replay`, `Checkpoint` | [Replay a failed test](https://libvt.git-pull.com/topics/failure-replay/) |
| Look up library terms and sequence support | Vocabulary & VT conformance matrix | [Glossary](https://libvt.git-pull.com/topics/glossary/) · [Conformance](https://libvt.git-pull.com/project/conformance/) |

A terminal publishes immutable frames. Read a row with `frame[row]` and a
cell with `frame[row, col]`. Positions start at zero. A wide character
occupies two columns. The [retained-frame example](https://libvt.git-pull.com/topics/packed-cells/)
follows a linked glyph through scrollback eviction and resize.

~~~python
import libvt as vt

term = vt.Terminal(rows=2, cols=8)
term.feed("界!".encode())
frame = term.frame
assert frame.lines == ("界!", "")
assert frame[0, 0].width == 2
assert frame.cursor is not None
assert frame.cursor.position == (0, 3)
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
test waits. See [Test a full-screen program](https://libvt.git-pull.com/topics/full-screen-programs/)
for curses, readline and fzf examples.

Install with `python -m pip install 'libvt[syrupy]'` to use the pytest fixtures.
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
[optional integration guide](https://libvt.git-pull.com/topics/integrations/) covers pytest,
Syrupy, tmux and the printable-run scanner. A live tmux connection needs
the `tmux` program. The base wheel can decode a saved pane capture.

Start with the [quickstart](https://libvt.git-pull.com/quickstart/). The
[guides](https://libvt.git-pull.com/topics/) cover emulation, process
ownership and testing. See the
[migration notes](https://libvt.git-pull.com/migration/) when upgrading and the
[changelog](https://libvt.git-pull.com/history/) for release history. Python and
the independent Node port both read the
[wire fixture](https://github.com/libvt/libvt-python/blob/v0.0.1a14/tests/styled-wide-cursor-reply-v1.json).
The [project constitution](https://github.com/libvt/libvt-python/blob/master/CONSTITUTION.md)
sets the design and review criteria.

Build the documentation from a source checkout with
`python -m sphinx -W -b html docs docs/_build/html`.
Serve the directory with `python -m http.server --directory docs/_build/html`.
The [front page](https://libvt.git-pull.com/) runs a terminal walkthrough. Open
the [example gallery](https://libvt.git-pull.com/examples/) to find a recipe,
read its complete Python source and inspect its recorded screen.
