Test a terminal screen
======================

:func:`~libvt.testing.assert_screen` compares physical rows.
Use :func:`~libvt.testing.assert_box` for cursor and display-column layout.

>>> from libvt import Terminal
>>> from libvt.testing import assert_screen
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"ready\r\nOK")
>>> assert_screen(term.frame, ["ready", "OK"], cursor=(1, 2))

Choose the evidence your test needs
-----------------------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Check text, cells and wraps
      :link: screen-assertions
      :link-type: doc

      Locate the first different glyph or written space.

   .. grid-item-card:: Store a visual snapshot
      :link: visual-snapshots
      :link-type: doc

      Compare styles or scrub a path in Amber.

   .. grid-item-card:: Drive a full-screen program
      :link: full-screen-programs
      :link-type: doc

      Run readline, curses or fzf in a test and wait for each screen.

   .. grid-item-card:: Replay a failed test
      :link: failure-replay
      :link-type: doc

      Recover what the assertion saw before teardown.

   .. grid-item-card:: Save a checkpoint or recording
      :link: checkpoints
      :link-type: doc

      Resume unfinished input or replay through a named mark.

Examples in the source distribution
-----------------------------------

The :doc:`game tour and tmux sample <example-programs>` run real programs.
The :doc:`pytest fixture recipe </examples/testing/pytest-fixtures>` creates a
fresh terminal and a recorder for each test.

.. toctree::
   :hidden:

   screen-assertions
   visual-snapshots
   full-screen-programs
   failure-replay
   checkpoints
   checkpoint-format
   example-programs
