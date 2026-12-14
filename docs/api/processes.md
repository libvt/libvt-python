# Processes & Streams

Owned subprocess sessions, asyncio stream adapters, OS PTY/ConPTY backends
and tmux pane capture or control mode.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Sessions
:link: session/index
:link-type: doc

`libvt.session` — spawn children, wait for output and collect captures.
:::

:::{grid-item-card} Async I/O
:link: aio/index
:link-type: doc

`libvt.aio` — drive asyncio processes, PTYs and byte streams.
:::

:::{grid-item-card} Backends
:link: backends/index
:link-type: doc

`libvt.backends` — probe POSIX PTY and Windows ConPTY availability.
:::

:::{grid-item-card} tmux
:link: tmux/index
:link-type: doc

`libvt.contrib.tmux` — decode panes, compose windows and watch control mode.
:::

::::

```{toctree}
:hidden:

session/index
aio/index
backends/index
tmux/index
```
