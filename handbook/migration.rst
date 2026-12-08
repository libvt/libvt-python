Migration notes
===============

Replace the mutable screen and separately obtained snapshot with
``term.frame``. Read ``term.working_frame()`` when a test deliberately needs
unfinished synchronized output. Retain a row or region to hold that
observation. Use ``open_view()`` for a viewport that follows the source.

Replace direct mutation or lookup on the live grid with feeding output bytes
and inspecting the resulting frame. For a live process call ``send`` for raw
input bytes, ``send_event`` for logical input and ``send_line`` for a command.
``spawn`` owns one native child. ``aio.attach`` borrows an existing reader or
reader and writer.

Use typed events through ``on_event`` and drain device replies through
``take_replies``. A renderer tracks its own last successful revision.
``changes_since`` supplies endpoint damage. A waiter that needs every
publication opens a bounded observer before the action.

Use ``golden`` with the Syrupy fixture for durable visual comparisons.
``assert_box`` checks a literal display-column layout. A ``Checkpoint``
continues exact emulator state on another instance and a ``Recording``
reconstructs an ordered interaction through a named mark.
