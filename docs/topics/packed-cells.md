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

## Use the native engine

Precompiled platform wheels bundle the native engine (`libvt._vtengine`) directly
under `libvt` for CPython on supported architectures, while unsupported platforms
and PyPy receive the pure-Python `py3-none-any` wheel with no runtime dependencies.

```console
$ pip install libvt
```

To build a bundled native wheel from a checkout, ensure a C11 compiler (`gcc` on
Linux, `clang` on macOS/Windows) and CPython headers are available, then run
`LIBVT_BUILD_NATIVE=1 uv build --wheel` (set `CC=clang` to select Clang on
Linux). For editable checkout testing, `./native/libvt-native` can also be
installed via `uv sync --frozen && uv pip install --no-deps --reinstall ./native/libvt-native`.

On a regular CPython build, emulation holds the GIL. A free-threaded build
serializes calls to each engine separately. Readers can retain a published
frame while the writer processes another read.

The first {py:class}`~libvt.terminal.Terminal` you construct loads the engine,
and every terminal it can serve then uses it. Importing {py:mod}`libvt` loads
nothing. The engine is used only when the package imports, its ABI matches, the
CPU is supported and a known-answer self-test passes. Otherwise the terminal
stays on pure Python, with no message. PyPy always stays on pure Python. A
terminal with a recorder, an event handler, strict protocol diagnostics or
limits wider than the engine's integers runs in Python. So do subclasses of
`Terminal`.

`LIBVT_IMPLEMENTATION` is read once, at that first construction:

- `auto` (the default) uses the engine when it is available.
- `python` never loads it.
- `native` raises {py:exc}`RuntimeError` at the first construction when the
  engine cannot be used, for example in a test run that must not fall back. A
  single ineligible terminal still runs pure.

Any other value raises {py:exc}`ValueError`.
{py:func}`~libvt.contrib.accelerator.status` reports the choice and its reason,
and {py:func}`~libvt.contrib.accelerator.counters` reports the engine's calls,
bytes applied and handed back, and attaches. Neither loads the engine.
{py:func}`~libvt.contrib.accelerator.select` still overrides the choice for one
terminal, and `select(term, None)` keeps that terminal on pure Python.

The engine hands a sequence it does not own back at its exact byte. Python
parses that sequence, and the engine takes the read up again where Python
stopped, so the rest of the read is still applied natively. A read that starts
with such a sequence, such as `ESC [ ? 1049 h`, joins the engine once Python has
handled it. Python's changes earlier in the read stay unpublished until the read
ends: the engine compares with the frame published before the read, so a read
publishes exactly as the pure path does. After a hand-back the engine is
re-entered only when at least 64 bytes for each row of the terminal remain,
because an attach and an adoption copy every row. `ESC 7`, `ESC 8`, `CSI s` and
`CSI u` run in the engine.

A wide glyph in the last cell of the last row, when a scroll region leaves that
row outside it, also goes to Python, which repairs the row. The re-entry rule is
the same: the engine takes the rest of the read up again only when at least 64
bytes for each row remain after the glyph, that is 384 bytes at 6 rows, 768 at
12 and 1,536 at 24. Fewer bytes stay in Python to the end of the read. Frames
and checkpoints do not change, only the time: a program that draws such a glyph
on a status line under a scroll region has Python parse up to that many bytes of
each read that does.

Native memory has two costs that a frame's byte count does not show. A frame you
hold keeps the style table of the generation it was published in: the table
starts small, and a stream that uses many distinct styles grows it to about 8 MB
before the engine starts a new one, so a held frame from each generation can pin
that much. An `Observer` budget counts rows and cells, not that table. Release
frames you no longer need, or keep `Limits` small when a stream uses RGB colour
heavily.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.contrib import accelerator
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"hello")
>>> accelerator.status().requested in ("auto", "python", "native")
True
>>> accelerator.select(term, None)
>>> term.feed(b" world")
>>> term.frame.lines
('hello wo', 'rld')
```

### How read size changes the engine's share

The engine applies a read up to the first sequence it does not own. Python
finishes the read from there, and the engine takes it up again only at a point
where at least 64 bytes for each row of the terminal remain and what follows is
something the engine owns. A read that ends before the next unowned sequence
loses nothing after it, so the same bytes in smaller reads leave less to Python.
The frame, history, cursor, replies and checkpoint are the same for every split;
only the share, and with it the speed, moves.

The contract suite replays 60 streams, 40,065 bytes in all, under seven splits
and records the share of bytes the engine applied. On CPython 3.15 on aarch64:

| Split of every stream | Share applied by the engine |
| --- | --- |
| one read | 56.1% |
| 1 byte per read | 90.0% |
| 2 bytes per read | 89.4% |
| 7 bytes per read | 87.9% |
| 64 bytes per read | 79.5% |
| 4,096 bytes per read | 65.9% |
| seeded random sizes | 62.2% |

One stream moves far more than the total. An 11 KB stream that scatters line
edits, reverse index and the alternate screen through coloured text is 0.3%
native as one read and 96% native as one-byte reads. A recorded case that opens
with the alternate screen and a held update goes from 8% to 83%, and a stream
that switches character sets from 28% to 71%. A stream that opens with insert
mode stays in Python under every split.

This dependence is accepted for now. The engine's table of handled sequences and
its re-entry rule are speed work that comes after the features, so the suite
does not fail on a low share. It fails on a different record, and on a native
run that applies no byte of a stream that begins with ordinary text or a colour
change.

Print the shares on your machine with:

```console
$ just engine-share
```

Run the whole public suite under `python`, `auto` and `native`, and list every
test that skipped because no engine is installed, with:

```console
$ just test-implementations
```
