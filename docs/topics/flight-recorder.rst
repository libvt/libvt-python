Record recent terminal bytes
============================

Attach a :class:`~libvt.recorder.FlightRecorder` when a test needs a bounded
wire tail. The :doc:`recorder recipe </examples/testing/recorder-replay>`
shows the saved bytes beside the resulting display.

Keep four bytes
---------------

>>> from libvt import Terminal
>>> from libvt.recorder import FlightRecorder
>>> recorder = FlightRecorder(max_bytes=4)
>>> term = Terminal(recorder=recorder)
>>> term.feed(b"prompt")
>>> recorder.total_bytes, recorder.tail()
(6, b'ompt')

:meth:`~libvt.terminal.Terminal.feed_until` records only its consumed prefix.
:class:`~libvt.recorder.CompositeRecorder` sends a normalized span to each
sink in order. Use a :doc:`checkpoint or recording <checkpoints>` to resume
the parser and subsequent writes after a resize.
