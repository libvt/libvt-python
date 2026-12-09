Compose panes and paint a patch
===============================

.. py:module:: libvt.surface

Use :class:`Surface` to place published :class:`~libvt.frame.Frame` objects
on one display. Keep the frame your display last accepted and pass it to
:func:`diff_vt` when another pane changes.

Clip a pane
-----------

Coordinates count physical columns. This crop starts on the second half of
the ideograph. Its clipped half becomes an unwritten blank and the following
letter lands at column four.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.frame import Position, Rect
   >>> from libvt.surface import Surface
   >>> pane = Terminal(rows=1, cols=6)
   >>> pane.feed_text("界A")
   >>> screen = Surface(2, 12)
   >>> screen.blit(pane.frame, at=Position(1, 3), src_rect=Rect(0, 1, 1, 3))
   >>> painted = screen.to_frame()
   >>> painted[1, 3].written, painted[1, 4].text, painted.cursor.position
   (False, 'A', Position(row=1, col=5))

.. autoclass:: Surface

.. automethod:: Surface.blit

.. automethod:: Surface.to_frame

A clipped half keeps its erase background. A complete glyph keeps its
foreground, background, protection and OSC 8 hyperlink. The first pane sets
the surface palette. A subsequent blit covering the complete surface replaces
it. Other panes' indexed colors use that shared palette.

Update the display
------------------

The first paint supplies the complete viewport. The next one changes a
letter and cursor without issuing a full-screen erase. Advance the retained
baseline after the receiver accepts the patch.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.frame import Position, Rect
   >>> from libvt.surface import Surface, diff_vt
   >>> pane = Terminal(rows=1, cols=6)
   >>> pane.feed_text("界A")
   >>> screen = Surface(2, 12)
   >>> screen.blit(pane.frame, at=Position(1, 3), src_rect=Rect(0, 1, 1, 3))
   >>> painted = screen.to_frame()
   >>> display = Terminal(rows=2, cols=12)
   >>> display.feed(diff_vt(None, painted))
   >>> pane.feed(b"B")
   >>> screen.blit(pane.frame, at=Position(1, 3), src_rect=Rect(0, 1, 1, 3))
   >>> update = screen.to_frame()
   >>> wire = diff_vt(painted, update)
   >>> b"\x1b[2J" in wire
   False
   >>> display.feed(wire)
   >>> display.frame.grid == update.grid and display.frame.cursor == update.cursor
   True
   >>> painted[1, 5].written, update[1, 5].text
   (False, 'B')

.. autofunction:: diff_vt

By default the wire encloses a draw in a synchronized update. With
``sync=False`` the receiver may publish intermediate paint. After an external
resize, pass ``None`` for the previous frame. Replaying an unwritten half
that retains its former glyph's foreground or link uses a neighboring
column to reproduce that original operation.

The :doc:`two-PTY mux </topics/companion-mux>` draws independent panes and
moves the displayed cursor to the focused child. See :doc:`Frame ownership
</topics/packed-cells>` for a saved observation through eviction and resize.
