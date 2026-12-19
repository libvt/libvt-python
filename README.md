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

[`term.frame`][Terminal.frame] gives you a snapshot of the screen.
[`before.text`][Frame.text] still shows 10% after the download reaches 100%.

For saved logs, [`render()`][render] returns the final screen text.
[`strip()`][strip] removes escape codes and keeps both updates.

## Choose your starting point

| Goal | Start with |
| --- | --- |
| [Run and drive a CLI](https://libvt.git-pull.com/topics/native-child/) | [`spawn()`][spawn], [`send_line()`][Process.send_line], [`send_key()`][Process.send_key] |
| [Test a TUI in pytest](https://libvt.git-pull.com/topics/testing/) | [`vt_spawn`][vt_spawn], [`assert_screen()`][assert_screen], [`vt_snapshot`][vt_snapshot] |
| [Render saved terminal output](https://libvt.git-pull.com/topics/cli/) | [`render()`][render], [`python -m libvt render`][cli] |
| [Parse ANSI into a screen](https://libvt.git-pull.com/quickstart/) | [`Terminal`][Terminal], [`term.feed()`][Terminal.feed], [`term.frame`][Terminal.frame] |
| [Strip ANSI escape codes](https://libvt.git-pull.com/topics/cli/) | [`strip()`][strip], [`python -m libvt strip`][cli] |
| [Explain an escape code](https://libvt.git-pull.com/topics/cli/) | [`python -m libvt explain`][cli] |
| [Replay a failed test](https://libvt.git-pull.com/topics/failure-replay/) | [`python -m libvt replay`][cli] |
| [Capture or watch a tmux pane](https://libvt.git-pull.com/topics/tmux-pane/) | [`libvt.contrib.tmux`][tmux] ([watch](https://libvt.git-pull.com/topics/tmux-watch/)) |
| [Use with asyncio](https://libvt.git-pull.com/topics/attached-streams/) | [`aio.spawn()`][aio.spawn], [`aio.attach()`][aio.attach], [`aio.open_pty()`][aio.open_pty] |

## Automate an interactive CLI

Start a program with [`spawn()`][spawn], wait for its prompt, and send input.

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

[`wait_for()`][Session.wait_for] returns as soon as the text appears.
`timeout=5` gives it up to five seconds.
[`reply.lines`][Frame.lines] contains the rows from that screen.
[`wait_exit()`][Process.wait_exit] returns the exit status.

Use [`app.observe()`][Session.observe] before sending input to
[catch a brief message](https://libvt.git-pull.com/topics/session-waits/),
or [`run()`][run] for one-shot commands. libvt uses a POSIX PTY or Windows
ConPTY. [`aio.open_pty()`][aio.open_pty] requires POSIX.

## Test a TUI with pytest

Install `'libvt[syrupy]'` for snapshots and pytest fixtures, or `'libvt[pytest]'`
for fixtures only. Use [`vt_spawn`][vt_spawn] to [test a running app](https://libvt.git-pull.com/topics/full-screen-programs/)
or [`vt_factory`][vt_factory] to check sample output with [`term.feed_text()`][Terminal.feed_text].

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

[`assert_box()`][assert_box] checks the layout and cursor position.
Read a row with [`frame[row]`][Frame.index] or a cell with [`frame[row, col]`][Frame.index].
Rows and columns start at zero. Here [`frame[0, 0].width`][Cell.width] is 2
because `界` spans two columns.

Save the test as `test_screen.py`. Run `pytest test_screen.py --snapshot-update`
once to save the expected screen. On later runs, `pytest test_screen.py`
compares the screen with [`vt_snapshot`][vt_snapshot].
See [resize retention](https://libvt.git-pull.com/topics/packed-cells/) and [snapshot scrubbers](https://libvt.git-pull.com/topics/visual-snapshots/).

## Replay a failed test

Run [`pytest --vt-replay-dir=failures`](https://libvt.git-pull.com/topics/failure-replay/),
then inspect the `.vtr` file with [`python -m libvt replay FILE`][cli].
Keep recordings private — they may contain raw terminal output.

## More examples and guides

- [Interactive walkthrough](https://libvt.git-pull.com/) · [Example gallery](https://libvt.git-pull.com/examples/)
- [curses, readline, and fzf tests](https://libvt.git-pull.com/topics/full-screen-programs/) · [pytest, asyncio, and tmux fixtures](https://libvt.git-pull.com/topics/integrations/)
- [Guides](https://libvt.git-pull.com/topics/) · [API reference](https://libvt.git-pull.com/api/) · [Glossary](https://libvt.git-pull.com/topics/glossary/) · [Escape sequence support](https://libvt.git-pull.com/project/conformance/)
- [Changelog](https://libvt.git-pull.com/history/) · [Migration notes](https://libvt.git-pull.com/migration/)

## Contributing

See the [project constitution](https://github.com/libvt/libvt-python/blob/master/CONSTITUTION.md)
and [shared wire fixture](https://github.com/libvt/libvt-python/blob/v0.0.1a14/tests/styled-wide-cursor-reply-v1.json).
Build docs with `python -m sphinx -W -b html docs docs/_build/html`
and serve with `python -m http.server --directory docs/_build/html`.

[Terminal]: https://libvt.git-pull.com/api/terminal/terminal/
[Terminal.feed]: https://libvt.git-pull.com/api/terminal/terminal/feed-bytes-and-read-replies/#libvt.terminal.Terminal.feed
[Terminal.feed_text]: https://libvt.git-pull.com/api/terminal/terminal/feed-bytes-and-read-replies/#libvt.terminal.Terminal.feed_text
[Terminal.frame]: https://libvt.git-pull.com/api/terminal/terminal/observe-published-and-working-cells/#libvt.terminal.Terminal.frame
[Frame.text]: https://libvt.git-pull.com/api/frames/region/#libvt.frame.Region.text
[Frame.lines]: https://libvt.git-pull.com/api/frames/frame/#libvt.frame.Frame.lines
[Frame.index]: https://libvt.git-pull.com/api/frames/region/#libvt.frame.Region.__getitem__
[Cell.width]: https://libvt.git-pull.com/api/frames/cell/#libvt.frame.Cell.width
[render]: https://libvt.git-pull.com/api/terminal/render/
[strip]: https://libvt.git-pull.com/api/terminal/strip/
[cli]: https://libvt.git-pull.com/topics/cli/#run-python-m-libvt
[spawn]: https://libvt.git-pull.com/api/session/spawn/
[run]: https://libvt.git-pull.com/api/session/run/
[Process.send_line]: https://libvt.git-pull.com/api/session/process/send-input/#libvt.session.Process.send_line
[Process.send_key]: https://libvt.git-pull.com/api/session/process/send-input/#libvt.session.Process.send_key
[Process.wait_exit]: https://libvt.git-pull.com/api/session/process/manage-the-native-child/#libvt.session.Process.wait_exit
[Session.wait_for]: https://libvt.git-pull.com/api/session/session/#libvt.session.Session.wait_for
[Session.observe]: https://libvt.git-pull.com/api/session/session/#libvt.session.Session.observe
[vt_spawn]: https://libvt.git-pull.com/api/pytest-plugin/vt-spawn/
[vt_factory]: https://libvt.git-pull.com/api/pytest-plugin/vt-factory/
[vt_snapshot]: https://libvt.git-pull.com/api/syrupy/vt-snapshot/
[assert_screen]: https://libvt.git-pull.com/api/testing/assert-screen/
[assert_box]: https://libvt.git-pull.com/api/testing/assert-box/
[tmux]: https://libvt.git-pull.com/api/tmux/
[aio.spawn]: https://libvt.git-pull.com/api/aio/spawn/
[aio.attach]: https://libvt.git-pull.com/api/aio/attach/
[aio.open_pty]: https://libvt.git-pull.com/api/aio/open-pty/
