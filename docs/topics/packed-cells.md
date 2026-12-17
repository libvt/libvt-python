# Retain a frame across eviction and resize

Keep the {py:attr}`~libvt.terminal.Terminal.frame` you intend to assert.
Here the first cell contains a linked, bold glyph spanning two columns.
{py:meth}`~libvt.terminal.Terminal.resize` reflows the current display. The
earlier {py:class}`~libvt.frame.Frame` still supplies its original cells, style
and hyperlink.

```{doctest}
>>> from libvt import Config, Terminal
>>> term = Terminal(rows=2, cols=6, config=Config(scrollback=1))
>>> term.feed_text("\x1b]8;;https://example.org/help\x1b\\\x1b[1;32m界!\x1b[m\x1b]8;;\x1b\\")
>>> saved = term.frame
>>> term.feed(b"\r\none\r\ntwo\r\nthree\r\nfour")
>>> [row.text for row in term.frame.history], term.frame.evicted_total
(['two'], 2)
>>> term.resize(rows=2, cols=4)
>>> term.frame.lines, tuple(term.frame.size)
(('e', 'four'), (2, 4))
>>> saved.lines, tuple(saved.size)
(('界!', ''), (2, 6))
>>> cell = saved[0, 0]
>>> cell.width, saved[0, 1].role, cell.style.bold, cell.hyperlink.uri
(2, 'continuation', True, 'https://example.org/help')
```

The working viewport stores ordinary columns in packed bytes and keeps linked
cells and extended graphemes alongside them. When a frame is published, a
changed row freezes and untouched rows can be shared with the previous frame.
Archived rows compress their packed columns. Reading
{py:attr}`~libvt.frame.Row.cells` materializes the public tuple on demand.

For a scrolled view of the current archive, use
{py:meth}`~libvt.terminal.Terminal.open_view`. The
{doc}`coordinate example <coordinates>` locates a retained row by its absolute
address.

## Narrow-column resize and wide glyphs

An interactive program can paint a status line and move its cursor back to the top.
When a narrow primary screen wraps that output, earlier rows can move into
{py:attr}`~libvt.frame.Frame.history`. A saved {py:class}`~libvt.frame.Frame`
keeps its original dimensions and cells.

```{doctest}
>>> from libvt import Config, Terminal
>>> term = Terminal(rows=3, cols=6, config=Config(scrollback=24))
>>> term.feed(b"alpha\r\nbeta\r\nEND\x1b[H")
>>> before = term.frame
>>> term.resize(rows=3, cols=1)
>>> narrow = term.frame
>>> "".join(row.text for row in (*narrow.history, *narrow.grid))
'alphabetaEND'
>>> before.lines
('alpha', 'beta', 'END')
```

A wide glyph occupies a blank column while the primary viewport is one column
wide. Widening restores the glyph and its continuation if the line is still
retained and the blank has not been overwritten.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=2)
>>> term.feed_text("界")
>>> term.resize(rows=2, cols=1, reflow=True)
>>> term.frame[0, 0].text
' '
>>> term.resize(rows=2, cols=2, reflow=True)
>>> term.frame[0, 0].text, term.frame[0, 1].role
('界', 'continuation')
```

## Read a published value

A default terminal and its frames have the same types with either
implementation. A copy, a pickle round trip and `dataclasses.replace(frame)`
preserve frame equality and hashing. Replacing a frame reads every field,
including the rows. Keep the published frame itself when you only need to read
it again.

```{doctest}
>>> import copy, pickle
>>> from libvt import Terminal
>>> from libvt.frame import Frame, Row
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"hello\r\nworld")
>>> frame = term.frame
>>> type(term) is Terminal and type(frame) is Frame
True
>>> isinstance(frame.grid[0], Row) and type(frame.grid) is tuple
True
>>> pickle.loads(pickle.dumps(frame)) == frame == copy.deepcopy(frame)
True
```

Use `isinstance(row, Row)` for rows. A published row can be a packed
subclass that builds {py:class}`~libvt.frame.Cell` objects as you read them.
A row you construct with `Row(cells)` keeps the supplied tuple.

{py:meth}`~libvt.frame.Region.find`, {py:meth}`~libvt.frame.Region.find_cells`
and string waits search the stored text.
They map matching graphemes to display columns without constructing a cell
for each column. When the engine reads runs or searches a row with a
multi-character grapheme or hyperlink, it can still build the cells that
carry those values.

## Native acceleration

See {doc}`native-engine` for bundled platform wheel coverage,
`LIBVT_IMPLEMENTATION`, hand-back rules, style-table memory costs, and
per-read native engine share benchmarks.
