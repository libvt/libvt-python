Compose a tmux window
=====================

:func:`~libvt.contrib.tmux.compose` combines pane frames using window-local
coordinates. The :doc:`window recipe </examples/tmux/tmux-composite>` draws
the layout, focus and divider cells.

Place the panes
---------------

>>> from libvt.contrib import tmux
>>> layout = tmux.parse_layout("9x2,0,0{4x2,0,0,1,4x2,5,0,2}", active="%1")
>>> left = tmux.decode_capture("left", rows=2, cols=4)
>>> picture = tmux.compose(layout, {"%1": left}, tmux_version="3.4")
>>> picture[0, 4].text, "missing_panes" in picture.fidelity.unavailable
('│', True)

A missing pane leaves its area blank. A missing active pane also leaves the
cursor unknown. Supply the server version to reproduce its border and cursor
rules. Zoom, pane labels and focus belong to the captured layout.

Read a native window
--------------------

1. Execute :func:`~libvt.contrib.tmux.list_window` and parse its stdout into a :class:`~libvt.contrib.tmux.Layout`.
2. Execute :func:`~libvt.contrib.tmux.capture_window` for that layout and parse the complete reply.
3. Read :attr:`~libvt.contrib.tmux.WindowCapture.frame` for the composite. Check :attr:`~libvt.contrib.tmux.WindowCapture.layout_stable` before comparing panes from separate observations.

For status lines, copy mode and the client's own overlay, attach the tmux
client through :func:`~libvt.session.spawn`. The :download:`working tmux sample <../../examples/tmux_screens.py>`
compares the client screen with the addressed pane.
