# Grid and integration modules

## Check a grid size

```{py:module} libvt.grid
```

{py:class}`~libvt.terminal.Terminal` owns a mutable `Grid` for each buffer.
Read published cells through {py:class}`~libvt.frame.Frame` and change the
viewport with {py:meth}`~libvt.terminal.Terminal.resize`. The geometry helper
lets a host check a proposed size against its cell limit before allocating
a terminal.

```{eval-rst}
.. autofunction:: geometry
```

```{doctest}
>>> from libvt import Config
>>> from libvt.grid import geometry
>>> geometry(2, 10, Config())
Size(rows=2, cols=10)
```

## Load an integration

```{py:module} libvt.contrib
```

Import an optional integration from `libvt.contrib` when you need it.
The earlier {py:mod}`libvt.accelerator` and {py:mod}`libvt.pytest_plugin`
paths lead to the same {doc}`scanner <accelerator/index>` and
{doc}`pytest fixtures <pytest-plugin/index>`.

```{doctest}
>>> from libvt.accelerator import select
>>> from libvt.contrib import accelerator
>>> select is accelerator.select
True
```

## Decode a pane

```{py:module} libvt.contrib.tmux_capture
```

The {doc}`tmux reference <tmux/index>` groups the pane, command and layout
operations under `libvt.contrib.tmux`. The capture module decodes stored
pane bytes and reports which observations the server supplied.

```{doctest}
>>> from libvt.contrib.tmux_capture import decode_capture
>>> decode_capture(b"ready", rows=1, cols=5).frame.text
'ready'
```

## Plan a capture

```{py:module} libvt.contrib.tmux_commands
```

Build a {py:class}`~libvt.contrib.tmux.CaptureCommand` for a pane or window.
The command supplies arguments for a tmux client and parses its reply.
Creating the command opens no connection.

```{doctest}
>>> from libvt.contrib.tmux_commands import capture_pane
>>> plan = capture_pane("%4")
>>> "%4" in plan.argv
True
```

## Read a window layout

```{py:module} libvt.contrib.tmux_window
```

Parse the advertised layout, then {py:func}`~libvt.contrib.tmux.compose`
the captured panes at their physical positions.

```{doctest}
>>> from libvt.contrib.tmux_window import parse_layout
>>> layout = parse_layout("8x2,0,0,9", active="%9")
>>> layout.size, layout.active
(Size(rows=2, cols=8), '%9')
```
