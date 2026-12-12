Replay a failed pytest assertion
================================

The :download:`failing prompt example <../../examples/replay_prompt.py>`
writes a space beyond the expected prompt. Run these commands from the
unpacked source distribution with the pytest extra installed.

Save and reopen the mismatch
----------------------------

.. code-block:: console

   $ python -m pytest --vt-replay-dir=failure examples/replay_prompt.py
   $ python -m libvt replay PATH

Pytest exits with status 1 and prints the path to a ``.vtr`` recording.
Use that path for ``PATH``. Replay writes the recorded row to stdout and
the original mismatch to stderr. It exits with status 0 when it reproduces
the captured display. The space after ``X`` is the cell that failed the assertion.

When a test using :fixture:`vt_terminal`, :fixture:`vt_factory` or
:fixture:`vt_spawn` fails, the recording can also retain an ordinary
assertion or exception message. Replay prints up to 2,048 characters of
the diagnostic. For a wait, the message names the awaited text or
predicate, the timeout in seconds when known, and the first rows with
text. Replay shows the frame the wait saw, even if a ``finally`` block
clears it later. Inspect :attr:`~libvt.errors.WaitTimeout.frame` for the
full display. If strict parsing rejects a control, replay stops at the
last published frame before the error.

Treat the recording as private. Even when you scrub a snapshot, the
journal can contain the original bytes and the exception text.

Interpret the evidence
----------------------

* :fixture:`vt_recorder` retains recent raw bytes. :func:`~libvt.recorder.format_flight_recorder` formats the parser state, cursor, modes and tail.
* :meth:`~libvt.recording.Recording.replay` reconstructs the ordered input, including a partial control or UTF-8 scalar. Inspect :meth:`~libvt.terminal.Terminal.working_frame` for a saved working observation.
* If an assertion exceeds the recording budget, the CLI prints the retained diagnostic. Exact replay through a missing boundary raises :exc:`~libvt.errors.IncompleteRecording`.
* Historical version-one pytest JSON can be supplied from a file or stdin. Raw journals preserve the original bytes even when the displayed golden masks a path.

Keep a transient display
------------------------

A failed :func:`~libvt.testing.assert_box` or :func:`~libvt.testing.assert_screen`
identifies the observed frame or crop. An ordinary assertion, including a
Syrupy comparison, can leave a recording ending at a later redraw. Mark a
short-lived frame before comparing it.

>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> with term.record() as journal:
...     term.feed(b"ACK")
...     reply = term.frame
...     term.feed(b"\r\x1b[Kdone")
...     journal.mark("reply", frame=reply)
>>> journal.replay(to="reply").frame.text, journal.replay().frame.text
('ACK', 'done')

Save the journal with :meth:`~libvt.recording.Recording.save`. Run
``python -m libvt replay FILE --to reply`` with the saved path. Keep
the recording private even when you mask the displayed text.
