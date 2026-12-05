# `libvt.aio`

`asyncio` stream and POSIX PTY adapters over {class}`~libvt.terminal.Terminal`.

::::{grid} 1 1 3 3
:gutter: 2

:::{grid-item-card} Session Core
:link: core
:link-type: doc
{class}`~libvt.aio.AsyncSession`, {class}`~libvt.aio.ReplyWriter`, and
{obj}`~libvt.aio.TtyMode`.
:::

:::{grid-item-card} Async Stream
:link: stream
:link-type: doc
{class}`~libvt.aio.AsyncTerminalStream` for `asyncio` stream transports.
:::

:::{grid-item-card} POSIX PTY
:link: pty
:link-type: doc
{func}`~libvt.aio.open_pty` and {class}`~libvt.aio.PtySession` for child
processes in a pseudo-terminal.
:::

::::

```{eval-rst}
.. automodule:: libvt.aio
   :no-members:
```

```{toctree}
:hidden:
:maxdepth: 1

core
stream
pty
```
