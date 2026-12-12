Check text, cells and wraps
===========================

:func:`~libvt.testing.assert_screen` checks what was written.
:func:`~libvt.testing.assert_box` also checks physical width and wrap markers.
The :doc:`boxed assertion recipe </examples/testing/assert-screen-box>`
shows the expected box beside the screen.

Assert a wrapped row
--------------------

>>> from libvt import Terminal
>>> from libvt.testing import assert_box
>>> term = Terminal(rows=2, cols=3)
>>> term.feed(b"abcd")
>>> assert_box(term.frame, "┌───┐\n│abc│W\n│d  │\n└───┘", cursor=(1, 1))

``W`` marks a soft-wrapped row. A wide glyph in the interior occupies two
columns. Borders drawn by the application remain ordinary interior cells.

Read the first difference
-------------------------

* :exc:`~libvt.errors.ScreenMismatch` identifies the physical row, column and complete glyph. A written space differs from unwritten padding.
* An invalid expected box raises ``ValueError`` for its border or width.
* :func:`~libvt.testing.format_screen_box` renders a retained frame, including its wrap markers.
* :func:`~libvt.testing.golden` also captures styles and hyperlinks. Its mask preserves the display width of each matched glyph.
