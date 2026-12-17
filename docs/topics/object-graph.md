(topics-architecture)=

# Terminal objects and their owners

Start with {py:class}`~libvt.terminal.Terminal` for recorded bytes or
{py:class}`~libvt.session.Process` for an interactive child. The terminal publishes an
immutable {py:class}`~libvt.frame.Frame`. A process exposes its terminal’s latest
publication. Select any object in the diagrams to open its
Python signature or working companion.

## Five names from a session to a cell

A {py:class}`~libvt.session.Session` owns a terminal. A
{py:class}`~libvt.session.Process` is a session with a child program.
{py:class}`~libvt.aio.AsyncProcess` wraps that process for asyncio.
Both expose the latest frame through `child.frame`. Use the handle's
input methods to send keys and its waits to read the result.

| Object | What you get | How to read it |
| --- | --- | --- |
| {py:class}`~libvt.session.Session` | Input and output in order | {py:func}`~libvt.session.spawn` or the `vt_spawn` fixture |
| {py:class}`~libvt.terminal.Terminal` | A standalone emulator for bytes you provide | `Terminal(rows=2, cols=8)` or `vt_terminal` |
| {py:class}`~libvt.frame.Frame` | An immutable publication | `term.frame` or `child.frame` |
| {py:class}`~libvt.frame.Row` | One physical row | `frame[0]` |
| {py:class}`~libvt.frame.Cell` | A column with text, width, style and a link | `frame[0, 3]` or `row[3]` |

`frame.rows` is a count. `frame.lines` holds the text of the rows.
Slicing a rectangle returns a {py:class}`~libvt.frame.Region`. A region
uses its own coordinates and omits the frame's scrollback.

The *screen* in {py:func}`~libvt.testing.assert_screen` means the
visible rows you want to check. A *snapshot* is the reference saved by
Syrupy. See {doc}`visual-snapshots` to compare a styled frame or a
change between frames.

## From bytes to a cell

{py:meth}`~libvt.terminal.Terminal.feed` updates the emulator.
Read {py:attr}`~libvt.terminal.Terminal.frame` to inspect its latest publication.
With one integer index a frame returns a row. Index that row by display
column to read a cell and its {py:class}`~libvt.style.Style`.

:::{container} vt-object-graph
:name: read-a-frame

- {py:class}`~libvt.terminal.Terminal`
- {py:class}`~libvt.frame.Frame`
- {py:class}`~libvt.frame.Row`
- {py:class}`~libvt.frame.Cell`
:::

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"OK")
>>> row = term.frame[0]
>>> row[1].text
'K'
>>> term.frame
Frame(rows=1, cols=5, cursor=(0, 2), lines={0: 'OK'})
>>> row
Row(cols=5, text='OK')
>>> row[1]
Cell(text='K', written=True)
```

## Keep a row across a repaint

The working viewport stores ordinary columns in fixed-size records. A record
holds a character, width and written-state flags, a row-local style index and a
glyph origin. Hyperlinks and multicodepoint graphemes use side storage.
Publication freezes each changed row. When a row enters history, its column
bytes are compressed if that reduces their size.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed("A界e\u0301".encode())
>>> before = term.frame
>>> term.feed(b"\rZ")
>>> before[0, 0].text, term.frame[0, 0].text
('A', 'Z')
>>> before[0, 1].width, before[0, 2].role, before[0, 3].text == "e\u0301"
(2, 'continuation', True)
```

{py:attr}`~libvt.frame.Frame.history` exposes retained rows. The
{doc}`eviction and resize guide <packed-cells>` reads them after reflow.

## Who owns I/O, parsing and observation?

{py:func}`spawn <libvt.session.spawn>` opens a {py:class}`~libvt.session.Process`,
which owns a private {py:class}`~libvt.terminal.Terminal` behind
{py:attr}`~libvt.session.Session.frame`. Keeping the mutable emulator private
preserves a single writer so transport reads, ordered recording, and replies do
not race outside the session lock.

* {py:class}`~libvt.session.Process` and {py:class}`~libvt.aio.AsyncProcess`
  expose {py:attr}`~libvt.frame.FrameSource.frame` (`child.frame[row, col]`)
  directly without exposing a public `.terminal` attribute.
* {py:func}`aio.open_pty <libvt.aio.open_pty>` returns a
  {py:class}`~libvt.aio.PtySession`, whose
  {py:attr}`~libvt.aio.PtySession.terminal` property exposes a narrow
  {py:class}`~libvt.frame.FrameSource` view ({py:class}`~libvt.aio.PtyTerminal`)
  for `working_frame()` and `drain_events()`; `session.frame` and
  `session.terminal.frame` read the same latest publication.
* Standalone {py:class}`~libvt.terminal.Terminal` leaves ownership with the
  caller, which feeds bytes and collects replies with
  {py:meth}`~libvt.terminal.Terminal.take_replies`.

| Access path | Published frame | Emulator owner |
| --- | --- | --- |
| `Terminal(rows, cols)` | `term.frame[0, 0]` | Caller feeds bytes |
| `spawn(...)` -> `Process` | `child.frame[0, 0]` | `Session` lock (private `_term`) |
| `aio.spawn(...)` -> `AsyncProcess` | `child.frame[0, 0]` | Wrapped `Process` lock |
| `aio.open_pty(...)` -> `PtySession` | `session.frame[0, 0]` (`session.terminal` read view) | Owned `Process` lock |

:::{container} vt-object-graph
:name: runtime-owners

- {py:class}`~libvt.aio.AsyncProcess`
- {py:class}`~libvt.session.Process`
- {py:class}`~libvt.terminal.Terminal`
- {py:class}`~libvt.parser.Parser`
- {py:class}`~libvt.frame.Frame`
- {py:class}`~libvt.observation.Observer`
- {py:class}`~libvt.observation.View`
:::

During a synchronized repaint {py:meth}`~libvt.terminal.Terminal.working_frame`
can read the incomplete paint. Publication queues a complete frame for a
registered {py:meth}`~libvt.terminal.Terminal.observe` reader. A bounded reader
that loses continuity raises {py:exc}`~libvt.errors.ObservationGap`.
{py:meth}`~libvt.terminal.Terminal.open_view` keeps a separate scroll position.
The {doc}`transient repaint example <session-waits>` catches a frame that the
next repaint replaces.

## What belongs in each layer?

:::{container} vt-object-graph
:name: integration-layers

- {doc}`Tk window <companion-gui>`
- {py:class}`~libvt.frame.Frame`
- {doc}`Pane host <companion-mux>`
- {py:class}`~libvt.session.Process`
- {doc}`C scanner <companion-scanner>`
- {py:class}`~libvt.parser.Parser`
:::

* The {doc}`Tk window <companion-gui>` paints cells from a frame and sends
  measured geometry to {py:meth}`~libvt.session.Process.resize`.
* The {doc}`two-pane host <companion-mux>` keeps a process per pane, sends
  input to the selected child, and paints frames through
  {class}`~libvt.surface.Surface` ({meth}`~libvt.surface.Surface.blit`) and
  {func}`~libvt.surface.diff_vt`.
* The bundled C11 engine (`libvt._vtengine`) accelerates byte ingestion with
  pure-Python fallback, while the {doc}`companion scanner <companion-scanner>`
  shows how {py:func}`~libvt.contrib.accelerator.select` overrides printable-run
  scanning on one parser. Python still owns control handbacks and public
  frame state.
* {py:mod}`libvt.contrib.pytest` supplies isolated test owners.
  {py:mod}`libvt.contrib.syrupy` stores their frames in Amber. See the
  {doc}`optional integrations guide <integrations>` for installation and plugin loading.
