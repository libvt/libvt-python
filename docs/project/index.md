(project)=

# Project

The {doc}`quickstart </quickstart>` runs the installed package.
The {doc}`companion programs </topics/companions>` and
{doc}`game tour </topics/example-programs>` run from its source distribution.

## Build and verify

```console
$ uv sync --group dev
$ uv run pytest
$ uv build
$ uv run sphinx-build -W -b dirhtml docs docs/_build/dirhtml
$ python -m http.server --directory docs/_build/dirhtml
```

Open the address printed by the server. The {doc}`example gallery </examples/index>`
shows the Python used for each step, its output and its source download.

## Design and migration

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Project constitution
:link: constitution
:link-type: doc

Read the five objectives for the Python library and the goals for its companions.
:::

:::{grid-item-card} Immutable frame publication
:link: adr/published-frames
:link-type: doc

Trace ownership from emulator input through a published frame to a reader.
:::

:::{grid-item-card} Clean-room provenance and licensing
:link: adr/0001-clean-room-provenance-and-license-firewall
:link-type: doc

Find the project rules for reference implementations and fixtures.
:::

:::{grid-item-card} Migrate a caller
:link: /migration
:link-type: doc

Map screen reads, capture, waits and errors to the current API.
:::

::::

```{toctree}
:hidden:

Public API <public-api>
Compatibility <compatibility>
Conformance <conformance>
Provenance ledger <provenance>
Checkpoint file format </topics/checkpoint-format>
Deprecations <deprecations>
Benchmarking <benchmark>
Contributing <contributing>
Project constitution <constitution>
Architecture Decisions <adr/index>
```
