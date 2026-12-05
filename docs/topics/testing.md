(topics-testing)=

# Testing Terminal Programs

`libvt`'s testing stack builds on top of {class}`~libvt.terminal.Terminal` and
immutable {doc}`snapshots` ({class}`~libvt.snapshot.Snapshot` /
{attr}`~libvt.terminal.Terminal.committed`), organized into three independent
systems so test suites only install what they use:

1. {mod}`libvt.testing` ships in core `libvt` with zero third-party
   dependencies (`unittest`, plain `assert`, `inline-snapshot`,
   `pytest-regressions`, or custom golden files).
2. {mod}`libvt.pytest_plugin` (`libvt[pytest]`) provides import-light `vt_*`
   fixtures (`vt_terminal`, `vt_factory`, `vt_recorder`, `vt_parser`, `vt_pty`)
   with no snapshot-tool coupling.
3. {mod}`libvt.contrib.syrupy` (`libvt[syrupy]`) adapts {mod}`libvt.testing`
   into {class}`~libvt.contrib.syrupy.VtSnapshotExtension` for
   [syrupy](https://syrupy-project.github.io/syrupy/) and registers
   {fixture}`vt_snapshot` only when `syrupy` is active.

---

## Testing utilities (`libvt.testing`)

Core {mod}`libvt.testing` requires neither `pytest` nor `syrupy`.

### Inline assertions and `FlightRecorder` diagnostics

When expected text fits in a few lines, check screens inline with
{func}`~libvt.testing.assert_screen` or
{func}`~libvt.testing.assert_screen_box`. Given a `Terminal`, both helpers and
{func}`~libvt.testing.format_screen_box` read the live working buffer via
{meth}`~libvt.terminal.Terminal.snapshot`; pass `term.committed` to check the
last committed frame. Attaching a {class}`~libvt.recorder.FlightRecorder`
appends a disassembled trace of recent VT sequences to
{exc}`~libvt.exc.ScreenAssertionError` when a `Terminal` assertion fails:

```python
>>> from libvt.exc import ScreenAssertionError
>>> from libvt.terminal import FlightRecorder, Terminal
>>> from libvt.testing import assert_screen_box
>>> rec = FlightRecorder()
>>> term = Terminal(rows=2, cols=10, recorder=rec)
>>> term.feed(b"\x1b[1;31mERR\x1b[0m: disk\r\nretry?")
>>> assert_screen_box(
...     term,
...     """
...     ┌──────────┐
...     │ERR: disk │
...     │retry?    │
...     └──────────┘
...     """,
...     cursor=(1, 6),
... )
>>> try:
...     assert_screen_box(term, "┌──────────┐\n│OK        │\n│retry?    │\n└──────────┘")
... except ScreenAssertionError as err:
...     "Flight Recorder:" in str(err)
True
```

### Boxed VT + `SGR` serialization

Raw ANSI strings inside golden files are hard to review and break character
diff highlighters when `ESC` bytes split across color spans.
{func}`~libvt.testing.serialize_vt_snapshot` serializes terminals, snapshots,
{class}`~libvt.screen.Screen` grids, {meth}`~libvt.screen.Screen.region`
slices, {class}`~libvt.contrib.tmux.capture.TmuxCaptureResult` bundles, and
duck-typed pane objects into these plain-text sections:

1. A canonical metadata header (`size`, `cursor`, `alt`, non-default `modes`).
2. A column-exact Unicode `┌──┐` viewport box read from
   {attr}`~libvt.terminal.Terminal.committed`.
3. Optional run-length `styles:` spans recording `SGR` attributes, 16/256/RGB colors,
   underline colors, and `OSC 8` hyperlinks.
4. An optional `columns:` footer for rows whose cell boundaries cannot be
   recovered from the text and box width alone.

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot
>>> term = libvt.Terminal(rows=2, cols=20)
>>> term.feed(
...     b"\x1b]8;;https://example.com\x07\x1b[4;34mdocs\x1b[0m\x1b]8;;\x07  "
...     b"\x1b[38;2;255;140;0mWARN\x1b[0m"
... )
>>> print(serialize_vt_snapshot(term))
size=20x2 cursor=(0,10,vis=True) alt=False modes=[]
┌────────────────────┐
│docs  WARN          │
│                    │
└────────────────────┘
styles:
  r0[0..4]: underline fg=blue link=https://example.com
  r0[6..10]: fg=#ff8c00
```

(testing-working-and-committed-frames)=

### Working and committed frames

During a synchronized redraw (`CSI ? 2026 h` … `CSI ? 2026 l`), the working
buffer changes immediately while `term.committed` holds the previous frame (see
{ref}`topics-sync-and-asyncio`). Passing a `Terminal` directly reads different
capture points across the two helper families:

| Helper | Default frame for `Terminal` | Same frame across both |
| --- | --- | --- |
| `assert_screen`, `assert_screen_box`, `format_screen_box` | Live working buffer (`term.snapshot()`) | Pass `term.committed` for the committed frame |
| {func}`~libvt.testing.vt_screen`, `serialize_vt_snapshot` | Last committed frame (`term.committed`) | Pass `term.snapshot()` for the working frame |

Between `CSI ? 2026 h` and `CSI ? 2026 l`, `assert_screen(term, "NEW")` checks
the in-flight update while `serialize_vt_snapshot(term)` still emits `"OLD"`.
Pass `term.committed` or `term.snapshot()` explicitly when both calls must
inspect the same frame:

```python
>>> from libvt import Terminal
>>> from libvt.testing import assert_screen, serialize_vt_snapshot
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"OLD\x1b[?2026h\rNEW")
>>> assert_screen(term, "NEW")
>>> assert_screen(term.committed, "OLD")
>>> "OLD" in serialize_vt_snapshot(term)
True
>>> "NEW" in serialize_vt_snapshot(term.snapshot())
True
>>> term.feed(b"\x1b[?2026l")
>>> "NEW" in serialize_vt_snapshot(term)
True
```

### Assert a palette change

A boxed golden records the cell's color token, such as `fg=red`. To test
a theme change, read the cell and its palette from the same committed
{class}`~libvt.snapshot.Snapshot`. {meth}`~libvt.style.Appearance.resolve_rgb`
returns the color that the palette assigns to that token.

```python
>>> from libvt import Snapshot, Terminal
>>> from libvt.testing import serialize_vt_snapshot
>>> def foreground(frame: Snapshot) -> tuple[int, int, int]:
...     return frame.appearance.resolve_rgb(
...         frame[0, 0].style.fg, default_rgb=frame.appearance.fg_rgb
...     )
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"\x1b[31mBOARD")
>>> original = term.committed
>>> term.feed(b"\x1b]4;1;#16b3cd\x07")
>>> themed = term.committed
>>> serialize_vt_snapshot(themed) == serialize_vt_snapshot(original)
True
>>> foreground(original), foreground(themed)
((205, 0, 0), (22, 179, 205))
>>> term.feed(b"\x1b]104;1\x07")
>>> foreground(term.committed) == foreground(original)
True
```

For a default-color change, assert `frame.appearance.fg_rgb` or
`frame.appearance.bg_rgb` directly.

### Scrubbing dynamic values

{func}`~libvt.testing.vt_screen` applies each pattern to one visible row at
a time. The box keeps the viewport size, row order, and soft-wrap markers from
the frame. A replacement can shift later columns in its row, including the
cursor. The serializer clips text at the right edge.

To keep a divider at a fixed column, match the whole field, including its
padding, and supply a replacement of the same display width.

```python
>>> from libvt import Terminal
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = Terminal(rows=2, cols=16)
>>> term.feed_str("\x1b[?1049h┌──────────────┐\r\n│ pid=9      OK│")
>>> view = vt_screen(term, scrubbers=[(r"pid=\d+ +", "pid=<PID>  ")])
>>> print(serialize_vt_snapshot(view))
size=16x2 cursor=(1,15,vis=True) alt=True modes=[]
┌────────────────┐
│┌──────────────┐│
││ pid=<PID>  OK││
└────────────────┘
```

Pass the source frame with `region=` to measure replacement glyphs with its
profile and grapheme mode. A standalone {class}`~libvt.views.RegionView` uses
the default profile and grapheme mode for new glyphs. Both forms keep the
captured cell widths outside the edited text.

```python
>>> from libvt import Profile, Terminal
>>> from libvt.config import UnicodeBehavior
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> profile = Profile(unicode=UnicodeBehavior(ambiguous_width=2))
>>> term = Terminal(rows=1, cols=6, profile=profile)
>>> term.feed(b"\x1b[32mAxB")
>>> crop = vt_screen(term, region=(0, 1, 0, 6), scrubbers=[(r"x", "Ω")])
>>> print(serialize_vt_snapshot(crop))
size=6x1 region=True
┌──────┐
│AΩB  │
└──────┘
styles:
  r0[0..4]: fg=green
```

### Scrubbing paths and URIs

Pass `pytest`'s `tmp_path` or another `os.PathLike[str]` in `scrubbers` to match
its literal spelling outside URIs. A {class}`pathlib.PureWindowsPath` matches slash and
backslash separators and either case of a leading drive letter.

The serializer uses captured soft wraps to recognize a URI that spans rows.
Pass the original frame with `region=` when the crop omits its prefix. A
standalone {class}`~libvt.views.RegionView` can use backing columns in its
retained rows. If it starts after a wrapped URI's prefix, a visible
continuation can match a literal path.

To scrub URI text, add a regex for the displayed spelling on each row. Use
`re.escape(tmp_path.as_uri())` for an unwrapped URI from a
{class}`pathlib.Path`.

```python
>>> import pathlib
>>> import re
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot
>>> path = pathlib.PureWindowsPath(r"C:\Temp\run[0]")
>>> uri = "file:///C:/Temp/run%5B0%5D"
>>> term = libvt.Terminal(rows=2, cols=40)
>>> term.feed_str(r"dir=c:/Temp\run[0]\app.log" + "\r\n" + f"uri={uri}/app.log")
>>> scrubbers = [(path, "<TMP>")]
>>> print(serialize_vt_snapshot(term, scrubbers=scrubbers))
size=40x2 cursor=(1,38,vis=True) alt=False modes=[]
┌────────────────────────────────────────┐
│dir=<TMP>\app.log                       │
│uri=file:///C:/Temp/run%5B0%5D/app.log  │
└────────────────────────────────────────┘
>>> scrubbers.append((re.escape(uri), "<URI>"))
>>> print(serialize_vt_snapshot(term, scrubbers=scrubbers))
size=40x2 cursor=(1,17,vis=True) alt=False modes=[]
┌────────────────────────────────────────┐
│dir=<TMP>\app.log                       │
│uri=<URI>/app.log                       │
└────────────────────────────────────────┘
```

### Temporary paths in command output

Set the temporary root in the child process environment and give the
terminal enough columns for the longest permitted path. Use
{func}`~libvt.aio.open_pty`'s `env`, `rows`, and `cols` when the child uses
a PTY. Here a linear Python command writes to a pipe and the caller uses an
escaped path pattern for both the box and a plain-text assertion.

```python
>>> import os
>>> import pathlib
>>> import re
>>> import subprocess
>>> import sys
>>> import tempfile
>>> from libvt import Terminal, strip
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> script = (
...     "import tempfile\n"
...     "with tempfile.TemporaryDirectory(prefix='run-') as run:\n"
...     "    print(f'Log: {run}')\n"
...     "print('Done', end='')"
... )
>>> with tempfile.TemporaryDirectory() as tmpdir:
...     output = subprocess.check_output(
...         [sys.executable, "-c", script],
...         env={**os.environ, "TMPDIR": tmpdir, "PYTHONIOENCODING": "utf-8"},
...     )
>>> prefix = re.escape(str(pathlib.Path(tmpdir) / "run-"))
>>> path_pattern = re.compile(prefix + r"[^\r\n]+")
>>> term = Terminal(rows=2, cols=len(tmpdir.encode()) + 40, newline_mode=True)
>>> term.feed(output)
>>> boxed = serialize_vt_snapshot(vt_screen(term, scrubbers=[(path_pattern, "<TMP>")]))
>>> tuple(row.strip("│ ") for row in boxed.splitlines()[2:4])
('Log: <TMP>', 'Done')
>>> path_pattern.sub("<TMP>", strip(output)).splitlines()
['Log: <TMP>', 'Done']
```

Use {func}`~libvt.terminal.strip` on captured command output when you want
to check its logical text. For applications that redraw with cursor
controls, use `vt_screen` or `term.committed.text` to check the displayed
frame.

### Region slices and step-by-step TUI deltas

Pass `region=(start_row, end_row, start_col, end_col)` to serialize one toolbar
or modal, or pass `diff=previous_state` to record only the header, row, and
style transitions between two steps of an interactive session. A prepared
single-frame baseline inherits the current view's options. Its explicit
region and display flags take precedence for the baseline, and its
scrubbers run after the current view's scrubbers.

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> step1 = libvt.Terminal(rows=2, cols=16)
>>> step1.feed(b"[x] api   [ ] db\r\n1 selected")
>>> baseline = vt_screen(step1.committed, include_styles=False)
>>> step1.feed(b"\x1b[1;11H[x]\r\n2 selected")
>>> print(serialize_vt_snapshot(vt_screen(step1, diff=baseline)))
row 0 cols 11..12: ' ' -> 'x'
row 1 cols 0..1: '1' -> '2'
  size=16x2 cursor=(1,10,vis=True) alt=False modes=[]
  ┌────────────────┐
- │[x] api   [ ] db│
+ │[x] api   [x] db│
  │           ^    │
- │1 selected      │
+ │2 selected      │
  │^               │
  └────────────────┘
```

### Compact failure diffs

{func}`~libvt.testing.format_vt_diff_lines` pairs two boxed snapshots by
viewport row. The diff starts with changed header, row and style summaries.
Carets mark changed display columns. Set `color=True` and supply style callbacks
to show colored expected and received lines.

```python
>>> import libvt
>>> from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot
>>> expected = libvt.Terminal(rows=1, cols=12)
>>> expected.feed(b"\x1b[32mBUILD PASS\x1b[0m")
>>> received = libvt.Terminal(rows=1, cols=12)
>>> received.feed(b"\x1b[31mBUILD FAIL\x1b[0m")
>>> diff = format_vt_diff_lines(
...     serialize_vt_snapshot(received),
...     serialize_vt_snapshot(expected),
... )
>>> print("\n".join(diff[:3]))
row 0 cols 6..10: 'PASS' -> 'FAIL'
styles: r0[0..10]: fg=green -> r0[0..10]: fg=red
  size=12x1 cursor=(0,10,vis=True) alt=False modes=[]
```

---

## Direct FIRE tests

Run the Fidelity, Isolation, Recovery, and Evidence (FIRE) cases from a
libvt checkout. Pytest lists the name and delivery schedule of each case with
`--collect-only -q`.

```console
$ uv run pytest tests/test_fire.py
```

Each attempt uses a fresh in-memory `Terminal`. Cases feed application bytes,
encode semantic input with `Terminal.encode()`, or change geometry with
`Terminal.resize()`. Cases with feed bytes run in whole-action and one-byte
delivery schedules and observe state at the same action boundaries.
Encoding and resize calls remain indivisible. These runs require Python and
pytest. They use UTF-8 and `DEFAULT_PROFILE`, with per-case settings recorded
in the report. The profile gives the East Asian Ambiguous character `è`
(U+00E8) one cell.
[Unicode East Asian Width][fire-width]

The suite has 210 distinct behavior vectors. Of these, 201 run under both feed
schedules and nine semantic-input cases run once. Two fault controls run under
both feed schedules, for 415 collected attempts in all.

| Family | Vectors | Observations |
| --- | ---: | --- |
| Parsing and Unicode | 23 | Incomplete and malformed UTF-8, CSI cancellation and restart, OSC/DCS/APC boundaries, DEC graphics, combining and wide cells. [ECMA-48][fire-ecma48], [DEC parser][fire-ansi-parser], [UTF-8 decoder][fire-utf8], [Unicode segmentation][fire-graphemes] |
| Cursor and margins | 29 | Absolute and relative movement, tabs, both margin axes, saved cursor and deferred wrap. [ECMA-48][fire-ecma48], [xterm 413][fire-xterm-source] |
| Grid edits and scrolling | 26 | Partial erases, insertion and deletion, protected cells, region scrolling, history and wide-cell repair. [ECMA-48][fire-ecma48], [xterm 413][fire-xterm-source] |
| Rendition | 21 | Cell attributes, selective resets, indexed and RGB colors, underlines, hyperlinks and background erasure. [ECMA-48][fire-ecma48], [ITU T.416][fire-t416], [styled underlines][fire-underlines] |
| Replies | 15 | Exact ordered DA, DSR, CPR, DECRQM, DECRQSS, color and geometry responses, with drain checkpoints. [ECMA-48][fire-ecma48], [xterm 413][fire-xterm-source], [color scheme replies][fire-color-scheme] |
| Buffer isolation | 7 | Alternate-mode reconciliation, primary cursor and pen restoration, viewport and history separation, reset. [xterm 413][fire-xterm-source], [libvt mode reconciliation](../project/adr/0006-charset-designations-and-single-truth-mode-reconciliation.md) |
| Synchronized publication | 8 | Working versus committed rows, cursor, history, title and appearance across holds and releases. [Synchronized output][fire-sync] |
| Snapshots and replica recovery | 19 | Immutable saved views, applying dirty rows, following working and committed tokens through successive edits, history eviction and full resync. [Snapshots and scrollback](snapshots.md) |
| Semantic input | 41 | Legacy keys, mode and flag negotiation, per-screen keyboard stacks, exact mouse and focus reports, paste framing and fail-closed paste policy. [xterm 413][fire-xterm-source], [keyboard protocol notes][fire-keyboard], [Ghostty 1.4.0 key codes][fire-key-codes], [libvt input contract](../project/adr/0008-mode-aware-input-encoding-and-paste-safety.md) |
| Resize and geometry | 21 | Hard breaks, soft wraps across scrollback and viewport, cursor and style remapping, alternate-screen cropping, held geometry, replica resync and exact size reports after resize. [libvt resize contract](../project/adr/0004-zero-based-row-col-coordinates-and-sync-stepping.md), [xterm 413][fire-xterm-source], [in-band resize][fire-in-band-resize] |

CUP places the cursor at wire position (2, 4). CUD moves it two rows down.
Subtract one from each wire coordinate to get libvt's zero-based position.
[ECMA-48, fifth edition, §§8.3.19 and 8.3.21][fire-ecma48]

```python
>>> from libvt import Terminal
>>> terminal = Terminal(rows=6, cols=9)
>>> terminal.feed(b"\x1b[2;4H")
>>> terminal.feed(b"\x1b[2B")
>>> terminal.cursor.row, terminal.cursor.col
(3, 3)
```

The publication case erases `base` and prints `è` during a synchronized
update. The working row changes immediately. The committed row changes on
release. A cursor query returns `1b5b313b3252` once (row 1, column 2 in
wire coordinates). A second terminal sees an empty reply queue while that
reply is pending. The saved snapshot and the second terminal retain their
original rows. [Synchronized output][fire-sync]
[ECMA-48, §§8.3.14, 8.3.15, 8.3.35 and 8.3.41][fire-ecma48]

The recovery case rebuilds a replica when a token belongs to another terminal.
It then leaves the replica on the alternate screen while the terminal returns
to the primary screen. A full resync replaces the alternate rows, and the new
token identifies the starting point for the next incremental update.
[XTerm alternate-screen mode][fire-xterm]
{meth}`~libvt.terminal.Terminal.changes_since`

Changing the CUD count to one reports only `cursor_after_move`. Omitting the
release reports only `committed_after_release`. Pytest prints expected and
observed values under the failing case and feed schedule.

The following implementation faults were each injected in an isolated
checkout. Both delivery schedules failed at the named check for each fault.

| Fault | Case and failing check |
| --- | --- |
| Substitute `?` for an incomplete UTF-8 replacement character | `parser-invalid-utf8-reprocesses-escape`, `exercise.rows` |
| Make CNL keep its old column | `cursor-cnl-selects-next-left`, `exercise.cursor` |
| Make DCH delete one cell regardless of its count | `grid-dch-shifts-tail-left`, `exercise.rows` |
| Leave bold active after SGR 22 | `rendition-normal-intensity-keeps-italic`, `exercise.cell[0,1].bold` |
| Drop the primary DA reply | `reply-da-primary-and-secondary-identity`, `exercise.replies` |
| Leave alternate rows intact on `?1047l` | `buffer-1047-exit-clears-alternate`, `return-primary.alternate_buffer_rows` |
| Ignore synchronized-output release | `publication-holds-title-while-working-metadata-changes`, `release-title.committed_title` |
| Skip copying changed rows into the replica | `delta-one-dirty-row-with-restored-cursor`, `after.rows` |
| Return the previous token after a working edit or a committed publication | `test_fire_incremental_token_tracks_each_view`, `working_read_again` or `published_read_again` |
| Skip copying a repainted row when the word stays the same | `test_fire_incremental_token_tracks_each_view`, `repainted_replica_ink` |
| Leave an empty hyperlink on the cell after closing OSC 8 | `rendition-osc8-sgr-reset-keeps-link-until-osc8-close`, `exercise.cell[0,2].has_hyperlink` |
| Send the normal cursor-key sequence while application mode is active | `input-cursor-mode-set-and-reset`, `application.encoded_input` |
| Replace active keyboard flags when the update requests bitwise OR | `input-kitty-bitwise-update-and-clear`, `or-kept-escape.encoded_input` |
| Permit BEL in pasted text | `input-paste-rejects-bell-while-bracketed`, `encode.encoded_input` |
| Disable reflow during resize | `resize-widen-joins-soft-wrapped-rows`, `after.rows` |
| Leave the pre-resize token valid after width changes | `resize-widen-joins-soft-wrapped-rows`, `replica.full_resync` and `replica.reason` |
| Drop the in-band size report on resize | `resize-queues-enabled-in-band-geometry`, `after.replies` |

Each case writes `fire.json` to its pytest temporary directory, including
successful runs and the two fault controls. The file records the profile,
partition, terminal dimensions, bytes passed to each feed call,
and expected and actual values for each evaluated check. `operations`
records input-event arguments and explicit geometry changes. Its
`after_feeds` count records how many feed calls preceded each operation.
The `main` and `peer` feed targets name terminal instances. A feed to
`main` reaches its active buffer.
Pytest clears an existing base directory before the run. Choose a fresh
directory name each time to keep earlier reports.

```console
$ uv run pytest \
    --basetemp fire-evidence-01 \
    tests/test_fire.py
$ rg --files --hidden --no-ignore \
    --glob fire.json \
    fire-evidence-01
```

Pass the quoted `pytest_node` value to pytest to replay one case and
partition from the same checkout.

```console
$ uv run pytest \
    'tests/test_fire.py::test_fire_working_and_committed_frames[one-byte]'
```

[fire-color-scheme]: https://github.com/contour-terminal/contour/blob/d5541aa85daa1b5df77e90eb91f159cc91f12a61/docs/vt-extensions/color-palette-update-notifications.md
[fire-ansi-parser]: https://vt100.net/emu/dec_ansi_parser
[fire-ecma48]: https://ecma-international.org/wp-content/uploads/ECMA-48_5th_edition_june_1991.pdf
[fire-graphemes]: https://www.unicode.org/reports/tr29/tr29-47.html
[fire-in-band-resize]: https://github.com/toppk/revenant/blob/3188a7034222fead92501d6103e5260eff4491c8/tdn/docs/csi/window-ops.md#size-reports
[fire-key-codes]: https://github.com/ghostty-org/ghostty/blob/83fb95624b0439ee660c2679b43b38c8b63769cd/src/input/kitty.zig#L91-L108
[fire-keyboard]: https://github.com/toppk/revenant/blob/3188a7034222fead92501d6103e5260eff4491c8/tdn/docs/input/kitty-keyboard.md
[fire-sync]: https://github.com/contour-terminal/contour/blob/d5541aa85daa1b5df77e90eb91f159cc91f12a61/docs/vt-extensions/synchronized-output.md
[fire-t416]: https://www.itu.int/rec/T-REC-T.416-199303-I/en
[fire-underlines]: https://github.com/wezterm/wezterm/blob/20240203-110809-5046fc22/docs/escape-sequences.md#graphic-rendition-sgr
[fire-utf8]: https://github.com/whatwg/encoding/blob/7d2e3e08e11f57ba1b080390b490d53648c6f69c/encoding.bs
[fire-width]: https://www.unicode.org/reports/tr11/tr11-44.html
[fire-xterm]: https://invisible-island.net/xterm/ctlseqs/ctlseqs.html#h2-The-Alternate-Screen-Buffer
[fire-xterm-source]: https://github.com/ThomasDickey/xterm-snapshots/blob/517713af0e45745f7405d8d3154e00fcc625c6b2/ctlseqs.ms

---

## Pytest plugin (`libvt.pytest_plugin`)

Install `libvt[pytest]` when running under
[pytest](https://docs.pytest.org/en/stable/):

```console
$ uv add --dev "libvt[pytest]>=0.0.1a6,<0.1"
```

{mod}`libvt.pytest_plugin` registers {fixture}`vt_terminal` (`24x80` terminal
pre-wired to {fixture}`vt_recorder`), {fixture}`vt_factory` (for custom
`(rows, cols)` or profiles), {fixture}`vt_parser`, and POSIX {fixture}`vt_pty`,
with no dependency on `syrupy` or any other snapshot tool:

```python
>>> from libvt.pytest_plugin import TerminalFactory
>>> from libvt.testing import assert_screen
>>> def test_dialog(vt_factory: TerminalFactory) -> None:
...     term = vt_factory(rows=2, cols=12)
...     term.feed(b"Save? [y/n]")
...     assert_screen(term, "Save? [y/n]", cursor=(0, 11))
>>> test_dialog(vt_factory)  # doctest: +HIDE
```

```python
>>> from libvt.parser import Parser
>>> def test_parser_actions(vt_parser: Parser) -> None:
...     actions = vt_parser.feed(b"\x1b[1mok")
...     assert [type(a).__name__ for a in actions] == ["CsiDispatch", "Print"]
>>> test_parser_actions(vt_parser)  # doctest: +HIDE
```

(replaying-pytest-failures)=

### Replay a failed terminal test

Pass `--vt-replay-dir` to capture failures from tests using
{fixture}`vt_terminal`, {fixture}`vt_factory`, or POSIX {fixture}`vt_pty`.
The {download}`example <../../examples/replay_prompt.py>` draws `X` while
the screen is four columns wide. After widening the screen, it writes a
space in column 4. The assertion deliberately omits that space.

```{literalinclude} ../../examples/replay_prompt.py
:language: python
:start-at: from libvt.pytest_plugin
```

Run the failing test from the repository root to save the trace.

```console
$ uv run pytest -q examples/replay_prompt.py --vt-replay-dir=.vt-replays
```

Run `python -m libvt replay` with the JSON path printed in the test report.
The replay command runs offline with libvt installed. It feeds the captured
bytes to a fresh terminal, applies each resize in order, and prints the box
and style spans. Python string literals show written spaces in the visible
rows. Pass `--chunk-size 1` to replay each feed one byte at a time. The CLI
exits with status 1 if replay is unavailable or the captured frame differs.

{func}`~libvt.testing.assert_screen` reports the first differing row or
zero-based display column and shows the full glyph on each side. It prints
a written trailing space as `' '` and shows `padding` past the written cells.
Pass the live fixture terminal to capture the expected rows and the working
frame at the assertion. A boxed assertion
({func}`~libvt.testing.assert_screen_box`) captures the working frame at the
assertion as well. A plain pytest failure or an assertion on an immutable
snapshot (such as `term.committed`) captures each fixture terminal's working
frame at the end of the test call and cannot infer the expected cells or
recover an earlier snapshot.

Replay preserves the terminal's initial `encoding` (`"utf-8"` or `"latin-1"`)
and uses the default profile, policy, and limits. A custom event callback
leaves the trace incomplete. The plugin tracks
{meth}`~libvt.terminal.Terminal.feed`, the bytes consumed by
{meth}`~libvt.terminal.Terminal.feed_until`, and caller-initiated
{meth}`~libvt.terminal.Terminal.resize`. With `vt_pty`, the trace begins
before the first read of the child's output. Set `rows`, `cols`, and `env`
when the child needs fixed dimensions or a controlled `TMPDIR`. The file
includes output from the child and any input the terminal echoed.

Capture stops after 1 MiB of input or 10,000 events per terminal. Unsupported
configuration, oversized geometry or an incomplete history can still produce
a diagnostic artifact with actual rows and the assertion difference. The
JSON includes raw terminal bytes, which may contain private data.

---

(topics-testing-fzf)=

## Select or cancel in fzf

[fzf](https://github.com/junegunn/fzf) reads candidates from standard input,
draws its picker on the controlling terminal, and writes the accepted record
to standard output. Use {func}`~libvt.aio.open_pty` for the screen and redirect
the records to files in the test directory. The picker gets an 8-row,
40-column PTY and uses that directory for temporary files.

{meth}`~libvt.aio.PtySession.wait_for` evaluates committed frames across
`fzf`'s `?2026` synchronized redraws; see
{ref}`testing-working-and-committed-frames`. Passing the returned
{class}`~libvt.snapshot.Snapshot` (or `picker.terminal.committed` after exit)
to {func}`~libvt.testing.assert_screen` checks that exact committed frame,
including `?1049` alternate-screen entry and primary-screen restoration.

The test uses [pytest-asyncio](https://pytest-asyncio.readthedocs.io/).
Install `fzf` on a POSIX host, then run all outcomes from the repository root.

```console
$ uv run pytest tests/test_fzf_cookbook.py
```

```{literalinclude} ../../tests/test_fzf_cookbook.py
:language: python
:start-at: import asyncio
:end-before: test_select_or_cancel =
```

Down highlights the second Cedar record on the alternate screen. Enter returns
that line with a newline. Escape and Ctrl-C exit with status 130 and leave the
selection file empty, restoring the primary screen on exit.

---

## Syrupy `.ambr` adapter (`libvt.contrib.syrupy`)

Install the optional `syrupy` extra when storing golden snapshots in `.ambr`
files managed by `pytest --snapshot-update`:

```console
$ uv add --dev "libvt[syrupy]>=0.0.1a6,<0.1"
```

When `syrupy` is active in `pytest`, {mod}`libvt.contrib.syrupy`'s conditional
`libvt_syrupy` hook automatically registers {fixture}`vt_snapshot` (while
leaving {mod}`libvt.pytest_plugin` `syrupy`-free and omitting `vt_snapshot`
from `pytest --fixtures` when `syrupy` is uninstalled or disabled via
`-p no:syrupy`):

```python
>>> import libvt
>>> from libvt.testing import vt_screen
>>> def test_worker_row(vt_snapshot):
...     term = libvt.Terminal(rows=2, cols=18)
...     term.feed(b"\x1b[1;32mREADY\x1b[0m  pid=48210\r\nok")
...     assert vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")]) == vt_snapshot
>>> class _CheckAmbr:  # doctest: +HIDE
...     def __eq__(self, other: object) -> bool:  # doctest: +HIDE
...         out = vt_snapshot.extension.serialize(other)  # doctest: +HIDE
...         return "│READY  pid=<PID>  │" in out and "bold fg=green" in out  # doctest: +HIDE
>>> test_worker_row(_CheckAmbr())  # doctest: +HIDE
```

With the Syrupy plugin active, `pytest -m syrupy_snapshot --snapshot-update`
updates terminal goldens in tests that request only `vt_snapshot`.
Projects that disable plugin autoload can select all three modules in
`conftest.py`:

```python
>>> pytest_plugins = ["syrupy", "libvt.pytest_plugin", "libvt.contrib.syrupy"]
```

When a dict, list or tuple contains screens, Syrupy labels their diffs with
paths such as `[panes][('logs', 1)]`. Dictionary paths accept built-in strings,
bytes, integers, booleans, finite floats, `None`, and tuples or frozensets of
those keys. The `.ambr` snapshot stores those screens in separate sections.
Paths with other keys, ordinary values, and legacy container snapshots use
Syrupy's line diff.

For independently named assertions, use
`assert vt_screen(left) == vt_snapshot(name="left")` for one screen and
`assert vt_screen(right) == vt_snapshot(name="right")` for the next.

### Shared row scrubbers

To share row scrubbers across snapshot tests, build a memoized subclass with
{meth}`VtSnapshotExtension.configure <libvt.contrib.syrupy.VtSnapshotExtension.configure>`
and bind it with `snapshot.use_extension(...)` inside a `conftest.py` fixture:

```python
>>> import libvt
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> AppVtSnapshot = VtSnapshotExtension.configure(
...     scrubbers=[
...         (r"pid=\d+", "pid=<PID>"),
...         (r"\b\d+\.\d+s\b", "<DUR>"),
...     ],
... )
>>> term = libvt.Terminal(rows=1, cols=26)
>>> term.feed(b"pid=812 done in 0.42s")
>>> print(AppVtSnapshot().serialize(term))
size=26x1 cursor=(0,23,vis=True) alt=False modes=[]
┌──────────────────────────┐
│pid=<PID> done in <DUR>   │
└──────────────────────────┘
```
