.. example-for:: events/bell

Route a bell to the host while preserving the printed characters on either side.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"A\x07B")
   >>> [type(item).__name__ for item in received], term.frame.text
   (['Bell'], 'AB')

.. example-for:: events/clipboardread

Authorize one host decision with :class:`~libvt.config.Policy`. Answering the request returns an OSC 52 reply for the requested selection.

.. doctest::

   >>> from libvt import Config, Policy, Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append, config=Config(policy=Policy(clipboard_read="ask")))
   >>> term.feed(b"\x1b]52;c;?\x07")
   >>> request, = received
   >>> request.reply("OK")
   >>> request.selection, term.take_replies()
   ('c', b'\x1b]52;c;T0s=\x1b\\')

For a MIME request, inspect :attr:`~libvt.events.ClipboardRead.mime_types`
and :attr:`~libvt.events.ClipboardRead.request_id` before disclosing text.
The :doc:`consent example </topics/callbacks>` declines one request and checks the wire.

.. example-for:: events/clipboardwrite

With clipboard delivery enabled, decode the guest's base64 payload for the host application.

.. doctest::

   >>> from libvt import Config, Policy, Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append, config=Config(policy=Policy(clipboard_write=True)))
   >>> term.feed(b"\x1b]52;c;T0s=\x07")
   >>> request, = received
   >>> request.selection, request.text
   ('c', 'OK')

.. example-for:: events/colorschemequeried

A private DSR asks the host for its light or dark color scheme. Read both the callback and the reply queued for the guest.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b[?996n")
   >>> answered, = received
   >>> answered.scheme.name, term.take_replies()
   ('DARK', b'\x1b[?997;1n')

.. example-for:: events/commandreported

A shell can supply the command line separately from its echo. Read the command text and nonce on the callback.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]633;E;build;tag\x07")
   >>> command, = received
   >>> command.text, command.nonce
   ('build', 'tag')

.. example-for:: events/diagnostic

A bounded parser reports an oversized title and resumes at the following text. The diagnostic includes its position in the input stream.

.. doctest::

   >>> from libvt import Config, Limits, Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append, config=Config(limits=Limits(max_osc_bytes=3)))
   >>> term.feed(b"\x1b]2;oversize\x07X")
   >>> issue, = received
   >>> issue.kind, issue.offset, term.frame.text
   ('limit', 0, 'X')

.. example-for:: events/directorychanged

Read the authority that reported a directory before projecting its path on the host.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]7;file://build/work\x07")
   >>> change, = received
   >>> change.directory.authority, change.directory.spelling
   ('build', 'file://build/work')

.. example-for:: events/erasecause

Distinguish erasing one character from erasing the remainder of the line. :attr:`~libvt.events.Erased.cause` records the guest operation.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b[X\x1b[K")
   >>> [(e.cause.name, e.rect.cols) for e in received]
   [('ECH', 1), ('EL', 7)]

.. example-for:: events/erased

Erase from the start of the display through row two, column three. The callback separates the full first row from the partial second row.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b[2;3H\x1b[1J")
   >>> [tuple(event.rect) for event in received]
   [(0, 0, 1, 7), (1, 0, 1, 3)]

.. example-for:: events/event

Receive different types on the same event callback. A host may handle each :class:`Event` subclass independently.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]2;build\x07\x07")
   >>> from libvt.events import Bell, Event, TitleChanged
   >>> [e.title for e in received if isinstance(e, TitleChanged)]
   ['build']
   >>> sum(isinstance(e, Bell) for e in received), all(isinstance(e, Event) for e in received)
   (1, True)

.. example-for:: events/graphicchanged

A one-pixel Kitty transfer creates a placement. The graphics callback and the saved frame identify the same image.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b_Ga=T,f=24,s=1,v=1,i=9;AQID\x1b\\")
   >>> update, = received
   >>> update.placement.image_id, update.placement.pixel_size, term.frame.graphics[0] == update.placement
   (9, (1, 1), True)

.. example-for:: events/holdchanged

Observe a single synchronized update. The start and release carry one token and the final publication contains the held text.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b[?2026hOK\x1b[?2026l")
   >>> start, end = received
   >>> start.active, end.active, start.token == end.token, term.frame.text
   (True, False, True, 'OK')

.. example-for:: events/inbandresize

When the guest subscribes to in-band geometry reports, an accepted host resize supplies both the callback dimensions and a reply.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b[?2048h")
   >>> from libvt.events import InBandResize
   >>> _ = term.take_replies()
   >>> term.resize(rows=3, cols=9)
   >>> [(e.rows, e.cols) for e in received if isinstance(e, InBandResize)]
   [(3, 9)]
   >>> bool(term.take_replies())
   True

.. example-for:: events/knownevent

Use the built-in event union to label a handler for events this version emits. An audible bell is one such value.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x07")
   >>> from libvt.events import Bell, KnownEvent
   >>> def label(event: KnownEvent) -> str:
   ...     return "ring" if isinstance(event, Bell) else type(event).__name__
   >>> [label(item) for item in received]
   ['ring']

.. example-for:: events/notification

Read the title and body of a desktop notification. The OSC 777 form separates them at the first body boundary.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]777;notify;Build;tests;passed\x07")
   >>> notice, = received
   >>> notice.title, notice.body
   ('Build', 'tests;passed')

.. example-for:: events/notificationsource

Route messages by their :attr:`Notification.protocol` value when two guests use different notification wire formats.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]9;ready\x07\x1b]777;notify;CI;done\x07")
   >>> [notice.protocol.name for notice in received]
   ['OSC_9', 'OSC_777']

.. example-for:: events/notificationurgency

Read the priority sent by an OSC 99 producer. Its identifier and urgency survive decoding.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]99;i=build:u=2;ready\x07")
   >>> notice, = received
   >>> notice.notification_id, notice.urgency.name
   ('build', 'HIGH')

.. example-for:: events/passthrough

An opted-in host receives a tmux passthrough envelope. It chooses where to direct the payload.

.. doctest::

   >>> from libvt import Config, Policy, Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append, config=Config(policy=Policy(allow_passthrough=True)))
   >>> term.feed(b"\x1bPtmux;DATA\x1b\\")
   >>> envelope, = received
   >>> envelope.data, term.frame.text
   (b'DATA', '')

.. example-for:: events/promptmark

Publish a shell boundary at the current cell and read its retained absolute row through :attr:`PromptMark.zone`.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"$ \x1b]133;B\x07")
   >>> mark, = received
   >>> mark.zone.kind.name, mark.zone.abs_row, mark.zone.col
   ('COMMAND_START', 0, 2)

.. example-for:: events/resized

Read the accepted geometry from both the callback and the newly published frame.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.resize(rows=4, cols=12)
   >>> resized, = received
   >>> (resized.rows, resized.cols), tuple(term.frame.size)
   ((4, 12), (4, 12))

.. example-for:: events/shellpropertychanged

A shell property keeps the name and spelling supplied by the peer, including a string-valued boolean.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]633;P;IsWindows=False\x07")
   >>> item, = received
   >>> item.name, item.value
   ('IsWindows', 'False')

.. example-for:: events/statuschanged

Distinguish a reported status from its later removal. Both events keep the same task identifier.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]7501;state=working:id=ci\x07\x1b]7501;state=clear:id=ci\x07")
   >>> update, clear = received
   >>> update.id, str(update.status.state), clear.id, clear.status is None
   ('ci', 'working', 'ci', True)

.. example-for:: events/titlechanged

OSC 2 changes the window title. The callback distinguishes the window from other title targets.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b]2;build log\x07")
   >>> title, = received
   >>> title.target, title.title, term.frame.title
   ('window', 'build log', 'build log')

.. example-for:: events/urgency

Pass a literal urgency while constructing a host notification. :attr:`~libvt.events.Notification.urgency` stores the corresponding enum value.

.. doctest::

   >>> from libvt.events import Notification, Urgency
   >>> priority: Urgency = "high"
   >>> notice = Notification("Deploy", "Approval needed", priority)
   >>> notice.title, notice.urgency.name
   ('Deploy', 'HIGH')

.. example-for:: events/windowresizerequested

A guest may ask for geometry before the host accepts it. Reading the event by itself leaves the frame at its previous size.

.. doctest::

   >>> from libvt import Terminal
   >>> received = []
   >>> term = Terminal(rows=2, cols=7, on_event=received.append)
   >>> term.feed(b"\x1b[8;4;10t")
   >>> request, = received
   >>> tuple(request.size), tuple(term.frame.size)
   ((4, 10), (2, 7))

.. example-for:: status/blockkind

A blocked child task can request a particular interaction. Use the kind to choose the appropriate UI.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.status import BlockKind
   >>> t = Terminal(rows=1, cols=5)
   >>> t.feed(b"\x1b]7501;state=blocked:id=ci:kind=auth\x07")
   >>> t.frame.statuses["ci"].kind == BlockKind.AUTH
   True

.. example-for:: status/programstatus

A nested task inherits its parent's application and retains its own progress.

.. doctest::

   >>> from libvt import Terminal
   >>> t = Terminal(rows=1, cols=5)
   >>> t.feed(b"\x1b]7501;state=working:id=ci:app=make\x07")
   >>> t.feed(b"\x1b]7501;state=working:id=ci/test:progress=75\x07")
   >>> item = t.frame.statuses["ci/test"]
   >>> item.id, item.effective_app, item.progress
   ('ci/test', 'make', 75)

.. example-for:: status/statusstate

A completed status remains on the captured frame until the guest issues a clear. Compare its state with :class:`StatusState`.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.status import StatusState
   >>> t = Terminal(rows=1, cols=5)
   >>> t.feed(b"\x1b]7501;state=done:id=ci\x07")
   >>> saved = t.frame.statuses
   >>> t.feed(b"\x1b]7501;state=clear:id=ci\x07")
   >>> saved["ci"].state == StatusState.DONE, "ci" in t.frame.statuses
   (True, False)
