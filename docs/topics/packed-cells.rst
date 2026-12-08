Retain a frame across eviction and resize
=========================================

Keep the :attr:`~libvt.terminal.Terminal.frame` you intend to assert.
Here the first cell contains a linked, bold glyph spanning two columns.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> term = Terminal(rows=2, cols=6, config=Config(scrollback=1))
   >>> term.feed_text("\x1b]8;;https://example.org/help\x1b\\\x1b[1;32m界!\x1b[m\x1b]8;;\x1b\\")
   >>> saved = term.frame
   >>> term.feed(b"\r\none\r\ntwo\r\nthree\r\nfour")
   >>> [row.text for row in term.frame.history], term.frame.evicted_total
   (['two'], 2)

:meth:`~libvt.terminal.Terminal.resize` reflows the current display. The
earlier :class:`~libvt.frame.Frame` still supplies its original cells, style
and hyperlink.

.. doctest::

   >>> term.resize(rows=2, cols=4)
   >>> term.frame.lines, tuple(term.frame.size)
   (('e', 'four'), (2, 4))
   >>> saved.lines, tuple(saved.size)
   (('界!', ''), (2, 6))
   >>> cell = saved[0, 0]
   >>> cell.width, saved[0, 1].role, cell.style.bold, cell.hyperlink.uri
   (2, 'continuation', True, 'https://example.org/help')

The working viewport stores ordinary columns in packed bytes and keeps linked
cells and extended graphemes alongside them. When a frame is published, a
changed row freezes and untouched rows can be shared with the previous frame.
Archived rows compress their packed columns. Reading :attr:`~libvt.frame.Row.cells`
materializes the public tuple on demand.

For a scrolled view of the current archive, use
:meth:`~libvt.terminal.Terminal.open_view`. The :doc:`coordinate example
<coordinates>` locates a retained row by its absolute address.
