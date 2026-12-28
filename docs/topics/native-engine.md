(topics-native-engine)=

# Native engine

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
stays on pure Python, with no message. PyPy always stays on pure Python.

The {fixture}`vt_terminal` fixture can use the engine while its
{py:class}`~libvt.recorder.FlightRecorder` keeps the last 4 KiB of input.
Passing `--vt-replay-dir` attaches a {doc}`replay journal <failure-replay>`
and switches the fixture to Python.

Custom recorders, replay journals, event handlers, strict protocol diagnostics
and limits wider than the engine's integers require Python. So do subclasses
of `Terminal`.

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

A second thread can call `select(term, None)` while a read is in progress.
The switch waits until the engine finishes its part of the read or hands
the remaining bytes to Python. The writer may still be processing those
bytes when the switch returns. If the wait times out, the call raises
{py:exc}`RuntimeError` and the terminal keeps its previous selection.

Publishing a synchronized update partway through a read keeps the engine
busy until it finishes or hands back the remaining bytes. With older
standalone engines, Python handles the synchronized update boundaries.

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

## How read size changes the engine's share

The engine applies a read up to the first sequence it does not own. Python
finishes the read from there, and the engine takes it up again only at a point
where at least 64 bytes for each row of the terminal remain and what follows is
something the engine owns. A read that ends before the next unowned sequence
loses nothing after it, so the same bytes in smaller reads leave less to Python.
The frame, history, cursor, replies and checkpoint are the same for every split;
only the share, and with it the speed, moves.

The contract suite replays 67 streams, 40,315 bytes in all, under seven splits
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
