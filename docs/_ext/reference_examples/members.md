# Member examples

## `Observer.initial`

Subscribe with {py:meth}`~libvt.terminal.Terminal.observe`. The starting frame
is available immediately. Advancing the iterator updates
{py:attr}`Observer.last`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"ready")
>>> with term.observe() as seen:
...     term.feed(b"!")
...     print(seen.initial.text, next(seen).text, seen.last.text)
ready ready! ready!
```

% end

## `Observer.wait_for`

If a bounded reader falls behind, {py:exc}`~libvt.errors.ObservationGap` carries
its last delivered revision and a recovery frame. Register a new observer to
follow subsequent output. Its {py:attr}`Observer.initial` can already be newer
than the gap baseline if more output arrived.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.errors import ObservationGap
>>> term = Terminal(rows=1, cols=4)
>>> with term.observe(capacity=1) as seen:
...     term.feed(b"A")
...     term.feed(b"B")
...     try:
...         seen.wait_for("A", timeout=0)
...     except ObservationGap as gap:
...         print(gap.last_revision == seen.initial.revision, gap.baseline.text)
True AB
>>> with term.observe() as fresh:
...     term.feed(b"C")
...     print(fresh.initial.text, fresh.wait_for("ABC", timeout=0).text)
AB ABC
```

% end

## `Observer.wait_for_next`

Ignore an already-published initial frame and wait strictly for the next
matching publication.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.errors import WaitTimeout
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"ACK 0")
>>> with term.observe() as seen:
...     try:
...         seen.wait_for_next("ACK", timeout=0)
...     except WaitTimeout:
...         pass
...     term.feed(b"\rACK 1")
...     print(seen.wait_for_next("ACK", timeout=0).text)
ACK 1
```

% end

## `AsyncObserver.wait_for_next`

Ignore the initial publication and await a subsequent matching publication.

```{doctest}
>>> import asyncio
>>> from libvt import aio
>>> async def sample():
...     reader = asyncio.StreamReader()
...     reader.feed_data(b"ACK 0")
...     async with aio.attach(reader, rows=1, cols=8) as session:
...         await session.wait_for("ACK 0")
...         async with session.observe() as seen:
...             reader.feed_data(b"\rACK 1")
...             return (await seen.wait_for_next("ACK", timeout=2)).text
>>> asyncio.run(sample())
'ACK 1'
```

% end

## `Observer.wait_for_appearance`

A slower subscriber can still see a flash after another reader has consumed
it and the screen has changed. Each {py:meth}`~libvt.terminal.Terminal.feed`
below ends with a published frame.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"idle")
>>> with term.observe() as fast, term.observe() as slow:
...     term.feed(b"\rflash")
...     first = fast.wait_for_appearance("flash", timeout=0)
...     term.feed(b"\ridle\x1b[K")
...     later = slow.wait_for_appearance("flash", timeout=0)
>>> first is later, later.text, term.frame.text
(True, 'flash', 'idle')
```

% end

## `Frame.at_abs`

Writing a third line on a two-row terminal moves the first into
{py:attr}`Frame.history`. Absolute row 0 and viewport index 0 now refer to
different rows. {py:meth}`Frame.viewport_row` returns the visible index or
`None` for an offscreen row.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"one\r\ntwo\r\nthree")
>>> frame = term.frame
>>> frame.at_abs(0).text, frame[0].text
('one', 'two')
>>> frame.viewport_row(0), frame.viewport_row(1), frame.scrolled_total
(None, 0, 1)
>>> frame.at_abs(3)
Traceback (most recent call last):
...
IndexError: absolute row 3 is outside the retained rows
```

% end

## `Frame.viewport`

Draw a saved viewport one row into history, or use {py:attr}`Frame.retained`
to read every captured row in order. A large offset stops at the oldest
retained row. The original publication keeps its visible lines.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"red\r\ngreen\r\nblue")
>>> frame = term.frame
>>> frame.viewport(1).lines, frame.lines
(('red', 'green'), ('green', 'blue'))
>>> frame.viewport(999).lines == frame.viewport(1).lines
True
>>> frame.retained.lines
('red', 'green', 'blue')
```

% end

## `View.scroll`

A scrolled view keeps its position as new lines arrive. Call
{py:meth}`View.follow` to return to the newest output.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"one\r\ntwo\r\nthree")
>>> view = term.open_view()
>>> view.scroll(1)
>>> term.feed(b"\r\nfour")
>>> view.frame.lines, term.frame.lines
(('one', 'two'), ('three', 'four'))
>>> view.follow()
>>> view.frame.lines
('three', 'four')
```

% end

## `Terminal.working_frame`

During a synchronized update the guest may already have drawn text missing from
{py:attr}`Terminal.frame`. Read the working screen explicitly to inspect it.
Ending the update publishes the completed result to observers.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"old")
>>> term.feed(b"\x1b[?2026h\rnew")
>>> term.frame.text, term.working_frame().text
('old', 'new')
>>> term.feed(b"\x1b[?2026l")
>>> term.frame.text
'new'
```

% end

## `Terminal.take_replies`

Feed a cursor-position query across reads. The guest receives a one-based
row and column after the final byte completes the query. Each call to
{py:meth}`Terminal.take_replies` drains the pending bytes once. See the
{doc}`split input recipe </examples/parsing-styling/parser-chunking>`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=6)
>>> term.feed(b"ab\r\nx\x1b[6")
>>> term.parser_state, term.take_replies()
('csi', b'')
>>> term.feed(b"n")
>>> term.take_replies(), term.take_replies()
(b'\x1b[2;2R', b'')
```

% end

## `AsyncTerminalStream.pump_once`

Supply an asyncio reader and process one read at a time. A true result means
bytes arrived. At EOF, the completed {py:attr}`AsyncTerminalStream.frame`
remains available. The {doc}`attached streams guide </topics/attached-streams>`
also continues a partially parsed terminal.

```{doctest}
>>> import asyncio
>>> from libvt.aio import AsyncTerminalStream
>>> async def read_status():
...     reader = asyncio.StreamReader()
...     stream = AsyncTerminalStream(reader, rows=1, cols=8)
...     reader.feed_data(b"CHECK")
...     reader.feed_eof()
...     try:
...         first = await stream.pump_once()
...         last = await stream.pump_once()
...         return first, last, stream.eof, stream.frame.text
...     finally:
...         await stream.aclose()
>>> asyncio.run(read_status())
(True, False, True, 'CHECK')
```

% end
