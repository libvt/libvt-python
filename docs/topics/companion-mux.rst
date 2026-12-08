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
frames with a divider, then moves focus and sends one character of committed text. The selected
child's ACK appears in its own pane. The neighboring pane keeps its
display. See :meth:`~libvt.session.Process.send_text` for input and
:doc:`tmux composition <tmux-window>` for native pane captures.

.. code-block:: text

   left CPR 1b5b323b3352       │right CPR 1b5b333b3552
   READY                       │READY
   left ACK a                  │right ACK b

The two CPR values are the children’s cursor-position replies in hex.
The last row records the keys each child received.

The :doc:`object graph <object-graph>` shows how each process delivers output and replies.
