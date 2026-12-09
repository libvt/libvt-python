# Core

Terminal emulation, published frames, scrollback observation, pane composition,
styles, graphics and Unicode text handling.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Terminal
:link: terminal/index
:link-type: doc

`libvt.terminal` — feed bytes, control synchronization and read replies.
:::

:::{grid-item-card} Frames & Cells
:link: frames
:link-type: doc

`libvt.frame` — read immutable publications, rows, cells, wraps and history.
:::

:::{grid-item-card} Observation & Views
:link: observation/index
:link-type: doc

`libvt.observation` — wait on bounded frame streams and keep scrollback views.
:::

:::{grid-item-card} Surface & Diffs
:link: surface
:link-type: doc

`libvt.surface` — compose clipped pane frames and emit minimal VT updates.
:::

:::{grid-item-card} Styles & Colors
:link: style/index
:link-type: doc

`libvt.style` — inspect SGR attributes, hyperlinks and resolved palettes.
:::

:::{grid-item-card} Graphics
:link: graphics/index
:link-type: doc

`libvt.graphics` — track SIXEL and Kitty image placements and clipped cells.
:::

:::{grid-item-card} Unicode
:link: unicode/index
:link-type: doc

`libvt.unicode` — iterate grapheme clusters and measure display column width.
:::

::::

```{toctree}
:hidden:

terminal/index
frames
observation/index
surface
style/index
graphics/index
unicode/index
```
