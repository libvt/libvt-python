Testing and persistence
=======================

Install the pytest extra to get ``vt_terminal``, ``vt_factory``, ``vt_parser``,
``vt_recorder``, ``vt_spawn``, ``vt_async_spawn``, ``vt_pty``, ``vt_tmux`` and
``vt_timeout``. Install the Syrupy extra to enable ``vt_snapshot``. Use a
predicate on the frame returned by the wait when the application can repaint
quickly. ``vt_tmux`` starts a tmux server on a private socket and skips the test
when tmux is missing. ``vt_timeout(seconds)`` multiplies a wait deadline by the
``LIBVT_TIMEOUT_SCALE`` environment variable, so a slow CI runner can wait
longer without editing each test. A wait that you call with a literal deadline
keeps it. The :doc:`full-screen program recipes </topics/full-screen-programs>`
drive readline, curses and fzf children with these fixtures.

``assert_screen`` checks physical rows and written spaces. ``assert_box``
compares an outer box by display columns. An application's own borders remain
literal interior cells. ``golden`` stores row contents, style spans, width
roles and optional cursor. ``scrubbers=`` and ``mask=`` take the same rules:
a regular expression, or a path object. A path object matches the POSIX and
Windows spellings of the directory and macOS's ``/private`` spelling of
``/var``, ``/tmp`` and ``/etc``. A rule matches a line that a soft wrap split
over several rows, using only the wrap flag the terminal stored. A scrubber
replaces the text and a shorter line gives up its trailing rows. A mask uses
display-width-preserving placeholders on matched glyphs. ``path_mask`` is
deprecated: pass the path itself to either argument.
The versioned row stores its written extent and the half-open ranges of
unwritten columns before that extent. A scrubber that shortens a path also
moves the ranges for subsequent cells into their new display columns.

A changed golden names the half-open column range of the complete glyph.
Replacing a two-column glyph at column 1 reports ``cols 1..3`` and marks
both columns in the guide.
When a text assertion fails, its first difference names the row, physical
column and both glyphs. It distinguishes an unwritten column, a written
space and text extending beyond the viewport. In a box, append ``W`` to
the right border for each wrapped row. Omitting it expects an unwrapped
row. A box with malformed borders or a row of the wrong display width
raises ``ValueError``. A well-formed box that differs from the screen raises
``ScreenMismatch``. A width-limited ``format_screen_box`` preview reports
the original physical row's wrap at the cropped right border.

``assert_screen`` treats a single-line string's leading spaces literally.
A multiline string removes common indentation and one framing newline at
each end. An explicit empty row compares the corresponding physical row.
Older assertions based on trimmed screen text can compare a sequence
directly with ``frame.text.split("\\n") if frame.text else []``.
For a byte stream, run ``python -m libvt explain -`` to inspect the byte
ranges, control families and mnemonics. Control prefixes and intermediates
distinguish commands that share a final byte. OSC labels name the operation,
mode reports include terminal mnemonics, and string descriptions escape
control characters and bidirectional formatting. DCS and APC previews show
the total payload size and up to 64 bytes. Both ``strip`` and ``render``
accept a filename, a dash, or piped standard input. Empty stream output
produces no line. ``replay FILE --to MARK --chunk-size N`` reads a saved
journal. Pipe a journal into ``python -m libvt replay - --chunk-size 1``
to admit it byte by byte. The CLI writes UTF-8 to redirected stdout, including
under Windows code pages that cannot encode the displayed glyphs. A missing path or an invalid positive dimension exits with status 2.

The same command reads JSON failure artifacts saved by the original
pytest plugin. It replays the recorded feeds and resizes using the saved
encoding, then compares the working viewport, physical rows, rendition,
cursor and pending wrap with the stored result. This includes a working
screen captured during a synchronized update.

The output includes the saved assertion difference and the reconstructed
box and rows. Exit status 0 means the replay reproduced the capture.
A mismatch or an explicitly incomplete capture exits with status 1.
Malformed input exits with status 2. Use ``--chunk-size 1`` to check
bytewise playback. Named marks are available in the journal format.

Version-one JSON saved as UTF-8, UTF-16 or UTF-32 can be replayed from
a file or stdin, including files with a byte-order mark. The historical
reader validates rows, cursor, resize geometry, event count and hexadecimal
feed bytes before replay. A version-one capture permits up to 10,000 events,
1 MiB of feed bytes and 100,000 cells for an exact replay.

``Checkpoint.load`` and ``Recording.load`` also accept borrowed binary
streams. They read through short chunks to the end of the declared file,
reject a trailing byte or a truncated payload, and leave the stream open.

With ``pytest --vt-replay-dir=DIR``, a failed ``assert_screen`` or
``assert_box`` saves the tracked source through the assertion. Later child
output and a test's cleanup can still run. A live source records through
the bytes it had consumed, including an unfinished UTF-8 or VT sequence.
A retained frame or crop refers to its recorded observation.

The replay command renders that observation and checks its stored
presentation. For an explicitly supplied working frame, this can show
output painted during a hold. ``Recording.load(path).replay()`` returns
the emulator at the exact input boundary, with its published and working
states available separately. A grouped failure can save several sources.
An ordinary assertion without a terminal target saves each tracked
source through the end of the test phase. Relative replay directories start
at pytest's invocation directory, including when a test changes its current
directory. A write failure identifies the affected path in the pytest report.
Other selected sources can still save their journals.

Saving a recording or checkpoint writes a private file in the target
directory and installs it when complete. On POSIX the installed artifact
has owner-only permissions, including when replacing an older file.
Readers of the old file can finish reading it. A failed replacement keeps
the previous version.

If the initial state or assertion position exceeds the journal budget,
the failure file records the observed geometry, up to 32 rows of 256
characters and up to 2,048 characters of the assertion difference.
``replay`` prints this evidence with exit status 1. Exact programmatic
replay through the missing boundary raises ``IncompleteRecording``.
A mark inside the retained prefix can still be replayed.

The default ``vt_terminal`` retains the last 4 KiB of its input in the
function-scoped ``vt_recorder``. A fixture failure prints its parser state,
cursor, modes and the latest 256 wire bytes. Pass ``recorder=vt_recorder``
to ``vt_factory`` to attach the same sink to a chosen terminal. For an exact
journal covering a resize or a synchronized publication use ``term.record()``.

Raw recordings preserve bytes even when the shared golden masks their display.

Use ``vt_screen`` to give displayed values a stable spelling for a Syrupy
comparison. A ``PureWindowsPath`` matches either separator and accepts
either case for the drive letter. A path displayed inside a URI stays
literal. Replacements affect only the presentation.

>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> terminal = Terminal(rows=1, cols=24)
>>> terminal.feed_text("界 C:/Temp/run")
>>> rules = [(PureWindowsPath("C:/Temp"), "<DIR>")]
>>> old = terminal.frame
>>> serialize_vt_snapshot(vt_screen(old, scrubbers=rules)).splitlines()[2].rstrip(" │")
'│界 <DIR>/run'
>>> terminal.feed(b"!")
>>> transition = vt_screen(terminal.frame, diff=old, scrubbers=rules)
>>> "row 0 cols 12..13" in serialize_vt_snapshot(transition)
True

Pass the prepared value to ``vt_snapshot`` for the same boxed frame or diff.

A mapping or sequence can hold several published frames. Amber preserves
their key paths in the saved file. If only the second pane changes, its diff
names the pane and reports the physical columns. Plain strings in the same
collection retain their ordinary Amber comparison.

>>> from libvt import Terminal
>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> pane = Terminal(rows=1, cols=8)
>>> pane.feed_text("界A")
>>> extension = VtSnapshotExtension()
>>> saved = extension.serialize({"panes": [pane]})
>>> pane.feed_text("\r界B")
>>> changed = extension.serialize({"panes": [pane]})
>>> next(extension.diff_lines(changed, saved))
"[panes][#0] row 0 cols 2..3: 'A' -> 'B'"

Use ``VtSnapshotExtension.configure(scrubbers=rules)`` to share path
substitutions across tests. Each explicit ``vt_screen`` can add substitutions.
Use ``region=(top, bottom, left, right)`` to select a half-open rectangle
in display columns.

A recording stores an initial exact state and ordered actions. A mark names
one published revision. The source's capture contains a bounded raw tail,
total byte count and shutdown reason. An exact checkpoint additionally
preserves both buffers, decoder prefix, modes, styles, history, a pending
publication and device replies. A nonzero continuation budget is required
to save and load in the middle of UTF-8 or an escape sequence. Pass
``limits=Limits(max_continuation_bytes=n)`` to ``Checkpoint.load`` or
``Recording.load`` to accept a prefix of at most ``n`` bytes. The default
is zero. ``Terminal.resume(checkpoint, limits=...)`` can enforce a new
recipient's ceilings on an in-memory checkpoint. An oversized prefix
raises ``CheckpointError`` before the terminal consumes another byte.

Saved checkpoints and recordings validate the type of their stored state
before the loader returns. A recording charges its byte budget for each
publication index and named mark. A mark that exceeds the remaining budget
raises ``IncompleteRecording``. Existing marks still replay exactly after
the journal stops recording.
Resolve pending host
decisions before saving or forking. An in-memory fork can consume the next
byte immediately.

>>> import libvt as vt
>>> t = vt.Terminal(rows=1, cols=8)
>>> with t.record() as recording:
...     t.feed(b"busy")
...     recording.mark("first", frame=t.frame)
...     t.feed(b"\r\x1b[Kdone")
>>> recording.replay(to="first").frame.text
'busy'
>>> recording.replay().frame.text
'done'

Examples in the source distribution
-----------------------------------

Run ``python examples/last_beacon/tour.py --replay --chunk-size 1`` to read
the bundled game recording byte by byte. The live POSIX tour drives a child through five
checkpoints, including a window resize. Each checkpoint compares the box,
style runs and cursor against the original recording. The recorded bytes
remain available for another replay.

.. code-block:: console

   $ python examples/last_beacon/tour.py --record beacon.json
   $ python examples/last_beacon/tour.py --replay beacon.json --chunk-size 17
   $ python examples/tmux_screens.py --no-focus-on-click

The tmux example compares a live pane with the attached client in copy
mode. It measures the new pane origin after resize, sends both mouse
edges, then delivers a key and checks the child's acknowledgment. Pass
``--stale-origin`` to see the child's reported miss. Use ``--timeout 30``
on slower hosts to allow 30 seconds per command or screen wait. A missed
client update reports its stage, received byte count and last visible rows.

``examples/replay_prompt.py`` intentionally leaves a written space beyond
the expected prompt. Run it with ``pytest --vt-replay-dir=failure`` to save
a replay of the mismatch. ``serialize_vt_snapshot(frame)`` reads the
historical boxed format used by the game. ``format_screen_box(frame)``
shows its padded display rows and wrap markers.

.. automodule:: libvt.testing
   :members: golden, Golden, assert_box, assert_screen, diff, path_mask, serialize_vt_snapshot, format_screen_box, vt_screen, VtScreenView, format_vt_diff_lines, format_flight_recorder
   :undoc-members:

.. automodule:: libvt.recording
   :members: Checkpoint, Recording
   :undoc-members:
