# Wait for a transient repaint

Register {py:meth}`~libvt.terminal.Terminal.observe` before sending input.
One transport read can contain several publications. An observer can see a
prompt that reaches a publication. Unpublished text can be overwritten in
the same {py:meth}`~libvt.terminal.Terminal.feed` call. To follow the newest
screen, read {py:attr}`~libvt.terminal.Terminal.frame`.

## Read successive acknowledgments

{py:meth}`Session.wait_for <libvt.session.Session.wait_for>` and a fresh
{py:meth}`Observer.wait_for <libvt.observation.Observer.wait_for>` check an
unread initial frame once, then consume publications after their previous match. Use
{py:meth}`Observer.wait_for_next <libvt.observation.Observer.wait_for_next>`
when you want to ignore the initial frame and wait only for subsequent
publications. The same text can match twice when the child publishes it twice.

A string condition uses {py:meth}`~libvt.frame.Region.find`. A compiled
`str` regular expression (`re.compile(...)`) searches
{py:attr}`~libvt.frame.Frame.logical_text`. String conditions must be
nonempty and match complete graphemes. Both can cross a soft wrap and include
spaces left by cursor movement. For a physical row, pass a predicate such as
`lambda frame: "ready" in frame.lines`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"ACK 0")
>>> with term.observe() as seen, term.observe() as next_only:
...     term.feed(b"\rACK 1")
...     term.feed(b"\rACK 2")
...     all_replies = [seen.wait_for("ACK", timeout=0).text for _ in range(3)]
...     later = [next_only.wait_for_next("ACK", timeout=0).text for _ in range(2)]
>>> seen.initial.text, all_replies, later
('ACK 0', ['ACK 0', 'ACK 1', 'ACK 2'], ['ACK 1', 'ACK 2'])
```

## Retry a wait that failed

A wait that raises gives back the newest publication it read. After
{py:exc}`~libvt.errors.WaitTimeout`, {py:exc}`~libvt.errors.EndOfStream`, an
error in your predicate or a cancelled `await`, the next wait reads that
publication first, so a retry sees the frame on screen now instead of waiting
for the next change. The older publications the failed wait read stay consumed.
{py:meth}`~libvt.observation.Observer.wait_for_appearance` compares the frame it
gave back with the one before it, so a change at that frame still counts. A
closed or gapped observer gives nothing back.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.errors import WaitTimeout
>>> term = Terminal(rows=1, cols=8)
>>> with term.observe() as seen:
...     term.feed(b"\rone")
...     term.feed(b"\r\x1b[Ktwo")
...     try:
...         seen.wait_for("never", timeout=0)
...     except WaitTimeout:
...         print("timed out")
...     try:
...         seen.wait_for("one", timeout=0)
...     except WaitTimeout:
...         print("one was consumed")
...     print(seen.wait_for("two", timeout=0).text)
timed out
one was consumed
two
```

Polling with `timeout=0` leaves at most one publication for a retry.
This frame uses none of the observer's queue budget.

## Size an observer

An observer holds at most `capacity` unread publications and `max_bytes` of
them. A publication that a failed wait gave back counts against neither limit.
If more arrive than fit, the next read raises
{py:exc}`~libvt.errors.ObservationGap` with a baseline frame, as it does for any
reader that falls behind. A single wait can read more publications than
fit in the queue if it keeps up with the producer.

An observer charges each publication for the viewport, metadata, newly archived
rows and the index of a changed archive. Rows shared with an earlier archive do
not count again. Raise `max_bytes` when the reader can fall far behind while the
screen changes a lot.

## Catch a short-lived frame

Each synchronized-output reset below publishes one frame. The observer
retains the first while the terminal publishes the second.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> with term.observe() as frames:
...     term.feed(b"\x1b[?2026hYES\x1b[?2026l\x1b[?2026h\rNO!\x1b[?2026l")
...     visible = frames.wait_for_appearance("YES", timeout=1)
>>> visible.text, term.frame.text
('YES', 'NO!')
```

An ordinary read can overwrite text before it is published.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.errors import WaitTimeout
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"base")
>>> with term.observe() as frames:
...     term.feed(b"\rflash\rbase\x1b[K")
...     try:
...         frames.wait_for_appearance("flash", timeout=0)
...     except WaitTimeout:
...         print(term.frame.text)
base
```

## Handle a missed observation

* {py:exc}`~libvt.errors.WaitTimeout` carries the condition, last frame and
  parser state. A process capture adds raw bytes and EOF evidence. Once the
  exit status is collected, the message ends with `child exited with status N`
  on every platform. On Linux, a child whose status has not been collected yet
  reports its `/proc` state: `running`, `sleeping`, `in uninterruptible sleep`,
  `stopped`, `stopped by a tracer` or `exited`. Other platforms omit live
  child state.
* {py:exc}`~libvt.errors.EndOfStream` means the peer ended before the condition
  matched.
* {py:exc}`~libvt.errors.ObservationGap` means a bounded subscription lost
  continuity. Read its baseline and acquire a fresh subscription.

A session gives an active wait a turn
between synchronized redraws. A blocking wait from the same session's
event callback raises `RuntimeError`.

A session predicate can inspect {py:attr}`~libvt.session.Session.eof`. A pending
wait gets a chance to match when the peer closes, even with unchanged cells.
A wait started after EOF checks the final revision once.

The
{doc}`incremental redraw recipe </examples/terminal-basics/incremental-deltas>`
shows how a renderer can compare revisions after skipping intermediate frames.
