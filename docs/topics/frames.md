# Architecture & Frames

A published {py:class}`~libvt.frame.Frame` freezes the cells, styles, hyperlinks,
and cursor from the last completed update so readers stay isolated from later writes.
The {doc}`object diagrams <object-graph>` trace terminal ownership and publication lifetimes.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Object model
:link: object-graph
:link-type: doc

Trace terminal ownership, display publication and the optional adapters.
:::

:::{grid-item-card} Published & working frames
:link: publications
:link-type: doc

Keep earlier frames, inspect a synchronized repaint and compare revisions.
:::

:::{grid-item-card} Eviction & resize retention
:link: packed-cells
:link-type: doc

Keep linked glyphs across scrollback eviction and narrow reflow.
:::

:::{grid-item-card} Native engine
:link: native-engine
:link-type: doc

Configure bundled `libvt._vtengine` acceleration, hand-back rules, and share benchmarks.
:::

:::{grid-item-card} Coordinates & search
:link: coordinates
:link-type: doc

Use `find_cells()`, viewport coordinates and physical region slices.
:::

:::{grid-item-card} Buffers & modes
:link: buffers
:link-type: doc

Read both sides of an alternate-screen transition and restore saved modes.
:::

:::{grid-item-card} Graphics placements
:link: graphics
:link-type: doc

Locate visible SIXEL and Kitty image footprints and inspect clipped cells.
:::

::::

```{toctree}
:hidden:

Object model <object-graph>
Published & working frames <publications>
Eviction & resize retention <packed-cells>
Native engine <native-engine>
Coordinates & search <coordinates>
Buffers & modes <buffers>
Graphics placements <graphics>
```
