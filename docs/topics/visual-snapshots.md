(topics-snapshots)=

# Store a styled snapshot

Install `libvt[syrupy]` and use the {py:func}`~libvt.contrib.syrupy.vt_snapshot`
fixture to save and diff styled terminal screens. See the
{doc}`Syrupy recipe </examples/testing/syrupy-snapshots>` for a complete example.

```python
from libvt.testing import golden


def test_ready(vt_terminal, vt_snapshot):
    vt_terminal.feed(b"\x1b[1;32mOK")
    assert vt_snapshot == golden(vt_terminal.frame)
```

Run `pytest --snapshot-update` once to save the expected screen, then `pytest`
to compare future runs. `assert term.frame == vt_snapshot` and
`assert term == vt_snapshot` also compare styled cells, cursor shape, and
written spaces. Check `term.frame.modes`, `term.frame.buffer_kind`, and
`term.frame.input_state` directly for modes and keyboard protocol state.

Syrupy stores terminals, frames, regions, and {py:func}`~libvt.testing.vt_screen`
views in the same versioned {py:func}`~libvt.testing.golden` format (`rows x cols`),
including inside lists and mappings. Scrubbers replace dynamic text before
formatting, even across soft wraps.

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

Wrap a terminal or frame in {py:func}`~libvt.testing.vt_screen` to select a
`Rect` or half-open tuple region, add per-capture masks or scrubbers, override
style or cursor-shape settings, or compare two frames.

```{doctest}
>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = Terminal(rows=1, cols=20)
>>> term.feed_text("C:/Temp/run")
>>> rules = [(PureWindowsPath("C:/Temp"), "<DIR>")]
>>> extension = VtSnapshotExtension.configure(scrubbers=rules)()
>>> view = vt_screen(term.frame)
>>> extension.serialize(view) == serialize_vt_snapshot(term.frame, scrubbers=rules)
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
there; `scrubbers=[(path, ...)]` and `mask=[path]` accept `pathlib.PurePath`
values directly.

The scrub reads only the rows you give it and the wrap flag the terminal
stored for each. It does not guess which rows belong together. When the first
row of a wrapped line has already scrolled out of the frame, the rows that
remain are scrubbed on their own. The macOS spelling is matched as text, so
a Linux, macOS, or Windows run applies the same rule.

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
older spellings that explicitly describe the same gaps, and every snapshot
helper compares typed spaces separately from cursor jumps.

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

## Serialize without pytest

Use {py:class}`~libvt.contrib.syrupy.VtSnapshotExtension` directly when
serializing frames outside a fixture:

```{doctest}
>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> from libvt.modes import DecMode
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"ready\x1b[?2004h")
>>> extension = VtSnapshotExtension()
>>> extension.serialize(term) == extension.serialize(term.frame)
True
>>> DecMode.BRACKETED_PASTE in term.frame.modes
True
>>> extension.serialize(term.frame).splitlines()[0]
'libvt-frame 2 1x6'
```

A later failure identifies the changed physical columns, and nested mappings
retain each key path. See {py:class}`~libvt.contrib.syrupy.VtSnapshotExtension`
for shared scrubbers and {py:func}`~libvt.testing.vt_screen` for a selected
region.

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

(topics-snapshots-offline-report)=

## Review a failure offline

The {download}`report example <../../examples/failure_report.py>` compares two
viewports and puts the changes and current screen in one HTML file. Run this
from the source tree, then open `failure.html` in a browser.

```python
import pathlib

from examples.failure_report import failure_report
from libvt import Terminal

term = Terminal(rows=2, cols=24)
term.feed(b"job 1234: waiting")
before = term.frame
term.feed(b"\rjob 5678: \x1b[31mfailure")
report = failure_report(before, term.frame, scrubbers=(), mask=[r"\d+"])
assert "job ····: failure" in report
pathlib.Path("failure.html").write_text(report, encoding="utf-8")
```

The example omits scrollback and hyperlinks. It blanks concealed
cells, applies your substitutions, then masks matching cells on both
screens. Use trusted regular expressions. Each viewport can contain up to
16,384 cells and 65,536 code points.

Review both sections before sharing. A password or URL printed on screen
remains readable unless a rule covers it, including text from the old
screen in the diff.
