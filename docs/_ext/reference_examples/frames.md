% example-for: frames/blank

Compare a printed space with the untouched cell beside it. The
{py:attr}`~libvt.frame.Cell.written` flag survives capture.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b" ")
>>> from libvt.frame import BLANK
>>> term.frame[0, 0].written, term.frame[0, 1] == BLANK
(True, True)
```

% example-for: frames/cell

Read the lead and continuation cells of a two-column glyph from the same
{py:class}`~libvt.frame.Frame`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed_text("A界")
>>> lead, tail = term.frame[0, 1], term.frame[0, 2]
>>> lead.text, lead.width, tail.width
('界', 2, 0)
```

% example-for: frames/cellpixels

Supply the measured font cell when accepting a new viewport with
{py:meth}`~libvt.terminal.Terminal.resize`. A saved frame keeps the previous
measurement.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=5)
>>> from libvt.frame import CellPixels
>>> before = term.frame
>>> term.resize(rows=3, cols=6, cell_pixels=CellPixels(9, 17))
>>> before.cell_pixels, tuple(term.frame.cell_pixels)
(None, (9, 17))
```

% example-for: frames/pixelposition

Pass cell-grid pixel coordinates as {py:class}`~libvt.frame.PixelPosition` when
encoding mouse events.

```{doctest}
>>> from libvt.frame import PixelPosition
>>> from libvt.input import Mouse
>>> event = Mouse("press", (1, 2), "left", pixels=PixelPosition(10, 20))
>>> event.pixels == (10, 20)
True
```

% example-for: frames/cellspan

Use {py:meth}`~libvt.frame.Region.find_cells` to turn a literal hit into
half-open display columns. The wide glyph occupies both selected columns.
A search can also start with the spaces before a word.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=10)
>>> term.feed_text("a界b界  Go")
>>> [(hit.row, hit.start, hit.stop) for hit in term.frame.find_cells("界")]
[(0, 1, 3), (0, 4, 6)]
>>> term.frame.find_cells("  Go")
(CellSpan(row=0, start=6, stop=10),)
```

% example-for: frames/changes

A renderer opening a new terminal requests a full repaint. Once it has saved a
{py:class}`~libvt.frame.Revision`, it can inspect just the changed spans.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> initial = term.changes_since()
>>> term.feed(b"OK\r")
>>> delta = term.changes_since(initial.frame.revision)
>>> initial.full_repaint, delta.full_repaint, [tuple(s) for s in delta.spans]
(True, False, [(0, 0, 2)])
```

% example-for: frames/command

OSC 633 supplies the command line. An execution and finish mark associate its
exit code with the corresponding {py:class}`~libvt.frame.CommandOutput`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=12)
>>> term.feed(b"\x1b]633;E;build\x07\x1b]633;C\x07err\x1b]633;D;3\x07")
>>> command = term.frame.shell.last_finished
>>> command.text, command.exit_code, command.output.text
('build', 3, 'err')
```

% example-for: frames/commandoutput

A shell execution mark opens an output range. The finish mark closes it before
the next prompt prints.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"\x1b]133;C\x07OK\x1b]133;D;0\x07$ ")
>>> output = term.frame.shell.last_finished.output
>>> output.text, output.complete, term.frame.text
('OK', True, 'OK$ ')
```

% example-for: frames/cursor

Fill a row exactly. The next printable byte consumes
{py:attr}`Cursor.pending_wrap` and moves the cursor to the second row.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=3)
>>> term.feed(b"abc")
>>> before = term.frame.cursor
>>> term.feed(b"d")
>>> (before.row, before.col, before.pending_wrap), tuple(term.frame.cursor.position)
((0, 2, True), (1, 1))
```

% example-for: frames/fidelity

A live terminal knows its cursor. A bare tmux capture loaded with
{py:func}`~libvt.contrib.tmux.decode_capture` has no cursor reading to publish.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.contrib.tmux import decode_capture
>>> live = Terminal(rows=1, cols=6).frame
>>> capture = decode_capture(["hello"], rows=1, cols=6).frame
>>> "cursor_position" in live.fidelity.unavailable, "cursor_position" in capture.fidelity.unavailable
(False, True)
>>> capture.cursor is None
True
```

% example-for: frames/frame

Retain one publication before feeding the next line. Reading
{py:attr}`~libvt.terminal.Terminal.frame` again returns the newer cells and
cursor.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"draft")
>>> saved = term.frame
>>> term.feed(b"\rfinal")
>>> saved.lines, term.frame.lines, saved.revision == term.frame.revision
(('draft', ''), ('final', ''), False)
```

% example-for: frames/frame/export-or-compare-a-frame

Export the saved publication with {py:meth}`Frame.to_vt` and feed it to another
terminal of the same size. Both receivers expose the same bold cell.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b[1mOK\x1b[0m")
>>> peer = Terminal(rows=1, cols=6)
>>> peer.feed(term.frame.to_vt())
>>> peer.frame.lines, peer.frame[0, 0].style.bold
(('OK',), True)
```

% example-for: frames/frame/inspect-terminal-metadata

Keep the title together with the viewport it described. A later OSC title update
changes a fresh {py:attr}`~libvt.terminal.Terminal.frame`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b]2;build\x07OK")
>>> report = term.frame
>>> term.feed(b"\x1b]2;done\x07")
>>> report.title, report.text, term.frame.title
('build', 'OK', 'done')
```

% example-for: frames/framesource

Accept a {py:class}`~libvt.frame.FrameSource` when a consumer only needs to
read. Both a terminal and its retained frame support the same function.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.frame import FrameSource
>>> def headline(source: FrameSource) -> str:
...     return source.frame[0].text
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"old")
>>> saved = term.frame
>>> term.feed(b"\rnew")
>>> headline(saved), headline(term)
('old', 'new')
```

% example-for: frames/match

Search across a soft wrap with {py:meth}`~libvt.frame.Region.find`. A single
logical match can occupy two physical rows.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=3)
>>> term.feed(b"abcdef")
>>> hit, = term.frame.find("cde")
>>> hit.text, [tuple(span) for span in hit.spans], hit.revision == term.frame.revision
('cde', [(0, 2, 3), (1, 0, 2)], True)
```

% example-for: frames/position

Convert the guest's one-based CSI cursor address to the zero-based
{py:attr}`~libvt.frame.Cursor.position` exposed to Python.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=3, cols=8)
>>> term.feed(b"\x1b[2;5H")
>>> pos = term.frame.cursor.position
>>> pos.row, pos.col
(1, 4)
```

% example-for: frames/promptkind

Read the two distinct boundary kinds on a prompt line. Both are stored on
{py:attr}`~libvt.frame.Frame.prompt_zones`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"\x1b]133;A\x07$ \x1b]133;B\x07")
>>> [zone.kind.name for zone in term.frame.prompt_zones]
['PROMPT_START', 'COMMAND_START']
```

% example-for: frames/promptzone

A finish mark retains the reported exit code and absolute row even after the
viewport scrolls. Read the physical location through
{py:attr}`~libvt.frame.Frame.prompt_zones`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"x\x1b]133;D;7\x07\r\nnext")
>>> zone = term.frame.prompt_zones[-1]
>>> zone.abs_row, zone.col, zone.exit_code, term.frame.viewport_row(zone.abs_row)
(0, 1, 7, None)
```

% example-for: frames/rect

Erase from the cursor to the right edge. The {py:class}`~libvt.events.Erased`
callback supplies a rectangle measured in cells.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.events import Erased
>>> events = []
>>> term = Terminal(rows=2, cols=6, on_event=events.append)
>>> term.feed(b"\x1b[2;3H\x1b[K")
>>> rect = next(event.rect for event in events if isinstance(event, Erased))
>>> rect.row, rect.col, rect.rows, rect.cols
(1, 2, 1, 4)
```

% example-for: frames/region

Slice the viewport in both dimensions. {py:attr}`Region.columns` remembers the
source columns while indexing into the crop starts at zero.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=7)
>>> term.feed(b"abcd\r\nwxyz")
>>> crop = term.frame[:, 1:3]
>>> crop.lines, list(crop.columns), crop[1, 0].text
(('bc', 'xy'), [1, 2], 'x')
```

% example-for: frames/revision

A frame revision belongs to its own source. Comparing a peer's token with
{py:meth}`~libvt.terminal.Terminal.changes_since` requests a full repaint.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"OK")
>>> own = term.frame.revision
>>> peer = Terminal(rows=1, cols=5)
>>> peer.feed(b"OK")
>>> term.changes_since(own).full_repaint, term.changes_since(peer.frame.revision).full_repaint
(False, True)
```

% example-for: frames/row

Read the physical rows around an automatic wrap.
{py:attr}`~libvt.frame.Row.wrapped` distinguishes that boundary from a guest
newline.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=3)
>>> term.feed(b"abcd")
>>> [(row.text, row.wrapped) for row in term.frame]
[('abc', True), ('d', False)]
```

% example-for: frames/rowchanges

Keep a row replica from a saved {py:class}`~libvt.frame.Frame`. Applying a later
update first scrolls the saved rows and appends the new history, then replaces
the indicated viewport rows.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=4)
>>> term.feed(b"AB")
>>> before = term.frame
>>> history, viewport = [], []
>>> before.row_changes_since().apply_rows(history, viewport)
>>> term.feed(b"\r\nCD")
>>> update = term.frame.row_changes_since(before)
>>> update.apply_rows(history, viewport)
>>> update.dirty_rows, [row.text for row in viewport]
((1,), ['AB', 'CD'])
>>> before = term.frame
>>> term.feed(b"\r\nEF")
>>> update = term.frame.row_changes_since(before)
>>> update.scroll_rows, update.dirty_rows, [row.text for row in update.new_history]
(1, (1,), ['AB'])
>>> update.apply_rows(history, viewport)
>>> [row.text for row in history], [row.text for row in viewport]
(['AB'], ['CD', 'EF'])
```

% example-for: frames/run

Render adjacent columns sharing one style as a single run.
{py:attr}`~libvt.frame.Row.runs` separates the bold word from the initial cell.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=3)
>>> term.feed(b"A\x1b[1mBC")
>>> [(run.start, run.stop, run.text, run.style.bold) for run in term.frame[0].runs]
[(0, 1, 'A', False), (1, 3, 'BC', True)]
```

% example-for: frames/shell

Shell integration keeps the last finished command alongside subsequent output.
Read its status through {py:attr}`~libvt.frame.Frame.shell`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=10)
>>> term.feed(b"\x1b]633;E;make\x07\x1b]633;C\x07ok\x1b]633;D;0\x07")
>>> shell = term.frame.shell
>>> shell.current is None, [(cmd.text, cmd.exit_code) for cmd in shell.commands]
(True, [('make', 0)])
```

% example-for: frames/size

Compare a crop's display dimensions with its source viewport using
{py:attr}`~libvt.frame.Region.size`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=3, cols=9)
>>> frame = term.frame
>>> tuple(frame.size), tuple(frame[1:, 3:7].size)
((3, 9), (2, 4))
```

% example-for: frames/span

Map a search match to the exact physical cells to highlight, including both
columns of a wide glyph.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=7)
>>> term.feed_text("A界B")
>>> match, = term.frame.find("界B")
>>> span, = match.spans
>>> span.row, list(range(span.start, span.stop))
(0, [1, 2, 3])
```

% example-for: frames/statusmap

Retrieve a nested task directly or select the most urgent record. A blocked task
takes precedence over its working parent.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"\x1b]7501;state=working:id=ci\x07\x1b]7501;state=blocked:id=ci/auth\x07")
>>> statuses = term.frame.statuses
>>> str(statuses["ci"].value), statuses.most_urgent.id
('working', 'ci/auth')
```

% example-for: frames/compare-frames

Compare two publications against the first frame's revision. Both paints
return the cursor to column zero, so {py:attr}`Changes.spans` isolates the
single changed cell. Apply a delta to a renderer in the
{doc}`redraw recipe </examples/terminal-basics/incremental-deltas>`.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.frame import changes
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"AXC\r")
>>> before = term.frame
>>> term.feed(b"\x1b[2GB\r")
>>> update = changes(before, term.frame, before.revision)
>>> before.text, update.frame.text, update.full_repaint
('AXC', 'ABC', False)
>>> [(span.row, span.start, span.stop) for span in update.spans]
[(0, 1, 2)]
```
