---
hide-toc: true
---

(index)=

# libvt

Headless terminal emulator and VT parser for Python (`>= 3.12`, CPython and
PyPy, typed, zero runtime dependencies) to inspect screen contents, cursor
positions, and cell styles, or test terminal programs.

:::{vt-player}
:::

## Install

:::{tab} uv
```console
$ uv add --prerelease=allow libvt
```
:::

:::{tab} pip
```console
$ pip install --pre libvt
```
:::

`libvt` is pre-1.0; minor and pre-release versions may include breaking API
changes, so pin a version range in your project dependencies.

## Documentation

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Quickstart
:link: quickstart
:link-type: doc
Feed terminal output, inspect cells and styles, and assert screen state.
:::

:::{grid-item-card} Examples & Recipes
:link: examples/index
:link-type: doc
Browse runnable Python recipes for terminal emulation, ANSI parsing, PTY automation, tmux compositing, and testing.
:::

:::{grid-item-card} Topics
:link: topics/index
:link-type: doc
Architecture and scrollback, immutable snapshots, terminal testing, synchronized redraws (`?2026`), protocols and input, and migrating from `pyte`.
:::

:::{grid-item-card} API Reference
:link: api/index
:link-type: doc
Public modules, classes, functions, and `vt_*` pytest fixtures.
:::

:::{grid-item-card} Project & ADRs
:link: project/index
:link-type: doc
Contributing, code style, releases, and Architecture Decision Records `0001`–`0010`.
:::

::::

```{toctree}
:hidden:

quickstart
examples/index
topics/index
api/index
project/index
history
migration
GitHub <https://github.com/libvt/libvt-python>
```
