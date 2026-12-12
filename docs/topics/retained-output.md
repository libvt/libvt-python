# Retain output across a resize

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

Use {py:meth}`~libvt.terminal.Terminal.open_view` when a reader needs to scroll
independently. The {doc}`coordinates` examples show how to locate the same text
after reflow.
