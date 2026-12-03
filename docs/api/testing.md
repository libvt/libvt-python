# `libvt.testing`

Tool-agnostic visual screen assertions, boxed VT + `SGR` snapshot
serialization, row-local scrubbing, and diff formatting with
no runtime dependencies:

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = libvt.Terminal(rows=2, cols=18)
>>> term.feed(b"\x1b[1;32mOK\x1b[0m  port=54192\r\nready")
>>> print(serialize_vt_snapshot(vt_screen(term, scrubbers=[(r"port=\d+", "port=<PORT>")])))
size=18x2 cursor=(1,5,vis=True) alt=False modes=[]
┌──────────────────┐
│OK  port=<PORT>   │
│ready             │
└──────────────────┘
styles:
  r0[0..2]: bold fg=green
```

See {doc}`../topics/snapshots` and {doc}`../topics/testing` for choosing between
immutable {class}`~libvt.terminal.Snapshot` objects, inline
{func}`~libvt.testing.assert_screen_box` checks, and
{func}`~libvt.testing.serialize_vt_snapshot` strings.

```{eval-rst}
.. automodule:: libvt.testing
   :members:
   :exclude-members: ScrubberSpec, VtTarget

.. py:type:: ScrubberSpec
   :module: libvt.testing
   :canonical: tuple[str | re.Pattern[str], str]

   Regex ``(pattern, replacement)`` pair accepted by :func:`~libvt.testing.serialize_vt_snapshot` and :func:`~libvt.testing.vt_screen`.

.. py:type:: VtTarget
   :module: libvt.testing
   :canonical: Terminal | Snapshot | Screen | RegionView | TmuxCaptureResult

   Terminal, snapshot, screen, region slice, ``tmux`` capture result, or duck-typed pane wrapper (``.terminal``, ``.snapshot()``, or ``.capture_vt()``) accepted by :func:`~libvt.testing.vt_screen` and :func:`~libvt.testing.serialize_vt_snapshot`.
```
