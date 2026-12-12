# Deprecations

## Active Deprecations

| Deprecated | Replacement | Since |
| ---------- | ----------- | ----- |
| {func}`libvt.testing.path_mask` | Pass the path to `golden(mask=[path])` or `scrubbers=[(path, "<TMP>")]` | Packed cells edition |

`path_mask` still returns the same pattern and now emits a
`DeprecationWarning`. Both arguments take a `pathlib.PurePath` and match a
path wrapped over rows, a Windows spelling and the macOS `/private` alias.

See [history](../history.md) for past changes and the
[migration guide](../migration.rst) for upgrading between versions.

## Deprecation Policy

See [Public API -- Deprecation Process](public-api.md#deprecation-process).
