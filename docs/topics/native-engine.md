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
handles `ESC [ ? 1049 h`, for example, and repairs a wide glyph in the last
cell when the scroll region excludes the bottom row. The engine handles
`ESC 7`, `ESC 8`, `CSI s` and `CSI u` itself.

Once the parser finishes a sequence in Python, the engine can take over
again. Both paths publish the same frames, including synchronized updates
that finish partway through a read.

Each transfer copies the viewport. After Python finishes a handed-back
sequence, the engine retries only when at least 64 bytes per row remain in
the read. On a 24-row terminal that means 1,536 bytes. Between hand-backs,
re-entry requires strictly more than that threshold. If the engine soon
hands back another control, Python looks ahead by at most that many bytes
for repeats.

For example, Python can handle a series of insert-line commands in one
pass, even when the number of lines changes. The engine can still handle
a block of text between edits, or an erase or repeat command that updates
many cells. The parser processes every byte.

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

Read size affects how often the engine can resume. A lower native share
can still mean a faster redraw if it saves repeated copies of the viewport.
Time your own calls to {py:meth}`~libvt.terminal.Terminal.feed` and check
the transfer count with {py:func}`~libvt.contrib.accelerator.counters`.

The contract suite compares frames, replies and checkpoints for each
split across Python and native runs. The table shows the share of bytes
the engine applied on CPython 3.15.2 on Linux aarch64. Each split covers
67 streams, 40,315 bytes in all.

| Split of every stream | Share applied by the engine |
| --- | --- |
| one read | 51.9% |
| 1 byte per read | 88.5% |
| 2 bytes per read | 85.7% |
| 7 bytes per read | 82.6% |
| 64 bytes per read | 51.8% |
| 4,096 bytes per read | 60.2% |
| seeded random sizes | 53.0% |

Print the shares on your machine with:

```console
$ just engine-share
```

Run the whole public suite under `python`, `auto` and `native`, and list every
test that skipped because no engine is installed, with:

```console
$ just test-implementations
```
