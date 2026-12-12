.. example-for:: aio/open-pty

On POSIX, start a guest with a controlling terminal and retain its publication after the context reaps the process.

.. doctest::

   >>> import asyncio, os, sys
   >>> from libvt import aio
   >>> async def sample():
   ...     argv = [sys.executable, "-c", "import os; print(os.isatty(1), flush=True)"]
   ...     async with aio.open_pty(argv, rows=2, cols=8) as child:
   ...         await child.wait_for("True", timeout=10)
   ...         return child.frame[0].text
   >>> if os.name == "posix":
   ...     assert asyncio.run(sample()) == 'True'

.. example-for:: aio/ptyoptions

Supply typed options to a POSIX async terminal. The size seen by the emulated frame matches the dimensions in the child's own TTY report.

.. doctest::

   >>> import asyncio, os, sys
   >>> from libvt import aio
   >>> async def sample():
   ...     argv = [sys.executable, "-c", "import os; print(os.get_terminal_size().columns)"]
   ...     opts: aio.PtyOptions = {"rows": 3, "cols": 16, "tty_mode": "cooked"}
   ...     async with aio.open_pty(argv, **opts) as child:
   ...         await child.wait_for("16", timeout=10)
   ...         return tuple(child.frame.size), child.frame[0].text
   >>> if os.name == "posix":
   ...     assert asyncio.run(sample()) == ((3, 16), '16')

.. example-for:: aio/ptysession

Queue one complete line in a POSIX PTY, drain it and wait for the guest's acknowledgment.

.. doctest::

   >>> import asyncio, os, sys
   >>> from libvt import aio
   >>> async def sample():
   ...     code = "print('Ready', flush=True); print('ACK ' + input(), flush=True)"
   ...     async with aio.open_pty([sys.executable, "-c", code], rows=4, cols=16) as child:
   ...         await child.wait_for("Ready", timeout=10)
   ...         child.send_line("42")
   ...         await child.drain()
   ...         await child.wait_for("ACK 42", timeout=10)
   ...         return "ACK 42" in child.frame.text
   >>> if os.name == "posix":
   ...     assert asyncio.run(sample()) == True

.. example-for:: aio/ptyterminal

Record events from the first POSIX child byte. A title sent before READY is still available on the terminal when the parent drains events.

.. doctest::

   >>> import asyncio, os, sys
   >>> from libvt import aio
   >>> async def sample():
   ...     from libvt.events import TitleChanged
   ...     code = "import os; os.write(1,b'\\x1b]2;Build\\x07READY')"
   ...     async with aio.open_pty([sys.executable, "-c", code], record_events=True) as child:
   ...         await child.wait_for("READY", timeout=10)
   ...         titles = [e.title for e in child.terminal.drain_events() if isinstance(e, TitleChanged)]
   ...         return titles, child.terminal.frame.title
   >>> if os.name == "posix":
   ...     assert asyncio.run(sample()) == (['Build'], 'Build')

.. example-for:: aio/ttymode

A raw POSIX PTY can deliver one byte to the child before a newline. The child acknowledges its hex value.

.. doctest::

   >>> import asyncio, os, sys
   >>> from libvt import aio
   >>> async def sample():
   ...     code = "import os; os.write(1,b'READ'); print(os.read(0,1).hex(),flush=True)"
   ...     mode: aio.TtyMode = "raw"
   ...     async with aio.open_pty([sys.executable, "-c", code], tty_mode=mode) as child:
   ...         await child.wait_for("READ", timeout=10)
   ...         child.send(b"Z")
   ...         await child.drain()
   ...         await child.wait_for("5a", timeout=10)
   ...         return "5a" in child.frame.text
   >>> if os.name == "posix":
   ...     assert asyncio.run(sample()) == True

.. example-for:: errors/backenderror

Keep the last good publication when an attached transport's read fails. The error records the owner, operation and original exception.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> from libvt.errors import BackendError
   >>> async def broken_read():
   ...     source = asyncio.StreamReader()
   ...     source.set_exception(OSError("link lost"))
   ...     try:
   ...         async with aio.attach(source, rows=1, cols=5) as feed:
   ...             await feed.wait_closed(timeout=2)
   ...     except BackendError as error:
   ...         return error.operation, tuple(error.capture.frame.size), type(error.__cause__).__name__
   >>> asyncio.run(broken_read())
   ('read', (1, 5), 'OSError')

.. example-for:: errors/checkpointerror

Refuse an incomplete CSI under a recipient's stricter continuation budget. The live source can still complete the cursor query.

.. doctest::

   >>> from libvt import Config, Limits, Terminal
   >>> from libvt.errors import CheckpointError
   >>> term = Terminal(rows=1, cols=4, config=Config(limits=Limits(max_continuation_bytes=16)))
   >>> term.feed(b"\x1b[6")
   >>> try:
   ...     Terminal.resume(term.checkpoint(), limits=Limits(max_continuation_bytes=0))
   ... except CheckpointError:
   ...     term.feed(b"n")
   >>> term.take_replies()
   b'\x1b[1;1R'

.. example-for:: errors/closedsession

After leaving a native context, submitting further text reports that its transport is closed.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> from libvt.errors import ClosedSession
   >>> with spawn([sys.executable, "-c", "pass"]) as child:
   ...     code = child.wait_exit(timeout=10)
   >>> try:
   ...     child.send_text("late")
   ... except ClosedSession:
   ...     print("closed", code)
   closed 0

.. example-for:: errors/endofstream

Distinguish a missed condition at EOF from an idle timeout. The exception exposes the last publication and actual raw bytes.

.. doctest::

   >>> import asyncio
   >>> from libvt import aio
   >>> from libvt.errors import EndOfStream
   >>> async def await_missing():
   ...     reader = asyncio.StreamReader()
   ...     reader.feed_data(b"final")
   ...     reader.feed_eof()
   ...     async with aio.attach(reader, rows=1, cols=6) as session:
   ...         try:
   ...             await session.wait_for("absent", timeout=2)
   ...         except EndOfStream as error:
   ...             return error.eof, error.frame.text, error.capture.raw_tail
   >>> asyncio.run(await_missing())
   (True, 'final', b'final')

.. example-for:: errors/expiredbookmark

A match from before a hard reset cannot become a new bookmark. Capture a fresh match after restoring the display.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import ExpiredBookmark
   >>> t = Terminal(rows=1, cols=5)
   >>> t.feed(b"A")
   >>> view = t.open_view()
   >>> old, = view.frame.find("A")
   >>> t.reset()
   >>> try:
   ...     view.bookmark(old)
   ... except ExpiredBookmark:
   ...     print("capture the new content")
   capture the new content

.. example-for:: errors/foreignsourceerror

A view cannot create a bookmark for a match supplied by an unrelated terminal, even when the visible text is identical.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import ForeignSourceError
   >>> a, b = Terminal(rows=1, cols=5), Terminal(rows=1, cols=5)
   >>> a.feed(b"X")
   >>> b.feed(b"X")
   >>> try:
   ...     a.open_view().bookmark(b.frame.find("X")[0])
   ... except ForeignSourceError:
   ...     print("different terminals")
   different terminals

.. example-for:: errors/incompleterecording

Report a missing replay mark while keeping earlier marks available.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import IncompleteRecording
   >>> term = Terminal(rows=1, cols=4)
   >>> with term.record() as journal:
   ...     term.feed(b"OK")
   ...     journal.mark("done", frame=term.frame)
   >>> try:
   ...     journal.replay(to="later")
   ... except IncompleteRecording:
   ...     print(journal.marks, journal.replay(to="done").frame.text)
   ('done',) OK

.. example-for:: errors/limitexceeded

Under strict policy a reply budget can reject a complete device query. Inspect the category and byte offset carried by the exception.

.. doctest::

   >>> from libvt import Config, Limits, Policy, Terminal
   >>> from libvt.errors import LimitExceeded
   >>> rules = Config(policy=Policy(strict=True), limits=Limits(max_reply_bytes=3))
   >>> term = Terminal(rows=1, cols=4, config=rules)
   >>> try:
   ...     term.feed(b"\x1b[6n")
   ... except LimitExceeded as error:
   ...     print(error.family, error.offset, error.detail)
   limit 4 reply byte budget

.. example-for:: errors/observationgap

A subscription that can retain only one publication loses continuity after two updates. Read the recovery frame from the exception.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import ObservationGap
   >>> term = Terminal(rows=1, cols=4)
   >>> with term.observe(capacity=1) as watcher:
   ...     term.feed(b"A")
   ...     term.feed(b"B")
   ...     try:
   ...         next(watcher)
   ...     except ObservationGap as gap:
   ...         print(gap.last_revision == watcher.initial.revision, gap.baseline.text)
   True AB

.. example-for:: errors/processfailed

Request a checked nonzero command. Its exception keeps the argument tuple, direct return code and diagnostic screen.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> from libvt.errors import ProcessFailed
   >>> argv = [sys.executable, "-c", "print('bad', flush=True); raise SystemExit(5)"]
   >>> try:
   ...     run(argv, rows=3, cols=8, check=True)
   ... except ProcessFailed as error:
   ...     print(error.returncode, error.result.args == tuple(argv), "bad" in error.result.frame.text)
   5 True True

.. example-for:: errors/protocolerror

Catch a protocol-family failure at a strict parser boundary and use its byte offset to locate the bad OSC in a recording.

.. doctest::

   >>> from libvt import Config, Limits, Policy, Terminal
   >>> from libvt.errors import ProtocolError
   >>> config = Config(policy=Policy(strict=True), limits=Limits(max_osc_bytes=3))
   >>> term = Terminal(rows=1, cols=5, config=config)
   >>> try:
   ...     term.feed(b"AB\x1b]2;oversize\x07")
   ... except ProtocolError as error:
   ...     print(error.family, error.offset)
   limit 2

.. example-for:: errors/requestexpired

A clipboard decision is single use. Declining one request consumes it, so a later attempt to send clipboard data raises :exc:`RequestExpired`.

.. doctest::

   >>> from libvt import Config, Policy, Terminal
   >>> from libvt.errors import RequestExpired
   >>> requests = []
   >>> t = Terminal(config=Config(policy=Policy(clipboard_read="ask")), on_event=requests.append)
   >>> t.feed(b"\x1b]52;c;?\x07")
   >>> read, = requests
   >>> read.decline()
   >>> try:
   ...     read.reply("late")
   ... except RequestExpired:
   ...     print("already answered")
   already answered

.. example-for:: errors/runtimeout

Bound a one-shot child that waits for input. A deadline failure leaves a capture at the requested geometry for the caller to inspect.

.. doctest::

   >>> import sys
   >>> from libvt import run
   >>> from libvt.errors import RunTimeout
   >>> try:
   ...     run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1, rows=2, cols=8)
   ... except RunTimeout as error:
   ...     print(bool(error.phase), tuple(error.frame.size), error.capture is not None)
   True (2, 8) True

.. example-for:: errors/screenmismatch

On a failed visual assertion, read the captured cell that disagreed with the expectation.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import ScreenMismatch
   >>> from libvt.testing import assert_screen
   >>> t = Terminal(rows=1, cols=4)
   >>> t.feed(b"AB")
   >>> try:
   ...     assert_screen(t, "AX")
   ... except ScreenMismatch as error:
   ...     print(error.actual[0, 1].text, error.actual.text)
   B AB

.. example-for:: errors/unsafepasteerror

A bracketed-paste terminator embedded in pasted text is rejected before any bytes are encoded.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import UnsafePasteError
   >>> from libvt.input import Paste
   >>> term = Terminal(rows=1, cols=4)
   >>> try:
   ...     term.encode(Paste("ok\x1b[201~rest"))
   ... except UnsafePasteError as error:
   ...     print(str(error))
   paste contains terminal control U+001B

.. example-for:: errors/unsupportedfeature

Probe requests ahead of launch or catch an unsupported native discipline. The child command is never started for this request.

.. doctest::

   >>> import sys
   >>> from libvt import spawn
   >>> from libvt.backends import PosixPty
   >>> from libvt.errors import UnsupportedFeature
   >>> try:
   ...     with spawn([sys.executable, "-c", "pass"], backend=PosixPty(mode="invalid")):
   ...         raise AssertionError("unexpected launch")
   ... except UnsupportedFeature:
   ...     print("unsupported discipline")
   unsupported discipline

.. example-for:: errors/vterror

Catch package failures through their common base while keeping the concrete error for a recovery decision.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import VtError
   >>> from libvt.input import Paste
   >>> term = Terminal(rows=1, cols=5)
   >>> try:
   ...     term.encode(Paste("\x07"))
   ... except VtError as issue:
   ...     print(type(issue).__name__)
   UnsafePasteError

.. example-for:: errors/waittimeout

Poll a standalone reader with a partial CSI pending. The timeout preserves the parser phase and the most recent visible publication.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.errors import WaitTimeout
   >>> term = Terminal(rows=1, cols=5)
   >>> term.feed(b"ok\x1b[")
   >>> with term.observe() as watcher:
   ...     try:
   ...         watcher.wait_for("done", timeout=0)
   ...     except WaitTimeout as error:
   ...         print(error.parser_state, error.frame.text)
   csi ok
