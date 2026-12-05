# `libvt.testing`

Tool-agnostic visual screen assertions, boxed VT + `SGR` snapshot
serialization, row-local scrubbing, and diff formatting with
no runtime dependencies:

```python
>>> import libvt
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = libvt.Terminal(rows=2, cols=18)
>>> term.feed(b"\x1b[1;32mOK\x1b[0m  port=54192\r\nready")
>>> print(serialize_vt_snapshot(vt_screen(term, scrubbers=[(r"port=\d+", "port=<PORT>")])))
size=18x2 cursor=(1,5,vis=True) alt=False modes=[]
┌──────────────────┐
│OK  port=<PORT>   │
│ready             │
└──────────────────┘
styles:
  r0[0..2]: bold fg=green
```

Given a {class}`~libvt.terminal.Terminal`, {func}`~libvt.testing.assert_screen`,
{func}`~libvt.testing.assert_screen_box`, and
{func}`~libvt.testing.format_screen_box` capture the live working buffer via
{meth}`~libvt.terminal.Terminal.snapshot`, while
{func}`~libvt.testing.vt_screen` and
{func}`~libvt.testing.serialize_vt_snapshot` read
{attr}`~libvt.terminal.Terminal.committed`. Pass `term.snapshot()` or
`term.committed` explicitly to inspect the same frame across both families (see
{ref}`testing-working-and-committed-frames`).

See {doc}`../topics/snapshots` and {doc}`../topics/testing` for choosing between
immutable {class}`~libvt.snapshot.Snapshot` objects, inline
{func}`~libvt.testing.assert_screen_box` checks, and
{func}`~libvt.testing.serialize_vt_snapshot` strings.

```{eval-rst}
.. automodule:: libvt.testing
   :members:
   :exclude-members: ScrubberSpec, VtTarget

.. py:type:: ScrubberSpec
   :module: libvt.testing
   :canonical: tuple[str | re.Pattern[str] | os.PathLike[str], str]

   ``(pattern, replacement)`` pair. Pass a ``str`` or :class:`re.Pattern` for a
   regex, or an :class:`os.PathLike` for a literal path substring outside a URI.
   :class:`pathlib.PureWindowsPath` matches either slash and either case of a
   leading drive letter. A matching Windows drive path takes precedence over
   a one-letter scheme, as in ``c:/Temp``. Supply a regex to match URI text.
   URI recognition follows captured soft wraps. Replacements stay within the
   visible row.

.. py:type:: VtTarget
   :module: libvt.testing
   :canonical: Terminal | Snapshot | Screen | RegionView | SupportsVtTarget

   Terminal, snapshot, screen, region slice, :class:`~libvt.testing.SupportsVtTarget` provider (such as :class:`~libvt.contrib.tmux.capture.TmuxCaptureResult`, :class:`~libvt.aio.AsyncTerminalStream`, or :class:`~libvt.aio.PtySession`), or pane wrapper exposing ``.terminal``, ``.snapshot``, or ``.capture_vt()`` accepted by :func:`~libvt.testing.vt_screen` and :func:`~libvt.testing.serialize_vt_snapshot`. A :class:`~libvt.terminal.Terminal` or wrapper exposing ``.terminal`` supplies :attr:`~libvt.terminal.Terminal.committed`; pass :meth:`~libvt.terminal.Terminal.snapshot` for the working buffer.
```
