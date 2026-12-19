(topics)=

# Topics

The {doc}`object diagrams <object-graph>` trace terminal ownership, display
publication and the optional adapters. {doc}`Optional integrations <integrations>`
lists the extras for Syrupy and pytest along with native and tmux integrations.
See the {doc}`glossary` for core terms across frames, observations, and
testing.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Screens, cells & colors
:link: frames
:link-type: doc
Read screen snapshots, locate cells, switch buffers, and inspect graphics.
:::

:::{grid-item-card} ANSI parsing & input
:link: protocols
:link-type: doc
Parse ANSI/VT streams, listen for events, and encode keyboard or mouse input.
:::

:::{grid-item-card} CLIs, asyncio & tmux
:link: hosting
:link-type: doc
Run interactive CLIs and TUIs, attach asyncio streams, or capture `tmux` panes.
:::

:::{grid-item-card} Testing & replay
:link: testing
:link-type: doc
Assert screens, save visual snapshots, checkpoint state, or replay failures.
:::

::::

```{toctree}
:hidden:

Architecture & Frames <frames>
Parsing & Protocols <protocols>
Processes & tmux <hosting>
Testing & Replay <testing>
Glossary <glossary>
```
