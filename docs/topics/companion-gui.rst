Open the Tk terminal
====================

:download:`Read gui.py <../../companions/gui.py>`. The example paints a
published :class:`~libvt.frame.Frame`, sends keys to a real child and passes
the measured geometry to :meth:`~libvt.session.Process.resize`.

Launch the window
-----------------

.. code-block:: console

   $ python companions/gui.py

Type a key into the mapped window. The child reports the key and its current
terminal dimensions. To capture a deterministic resize and key, run the smoke check.

.. code-block:: console

   $ python companions/gui.py --smoke window.png

The smoke check needs an X11 display and a font containing U+754C. It
compares the two-column glyph with the font's missing-glyph box, checks the
green narrow glyph and locates the white cursor outline. It saves the
mapped window to ``window.png`` and reports the chosen font and ink counts.

.. figure:: /_static/img/published-frame-tk.png
   :alt: Native Tk window with a green wide CJK glyph, a bold A and the child's ACK k 30x8.

   The child acknowledged ``k`` after the resize to 30 columns and 8 rows.

Choose a CJK font
-----------------

Pass ``--font-file /path/to/font.ttc`` to select an installed font.
On WSLg the example also searches Windows Fonts. If the smoke check reports
that 界 measures zero pixels, use a Python build with an Xft-enabled Tk that
can draw the selected font.

The :doc:`object graph <object-graph>` traces the frame painted by the renderer.
