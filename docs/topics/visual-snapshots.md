# Store a styled snapshot

Install `libvt[syrupy]` and request the
{py:func}`~libvt.contrib.syrupy.vt_snapshot` fixture. The
{doc}`Syrupy recipe </examples/testing/syrupy-snapshots>` shows a saved terminal
alongside the matching cells.

A bare frame, a frame inside a list or mapping, and an unconfigured
{py:func}`~libvt.testing.vt_screen` use the same versioned
{py:func}`~libvt.testing.golden` presentation. Scrubbers replace the selected
text before the row is rendered. Explicit style, cursor-shape and transition
options select the corresponding {py:func}`~libvt.testing.serialize_vt_snapshot`
presentation.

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

Compare an existing Amber snapshot with a `size=` header by selecting
the explicit style presentation. Its cursor, buffer kind, modes and style
intervals use the legacy spelling.

```{doctest}
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> extension = VtSnapshotExtension.configure(scrubbers=rules)()
>>> legacy = vt_screen(term.frame, include_styles=True)
>>> extension.serialize(legacy) == serialize_vt_snapshot(term.frame, scrubbers=rules)
True
>>> extension.serialize(term.frame).splitlines()[0]
'libvt-frame 2 1x20'
```

## Track written and skipped columns

The `libvt-frame 2` header distinguishes these snapshots from version one.
A version-one row could represent a typed space or an empty column. Review
that difference when updating a baseline with `pytest --snapshot-update`.

Each versioned row records its written extent. An `unwritten Y,A:B`
record identifies a gap inside that extent, in zero-based, half-open display
columns. Moving a typed space across a gap changes the snapshot even when
the row text and cursor are identical. Scrubbers report the columns in the
resulting picture.

```{doctest}
>>> term = Terminal(rows=1, cols=16)
>>> term.feed(b"/tmp\x1b[8G \x1b[13G!")
>>> from pathlib import PurePosixPath
>>> compact = VtSnapshotExtension.configure(scrubbers=[(PurePosixPath("/tmp"), "界")])()
>>> [s for s in compact.serialize(term).splitlines() if s.startswith("unwritten")]
['unwritten 0,2:5', 'unwritten 0,6:10']
```

Earlier versioned goldens stored only the row's written extent. Review the
new gap records when updating a saved sparse row. A dense row keeps its
existing representation. The explicit `size=` presentation records visible
text and style intervals.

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
