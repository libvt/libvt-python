(topics-snapshots)=

# Snapshots

{class}`libvt.Snapshot <libvt.snapshot.Snapshot>` freezes a terminal's active
viewport, scrollback history, cursor state, active DEC/ANSI modes, semantic
prompt zones, program status, and graphics placements at one point in time.
Because {class}`~libvt.terminal.Terminal` mutates its rows in place on every
{meth}`~libvt.terminal.Terminal.feed` call, a `Snapshot` gives callers an
immutable 2D screen value safe to pass across threads, store in UI state, diff
across test steps, or return from multiplexer adapters such as
{func}`~libvt.contrib.tmux.capture.decode_tmux_capture`.

## What a `Snapshot` looks like

Render any `Snapshot` visually as a column-aligned `┌──┐` box with
{func}`~libvt.testing.format_screen_box` (marking soft-wrapped rows with a
trailing `W`), or include its cursor, mode header, and run-length `SGR` style
spans with {func}`~libvt.testing.serialize_vt_snapshot`:

```python
>>> import libvt
>>> from libvt.testing import format_screen_box, serialize_vt_snapshot
>>> term = libvt.Terminal(rows=3, cols=16)
>>> term.feed(
...     b"\x1b[1;32mPASS\x1b[0m suite=core_parser\r\n"
...     b"\x1b[7m> rerun\x1b[0m"
... )
>>> snap = term.committed
>>> print(format_screen_box(snap))
┌────────────────┐
│PASS suite=core_│W
│parser          │
│> rerun         │
└────────────────┘
>>> print(serialize_vt_snapshot(snap))
size=16x3 cursor=(2,7,vis=True) alt=False modes=[]
┌────────────────┐
│PASS suite=core_│W
│parser          │
│> rerun         │
└────────────────┘
styles:
  r0[0..4]: bold fg=green
  r2[0..7]: reverse
```

Once captured, `snap` never mutates when later bytes arrive on `term`:

```python
>>> import libvt
>>> from libvt.testing import format_screen_box
>>> term = libvt.Terminal(rows=2, cols=12)
>>> term.feed(b"step 1\r\nready")
>>> snap = term.committed
>>> term.feed(b"\x1b[2J\x1b[Hstep 2")
>>> print(format_screen_box(snap))
┌────────────┐
│step 1      │
│ready       │
└────────────┘
>>> print(format_screen_box(term.committed))
┌────────────┐
│step 2      │
│            │
└────────────┘
```

## `term.committed` vs `term.snapshot()`

Choose between two capture points depending on whether you want completed
frames or raw in-flight buffer state:

- {attr}`term.committed <libvt.terminal.Terminal.committed>` returns the last
  completed frame, holding steady while synchronized output (`?2026`) is open
  (`CSI ? 2026 h` … `CSI ? 2026 l`) so UI renderers, observers, and test
  predicates never read half-erased screens.
- {meth}`term.snapshot() <libvt.terminal.Terminal.snapshot>` captures the live
  working buffer immediately, even inside an open `?2026` block (reusing the
  cached `Snapshot` in `O(1)` when no cells or metadata changed since the last
  call).

```python
>>> import libvt
>>> from libvt.testing import format_screen_box
>>> term = libvt.Terminal(rows=2, cols=16)
>>> term.feed(b"frame 1\r\nstatus: ok")
>>> term.feed(b"\x1b[?2026h\x1b[2J\x1b[Hredrawing...")
>>> print(format_screen_box(term.committed))
┌────────────────┐
│frame 1         │
│status: ok      │
└────────────────┘
>>> print(format_screen_box(term.snapshot()))
┌────────────────┐
│redrawing...    │
│                │
└────────────────┘
>>> term.feed(b"\r\x1b[2Kframe 2\r\nstatus: done\x1b[?2026l")
>>> print(format_screen_box(term.committed))
┌────────────────┐
│frame 2         │
│status: done    │
└────────────────┘
```

When passed a `Terminal`, {func}`~libvt.testing.assert_screen`,
{func}`~libvt.testing.assert_screen_box`, and `format_screen_box` read
`term.snapshot()`, while {func}`~libvt.testing.vt_screen` and
`serialize_vt_snapshot` read `term.committed`. See
{ref}`testing-working-and-committed-frames` for matching frames across both
helpers.

## Cells, 2D region slices, and `display_lines`

A `Snapshot` supports the same zero-based `(row, col)` indexing and slicing as
{class}`~libvt.screen.Screen`:

- `snap[row, col]` returns an immutable {class}`~libvt.views.Cell` (`text`,
  `width_role`, {class}`~libvt.style.Style`, and optional
  {class}`~libvt.style.Hyperlink`).
- `snap[row]` returns a {class}`~libvt.views.RowView` with contiguous
  {attr}`~libvt.views.RowView.runs` of identically styled text.
- `snap[r0:r1, c0:c1]` returns a rectangular {class}`~libvt.views.RegionView`
  that also serializes directly as a sub-grid box.
- {attr}`~libvt.snapshot.Snapshot.lines` omits unwritten trailing blank cells,
  {attr}`~libvt.snapshot.Snapshot.display_lines` pads every row to full column
  width with spaces (clipping split wide characters cleanly at slice edges),
  and {attr}`~libvt.snapshot.Snapshot.unwrapped_text` (along with full-width
  {attr}`~libvt.views.RegionView.unwrapped_text` slices) joins soft-wrapped
  continuation rows while preserving hard linebreaks (`"\n"`):

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot
>>> term = libvt.Terminal(rows=2, cols=10)
>>> term.feed(b"\x1b[1;32mOK\x1b[0m  done\r\nnext  item")
>>> snap = term.committed
>>> snap[0, 0].text, snap[0, 0].style.bold, snap[0, 0].style.fg
('O', True, <AnsiColor.GREEN: 2>)
>>> [(run.text, run.style.bold) for run in snap[0].runs]
[('OK', True), ('  done', False)]
>>> snap.lines
('OK  done', 'next  item')
>>> snap.display_lines
('OK  done  ', 'next  item')
>>> print(serialize_vt_snapshot(snap[0:2, 0:4]))
size=4x2 region=True
┌────┐
│OK  │
│next│
└────┘
styles:
  r0[0..2]: bold fg=green
```

### Crop a region again

A region accepts the same row and column indices as its source. Nested indices
are relative to the crop. Read `columns` to locate it in the source grid. A
live region resolves its selected viewport coordinates from the live screen on
each read, staying aligned across scrolls, reflows, and resizes while clipping
to the current dimensions. A snapshot region keeps its captured rows and
dimensions.

```python
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=6)
>>> term.feed(b"ABCDEF\r\nghijkl")
>>> outer = term.committed[:, 1:5]
>>> inner = outer[:, 1:-1]
>>> inner.display_lines, inner.columns
(('CD', 'ij'), range(2, 4))
>>> inner[0].full_row.text
'ABCDEF'
```

Retaining a live region alongside a snapshot region shows how each behaves
across scrolling and reflow:

```python
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=6)
>>> term.feed(b"012345\r\nabcdef")
>>> live = term[:, 1:5]
>>> frozen = term.committed[:, 1:5]
>>> term.feed(b"\r\nghijkl")
>>> live.lines, frozen.lines
(('bcde', 'hijk'), ('1234', 'bcde'))
>>> term.resize(rows=2, cols=4, reflow=True)
>>> live.lines, live.columns, frozen.lines
(('hij', 'l'), range(1, 4), ('1234', 'bcde'))
```

A row's `used` extent includes written background-only cells. Its `text_used`
extent ends with the text. Both are measured from the start of the row view.

## Locate text by cell coordinates

Use {meth}`~libvt.snapshot.Snapshot.find_cells` to locate a label in the active
viewport. Each {class}`~libvt.snapshot.CellSpan` gives a zero-based row and a
half-open column range. Use the start column for a
{class}`~libvt.input.MouseEvent`, or slice the snapshot with both columns.

```python
>>> from libvt import Terminal
>>> from libvt.input import MouseAction, MouseButton, MouseEvent
>>> term = Terminal(rows=2, cols=16)
>>> term.feed("\x1b[?1000;1006h界界界·Go".encode())
>>> snap = term.committed
>>> (hit,) = snap.find_cells("Go")
>>> hit
CellSpan(row=0, start=7, stop=9)
>>> snap[hit.row, hit.start:hit.stop].text
'Go'
>>> term.encode(MouseEvent(MouseButton.LEFT, MouseAction.PRESS, hit.row, hit.start))
b'\x1b[<0;8;1M'
```

## Stateless scrollback paging (`viewport()`)

Primary-screen snapshots retain frozen scrollback alongside the active
viewport. {meth}`Snapshot.viewport <libvt.snapshot.Snapshot.viewport>` returns
a `(rows, cols)` {class}`~libvt.views.RegionView` shifted `offset` lines
backward into scrollback (clamped to available history) without mutating the
live `Terminal`. When {attr}`~libvt.snapshot.Snapshot.active_is_alt` is `True`
(alternate screen `?1049h`), `viewport()` stays isolated to the alternate
screen without blending primary scrollback:

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot
>>> term = libvt.Terminal(rows=2, cols=12)
>>> term.feed(b"line 1\r\nline 2\r\nline 3\r\nline 4")
>>> snap = term.committed
>>> len(snap.history), snap.scrolled_total
(2, 2)
>>> print(serialize_vt_snapshot(snap.viewport(offset=0)))
size=12x2 region=True
┌────────────┐
│line 3      │
│line 4      │
└────────────┘
>>> print(serialize_vt_snapshot(snap.viewport(offset=2)))
size=12x2 region=True
┌────────────┐
│line 1      │
│line 2      │
└────────────┘
```

Use {meth}`~libvt.snapshot.Snapshot.at_abs` to read an absolute row in a
retained snapshot. When reading that row from a live tmux observer, check
the {ref}`bookmark epoch <tmux-row-bookmarks>` before reusing the number.

## Metadata, semantic zones, `format()`, and `to_dict()`

Alongside cell grids, each `Snapshot` records terminal metadata at that
generation ({attr}`~libvt.snapshot.Snapshot.cursor`,
{attr}`~libvt.snapshot.Snapshot.modes`, {attr}`~libvt.snapshot.Snapshot.title`,
{attr}`~libvt.snapshot.Snapshot.cwd` from `OSC 7`,
{attr}`~libvt.snapshot.Snapshot.prompt_zones` from `OSC 133`,
{attr}`~libvt.snapshot.Snapshot.program_status` from `OSC 7501` and `OSC 9;4`,
{attr}`~libvt.snapshot.Snapshot.appearance`, and
{attr}`~libvt.snapshot.Snapshot.placements`), renders to plain text, VT escape
sequences, or HTML via {meth}`~libvt.snapshot.Snapshot.format` and
{class}`~libvt.format.OutputFormat` (passing `unwrap=True` to join
soft-wrapped rows onto a single line in `PLAIN` and `HTML`), and exports a
deterministic JSON-compatible dictionary via
{meth}`~libvt.snapshot.Snapshot.to_dict`:

```python
>>> import libvt
>>> from libvt.terminal import OutputFormat
>>> term = libvt.Terminal(rows=2, cols=14)
>>> term.feed(b"\x1b]2;build\x07\x1b]133;A\x07$ \x1b]133;B\x07\x1b[1mmake\x1b[0m\r\nok")
>>> snap = term.committed
>>> snap.title, len(snap.prompt_zones)
('build', 2)
>>> "<span" in snap.format(OutputFormat.HTML)
True
>>> payload = snap.to_dict()
>>> payload["title"], payload["lines"], payload["cursor"]["row"]
('build', ['$ make', 'ok'], 1)
```

### Continue after replaying VT output

Replay `OutputFormat.VT` into a fresh {class}`~libvt.terminal.Terminal`
with the snapshot's dimensions and the source terminal's profile. The replay
restores the active viewport, its cursor, scroll margins, cell protection,
and the active SGR, OSC 8, and DECSCA pen. A pending wrap resumes when the
export can reprint the margin glyph. An erased margin cell stays erased.
The formatter can switch grapheme modes while painting stored glyphs and
restores the active mode for subsequent input.

```python
>>> from libvt import Terminal
>>> from libvt.terminal import OutputFormat
>>> live = Terminal(rows=2, cols=3)
>>> live.feed(b"\x1b[31mABC")
>>> replay = Terminal(rows=2, cols=3)
>>> replay.feed_str(live.committed.format(OutputFormat.VT))
>>> replay.feed(b"D")
>>> replay.committed.lines, replay[1, 0].style.fg == live[0, 2].style.fg
(('ABC', 'D'), True)
```

Retain the original input for replays that depend on unfinished control
sequences, saved cursor slots, tab stops, scrollback, inactive buffers, or
glyphs assembled using different modes within a single cell.

For asserting, scrubbing, and diffing `Terminal` and `Snapshot` grids in test
suites, see {doc}`testing`.
