(adr)=

# Architecture Decision Records

The clean-room decision sets the dependency and provenance rules for this
implementation. The frame publication record describes its observation contract.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Clean-room provenance and license firewall
:link: 0001-clean-room-provenance-and-license-firewall
:link-type: doc

Find the rules for reading a reference, tracing data and attributing code.
:::

:::{grid-item-card} Immutable frame publication
:link: published-frames
:link-type: doc

Identify the owner of a frame, a bounded reader or a process lifetime.
:::

::::

```{toctree}
:hidden:

0001-clean-room-provenance-and-license-firewall
published-frames
```

## Earlier decisions

Records 0002 to 0010 describe the engine at the time of each decision.
Use the {doc}`current API </api/index>` for imports and examples.

```{toctree}
:maxdepth: 1

0002-sans-io-layers-profiles-and-closed-events
0003-two-tier-packed-viewport-and-rle-scrollback
0004-zero-based-row-col-coordinates-and-sync-stepping
0005-utf8-c1-isolation-and-unicode-17-grapheme-width
0006-charset-designations-and-single-truth-mode-reconciliation
0007-rex-osc-7501-program-status-and-semantic-prompts
0008-mode-aware-input-encoding-and-paste-safety
0009-declarative-sequence-codec-and-stream-explainer
0010-transport-only-asyncio-and-diagnostic-pytest-plugin
```
