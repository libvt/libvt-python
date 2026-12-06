(topics-sync-and-asyncio)=

# Synchronized Output & `asyncio`

Terminal applications wrap screen redraws in DEC private mode `?2026`
(`CSI ? 2026 h` … `CSI ? 2026 l`) to mark the start and end of a frame.

## Synchronized redraws and `feed_until`

During a synchronized redraw,
{attr}`term.committed <libvt.terminal.Terminal.committed>` retains the previous
frame (including
{attr}`Snapshot.appearance <libvt.snapshot.Snapshot.appearance>` across `OSC 4`
/ `OSC 10`–`12` color updates and `?5` reverse video).
{meth}`term.snapshot() <libvt.terminal.Terminal.snapshot>` exposes the screen
as it changes:

```python
>>> import libvt
>>> term = libvt.Terminal(rows=2, cols=16)
>>> term.feed(b"stable")
>>> term.feed(b"\x1b[?2026h\x1b[2J\x1b[Hredrawing")
>>> term.committed.text
'stable'
>>> term.snapshot().text
'redrawing'
>>> term.feed(b"\x1b[?2026l")
>>> term.committed.text
'redrawing'
```

{meth}`~libvt.terminal.Terminal.feed_until` steps through concatenated output
and stops at `?2026l` ({attr}`StopOn.SYNC_END <libvt.terminal.StopOn.SYNC_END>`),
`OSC 133` prompt boundaries, or accepted program status changes
({attr}`StopOn.PROGRAM_STATUS <libvt.terminal.StopOn.PROGRAM_STATUS>`):

```python
>>> from libvt.terminal import StopOn
>>> batch = b"\x1b[?2026h\x1b[Hf1\x1b[?2026l\x1b[?2026h\x1b[Hf2\x1b[?2026l"
>>> t = libvt.Terminal(rows=2, cols=8)
>>> step = t.feed_until(batch, stop=StopOn.SYNC_END)
>>> t.text, step.stopped_on
('f1', <StopOn.SYNC_END: 8>)
```

If an application exits or stalls mid-frame without sending `?2026l`,
{meth}`~libvt.terminal.Terminal.expire_synchronized_output` releases the hold
when {attr}`~libvt.terminal.Terminal.sync_generation` still matches the stalled
batch.

## Asyncio streams and POSIX PTYs

{class}`~libvt.aio.AsyncTerminalStream` feeds an {class}`asyncio.StreamReader`
into a terminal and drives outbound input over an optional writer.
{func}`~libvt.aio.open_pty` starts a child process in a POSIX PTY and yields a
{class}`~libvt.aio.PtySession` (Linux, macOS, and BSD; raises
{exc}`NotImplementedError` on Windows). Both satisfy the structural
{class}`~libvt.aio.AsyncSession` protocol (`terminal`, `eof`, `send`,
`send_event`, `send_key`, `paste`, `send_line`, `drain`, `wait_for`, `aclose`).

Pass the executable and its arguments as a sequence, for example
`open_pty([sys.executable, "-i"])`. For an executable with no arguments,
pass `open_pty([executable])`.

### Choose the startup encoding

Pass `encoding="latin-1"` to {func}`~libvt.aio.open_pty` when the child
writes Latin-1. Pass `record_events=True` to retain events from its first
read. The `vt_pty` fixture accepts the same arguments. With an existing
stream, pass a configured {class}`~libvt.terminal.Terminal` to
{class}`~libvt.aio.AsyncTerminalStream`.

```python
>>> import os
>>> from libvt import Terminal
>>> from libvt.events import Bell
>>> term = Terminal.from_size(
...     os.terminal_size((8, 2)), encoding="latin-1", record_events=True
... )
>>> term.feed(b"caf\xe9\x07")
>>> term[0].text, term.drain_events() == (Bell(),)
('café', True)
```

### Waiting for screen state

{meth}`AsyncTerminalStream.wait_for() <libvt.aio.AsyncTerminalStream.wait_for>`
and {meth}`PtySession.wait_for() <libvt.aio.PtySession.wait_for>` test a
substring or callable predicate against the current committed snapshot,
then at synchronized frame and read boundaries, expiring unclosed `?2026`
holds after `sync_timeout` seconds. String predicates search
{attr}`~libvt.snapshot.Snapshot.unwrapped_text`. Hard linebreaks stay `"\n"`.
Pass a callable using {attr}`~libvt.snapshot.Snapshot.text` to match physical
rows. On timeout or premature EOF, both raise
{exc}`~libvt.exc.TerminalTimeoutError` with the
boxed screen and recent decoded input attached via `__notes__`:

```python
>>> import asyncio
>>> from libvt.aio import AsyncTerminalStream
>>> async def demo() -> str:
...     reader = asyncio.StreamReader()
...     reader.feed_data(b"\x1b[?2026hPrompt>\x1b[?2026l")
...     reader.feed_eof()
...     async with AsyncTerminalStream(reader, rows=2, cols=16) as stream:
...         snap = await stream.wait_for("Prompt>")
...         return snap.text
>>> asyncio.run(demo())
'Prompt>'
```

A pending wait can match a committed redraw even when the next redraw
arrives in the same stream read or PTY write. It returns the first matching
snapshot. A wait started after both redraws sees the current frame.
Predicates run in their waiting tasks and can read or set the callers'
`ContextVar` values. The transport advances through bounded batches of
committed snapshots while waits are active. It reports EOF after
delivering the pending batch.

Concurrent {meth}`~libvt.aio.AsyncTerminalStream.wait_for` and
{meth}`~libvt.aio.AsyncTerminalStream.pump_once` calls can share a stream
before or after {meth}`~libvt.aio.AsyncTerminalStream.start`. Each chunk
feeds the terminal once. Cancelling or timing out the last foreground
caller releases the pending read. After
{meth}`~libvt.aio.AsyncTerminalStream.aclose` returns, the next consumer
can use the same reader.

### Write queues and backpressure

Both {class}`~libvt.aio.AsyncTerminalStream` and {class}`~libvt.aio.PtySession`
queue outbound {meth}`~libvt.aio.PtySession.send`,
{meth}`~libvt.aio.PtySession.send_event`,
{meth}`~libvt.aio.PtySession.send_key`, {meth}`~libvt.aio.PtySession.paste`,
{meth}`~libvt.aio.PtySession.send_line`, and automatic query replies onto a
single bounded FIFO queue (`StreamWriter` background flusher on
{class}`~libvt.aio.AsyncTerminalStream`, paired with
{meth}`~libvt.aio.AsyncTerminalStream.write_eof` for half-close; `add_writer` on
{class}`~libvt.aio.PtySession`). Call `await session.drain()`
({meth}`~libvt.aio.AsyncTerminalStream.drain` /
{meth}`~libvt.aio.PtySession.drain`) to flush or apply backpressure; exceeding
`max_write_buffer` raises {exc}`BufferError`.

Use {meth}`~libvt.aio.PtySession.send_line` for line-oriented prompts. It
wraps non-empty payloads in `?2004` brackets when active (sending only `Enter`
when empty or sanitized to empty), appends the active mode's `Enter` key,
rejects embedded `\r` / `\n` and unsafe controls with
{exc}`~libvt.exc.UnsafePasteError` unless `sanitize=True`, and enqueues the
entire line atomically so a full buffer raises {exc}`BufferError` without
queuing partial bytes.

Await a stream's `drain()` before closing to flush its queue. A PTY drain
waits until buffered bytes drop to `write_high_water` or below. Use
`write_high_water=0` to wait for its entire queue. On POSIX PTYs (including Linux
and macOS), `PtySession` drains ready child output before outbound writes and
paces large bursts for the host line discipline so cooked echoes are not
dropped or flushed behind child output. If a concurrent
`aclose()` aborts pending writes, `drain()` raises
`OSError` with `errno.ECANCELED`. Writes started during close raise
`OSError`.

You can prepare a replacement stream around the same terminal before
closing the current stream. Close the current stream before starting the
replacement. Pending terminal replies flow to the replacement before the
next input it sends.

### Resizing

{meth}`PtySession.resize() <libvt.aio.PtySession.resize>` updates the kernel
window size via `TIOCSWINSZ`, resizes `session.terminal`, and queues any
`?2048` in-band resize notification.

### Cleanup

Closing an asyncio stream feeds the remaining bytes from its current
read. Input still buffered in the `StreamReader` belongs to the caller.

Leaving `async with` or calling
{meth}`AsyncTerminalStream.aclose() <libvt.aio.AsyncTerminalStream.aclose>` /
{meth}`PtySession.aclose() <libvt.aio.PtySession.aclose>` expires any active
`?2026` hold. `PtySession.aclose()` signals the owned process group with
`SIGHUP`, then `SIGTERM` and `SIGKILL` if it still exists. It reads any
ready output, closes the master, and calls
{meth}`~libvt.terminal.Terminal.notify_process_exit`. With group pidfd
signaling available (introduced in Linux 6.9), close can signal the original
process group after the direct child exits. On other POSIX systems, or
when the Linux pidfd handoff is unavailable, close signals the group only
while the direct child runs. A surviving worker can receive a write error
when close releases the master.

A remaining worker can keep the PTY open after `session.process.wait()`
returns. To collect the worker's final output, keep the context open and
await `session.wait_for(lambda _: session.eof, timeout=3)`. The
{attr}`~libvt.aio.PtySession.closed_before_eof` flag records whether close
began before the master reported EOF.

Concurrent close calls on either transport wait for the same cleanup.
Wait for close to finish before restarting a stream. A failed stream
input pump closes its writer and reports the read error. A task
cancelled while waiting for close receives {exc}`asyncio.CancelledError`
after cleanup finishes.

## `tmux` control mode (`-C` / `-CC`)

{class}`~libvt.contrib.tmux.control.TmuxControlParser` frames raw `tmux -C` /
`-CC` stdout bytes into typed
{type}`~libvt.contrib.tmux.control.TmuxControlEvent` records without decoding
split multi-byte UTF-8 pane output prematurely, and
{class}`~libvt.contrib.tmux.control.TmuxPaneSync` coordinates the sans-I/O
two-phase `refresh-client -A '%N:pause'` barrier and atomic `capture-pane` +
`capture-pane -P -p -C` + `refresh-client -A '%N:continue'` handoff into live
`%output` streaming:

```python
>>> from libvt.contrib.tmux.control import TmuxAttachPhase, TmuxControlParser, TmuxPaneSync
>>> parser = TmuxControlParser()
>>> parser.feed(b"%output %0 hello\\015\\012\n")
[TmuxOutput(pane_id='%0', data=b'hello\r\n')]
>>> sync = TmuxPaneSync("%0")
>>> "list-panes -s" in sync.begin_attach(), sync.phase
(True, <TmuxAttachPhase.PAUSING: 'pausing'>)
```

Read the selected server's version with `tmux display-message -p '#{version}'`
and pass it as `tmux_version=` to the capture command or pane sync. On
tmux 3.1c, use
{func}`~libvt.contrib.tmux.capture.build_tmux_capture_command` for a one-shot
capture. The pause barrier and the pane's `XTVERSION` reply work on 3.2a.
A server without `capture-pane -N` can still supply plain text through
`capture-pane -p`. Pane metadata also varies by release. For example,
tmux 3.7 exposes the bracketed-paste state.

On tmux 3.4, a pane that prints `✈️Z` places `Z` in column 2
(zero-based). Its capture can insert a space and place `Z` in column 3.
For this input `result.completeness.unexposed_fields` includes
`grapheme_widths`. A plain two-cell glyph such as `界` keeps its columns.
Use an attached-client screen to assert positions in a pane with
uncertain widths.

Before sending a paste to a late-attached pane, check
{attr}`~libvt.contrib.tmux.capture.TmuxPaneMetadata.bracketed_paste_flag`.
The value is `None` when the server omits both the direct flag and the
private modes list. For example, tmux 3.6b omits the paste flag and
3.7 supplies it.

A capture restores the current tab stops for future input. If a row
contains a stored tab, tmux omits the stops in effect when that row was
written. Use an attached-client screen to assert the column following
such a tab. The capture lists `historical_tabstops` in
`completeness.unexposed_fields`.

Use one `TmuxPaneSync` per pane on a writable control client. Feed each
event to every sync. For every returned string, append a newline and write
the complete string to the client's stdin. The first line identifies the
owner of the replies to the second line. Keep the two lines together when
other tasks also write to the client. Catch
{exc}`~libvt.exc.ProtocolError` around each sync's
{meth}`~libvt.contrib.tmux.control.TmuxPaneSync.handle_event` call so that the
other panes receive the same event.

An attach checks the control client's session before pausing or capturing the
pane. A sync can enter `CHECKING_SCOPE` while it confirms whether the pane
still belongs to the session. If the pane moves outside that session, the
sync enters `OUT_OF_SCOPE` and retains the last observed screen. To follow
the pane, use a control client attached to a session containing it and send
the result of
{meth}`~libvt.contrib.tmux.control.TmuxPaneSync.resync` on that client.

### Follow pane process replacement

Tmux keeps the pane ID when a new child takes over after `respawn-pane`.
On tmux 3.2 or newer, send
{meth}`~libvt.contrib.tmux.control.TmuxPaneSync.watch_process` to the same
control client as `begin_attach()`. Pass its events to `handle_event()`
and send each returned command through the same writer. To remove the
subscription, send the command from
{meth}`~libvt.contrib.tmux.control.TmuxPaneSync.unwatch_process`.

```python
>>> from libvt.contrib.tmux import TmuxPaneSync
>>> sync = TmuxPaneSync("%0", tmux_version="3.4")
>>> watch = sync.watch_process()
>>> watch.startswith("refresh-client -B ")
True
>>> stop = sync.unwatch_process()
>>> stop is not None and stop.startswith("refresh-client -B ")
True
```

While the observer is live, the first notice and later PID or dead-state
changes trigger a native recapture. After a successful recapture, the sync
returns to `LIVE` with the same terminal. For an earlier token from that
terminal, {meth}`~libvt.terminal.Terminal.changes_since` reports
`EPOCH_CHANGED`. Tmux checks subscriptions once a second. Until it reports
the change, replacement output can appear on the old frame. If you control
the respawn, call `resync()` before issuing `respawn-pane`, then send the
returned pause command after the replacement starts.

Tmux can change a pane title or draw a retained death message without
sending application bytes. Query `#{pane_title}` with `display-message`
for the server's current title. Some tmux releases omit pane subscriptions
after the pane's PTY closes. Query `#{pane_dead}` directly and use a fresh
`capture-pane` for the current `remain-on-exit` display on those releases.

## Concurrency and thread ownership

Every method call and attribute read on a {class}`~libvt.terminal.Terminal`
instance (including capturing state via
{meth}`~libvt.terminal.Terminal.snapshot` or
{attr}`~libvt.terminal.Terminal.committed`) belongs to a single owning thread
or {mod}`asyncio` event loop unless externally synchronized. Returned
{class}`~libvt.snapshot.Snapshot` values are immutable and safe to pass across
threads without locking.
