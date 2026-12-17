(topics-glossary)=

# Glossary

Core terms used across `libvt`, its session drivers, and its snapshot helpers.

backpressure (`write_high_water`)
: Queued outbound byte limit and drain threshold. `max_write_buffer` bounds
  queued bytes in {class}`~libvt.aio.PtySession`, while `write_high_water` sets
  the level where `drain()` resumes in {class}`~libvt.aio.PtySession` and
  {class}`~libvt.aio.AsyncTerminalStream` (falling to `0` after
  {meth}`AsyncTerminalStream.write_eof <libvt.aio.AsyncTerminalStream.write_eof>`).

bookmark
: Monotonic `tmux` line identifier mapped between captured scrollback and live
  `-CC` control events inside {mod}`libvt.contrib.tmux`.

cell
: One display column in a {class}`~libvt.frame.Row` holding glyph text, width
  (`0`, `1`, or `2`), {class}`~libvt.style.Style`, optional
  {class}`~libvt.style.Hyperlink`, {attr}`~libvt.frame.Cell.written`, and
  {attr}`~libvt.frame.Cell.role` ({class}`~libvt.frame.Cell`).

checkpoint
: Portable snapshot of both buffers, modes, SGR pen, and incremental parser
  state captured via {meth}`~libvt.terminal.Terminal.checkpoint` and restored
  at an arbitrary read boundary via {meth}`~libvt.terminal.Terminal.resume`.

continuation cell (`continuation`)
: Trailing second column of a width-2 glyph ({attr}`~libvt.frame.Cell.role`
  equals `'continuation'` with `width == 0`), paired with a leading `'wide'`
  cell.

flight recorder
: Bounded circular byte buffer ({class}`~libvt.recorder.FlightRecorder`)
  attached to a session or pytest test to retain recent wire bytes.
  {func}`~libvt.testing.format_flight_recorder` pairs those wire bytes with
  live terminal state and the working frame on assertion or wait failure.

frame (`Frame`)
: Immutable point-in-time viewport plus scrollback history, palette, cursor,
  and guest input/shell metadata ({class}`~libvt.frame.Frame`).

limits
: Resource caps guarding the parser and grid against untrusted guest output
  (scrollback, grapheme codepoints, reply queue, transfer size, placements)
  configured through {class}`~libvt.config.Limits`.

mask (`mask=`)
: Fixed-width redaction rule in {func}`~libvt.testing.vt_screen`,
  {func}`~libvt.testing.golden`, and {func}`~libvt.testing.serialize_vt_snapshot`
  that masks dynamic text or paths with `·` cells so soft wraps stay fixed.

observer
: Bounded subscription handle ({class}`~libvt.observation.Observer` and
  {class}`~libvt.aio.AsyncObserver`) opened before an action to consume
  transient publications in order without missing redraws between reads.

policy
: Host-side permission contract ({class}`~libvt.config.Policy`) gating replies,
  clipboard access (`OSC 52` and `5522`), title reporting, graphics tracking,
  `tmux` passthrough, and strict {exc}`~libvt.errors.ProtocolError` checks.

profile
: Guest-visible terminal personality ({class}`~libvt.config.Profile`, presets in
  {mod}`libvt.profiles`) configuring device-attribute replies, wrap/erase
  quirks, query capabilities, and Unicode width behavior.

publication (published frame)
: Immutable {class}`~libvt.frame.Frame` committed at a clean emission point
  and exposed as `.frame`. Reads remain isolated from later `feed()` calls.

recording
: Single-use byte and event journal ({class}`~libvt.recording.Recording`) opened
  with `term.record()` so tests can replay failures deterministically through
  `python -m libvt replay`.

region
: Rectangular physical viewport slice ({class}`~libvt.frame.Region`) produced by
  `frame[top:bottom, left:right]`, exposing cropped `.lines` and cell indexing
  in region coordinates.

revision
: Opaque generation token ({attr}`~libvt.frame.Frame.revision`) passed to
  {meth}`~libvt.terminal.Terminal.changes_since` to compute minimal redraw
  damage between two publications.

row
: Immutable physical line ({class}`~libvt.frame.Row`) supporting cell indexing,
  {attr}`~libvt.frame.Row.wrapped` state, {attr}`~libvt.frame.Row.text`, and
  run compression.

scrubber (`scrubbers=`)
: Snapshot redaction rule that replaces dynamic text or paths with a fixed
  token such as `<TMP>`, potentially changing line length and soft-wrap layout.

soft wrap
: Row boundary caused by overflowing the right margin (`row.wrapped is True`)
  rather than an explicit newline (`LF`), joined across logical lines in
  {attr}`~libvt.frame.Frame.logical_text` and marked with `↪` in boxes.

span
: Column interval ({class}`~libvt.frame.Span`) returned by
  {meth}`~libvt.frame.Region.find_cells` with zero-based `row`, `start`, and
  half-open `stop` display columns.

sync hold (`?2026`)
: Synchronized output mode (`DECSET ?2026`) during which writes go to the
  internal working buffer without advancing `.frame` until `DECRST ?2026` (or
  `sync_timeout`). See {doc}`publications`.

view
: Independent scrollback and damage reader ({class}`~libvt.observation.View`)
  created by {meth}`~libvt.terminal.Terminal.open_view` so a UI viewport can
  scroll history independently of live output.

working frame
: Transient snapshot of the active or named buffer returned by
  {meth}`~libvt.terminal.Terminal.working_frame`, including unfinished output
  staged inside a `?2026` sync hold.

written cell vs unwritten gap
: Distinction between a space explicitly written to the grid (`cell.written is
  True`) and erased or cursor-skipped blank columns (`unwritten` intervals in
  `libvt-frame 2` snapshots).
