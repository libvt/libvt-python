# Switch buffers and restore modes

Use {py:meth}`~libvt.terminal.Terminal.working_frame` with `buffer="primary"` to
inspect the preserved shell while a full-screen application owns the alternate
buffer. The
{doc}`alternate-screen recipe </examples/terminal-basics/alt-screen-tui>` shows
the return to the shell.

## Read the shell behind an editor

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=6)
>>> term.feed(b"one\r\ntwo\r\nthree\x1b[?1049heditor")
>>> term.frame.lines
('editor', '')
>>> term.working_frame(buffer="primary").retained.lines
('one', 'two', 'three')
```

## Repaint after the editor exits

Keep the last displayed {py:class}`~libvt.frame.Frame`. After a buffer switch,
{py:meth}`~libvt.frame.Frame.row_changes_since` asks the renderer to replace its
cached rows.
{doc}`Apply a row update </examples/terminal-basics/incremental-deltas>`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"shell\x1b[?1049heditor")
>>> editor = term.frame
>>> term.feed(b"\x1b[?1049l")
>>> change = term.frame.row_changes_since(editor)
>>> change.full_rebuild, change.reason, change.frame.lines
(True, 'buffer changed', ('shell', ''))
```

## Restore a mode

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b[?7h\x1b[?7s\x1b[?7l\x1b[?7r")
>>> 7 in term.frame.modes
True
```

{py:class}`~libvt.modes.DecMode` lists recognized mode numbers. XTSAVE
remembers each selected mode, including an explicit off value. XTRESTORE
changes only saved modes whose value differs. Older checkpoints that
stored enabled modes alone restore a missing named mode to off until a
hard reset.

* Omit the parameters to save or restore the supported modes together.
  Name `?2026` explicitly to include a render hold. The cursor operation
  `?1048` is always excluded.
* The alternate-screen modes `?47`, `?1047` and `?1049` share a saved
  buffer selection. The alias used for restore determines how the cursor
  and screen change.
* A soft reset (DECSTR) keeps saved values. A hard reset (RIS) clears them.
  The tmux pane profile disables XTSAVE and XTRESTORE.

A guest's RIS retains the primary archive. Calling
{py:meth}`~libvt.terminal.Terminal.reset` with its default arguments also
discards that archive. When `erase_to_history` is enabled, erasing the
entire primary display archives its populated rows before clearing them.

The standard mode numbers come from {py:class}`~libvt.modes.AnsiMode`.
Set insert mode with `CSI 4 h`. A private query for 10004 reports zero
(unrecognized), even while the frame records standard insert mode as 10004.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b[4h\x1b[?10004l\x1b[4$p\x1b[?10004$p")
>>> term.take_replies()
b'\x1b[4;1$y\x1b[?10004;0$y'
>>> 10004 in term.frame.modes
True
```

## Narrow a primary buffer

When reflow leaves just one column, a two-column glyph occupies one styled
space. Widening restores the glyph, including its hyperlink. Overwriting
that space or evicting its row discards the glyph.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=3, cols=4)
>>> term.feed_text("A界B")
>>> term.resize(rows=3, cols=1)
>>> term.frame.lines
('A', ' ', 'B')
>>> term.resize(rows=3, cols=4)
>>> term.frame.text
'A界B'
```
