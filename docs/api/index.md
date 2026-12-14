(api)=
(reference)=

# API Reference

Browse `libvt` by layer. Top-level imports load lazily from `libvt`; optional
integrations live under `libvt.contrib`. See {doc}`/topics/object-graph` for
how sessions, terminals, frames, rows and cells fit together.

## Top-level package

`libvt` re-exports {py:class}`~libvt.terminal.Terminal`,
{py:class}`~libvt.frame.Frame`, {py:class}`~libvt.frame.FrameSource`,
{py:func}`~libvt.terminal.render`, {py:func}`~libvt.terminal.strip`,
{py:func}`~libvt.session.spawn`, {py:func}`~libvt.session.run`,
{py:class}`~libvt.config.Config`, {py:class}`~libvt.config.Profile`,
{py:class}`~libvt.config.Policy`, {py:class}`~libvt.config.Limits`,
{py:class}`~libvt.config.Theme` and {py:class}`~libvt.style.Style`.

```{doctest}
>>> from libvt import render, strip
>>> update = b"11%\r92%"
>>> render(update, rows=1, cols=5), strip(update)
('92%', '11%92%')
```

```{py:module} libvt
```

```{py:data} __version__
:type: str

Installed library version.
```

## Core

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Terminal
:link: terminal/index
:link-type: doc

Feed bytes, control synchronization and read replies.
:::

:::{grid-item-card} Frames & Cells
:link: frames
:link-type: doc

Read immutable publications, rows, cells, wraps and history.
:::

:::{grid-item-card} Observation & Views
:link: observation/index
:link-type: doc

Wait on bounded frame streams and keep scrollback views.
:::

:::{grid-item-card} Surface & Diffs
:link: surface
:link-type: doc

Compose clipped pane frames and emit minimal VT updates.
:::

:::{grid-item-card} Styles & Colors
:link: style/index
:link-type: doc

Inspect SGR attributes, hyperlinks and resolved palettes.
:::

:::{grid-item-card} Graphics
:link: graphics/index
:link-type: doc

Track SIXEL and Kitty image placements and clipped cells.
:::

:::{grid-item-card} Unicode
:link: unicode/index
:link-type: doc

Iterate grapheme clusters and measure display column width.
:::

::::

## Processes & Streams

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Sessions
:link: session/index
:link-type: doc

Spawn children, wait for output and collect captures.
:::

:::{grid-item-card} Async I/O
:link: aio/index
:link-type: doc

Drive asyncio processes, PTYs and byte streams.
:::

:::{grid-item-card} Backends
:link: backends/index
:link-type: doc

Probe POSIX PTY and Windows ConPTY availability.
:::

:::{grid-item-card} tmux
:link: tmux/index
:link-type: doc

Decode panes, compose windows and watch control mode.
:::

::::

## Protocols & Parsing

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Parser
:link: parser/index
:link-type: doc

Stream VT500 bytes into typed actions or wire sinks.
:::

:::{grid-item-card} Trace Explain
:link: codec/index
:link-type: doc

Disassemble and annotate captured VT byte streams.
:::

:::{grid-item-card} Events
:link: events/index
:link-type: doc

Handle guest callbacks, requests and display notifications.
:::

:::{grid-item-card} Input
:link: input/index
:link-type: doc

Encode keys, mouse reports, focus events and safe paste.
:::

:::{grid-item-card} Modes
:link: modes/index
:link-type: doc

Inspect standard ANSI and DEC private mode numbers.
:::

:::{grid-item-card} Status
:link: status/index
:link-type: doc

Track Rex OSC 7501 program status entries.
:::

:::{grid-item-card} Host Directories
:link: host/index
:link-type: doc

Interpret OSC 7 working-directory reports.
:::

::::

## Testing & Replay

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Assertions & Goldens
:link: testing/index
:link-type: doc

Assert screens and boxes, scrub output and format diffs.
:::

:::{grid-item-card} Checkpoints & Replay
:link: recording/index
:link-type: doc

Save portable checkpoints and replay byte journals.
:::

:::{grid-item-card} Flight Recorder
:link: recorder/index
:link-type: doc

Retain a bounded raw byte tail for failure diagnostics.
:::

:::{grid-item-card} pytest Plugin
:link: pytest-plugin/index
:link-type: doc

Supply `vt_*` fixtures for terminals, PTYs and tmux.
:::

:::{grid-item-card} Syrupy
:link: syrupy/index
:link-type: doc

Compare `.ambr` terminal snapshots via `vt_snapshot`.
:::

::::

## Configuration & Runtime

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Config & Theme
:link: config/index
:link-type: doc

Configure host policy, resource limits and initial theme.
:::

:::{grid-item-card} Guest Profiles
:link: profiles/index
:link-type: doc

Select `DEFAULT`, `GHOSTTY`, `KITTY`, `XTERM` or `LINUX_CONSOLE`.
:::

:::{grid-item-card} Exceptions
:link: errors/index
:link-type: doc

Inspect protocol, wait timeout, session and replay failures.
:::

:::{grid-item-card} Native Engine
:link: accelerator/index
:link-type: doc

Check status, inspect counters or select an engine.
:::

:::{grid-item-card} Module Paths
:link: module-paths
:link-type: doc

Locate `libvt.grid`, `libvt.contrib` and compatibility imports.
:::

::::

```{toctree}
:hidden:

core
processes
protocols
testing-replay
configuration
```
