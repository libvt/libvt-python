Run the game tour and tmux sample
=================================

The examples ship in the source distribution. Each command operates on a
real program or a recorded set of observations.

Replay the game without a child
-------------------------------

.. code-block:: console

   $ python examples/last_beacon/tour.py --replay --chunk-size 1

The :download:`tour <../../examples/last_beacon/tour.py>` reads its
:download:`recording <../../examples/last_beacon/walkthrough.json>` one byte
at a time and checks physical boxes, style runs and cursor positions. To run
the :download:`game <../../examples/last_beacon/game.py>` on a native POSIX
PTY, use ``--record beacon.json``. The :doc:`checkpoint guide <checkpoints>`
covers the library's recording API.

Compare a pane with its attached client
---------------------------------------

.. code-block:: console

   $ python examples/tmux_screens.py --no-focus-on-click

The :download:`tmux sample <../../examples/tmux_screens.py>` compares a live
pane with a client in copy mode, resizes the pane and verifies the child's
click and key acknowledgements. Use ``--stale-origin`` to see the child report
a missed click. On a slow host ``--timeout 30`` gives each command or screen
wait 30 seconds. See :doc:`capturing a pane <tmux-pane>` for native source fidelity.
