Terminal objects and their owners
=================================

Start with :class:`~libvt.terminal.Terminal` for recorded bytes or
:class:`~libvt.session.Process` for an interactive child. The terminal publishes an
immutable :class:`~libvt.frame.Frame`. A process exposes its terminal’s latest
publication. Select any object in the diagrams to open its
Python signature or working companion.

From bytes to a cell
--------------------

:meth:`~libvt.terminal.Terminal.feed` updates the emulator.
Read :attr:`~libvt.terminal.Terminal.frame` to inspect its latest publication.
With one integer index a frame returns a row. Index that row by display
column to read a cell and its :class:`~libvt.style.Style`.

.. container:: vt-object-graph
   :name: read-a-frame

   * :class:`~libvt.terminal.Terminal`
   * :class:`~libvt.frame.Frame`
   * :class:`~libvt.frame.Row`
   * :class:`~libvt.frame.Cell`

>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"OK")
>>> row = term.frame[0]
>>> row[1].text
'K'

Who owns I/O, parsing and observation?
--------------------------------------

:func:`spawn <libvt.session.spawn>` opens a process. Its driver feeds ordered child
output to the terminal and writes generated replies back to the transport.
:func:`aio.spawn <libvt.aio.spawn>` wraps that owner for asyncio. A standalone terminal
collects the same reply bytes in :meth:`~libvt.terminal.Terminal.take_replies`.

.. container:: vt-object-graph
   :name: runtime-owners

   * :class:`~libvt.aio.AsyncProcess`
   * :class:`~libvt.session.Process`
   * :class:`~libvt.terminal.Terminal`
   * :class:`~libvt.parser.Parser`
   * :class:`~libvt.frame.Frame`
   * :class:`~libvt.observation.Observer`
   * :class:`~libvt.observation.View`

During a synchronized repaint :meth:`~libvt.terminal.Terminal.working_frame`
can read the incomplete paint. Publication queues a complete frame for a
registered :meth:`~libvt.terminal.Terminal.observe` reader. A bounded reader
that loses continuity raises :exc:`~libvt.errors.ObservationGap`.
:meth:`~libvt.terminal.Terminal.open_view` keeps a separate scroll position.
The :doc:`transient repaint example <session-waits>` catches a frame that the
next repaint replaces.

What belongs in each layer?
---------------------------

.. container:: vt-object-graph
   :name: integration-layers

   * :doc:`Tk window <companion-gui>`
   * :class:`~libvt.frame.Frame`
   * :doc:`Pane host <companion-mux>`
   * :class:`~libvt.session.Process`
   * :doc:`C scanner <companion-scanner>`
   * :class:`~libvt.parser.Parser`

* The :doc:`Tk window <companion-gui>` paints cells from a frame and sends
  measured geometry to :meth:`~libvt.session.Process.resize`.
* The :doc:`two-pane host <companion-mux>` keeps a process per pane and sends
  input to the selected child. :func:`~libvt.contrib.tmux.compose` combines
  their retained frames for display.
* The :doc:`native speedup <companion-scanner>` uses
  :func:`~libvt.contrib.accelerator.select` to replace one parser's printable-run
  scan. Python still dispatches controls and owns mutable terminal state.
* :mod:`libvt.contrib.pytest` supplies isolated test owners.
  :mod:`libvt.contrib.syrupy` stores their frames in Amber. See the
  :doc:`optional integrations guide <integrations>` for installation and plugin loading.
