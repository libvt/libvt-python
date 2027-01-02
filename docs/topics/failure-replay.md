(replaying-pytest-failures)=

# Replay a failed pytest assertion

The {download}`failing prompt example <../../examples/replay_prompt.py>`
writes a space beyond the expected prompt. Run these commands from the
unpacked source distribution with the pytest extra installed.

## Save and reopen the mismatch

```console
$ python -m pytest --vt-replay-dir=failure examples/replay_prompt.py
$ python -m libvt replay PATH
```

Pytest exits with status 1 and prints the path to a `.vtr` recording.
Use that path for `PATH`. Replay writes the recorded row to stdout and
the original mismatch to stderr. It exits with status 0 when it reproduces
the captured display. The space after `X` is the cell that failed the assertion.

When a test using {fixture}`vt_terminal`, {fixture}`vt_factory` or
{fixture}`vt_spawn` fails, the recording can also retain an ordinary
assertion or exception message. Replay prints up to 2,048 characters of
the diagnostic. For a wait, the message names the awaited text or
predicate, the timeout in seconds when known, and the first rows with
text. A wait on a child you spawned also says whether the child was running,
sleeping, stopped or exited on Linux before its exit status is collected, and
names its exit status on any platform once collected. See
{doc}`session-waits` for the full list of Linux states. Replay shows the frame
the wait saw, even if a `finally` block clears it later. Inspect
{py:attr}`~libvt.errors.WaitTimeout.frame` for the full display. If strict
parsing rejects a control, replay stops at the last published frame before the
error.

Treat the recording as private. Even when you scrub a snapshot, the
journal can contain the original bytes and the exception text.

## Interpret the evidence

* {fixture}`vt_recorder` retains recent raw bytes.
  {py:func}`~libvt.recorder.format_flight_recorder` formats the parser state,
  cursor, modes and tail.
* {py:meth}`~libvt.recording.Recording.replay` reconstructs the ordered input,
  including a partial control or UTF-8 scalar. Inspect
  {py:meth}`~libvt.terminal.Terminal.working_frame` for a saved working
  observation.
* If an assertion exceeds the recording budget, the CLI prints the retained
  diagnostic. Exact replay through a missing boundary raises
  {py:exc}`~libvt.errors.IncompleteRecording`.
* Pytest resolves a relative `--vt-replay-dir` from the directory where you
  started it. A failing test can save several sources. A write error for one
  file appears in the report and the other files can still be saved.

## Keep a transient display

A failed {py:func}`~libvt.testing.assert_box` or
{py:func}`~libvt.testing.assert_screen` identifies the observed frame or crop.
An ordinary assertion, including a Syrupy comparison, can leave a recording
ending at a later redraw. Mark a short-lived frame before comparing it.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> with term.record() as journal:
...     term.feed(b"ACK")
...     reply = term.frame
...     term.feed(b"\r\x1b[Kdone")
...     journal.mark("reply", frame=reply)
>>> journal.replay(to="reply").frame.text, journal.replay().frame.text
('ACK', 'done')
```

Save the journal with {py:meth}`~libvt.recording.Recording.save`. Run
`python -m libvt replay FILE --to reply` with the saved path. Keep
the recording private even when you mask the displayed text.

## Replay a version-one pytest failure

Pass the JSON file to `python -m libvt replay PATH`, or use `-` for stdin.
The reader accepts UTF-8, UTF-16 and UTF-32 with or without a byte-order
mark. Use `--chunk-size 1` to replay each byte separately. Named marks
require a recording.

Version one compares the working viewport, including an unfinished
synchronized redraw, with the saved rows, styles, cursor and pending wrap.
Exact replay allows up to 10,000 events, 1 MiB of feed bytes and 100,000
cells in the initial grid or any resize. Exit status 0 confirms a match.
A mismatch or incomplete capture exits with 1. Invalid input exits with 2.

## Record recent terminal bytes

Attach a {py:class}`~libvt.recorder.FlightRecorder` when a test needs a bounded
wire tail. The {doc}`recorder recipe </examples/testing/recorder-replay>`
shows the saved bytes beside the resulting display.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.recorder import FlightRecorder
>>> recorder = FlightRecorder(max_bytes=4)
>>> term = Terminal(recorder=recorder)
>>> term.feed(b"prompt")
>>> recorder.total_bytes, recorder.tail()
(6, b'ompt')
```

{py:meth}`~libvt.terminal.Terminal.feed_until` records only its consumed prefix.
{py:class}`~libvt.recorder.CompositeRecorder` sends a normalized span to each
sink in order. Use a {doc}`checkpoint or recording <checkpoints>` to resume
the parser and subsequent writes after a resize.
