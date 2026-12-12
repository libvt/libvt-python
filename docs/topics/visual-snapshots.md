# Store a styled snapshot

Install `libvt[syrupy]` and request the
{py:func}`~libvt.contrib.syrupy.vt_snapshot` fixture. The
{doc}`Syrupy recipe </examples/testing/syrupy-snapshots>` shows a saved terminal
alongside the matching cells.

Syrupy stores a bare frame in the versioned {py:func}`~libvt.testing.golden`
format, including inside lists and mappings. Scrubbers replace selected
text before formatting the row.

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

{py:func}`~libvt.testing.format_screen_box`,
{py:func}`~libvt.testing.assert_box` and {py:func}`~libvt.testing.golden` use
the same path substitutions.

```{doctest}
>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.testing import assert_box, format_screen_box
>>> term = Terminal(rows=1, cols=20)
>>> term.feed_text("C:/Temp/run")
>>> rules = [(PureWindowsPath("C:/Temp"), "<DIR>")]
>>> box = format_screen_box(term, scrubbers=rules)
>>> assert_box(term, box, scrubbers=rules)
```

Wrap the frame in {py:func}`~libvt.testing.vt_screen` to keep an existing Amber
snapshot with a `size=` header. Use the same wrapper to select a region
or compare two frames.

```{doctest}
>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = Terminal(rows=1, cols=20)
>>> term.feed_text("C:/Temp/run")
>>> rules = [(PureWindowsPath("C:/Temp"), "<DIR>")]
>>> extension = VtSnapshotExtension.configure(scrubbers=rules)()
>>> legacy = vt_screen(term.frame)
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
>>> from pathlib import PurePosixPath
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> term = Terminal(rows=1, cols=16)
>>> term.feed(b"/tmp\x1b[8G \x1b[13G!")
>>> compact = VtSnapshotExtension.configure(scrubbers=[(PurePosixPath("/tmp"), "界")])()
>>> [s for s in compact.serialize(term.frame).splitlines() if s.startswith("unwritten")]
['unwritten 0,2:5', 'unwritten 0,6:10']
```

Review sparse rows when updating an extent-only golden. Syrupy accepts
older spellings that explicitly describe the same gaps. Use
{py:func}`~libvt.testing.golden` when a typed space and a cursor jump should
compare differently. A `size=` box displays both as spaces.

## Set defaults for a test module

Use {py:meth}`~libvt.contrib.syrupy.VtSnapshotExtension.configure` when a suite
compares terminal text and cursor position. Pass the returned class to
`snapshot.with_defaults(extension_class=...)`.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> TextSnapshot = VtSnapshotExtension.configure(include_styles=False, include_cursor_shape=False)
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[32mOK")
>>> TextSnapshot().serialize(term.frame).splitlines()[-1]
'cursor 0,2 visible'
```

## Snapshot a cropped tmux capture

{py:func}`~libvt.contrib.tmux.decode_capture` can receive a pane's cursor
position on its own. {py:func}`~libvt.testing.golden` preserves which fields
were reported when you slice the frame.

```{doctest}
>>> from libvt.contrib.tmux import decode_capture
>>> from libvt.testing import golden
>>> pane = decode_capture(b"A\n", rows=1, cols=4, metadata={"cursor_x": 2, "cursor_y": 0})
>>> golden(pane.frame[:, 1:]).serialize().splitlines()[-1]
'cursor 0,1 unknown-shape unknown-visibility'
```

Use `include_cursor=False` to compare cells alone. Inspect
{py:attr}`~libvt.frame.Frame.fidelity` for other capture details.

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

## Compare resolved colors

{py:func}`~libvt.testing.golden` with `colors="resolved"` catches palette
changes. Change the background of unwritten columns and the color of an
indexed underline without writing new cells.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.testing import diff, golden
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b]11;#102030\x07\x1b]4;19;#102132\x07")
>>> term.feed(b"\x1b[30;41;4;58;5;19mX\x1b[m")
>>> before = golden(term.frame, colors="resolved")
>>> term.feed(b"\x1b]11;#304050\x07\x1b]4;19;#abcdef\x07")
>>> after = golden(term.frame, colors="resolved")
>>> changed = diff(before, after)
>>> "+style 0,1:4 bg=#304050" in changed, "underline-rgb=#abcdef" in changed
(True, True)
```
