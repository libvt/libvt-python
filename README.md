<div align="center">
  <h1>libvt</h1>
  <p><strong>Test terminal apps in Python. Send keystrokes and check what appears on screen.</strong></p>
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

Headless Python terminal emulator and ANSI/VT parser. Install with
`python -m pip install libvt` or `uv add libvt` (Python 3.12+, zero runtime dependencies).

## Read the screen after a progress update

`\r` moves the cursor back to column 0, overwriting the previous text.

~~~python
import libvt as vt

term = vt.Terminal(rows=1, cols=20)
term.feed(b"Downloading 10%")
before = term.frame
term.feed(b"\rDownloading 100%")

assert before.text == "Downloading 10%"
assert term.frame.text == "Downloading 100%"
~~~

`term.frame` is an immutable snapshot, so `before` stays at 10%.
For saved logs, `render()` returns the final screen; `strip()` removes escape codes.

## Choose your starting point

| Goal | Start with |
| --- | --- |
| [Run and drive a CLI](https://libvt.git-pull.com/topics/native-child/) | `spawn()`, `send_line()`, `send_key()` |
| [Test a TUI in pytest](https://libvt.git-pull.com/topics/testing/) | `vt_spawn`, `assert_screen()`, `vt_snapshot` |
| [Render saved terminal output](https://libvt.git-pull.com/topics/cli/) | `render()`, `python -m libvt render` |
| [Parse ANSI into a screen](https://libvt.git-pull.com/quickstart/) | `Terminal`, `term.feed()`, `term.frame` |
| [Strip ANSI escape codes](https://libvt.git-pull.com/topics/cli/) | `strip()`, `python -m libvt strip` |
| [Explain an escape code](https://libvt.git-pull.com/topics/cli/) | `python -m libvt explain` |
| [Replay a failed test](https://libvt.git-pull.com/topics/failure-replay/) | `python -m libvt replay` |
| [Capture or watch a tmux pane](https://libvt.git-pull.com/topics/tmux-pane/) | `libvt.contrib.tmux` ([watch](https://libvt.git-pull.com/topics/tmux-watch/)) |
| [Use with asyncio](https://libvt.git-pull.com/topics/attached-streams/) | `aio.spawn()`, `aio.attach()`, `aio.open_pty()` |

## Automate an interactive CLI

Start a program with `spawn()`, wait for its prompt, and send input.

~~~python
import sys

import libvt as vt

program = """
print("ready")
word = input()
print("ACK:" + word[::-1])
"""
command = [sys.executable, "-u", "-c", program]

with vt.spawn(command, rows=5, cols=20) as app:
    app.wait_for("ready", timeout=5)
    app.send_line("pine")
    reply = app.wait_for("ACK:enip", timeout=5)
    assert "ACK:enip" in reply.lines
    assert app.wait_exit(timeout=5) == 0
~~~

`wait_for()` returns as soon as text matches (`timeout` is only the failure deadline).
Use `app.observe()` before sending input to [catch transient redraws](https://libvt.git-pull.com/topics/session-waits/),
or `run()` for one-shot commands. Runs on POSIX PTY and Windows ConPTY (`aio.open_pty()` is POSIX-only).

## Test a TUI with pytest

Install `'libvt[syrupy]'` for snapshots and pytest fixtures, or `'libvt[pytest]'`
for fixtures only. Use `vt_spawn` to [drive a live app](https://libvt.git-pull.com/topics/full-screen-programs/)
or `vt_factory` to check sample output.

~~~python
def test_styled_wide(vt_factory, vt_snapshot):
    from libvt.testing import assert_box

    term = vt_factory(rows=1, cols=4)
    term.feed_text("\x1b[1;32m界!\x1b[0m")
    frame = term.frame
    expected = """
    ┌────┐
    │界! │
    └────┘
    """
    assert frame[0, 0].width == 2
    assert_box(frame, expected, cursor=(0, 3))
    assert frame == vt_snapshot
~~~

Save as `test_screen.py`, run `pytest test_screen.py --snapshot-update` once, then `pytest test_screen.py`.
Positions are zero-based (`frame[row]`, `frame[row, col]`).
See [resize retention](https://libvt.git-pull.com/topics/packed-cells/) and [snapshot scrubbers](https://libvt.git-pull.com/topics/visual-snapshots/).

## Replay a failed test

Run `pytest --vt-replay-dir=failures`, then inspect the `.vtr` file with `python -m libvt replay FILE`.
Keep recordings private — they may contain raw terminal output.

## More examples and guides

- [Interactive walkthrough](https://libvt.git-pull.com/) · [Example gallery](https://libvt.git-pull.com/examples/)
- [curses, readline, and fzf tests](https://libvt.git-pull.com/topics/full-screen-programs/) · [pytest, asyncio, and tmux fixtures](https://libvt.git-pull.com/topics/integrations/)
- [Guides](https://libvt.git-pull.com/topics/) · [Glossary](https://libvt.git-pull.com/topics/glossary/) · [Escape sequence support](https://libvt.git-pull.com/project/conformance/)
- [Changelog](https://libvt.git-pull.com/history/) · [Migration notes](https://libvt.git-pull.com/migration/)

## Contributing

See the [project constitution](https://github.com/libvt/libvt-python/blob/master/CONSTITUTION.md)
and [shared wire fixture](https://github.com/libvt/libvt-python/blob/v0.0.1a14/tests/styled-wide-cursor-reply-v1.json).
Build docs with `python -m sphinx -W -b html docs docs/_build/html`
and serve with `python -m http.server --directory docs/_build/html`.
