.. example-for:: session/argv

Pass arguments as separate strings. Empty arguments and embedded spaces are preserved by the native launcher.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> code = "import sys; print(repr(sys.argv[1:]), flush=True)"
   >>> result = run([sys.executable, "-c", code, "", "two words"], rows=3, cols=40)
   >>> result.args[-2:], "['', 'two words']" in result.frame.text
   (('', 'two words'), True)

.. example-for:: session/capture

Choose a small raw-byte budget for a real child. The rendered frame keeps the text while :attr:`Capture.raw_tail` stays bounded, including any host-generated terminal bytes.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> result = run([sys.executable, "-c", "print('long-label', flush=True)"], raw_limit=3)
   >>> cap = result.capture
   >>> "long-label" in cap.frame.text, len(cap.raw_tail), cap.raw_total > len(cap.raw_tail)
   (True, 3, True)

.. example-for:: session/completed

Inspect the nonzero exit code without losing the final publication. :meth:`Completed.check_returncode` raises with the same completed result.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> from libvt.errors import ProcessFailed
   >>> code = "print('stopped', flush=True); raise SystemExit(7)"
   >>> done = run([sys.executable, "-c", code], rows=3, cols=16)
   >>> try:
   ...     done.check_returncode()
   ... except ProcessFailed as failure:
   ...     print(failure.returncode, failure.result is done, "stopped" in done.frame.text)
   7 True True

.. example-for:: session/inputdelivery

Supply raw input to a child that acknowledges a line. The returned counts describe bytes accepted by the transport writer.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> cmd = [sys.executable, "-c", "print('ACK ' + input(), flush=True)"]
   >>> result = run(cmd, input=b"ab\r", rows=4, cols=16, timeout=10)
   >>> delivery = result.input_delivery
   >>> (delivery.requested_bytes, delivery.accepted_bytes, delivery.complete), "ACK ab" in result.frame.text
   ((3, 3, True), True)

.. example-for:: session/process

Keep the captured prompt before sending a line. The child acknowledges the submitted text on a later publication.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> code = "print('Ready', flush=True); print('Saved ' + input(), flush=True)"
   >>> with spawn([sys.executable, "-c", code], rows=4, cols=20) as child:
   ...     prompt = child.wait_for("Ready")
   ...     child.send_line("Ada")
   ...     answer = child.wait_for("Saved Ada")
   >>> "Saved Ada" in prompt.text, "Saved Ada" in answer.text
   (False, True)

.. example-for:: session/process/manage-the-native-child

Wait for direct-child status, then close the output channel and read its final publication through :meth:`~libvt.session.Session.wait_closed`.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> code = "print('final', flush=True); raise SystemExit(3)"
   >>> with spawn([sys.executable, "-c", code], rows=3, cols=12) as child:
   ...     status = child.wait_exit(timeout=10)
   ...     cap = child.wait_closed(timeout=10)
   >>> status, "final" in cap.frame.text, cap.raw_total > 0
   (3, True, True)

.. example-for:: session/process/send-input

Submit text and an Enter key separately, then drain the native writer. The guest confirms the complete line.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> code = "print('Name?', flush=True); print('got ' + input(), flush=True)"
   >>> with spawn([sys.executable, "-c", code], rows=4, cols=20) as child:
   ...     prompt = child.wait_for("Name?")
   ...     child.send_text("Ada")
   ...     child.send_key("enter")
   ...     child.drain(timeout=10)
   ...     accepted = child.wait_for("got Ada")
   >>> "Name?" in prompt.text, "got Ada" in accepted.text
   (True, True)

.. example-for:: session/run

Collect a one-shot command's screen and status together. No interaction loop is needed to read its final frame.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> job = run([sys.executable, "-c", "print('build OK', flush=True)"], rows=3, cols=12, check=True)
   >>> job.returncode, "build OK" in job.frame.text
   (0, True)

.. example-for:: session/runoptions

Set a one-shot deadline and retain zero raw bytes. The total still records that output arrived.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> from libvt.session import RunOptions
   >>> options: RunOptions = {"raw_limit": 0, "timeout": 10, "rows": 2, "cols": 8}
   >>> result = run([sys.executable, "-c", "print('OK', flush=True)"], **options)
   >>> result.capture.raw_tail, result.capture.raw_total > 0, tuple(result.frame.size)
   (b'', True, (2, 8))

.. example-for:: session/session

Write a reader that accepts the base :class:`Session`. Its current-frame wait works even after the direct child has exited.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> from libvt.session import Session
   >>> def read_final(owner: Session) -> bool:
   ...     return "DONE" in owner.wait_for("DONE", timeout=10).text
   >>> with spawn([sys.executable, "-c", "print('DONE', flush=True)"]) as child:
   ...     found = read_final(child)
   >>> found
   True

.. example-for:: session/source

A native result identifies the selected backend and advertised terminal type. The same metadata stays available on the capture after cleanup.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> done = run([sys.executable, "-c", "pass"])
   >>> source = done.capture.source
   >>> source.backend in {"posix-pty", "conpty"}, source.term
   (True, 'xterm-256color')

.. example-for:: session/spawn

Open the native child as a context manager, see its prompt and let the child supply the acknowledgment.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> command = [sys.executable, "-c", "print('GO', flush=True); print('RUN ' + input(), flush=True)"]
   >>> with spawn(command, rows=4, cols=20) as process:
   ...     ready = process.wait_for("GO")
   ...     process.send_line("task")
   ...     final = process.wait_for("RUN task")
   >>> "GO" in ready.text, "RUN task" in final.text
   (True, True)

.. example-for:: session/spawnoptions

Keep a common native viewport configuration for launches. Inspect the geometry from inside the lifecycle context.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> from libvt.session import SpawnOptions
   >>> opts: SpawnOptions = {"rows": 3, "cols": 12, "raw_limit": 32}
   >>> with spawn([sys.executable, "-c", "print('ready', flush=True)"], **opts) as child:
   ...     observed = child.wait_for("ready")
   >>> tuple(observed.size), observed.find("ready")[0].text
   ((3, 12), 'ready')

.. example-for:: aio/asyncobserver

Register a reader before two synchronized paints arrive in one read. It can return the earlier publication after the display has advanced.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> async def sample():
   ...     reader = asyncio.StreamReader()
   ...     async with aio.attach(reader, rows=1, cols=6) as session:
   ...         async with session.observe() as seen:
   ...             reader.feed_data(b"\x1b[?2026hA\x1b[?2026l\x1b[?2026h\rB\x1b[?2026l")
   ...             reader.feed_eof()
   ...             earlier = await seen.wait_for("A")
   ...             final = await session.wait_eof(timeout=5)
   ...             return earlier.text, final.text
   >>> asyncio.run(sample())
   ('A', 'B')

.. example-for:: aio/asyncprocess

Observe a native child from the event loop, send a line and keep its acknowledgment.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     code = "print('ID?', flush=True); print('OK ' + input(), flush=True)"
   ...     async with aio.spawn([sys.executable, "-c", code], rows=4, cols=16) as child:
   ...         await child.wait_for("ID?")
   ...         await child.send_line("42")
   ...         seen = await child.wait_for("OK 42")
   ...         return "OK 42" in seen.text
   >>> asyncio.run(sample())
   True

.. example-for:: aio/asyncprocess/manage-the-native-child

Await direct exit separately from the completed capture. The captured final text stays readable after the async context closes.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     cmd = [sys.executable, "-c", "print('TAIL', flush=True); raise SystemExit(4)"]
   ...     async with aio.spawn(cmd, rows=3, cols=12) as child:
   ...         status = await child.wait_exit(timeout=10)
   ...         capture = await child.wait_closed(timeout=10)
   ...         return status, "TAIL" in capture.frame.text
   >>> asyncio.run(sample())
   (4, True)

.. example-for:: aio/asyncprocess/send-input

Prepare a line with two input events and drain it. The child acknowledges its decoded text.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     code = "print('INPUT', flush=True); print('signed ' + input(), flush=True)"
   ...     async with aio.spawn([sys.executable, "-c", code], rows=4, cols=18) as child:
   ...         await child.wait_for("INPUT")
   ...         await child.send_text("Ada")
   ...         await child.send_key("enter")
   ...         await child.drain(timeout=10)
   ...         return "signed Ada" in (await child.wait_for("signed Ada")).text
   >>> asyncio.run(sample())
   True

.. example-for:: aio/asyncreadsession

A reader-only session consumes an existing byte stream. After EOF its capture includes the viewport and the bounded raw-byte tail.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> async def sample():
   ...     reader = asyncio.StreamReader()
   ...     reader.feed_data(b"status")
   ...     reader.feed_eof()
   ...     async with aio.attach(reader, rows=1, cols=8, raw_limit=3) as session:
   ...         cap = await session.wait_closed(timeout=5)
   ...         return cap.frame.text, cap.raw_tail, cap.raw_total
   >>> asyncio.run(sample())
   ('status', b'tus', 6)

.. example-for:: aio/asyncsession

A function using the shared prepared-session protocol can wait for the same visible condition on a stream or an owned POSIX terminal.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> async def wait_ready(owner: aio.AsyncSession):
   ...     await owner.wait_for("YES")
   ...     return owner.terminal.frame.text
   >>> async def sample():
   ...     reader = asyncio.StreamReader()
   ...     reader.feed_data(b"YES")
   ...     reader.feed_eof()
   ...     stream = aio.AsyncTerminalStream(reader, rows=1, cols=4)
   ...     try:
   ...         return await wait_ready(stream)
   ...     finally:
   ...         await stream.aclose()
   >>> asyncio.run(sample())
   'YES'

.. example-for:: aio/asyncterminalstream

Use a caller-supplied terminal to continue a split escape sequence across a prepared stream.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> async def sample():
   ...     from libvt import Terminal
   ...     term = Terminal(rows=1, cols=5)
   ...     term.feed(b"\x1b[1")
   ...     reader = asyncio.StreamReader()
   ...     reader.feed_data(b"mOK")
   ...     reader.feed_eof()
   ...     stream = aio.AsyncTerminalStream(reader, terminal=term)
   ...     try:
   ...         await stream.start()
   ...         return stream.frame.text, stream.frame[0, 0].style.bold
   ...     finally:
   ...         await stream.aclose()
   >>> asyncio.run(sample())
   ('OK', True)

.. example-for:: aio/asyncterminalstream/send-input-and-replies

Send a key into an attached pipe with a prepared stream. The child reads one byte and prints its decimal code.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     child = await asyncio.create_subprocess_exec(
   ...         sys.executable, "-c", "import sys; print(sys.stdin.buffer.read(1)[0])",
   ...         stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
   ...     stream = aio.AsyncTerminalStream(child.stdout, child.stdin, rows=2, cols=6)
   ...     try:
   ...         stream.send_key("tab")
   ...         await stream.drain()
   ...         await stream.start()
   ...         return (await child.wait()), stream.frame[0].text
   ...     finally:
   ...         await stream.aclose()
   >>> asyncio.run(sample())
   (0, '9')

.. example-for:: aio/asyncwritesession

Attach both sides of a child's standard pipes. Write a byte and observe the response it produces.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     child = await asyncio.create_subprocess_exec(
   ...         sys.executable, "-c", "import sys; print('ACK ' + sys.stdin.read(1))",
   ...         stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
   ...     async with aio.attach(child.stdout, child.stdin, own_transport=True) as session:
   ...         await session.send_text("Q")
   ...         await session.drain()
   ...         frame = await session.wait_for("ACK Q")
   ...     return await child.wait(), "ACK Q" in frame.text
   >>> asyncio.run(sample())
   (0, True)

.. example-for:: aio/attach

Feed a read-only asyncio connection, then close its input. The returned session preserves its final frame and reports the wire EOF.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> async def sample():
   ...     reader = asyncio.StreamReader()
   ...     async with aio.attach(reader, rows=1, cols=8) as session:
   ...         reader.feed_data(b"done")
   ...         reader.feed_eof()
   ...         frame = await session.wait_eof(timeout=5)
   ...         return frame.text, session.eof
   >>> asyncio.run(sample())
   ('done', True)

.. example-for:: aio/reader

An asyncio StreamReader satisfies the byte-reader contract. Reading it through EOF preserves the final short chunk.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> async def drain_chunks(source: aio.Reader):
   ...     return await source.read(2), await source.read(2), await source.read(2)
   >>> async def sample():
   ...     reader = asyncio.StreamReader()
   ...     reader.feed_data(b"abc")
   ...     reader.feed_eof()
   ...     return await drain_chunks(reader)
   >>> asyncio.run(sample())
   (b'ab', b'c', b'')

.. example-for:: aio/replywriter

Supply a writer for terminal replies. A guest on ordinary pipes queries its cursor, reads the first reply byte and prints its value.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     code = "import os; os.write(1,b'\\x1b[6n'); print(os.read(0,1)[0])"
   ...     child = await asyncio.create_subprocess_exec(
   ...         sys.executable, "-c", code, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
   ...     async with aio.attach(child.stdout, child.stdin, own_transport=True) as session:
   ...         frame = await session.wait_eof(timeout=5)
   ...     return await child.wait(), frame[0].text
   >>> asyncio.run(sample())
   (0, '27')

.. example-for:: aio/run

Read the one-shot result of an asynchronous native launch, including the viewport retained after cleanup.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     result = await aio.run([sys.executable, "-c", "print('batch', flush=True)"],
   ...                            rows=3, cols=12, check=True, timeout=10)
   ...     return result.returncode, "batch" in result.frame.text
   >>> asyncio.run(sample())
   (0, True)

.. example-for:: aio/spawn

Use a real native session in an async context. A saved frame remains valid after context exit.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def sample():
   ...     code = "print('starting', flush=True)"
   ...     async with aio.spawn([sys.executable, "-c", code], rows=3, cols=12) as child:
   ...         saved = await child.wait_for("starting")
   ...     return tuple(saved.size), "starting" in saved.text
   >>> asyncio.run(sample())
   ((3, 12), True)

.. example-for:: aio/writer

A subprocess StreamWriter can be passed to a function that accepts the :class:`Writer` protocol. Drain sends the bytes before the child's response is read.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> import sys
   >>> async def write_byte(target: aio.Writer):
   ...     target.write(b"Z")
   ...     await target.drain()
   >>> async def sample():
   ...     child = await asyncio.create_subprocess_exec(
   ...         sys.executable, "-c", "import sys; print(sys.stdin.buffer.read(1).hex())",
   ...         stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
   ...     await write_byte(child.stdin)
   ...     wire = await child.stdout.read()
   ...     child.stdin.close()
   ...     await child.stdin.wait_closed()
   ...     return await child.wait(), wire.strip()
   >>> asyncio.run(sample())
   (0, b'5a')
