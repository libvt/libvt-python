# `libvt.contrib.tmux`

```{eval-rst}
.. py:module:: libvt.contrib

.. automodule:: libvt.contrib.tmux
   :no-members:
```

## `libvt.contrib.tmux.profile`

```{eval-rst}
.. automodule:: libvt.contrib.tmux.profile
   :members:
   :no-private-members:
```

## `libvt.contrib.tmux.capture`

### Continue after a capture

{attr}`~libvt.contrib.tmux.capture.CaptureCompleteness.exact_cells`
describes the captured frame. Later input can depend on earlier bytes.
{attr}`~libvt.contrib.tmux.capture.CaptureCompleteness.unexposed_fields`
reports state outside the capture's visible cells.

- `preceding_graphic` is the glyph that a following REP (`CSI Ps b`) repeats.
  A cursor movement can clear it without changing the visible cells.
- `grapheme_continuation` is the state used to join a following combining
  mark or emoji component to the preceding glyph.
- `utf8_prefix` is an incomplete UTF-8 code point at the checkpoint.

{class}`~libvt.contrib.tmux.control.TmuxPaneSync` feeds the pending escape
bytes tmux returns through `capture-pane -P -C`. The native command can
return an empty prefix while the UTF-8 decoder still has buffered bytes.
Resume from a known input boundary when continuation must be exact. A
redraw that supplies complete encoded text and establishes its own first
graphic can serve as that checkpoint.

```{eval-rst}
.. automodule:: libvt.contrib.tmux.capture
   :members:
   :no-private-members:
   :exclude-members: CaptureInput

.. py:type:: CaptureInput
   :module: libvt.contrib.tmux.capture
   :canonical: str | bytes | bytearray | collections.abc.Sequence[str]

   Accepted input representation for ``tmux capture-pane`` lines or raw text.
```

## `libvt.contrib.tmux.window`

```{eval-rst}
.. automodule:: libvt.contrib.tmux.window
   :members:
   :no-private-members:
   :exclude-members: TmuxPaneSource

.. py:type:: TmuxPaneSource
   :module: libvt.contrib.tmux.window
   :canonical: Snapshot | Screen | Terminal | TmuxCaptureResult | object

   Accepted per-pane state source for :func:`~libvt.contrib.tmux.window.composite_tmux_window`.
```

## `libvt.contrib.tmux.control`

```{eval-rst}
.. automodule:: libvt.contrib.tmux.control
   :members:
   :no-private-members:
   :exclude-members: TmuxControlEvent

.. py:type:: TmuxControlEvent
   :module: libvt.contrib.tmux.control
   :canonical: TmuxCommandBlock | TmuxOutput | TmuxExtendedOutput | TmuxPause | TmuxContinue | TmuxLayoutChange | TmuxSubscriptionChanged | TmuxExit | TmuxNotification

   Union of typed events emitted by :meth:`~libvt.contrib.tmux.control.TmuxControlParser.feed`.
```
