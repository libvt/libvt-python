Sessions and adapters
=====================

``spawn`` takes an executable and arguments. A supplied environment replaces
the launch environment, including an empty mapping. With the default
environment, the process advertises the selected profile's TERM. The backend
establishes the controlling terminal and applies geometry before execution.

Both run helpers validate their arguments before launching the child. Pass
a sequence of text paths, a text working directory and a mapping of text
environment names to text values. An empty argument following the executable
is valid. Durations are finite, nonnegative monotonic seconds. Passing
``None`` permits an unlimited wait. Boolean values cannot specify a timeout,
dimension or byte budget. POSIX PTYs accept dimensions up to 65,535 and
ConPTY up to 32,767, subject to the configured cell limit.

``send_line`` queues text and Enter as a single submission. ``drain`` waits
for transport acceptance of the bytes already queued when the call begins.
A live drain raises ``ClosedSession`` if the endpoint closes with those
bytes still pending. A POSIX master write can also fail while the slave is
connected. Then ``drain`` and subsequent sends raise ``BackendError`` with
``operation="write"``, the native cause and a capture. Output and exit
remain observable. Wait for an application acknowledgment to establish
that the child acted on the bytes. ``wait_exit`` watches the directly owned
process. On Linux a descendant that retains the PTY slave can write after
the session leader exits. FreeBSD 15.1 revokes the controlling terminal on
leader exit. A later slave write then fails with ENXIO and the master can
return zero bytes.
An attached pipe can retain a descendant writer on either system. The
reader publishes bytes written through that open pipe after the leader
exits. ``wait_eof`` returns its final frame. Calling ``capture`` samples the
emulator-facing raw tail, byte count, backend, end reason and EOF observation.

Pass ``raw_limit`` to ``spawn``, ``run`` or ``aio.attach`` to choose how many
output bytes a capture retains. The default is 65,536. With ``raw_limit=0``,
the capture still counts all output and exposes the full published viewport. A completed result exposes the direct child’s exit status. Call
``result.check_returncode()`` to raise ``ProcessFailed`` on a nonzero status.
The exception carries the same result, including the final publication.

Both ``run`` helpers send large inputs in chunks under the deadline for the
entire run. A cooperative child can receive more than the live input queue
can hold. When the child closes input early, the helper still collects its
direct exit status and final output. ``result.input_delivery.requested_bytes``
counts the encoded input. ``accepted_bytes`` counts bytes accepted by native
writes before closure, excluding device replies. ``complete`` compares those
counts. Use a reply from the child to learn whether it consumed the input.
Passing no input yields ``input_delivery=None``. Passing an empty buffer
records zero requested bytes and zero accepted bytes. A run timeout carries
its failing phase and the capture sampled after cleanup.

A session's ``wait_for`` error carries the requested ``condition``, last
observed ``frame``, transport ``capture``, ``parser_state``, ``eof`` and up to
256 ``recent_bytes`` within the raw capture budget. Its one-line message
shows a bounded frame excerpt. The exception note reports the cursor,
modes and recent wire controls. Pass ``attach_note=False`` to omit that note.
EOF before a match raises ``EndOfStream`` with the same evidence.

A registered ``wait_for`` evaluates consecutive publications in the
calling task or thread. A single read can contain many synchronized
commits. The read pump gives registered waiters time to evaluate them
between batches. An ordinary read publishes its final drawing at the end.
A predicate that depends on ``session.eof`` can also match the final
frame when the peer ends without drawing again. Each ``observe()``
reader keeps its own count and byte limits. A stalled reader receives
``ObservationGap`` when it overruns its interval.

Closing an attached source finishes the bytes its reader already returned.
The next read remains with the caller. If the reader supplies ``at_eof()``,
an explicit close can record peer EOF after consuming the last bytes.

On an attached stream, ``wait_eof`` observes the final read publication while
the writer may still be draining. ``wait_closed`` waits through the queued
writes and any owned writer's ``wait_closed``. Explicit ``aclose`` can
abandon queued writes. Concurrent close calls wait for the same cleanup,
including when a caller is cancelled. An endpoint failure raises
``BackendError`` with its native exception in ``__cause__``. An explicit
close reports an outstanding failure once. Later ``wait_closed`` calls
can still retrieve that failure.

On a POSIX terminal with echo enabled, the writer lets the read pump
collect line-discipline output between bounded native writes. Cooked
input and application output share the same captured byte stream.
The native FreeBSD line discipline can ring the bell under input pressure.
Those BEL bytes count toward ``capture.raw_total`` and can occupy a
bounded raw tail. Read the child's acknowledgement or digest to determine
what its application received.
Use ``PosixPty(mode="cbreak")`` for immediate input with terminal signal
characters enabled. ``mode="cooked"`` retains the initial line discipline,
as does ``"native"``. The ``echo`` override applies after selecting the mode.

On Linux a master that has lost its last slave reports EOF after delivering
its buffered bytes. An I/O error on a still-connected master raises
``BackendError``. When local close begins first, ``wait_closed`` waits for
the final bytes and descriptor release. Its capture can record an observed
hangup with ``end_reason="closed"``. A request for natural ``wait_eof`` on
that handle raises ``ClosedSession``.

An empty line submits only the negotiated Enter. A nonempty line uses the
active paste mode and appends one Enter in the same transport write.
Embedded CR or LF raises ``ValueError`` even when ``sanitize=True``.
Use ``paste`` to submit a multiline input. A submission waiting for queue
space uses the live mode at admission. Cancelling it before admission
leaves the connection's pointer state and queued bytes intact.

A native resize prepares the two emulator buffers before changing the host
size. A rejected native request preserves the old size and publication.
If the host accepts and the frontend fails during commitment,
``process.host_size`` reports the new size and ``BackendError.capture``
contains the last consistent frame and the error end reason.
Cancelling an async launch waits for the acquired child to be reaped.

On Windows the default ConPTY request uses ReleasePseudoConsole to support
natural EOF. ``ConPty(eof="close_on_exit")`` requests an explicit close when
the first process exits. That choice can affect remaining console clients.
Use ``wait_closed`` with that contract. The resulting capture records
``child_exit_close``. ``probe`` reports the selected backend's capabilities.

Use ``async with libvt.aio.attach(reader, writer)`` for a stream the caller
already owns. A reader alone produces a read-only handle. A borrowed writer
remains usable after detach. Pass ``own_transport=True`` to transfer close
ownership. ``apply_geometry`` supplies already-confirmed geometry.

For tmux use ``connect(socket=...)`` to attach a control client to an existing
server. ``watch_pane("%0")`` identifies a pane by its native ID. An attached
TUI shows the client's composed view and chrome. ``decode_capture`` preserves
the limited fidelity of an imported snapshot and ``compose`` arranges captures
in window coordinates.

The offline decoder accepts bytes, Unicode text or a list of physical lines.
Use ``flagged=True`` for the prefixes emitted by ``capture-pane -F``.
Unflagged text beginning with a flag letter stays literal. A trimmed
``-N -T`` capture establishes the written extent. Pass its matching ``-N``
capture as ``untrimmed_capture`` to recover styled trailing cells. A pair
that disagrees on text, prefix styles, flags or coverage cannot establish
those cells. Supply a ``-J`` companion with ``joined_capture`` when a
server supplies joined lines in place of line flags.

Pass a metadata mapping or tab-separated native format line to supply
geometry, cursor, modes, primary history size, title or directory. A
matching ``output_generation`` in ``post_metadata`` establishes generation
consistency. The immutable ``fidelity.unavailable`` names uncovered fields.
Each active or saved primary cursor requires both of its own coordinates.
A capture missing either coordinate carries ``cursor=None`` and
``cursor_position`` in that set. ``input_state`` is unknown on imported
frames because tmux cannot report the complete keyboard state.

A sampled mode has two parts. Membership in ``frame.modes`` gives its
enabled value and ``frame.fidelity.unavailable`` identifies missing fields.
For example, an omitted ``wrap_flag`` is unavailable. Supplying
``{"wrap_flag": False}`` reports autowrap off. Native flag formats use
``0`` and ``1``. An empty format, a negative value or an unrecognized string
supplies no Boolean. A complete ``private_modes`` inventory supplies DEC
private flags without a dedicated Boolean. An explicit Boolean takes
precedence. An empty collection is a known empty inventory. A blank native
format cannot establish one. ANSI insert mode requires ``insert_flag``.

>>> from libvt.contrib import tmux
>>> unknown = tmux.decode_capture("A", rows=1, cols=3)
>>> off = tmux.decode_capture("A", rows=1, cols=3, metadata={"wrap_flag": False})
>>> 7 in unknown.frame.modes, "wrap_flag" in unknown.fidelity.unavailable
(False, True)
>>> 7 in off.frame.modes, "wrap_flag" in off.fidelity.unavailable
(False, False)

``capture.primary_history`` includes supplied primary scrollback even when
the active frame is alternate. A separate ``saved_primary_capture`` and
its companions populate ``capture.primary``. A saved cursor coordinate of
4,294,967,295 is tmux's unsigned sentinel for an unavailable coordinate.
The pane's reported history size establishes the primary viewport's
absolute row number, including when only a suffix of history was captured.
A standalone unflagged list can omit blank final lines. The decoder keeps
the known history prefix, pads the viewport and records missing rows in
``fidelity.unavailable``.
On a flagged capture, tmux's P and O line flags supply primary prompt and
output boundaries at column zero. ``frame.prompt_zones`` identifies the
retained primary rows carrying those flags. A saved primary carries its
own boundaries. The full sampled line flags remain on ``capture.line_flags``.
Older servers without flagged capture supply no stored prompt positions at
attachment. Subsequent live OSC 133 and OSC 633 reports carry positions.

``tmux.connect(socket=path, session=name)`` attaches the control client to
that tmux session. Omitting ``session`` uses the server's usual attachment
selection. ``server.execute(tmux.capture_pane(...))`` can read an addressed
pane anywhere on the server. Live output follows membership in the attached
session. ``watch_pane`` raises ``ProtocolError`` for a pane outside it.
If a watched pane moves to another session, subscribers receive
``ObservationGap`` and the old handle raises ``ClosedSession``. An
independent client attached to the new session can observe that pane.
Live pane attachment requires tmux 3.2 or later for pause and continuation.

The capture decoder recognizes tmux's overline parameter ``5:3`` inside
compound SGR. For tmux before 3.5, a printed variation selector that
widens its base leaves ``grapheme_widths`` unavailable. A selector after an
already wide glyph retains its measured width. Captured private modes
identify one effective mouse-tracking mode and one coordinate encoding.

>>> from libvt.contrib import tmux
>>> pane = tmux.decode_capture(["- X"], rows=1, cols=2, flagged=True,
...     trim_trailing=True, untrimmed_capture=["- X\x1b[41m "])
>>> pane.frame.text, pane.frame[0, 1].written, pane.fidelity.exact_cells
('X', False, True)

An observed pane carries the capture's fidelity through its frame, waits and
subscriptions. Later output uses tmux's sampled tab stops, scroll region,
autowrap and cursor shape. When the server supplies a synchronized-output
flag during recapture, the observer holds the newly captured view until the
stream ends that update. tmux may reuse a pane ID on respawn. A change to its reported
PID starts another stream epoch with a fresh parser and captured viewport.
Before sending a key to a replacement application, wait for its ready
prompt in the new epoch. A key sent before the process enters raw mode
can be echoed by the terminal driver and flushed during the mode change.
The former observer raises ``ObservationGap``. Its ``baseline``, when
available, is the recovered publication. Acquire another subscription from
the pane to follow the current occupant. The control connection monitors the
pane PID and geometry through a client subscription or a pane list on older
servers. A native geometry change recaptures the pane and gives existing
subscribers a gap with the resized baseline. During attachment and recovery,
tmux pauses this client’s pane output, returns its cells and pending escape
bytes, then resumes delivery in the same native command group. A CSI split
across that boundary resumes at its captured prefix. Detaching invalidates the connection's handles and leaves the
server running.

``ControlParser.feed`` accepts complete records or fragments. A command
reply retains its timestamp, command number and flags. Only its matching end
or error guard closes the reply. Extended output retains the pane ID,
decoded bytes and ``age_ms``. A record that exceeded ``max_line_bytes``
or ``max_block_bytes`` sets ``truncated``.

.. _tmux-bare-payload:

Read a bare pane payload
------------------------

:func:`~libvt.contrib.tmux.unescape_tmux_control_output` accepts the bytes
after a control client has read the pane ID.

>>> from libvt.contrib import tmux
>>> tmux.unescape_tmux_control_output(rb"done\015\012")
b'done\r\n'

Composing a tmux window
-----------------------

Pass a legacy split tree or a V2 JSON layout to ``parse_layout``. A V2
layout supplies pane IDs, the active flag and floating order. For a legacy
tree, pass ``active`` from the server's active pane. The compositor takes
one published frame per supplied source, even when two IDs share a source.
Independent observations can come from different generations.

>>> layout = tmux.parse_layout("9x2,0,0{4x2,0,0,1,4x2,5,0,2}", active="%1")
>>> left = tmux.decode_capture("left", rows=2, cols=4)
>>> picture = tmux.compose(layout, {"%1": left}, tmux_version="3.4")
>>> picture.lines[0]
'left│'
>>> "missing_panes" in picture.fidelity.unavailable
True

Layout geometry determines the dividers around missing panes. A missing
active pane hides the window cursor and sets ``active_pane_cursor`` in
``fidelity.unavailable``. A supplied pane with an unknown cursor keeps
``cursor=None``. Complete full-width rows can keep a known soft wrap. A
source cursor waiting to wrap can land on an inner divider. At the window
right edge tmux 3.7 and later hide it, and earlier versions draw it in the
last physical column.

Pass ``zoomed=True`` for a zoomed composition. ``border_lines`` selects
single, double, heavy, simple, numbered (``number``) or blank borders
(``spaces`` or ``none``). ``border_status="top"`` or ``"bottom"``
allocates an extra row when parsing a native descriptor. A directly
constructed ``Layout.size`` already includes its status rows. The pane's
application title and native index label its border. The immutable result
uses window-local coordinates. To observe a client's own status, prompts
or copy mode, attach that client through a process session.

Reading native captures
-----------------------

A command builder returns an immutable ``CaptureCommand``. Use ``argv`` after
the executable and socket options when another library owns process I/O.
Parse the complete stdout, including empty lines. This example uses a
server you already own.

.. code-block:: python

   import subprocess
   from libvt.contrib import tmux

   def capture(socket: str, window: str) -> tmux.WindowCapture:
       client = ["tmux", "-S", socket]
       version = subprocess.check_output([*client, "-V"], text=True).strip()
       listing = tmux.list_window(window)
       layout = listing.parse(subprocess.check_output([*client, *listing.argv]))
       plan = tmux.capture_window(layout, tmux_version=version)
       return plan.parse(subprocess.check_output([*client, *plan.argv]))

``result.panes`` retains the source captures. ``result.frame`` is their
composed display. ``result.layout_stable`` compares the requested geometry
and focus with native observations on either side of the capture. A fresh
layout can be chosen by passing ``refresh_layout=True``. Each pane reports
its own generation and wrap evidence.

For a single pane, ``capture_pane("%0", tmux_version=version)`` includes
all available history. Use ``history_lines=0`` for the visible rows. From
tmux 3.4 the plan pairs trimmed and untrimmed samples. From 3.7 it requests
native per-row flags. Earlier versions compare joined output to the sampled
physical rows. Ambiguous joins leave ``fidelity.exact_wraps`` false.
``parse`` rejects missing, repeated and out-of-order capture boundaries.

An attached control client accepts the same plan via ``await server.execute(plan)``.
``server.version`` reports the attached server's version. ``await pane.resync()``
starts a new epoch on an existing observer. Its older subscriptions receive
an ``ObservationGap`` with the recovered publication. A cancelled capture or
a failed pane command drains its dispatched control replies before the
connection serves the next caller.

.. automodule:: libvt.session
   :members: spawn, run, Session, Process, Capture, Completed, InputDelivery
   :undoc-members:

.. automodule:: libvt.aio
   :members: spawn, run, attach, AsyncReadSession, AsyncWriteSession, AsyncProcess
   :undoc-members:

.. automodule:: libvt.backends
   :members: PosixPty, ConPty, probe, BackendInfo, Feature
   :undoc-members:

.. automodule:: libvt.contrib.tmux
   :members: connect, decode_capture, parse_layout, compose, profile, ControlParser, unescape_tmux_control_output, PaneCapture, capture_pane, list_window, capture_window, CaptureCommand, WindowCapture
   :undoc-members:


.. captured-pane-labels

A window listing retains each pane's expanded border format and its active and
inactive styles in ``Layout.borders``. Composition places left, centred and right
text by display column, including wide glyphs. Changing a pane border option
after discovery makes ``capture_window(layout).parse(...).layout_stable`` false.
The original captured layout still renders its retained labels. Use a new
listing or request ``refresh_layout=True`` to paint the new labels.

The left label section occupies the available columns first. A right
section retains its suffix when it exceeds the remaining width. Relative
centre positions use the space between them. An absolute centre overlays
the full label. Label widths and clipped wide glyphs follow the native
server version.
