(quickstart)=

# Quickstart

## Requirements

- Python >= 3.12 (CPython and PyPy)
- No runtime dependencies

## Installation

```console
$ uv add "libvt>=0.0.1a6,<0.1"
```

```console
$ pip install "libvt>=0.0.1a6,<0.1"
```

Optional extras install the `pytest` fixture plugin (`libvt[pytest]`) or the
`syrupy` `.ambr` adapter (`libvt[syrupy]`):

```console
$ uv add --dev "libvt[pytest]>=0.0.1a6,<0.1"
```

```console
$ uv add --dev "libvt[syrupy]>=0.0.1a6,<0.1"
```

`libvt` is in pre-alpha (`0.0.1a6`); pin `libvt>=0.0.1a6,<0.1` while the
package is pre-1.0.

## Reading screen state

{class}`libvt.Terminal <libvt.terminal.Terminal>` uses keyword-only
`(rows, cols)` dimensions and zero-based `(row, col)` indexing across cells,
rows, and 2D slices. Each call to
{meth}`~libvt.terminal.Terminal.feed` updates the screen and buffers any
terminal query replies for
{meth}`~libvt.terminal.Terminal.drain_replies`:

```python
>>> import libvt
>>> term = libvt.Terminal(rows=4, cols=20)
>>> term.feed(b"\x1b(0lqqqk\x1b(B\r\n\x1b[4:3;38:2::40:180:160mwave\x1b[0m\x1b[6n")
>>> term.lines[:2]
('┌───┐', 'wave')
>>> term[1, 0].style.underline
<UnderlineStyle.CURLY: 3>
>>> term.drain_replies()
b'\x1b[2;5R'
```

## Immutable snapshots and scrollback viewports

{meth}`term.snapshot() <libvt.terminal.Terminal.snapshot>` captures an immutable
{class}`~libvt.snapshot.Snapshot` of the current screen and scrollback, while
{attr}`term.committed <libvt.terminal.Terminal.committed>` holds the last
completed frame while DEC mode `?2026` synchronized output is active.
{meth}`Snapshot.viewport <libvt.snapshot.Snapshot.viewport>` pages backward into
scrollback without mutating the terminal, and
{attr}`~libvt.snapshot.Snapshot.display_lines` pads rows to full column width:

```python
>>> import libvt
>>> term = libvt.Terminal(rows=2, cols=10)
>>> term.feed(b"line 1\r\nline 2\r\nline 3")
>>> snap = term.committed
>>> snap.lines
('line 2', 'line 3')
>>> snap.viewport(offset=1).display_lines
('line 1    ', 'line 2    ')
```

## Rendering, stripping, and explaining

{func}`libvt.render <libvt.terminal.render>` returns screen text after
processing terminal output. {func}`libvt.strip <libvt.terminal.strip>` removes
control sequences without applying cursor movements.
{func}`libvt.codec.explain` identifies the sequences in a byte stream:

```python
>>> import libvt
>>> from libvt.codec import explain
>>> libvt.render(b"\x1b[32mok\x1b[0m\r\nnext", rows=3, cols=10)
'ok\nnext'
>>> libvt.strip(b"\x1b[1mbold\x1b[0m plain")
'bold plain'
>>> [s.mnemonic for s in explain(b"\x1b[1;31mhi\x1b[0m")]
['SGR', 'TEXT', 'SGR']
```

## Encoding input

{meth}`libvt.Terminal.encode <libvt.terminal.Terminal.encode>` encodes keyboard,
mouse, focus, and paste events ({class}`libvt.input.KeyEvent`,
{class}`libvt.input.MouseEvent`, {class}`libvt.input.FocusEvent`, and
{class}`libvt.input.PasteEvent`) according to active terminal modes (see
{doc}`topics/protocols-and-input` for paste validation options):

```python
>>> import libvt
>>> from libvt.input import KeyEvent, PasteEvent
>>> term = libvt.Terminal(rows=4, cols=20)
>>> term.feed(b"\x1b[>1u\x1b[?2004h")
>>> term.encode(KeyEvent.parse("ctrl+k"))
b'\x1b[107;5u'
>>> term.encode(PasteEvent("line 1\nline 2"))
b'\x1b[200~line 1\nline 2\x1b[201~'
```

## Testing utilities (`libvt.testing`)

Core {mod}`libvt.testing` requires neither `pytest` nor `syrupy`.
{func}`libvt.testing.assert_screen` compares visible text and optional cursor
coordinates; {func}`libvt.testing.assert_screen_box` checks column-aligned
`┌──┐` frames and trailing `W` soft-wrap markers:

```python
>>> import libvt
>>> from libvt.testing import assert_screen, assert_screen_box
>>> term = libvt.Terminal(rows=2, cols=8)
>>> term.feed("日本!\r\nok".encode())
>>> assert_screen(term, "日本!\nok", cursor=(1, 2))
>>> assert_screen_box(
...     term,
...     """
...     ┌────────┐
...     │日本!   │
...     │ok      │
...     └────────┘
...     """,
...     cursor=(1, 2),
... )
```

For multi-row TUIs, `SGR` color palettes, hyperlinks, or `tmux` captures,
{func}`~libvt.testing.vt_screen` and
{func}`~libvt.testing.serialize_vt_snapshot` emit escape-free boxes with
run-length `styles:` spans and per-row regex scrubbing:

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = libvt.Terminal(rows=2, cols=18)
>>> term.feed(b"\x1b[1;36mAPI\x1b[0m  pid=49102\r\nstatus: ready")
>>> print(serialize_vt_snapshot(vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")])))
size=18x2 cursor=(1,13,vis=True) alt=False modes=[]
┌──────────────────┐
│API  pid=<PID>    │
│status: ready     │
└──────────────────┘
styles:
  r0[0..3]: bold fg=cyan
```

## Pytest plugin (`libvt[pytest]`)

{mod}`libvt.pytest_plugin` registers {fixture}`vt_terminal` (pre-wired to a
4 KiB {class}`~libvt.recorder.FlightRecorder`), {fixture}`vt_factory`,
{fixture}`vt_recorder`, {fixture}`vt_parser`, and POSIX {fixture}`vt_pty`:

```python
>>> from libvt.pytest_plugin import TerminalFactory
>>> from libvt.testing import assert_screen
>>> def test_prompt(vt_factory: TerminalFactory) -> None:
...     term = vt_factory(rows=1, cols=10)
...     term.feed(b"ready> ")
...     assert_screen(term, "ready> ", cursor=(0, 7))
>>> test_prompt(vt_factory)  # doctest: +HIDE
```

## Golden `.ambr` adapter (`libvt[syrupy]`)

When [syrupy](https://syrupy-project.github.io/syrupy/) is installed
(`libvt[syrupy]`), {mod}`libvt.contrib.syrupy` provides
{class}`~libvt.contrib.syrupy.VtSnapshotExtension` and conditionally registers
{fixture}`vt_snapshot` whenever `syrupy` is active:

```python
>>> import libvt
>>> from libvt.testing import vt_screen
>>> def test_api_status(vt_snapshot):
...     term = libvt.Terminal(rows=2, cols=18)
...     term.feed(b"\x1b[1;36mAPI\x1b[0m  pid=49102\r\nstatus: ready")
...     assert vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")]) == vt_snapshot
>>> class _CheckQuickstartAmbr:  # doctest: +HIDE
...     def __eq__(self, other: object) -> bool:  # doctest: +HIDE
...         return "│API  pid=<PID>    │" in vt_snapshot.extension.serialize(other)  # doctest: +HIDE
>>> test_api_status(_CheckQuickstartAmbr())  # doctest: +HIDE
```

For region slicing, step-to-step TUI deltas (`diff=`), failure diff formatting,
and shared `conftest.py` scrubbers, see {doc}`topics/snapshots` and
{doc}`topics/testing`.
