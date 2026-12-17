---
hide-toc: true
---

(index)=

# libvt

Run a terminal application with {py:func}`~libvt.session.spawn`, or feed
recorded bytes to {py:class}`~libvt.terminal.Terminal`. Each published
{py:class}`~libvt.frame.Frame` keeps its cells, cursor and styles. The
{doc}`quickstart <quickstart>` drives a child and checks its reply. Python 3.12+
is the only runtime requirement. The {doc}`object diagrams <topics/object-graph>`
trace child output through the emulator to readers.

:::{vt-player}
:::

## Install

Install from PyPI into a Python 3.12 or newer environment.

**uv**

```console
$ uv pip install libvt
```

**pip**

```console
$ python -m pip install libvt
```

| Package | What it installs |
| --- | --- |
| `libvt` | Core terminal emulator, parser, sessions, and optional bundled `_vtengine` on CPython platform wheels (zero runtime dependencies) |
| `libvt[pytest]` | Pytest fixtures (`vt_terminal`, `vt_factory`, `vt_spawn`, `vt_async_spawn`, `vt_tmux`, `vt_timeout`) |
| `libvt[syrupy]` | Syrupy `vt_snapshot` Amber extension plus the pytest fixtures |

## Start by task

| Task | Primary entry point | Guide |
| --- | --- | --- |
| One-shot text or CLI inspection | {func}`~libvt.terminal.render`, {func}`~libvt.terminal.strip`, `python -m libvt` | {doc}`topics/cli` |
| Streamed bytes in memory | {class}`~libvt.terminal.Terminal`, {class}`~libvt.frame.Frame` | {doc}`quickstart` |
| Interactive child process | {func}`~libvt.session.spawn`, {func}`~libvt.session.run` | {doc}`topics/native-child` |
| Async streams or POSIX PTY | {mod}`libvt.aio` | {doc}`topics/attached-streams` |
| Screen assertions & snapshots | {func}`~libvt.testing.assert_screen`, {func}`~libvt.testing.assert_box`, `vt_snapshot` | {doc}`topics/testing` |
| `tmux` captures & live panes | {mod}`libvt.contrib.tmux` | {doc}`topics/tmux-pane` |
| Domain terms & sequence support | Core vocabulary, C0/ESC/CSI/OSC/DCS/DEC matrix | {doc}`topics/glossary` · {doc}`project/conformance` |

## Keep a cell after a redraw

```python
from libvt import Terminal

term = Terminal(rows=2, cols=8)
term.feed_text("\x1b[1;32m界!\x1b[m")
saved = term.frame
term.feed(b"\r\x1b[2Kdone")

assert (saved[0, 0].text, saved[0, 0].width, saved[0, 0].style.bold) == ("界", 2, True)
assert term.frame.lines == ("done", "")
```

The {doc}`retained-frame example <topics/packed-cells>` follows a linked
wide glyph through scrollback eviction and a resize.

## Documentation

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Quickstart
:link: quickstart
:link-type: doc
Feed a terminal, retain a styled frame and wait for a real child to acknowledge input.
:::

:::{grid-item-card} Examples & Recipes
:link: examples/index
:link-type: doc
Run the Python alongside its recorded screen, input bytes and returned values.
:::

:::{grid-item-card} Topics
:link: topics/index
:link-type: doc
Compare published and working views, test a terminal application and observe a tmux pane.
:::

:::{grid-item-card} API Reference
:link: api/index
:link-type: doc
Look up methods for terminal state, input, sessions, recordings and assertions.
:::

:::{grid-item-card} Project & ADRs
:link: project/index
:link-type: doc
Build the wheel and documentation, run the checks or review architecture records.
:::

:::{grid-item-card} Changelog
:link: history
:link-type: doc
Review release-by-release additions, fixes, and removed shims.
:::

:::{grid-item-card} Migration
:link: migration
:link-type: doc
Upgrade an existing caller or migrate from `pyte`.
:::

::::

```{toctree}
:hidden:

quickstart
examples/index
topics/index
api/index
project/index
history
Migration notes <migration>
GitHub <https://github.com/libvt/libvt-python>
```
