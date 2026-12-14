(tmux-row-bookmarks)=

# Follow live tmux pane output

{py:func}`~libvt.contrib.tmux.connect` attaches a control client to a named
session. {py:meth}`~libvt.contrib.tmux.ControlClient.watch_pane` follows the
current occupant of one pane in that session. Live observation needs
tmux 3.2 or later. A one-time capture can address another session's pane.
Watching it requires a client attached to that session.

## Wait for the application

```python
from libvt.contrib import tmux


async def read_ready(socket: str, session: str, pane: str) -> str:
    async with tmux.connect(socket=socket, session=session) as server:
        watched = await server.watch_pane(pane)
        frame = await watched.wait_for("READY", timeout=30)
        return frame.text
```

The {download}`live tmux sample <../../examples/tmux_screens.py>` exercises a
private server, a pane in copy mode, resize, focus and the application's key
acknowledgement. Run it from the unpacked source distribution.

## Recover after a resize or respawn

A new geometry or PID starts a new pane epoch. When an existing subscriber
receives {py:exc}`~libvt.errors.ObservationGap`, read its baseline and subscribe
again. Establish the replacement application's ready prompt before sending a
key. Capture and resumption preserve a split control sequence at the boundary.
Calling `await watched.resync()` also starts a new epoch. If the pane
moves to another session, its old handle closes. Attach to the destination
session to follow it there.

(tmux-bare-payload)=

## Read one payload

If a control client already split off the `%output` header, decode its
payload with {py:func}`~libvt.contrib.tmux.unescape_tmux_control_output`.

```{doctest}
>>> from libvt.contrib import tmux
>>> tmux.unescape_tmux_control_output(rb"ready\015\012")
b'ready\r\n'
```

{py:meth}`~libvt.contrib.tmux.ControlParser.feed` accepts the whole record,
including fragments split inside an escape. A command number, timestamp and
flags identify the matching end or error record. Extended output includes
`age_ms`. Check `truncated` when a line or reply block exceeds its byte limit.

{doc}`Control-mode records </examples/tmux/tmux-control>` traces command
identities, output bytes and event order. Detaching the client leaves the
server running.
