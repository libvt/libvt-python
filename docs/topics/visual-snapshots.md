# Store a styled snapshot

Install `libvt[syrupy]` and request the
{py:func}`~libvt.contrib.syrupy.vt_snapshot` fixture. The
{doc}`Syrupy recipe </examples/testing/syrupy-snapshots>` shows a saved terminal
alongside the matching cells.

## Mask a machine-specific path

```{doctest}
>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = Terminal(rows=1, cols=20)
>>> term.feed_text("界 C:/Temp/run")
>>> rules = [(PureWindowsPath("C:/Temp"), "<DIR>")]
>>> before = term.frame
>>> view = vt_screen(before, scrubbers=rules)
>>> "界 <DIR>/run" in serialize_vt_snapshot(view)
True
>>> term.frame.text
'界 C:/Temp/run'
>>> term.feed(b"!")
>>> change = vt_screen(term.frame, diff=before, scrubbers=rules)
>>> "row 0 cols 12..13" in serialize_vt_snapshot(change)
True
```

## Check the stored value

```python
from libvt.testing import golden


def test_ready(vt_terminal, vt_snapshot):
    vt_terminal.feed(b"\x1b[1;32mOK")
    assert vt_snapshot == golden(vt_terminal.frame)
```

Run `pytest --snapshot-update` once to save the expected value. A later failure
identifies the changed physical columns. A nested mapping retains each value's
key path. See {py:class}`~libvt.contrib.syrupy.VtSnapshotExtension` for shared
scrubbers and {py:func}`~libvt.testing.vt_screen` for a selected region.

## Locate a change inside a collection

The first character below occupies two columns. The diff identifies the
first pane and column 2, where the next character changed.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> pane = Terminal(rows=1, cols=8)
>>> pane.feed_text("界A")
>>> extension = VtSnapshotExtension()
>>> saved = extension.serialize({"panes": [pane]})
>>> pane.feed_text("\r界B")
>>> changed = extension.serialize({"panes": [pane]})
>>> next(extension.diff_lines(changed, saved))
"[panes][#0] row 0 cols 2..3: 'A' -> 'B'"
```
