Follow live tmux pane output
============================

:func:`~libvt.contrib.tmux.connect` attaches a control client to a named
session. :meth:`~libvt.contrib.tmux.ControlClient.watch_pane` follows the
current occupant of one pane in that session.

Wait for the application
------------------------

.. code-block:: python

   from libvt.contrib import tmux

   async def read_ready(socket: str, session: str, pane: str) -> str:
       async with tmux.connect(socket=socket, session=session) as server:
           watched = await server.watch_pane(pane)
           frame = await watched.wait_for("READY", timeout=30)
           return frame.text

The :download:`live tmux sample <../../examples/tmux_screens.py>` exercises a
private server, a pane in copy mode, resize, focus and the application's key
acknowledgement. Run it from the unpacked source distribution.

Recover after a resize or respawn
---------------------------------

A new geometry or PID starts a new pane epoch. When an existing subscriber
receives :exc:`~libvt.errors.ObservationGap`, read its baseline and subscribe
again. Establish the replacement application's ready prompt before sending a
key. Capture and resumption preserve a split control sequence at the boundary.

.. _tmux-bare-payload:

Read one payload
----------------

If a control client already split off the ``%output`` header, decode its
payload with :func:`~libvt.contrib.tmux.unescape_tmux_control_output`.

>>> from libvt.contrib import tmux
>>> tmux.unescape_tmux_control_output(rb"ready\015\012")
b'ready\r\n'

:meth:`~libvt.contrib.tmux.ControlParser.feed` accepts the whole record,
including fragments split inside an escape.

:doc:`Control-mode records </examples/tmux/tmux-control>` traces command
identities, output bytes and event order. Detaching the client leaves the
server running.
