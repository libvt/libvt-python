# Receive guest requests and display events

Pass `on_event` to {py:class}`~libvt.terminal.Terminal`. The
{doc}`OSC recipe </examples/protocols-events/osc-events-export>` records
ordered callbacks and the replies the guest receives.

## Read a notification

```{doctest}
>>> from libvt import Terminal
>>> received = []
>>> term = Terminal(on_event=received.append)
>>> term.feed(b"\x1b]99;u=2;build failed\x07")
>>> notice = received[0]
>>> notice.source, notice.protocol.value, notice.urgency.value
('OSC 99', 'osc_99', 'high')
```

## Locate an erase

```{doctest}
>>> from libvt import Terminal
>>> from libvt.events import Erased
>>> received = []
>>> term = Terminal(rows=3, cols=5, on_event=received.append)
>>> term.feed(b"\x1b[2;3H\x1b[J")
>>> [(tuple(e.rect), e.cause.value, e.active_is_alt) for e in received if isinstance(e, Erased)]
[((1, 2, 1, 3), 'ed', False), ((2, 0, 1, 5), 'ed', False)]
```

{py:class}`~libvt.events.Erased` names the active buffer and affected physical
rectangle. An erase from the cursor reports the row tail first and
then the rows below it. An erase through the cursor reports the rows
above it first and then the row prefix. Selective erases report the
requested rectangle even when protected cells survive. Scrolling reports
only the newly exposed band. A hard reset reports the entire viewport.
Clearing history, switching buffers and soft resets emit no erase.

During a render hold a callback can inspect the working cells.
{py:class}`~libvt.config.Policy` governs host notifications, clipboard requests
and other effects. A callback that raises requires an explicit hard reset
before continuing that terminal.

## Answer a clipboard request

Enable `clipboard_read="ask"` in {py:class}`~libvt.config.Policy` and save the
{py:class}`~libvt.events.ClipboardRead` delivered to your handler. A frontend
worker can then call {py:meth}`~libvt.events.ClipboardRead.reply` with text or
{py:meth}`~libvt.events.ClipboardRead.decline` while the child keeps running.
The native reader applies that decision in order with guest bytes and host
resizes. An asyncio stream applies it in a task on the stream’s loop. A
diagnostic raised by an oversized reply reaches the same session owner.
Answering a used or closed request raises
{py:exc}`~libvt.errors.RequestExpired`.

{py:attr}`~libvt.events.ClipboardRead.selection` retains the target the guest
sent. An empty OSC 52 selector means `c`, the clipboard. Valid selectors
contain up to sixteen characters from `c`, `p`, `q`, `s` and `0`–`7`.
A fresh request on another connection has its own decision, even if both name
the same selection. {py:meth}`~libvt.recording.Recording.replay` reproduces an
earlier journal’s approved reply byte for byte, including the target spelling
recorded by that wheel. Replay requires the matching guest request.
With clipboard writes enabled, the base64 payload can contain separators
outside the alphabet. Invalid padding suppresses the write event.

An immediate reply inside the handler can run a nested diagnostic callback.
Session writes and blocking waits raise `RuntimeError` throughout the outer
handler. A handler that raises while resolving a deferred reply ends the
session with {py:exc}`~libvt.errors.BackendError` and the original cause.
The same failure contract applies to a host theme update and
{py:meth}`~libvt.aio.AsyncReadSession.apply_geometry` on an attached stream.

## Decide a MIME clipboard read

OSC 5522 asks for named formats. {py:attr}`~libvt.events.ClipboardRead.protocol`
distinguishes it from OSC 52. A missing host handler or the default policy
returns a permission refusal. Here the application reads the formats and
denies a primary-selection request without touching the system clipboard.

```{doctest}
>>> from base64 import b64encode
>>> from libvt import Config, Policy, Terminal
>>> pending = []
>>> term = Terminal(config=Config(policy=Policy(clipboard_read="ask")), on_event=pending.append)
>>> formats = b64encode(b"text/html text/plain")
>>> term.feed(b"\x1b]5522;type=read:loc=primary:id=note;" + formats + b"\x1b\\")
>>> request, = pending
>>> request.protocol, request.selection, request.mime_types
(5522, 'p', ('text/html', 'text/plain'))
>>> request.decline()
>>> term.take_replies()
b'\x1b]5522;type=read:id=note:status=EPERM\x1b\\'
```

{py:meth}`~libvt.events.ClipboardRead.reply` supplies UTF-8 text for a requested
`text/plain` and acknowledges an empty string as an empty clipboard.
For other requested formats, an approval transmits the available matching
types. Each data packet carries at most 4,096 decoded bytes. The request ID
appears on every packet. A second decision or one after reset or EOF raises
{py:exc}`~libvt.errors.RequestExpired`.

Both read protocols share {py:attr}`~libvt.config.Limits.max_pending_requests`.
The complete encoded answer must fit
{py:attr}`~libvt.config.Limits.max_reply_bytes` alongside previously queued
responses. A large answer produces a diagnostic without queueing part of the
clipboard. The
[public clipboard protocol](https://sw.kovidgoyal.net/kitty/clipboard/#reading-data-from-the-system-clipboard)
defines the MIME status records.

## Observe reports on a read-only stream

A frontend with {py:attr}`~libvt.config.Policy.emit_replies` disabled can still
observe a guest's permitted color-scheme query. Read the
{py:attr}`~libvt.events.ColorSchemeQueried.scheme` value from its callback.
{py:attr}`~libvt.config.Policy.allow_color_queries` controls query delivery.
After the guest enables mode 2048, an accepted resize emits
{py:class}`~libvt.events.Resized` followed by
{py:class}`~libvt.events.InBandResize` with its new row and column counts.

```{doctest}
>>> import libvt as vt
>>> received = []
>>> term = vt.Terminal(config=vt.Config(policy=vt.Policy(emit_replies=False)), on_event=received.append)
>>> term.feed(b"\x1b[?996n")
>>> received[0].scheme.name, term.take_replies()
('DARK', b'')
```

## Handle an idle redraw

{py:func}`~libvt.session.spawn` delivers {py:class}`~libvt.events.HoldChanged`
on its native reader thread. {py:func}`~libvt.aio.attach` delivers the event
in an asyncio task on the attachment's loop. Both use `sync_timeout` to
publish a stalled repaint. Set it to `None` to let the guest release the
hold or end the stream. A timeout handler that raises wakes observing callers
with {py:exc}`~libvt.errors.BackendError`. Its `__cause__` is the original
exception and its capture retains the previous publication.

A detached terminal exposes the current
{py:attr}`~libvt.terminal.Terminal.sync_hold`. Its caller supplies the clock and
passes the saved token to {py:meth}`~libvt.terminal.Terminal.expire_sync`.

## Observe a native resize and exit

{py:meth}`~libvt.session.Process.resize` returns after the native host accepts
the size and the session reader applies it. During a synchronized redraw,
the preceding frame stays visible until release. An OS refusal leaves the
previous geometry in effect. Guest output already in the pipe can arrive
after the resize. Wait for a child-produced acknowledgment
to establish when the program adopted its new dimensions.

The native reader delivers {py:class}`~libvt.events.Resized`, title reports and
{py:class}`~libvt.events.StatusChanged` on the same thread. Before
{py:meth}`~libvt.session.Process.wait_exit` returns, it clears transient status
reports already observed for the exiting child.
{py:meth}`~libvt.session.Process.wait_eof` drains any remaining output. If the
child has exited, its final capture also clears transient reports found in those
last bytes. Completed and error reports remain available on
{py:attr}`~libvt.frame.Frame.statuses`.
