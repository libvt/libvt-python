# Parsing & Protocols

Feed ordered byte streams through the VT500 parser, observe semantic events
and shell prompts, and encode keyboard, paste, and mouse input against live
terminal modes.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Streaming parser
:link: parsing
:link-type: doc

Feed split controls and UTF-8 sequences to `Parser` without losing state.
:::

:::{grid-item-card} Events & callbacks
:link: callbacks
:link-type: doc

Receive guest notifications, clipboard requests and exact erase rectangles.
:::

:::{grid-item-card} Shell & program status
:link: shell
:link-type: doc

Read semantic prompt marks, current working directories and Rex task status.
:::

:::{grid-item-card} Input encoding
:link: input
:link-type: doc

Encode keys, bracketed paste and mouse events using negotiated terminal modes.
:::

:::{grid-item-card} One-shot helpers & CLI
:link: cli
:link-type: doc

Convert complete streams with `render()`/`strip()` or inspect bytes via `python -m libvt`.
:::

::::

## Profiles and conformance

Choose what the emulated terminal advertises with {doc}`guest-profiles`, and
check wire behavior by sequence family in {doc}`/project/conformance`.

```{toctree}
:hidden:

Streaming parser <parsing>
Events & callbacks <callbacks>
Shell & program status <shell>
Input encoding <input>
One-shot helpers & CLI <cli>
Guest profiles <guest-profiles>
```
