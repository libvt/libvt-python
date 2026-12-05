# `libvt.contrib`

Optional ecosystem integrations kept separate from the zero-dependency VT core.

::::{grid} 1 1 2 2
:gutter: 2

:::{grid-item-card} `libvt.contrib.tmux`
:link: tmux/index
:link-type: doc
Decoupled `tmux` profiles, `capture-pane` decoders, multi-pane window
compositing, and `-C` / `-CC` control-mode synchronization.
:::

:::{grid-item-card} `libvt.contrib.subprocess`
:link: subprocess
:link-type: doc
Synchronous child processes on POSIX PTYs and Windows ConPTY.
:::

:::{grid-item-card} `libvt.contrib.syrupy`
:link: syrupy
:link-type: doc
Optional `syrupy` `.ambr` golden adapter and conditional `vt_snapshot`
fixture (`libvt[syrupy]`).
:::

::::

```{eval-rst}
.. py:module:: libvt.contrib
```

```{toctree}
:hidden:
:maxdepth: 2

tmux/index
subprocess
syrupy
```
