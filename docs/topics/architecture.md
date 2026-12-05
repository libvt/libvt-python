(topics-architecture)=

# Architecture & Grid Storage

{class}`~libvt.parser.Parser` ({mod}`libvt.parser`) recognizes text and control
sequences. {class}`~libvt.screen.Screen` ({mod}`libvt.screen`) stores cells,
cursor position, and scrollback, with read-only cell, row, and region views in
{mod}`libvt.views`. {mod}`libvt.snapshot` provides immutable
{class}`~libvt.snapshot.Snapshot` frames and incremental deltas
({class}`~libvt.snapshot.SyncToken` and {class}`~libvt.snapshot.ScreenDelta`).
{class}`~libvt.format.Formatter` ({mod}`libvt.format`) exports plain text, VT,
and HTML. {mod}`libvt.recorder` defines
{class}`~libvt.recorder.TerminalRecorder` and
{class}`~libvt.recorder.FlightRecorder`. {class}`~libvt.terminal.Terminal`
({mod}`libvt.terminal`) applies sequences across primary and alternate screens,
encodes input via {mod}`libvt.input`, and prepares replies and events. The
adapters in {mod}`libvt.aio` connect `Terminal` to `asyncio` streams and POSIX
child processes, and peer integrations live under {mod}`libvt.contrib`.

{meth}`Terminal.feed() <libvt.terminal.Terminal.feed>` processes supplied
bytes. The caller provides incoming data, retrieves queued replies with
{meth}`~libvt.terminal.Terminal.drain_replies`, and decides when to read or
write the transport (a sans-I/O boundary).

Top-level {doc}`../api/libvt` resolves root exports lazily through
[PEP 562](https://peps.python.org/pep-0562/) (`__getattr__`). Running
`import libvt` loads only package metadata (`__version__`) and leaves
emulation, screen, view, snapshot, formatting, recorder, input, and Unicode
table modules unloaded. First access to a root export loads and caches its
owning submodule. Reading `libvt.Terminal`,
{func}`libvt.render <libvt.terminal.render>`, or
{func}`libvt.strip <libvt.terminal.strip>` loads `libvt.terminal` and the
emulation engine. Reading `libvt.Snapshot` or `libvt.Screen` loads Unicode
tables (`libvt._ucd`), grid storage, views, snapshots, and formatting without
loading `libvt.terminal` or `libvt.parser`. `libvt.Snapshot` leaves
`libvt.screen` and `libvt.input` unloaded, while `libvt.Screen` loads both.
See {doc}`../project/public-api` for the root export list.

Importing {mod}`libvt.pytest_plugin` or loading the `pytest11` entry points
leaves the terminal engine, Unicode tables, {mod}`libvt.testing`, `syrupy`,
and transport modules unloaded. Each fixture imports its modules inside the
fixture body when a test requests it. Import `libvt.aio`, `libvt.testing`,
and peer integrations under `libvt.contrib` separately when needed. Importing
`libvt.aio` loads `asyncio` and `libvt.terminal`, while POSIX `pty` and
`termios` load inside {func}`~libvt.aio.open_pty`. Under `libvt.contrib`,
{mod}`libvt.contrib.tmux` resolves its re-exports lazily,
{mod}`libvt.contrib.syrupy` defers importing `syrupy` and `libvt.testing`, and
{mod}`libvt.contrib.subprocess` loads platform-specific PTY or ConPTY backends
only when a terminal process is opened.

## Configuration

{class}`~libvt.config.Profile` selects terminal behavior and reported
capabilities. {class}`~libvt.config.Policy` controls which operations are
allowed. {class}`~libvt.config.Limits` sets bounds on buffers and other stored
data:

```python
>>> import libvt
>>> from libvt.contrib.tmux.profile import TMUX_PROFILE
>>> term = libvt.Terminal(
...     rows=3,
...     cols=5,
...     profile=TMUX_PROFILE,
...     policy=libvt.Policy(strict=False),
...     limits=libvt.Limits(max_osc_bytes=8192),
... )
>>> term.feed(b"12345\x1b[1DX")
>>> term[0].text
'1234X'
```

## Viewport and scrollback storage

Active viewport rows store a single uniform 64-bit attribute word while a line
contains plain default-styled text, allocating a per-column `array('Q')`
attribute array only when styled or wide cells are written. Lines scrolled off
the top of the primary screen freeze into immutable run-length-encoded rows on
{attr}`~libvt.terminal.Terminal.history`, and resizing the primary screen
reflows soft-wrapped lines across history and the viewport:

```python
>>> term = libvt.Terminal(rows=2, cols=12, scrollback=10)
>>> term.feed(b"\x1b[32mline-0\x1b[0m\r\nline-1\r\nline-2")
>>> [r.text for r in term.history]
['line-0']
>>> term.history[0].runs[0].style.fg
<AnsiColor.GREEN: 2>
```

## Unicode 17 width and grapheme clustering

`libvt` bundles two-stage lookup tables generated from Unicode 17.0.0 data
(`EastAsianWidth`, UAX #29 `GraphemeBreakProperty`, `emoji-data`, and
`DerivedCoreProperties` `InCB`) to compute cell column widths, and enabling DEC
mode `?2027` ({attr}`~libvt.modes.Mode.GRAPHEME_CLUSTERING`) groups ZWJ emoji,
Regional Indicator flag pairs, Indic conjuncts, and `VS15` / `VS16` variation
sequences into display cells:

```python
>>> term = libvt.Terminal(rows=2, cols=10)
>>> term.feed(b"\x1b[?2027h")
>>> term.feed_str("🧑\u200d🌾ok")
>>> term[0, 0].width, term.cursor.col
(2, 4)
```

For design rationale and memory measurements, see {doc}`../project/adr/index`.
