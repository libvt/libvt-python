Frames and emulation
====================

.. py:module:: libvt

.. guide-publication

Read ``term.frame`` for the most recent publication. The rows and cells you
retain survive later output, palette changes and resizes. A DEC 2026 hold
lets the application paint before it publishes. During that interval
``working_frame()`` exposes current cells and ``input_state`` exposes live
input modes.

>>> import libvt as vt
>>> t = vt.Terminal(rows=2, cols=6)
>>> t.feed(b"base")
>>> base = t.frame
>>> t.feed(b"\x1b[?2026h\rflash")
>>> t.frame is base, t.working_frame().text
(True, 'flash')
>>> t.feed(b"\x1b[?2026l")
>>> t.frame.lines
('flash', '')

Public buffer inputs may be resized as soon as the operation returns.
A caller-supplied memoryview can be released by its owner after the call.
The queued transport bytes and retained publications keep their contents.

Set ``observe(capacity=..., max_bytes=...)`` to bound one subscriber's queue.
Each queued frame charges its stored rows, UTF-8 text, hyperlink runs,
shell commands and output, reported titles and directories, status fields
and graphics masks. If a publication exceeds either bound, the subscriber
receives ``ObservationGap`` with its last continuous revision and the new
baseline. Other subscribers retain their own intervals.

The primary archive charges each row and its hyperlink runs against
``Limits.max_scrollback_bytes``. Checkpoint readers enforce their own
history ceiling on the working buffers and the last published frame.

.. guide-parser

A parser exposes its DEC grammar stage as ``phase`` and its coarse control
family as ``state``. ``utf8_pending`` identifies a partial character.
``at_ground_state`` and ``ground`` both require a complete decoder and a
ground control parser. ``set_encoding("latin-1")`` discards a pending
UTF-8 prefix while preserving any open control sequence. Asking for the
active encoding again preserves the prefix. Invalid encodings raise
``ValueError``. A malformed CSI header ignores input through its final
byte. A malformed DCS header ignores its body until the next applicable
control, including after restoring a saved prefix.

A formatter that consumes the packet's typed action fields uses
``Parser.feed_to(data, sink)``. A caller that needs the original wire
selectors uses ``Parser.feed_wire_to(data, sink)`` and implements
``WireActionSink``. In that interface the ESC, CSI and DCS finals and
private prefixes are byte values; a missing prefix is zero. Intermediates
remain bytes. ``WireParams.values`` contains 16-bit unsigned scalars.
``get(i, default)`` substitutes for zero or absence, while
``raw_or_default(i, default)`` preserves an explicit zero. Its
``omitted_mask``, ``colon_mask`` and ``groups()`` preserve the separators.

The wire sink clips a header to ``Limits.max_params``. Two more bits in
``colon_mask`` report a colon on the first omitted position and on any
later position. The typed action sink reports an over-limit header with
``on_diagnostic``. Either entry point can complete a prefix from an earlier
read, including the body of a DCS. Both use the same streaming decoder.

A primitive sink may implement ``on_overflow(kind, limit)``. It receives
one call as soon as an OSC, DCS, APC or tmux rename exceeds its payload
budget. The corresponding names are ``"osc"``, ``"dcs"``, ``"apc"`` and
``"esc"``. The payload stays discarded. A following interrupting ESC
or Latin-1 C1 can start another command. On the typed parser and
Terminal, the oversized string stays discarded through its terminator
and produces one limit diagnostic. An object can implement both interfaces:
``feed_wire_to`` uses its primitive overflow hook and ``feed_to`` uses its
typed diagnostic hook. An ESC final outside ASCII cancels
the pending escape sequence.

For tmux DCS, a quoted ESC stays inside the envelope. Typed parsing
tracks the four-byte ``mux;`` marker even at a zero-byte payload budget.
The primitive sink recognizes the marker when its configured DCS
budget can hold all four bytes. Splitting an input across reads
preserves the chosen interpretation.

An ESC that starts another command cancels an unfinished OSC. Use
``Policy(abort_dispatch_osc=True)`` or the standalone parser option of
the same name to dispatch that OSC first. CAN and SUB still cancel it.
A standalone parser can receive another chunk after its sink raises.
A terminal whose event handler raises requires a hard ``reset()``.
Recordings preserve the order of an immediate host answer and the next
command, including when replaying one byte at a time.

In the tmux profile, ESC k sets ``frame.window_name`` and emits
``TitleChanged`` with the target ``"tmux_window_name"``. A bare pane
capture has an unknown window name. A standalone embedding can enable
``Parser(tmux_window_rename=True)`` to receive
``on_window_rename(data)`` on its sink. A tmux passthrough DCS unquotes
one layer of doubled ESC bytes. With ``Policy(allow_passthrough=True)``
the terminal emits a ``Passthrough`` event for the host to route.
``Parser(tmux_passthrough=False)`` selects ordinary DCS escape parsing.

Standalone parsers deliver ground CAN and SUB to ``on_execute``. Inside
an open sequence either control cancels the sequence. SOS and PM retain
no payload. Their terminating ST returns the parser to ground and a
new control introducer can interrupt them.

``Terminal.encoding`` is the active wire codec. ``ScreenBehavior.allow_encoding_switch``
controls whether ESC % @ and ESC % G change it. The Linux-console preset
enables the switch. Standalone parsers accept it with
``Parser(allow_encoding_switch=True)``. Older checkpoints retain their
wire-switch behavior. In the Latin-1 decoder a designated U character set
maps high printable bytes to CP437. On a DOCS round trip the terminal
restores its designated sets and selected shift. ``feed_text`` encodes
the whole string using the codec at entry.

A standalone parser emits seven-bit ``Esc`` actions for the corresponding
Latin-1 C1 functions. A Latin-1 control introducer replaces an incomplete
string. In UTF-8 mode an encoded C1 scalar is discarded from printable text.
An OSC selector outside the unsigned 16-bit range has ``code=-1``. A
``Parser.reset()`` starts at byte offset zero in the initial encoding.

Designating DEC special graphics translates positions 0x5f through 0x7e
into the VT line-drawing and control-picture characters. ESC ( B restores
the ASCII G0 set. The DEC positions have the same glyphs in both wire
encodings.

.. guide-callbacks

Application callbacks can annotate their argument with ``events.Event``,
an open base. ``events.KnownEvent`` is the union of the built-in events for
a handler that processes the library's own messages. A desktop notification
exposes its display spelling as ``source`` and a stable string enum as
``protocol``. Received notifications supply a ``NotificationUrgency``.
A caller-created ``Notification(title, body)`` can leave both origin and
urgency unspecified.

>>> from libvt import events
>>> notices = []
>>> t = vt.Terminal(on_event=notices.append)
>>> t.feed(b"\x1b]99;u=2;build failed\x07")
>>> notice = notices[0]
>>> notice.source, notice.protocol.value, notice.urgency.value
('OSC 99', 'osc_99', 'high')

Pass a function as ``Terminal(on_event=...)`` to observe erasures before
publication. Each ``events.Erased.rect`` is a zero-based
``(row, col, rows, cols)`` in the active viewport. Its ``cause`` is an
``events.EraseCause`` and ``active_is_alt`` identifies the active buffer.
ED from the cursor emits the current row's tail first, then the full rows
below. ED through the cursor reports the complete rows above, then the
prefix. Selective erases report the requested area even when it contains a
protected cell. A scroll reports just the newly exposed band. A hard reset
reports the resulting viewport. Clearing history, switching buffers, and
soft reset do not emit an erase. The next publication remains the boundary
for a coherent repaint.

>>> from libvt import events
>>> received = []
>>> t = vt.Terminal(rows=3, cols=5, on_event=received.append)
>>> t.feed(b"\x1b[2;3H\x1b[J")
>>> [(tuple(e.rect), e.cause.value, e.active_is_alt) for e in received]
[((1, 2, 1, 3), 'ed', False), ((2, 0, 1, 5), 'ed', False)]

.. guide-buffers

Erasing the start of the primary viewport with ED1 can sever the soft wrap
from its last archived row. An unaffected archive is shared by the next
publication. The Ghostty profile retains this link across erase and DECALN;
``ScreenBehavior.erase_severs_history_wrap`` selects the behavior. When
``erase_to_history`` is enabled, ED2 and ED from home archive the populated
primary rows before clearing the display.

DEC save and restore preserve the selected character sets, pending single
shift, origin, autowrap and pen in each buffer. The default profile ends a
REP sequence at a control. ``profiles.GHOSTTY`` enables
``ScreenBehavior.rep_uses_last_graphic`` and repeats the last spacing
character after cursor movement or a rendition change.

XTSAVE (``CSI ? Pm s``) remembers the current value of each named private
mode. XTRESTORE (``CSI ? Pm r``) applies a saved value only when the live
value differs. An omitted parameter list saves or restores the supported
modes together. The cursor-save action ``?1048`` is excluded. Save ``?2026``
by name to include a render hold. DECSTR preserves the saved values and RIS
clears them. The tmux pane profile disables both commands through
``ScreenBehavior.xtsave_enabled``.

An alternate-buffer mode query reports which command entered that buffer.
Saving any of ``?47``, ``?1047`` or ``?1049`` captures the selected buffer.
Restoring one of these aliases uses that command's screen and cursor behavior.

Checkpoints written through revision ``22f2f2dc`` stored only enabled saved
bits. Loading one preserves its historical named-restore rule. A missing
named bit restores to off until a hard reset. A fresh checkpoint retains
the difference between an explicitly saved off bit and a mode never saved.

The ``column_change`` profile option selects how ``?3`` handles 80 and 132
columns. The default (``resize``) requires ``?40h`` first. ``always``
accepts either column change directly. A tmux pane clears its display
at its existing size and reports status 4 for ``?3``. Linux console
ignores the command and reports status 0. A hard reset returns an active
132-column mode to 80 columns. The VT export of a 132-column-mode frame
establishes the columns before painting its cells.

tmux's ``separate_alt_save_cursor`` keeps ESC 7 / ESC 8 and the
alternate-screen cursor in independent slots. Its ``?1048`` command
reports status 0. A host can remove ``pixel`` from
``InputBehavior.mouse_protocols`` to disable pixel-mode negotiation.
A host that accepts pixel input can supply explicit pointer coordinates
without a cell-size measurement.

An editor on the alternate screen can inspect the preserved shell with
``term.working_frame(buffer="primary")``. Its ``history`` contains older
rows and ``lines`` contains the saved viewport. The alternate buffer has
no private scrollback. Pass ``buffer="alternate"`` to inspect its viewport
after switching back. Each result keeps its captured rows. The unqualified
``term.frame.retained`` always belongs to the published, active buffer.

>>> t = vt.Terminal(rows=2, cols=6)
>>> t.feed(b"one\r\ntwo\r\nthree\x1b[?1049heditor")
>>> t.frame.lines
('editor', '')
>>> t.working_frame(buffer="primary").retained.lines
('one', 'two', 'three')

.. guide-coordinates

Index a selection with local, zero-based positions. A row slice and one
integer column give a one-column Region, including for a negative column.
``region.columns`` and ``row.columns`` identify the selected display columns
in the original viewport. ``row.full_row`` keeps the complete physical row from
that captured frame. A single row and a column slice return a Row.
Clipping one half of a wide glyph shows a blank with the cell's physical
style. An included cursor is translated to local coordinates.

>>> t = vt.Terminal(rows=2, cols=6)
>>> t.feed(b"ABCDEF\r\nghijkl")
>>> part = t.frame[:, 1:5]
>>> part[:, -1].display_lines
('E', 'k')
>>> part[0, 1:3].columns, part[0, 1:3].full_row.text
(range(2, 4), 'ABCDEF')

Each frame numbers its retained rows. ``scrolled_total`` is the absolute
number of its first visible row. ``evicted_total`` identifies its oldest
available row. ``at_abs(n)`` reads either history or visible content and
raises ``IndexError`` outside that interval. ``viewport_row(n)`` returns
the visible row number, or ``None``. An independent scrolled view keeps
the same coordinates for overlapping rows. The alternate buffer starts at
zero. Resizing can reflow content across rows. Use a bookmark to follow a
particular grapheme through that change.

>>> t = vt.Terminal(rows=2, cols=6, config=vt.Config(scrollback=1))
>>> t.feed(b"east\r\nwest\r\nnorth\r\nsouth")
>>> t.frame.evicted_total, t.frame.scrolled_total
(1, 2)
>>> t.frame.at_abs(1).text, t.frame.viewport_row(3)
('west', 1)

A search match retains the identity of its first stored grapheme. Use
``view.bookmark(match)`` to follow that occurrence through primary reflow,
insertions and deletions. ``view.locate(mark)`` returns ``Visible`` with
a local position, ``Offscreen`` for retained content outside the view, or
``Expired`` after replacement or eviction. Rewriting identical text
replaces its original occurrence.

>>> from libvt import Terminal
>>> terminal = Terminal(rows=2, cols=8)
>>> terminal.feed(b"abcabc")
>>> view = terminal.open_view()
>>> mark = view.bookmark(view.frame.find("abc")[1])
>>> terminal.resize(rows=2, cols=4)
>>> view.locate(mark).position
Position(row=0, col=3)

.. guide-crop

A guest's RIS clears both viewports and retains archived rows. A host
calling ``term.reset()`` also discards the archive.

Without reflow, a resize crops the live viewport to the new columns. Shrinking
its height archives only the rows that must move above the cursor. Growing it
adds blank rows beneath the current viewport. History rows retain their
original widths. Reflow joins physical wraps and maps the saved cursor and
graphics placements into the new display columns.

Clustering mode changes apply to subsequently written glyphs. A width change
at the right margin wraps a whole glyph. An unavailable two-column footprint
on a one-column screen or with autowrap disabled displays U+FFFD.

A row counts display columns. ``frame[r, c]`` reads a cell and ``frame[r]``
reads a physical row. Slice ``frame[r0:r1, c0:c1]`` for a frozen region.
A continuation whose leading cell falls outside a crop becomes blank.
When a wide glyph moves to the next line from the final display column,
the abandoned column has role ``"spacer"`` and zero glyph width. It paints
as one blank column. Erasure repairs both sides of that physical boundary,
including a predecessor in primary history. Writing over its wrap spacer
also retires the continuation on the adjacent row. If a narrow character
overwrites half a wide glyph, the default profile preserves the displaced
cell’s prior pen. The Ghostty profile fills it with the current background
and plain attributes. DEC selective erase preserves
protected glyphs. Retained frames keep their original wraps.
In Unicode 17 grapheme mode, an isolated regional indicator uses one cell
and a pair uses two. A combining accent keeps the preceding width. Indic
conjuncts and attached spacing marks occupy two cells. Variation selectors
apply to their eligible preceding scalar. Set ``UnicodeBehavior.vs16_always_wide``
to widen any spacing grapheme when it receives VS16. Disabling DEC mode 2027 leaves
stored widths intact and attaches subsequent combining marks to a scalar
without changing its width. The bundled table version is 17.0. Unsupported
versions raise ValueError.

``logical_text`` joins soft wraps whose original right margin is visible.
A short, flagged tmux line continues through the blank columns between
its last glyph and that margin. Plain text omits trailing unwritten
rows, including rows with only a background color. Erasing or deleting a
character also preserves the written status of surviving blanks. For example,
moving to column four, writing ``X``, returning to column four and erasing
to the right leaves an empty line. Typing three spaces before ``X`` leaves
those three spaces in ``frame.lines``.

``frame.viewport(offset)`` scrolls upward by physical rows in a saved
publication. The offset clamps at the oldest retained row. The region
keeps the Frame's width and adjusts the cursor to local coordinates
when it is in view. After a resize without reflow, ``frame.history``
and ``at_abs()`` expose archived rows at their stored width. The
``viewport()``, ``retained`` and attached View observations crop or
pad those rows at the current publication's width.

>>> from libvt.contrib.tmux import decode_capture
>>> f = decode_capture(["W ab", "- CD", "- "], rows=2, cols=5, flagged=True).frame
>>> f.viewport(1).lines
('ab', 'CD')
>>> f.viewport(1).logical_text
'ab   CD'

``find`` locates overlapping literals at complete grapheme boundaries in
the logical text. Include spaces left by cursor motion. A soft wrap at
a visible margin joins the two rows. A hard newline between lines adds
a zero-width span at the preceding row's text end.

For a mouse target or physical assertion, ``frame.find_cells(text)``
returns frozen ``CellSpan(row, start, stop)`` values. The search includes
blank columns before later text on that row and explicitly written
trailing spaces. A hit starts and ends on stored grapheme boundaries.
A held frame, a cropped region and a retained publication each use their
own local cell coordinates.

>>> from libvt import Terminal
>>> t = Terminal(rows=1, cols=12)
>>> _ = t.feed("界界  Go".encode())
>>> t.frame.find_cells("  Go")
(CellSpan(row=0, start=4, stop=8),)

A clipped wide glyph becomes a blank with the same style and hyperlink.
A region spanning the source's full width retains known soft wraps, and
its golden includes their markers. A horizontal crop reads as physical
rows. A bookmark outside the current screen remains Offscreen while the
source retains its content on the inactive screen. During a synchronized
hold its location reflects the last publication.

.. guide-export

A published frame can paint the viewport in another UTF-8 terminal of the
same size. ``frame.to_vt()`` returns SGR, safe OSC 8 link fields, palette
entries used by visible cells, default colors and cursor controls. It
retains background-colored erased spaces, protected cells, saved display
widths, and soft wraps. The display stream carries no image pixels or
guest requests. To resume the next application byte with the same pen,
scroll margins and parser state, save ``term.checkpoint()`` at the
observation you need and pass it to ``Terminal.resume``.

``frame.to_html()`` returns a static, escaped, monospaced viewport. It
resolves colors against the frame’s own palette. Wide glyphs and
combining characters occupy their stored columns. A visible cursor is
positioned in cell units. Text and cursor blink retain their flags in the
visible phase. HTTP, HTTPS and mailto links are active. Unsupported link
schemes render as ordinary text. For a transcript, use
``frame.to_html(unwrap=True)``. It joins style and link runs across
soft wraps, retains painted background blanks and omits the physical
cursor overlay.

.. guide-profiles

``profiles.DEFAULT`` advertises xterm-256color and supports both Kitty
keyboard and xterm modifyOtherKeys. ``profiles.KITTY`` enables the Kitty
keyboard protocol. ``profiles.XTERM`` enables modifyOtherKeys and preserves
physical rows on resize. ``profiles.LINUX_CONSOLE`` starts with DEC line
drawing in G1. ``profiles.GHOSTTY`` selects its spacing-character REP
behavior. Read ``profile.version`` and the frozen ``identity``, ``queries``,
``input`` and ``screen`` groups to inspect a preset.

``tmux.PROFILE`` describes tmux 3.8a. ``tmux.profile("next-3.9")`` selects
the later REP and OSC 7501 behavior. The optional ``sixel`` and ``clipboard``
arguments describe the selected inner server's build and advertisement.
Guest OSC 4 and OSC 10 through 12 override the host's current theme. A
host theme change preserves those overrides and produces one scheme report
when DEC mode 2031 is active. OSC 104 restores the specified palette entries,
or all entries when the selector list is empty. DEC soft reset restores the
indexed palette. OSC 110 through 112 restore the corresponding dynamic colors.
An RGB query answers with the original BEL or ST terminator. Old frames retain
the appearance effective when they were published.

The original libvt Ghostty preset retains the previous wide glyph's pen.
To replay that historical behavior while using the other Ghostty settings,
derive a profile with the previous overwrite rule.

.. code-block:: python

   from dataclasses import replace
   from libvt import profiles

   legacy_ghostty = replace(
       profiles.GHOSTTY,
       screen=replace(profiles.GHOSTTY.screen, wide_overwrite="preserve"),
   )

.. guide-queries

OSC 0 sets both titles. OSC 1 changes ``frame.icon_title`` and OSC 2
changes ``frame.title``. Title events identify ``both``, ``icon`` or
``window``. CSI 22 and 23 with final ``t`` save and restore either target.
A permitted window title report returns printable ASCII.

A desktop notification exposes ``title``, ``body``, ``urgency``, ``source``
and ``notification_id``. OSC 9 supplies body text, OSC 777 supplies a title
and body, and OSC 99 can transmit multiple UTF-8 or Base64 chunks.
``Policy.allow_notifications`` controls event delivery. Its independent
``allow_notification_queries`` option enables capability replies.
``Limits.max_pending_notifications`` caps simultaneous partial notices
and ``max_notification_bytes`` bounds their text. A checkpoint retains
pending notices within the receiving limits. RIS clears partial notices.

DECRQSS reads the working pen, cursor shape, scrolling margins
and character protection, including during a synchronized redraw. The
horizontal margins can be queried while DECLRMM is set. XTGETTCAP answers
each requested name in order. It reports the configured terminal name, color
depth, extended underlines and synchronized updates. Use the query profile
to enable each family independently.

An XTSMGRAPHICS query can read, set and reset color registers and canvas
dimensions when the chosen profile supports the operation. ``Limits``
bounds image dimensions. A guest's DECSTR preserves graphics registers and
RIS restores their configured defaults.

Use a named profile and frozen configuration to choose negotiation and width
rules. Supply ``Policy(clipboard_read="ask")`` and an event handler to
decide clipboard requests. Ordinary device replies are returned in wire order
by ``take_replies()``. Limits cap grid cells, accumulated controls, retained
history, outstanding requests and replies. An OSC 7 directory report carries
its remote authority and wire spelling. ``directory_path`` needs a flavor
and the authorities the caller recognizes.

.. guide-shell

Rex reports appear in ``frame.statuses``. Read ``most_urgent`` to select
a blocked, error, working, done or idle task, in that order. A nested
identifier such as ``build/sign`` inherits its nearest ancestor's application
through ``effective_app``. Titles and messages carry UTF-8 text encoded as
base64. A report with invalid fields is discarded as a unit. Clearing an
identifier removes its descendants. The root survives budget eviction
while the oldest non-root task makes room for a new record.

A primary shell prompt or ``term.notify_process_exit()`` clears transient
tasks and retains completed and failed tasks. Native process sessions report
direct-child exit automatically. A ConEmu OSC 9;4 progress report updates the
root task until the guest reports native Rex state. A Rex capability query
echoes its BEL or ST terminator when the profile enables status queries.
``feed_until(..., stop=Boundary.STATUS)`` stops on effective changes.

Reported directory metadata preserves raw bytes even when the URI is malformed.
``directory_path(report, flavor="windows", authorities={"buildhost"})``
can produce a pure Windows drive or UNC path on any host. Unknown or
malformed authorities and undecodable URI paths produce ``None``.

An OSC 633 E command report supplies ``Command.text``. Its optional nonce
is available on the ``CommandReported`` callback. The C and D shell
markers delimit logical output. The read-only ``frame.shell.current``
follows the active command. Finishing a nested command exposes its parent
again and appends the completed record to ``frame.shell.commands``.
Inspect ``command.output.complete`` before relying on the whole output.
Output evicted during the command leaves the retained tail and clears this
flag. Equivalent OSC 133 and 633 markers at one position are coalesced. A
second finish marker can supply a previously missing exit code.

``frame.prompt_zones`` retains primary-shell boundaries in wire order.
Each zone carries a kind (A, B, C or D), an absolute row, a physical
column, and the known exit code for D. Use ``frame.at_abs(zone.abs_row)``
to inspect a retained row and ``frame.viewport_row(zone.abs_row)`` to draw
a visible marker. Ordinary scrollback eviction can leave a marker for a
row that is no longer retained. Reflow remaps the surviving markers into
the new geometry. ``Limits.max_shell_marks`` bounds the retained tuple.

A live ``PromptMark`` carries the cursor position and its absolute
``zone`` as received. When a second shell protocol supplies the exit
code for the same D marker, the next publication records that code.
Previously captured frames and delivered callback values retain their
earlier values. Alternate-screen marks are delivered to the callback.
The primary frame retains its own zone history across a buffer switch.

The tmux profile's ``top_margin_scrolls_to_history`` retains rows that
leave a full-width scrolling region below a fixed header. Prompt positions
follow their corresponding rows. A newly scrolled image is clipped to
that region. Deleting a line leaves the archive intact.

>>> t = vt.Terminal()
>>> t.feed(b"\x1b]7501;id=build:state=working:app=make\x07")
>>> t.feed(b"\x1b]7501;id=build/sign:state=blocked:kind=auth\x07")
>>> task = t.frame.statuses.most_urgent
>>> task.id, task.effective_app, task.kind.value
('build/sign', 'make', 'auth')

.. guide-input

Keyboard encoding uses the active screen's Kitty stack and xterm
modifyOtherKeys setting. The frontend resolves the keyboard layout and
consumed modifiers. Pass the resulting text once. A ``Key`` can carry its
shifted character, base-layout character and associated text. For a commit
from an input method with no physical key, submit ``Text``.

>>> from libvt.input import Key, Text
>>> t = vt.Terminal()
>>> t.encode(Text("水")).decode()
'水'
>>> t.feed(b"\x1b[>31u")
>>> t.encode(Text("水é"))
b'\x1b[0;;27700:233u'
>>> t.encode(Key("e", text="é"))
b'\x1b[101;;233u'

With report-all and associated-text enabled, key number zero carries the
entire committed sequence. An empty commit produces no bytes. Control
characters and lone surrogates cannot be represented in the associated-text
field of a standalone commit and raise ``ValueError``. A release omits its
associated text. Other negotiations send a standalone commit in the
terminal's configured encoding. See the
`specification for text reports <https://sw.kovidgoyal.net/kitty/keyboard-protocol/#text-as-code-points>`_.

Mouse cells start at zero. Pixel reports use explicit device coordinates or
the center of a cell with known metrics. Tracking and coordinate format are
independent. Resetting any supported tracking mode turns reporting off.
Resetting an inactive coordinate mode preserves the selected format by
default. ``profiles.GHOSTTY.input.reset_any_mouse_encoding`` also returns
an inactive coordinate reset to classic format.

The pure encoder can repeat the same pointer packet. Writable sessions
remember the last accepted button drag under mode 1002 and coalesce repeats
in the same display cell. A changed button or modifiers, pixel motion, or
mode 1003 produces a new packet. An application that writes its own stream
can use ``MouseTracker.filter_event(mouse, state=t.input_state)`` and call
``reset()`` when the connection changes.

``libvt.input.is_safe_paste(text, bracketed=False)`` checks untrusted
clipboard text for controls and line breaks before submission. Bracketed
paste preserves line endings. Without brackets, a line break can submit
a command. It raises ``UnsafePasteError`` unless ``sanitize=True`` removes it.

Pass ``allow_unbracketed_newlines=True`` to ``Paste`` for a trusted peer
that needs unbracketed lines. Choose ``newlines="cr"``, ``"lf"`` or
``"crlf"`` to convert those line endings.

.. guide-graphics

A frame retains immutable image footprints in ``graphics``. A placement's
``rect`` uses retained row coordinates on the primary screen and viewport
coordinates on the alternate screen. The footprint follows reflow and
scrolling. ``parent`` and ``offset`` preserve explicit Kitty placement
relationships. Removing a parent also removes its relative children.

Direct Kitty RGB and RGBA uploads validate the byte count and dimensions.
Inline noninterlaced 8-bit PNG validates chunk checksums and decodes the row
filters before replying ``OK``. A valid standalone PNG header supplies a
footprint and cursor motion, then returns ``EINVAL`` because it has no raster.
Malformed chunks, incomplete compressed data and unsupported file or shared
memory transfers return an error. The aggregate and decoded transfer budgets
apply across chunks. Frames store the footprint and underlying text cells.

.. guide-replicas

A renderer can retain the last successfully drawn revision and call
``changes_since``. Two renderers can read independently. A subscription
records each synchronized commit. After a resize, ``full_repaint`` is true,
``reason`` is ``"geometry changed"``, and ``changes.frame`` supplies
each complete row at the new width. If its count or byte budget is exhausted,
``ObservationGap`` carries the last continuous revision and a new baseline.
Subscribe again to establish a new interval.

A row replica can keep the last captured ``Frame`` and ask the next one for
``row_changes_since(previous)``. ``dirty_rows`` indexes changed viewport rows
after scrolling. Cursor movement and palette changes have their own flags.
``apply_rows(history, viewport)`` updates two caller-owned lists and handles
a full rebuild when a scroll has already evicted an intervening history row.
The result names that loss as ``"history evicted"``. Each working buffer
has its own revision sequence, including while synchronized output is held.
Comparing working and published frames returns ``"foreign revision"``.
Reading the same captured frame twice produces an empty change.

>>> t = vt.Terminal(rows=2, cols=6, config=vt.Config(scrollback=1))
>>> t.feed(b"one\r\ntwo")
>>> old = t.frame
>>> history, viewport = [], []
>>> old.row_changes_since().apply_rows(history, viewport)
>>> t.feed(b"\r\nthree")
>>> delta = t.frame.row_changes_since(old)
>>> delta.scroll_rows, delta.dirty_rows, tuple(r.text for r in delta.new_history)
(1, (1,), ('one',))
>>> delta.apply_rows(history, viewport)
>>> [r.text for r in history], [r.text for r in viewport]
(['one'], ['two', 'three'])

.. guide-domain

.. automodule:: libvt.terminal
   :members: Terminal, Boundary, Step, HoldToken, render, strip
   :undoc-members:

.. automodule:: libvt.frame
   :members: Frame, FrameSource, Region, Row, Cell, Cursor, Changes, RowChanges, Rect, Size, Position, CellPixels, Fidelity
   :undoc-members:

.. automodule:: libvt.parser
   :members: Parser, Params, ActionSink, WireParams, WireActionSink
   :undoc-members:

.. automodule:: libvt.config
   :members: Config, Profile, Policy, Limits, Theme
   :undoc-members:

.. automodule:: libvt.input
   :members: Key, Text, Paste, Mouse, Focus, InputState
   :undoc-members:

.. automodule:: libvt.graphics
   :members: Placement

.. automodule:: libvt.status
   :members: ProgramStatus, StatusState, BlockKind

.. automodule:: libvt.events
   :members: Event, KnownEvent, Bell, TitleChanged, DirectoryChanged, PromptMark, CommandReported, ShellPropertyChanged, StatusChanged, Notification, NotificationSource, NotificationUrgency, ClipboardRead, ClipboardWrite, GraphicChanged, Erased, EraseCause, WindowResizeRequested, Resized, HoldChanged, Passthrough, Diagnostic
   :undoc-members:

.. automodule:: libvt.host
   :members: ReportedDirectory, directory_path
   :undoc-members:


.. guide-sixel

A SIXEL placement exposes its source crop, retained rectangle and optional
``visible_mask``. Test an individual retained row and display column with
``placement.occupies(row, col)``. Writing or erasing a cell masks that part of
the image. DEC selective line and display erases affect text cells and
preserve the image. A full leading or trailing band crops the raster.
On ordinary cell erasure, the tmux profile before 3.9 removes the whole
image on overlap. Footprints above 16,384 cells also use whole-image
removal for ordinary writes and erases to bound the mask.

A scrolling margin can cut a hole in a SIXEL. The surviving bands share
one placement identity and retain their source pixels. In a profile that
archives the display on ED 2, an image contributes its occupied row extent
even when the text grid is blank. History eviction clips that extent
and the corresponding source crop. Ordinary ED 2 removes painted
placements intersecting the viewport. Archived and Kitty virtual
placements survive. A virtual placement occupies no visible cells.

.. guide-recorder

Raw input sinks
---------------

Pass a ``FlightRecorder`` to ``Terminal(recorder=...)`` for a bounded tail of
wire bytes. A ``CompositeRecorder`` delivers each normalized span and each
explicit resize to its sinks in order. With ``feed_until``, the recorder
receives only the consumed portion. Resuming or forking a terminal starts
with no attached sink.

>>> from libvt import Terminal
>>> from libvt.recorder import FlightRecorder
>>> tail = FlightRecorder(max_bytes=4)
>>> term = Terminal(recorder=tail)
>>> term.feed(b"prompt")
>>> tail.total_bytes, tail.tail()
(6, b'ompt')

.. guide-end

.. automodule:: libvt.recorder
   :members:
