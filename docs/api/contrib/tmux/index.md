# `libvt.contrib.tmux`

Decoupled `tmux` integration submodules for host profiles, one-shot
`capture-pane` decoding, multi-pane window compositing, and live `-C` / `-CC`
control-mode synchronization.

::::{grid} 1 1 2 2
:gutter: 2

:::{grid-item-card} `libvt.contrib.tmux.profile`
:link: profile
:link-type: doc
Host capability profiles for inner `tmux` panes across tmux versions.
:::

:::{grid-item-card} `libvt.contrib.tmux.capture`
:link: capture
:link-type: doc
One-shot `capture-pane` command builder, ANSI decoder, and completeness
reporting.
:::

:::{grid-item-card} `libvt.contrib.tmux.window`
:link: window
:link-type: doc
Multi-pane window layout parsing and composited viewport capture.
:::

:::{grid-item-card} `libvt.contrib.tmux.control`
:link: control
:link-type: doc
Streaming `tmux -C` / `-CC` control-mode parser and live pane synchronizer.
:::

::::

```{eval-rst}
.. automodule:: libvt.contrib.tmux
   :no-members:
```

```{toctree}
:hidden:
:maxdepth: 1

profile
capture
window
control
```
