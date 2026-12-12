"""Executable reference examples displayed beside their owning member."""

from __future__ import annotations

from pathlib import Path

MEMBER_EXAMPLES = {
    "Observer.initial": """
Subscribe with :meth:`~libvt.terminal.Terminal.observe`. The starting frame is
available immediately. Advancing the iterator updates :attr:`Observer.last`.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"ready")
   >>> with term.observe() as seen:
   ...     term.feed(b"!")
   ...     print(seen.initial.text, next(seen).text, seen.last.text)
   ready ready! ready!
""",
    "Observer.wait_for": """
If a bounded reader falls behind, :exc:`~libvt.errors.ObservationGap` carries
its last delivered revision and a recovery frame. Register a new observer to
follow subsequent output. Its :attr:`Observer.initial` can already be newer
than the gap baseline if more output arrived.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import ObservationGap
   >>> term = Terminal(rows=1, cols=4)
   >>> with term.observe(capacity=1) as seen:
   ...     term.feed(b"A")
   ...     term.feed(b"B")
   ...     try:
   ...         seen.wait_for("A", timeout=0)
   ...     except ObservationGap as gap:
   ...         print(gap.last_revision == seen.initial.revision, gap.baseline.text)
   True AB
   >>> with term.observe() as fresh:
   ...     term.feed(b"C")
   ...     print(fresh.initial.text, fresh.wait_for("ABC", timeout=0).text)
   AB ABC
""",
    "Observer.wait_for_appearance": r"""
A slower subscriber can still see a flash after another reader has consumed
it and the screen has changed. Each :meth:`~libvt.terminal.Terminal.feed`
below ends with a published frame.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"idle")
   >>> with term.observe() as fast, term.observe() as slow:
   ...     term.feed(b"\rflash")
   ...     first = fast.wait_for_appearance("flash", timeout=0)
   ...     term.feed(b"\ridle\x1b[K")
   ...     later = slow.wait_for_appearance("flash", timeout=0)
   >>> first is later, later.text, term.frame.text
   (True, 'flash', 'idle')
""",
    "Frame.at_abs": r"""
Writing a third line on a two-row terminal moves the first into
:attr:`Frame.history`. Absolute row 0 and viewport index 0 now refer to
different rows. :meth:`Frame.viewport_row` returns the visible index or
``None`` for an offscreen row.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=8)
   >>> term.feed(b"one\r\ntwo\r\nthree")
   >>> frame = term.frame
   >>> frame.at_abs(0).text, frame[0].text
   ('one', 'two')
   >>> frame.viewport_row(0), frame.viewport_row(1), frame.scrolled_total
   (None, 0, 1)
   >>> frame.at_abs(3)
   Traceback (most recent call last):
   ...
   IndexError: absolute row 3 is outside the retained rows
""",
    "Frame.viewport": r"""
Draw a saved viewport one row into history, or use :attr:`Frame.retained`
to read every captured row in order. A large offset stops at the oldest
retained row. The original publication keeps its visible lines.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=8)
   >>> term.feed(b"red\r\ngreen\r\nblue")
   >>> frame = term.frame
   >>> frame.viewport(1).lines, frame.lines
   (('red', 'green'), ('green', 'blue'))
   >>> frame.viewport(999).lines == frame.viewport(1).lines
   True
   >>> frame.retained.lines
   ('red', 'green', 'blue')
""",
    "View.scroll": r"""
A scrolled view keeps its position as new lines arrive. Call :meth:`View.follow`
to return to the newest output.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=8)
   >>> term.feed(b"one\r\ntwo\r\nthree")
   >>> view = term.open_view()
   >>> view.scroll(1)
   >>> term.feed(b"\r\nfour")
   >>> view.frame.lines, term.frame.lines
   (('one', 'two'), ('three', 'four'))
   >>> view.follow()
   >>> view.frame.lines
   ('three', 'four')
""",
    "Terminal.working_frame": r"""
During a synchronized update the guest may already have drawn text missing
from :attr:`Terminal.frame`. Read the working screen explicitly to inspect it.
Ending the update publishes the completed result to observers.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"old")
   >>> term.feed(b"\x1b[?2026h\rnew")
   >>> term.frame.text, term.working_frame().text
   ('old', 'new')
   >>> term.feed(b"\x1b[?2026l")
   >>> term.frame.text
   'new'
""",
    "Terminal.take_replies": r"""
Feed a cursor-position query across reads. The guest receives a one-based
row and column after the final byte completes the query. Each call to
:meth:`Terminal.take_replies` drains the pending bytes once. See the
:doc:`split input recipe </examples/parsing-styling/parser-chunking>`.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=6)
   >>> term.feed(b"ab\r\nx\x1b[6")
   >>> term.parser_state, term.take_replies()
   ('csi', b'')
   >>> term.feed(b"n")
   >>> term.take_replies(), term.take_replies()
   (b'\x1b[2;2R', b'')
""",
    "AsyncTerminalStream.pump_once": r"""
Supply an asyncio reader and process one read at a time. A true result means
bytes arrived. At EOF, the completed :attr:`AsyncTerminalStream.frame`
remains available. The :doc:`attached streams guide </topics/attached-streams>`
also continues a partially parsed terminal.

.. doctest::

   >>> import asyncio
   >>> from libvt.aio import AsyncTerminalStream
   >>> async def read_status():
   ...     reader = asyncio.StreamReader()
   ...     stream = AsyncTerminalStream(reader, rows=1, cols=8)
   ...     reader.feed_data(b"CHECK")
   ...     reader.feed_eof()
   ...     try:
   ...         first = await stream.pump_once()
   ...         last = await stream.pump_once()
   ...         return first, last, stream.eof, stream.frame.text
   ...     finally:
   ...         await stream.aclose()
   >>> asyncio.run(read_status())
   (True, False, True, 'CHECK')
""",
}


PAGE_EXAMPLES = {
    "syrupy/vtsnapshotextension": """
.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.contrib.syrupy import VtSnapshotExtension
   >>> terminal = Terminal(rows=1, cols=6)
   >>> terminal.feed(b"ready")
   >>> amber = VtSnapshotExtension()
   >>> amber.serialize(terminal).startswith("size=6x1 ")
   True
   >>> amber.serialize(terminal.frame).splitlines()[0]
   'libvt-frame 2 1x6'
""",
    "frames/compare-frames": r"""
Compare two publications against the first frame's revision. Both paints
return the cursor to column zero, so :attr:`Changes.spans` isolates the
single changed cell. Apply a delta to a renderer in the
:doc:`redraw recipe </examples/terminal-basics/incremental-deltas>`.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.frame import changes
   >>> term = Terminal(rows=1, cols=5)
   >>> term.feed(b"AXC\r")
   >>> before = term.frame
   >>> term.feed(b"\x1b[2GB\r")
   >>> update = changes(before, term.frame, before.revision)
   >>> before.text, update.frame.text, update.full_repaint
   ('AXC', 'ABC', False)
   >>> [(span.row, span.start, span.stop) for span in update.spans]
   [(0, 1, 2)]
""",
}


def load_page_examples() -> dict[str, str]:
    """Read task examples from the packaged reStructuredText fragments."""
    examples = {
        route: "\n\n" + source.strip() + "\n\n"
        for route, source in PAGE_EXAMPLES.items()
    }
    directory = Path(__file__).with_name("reference_examples")
    for path in sorted(directory.glob("*.inc")):
        for section in path.read_text(encoding="utf-8").split(".. example-for:: ")[1:]:
            route, source = section.split("\n", 1)
            if route in examples or not source.strip():
                msg = f"{path}: duplicate or empty API example for {route!r}"
                raise ValueError(msg)
            examples[route] = "\n\n" + source.strip() + "\n\n"
    return examples
