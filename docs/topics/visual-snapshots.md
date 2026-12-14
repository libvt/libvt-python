(topics-snapshots)=

# Store a styled snapshot

Install `libvt[syrupy]` and request the
{py:func}`~libvt.contrib.syrupy.vt_snapshot` fixture. The
{doc}`Syrupy recipe </examples/testing/syrupy-snapshots>` shows a saved terminal
alongside the matching cells.

Syrupy stores a bare frame in the versioned {py:func}`~libvt.testing.golden`
format, including inside lists and mappings. Scrubbers replace selected
text before formatting the rows, including text that a soft wrap split
across rows.

Use `assert term.frame == vt_snapshot` to compare styled cells,
cursor shape and the positions of written spaces. Passing the terminal
itself keeps the `size=` format, including its active buffer and
selected modes such as bracketed paste. Check `term.frame.input_state`
directly for keyboard protocol settings. The pytest plugin loads the
Amber adapter on demand.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"ready")
>>> extension = VtSnapshotExtension()
>>> before = extension.serialize(term)
>>> term.feed(b"\x1b[?2004h")
>>> extension.serialize(term) == before
False
>>> "BRACKETED_PASTE" in extension.serialize(term)
True
>>> extension.serialize(term.frame).splitlines()[0]
'libvt-frame 2 1x6'
```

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

## Scrub a path that wraps or changes spelling

One list of `scrubbers=` rules serves every operating system. A rule
written for a directory matches that directory however the program prints it:

- A path that a soft wrap split over two rows matches as one line. The
  scrubbed line keeps only the rows it needs and the rows below it move up.
- A Windows path matches in any letter case, with `\` or `/` between
  components, and with `C:` or `c:`. Separators in the rest of that word
  read as `/`, so the line reads like the one a POSIX path produces.
- A rule for a path under `/var`, `/tmp` or `/etc` also matches the
  `/private` spelling that macOS prints, and the reverse.

At 20 columns the two paths below wrap at different places, yet the stored
values are equal, including the cursor row.

```{doctest}
>>> from pathlib import PurePosixPath, PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.testing import golden
>>> def shown(path, separator):
...     term = Terminal(rows=3, cols=20)
...     term.feed_text(f"saved {path}{separator}out.txt\r\n$ ")
...     return term
>>> windows_dir = PureWindowsPath("C:/Users/ci/Temp/run1")
>>> windows = shown(windows_dir, "\\")
>>> posix = shown(PurePosixPath("/tmp/run1"), "/")
>>> windows.frame.lines, posix.frame.lines
(('saved C:\\Users\\ci\\Te', 'mp\\run1\\out.txt', '$ '), ('saved /tmp/run1/out.', 'txt', '$ '))
>>> from_windows = golden(windows, scrubbers=[(windows_dir, "<TMP>")])
>>> from_posix = golden(posix, scrubbers=[(PurePosixPath("/tmp/run1"), "<TMP>")])
>>> from_windows == from_posix
True
>>> from_windows.serialize().splitlines()[2:4]
['│saved <TMP>/out.txt │', '│$                   │']
```

`mask=` takes the same rules and keeps the layout. It replaces each matched
glyph with a placeholder of the same display width, so the wrap and the
column positions stay as the program drew them. Use `scrubbers=` when a
placeholder can be shorter than the text, and `mask=` when the layout is
part of what you check. A mask covers the path and leaves the file name after
it readable.

```{doctest}
>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.testing import golden
>>> windows_dir = PureWindowsPath("C:/Users/ci/Temp/run1")
>>> windows = Terminal(rows=3, cols=20)
>>> windows.feed_text(f"saved {windows_dir}\\out.txt\r\n$ ")
>>> masked = golden(windows, mask=[windows_dir]).serialize().splitlines()
>>> masked[2:4]
['│saved ··············│↪', '│·······\\out.txt     │']
```

Pass the path object, not `str(path)`. A string is a regular expression
there. {py:func}`~libvt.testing.path_mask` still works and warns that it is
deprecated; `scrubbers=[(path, ...)]` and `mask=[path]` replace it.

The scrub reads only the rows you give it and the wrap flag the terminal
stored for each. It does not guess which rows belong together. When the first
row of a wrapped line has already scrolled out of the frame, the rows that
remain are scrubbed on their own. The macOS spelling is matched as text, so
a Linux or Windows run applies the same rule; the tests do not run on macOS.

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
