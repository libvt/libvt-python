(topics)=

# Topics

The {doc}`object diagrams <object-graph>` trace terminal ownership, display
publication and the optional adapters. {doc}`Optional integrations <integrations>`
lists the extras for Syrupy and pytest along with native and tmux integrations.
See the {doc}`glossary` for core terms across frames, observations, and
testing.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Architecture & Frames
:link: frames
:link-type: doc
Read published and working frames, locate cells, switch buffers and inspect graphics.
:::

:::{grid-item-card} Parsing & Protocols
:link: protocols
:link-type: doc
Decode streaming VT output, observe semantic events and encode keyboard or mouse input.
:::

:::{grid-item-card} Processes & tmux
:link: hosting
:link-type: doc
Deliver input to a native child, attach asyncio streams or capture tmux panes.
:::

:::{grid-item-card} Testing & Replay
:link: testing
:link-type: doc
Assert a screen, store a visual snapshot, record checkpoints or replay failures.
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
