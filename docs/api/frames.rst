Frames and cells
================

:class:`~libvt.frame.Frame` is the immutable display published by a terminal,
process or tmux pane. Keep a reference to read exactly what was visible at
that revision, even after more bytes arrive.

Read a published frame
----------------------

The ideograph U+754C occupies two cells. The saved frame keeps the adjacent
cell unwritten after the live terminal receives an exclamation mark.

>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed("\u754c".encode())
>>> saved = term.frame
>>> saved[0, 0].width
2
>>> term.feed(b"!")
>>> saved[0, 2].written
False
>>> term.frame[0, 2].text
'!'

Use :meth:`~libvt.frame.Frame.viewport_row` to translate an absolute row to the
viewport. :meth:`~libvt.frame.Frame.at_abs` also reads rows still in history.

Inspect cells and history
-------------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Frame
      :link: /api/frames/frame
      :link-type: doc

      Locate retained rows, compare revisions and export the viewport.

   .. grid-item-card:: Region
      :link: /api/frames/region
      :link-type: doc

      Slice by physical coordinates and find text across wrapped rows.

   .. grid-item-card:: Row
      :link: /api/frames/row
      :link-type: doc

      Inspect written columns, soft wrapping and runs of styled cells.

   .. grid-item-card:: Cell
      :link: /api/frames/cell
      :link-type: doc

      Read the glyph, its display width, SGR attributes and hyperlink.

Look up a row
-------------

.. automethod:: libvt.frame.Frame.viewport_row
   :no-index:

.. automethod:: libvt.frame.Frame.at_abs
   :no-index:

:doc:`History and viewport operations </api/frames/frame/locate-viewport-and-history-rows>`
lists the range and scrolling methods.

Observe, style and export
-------------------------

The :doc:`slicing recipe </examples/terminal-basics/views-slicing>` reads a
:class:`~libvt.frame.Region` from a colored panel. The :doc:`export recipe
</examples/parsing-styling/formatter-exports>` paints the same cells as HTML
and terminal bytes.

* :doc:`Observe publications </api/observation/index>` — follow changes and recover a bounded reader after a gap.
* :doc:`Styles and colors </api/style/index>` — resolve palette entries against the captured appearance.
* :meth:`~libvt.frame.Frame.to_html` and :meth:`~libvt.frame.Frame.to_vt` — export styled rows or replay a viewport.
* :doc:`Frame symbols </api/frames/symbols>` — look up coordinates, revisions, shell metadata and cell spans.

.. toctree::
   :hidden:

   frames/symbols
