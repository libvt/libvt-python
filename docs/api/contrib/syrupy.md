# `libvt.contrib.syrupy`

Optional [syrupy](https://syrupy-project.github.io/syrupy/) `.ambr` adapter and
conditional `pytest11` fixture built on top of {mod}`libvt.testing`'s
tool-agnostic {func}`~libvt.testing.serialize_vt_snapshot`,
{func}`~libvt.testing.vt_screen`, and {func}`~libvt.testing.format_vt_diff_lines`
helpers. Install with the `syrupy` extra:

```console
$ uv add --dev "libvt[syrupy]>=0.0.1a6,<0.1"
```

When `syrupy` is active in `pytest`, `libvt_syrupy` automatically registers
{fixture}`vt_snapshot` (and omits it from `pytest --fixtures` when `syrupy` is
uninstalled or disabled via `-p no:syrupy`):

```python
>>> import libvt
>>> from libvt.testing import vt_screen
>>> def test_tui_banner(vt_snapshot):
...     term = libvt.Terminal(rows=2, cols=18)
...     term.feed(b"\x1b[1;32mREADY\x1b[0m  pid=48210\r\nok")
...     assert vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")]) == vt_snapshot
>>> class _VerifyAmbr:  # doctest: +HIDE
...     def __eq__(self, other: object) -> bool:  # doctest: +HIDE
...         out = vt_snapshot.extension.serialize(other)  # doctest: +HIDE
...         return "│READY  pid=<PID>  │" in out and "bold fg=green" in out  # doctest: +HIDE
>>> test_tui_banner(_VerifyAmbr())  # doctest: +HIDE
```

See {doc}`../../topics/testing` for using
{func}`~libvt.testing.serialize_vt_snapshot` and {func}`~libvt.testing.vt_screen`
without `syrupy`, or sharing row scrubbers with
{meth}`VtSnapshotExtension.configure <libvt.contrib.syrupy.VtSnapshotExtension.configure>`.

## Fixture

```{eval-rst}
.. py:module:: libvt.contrib.syrupy

.. autofixture:: libvt.contrib.syrupy.vt_snapshot
```

## Extension

```{eval-rst}
.. autoclass:: libvt.contrib.syrupy.VtSnapshotExtension
   :members:

.. autofunction:: libvt.contrib.syrupy.get_vt_snapshot_extension
```
