% example-for: tmux/capture-pane

Prepare the command for one pane without consulting the current client
selection. A nonce delimits the pane's metadata and cells in the eventual server
response.

```{doctest}
>>> from libvt.contrib import tmux
>>> plan = tmux.capture_pane("%8", history_lines=0, nonce="readpane8")
>>> "%8" in plan.argv, "capture-pane" in plan.argv, plan.argv[-1]
(True, True, 'readpane8:end')
```

% example-for: tmux/capture-window

Build a whole-window capture for a known layout. Each identified pane is
addressed individually and its server replies are decoded together.

```{doctest}
>>> from libvt.contrib import tmux
>>> layout = tmux.parse_layout("8x2,0,0{3x2,0,0,1,4x2,4,0,2}", window_id="@3")
>>> request = tmux.capture_window(layout, nonce="window03")
>>> "@3" in request.argv, {"%1", "%2"} <= set(request.argv), request.argv[-1]
(True, True, 'window03:end')
```

% example-for: tmux/capturecommand

A partial control response cannot become a complete pane capture. Use the same
{py:attr}`CaptureCommand.argv` and decoder for each invocation.

```{doctest}
>>> from libvt.contrib import tmux
>>> job = tmux.capture_pane("%2", nonce="snapshot2")
>>> try:
...     job.parse(b"snapshot2:before\n")
... except ValueError as failure:
...     print("incomplete" in str(failure), job.argv[-1])
True snapshot2:end
```

% example-for: tmux/compose

Compose two saved pane frames around a vertical divider. The right pane starts
at column four on the resulting window.

```{doctest}
>>> from libvt.contrib import tmux
>>> layout = tmux.parse_layout("8x2,0,0{3x2,0,0,1,4x2,4,0,2}")
>>> left = tmux.decode_capture(["abc"], rows=2, cols=3)
>>> right = tmux.decode_capture(["done"], rows=2, cols=4)
>>> window = tmux.compose(layout, {"%1": left.frame, "%2": right.frame})
>>> window[0].text, window[0, 4].text
('abc│done', 'd')
```

% example-for: tmux/controlevent

An extended-output record retains its addressed pane, flow-control age and
decoded raw bytes.

```{doctest}
>>> from libvt.contrib import tmux
>>> parser = tmux.ControlParser()
>>> row, = parser.feed(rb"%extended-output %4 25 : hello\015" + b"\n")
>>> row.kind, row.pane_id, row.age_ms, row.data
('extended-output', '%4', 25, b'hello\r')
```

% example-for: tmux/controlparser

Split an octal escape across network reads. {py:meth}`ControlParser.feed` waits
for the complete control record before decoding its bytes.

```{doctest}
>>> from libvt.contrib import tmux
>>> parser = tmux.ControlParser()
>>> parser.feed(b"%output %1 one\\0")
[]
>>> (record,) = parser.feed(b"15two\n")
>>> record.pane_id, record.data
('%1', b'one\rtwo')
```

% example-for: tmux/decode-capture

Supply the collecting client's pane metadata with the flagged display lines. The
resulting capture preserves the addressed pane and its known cursor position.

```{doctest}
>>> from libvt.contrib import tmux
>>> meta = {"pane_id": "%4", "rows": 1, "cols": 6, "cursor_y": 0, "cursor_x": 3}
>>> pane = tmux.decode_capture(["- ok"], flagged=True, metadata=meta)
>>> pane.pane_id, pane.frame.lines, tuple(pane.frame.cursor.position)
('%4', ('ok',), (0, 3))
```

% example-for: tmux/default-profile

Inspect the default inner tmux identity, then use {py:func}`profile` to choose
the version of a captured server.

```{doctest}
>>> from libvt.contrib import tmux
>>> tmux.PROFILE.version, tmux.profile("3.4").version
('tmux/3.8a', 'tmux/3.4')
```

% example-for: tmux/layout

Derive each pane's cell rectangle from a native layout. Here one three-column
pane, a divider and one four-column pane fill the eight-column window.

```{doctest}
>>> from libvt.contrib import tmux
>>> layout = tmux.parse_layout("8x2,0,0{3x2,0,0,1,4x2,4,0,2}", active="%2")
>>> [(pane, rect.col, rect.cols) for pane, rect in layout.panes], layout.active
([('%1', 0, 3), ('%2', 4, 4)], '%2')
```

% example-for: tmux/list-window

Address a window explicitly. The command combines a window descriptor and a pane
listing before the final response boundary.

```{doctest}
>>> from libvt.contrib import tmux
>>> job = tmux.list_window("@3", nonce="window03")
>>> "@3" in job.argv, "list-panes" in job.argv, job.argv[-1]
(True, True, 'window03:end')
```

% example-for: tmux/paneborder

Attach an already expanded pane title to a top border for composition. The
border record preserves the active and inactive style declarations
independently.

```{doctest}
>>> from libvt.contrib import tmux
>>> from dataclasses import replace
>>> layout = tmux.parse_layout("12x3,0,0,1", active="%1", border_status="top")
>>> border = tmux.PaneBorder(active_style="fg=green", text="BUILD")
>>> titled = replace(layout, borders=(("%1", border),))
>>> pane, options = titled.borders[0]
>>> pane, options.text, options.active_style
('%1', 'BUILD', 'fg=green')
```

% example-for: tmux/panecapture

Import a physical pane without cursor metadata. Its text remains available, and
the fidelity record explains which cursor coordinate could not be recovered.

```{doctest}
>>> from libvt.contrib import tmux
>>> capture = tmux.decode_capture(["build"], rows=1, cols=8)
>>> capture.frame[0].text, capture.frame.cursor is None
('build', True)
>>> "cursor_position" in capture.fidelity.unavailable
True
```

% example-for: tmux/savedprimarycapture

Group saved-primary screen evidence when capturing a pane currently running in
alternate screen mode.

```{doctest}
>>> from libvt.contrib import tmux
>>> capture = tmux.decode_capture(
...     ["- ALT"],
...     rows=1,
...     cols=8,
...     metadata={"alternate_on": True},
...     flagged=True,
...     saved_primary=tmux.SavedPrimaryCapture(capture=["- MAIN"]),
... )
>>> capture.frame.text, capture.primary.text if capture.primary else None
('ALT', 'MAIN')
```

% example-for: tmux/parse-layout

Read a version-one tmux layout descriptor with its leading checksum. The
resulting {py:class}`Layout` uses row/column extents in display cells.

```{doctest}
>>> from libvt.contrib import tmux
>>> layout = tmux.parse_layout("abcd,17x4,0,0,3", window_id="@2")
>>> tuple(layout.size), layout.window_id, [(p, tuple(rect)) for p, rect in layout.panes]
((4, 17), '@2', [('%3', (0, 0, 4, 17))])
```

% example-for: tmux/parse-version

Normalize the tool's version banner when selecting capture behavior. A
patch-letter suffix retains the same major/minor comparison.

```{doctest}
>>> from libvt.contrib import tmux
>>> tmux.parse_version("tmux 3.5a"), tmux.parse_version((3, 8))
((3, 5), (3, 8))
```

% example-for: tmux/profile

Choose an inner tmux version for a detached terminal and inspect its
device-attribute reply. No control socket is needed for this path.

```{doctest}
>>> from libvt.contrib import tmux
>>> from libvt import Config, Terminal
>>> guest = tmux.profile("3.4")
>>> term = Terminal(rows=1, cols=4, config=Config(profile=guest))
>>> term.feed(b"\x1b[c")
>>> guest.version, term.take_replies() == guest.identity.da1
('tmux/3.4', True)
```

% example-for: tmux/unescape-tmux-control-output

Decode only the payload part of a completed record. A complete octal sequence
becomes one byte while an unfinished sequence remains literal.

```{doctest}
>>> from libvt.contrib import tmux
>>> tmux.unescape_tmux_control_output(rb"A\015B\04")
b'A\rB\\04'
```
