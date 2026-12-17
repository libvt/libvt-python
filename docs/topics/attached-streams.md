(topics-sync-and-asyncio)=

# Attach asyncio streams

{py:func}`~libvt.aio.attach` feeds a caller's reader into an emulator. The
{doc}`stream recipe </examples/subprocesses-async/aio-stream-transport>` shows a
writable attachment.

## Choose an async handle

| Handle | Opened via | Platform | Owns | When to use |
| --- | --- | --- | --- | --- |
| {class}`~libvt.aio.AsyncProcess` | {func}`~libvt.aio.spawn` | POSIX PTY & ConPTY | Child process + private `Terminal` | Drive a command interactively with `asyncio` |
| {class}`~libvt.aio.PtySession` | {func}`~libvt.aio.open_pty`, `PtySession(...)` | POSIX only | Child process or transferred master fd + `Terminal` | Control `tty_mode`, `open_pty()` pidfd group signals, or `start()`/`drain()` |
| {class}`~libvt.aio.AsyncReadSession` | {func}`~libvt.aio.attach` (no writer) | Any `asyncio` host | Fresh private `Terminal` | Observe output and wait on publications from a `Reader` |
| {class}`~libvt.aio.AsyncWriteSession` | {func}`~libvt.aio.attach` (with required `writer`) | Any `asyncio` host | Fresh private `Terminal` (+ `writer` if `own_transport=True`) | Bidirectional `Reader`/`Writer` with ordered replies |
| {class}`~libvt.aio.AsyncTerminalStream` | `AsyncTerminalStream(...)` | Any `asyncio` host | Fresh `Terminal` when omitted (borrows caller `Terminal`) + optional `writer` | Continue an existing `Terminal` or drive reads with `pump_once()` |

## Read through EOF

```{doctest}
>>> import asyncio
>>> from libvt import aio
>>> async def read_screen():
...     reader = asyncio.StreamReader()
...     reader.feed_data(b"READY\r\nOK")
...     reader.feed_eof()
...     async with aio.attach(reader, rows=2, cols=8) as session:
...         return (await session.wait_eof(timeout=10)).lines
>>> asyncio.run(read_screen())
('READY', 'OK')
```

## Observe a frame before the next paint

Enter {py:meth}`~libvt.aio.AsyncReadSession.observe` before feeding the reader.
{py:meth}`~libvt.aio.AsyncObserver.wait_for_appearance` returns the short-lived
publication even after the terminal publishes the following repaint.

```{doctest}
>>> import asyncio
>>> from libvt import aio
>>> async def first_paint():
...     reader = asyncio.StreamReader()
...     async with aio.attach(reader, rows=1, cols=6) as session:
...         async with session.observe() as frames:
...             reader.feed_data(b"\x1b[?2026hYES\x1b[?2026l\x1b[?2026h\rNO!\x1b[?2026l")
...             reader.feed_eof()
...             earlier = await frames.wait_for_appearance("YES", timeout=10)
...             final = await session.wait_eof(timeout=10)
...             return earlier.text, final.text
>>> asyncio.run(first_paint())
('YES', 'NO!')
```

## Choose who closes the writer

With only a reader, {py:class}`~libvt.aio.AsyncReadSession` observes output and
consumes device replies locally. Supply a {py:class}`~libvt.aio.Writer` to send
input and guest replies. A borrowed writer remains open when the context exits.
Use `own_transport=True` when the session should close and await it.

{py:meth}`~libvt.aio.AsyncReadSession.wait_eof` can return while a writer is
draining. {py:meth}`~libvt.aio.AsyncReadSession.wait_closed` includes the final
write and owned-writer cleanup. An explicit close can abandon queued input.
{py:exc}`~libvt.errors.BackendError` carries the transport exception and
capture.

A byte writer may return the length of the prefix accepted by `write()`.
Both attached stream APIs call `drain()` before submitting the unwritten
suffix. An asyncio writer returning `None` accepts all offered bytes.
{py:class}`~libvt.testing.ScriptedTransport` lets a test grant individual write
credits or refuse a resize while the process session keeps reading output.

## Continue an existing terminal one read at a time

{py:class}`~libvt.aio.AsyncTerminalStream` accepts an existing
{py:class}`~libvt.terminal.Terminal`. Use
{py:meth}`~libvt.aio.AsyncTerminalStream.pump_once` to advance the parser
manually. Concurrent callers share one read.
{py:meth}`~libvt.aio.AsyncTerminalStream.wait_for` can also drive the reader.
When its last foreground waiter times out, another caller can use the reader.

```{doctest}
>>> import asyncio
>>> from libvt import Terminal
>>> from libvt.aio import AsyncTerminalStream
>>> async def continue_read():
...     terminal = Terminal(rows=1, cols=8)
...     terminal.feed(b"\x1b[3")
...     reader = asyncio.StreamReader()
...     reader.feed_data(b"2mOK")
...     reader.feed_eof()
...     stream = AsyncTerminalStream(reader, terminal=terminal)
...     try:
...         assert await stream.pump_once()
...         return stream.frame.text, stream.frame[0, 0].style.fg, stream.eof
...     finally:
...         await stream.aclose()
>>> asyncio.run(continue_read())
('OK', <AnsiColor.GREEN: 2>, True)
```

With an optional writer, {py:meth}`~libvt.aio.AsyncTerminalStream.send` orders
user input after terminal replies.
{py:meth}`~libvt.terminal.Terminal.enqueue_reply` queues an explicit host reply
within the terminal's byte budget. A prepared successor claims the reply
connection on its first read, start or send after the previous owner closes.
{py:meth}`~libvt.aio.AsyncTerminalStream.aclose` closes the supplied writer. To
borrow a writer with a fresh emulator, pass it to {py:func}`~libvt.aio.attach`.
