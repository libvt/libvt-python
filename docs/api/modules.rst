Python modules
==============

See :doc:`module-paths` for the grid, the tmux capture modules and older import
paths. The :doc:`public API policy </project/public-api>` explains which names
a caller can rely on.

Read and emulate a terminal
---------------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Frames and cells
      :link: frames
      :link-type: doc

      Read immutable rows, geometry, cursor and history.

   .. grid-item-card:: Compose panes
      :link: surface
      :link-type: doc

      Send a clipped frame to a display and repaint a changed pane.

   .. grid-item-card:: Terminal emulation
      :link: terminal/index
      :link-type: doc

      Feed bytes and control publication.

   .. grid-item-card:: Observe publications
      :link: observation/index
      :link-type: doc

      Follow a bounded stream and anchor a scrollback view.

   .. grid-item-card:: Styles and colors
      :link: style/index
      :link-type: doc

      Resolve SGR, hyperlinks and the saved palette.

   .. grid-item-card:: Graphics placements
      :link: graphics/index
      :link-type: doc

      Locate image footprints and clipped cells.

   .. grid-item-card:: Unicode
      :link: unicode/index
      :link-type: doc

      Segment text and measure display columns.

Interpret guest protocols
-------------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Streaming parser
      :link: parser/index
      :link-type: doc

      Receive typed actions or primitive wire callbacks.

   .. grid-item-card:: Trace explanation
      :link: codec/index
      :link-type: doc

      Disassemble captured control sequences.

   .. grid-item-card:: Terminal events
      :link: events/index
      :link-type: doc

      Receive notifications, requests and display changes.

   .. grid-item-card:: Keyboard and mouse
      :link: input/index
      :link-type: doc

      Encode input using live terminal modes.

   .. grid-item-card:: Mode numbers
      :link: modes/index
      :link-type: doc

      Interpret DEC and ANSI mode reports.

   .. grid-item-card:: Rex status
      :link: status/index
      :link-type: doc

      Inspect reported applications, progress and blocked tasks.

   .. grid-item-card:: Reported directories
      :link: host/index
      :link-type: doc

      Interpret a guest path using local host rules.

Drive a process or multiplexer
------------------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Synchronous sessions
      :link: session/index
      :link-type: doc

      Launch a child, deliver input and collect output.

   .. grid-item-card:: Async processes and streams
      :link: aio/index
      :link-type: doc

      Attach readers and writers or start a native process.

   .. grid-item-card:: Native backends
      :link: backends/index
      :link-type: doc

      Select and probe a PTY or ConPTY.

   .. grid-item-card:: tmux panes and windows
      :link: tmux/index
      :link-type: doc

      Capture, compose and follow addressed panes.

Test, record and configure
--------------------------

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Screen assertions
      :link: testing/index
      :link-type: doc

      Check physical cells and produce visual differences.

   .. grid-item-card:: pytest fixtures
      :link: pytest-plugin/index
      :link-type: doc

      Give tests their own terminal, process or recorder.

   .. grid-item-card:: Syrupy
      :link: syrupy/index
      :link-type: doc

      Persist a normalized terminal in an Amber snapshot.

   .. grid-item-card:: Checkpoints and replay
      :link: recording/index
      :link-type: doc

      Restore an emulator or replay through a named mark.

   .. grid-item-card:: Flight recorder
      :link: recorder/index
      :link-type: doc

      Keep a bounded diagnostic tail.

   .. grid-item-card:: Configuration
      :link: config/index
      :link-type: doc

      Set personality, policy, limits and the starting theme.

   .. grid-item-card:: Guest profiles
      :link: profiles/index
      :link-type: doc

      Select a named terminal personality.

   .. grid-item-card:: Exceptions
      :link: errors/index
      :link-type: doc

      Inspect parser, observation and transport failures.

   .. grid-item-card:: Optional scanner
      :link: accelerator/index
      :link-type: doc

      Use the native engine or select a printable-run accelerator.

.. toctree::
   :hidden:

   terminal/index
   observation/index
   style/index
   graphics/index
   unicode/index
   parser/index
   codec/index
   events/index
   input/index
   modes/index
   status/index
   host/index
   session/index
   aio/index
   backends/index
   tmux/index
   testing/index
   pytest-plugin/index
   syrupy/index
   recording/index
   recorder/index
   config/index
   profiles/index
   errors/index
   accelerator/index
   module-paths
