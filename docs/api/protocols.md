# Protocols & Parsing

Streaming VT500 parsing, trace explanation, typed emulator events, input
encoding, mode tables, program status and reported host directories.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Parser
:link: parser/index
:link-type: doc

`libvt.parser` — stream VT500 bytes into typed actions or wire sinks.
:::

:::{grid-item-card} Trace Explain
:link: codec/index
:link-type: doc

`libvt.codec` — disassemble and annotate captured VT byte streams.
:::

:::{grid-item-card} Events
:link: events/index
:link-type: doc

`libvt.events` — handle guest callbacks, requests and display notifications.
:::

:::{grid-item-card} Input
:link: input/index
:link-type: doc

`libvt.input` — encode keys, mouse reports, focus events and safe paste.
:::

:::{grid-item-card} Modes
:link: modes/index
:link-type: doc

`libvt.modes` — inspect standard ANSI and DEC private mode numbers.
:::

:::{grid-item-card} Status
:link: status/index
:link-type: doc

`libvt.status` — track Rex OSC 7501 program status entries.
:::

:::{grid-item-card} Host Directories
:link: host/index
:link-type: doc

`libvt.host` — interpret OSC 7 working-directory reports.
:::

::::

```{toctree}
:hidden:

parser/index
codec/index
events/index
input/index
modes/index
status/index
host/index
```
