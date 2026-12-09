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
splits UTF-8 and a device query across feeds. The checker compares physical line text, first-row widths and bold columns,
cursor position and reply bytes across whole and fragmented feeds. It also
rejects deliberate cursor and style mismatches.

The :download:`erase fixture <../../companions/fixtures/erase-unwritten-gap.json>`
leaves two different lines. Erasing a letter after a cursor skip exposes
an empty line. Erasing the same letter after three typed spaces preserves
those spaces. The :download:`wide wrap fixture <../../companions/fixtures/erase-wrapped-head.json>`
checks that erasing the glyph also retires the spacer on the preceding row.
The result exposes written extent through line text. Cell-level written
flags, hyperlinks and soft-wrap flags lie outside this wire format.

The ESM API accepts ``Uint8Array`` in ``Terminal.feed`` and returns the
selected observations from ``result(widthCount)``. The manifest names the
supported controls and Unicode ranges. Compare :meth:`~libvt.terminal.Terminal.feed`
and :meth:`~libvt.terminal.Terminal.take_replies` in the Python reference.
