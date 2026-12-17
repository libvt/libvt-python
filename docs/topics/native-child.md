# Drive a native child

Start with {py:func}`~libvt.session.spawn` when the child needs a terminal. The
{doc}`interactive process recipe </examples/subprocesses-async/subprocess-pty>`
shows the bytes, screen and cursor at each step.

By default the child inherits your environment with `TERM` set from the
selected profile. Passing `env` supplies the entire environment, even for
an empty mapping. A POSIX PTY accepts up to 65,535 rows or columns and
ConPTY up to 32,767. The configured grid cell limit also applies.

## Send a line and read its acknowledgement

```{doctest}
>>> import sys
>>> from libvt import spawn
>>> program = "print('READY'); s = input(); print('ACK:' + s[::-1])"
>>> with spawn([sys.executable, "-u", "-c", program], rows=4, cols=20) as child:
...     ready = child.wait_for("READY", timeout=30)
...     child.send_line("pine")
...     child.drain(timeout=30)
...     ack = child.wait_for("ACK:enip", timeout=30)
...     code = child.wait_exit(timeout=30)
...     final = child.wait_eof(timeout=30)
>>> code, "ACK:enip" in ack.lines, "ACK:enip" in final.lines
(0, True, True)
```

{py:meth}`~libvt.session.Process.drain` confirms native acceptance of queued
input. If output ends during a write,
{py:meth}`Process.drain() <libvt.session.Process.drain>` or
{py:meth}`AsyncProcess.drain() <libvt.aio.AsyncProcess.drain>` can still confirm
that write's accepted bytes. A drain with unsent bytes raises
{py:exc}`~libvt.errors.ClosedSession`. The child's ACK establishes which text
reached the application. {py:meth}`~libvt.session.Process.send_line` accepts one
logical line. An embedded CR or LF raises
{py:exc}`~libvt.errors.UnsafePasteError`, including with `sanitize=True`. For
multiline text use {py:meth}`~libvt.session.Process.paste` when the peer has
enabled bracketed paste. Without brackets, the default is to reject line breaks.
Pass `allow_unbracketed_newlines=True` only when the application should receive
each line as input. {py:meth}`~libvt.session.Process.wait_exit` observes the
direct child.

For a POSIX child using canonical mode, the session accounts for input
already queued on the current line, including encoded paste markers.
A {py:meth}`~libvt.session.Process.send_line` that would lose bytes raises
{py:exc}`ValueError` before queuing its text or Enter. On Linux the standard
line discipline allows 4,096 bytes including the delimiter. Other POSIX
hosts use the terminal's reported `PC_MAX_CANON` when available.
The check samples the current line discipline on each submission. Raw-mode
children receive the full encoded line.

On Linux, a PTY input flush discards the pending line. When packet mode is
available, the session follows that notification and still counts bytes
waiting in its writer. An output-only flush leaves the line intact. If a
child flushes while you type, wait for the child's acknowledgment before
sending the next line. The kernel can combine notifications, so they cannot
identify the exact byte where a concurrent write crossed the flush.

For an application with its own smaller line budget, use
{py:func}`~libvt.backends.canonical_line` and send its bytes. The budget counts
the encoded text and final CR. A cooked slave can translate CR to LF. A raw
slave receives the original CR. The child's response establishes which bytes its
program read. {py:meth}`~libvt.session.Process.wait_eof` returns the final
display after output ends.

## Release the terminal channel

{py:meth}`~libvt.session.Session.wait_closed` returns a
{py:class}`~libvt.session.Capture` after the reader has processed final output
and released the terminal channel. The capture and its
{py:class}`~libvt.frame.Frame` remain usable after the context exits. On Linux,
releasing the last PTY master can send SIGHUP to a live controlling process. To
inspect final output while that process finishes other work, use
{py:meth}`~libvt.session.Process.wait_eof` first and
{py:meth}`~libvt.session.Process.wait_exit` for its status.

Use {py:func}`~libvt.session.spawn` in a `with` block to release the process
on return or exception. Creating the context starts nothing. If you enter it
manually, retain the context until you exit it. An abandoned context with an
open native process issues {py:exc}`ResourceWarning` and reaps its direct child
when collected or during ordinary interpreter shutdown.

## Read a one-shot timeout

{py:func}`~libvt.session.run` and {py:func}`~libvt.aio.run` share one monotonic
budget across native input, direct-child exit and output completion. Catch
{py:exc}`~libvt.errors.RunTimeout` after cleanup to inspect the exact command,
the requested seconds and the direct child's final status. Its
{py:attr}`~libvt.errors.RunTimeout.capture` retains the last published
{py:class}`~libvt.frame.Frame` and bounded transport bytes.

| Phase | What was still pending |
| --- | --- |
| `drain` | Native acceptance of submitted input. |
| `exit` | The direct child's status. Cleanup can terminate that child. |
| `eof` | Natural output EOF. A descendant can retain the terminal after direct exit. |
| `close` | Stream shutdown, including the explicit Windows close-on-exit policy. |

{py:attr}`~libvt.session.Capture.end_reason` tells which side initiated closure.
On Windows the released console can deliver an output-pipe EOF during local
cleanup. In that case `end_reason` is `"closed"` and
{py:attr}`~libvt.session.Capture.eof` is true. Use
{py:attr}`~libvt.errors.RunTimeout.returncode` for the direct child and
{py:attr}`~libvt.errors.RunTimeout.command` for its immutable launch arguments.
Repeated {py:meth}`~libvt.session.Process.kill` and
{py:meth}`~libvt.session.Process.terminate` preserve an already exited child's
status. Both raise {py:exc}`~libvt.errors.ClosedSession` after closing the
handle.

## When the exit status is unavailable

On POSIX, a parent that ignores `SIGCHLD` can discard its child's exit status.
Another reaper can also consume it. In either case,
{py:meth}`~libvt.session.Process.wait_exit` raises
{py:exc}`~libvt.errors.BackendError` with `operation="wait_exit"` and a native
`ChildProcessError` (`ECHILD`). The process’s
{py:attr}`~libvt.session.Process.returncode` stays `None`. Use
{py:meth}`~libvt.session.Process.wait_eof` or
{py:meth}`~libvt.session.Session.wait_closed` to collect the final display and
captured bytes. The same separation applies to
{py:meth}`~libvt.aio.AsyncProcess.wait_exit`.

## Choose what to retain

| Need | Setting or result |
| --- | --- |
| Read an exit status and the latest screen with no raw tail | Supply `raw_limit=0`. {py:class}`~libvt.session.Capture` still counts all output. |
| Send more than the interactive queue can hold | {py:func}`~libvt.session.run` streams input in chunks. {py:class}`~libvt.session.InputDelivery` reports requested and accepted bytes. |
| Check a nonzero exit | {py:meth}`~libvt.session.Completed.check_returncode` raises {py:exc}`~libvt.errors.ProcessFailed` with the result. |
| Read keys before Enter | Configure {py:class}`~libvt.backends.PosixPty` with `mode="cbreak"`. Use {py:class}`~libvt.backends.ConPty` for a Windows child. |

Omitting `input` leaves `result.input_delivery` set to `None`. Passing `b""`
records a delivery with zero requested and accepted bytes. An early close
can leave a partial delivery even when the child exits successfully. The
accepted count excludes terminal replies.

On Linux a descendant retaining the PTY slave can write after its parent exits.
FreeBSD can revoke the controlling terminal at leader exit. Its line discipline
can also emit BEL while accepting cooked input. The raw capture includes those
bytes.

## Read the native pixel dimensions

Supply a {py:class}`~libvt.frame.CellPixels` to {py:func}`~libvt.session.spawn`
when the frontend knows the cell width and height. On a POSIX PTY, the
child can read both the rows and columns and the total pixel dimensions
with `TIOCGWINSZ`. Each native pixel extent tops out at 65,535.
{py:meth}`~libvt.session.Process.resize` preserves omitted metrics. Passing
`cell_pixels=None` clears them and publishes an unknown cell size.

{py:func}`~libvt.aio.open_pty` uses the historical 8 by 16 cell size by
default. Set `cell_pixels` to your renderer's metrics or pass `None`
for an unknown size. A guest that enables `?2048` receives an in-band
size report after an accepted resize.

## Adopt a POSIX child already attached to a PTY

When your launcher already holds a PTY master and an
{py:class}`asyncio.subprocess.Process`, pass both to
{py:class}`~libvt.aio.PtySession`. Entering the session starts reading into the
supplied {py:class}`~libvt.terminal.Terminal`. Close your copy of the slave so
the master can report EOF when the child exits.

```{doctest}
:skipif: __import__("os").name != "posix"

>>> import asyncio, os, sys
>>> from libvt import Terminal
>>> from libvt.aio import PtySession
>>> async def read_existing():
...     master, slave = os.openpty()
...     try:
...         child = await asyncio.create_subprocess_exec(
...             sys.executable, "-c", "print('ready')",
...             stdin=slave, stdout=slave, stderr=slave,
...         )
...     except BaseException:
...         os.close(master)
...         raise
...     finally:
...         os.close(slave)
...     async with PtySession(master_fd=master, process=child, terminal=Terminal()) as session:
...         frame = await session.wait_for("ready", timeout=30)
...         return frame.lines[0], await child.wait()
>>> asyncio.run(read_existing())
('ready', 0)
```

Once constructed, the session owns the master and the child. You can control
when it begins reading and how it finishes a write.

* **Start reading.** To catch the first output, schedule
  {py:meth}`~libvt.aio.PtySession.wait_for` before
  {py:meth}`~libvt.aio.PtySession.start`. The first input operation also starts
  a prepared session.
* **Drain a write.** With a zero write high-water mark,
  {py:meth}`~libvt.aio.PtySession.drain` waits until the master accepts every
  queued byte. The child can read those bytes later. If close abandons a suffix,
  the pending drain raises {py:exc}`OSError` with `errno.ECANCELED`.
* **Close the session.** {py:meth}`~libvt.aio.PtySession.aclose` reaps the
  child, drains buffered output and closes the master once. Concurrent or
  cancelled callers wait for that cleanup. The terminal retains its final
  {py:class}`~libvt.frame.Frame`.

Closing the last slave while handling a buffered frame sets
{py:attr}`~libvt.aio.PtySession.eof`. A caller that keeps a slave open can still
use it after closing the session.

## Closing with ignored child signals on macOS

On macOS, if the host ignores `SIGCHLD` while another child is alive,
{py:meth}`~libvt.session.Process.close` can wait for that other child to exit.
Keep the default signal disposition when using concurrent native children.

## Windows ConPTY caveats

{func}`~libvt.session.spawn` and {func}`~libvt.aio.spawn` use Windows ConPTY on
Windows 10 version 1809 or newer (`CreatePseudoConsole`):

- **Geometry bounds.** ConPTY caps `rows` and `cols` at `32,767`, compared to
  `65,535` on POSIX PTYs.
- **Stream translation.** ConPTY normalizes and re-emits console output as a
  synthetic VT stream, so chunk boundaries, cursor choreography, and trailing
  sequences differ from raw POSIX PTY output.
- **Async PTY helper.** {func}`~libvt.aio.open_pty` is POSIX-only; use
  {func}`~libvt.session.spawn` or {func}`~libvt.aio.spawn` for cross-platform
  children.

## Prepare a child environment

{py:func}`~libvt.backends.clean_environment` makes an explicit launch mapping
for a nested terminal. Pass the configured profile's `identity.term` to
advertise its terminfo entry. Outer pane identifiers and size hints are removed.
`PATH`, locale and `NO_COLOR` remain available to the application.

```{doctest}
>>> import sys
>>> from libvt import Config, run
>>> from libvt.backends import clean_environment
>>> from libvt.profiles import GHOSTTY
>>> config = Config(profile=GHOSTTY)
>>> env = clean_environment({"TMUX_PANE": "%3", "NO_COLOR": "1"}, term=config.profile.identity.term)
>>> command = [sys.executable, "-c", "import os; print(os.getenv('TERM'), os.getenv('TMUX_PANE'))"]
>>> finished = run(command, config=config, env=env, check=True, timeout=20)
>>> finished.frame.lines[0]
'xterm-ghostty None'
```

{py:func}`~libvt.session.spawn` and {py:func}`~libvt.aio.spawn` also accept a
caller-supplied mapping verbatim, including an empty mapping. With `env=None`
they copy the parent at launch, select the profile's `TERM`, set
`TERM_PROGRAM=libvt`, and remove `TERM_PROGRAM_VERSION`, `VTE_VERSION`
and `COLORTERM`.
