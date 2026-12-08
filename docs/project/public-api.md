# Public API

The [API reference](../api/index.md) lists the public modules and the names
each one exports. Use `dir(libvt)` to discover the top-level imports.
The package loads each name when you first access it.

A [session](../api/session/index) owns a terminal. Read `terminal.frame` to
keep a published display. Index the frame by row and each row by cell, or
use `frame[row, col]`. A [held update](../topics/publications) leaves the
published frame unchanged until the application finishes its redraw.

The [module list](../api/modules.rst) groups specialized imports by task.
The [module paths](../api/module-paths.rst) include compatibility imports
for existing callers. Modules and names prefixed with `_` can change
between releases.

## Pre-1.0 Stability Policy

`libvt` is in pre-alpha (`0.0.1a8`) and pre-1.0:

- **Pre-`0.1` releases** (`0.0.x`) and **minor versions** (`0.x` -> `0.y`) may
  include breaking API changes.
- **Patch versions** (`0.x.y` -> `0.x.z`, for `x >= 1`) contain bug fixes only.
- **Pin your dependency**: use `libvt>=0.0.1a8,<0.1` for the `0.0.x` series
  (and `>=0.x,<0.y` once `0.1.0` is released).

Breaking changes are recorded in [changelog](../history.md) and
[migration](../migration.rst).

## Deprecation Process

Before removing or changing public API (from `0.1.0` onward):

1. Emit a `DeprecationWarning` for at least one minor release.
2. Document the replacement in the release notes and
   [migration](../migration.rst).
3. Remove the deprecated symbol in a subsequent minor release.
