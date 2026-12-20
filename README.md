<div align="center">
  <h1>libvt</h1>
  <p><strong>Test terminal apps from Python. Send keystrokes and check what appears on screen.</strong></p>
  <p>
    <a href="https://libvt.org/">
      <picture>
        <source srcset="https://raw.githubusercontent.com/libvt/libvt-python/master/docs/_static/brand/logo.svg" type="image/svg+xml">
        <img src="https://raw.githubusercontent.com/libvt/libvt-python/master/docs/_static/brand/logo-512.png" alt="libvt logo" width="128" height="128">
      </picture>
    </a>
  </p>
  <p>
    <a href="https://github.com/libvt/libvt-python/actions/workflows/tests.yml"><img src="https://github.com/libvt/libvt-python/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
    <a href="https://pypi.org/project/libvt/"><img src="https://img.shields.io/pypi/v/libvt?label=libvt" alt="libvt"></a>
    <a href="https://libvt.org/"><img src="https://img.shields.io/badge/docs-libvt.org-0b7285" alt="libvt.org"></a>
    <a href="https://github.com/libvt/libvt-python/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License"></a>
  </p>
</div>

Headless Python terminal emulator and ANSI/VT parser. Install with
`python -m pip install libvt` or `uv add libvt` (Python 3.12+, zero runtime dependencies).

## Read the screen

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

For saved logs, [`render()`][render] returns the final screen text;
[`strip()`][strip] removes escape codes without redrawing.

## Choose your starting point

| Goal | Start with |
| --- | --- |
| [Run and drive a CLI](https://libvt.org/topics/native-child/) | [`spawn()`][spawn], [`send_line()`][Process.send_line], [`send_key()`][Process.send_key] |
| [Test a TUI in pytest](https://libvt.org/topics/testing/) | [`vt_spawn`][vt_spawn], [`assert_screen()`][assert_screen], [`vt_snapshot`][vt_snapshot] |
| [Render saved output to text](https://libvt.org/topics/cli/) | [`render()`][render], [`python -m libvt render`][cli] |
| [Read text, colors, and cursor](https://libvt.org/quickstart/) | [`Terminal`][Terminal], [`term.feed()`][Terminal.feed], [`term.frame`][Terminal.frame] |
| [Strip ANSI escape codes](https://libvt.org/topics/cli/) | [`strip()`][strip], [`python -m libvt strip`][cli] |
| [Explain an escape code](https://libvt.org/topics/cli/) | [`python -m libvt explain`][cli] |
| [Replay a failed test](https://libvt.org/topics/failure-replay/) | [`python -m libvt replay`][cli] |
| [Capture or watch a tmux pane](https://libvt.org/topics/tmux-pane/) | [`libvt.contrib.tmux`][tmux] ([watch](https://libvt.org/topics/tmux-watch/)) |
| [Use with asyncio](https://libvt.org/topics/attached-streams/) | [`aio.spawn()`][aio.spawn], [`aio.attach()`][aio.attach], [`aio.open_pty()`][aio.open_pty] |

## Automate an interactive CLI

Start an app with [`spawn()`][spawn], wait for its prompt, and send input.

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
[catch a brief message](https://libvt.org/topics/session-waits/),
or [`run()`][run] for one-shot commands. libvt runs in a pseudo-terminal
(POSIX PTY / Windows ConPTY; [`aio.open_pty()`][aio.open_pty] is POSIX-only).

## Test a TUI with pytest

Install `'libvt[syrupy]'` for snapshots and pytest fixtures, or `'libvt[pytest]'`
for fixtures only. Use [`vt_spawn`][vt_spawn] to [test a running app](https://libvt.org/topics/full-screen-programs/)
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
See [resize retention](https://libvt.org/topics/packed-cells/) and [snapshot scrubbers](https://libvt.org/topics/visual-snapshots/).

## Replay a failed test

Run [`pytest --vt-replay-dir=failures`](https://libvt.org/topics/failure-replay/),
then inspect the `.vtr` file with [`python -m libvt replay FILE`][cli].
Keep recordings private — they may contain raw terminal output.

## More examples and guides

- [Interactive walkthrough](https://libvt.org/) · [Example gallery](https://libvt.org/examples/)
- [curses, readline, and fzf tests](https://libvt.org/topics/full-screen-programs/) · [pytest, asyncio, and tmux fixtures](https://libvt.org/topics/integrations/)
- [Guides](https://libvt.org/topics/) · [API reference](https://libvt.org/api/) · [Glossary](https://libvt.org/topics/glossary/) · [Supported escape codes](https://libvt.org/project/conformance/)
- [Changelog](https://libvt.org/history/) · [Migration notes](https://libvt.org/migration/)

## Contributing

See the [project constitution](https://github.com/libvt/libvt-python/blob/master/CONSTITUTION.md)
and [shared wire fixture](https://github.com/libvt/libvt-python/blob/v0.0.1a15/tests/styled-wide-cursor-reply-v1.json).
Build docs with `python -m sphinx -W -b html docs docs/_build/html`
and serve with `python -m http.server --directory docs/_build/html`.

[Terminal]: https://libvt.org/api/terminal/terminal/
[Terminal.feed]: https://libvt.org/api/terminal/terminal/feed-bytes-and-read-replies/#libvt.terminal.Terminal.feed
[Terminal.feed_text]: https://libvt.org/api/terminal/terminal/feed-bytes-and-read-replies/#libvt.terminal.Terminal.feed_text
[Terminal.frame]: https://libvt.org/api/terminal/terminal/observe-published-and-working-cells/#libvt.terminal.Terminal.frame
[Frame.text]: https://libvt.org/api/frames/region/#libvt.frame.Region.text
[Frame.lines]: https://libvt.org/api/frames/frame/#libvt.frame.Frame.lines
[Frame.index]: https://libvt.org/api/frames/region/#libvt.frame.Region.__getitem__
[Cell.width]: https://libvt.org/api/frames/cell/#libvt.frame.Cell.width
[render]: https://libvt.org/api/terminal/render/
[strip]: https://libvt.org/api/terminal/strip/
[cli]: https://libvt.org/topics/cli/#run-python-m-libvt
[spawn]: https://libvt.org/api/session/spawn/
[run]: https://libvt.org/api/session/run/
[Process.send_line]: https://libvt.org/api/session/process/send-input/#libvt.session.Process.send_line
[Process.send_key]: https://libvt.org/api/session/process/send-input/#libvt.session.Process.send_key
[Process.wait_exit]: https://libvt.org/api/session/process/manage-the-native-child/#libvt.session.Process.wait_exit
[Session.wait_for]: https://libvt.org/api/session/session/#libvt.session.Session.wait_for
[Session.observe]: https://libvt.org/api/session/session/#libvt.session.Session.observe
[vt_spawn]: https://libvt.org/api/pytest-plugin/vt-spawn/
[vt_factory]: https://libvt.org/api/pytest-plugin/vt-factory/
[vt_snapshot]: https://libvt.org/api/syrupy/vt-snapshot/
[assert_screen]: https://libvt.org/api/testing/assert-screen/
[assert_box]: https://libvt.org/api/testing/assert-box/
[tmux]: https://libvt.org/api/tmux/
[aio.spawn]: https://libvt.org/api/aio/spawn/
[aio.attach]: https://libvt.org/api/aio/attach/
[aio.open_pty]: https://libvt.org/api/aio/open-pty/
