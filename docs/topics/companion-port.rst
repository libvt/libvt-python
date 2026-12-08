Run the JavaScript parser and screen
====================================

Feed two chunks
---------------

:download:`Download the runnable JavaScript example <../_build/examples/published-frame-esm.zip>`.
Extract the files into one directory. The consumer splits the UTF-8 bytes of
界 across two calls and asks for the cursor position after the bold A.

.. literalinclude:: ../../companions/read-screen.mjs
   :language: javascript

.. code-block:: console

   $ node read-screen.mjs
   界A
   widths 2, 0, 1
   reply 1b5b313b3452

界 occupies two columns. Its continuation has width zero. The cursor reply
contains the wire bytes for row 1, column 4.

Compare both engines
--------------------

The :download:`capabilities manifest <../../companions/capabilities.json>`
names the tested subset. From the source distribution root, run the
:download:`Python checker <../../companions/port.py>` with Node installed.

.. code-block:: console

   $ python companions/port.py
   $ node companions/port.mjs companions/fixtures/streamed-wide-reply.json

The :download:`streamed fixture <../../companions/fixtures/streamed-wide-reply.json>`
splits UTF-8 and a device query across feeds. The checker compares cells,
widths, bold columns, cursor and reply bytes during whole and fragmented
delivery. It also checks a deliberately wrong expectation.

The ESM API accepts ``Uint8Array`` in ``Terminal.feed`` and returns the
selected observations from ``result(widthCount)``. The manifest names the
supported controls and Unicode ranges. Compare :meth:`~libvt.terminal.Terminal.feed`
and :meth:`~libvt.terminal.Terminal.take_replies` in the Python reference.
