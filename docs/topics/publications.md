# Read a published or working frame

Read {py:attr}`~libvt.terminal.Terminal.frame` for the most recent publication.
{py:meth}`~libvt.terminal.Terminal.working_frame` captures the cells currently
being painted. The {doc}`frame recipe </examples/terminal-basics/snapshots>`
shows both views during a synchronized update.

## Inspect a pending repaint

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"base")
>>> saved = term.frame
>>> term.feed(b"\x1b[?2026h\rflash")
>>> term.frame is saved, term.working_frame().text
(True, 'flash')
>>> term.feed(b"\x1b[?2026l")
>>> saved.text, term.frame.text
('base', 'flash')
```

## Advance a reader

* {py:meth}`~libvt.terminal.Terminal.changes_since` reports the rows and spans a
  renderer should repaint since its own revision.
* {py:meth}`~libvt.frame.Frame.row_changes_since` supplies row changes between
  two retained frames. {py:meth}`~libvt.frame.RowChanges.apply_rows` advances a
  mutable consumer's history and viewport.
* {doc}`Wait for a transient repaint <session-waits>` to consume a continuous
  interval. A bounded reader that falls behind receives
  {py:exc}`~libvt.errors.ObservationGap`.

Keep the revision from each draw. The terminal can compare it with a later
publication even after the renderer releases the old frame.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"flash")
>>> revision = term.frame.revision
>>> term.feed(b"\rFlash")
>>> paint = term.changes_since(revision)
>>> paint.full_repaint, paint.frame.text
(False, 'Flash')
```

Check {py:attr}`~libvt.frame.Changes.full_repaint` before applying individual
spans. When a revision ages out of the comparison window, draw the whole frame.

{py:meth}`~libvt.terminal.Terminal.finish` lets existing observers drain the
final publication. After a hard {py:meth}`~libvt.terminal.Terminal.reset` opens
a new input epoch, call {py:meth}`~libvt.terminal.Terminal.observe` again to
follow it. Keep each renderer's {py:class}`~libvt.frame.Revision` with its view.
A new view reports a full repaint for the old view's revision.
