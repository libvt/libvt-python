Switch buffers and restore modes
================================

Use :meth:`~libvt.terminal.Terminal.working_frame` with ``buffer="primary"``
to inspect the preserved shell while a full-screen application owns the
alternate buffer. The :doc:`alternate-screen recipe </examples/terminal-basics/alt-screen-tui>`
shows the return to the shell.

Read the shell behind an editor
-------------------------------

>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=6)
>>> term.feed(b"one\r\ntwo\r\nthree\x1b[?1049heditor")
>>> term.frame.lines
('editor', '')
>>> term.working_frame(buffer="primary").retained.lines
('one', 'two', 'three')

Repaint after the editor exits
------------------------------

Keep the last displayed :class:`~libvt.frame.Frame`. After a buffer
switch, :meth:`~libvt.frame.Frame.row_changes_since` asks the renderer to
replace its cached rows. :doc:`Apply a row update </examples/terminal-basics/incremental-deltas>`.

>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"shell\x1b[?1049heditor")
>>> editor = term.frame
>>> term.feed(b"\x1b[?1049l")
>>> change = term.frame.row_changes_since(editor)
>>> change.full_rebuild, change.reason, change.frame.lines
(True, 'buffer changed', ('shell', ''))

Restore a mode
--------------

>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b[?7h\x1b[?7s\x1b[?7l\x1b[?7r")
>>> 7 in term.frame.modes
True

:class:`~libvt.modes.DecMode` lists recognized mode numbers. XTSAVE
remembers the selected value of each mode. XTRESTORE uses that value for
a saved mode. :class:`~libvt.config.ScreenBehavior` selects profile-specific
alternate-screen, margin and reset behavior.

The standard mode numbers come from :class:`~libvt.modes.AnsiMode`.
Set insert mode with ``CSI 4 h``. A private query for 10004 reports zero
(unrecognized), even while the frame records standard insert mode as 10004.

>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b[4h\x1b[?10004l\x1b[4$p\x1b[?10004$p")
>>> term.take_replies()
b'\x1b[4;1$y\x1b[?10004;0$y'
>>> 10004 in term.frame.modes
True

Narrow a primary buffer
-----------------------

When reflow leaves just one column, a two-column glyph occupies one styled
space. Widening restores the glyph, including its hyperlink. Overwriting
that space or evicting its row discards the glyph.

>>> from libvt import Terminal
>>> term = Terminal(rows=3, cols=4)
>>> term.feed_text("A界B")
>>> term.resize(rows=3, cols=1)
>>> term.frame.lines
('A', ' ', 'B')
>>> term.resize(rows=3, cols=4)
>>> term.frame.text
'A界B'
