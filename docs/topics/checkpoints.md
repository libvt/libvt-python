# Save a checkpoint or recording

Use {py:meth}`~libvt.terminal.Terminal.record` to revisit earlier observations.
Use {py:meth}`~libvt.terminal.Terminal.checkpoint` to continue from a single
exact emulator state. Each journal starts when you enter the `with` block.
Create a new journal for another interval. Use a mark to revisit a shorter
interval within one recording.

The recording budget includes publication positions and marks. If adding
a mark would exceed it, {py:meth}`~libvt.recording.Recording.mark` raises
{py:exc}`~libvt.errors.IncompleteRecording`. You can still replay a mark
in the retained prefix.

Treat saved files as private. They retain the original bytes and host
policy, including any permissions you enabled. Load files from trusted
sources and check resource limits before resuming a session.
Saving replaces the destination only after the new file is complete.
Readers with the previous file open can finish reading it.

## Replay through a mark

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> with term.record() as journal:
...     term.feed(b"busy")
...     journal.mark("first", frame=term.frame)
...     term.feed(b"\r\x1b[Kdone")
>>> journal.replay(to="first").frame.text, journal.replay().frame.text
('busy', 'done')
```

## Continue a partial control

```{doctest}
>>> from libvt import Config, Limits, Terminal
>>> limits = Limits(max_continuation_bytes=16)
>>> term = Terminal(rows=2, cols=6, config=Config(limits=limits))
>>> term.feed(b"\x1b[2;")
>>> continued = Terminal.resume(term.checkpoint(), limits=limits)
>>> continued.feed(b"3HX")
>>> continued.frame[1, 2].text
'X'
```

{py:meth}`~libvt.recording.Checkpoint.load` accepts a file or borrowed binary
stream. It rejects truncated, trailing or over-budget data and any file that
does not follow {doc}`the checkpoint format <checkpoint-format>` with
{py:exc}`~libvt.errors.CheckpointError`. The recipient's default continuation
budget allows 4096 bytes of unfinished sequence input. Resolve pending host
decisions before saving. On POSIX a successful save installs an owner-only file.

New checkpoints use format 2. A recording that starts from a format 2 state
uses journal version 2. Readers here also accept format 1. Update the reader
before sending it new files. To retain a format 1 checkpoint, save the loaded
checkpoint directly. Taking a fresh checkpoint after resuming writes format 2.

## Set the receiving status and reply limits

{py:meth}`~libvt.recording.Checkpoint.load` and
{py:meth}`~libvt.terminal.Terminal.resume` raise
{py:exc}`~libvt.errors.CheckpointError` when saved status records or queued
reply bytes exceed the recipient's {py:class}`~libvt.config.Limits`. During a
display hold, the working and published status maps must each fit. Reply size
counts the raw bytes still waiting for
{py:meth}`~libvt.terminal.Terminal.take_replies`.

```{doctest}
>>> from libvt import Limits, Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[6n")
>>> resumed = Terminal.resume(term.checkpoint(), limits=Limits(max_reply_bytes=6))
>>> resumed.take_replies()
b'\x1b[1;1R'
>>> resumed.feed(b"\x1b[6n\x1b[6n")
>>> resumed.take_replies()
b'\x1b[1;1R'
```

New input uses the smaller of the saved and recipient status and reply limits.
{py:meth}`~libvt.recording.Recording.load` checks the initial state.
{py:meth}`~libvt.recording.Recording.replay` raises
{py:exc}`~libvt.errors.CheckpointError` if the requested interval needs more
records or pending reply bytes to reproduce the sender's decisions. You can
still replay an earlier mark that fits.

## Count retained graphics

{py:attr}`~libvt.config.Limits.max_images` counts decoded Kitty images,
including images uploaded without a placement. It also bounds the separate
collection of unfinished uploads. One of each fits at a limit of one. Finishing
the upload needs a free decoded-image slot or the ID of an image it replaces.

{py:attr}`~libvt.config.Limits.max_placements` applies to each buffer and to
the published {py:attr}`~libvt.frame.Frame.graphics` during a redraw hold.
Replacing an identified placement reuses its slot. An exact replay raises
{py:exc}`~libvt.errors.CheckpointError` on a recorded addition that needs more
space, even if a later control deletes it.

## Choose byte and count ceilings

Restoring with {py:class}`~libvt.config.Limits` keeps the smaller limit at each
step from the sender, the file reader and the final recipient. Live input
then follows the same parser, grid and host rules as a fresh terminal with
those limits. A recording reports the first operation whose admission or
truncation would change the sender's result.

* {py:attr}`~libvt.config.Limits.max_cells` bounds each viewport. Archived rows
  use {py:attr}`~libvt.config.Limits.max_scrollback_bytes`. A hold can keep a
  larger published viewport after the working terminal shrinks.
* {py:attr}`~libvt.config.Limits.max_params` counts numeric slots, including
  colon subparameters. OSC, DCS and APC have separate payload-byte ceilings.
  {py:attr}`~libvt.config.Limits.max_continuation_bytes` governs saving a
  pending prefix. An existing journal can replay ordinary bytes up to a partial
  control.
* {py:attr}`~libvt.config.Limits.max_keyboard_depth` counts entries pushed above
  each buffer's base keyboard flags. A zero
  {py:attr}`~libvt.config.Limits.max_grapheme_codepoints` permits a single
  scalar and suppresses joins. {py:attr}`~libvt.config.Limits.max_repeat` limits
  each REP.
* {py:attr}`~libvt.config.Limits.max_transfer_bytes` bounds one transfer.
  {py:attr}`~libvt.config.Limits.max_active_transfer_bytes` includes the other
  unfinished uploads. A prefix reserves its decoded base64 bytes and any
  larger decompressed prefix. A supported PNG header with a valid checksum
  establishes its scanline cost, including one filter byte per row. A 12 × 10
  grayscale raster with eight-bit samples reserves 130 bytes, including when
  the PNG travels in an outer zlib stream. Finishing or abandoning the upload
  releases its reservation. Committed images retain dimensions and placements.
* Shell mark histories and pending notification titles and bodies keep their
  own bounds. Outstanding clipboard decisions must be resolved before saving.
  Event counts and event-byte budgets belong to a live
  {py:func}`~libvt.aio.open_pty` event log.

## Resume a held redraw

A checkpoint retains the last publication and the in-progress redraw.
Read {py:attr}`~libvt.terminal.Terminal.sync_hold` from the restored terminal
when registering its timeout.

```{doctest}
>>> from libvt import Terminal
>>> source = Terminal(rows=1, cols=8)
>>> source.feed(b"base\x1b[?2026h\rheld")
>>> resumed = source.checkpoint().restore()
>>> resumed.frame.text, resumed.working_frame().text
('base', 'held')
>>> original, current = source.sync_hold, resumed.sync_hold
>>> assert original is not None and current is not None
>>> resumed.expire_sync(original), resumed.expire_sync(current)
(False, True)
>>> source.frame.text, resumed.frame.text
('base', 'held')
```

A {py:class}`~libvt.terminal.HoldToken` or {py:class}`~libvt.frame.Revision`
belongs to its live source. Its numeric fields are local counters. A fork,
checkpoint restore or new interpreter acquires its own scope. Pass a retained
token directly to {py:meth}`~libvt.terminal.Terminal.expire_sync`. Use a
checkpoint to transfer terminal state between processes.
