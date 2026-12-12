Capture an addressed tmux pane
==============================

:func:`~libvt.contrib.tmux.decode_capture` imports a saved pane without a
running server. For a native pane, build a :func:`~libvt.contrib.tmux.capture_pane`
command and parse its complete stdout.

Recover a styled trailing cell
------------------------------

>>> from libvt.contrib import tmux
>>> pane = tmux.decode_capture(
...     ["- X"], rows=1, cols=2, flagged=True, trim_trailing=True,
...     untrimmed_capture=["- X\x1b[41m "])
>>> pane.frame.text, pane.frame[0, 1].written, pane.fidelity.exact_cells
('X', False, True)

The trimmed sample establishes written text. The untrimmed sample supplies
the background in the final column. Set ``flagged=True`` only for native row
flags. A literal flag letter in an unflagged capture remains text.

Read the available evidence
---------------------------

.. list-table::
   :header-rows: 1

   * - Input
     - What the capture can establish
   * - Both cursor coordinates
     - The cursor position. A partial pair leaves ``cursor=None``.
   * - A recognized ``pane_key_mode``
     - ``metadata["modify_other_keys"]`` holds the reported level (0, 1 or 2).
       An unknown level appears in ``fidelity.unavailable``. The passive frame
       still has no complete input state.
   * - A sampled mode flag
     - ``0`` reports off and ``1`` reports on. A missing, negative or
       unrecognized value leaves the flag unavailable unless a complete DEC
       private-mode inventory supplies it. ANSI insert mode requires ``insert_flag``.
   * - Row flags or matching joined lines
     - Soft wraps. Ambiguity appears in :attr:`~libvt.frame.Frame.fidelity`.
   * - Saved primary sample and history
     - The primary viewport and its retained history while the active pane is alternate.
   * - Matching generation before and after capture
     - The samples describe a single generation.

>>> from libvt.contrib import tmux
>>> auto = tmux.decode_capture("A", rows=1, cols=3)
>>> off = tmux.decode_capture("A", rows=1, cols=3, metadata={"wrap_flag": False})
>>> 7 in auto.frame.modes, "wrap_flag" in auto.fidelity.unavailable
(False, True)
>>> 7 in off.frame.modes, "wrap_flag" in off.fidelity.unavailable
(False, False)

The legacy boxed header spells unknown autowrap ``?DECAWM`` and known
disabled autowrap ``!DECAWM``.

Inspect :class:`~libvt.contrib.tmux.PaneCapture` for flags and metadata.
The :doc:`tmux profile recipe </examples/tmux/tmux-profile>` configures the inner guest.

Compare a window with its client
--------------------------------

:func:`~libvt.contrib.tmux.list_window` asks tmux to resolve theme colors for
the attached client. Run it again after changing the client or its theme.
:func:`~libvt.contrib.tmux.capture_window` keeps each pane's OSC 8 link IDs.
An attached client can number the same links differently. Compare the link
targets and the displayed cells. A client can paint literal spaces to clear
unused columns even when the captured pane has no text in those columns.
