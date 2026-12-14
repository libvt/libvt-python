# Testing & Replay

Screen assertions, visual diffs, flight recording, portable checkpoints, pytest
fixtures and Syrupy snapshot integration.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Assertions & Goldens
:link: testing/index
:link-type: doc

`libvt.testing` — assert screens and boxes, scrub output and format diffs.
:::

:::{grid-item-card} Checkpoints & Replay
:link: recording/index
:link-type: doc

`libvt.recording` — save portable checkpoints and replay byte journals.
:::

:::{grid-item-card} Flight Recorder
:link: recorder/index
:link-type: doc

`libvt.recorder` — retain a bounded raw byte tail for failure diagnostics.
:::

:::{grid-item-card} pytest Plugin
:link: pytest-plugin/index
:link-type: doc

`libvt.contrib.pytest` — supply `vt_*` fixtures for terminals, PTYs and tmux.
:::

:::{grid-item-card} Syrupy
:link: syrupy/index
:link-type: doc

`libvt.contrib.syrupy` — compare `.ambr` terminal snapshots via `vt_snapshot`.
:::

::::

```{toctree}
:hidden:

testing/index
recording/index
recorder/index
pytest-plugin/index
syrupy/index
```
