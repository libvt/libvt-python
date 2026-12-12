(api)=
(reference)=

# API Reference

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Frames and cells
:link: frames
:link-type: doc
Read a publication, locate a cell in history and export styled rows.
:::

:::{grid-item-card} Compose panes
:link: surface
:link-type: doc
Clip a published frame and paint the cells changed since the last draw.
:::

:::{grid-item-card} Terminal emulation
:link: terminal/index
:link-type: doc
Feed bytes, step to a boundary and inspect pending synchronized output.
:::

:::{grid-item-card} Processes and streams
:link: session/index
:link-type: doc
Launch a child, wait for its screen and collect the final capture.
:::

:::{grid-item-card} Screen assertions
:link: testing/index
:link-type: doc
Compare physical cells, inspect a mismatch and serialize a golden.
:::

:::{grid-item-card} All modules
:link: modules
:link-type: doc
Find asyncio, tmux, parser, graphics, event, configuration and input APIs.
:::

::::

Use {py:func}`~libvt.terminal.render` to read the final display of a progress line.
{py:func}`~libvt.terminal.strip` extracts the printable characters from the same
bytes in arrival order.

```{doctest}
>>> from libvt import render, strip
>>> update = b"11%\r92%"
>>> render(update, rows=1, cols=5), strip(update)
('92%', '11%92%')
```

The {doc}`object diagrams </topics/object-graph>` link the parser, emulator,
transport and published observations to their owning types.

{py:mod}`libvt.contrib.pytest`, {py:mod}`libvt.contrib.syrupy`,
{py:mod}`libvt.contrib.tmux` and {py:mod}`libvt.contrib.accelerator` own the
{doc}`optional integrations </topics/integrations>`.

The {doc}`terminal walkthrough </examples/terminal-basics/walkthrough>` follows a single wire trace through these APIs.

The top-level package re-exports {py:class}`~libvt.terminal.Terminal`,
{py:class}`~libvt.frame.Frame`, {py:class}`~libvt.frame.FrameSource`,
{py:func}`~libvt.terminal.render`, {py:func}`~libvt.terminal.strip`,
{py:func}`~libvt.session.spawn` and {py:func}`~libvt.session.run`.
Configuration imports include {py:class}`~libvt.config.Config`, {py:class}`~libvt.config.Profile`,
{py:class}`~libvt.config.Policy`, {py:class}`~libvt.config.Limits` and {py:class}`~libvt.config.Theme`.

```{py:module} libvt
```

```{py:data} __version__
:type: str

Installed library version.
```

```{toctree}
:hidden:

frames
surface
modules
```
