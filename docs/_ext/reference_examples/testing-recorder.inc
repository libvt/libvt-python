.. example-for:: recorder/compositerecorder

Send one input stream to two bounded recorders with different retention needs.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.recorder import CompositeRecorder, FlightRecorder
   >>> brief, full = FlightRecorder(max_bytes=2), FlightRecorder(max_bytes=8)
   >>> term = Terminal(rows=1, cols=7, recorder=CompositeRecorder(brief, full))
   >>> term.feed(b"abcdef")
   >>> brief.tail(), full.tail(), brief.total_bytes
   (b'ef', b'abcdef', 6)

.. example-for:: recorder/find-flight-recorder

Find the first raw-byte recorder inside a nested composite, then use it to read a captured byte tail.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.recorder import CompositeRecorder, FlightRecorder, find_flight_recorder
   >>> sink = FlightRecorder(max_bytes=2)
   >>> term = Terminal(rows=1, cols=4, recorder=CompositeRecorder(sink, FlightRecorder()))
   >>> term.feed(b"XYZ")
   >>> find_flight_recorder(term.recorder) is sink, sink.tail()
   (True, b'YZ')

.. example-for:: recorder/flightrecorder

Count the complete wire stream while retaining a bounded tail. Previously returned bytes stay valid after the recorder is cleared.

.. doctest::

   >>> from libvt.recorder import FlightRecorder
   >>> raw = FlightRecorder(max_bytes=3)
   >>> raw.record(b"first")
   >>> raw.record(b"!")
   >>> saved = raw.tail()
   >>> raw.total_bytes, saved
   (6, b'st!')
   >>> raw.clear()
   >>> raw.total_bytes, raw.tail(), saved
   (0, b'', b'st!')

.. example-for:: recorder/format-flight-recorder

Inspect the parser phase and the captured wire prefix after a read stops halfway through a CSI.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.recorder import FlightRecorder, format_flight_recorder
   >>> term = Terminal(rows=1, cols=4, recorder=FlightRecorder(max_bytes=8))
   >>> term.feed(b"X\x1b[")
   >>> summary = format_flight_recorder(term)
   >>> "parser=CSI" in summary, "3/3B" in summary
   (True, True)

.. example-for:: recorder/terminalrecorder

Implement the feed and resize callbacks on an application-owned sink. Copy the memoryview while the feed callback owns it.

.. doctest::

   >>> from libvt import Terminal
   >>> class Log:
   ...     def on_feed(self, data):
   ...         print("input", data.tobytes())
   ...     def on_resize(self, rows, cols, reflow):
   ...         print("resize", rows, cols)
   >>> term = Terminal(rows=1, cols=4, recorder=Log())
   >>> term.feed(b"AB")
   input b'AB'
   >>> term.resize(rows=2, cols=5)
   resize 2 5

.. example-for:: testing/actual

Use one assertion for both a saved viewport and an independently cropped :class:`~libvt.frame.Region`.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=5)
   >>> term.feed(b"abc")
   >>> from libvt.testing import Actual, assert_screen
   >>> def check_title(target: Actual, expected: str) -> None:
   ...     assert_screen(target, expected)
   >>> check_title(term.frame, "abc")
   >>> check_title(term.frame[:, 1:3], "bc")

.. example-for:: testing/assert-box

Write the physical borders and the wrap marker explicitly. The rightmost W distinguishes an automatic wrap from a line break.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=3)
   >>> term.feed(b"abcd")
   >>> from libvt.testing import assert_box
   >>> assert_box(term, "┌───┐\n│abc│W\n│d  │\n└───┘")
   >>> term.frame.lines
   ('abc', 'd')

.. example-for:: testing/assert-screen

Check physical rows and cursor position together, including the second column occupied by a wide character.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=5)
   >>> term.feed_text("界\r\nOK")
   >>> from libvt.testing import assert_screen
   >>> assert_screen(term, ["界", "OK"], cursor=(1, 2))
   >>> term.frame[0, 0].width
   2

.. example-for:: testing/cursorexpectation

Use a specific cursor position when the caret matters, or ellipsis to check only the text. Both refer to the same publication.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=5)
   >>> term.feed(b"OK")
   >>> from libvt.testing import CursorExpectation, assert_screen
   >>> caret: CursorExpectation = (0, 2)
   >>> assert_screen(term, "OK", cursor=caret)
   >>> assert_screen(term, "OK", cursor=...)

.. example-for:: testing/diff

Keep a saved publication and look for the two changed visual lines in the unified diff after repainting.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=3)
   >>> term.feed(b"AX")
   >>> from libvt.testing import diff
   >>> before = term.frame
   >>> term.feed(b"\rAB")
   >>> [line for line in diff(before, term).splitlines() if line.startswith(("-│", "+│"))]
   ['-│AX │', '+│AB │']

.. example-for:: testing/format-flight-recorder

Include recent input from a bounded recorder when reporting a screen assertion failure. Search the diagnostic for the SGR action that preceded the cell.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.recorder import FlightRecorder
   >>> from libvt.testing import format_flight_recorder
   >>> term = Terminal(rows=1, cols=4, recorder=FlightRecorder())
   >>> term.feed(b"\x1b[1mX")
   >>> report = format_flight_recorder(term)
   >>> "SGR" in report, term.frame[0, 0].style.bold
   (True, True)

.. example-for:: testing/format-screen-box

Generate a display-column box to paste into :func:`assert_box`. The narrow A and wide ideograph fill the complete interior.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=3)
   >>> term.feed_text("A界")
   >>> from libvt.testing import format_screen_box
   >>> print(format_screen_box(term))
   ┌───┐
   │A界│
   └───┘

.. example-for:: testing/format-vt-diff-lines

Show the exact half-open physical range for one changed cell between two serialized publications.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=3)
   >>> term.feed(b"AX")
   >>> from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot
   >>> baseline = serialize_vt_snapshot(term)
   >>> term.feed(b"\rAB")
   >>> lines = format_vt_diff_lines(serialize_vt_snapshot(term), baseline)
   >>> lines[0]
   "row 0 cols 1..2: 'X' -> 'B'"

.. example-for:: testing/golden

Mask a changing number with a regular expression while retaining its two physical columns in the expected screen.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"pid=42")
   >>> import re
   >>> from libvt.testing import golden
   >>> presentation = golden(term, mask=[re.compile(r"\d+")]).serialize()
   >>> "42" in presentation, "pid=" in presentation
   (False, True)

.. example-for:: testing/golden-record

Save a presentation before the guest repaints. Serializing the :class:`Golden` again reproduces the original physical row.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"old")
   >>> from libvt.testing import golden
   >>> saved = golden(term)
   >>> term.feed(b"\rnew")
   >>> "│old │" in saved.serialize(), "│new │" in golden(term).serialize()
   (True, True)

.. example-for:: testing/path-mask

Deprecated: pass the path itself to ``golden(mask=[path])`` or ``scrubbers=[(path, "<TMP>")]``. The pattern below matches only the selected filesystem spelling, and regex punctuation inside the path stays literal.

.. doctest::

   >>> from libvt.testing import path_mask
   >>> rule = path_mask("/work/a.b")
   >>> bool(rule.search("file=/work/a.b")), bool(rule.search("file=/work/axb"))
   (True, False)

.. example-for:: testing/serialize-vt-snapshot

Capture a colored row for a text snapshot. Requesting the style-free presentation still preserves the physical cell grid.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"\x1b[1mOK")
   >>> from libvt.testing import serialize_vt_snapshot
   >>> rich = serialize_vt_snapshot(term)
   >>> plain = serialize_vt_snapshot(term, include_styles=False)
   >>> "│OK  │" in plain, "bold" in rich, "bold" in plain
   (True, True, False)

.. example-for:: testing/vt-screen

Select a half-open region for an assertion, then serialize only its two middle columns.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"ABCD")
   >>> from libvt.testing import serialize_vt_snapshot, vt_screen
   >>> selected = vt_screen(term.frame, region=(0, 1, 1, 3))
   >>> "│BC│" in serialize_vt_snapshot(selected)
   True

.. example-for:: testing/vtscreenview

Bind a scrubber to a saved frame. The prepared presentation is independent of a later repaint.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"pid=42")
   >>> from libvt.testing import serialize_vt_snapshot, vt_screen
   >>> prepared = vt_screen(term.frame, scrubbers=[(r"\d+", "NN")])
   >>> term.feed(b"\rnew")
   >>> "pid=NN" in serialize_vt_snapshot(prepared), prepared.target.text
   (True, 'pid=42')

.. example-for:: syrupy/get-vt-snapshot-extension

Resolve the installed Syrupy adapter, then serialize a real publication through the returned extension class.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"OK")
   >>> from libvt.contrib.syrupy import get_vt_snapshot_extension
   >>> extension = get_vt_snapshot_extension()()
   >>> "│OK  │" in extension.serialize(term.frame)
   True
.. example-for:: testing/scriptedtransport

Read a device reply while a synthetic guest stays alive. Its direct exit and
final output arrive independently.

.. doctest::

   >>> from libvt.testing import ScriptedTransport
   >>> peer = ScriptedTransport()
   >>> with peer.open(rows=2, cols=8) as child:
   ...     peer.feed(b"OK\x1b[6n")
   ...     reply = peer.take_input(6)
   ...     peer.exit(7)
   ...     status = child.wait_exit(timeout=2)
   ...     peer.feed(b"\r\nlast")
   ...     peer.finish()
   ...     lines = child.wait_eof(timeout=2).lines
   >>> reply, status, lines
   (b'\x1b[1;3R', 7, ('OK', 'last'))
