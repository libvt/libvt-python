(topics)=

# Topics

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Read a terminal display
:link: publications
:link-type: doc
Keep earlier frames, inspect a synchronized repaint and compare revisions.
:::

:::{grid-item-card} Test a terminal application
:link: testing
:link-type: doc
Assert a screen, store a golden, or reopen a failed test at its assertion.
:::

:::{grid-item-card} Drive a process or pane
:link: hosting
:link-type: doc
Deliver input to a native child, attach asyncio streams or capture tmux.
:::

:::{grid-item-card} Run a companion program
:link: companions
:link-type: doc
Launch a window or two-pane host, compare the ESM port, or select the C scanner.
:::

::::

The {doc}`object diagrams <object-graph>` trace terminal ownership, display
publication and the optional adapters. {doc}`integrations` lists the packages
and programs those adapters use.

## Read or render cells

- {doc}`packed-cells` keeps a linked glyph after the live display evicts its row.
- {doc}`coordinates` uses {py:meth}`~libvt.frame.Region.find_cells` and physical slices.
- {doc}`retained-output` reads a status line after the primary screen wraps to one column.
- {doc}`graphics` locates images through {py:meth}`~libvt.graphics.Placement.occupies`.
- {doc}`buffers` reads both sides of an alternate-screen transition.

## Interpret guest output

- {doc}`parsing` feeds a split control to {py:class}`~libvt.parser.Parser`.
- {doc}`callbacks` reads notifications and the exact rectangle of an erase.
- {doc}`shell` locates a blocked Rex task.
- {doc}`input` and {doc}`guest-profiles` show how modes affect encoded keys and query replies.
- {doc}`flight-recorder` captures a bounded raw tail for diagnostics.

## Test a program

- {doc}`full-screen-programs` drives readline, curses and fzf children, a tmux server and slow-machine deadlines.

```{toctree}
:hidden:

object-graph
integrations
publications
packed-cells
coordinates
retained-output
graphics
buffers
parsing
callbacks
shell
input
guest-profiles
flight-recorder
hosting
testing
companions
```
