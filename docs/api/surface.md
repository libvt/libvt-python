# Compose panes and paint a patch

```{py:module} libvt.surface
```

Use {py:class}`Surface` to place published {py:class}`~libvt.frame.Frame`
objects on one display. Keep the frame your display last accepted and pass it to
{py:func}`diff_vt` when another pane changes.

## Clip a pane

Coordinates count physical columns. This crop starts on the second half of
the ideograph. Its clipped half becomes an unwritten blank and the following
letter lands at column four.

```{doctest}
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
```

```{eval-rst}
.. autoclass:: Surface
```

```{eval-rst}
.. automethod:: Surface.blit
```

```{eval-rst}
.. automethod:: Surface.to_frame
```

A clipped half keeps its erase background. A complete glyph keeps its
foreground, background, protection and OSC 8 hyperlink. The first pane sets
the surface palette. A subsequent blit covering the complete surface replaces
it. Other panes' indexed colors use that shared palette.

A pane row ends in a spacer when a wide glyph wrapped to the next row. The
copy turns that spacer into an unwritten blank, so for pane frames that a
terminal can show the composed cells equal the cells a receiver shows and the
next pane does not move. A blit that covers the full surface width keeps the
spacer while a row below can continue the wrap. The surface's bottom row has
none, so that row loses both the wrap and the spacer.

A spacer that directly follows a wide glyph is the glyph's second half. A copy
keeps the pair together, and a copy that cuts it erases the glyph, so no
column holds half a glyph.

## Update the display

The first paint supplies the complete viewport. The next one changes a
letter and cursor without issuing a full-screen erase. Advance the retained
baseline after the receiver accepts the patch.

```{doctest}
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
```

```{eval-rst}
.. autofunction:: diff_vt
```

By default the wire encloses a draw in a synchronized update. With
`sync=False` the receiver may publish intermediate paint. After an external
resize, pass `None` for the previous frame. Replaying an unwritten half
retains its former glyph's foreground, hyperlink and protection. A spacer
anywhere but the last column of a wrapped row paints as a blank in its own
column, so no later cell moves, unless it directly follows a wide glyph, whose
second half it is. A display
at least three columns wide can use a neighboring row to paint an entire
row of these blanks when another row contains a written or plain erased
cell. With space above a wrapped sequence, the encoder can also preserve
its wraps down to the last row. {py:func}`diff_vt` raises {py:exc}`ValueError`
when the screen has no room for the move or the encoder cannot preserve
a soft wrap.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.frame import Position, Rect
>>> from libvt.surface import Surface, diff_vt
>>> pane = Terminal(rows=1, cols=2)
>>> pane.feed_text("\x1b[31m界\x1b[H.")
>>> narrow = Surface(2, 3)
>>> for column in range(3):
...     narrow.blit(pane.frame, at=Position(0, column), src_rect=Rect(0, 1, 1, 1))
>>> replica = Terminal(rows=2, cols=3)
>>> replica.feed(diff_vt(None, narrow.to_frame()))
>>> replica.frame.grid == narrow.to_frame().grid
True
```

The repaint preserves a soft wrap into a row that was later erased.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.surface import diff_vt
>>> pane = Terminal(rows=2, cols=2)
>>> pane.feed(b"ABC\r\x1b[2X")
>>> display = Terminal(rows=2, cols=2)
>>> display.feed(diff_vt(None, pane.frame))
>>> display.frame[0].wrapped, display.frame[1].used
(True, 0)
```

A cursor can stay in pending wrap after the cell beneath it is erased.
The repaint recreates that cursor without filling the erased cell.

```{doctest}
>>> from libvt import Terminal
>>> app = Terminal(rows=2, cols=2)
>>> app.feed(b"AB\x1b7\x1b[X\x1b8QR\x1b7\x1b[X\x1b8")
>>> display = Terminal(rows=2, cols=2)
>>> display.feed(app.frame.to_vt())
>>> display.frame.cursor == app.frame.cursor and not display.frame[1, 1].written
True
```

Once the receiver has that picture, changing the cursor's visibility takes
one control sequence.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.surface import diff_vt
>>> app = Terminal(rows=2, cols=2)
>>> app.feed(b"AB\x1b7\x1b[X\x1b8QR\x1b7\x1b[X\x1b8")
>>> before = app.frame
>>> app.feed(b"\x1b[?25l")
>>> diff_vt(before, app.frame, sync=False) == b"\x1b[?25l"
True
```

The {doc}`two-PTY mux </topics/companion-mux>` draws independent panes and moves
the displayed cursor to the focused child. See
{doc}`Frame ownership </topics/packed-cells>` for a saved observation through
eviction and resize.
