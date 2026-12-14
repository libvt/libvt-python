(topics-tmux-screens)=

# Compose a tmux window

{py:func}`~libvt.contrib.tmux.compose` combines pane frames using window-local
coordinates. The {doc}`window recipe </examples/tmux/tmux-composite>` draws
the layout, focus and divider cells.

## Place the panes

```{doctest}
>>> from libvt.contrib import tmux
>>> layout = tmux.parse_layout("9x2,0,0{4x2,0,0,1,4x2,5,0,2}", active="%1")
>>> left = tmux.decode_capture("left", rows=2, cols=4)
>>> picture = tmux.compose(layout, {"%1": left}, tmux_version="3.4")
>>> picture.lines[0], "missing_panes" in picture.fidelity.unavailable
('left│', True)
```

A missing pane leaves its area blank. A missing active pane also leaves the
cursor unknown. Supply the server version to reproduce its border and cursor
rules. Zoom, pane labels and focus belong to the captured layout.

A cursor waiting to wrap can appear on an inner divider. At the right
edge of the whole window, tmux 3.7 and later hide that cursor. Earlier
versions draw it in the last column. When parsing a legacy split tree,
supply `active` from the server. A V2 JSON layout carries the active
flag and floating order.

## Read a native window

1. Execute {py:func}`~libvt.contrib.tmux.list_window` and parse its stdout into
   a {py:class}`~libvt.contrib.tmux.Layout`.
2. Execute {py:func}`~libvt.contrib.tmux.capture_window` for that layout and
   parse the complete reply.
3. Read {py:attr}`~libvt.contrib.tmux.WindowCapture.frame` for the composite.
   Check {py:attr}`~libvt.contrib.tmux.WindowCapture.layout_stable` before
   comparing panes from separate observations.

The listing retains border text and styles in `layout.borders`. A change
to the borders, geometry or focus during capture can leave
`layout_stable` false. The saved layout keeps its original labels.
Request `refresh_layout=True` or list the window again for the new labels.

If you own the tmux process calls, append each plan's `argv` after the
socket options. Give `parse` the complete output, including empty lines.

```python
import subprocess

from libvt.contrib import tmux


def capture(socket: str, window: str, server_version: str) -> tmux.WindowCapture:
    client = ["tmux", "-S", socket]
    listing = tmux.list_window(window)
    layout = listing.parse(subprocess.check_output([*client, *listing.argv]))
    plan = tmux.capture_window(layout, tmux_version=server_version)
    return plan.parse(subprocess.check_output([*client, *plan.argv]))
```

For status lines, copy mode and the client's own overlay, attach the tmux client
through {py:func}`~libvt.session.spawn`. The
{download}`working tmux sample <../../examples/tmux_screens.py>` compares the
client screen with the addressed pane.
