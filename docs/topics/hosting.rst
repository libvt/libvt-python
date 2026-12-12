Drive a terminal application
============================

:func:`~libvt.session.run` runs a child to completion. Use
:func:`~libvt.session.spawn` when your next input depends on what it draws.

>>> import sys
>>> from libvt import run
>>> child = run([sys.executable, "-c", "print('READY')"], rows=3, cols=12, timeout=30)
>>> child.returncode, "READY" in child.frame.lines
(0, True)

Choose a transport
------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Drive a native child
      :link: native-child
      :link-type: doc

      Wait for a prompt, deliver input and collect its reply.

   .. grid-item-card:: Attach asyncio streams
      :link: attached-streams
      :link-type: doc

      Observe incoming bytes and decide who closes the writer.

   .. grid-item-card:: Wait for a repaint
      :link: session-waits
      :link-type: doc

      Catch short-lived output or inspect a timeout.

Reading native captures
-----------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Capture an addressed tmux pane
      :link: tmux-pane
      :link-type: doc

      Distinguish sampled cells from missing cursor or mode evidence.

   .. grid-item-card:: Follow live pane output
      :link: tmux-watch
      :link-type: doc

      Attach a watcher, then handle resize or respawn.

Composing a tmux window
-----------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Compose a tmux window
      :link: tmux-window
      :link-type: doc

      Combine independent captures and paint their pane dividers.

   .. grid-item-card:: Drive two child panes
      :link: companion-mux
      :link-type: doc

      Route input to two applications in a Python host.

.. toctree::
   :hidden:

   native-child
   attached-streams
   session-waits
   tmux-pane
   tmux-watch
   tmux-window

Choose what the guest can query
--------------------------------

A default terminal answers device queries from its own state. Interactive
programs can ask for the cursor position and the colors of the configured
theme. Treat a theme supplied by your application as visible to the guest.
Clipboard access, title reports and passthrough require permission.

>>> from libvt import Config, Policy, Terminal
>>> term = Terminal()
>>> term.feed(b"\x1b[6n\x1b]52;c;?\x07\x1b[21t")
>>> term.take_replies()
b'\x1b[1;1R'

Use ``Policy(allow_color_queries=False)`` to suppress direct color queries.
A guest that subscribes to color-scheme changes can still receive those
notifications. For a passive reader, silence all emulator replies.

>>> from libvt import Config, Policy, Terminal
>>> reader = Terminal(config=Config(policy=Policy(emit_replies=False)))
>>> reader.feed(b"\x1b[6n\x1b]10;?\x07")
>>> reader.take_replies()
b''

Use ``Policy(strict=True)`` to turn a diagnostic for an unrecognized
control into :exc:`~libvt.errors.ProtocolError`. A known request can be
denied without raising. Checksum reports receive no reply. A PTY event
queue that cannot retain a clipboard request declines it so the next
request can reach the host.
