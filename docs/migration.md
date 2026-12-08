# Migration notes

Read {py:attr}`~libvt.terminal.Terminal.frame` wherever a caller needs the
latest complete display.
{doc}`Published and working frames </topics/publications>` shows the distinction
during a render hold.

```{toctree}
:hidden:

topics/migrating-from-pyte
```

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

## Import optional integrations

Import fixture factories from {py:mod}`libvt.contrib.pytest` and the native
scanner selector from {py:mod}`libvt.contrib.accelerator`. The old
`libvt.pytest_plugin` and `libvt.accelerator` imports still resolve the same
fixture and scanner functions. The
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
