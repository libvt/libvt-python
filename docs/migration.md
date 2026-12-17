# Migration notes

Read {py:attr}`~libvt.terminal.Terminal.frame` wherever a caller needs the
latest complete display.
{doc}`Published and working frames </topics/publications>` shows the distinction
during a render hold. For release-by-release API changes, see
{doc}`changelog </history>` and the
[MIGRATION log](https://github.com/libvt/libvt-python/blob/master/MIGRATION).

## Keep a frame

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"OK")
>>> saved = term.frame
>>> term.feed(b"!")
>>> saved.text, term.frame.text
('OK', 'OK!')
```

## Move an existing caller

| Caller needs | Published Frame API |
| --- | --- |
| Current cells or a crop | Read {py:class}`~libvt.frame.Frame` or slice a {py:class}`~libvt.frame.Region`. |
| Pending synchronized output | Call {py:meth}`~libvt.terminal.Terminal.working_frame`. |
| New terminal output or interactive input | Feed output with {py:meth}`~libvt.terminal.Terminal.feed`. Deliver child input with {py:meth}`~libvt.session.Process.send_line`. |
| A redraw or every publication | Compare a revision with {py:meth}`~libvt.terminal.Terminal.changes_since`. Register {py:meth}`~libvt.terminal.Terminal.observe` before an action to retain a continuous interval. |
| A durable visual assertion | Use {py:func}`~libvt.testing.golden` with Syrupy or {py:func}`~libvt.testing.assert_box` for a literal physical layout. |
| Exact continuation or failure replay | Restore a {py:class}`~libvt.recording.Checkpoint` or replay a {py:class}`~libvt.recording.Recording`. See {doc}`the checkpoint guide </topics/checkpoints>`. |

## Compare earlier visual goldens

Syrupy accepts earlier version-one spellings of the same written intervals.
A capture with an unreported cursor field now preserves that uncertainty,
including in a crop. Review cursor changes before updating older snapshots.
See {doc}`Store a styled snapshot </topics/visual-snapshots>`.

## Import optional integrations

Import fixture factories from {py:mod}`libvt.contrib.pytest` and the native
scanner selector from {py:mod}`libvt.contrib.accelerator`. The
{doc}`integration guide </topics/integrations>` includes explicit pytest loading
and native requirements.

## Compare colors on a saved frame

{py:class}`~libvt.style.RGB` accepts red, green and blue channels and compares
equal to a three-integer tuple. The imports {py:class}`~libvt.style.RgbColor`
and {py:class}`~libvt.style.IndexedColor` still work. Read the underline kind
using {py:class}`~libvt.style.UnderlineStyle` on a saved cell.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.style import RGB, UnderlineStyle
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[4:3;38;2;40;180;160mA")
>>> saved = term.frame
>>> term.feed(b"\x1b[0m\rB")
>>> saved[0, 0].style.underline is UnderlineStyle.CURLY
True
>>> saved[0, 0].style.fg == RGB(40, 180, 160)
True
```

## Apply color parameters to a saved style

For a caller migrating from `libvt.parser.parse_sgr`,
{py:func}`~libvt.style.sgr` accepts the current {py:class}`~libvt.style.Style`
and the parameter groups from {py:class}`~libvt.parser.Csi`.

```{doctest}
>>> from libvt.parser import Parser
>>> from libvt.style import Style, sgr
>>> color, = Parser().feed(b"\x1b[38;2;1;;3m")
>>> sgr(Style(), color.params.groups).fg
(1, 0, 3)
```

(topics-migrating-from-pyte)=

## Migrating from `pyte`

Create one {class}`~libvt.terminal.Terminal` for the stream and its display.
Pass `rows` and `cols` by name. Set the history limit with
{class}`~libvt.config.Config`.

```{doctest}
>>> from libvt import Config, Terminal
>>> term = Terminal(rows=24, cols=80, config=Config(scrollback=1_000))
>>> term.feed(b"\x1b[2;5Hhello")
>>> frame = term.frame
>>> tuple(frame.size), tuple(frame.cursor.position)
((24, 80), (1, 9))
>>> frame[1, 4].text
'h'
```

The wire uses one-based coordinates. {class}`~libvt.frame.Frame` indexes
rows and display cells from zero. Use `frame.lines` for written text and
`frame.display_lines` for rows padded to their display width. The
{doc}`coordinate guide </topics/coordinates>` shows how to crop a wide glyph.

Keep the frame to assert what a program displayed before its next redraw.
{meth}`~libvt.terminal.Terminal.changes_since` compares a retained revision
with the latest publication. See {doc}`/topics/publications` for synchronized output
and {doc}`/topics/attached-streams` to drive a remote application.
