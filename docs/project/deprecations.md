# Deprecations

## Active Deprecations

There are currently no active deprecations in the `0.0.x` pre-alpha series.

See [history](../history.md) for past changes and the
[migration guide](../migration.md) for upgrading between versions.

## Recently Removed Pre-Alpha Shims

During pre-alpha stabilization (`0.0.1a10`–`0.0.1a12`), superseded shims were
removed outright rather than retained alongside their replacements:
`PtyTerminal.committed` (use `PtyTerminal.frame`), `aio.ReplyWriter` (use
{class}`~libvt.aio.Writer`), `libvt.testing.path_mask()` (pass
`pathlib.PurePath` to `mask=` or `scrubbers=`), `libvt.frame.CellSpan` (use
{class}`~libvt.frame.Span`), `libvt.accelerator` (use
{mod}`libvt.contrib.accelerator`), and `libvt.pytest_plugin` (use
{mod}`libvt.contrib.pytest`).

## Deprecation Policy

See [Public API -- Deprecation Process](public-api.md#deprecation-process).
