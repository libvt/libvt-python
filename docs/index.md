---
hide-toc: true
---

(index)=

# libvt

libvt is a headless terminal emulator and ANSI/VT parser for Python 3.12+.
Run an interactive CLI or TUI with {py:func}`~libvt.session.spawn`, or feed output
to {py:class}`~libvt.terminal.Terminal` and inspect the {py:class}`~libvt.frame.Frame`
it displays. Start with the {doc}`quickstart <quickstart>` or see the
{doc}`object diagrams <topics/object-graph>`.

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

| Package | Includes |
| --- | --- |
| `libvt` | Terminal emulator, ANSI parser, PTY runner (zero dependencies) |
| `libvt[pytest]` | Pytest fixtures for terminals, CLIs, and `tmux` |
| `libvt[syrupy]` | Syrupy screen snapshots plus the pytest fixtures |

## Start by task

| Goal | Primary entry point | Guide |
| --- | --- | --- |
| Strip ANSI or render to text | {func}`~libvt.terminal.render`, {func}`~libvt.terminal.strip`, `python -m libvt` | {doc}`topics/cli` |
| Parse ANSI into a screen | {class}`~libvt.terminal.Terminal`, {class}`~libvt.frame.Frame` | {doc}`quickstart` |
| Run and drive a CLI or TUI | {func}`~libvt.session.spawn`, {func}`~libvt.session.run` | {doc}`topics/native-child` |
| Use with `asyncio` | {mod}`libvt.aio` | {doc}`topics/attached-streams` |
| Test screens in `pytest` | {func}`~libvt.testing.assert_screen`, {func}`~libvt.testing.assert_box`, `vt_snapshot` | {doc}`topics/testing` |
| Capture or watch a `tmux` pane | {mod}`libvt.contrib.tmux` | {doc}`topics/tmux-pane` |
| Supported escape codes | Glossary & VT matrix | {doc}`topics/glossary` · {doc}`project/conformance` |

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
