(topics)=

# Topics

Guides covering `libvt`'s parser and screen design, immutable snapshots,
terminal testing systems, tmux screen and attached-client observation, an
interactive terminal game walkthrough, synchronized redraws and `asyncio`
adapters, terminal protocols and input encoding, and migrating from `pyte`.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Architecture & Grid Storage
:link: architecture
:link-type: doc
How the parser, screen, terminal, and I/O adapters divide work, plus viewport, scrollback, and Unicode 17 storage.
:::

:::{grid-item-card} Snapshots
:link: snapshots
:link-type: doc
Immutable {class}`~libvt.snapshot.Snapshot` captures, {attr}`~libvt.terminal.Terminal.committed` vs {meth}`~libvt.terminal.Terminal.snapshot`, {meth}`~libvt.snapshot.Snapshot.viewport` scrollback paging, and {meth}`~libvt.snapshot.Snapshot.to_dict`.
:::

:::{grid-item-card} Testing Terminal Programs
:link: testing
:link-type: doc
Three decoupled testing systems built on snapshots: {mod}`libvt.testing`, {mod}`libvt.pytest_plugin` (`libvt[pytest]`), and {mod}`libvt.contrib.syrupy` (`libvt[syrupy]`).
:::

:::{grid-item-card} Which screen am I testing?
:link: tmux-screens
:link-type: doc
Compare a tmux pane with an attached client in copy mode and route a mouse
click after a resize.
:::

:::{grid-item-card} Test an Interactive Game
:link: interactive-game
:link-type: doc
Drive a text adventure on a PTY, verify its window size, and replay the
winning screen.
:::

:::{grid-item-card} Synchronized Output & `asyncio`
:link: sync-and-asyncio
:link-type: doc
Holding completed frames during `?2026` redraws, {meth}`~libvt.terminal.Terminal.feed_until`,
{class}`~libvt.aio.AsyncTerminalStream`, and {func}`~libvt.aio.open_pty`.
:::

:::{grid-item-card} Protocols & Input Encoding
:link: protocols-and-input
:link-type: doc
Program status (`OSC 7501`), `OSC 133` prompt zones, terminal queries, keyboard/mouse modes, and paste encoding.
:::

:::{grid-item-card} Migrating from `pyte`
:link: migrating-from-pyte
:link-type: doc
Differences in terminal construction, coordinates, alternate screens, and query replies.
:::

::::

```{toctree}
:hidden:
:maxdepth: 2

architecture
snapshots
testing
tmux-screens
interactive-game
sync-and-asyncio
protocols-and-input
migrating-from-pyte
```
