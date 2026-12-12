Drive two child panes
=====================

:download:`Read mux.py <../../companions/mux.py>`. Each POSIX child has its
own :class:`~libvt.session.Process`, frame and device-reply queue.

Run the focus check
-------------------

.. code-block:: console

   $ python companions/mux.py
   $ python companions/mux.py --interactive

The smoke check reads each child's cursor-position query, paints their
frames with a divider, then moves focus and sends one character of committed
text. Each child's ACK appears in its own pane. See :meth:`~libvt.session.Process.send_text` for input and
:doc:`tmux composition <tmux-window>` for native pane captures.

.. code-block:: text

   left CPR 1b5b323b3352       │right CPR 1b5b333b3552
   READY                       │READY
   left ACK a                  │right ACK b
                               │
   left ACK ~                  │

The last command widens the left child to 31 columns while its slot stays
28 columns wide. The child writes a blue wide glyph in columns 28–29 and
moves its cursor to column 31. The compositor crops each source with
:meth:`~libvt.surface.Surface.blit`. Its last visible cell keeps the blue
background beside the divider. Only the focused child's in-slot cursor is
eligible for display, so the final frame hides the cursor.

:func:`~libvt.surface.diff_vt` paints each composition against the last
frame the display accepted. :doc:`Replay a clipped pane </api/surface>`
demonstrates the receiver.

The :doc:`object graph <object-graph>` shows how each process delivers output and replies.
