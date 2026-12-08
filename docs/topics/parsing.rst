Decode an ordered byte stream
=============================

:class:`~libvt.parser.Parser` keeps the grammar and text decoder between
calls. The :doc:`chunked parser recipe </examples/parsing-styling/parser-chunking>`
shows the actions emitted as each fragment arrives.

Inspect a split control
-----------------------

>>> from libvt.parser import Parser
>>> parser = Parser()
>>> parser.feed(b"\x1b[2;")
[]
>>> parser.phase.name, parser.at_ground_state
('CSI_PARAM', False)
>>> action, = parser.feed(b"3H")
>>> action.final, parser.at_ground_state
('H', True)

Read :attr:`~libvt.parser.Parser.phase` for the detailed grammar stage.
:attr:`~libvt.parser.Parser.state` gives its coarse control state.
:attr:`~libvt.parser.Parser.at_ground_state` also checks the text decoder.
When feeding an emulator, read :attr:`~libvt.terminal.Terminal.at_ground_state`.
A permitted :class:`~libvt.events.Passthrough` completes the outer envelope.
If you feed its bytes to another terminal, that terminal tracks its own prefix.

Choose a receiver
-----------------

.. list-table::
   :header-rows: 1

   * - Interface
     - Use it for
   * - :meth:`~libvt.parser.Parser.feed`
     - Retain typed actions and read grouped CSI parameters.
   * - :meth:`~libvt.parser.Parser.feed_to`
     - Dispatch the typed fields to an :class:`~libvt.parser.ActionSink`.
   * - :meth:`~libvt.parser.Parser.feed_wire_to`
     - Receive numeric selectors, primitive byte fields and bounded :class:`~libvt.parser.WireParams`.
   * - :func:`~libvt.codec.explain`
     - Read control mnemonics and wire byte offsets from a complete trace.

:attr:`~libvt.parser.Parser.utf8_pending` reports a partial UTF-8 scalar.
:meth:`~libvt.parser.Parser.set_encoding` keeps that prefix when the encoding
is unchanged. A primitive receiver gets one ``on_overflow(kind, limit)``
for an oversized string and can observe the next interrupting control.
