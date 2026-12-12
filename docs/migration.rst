Migration notes
===============

Read :attr:`~libvt.terminal.Terminal.frame` wherever a caller needs the latest
complete display. :doc:`Published and working frames </topics/publications>`
shows the distinction during a render hold.

.. toctree::
   :hidden:

   topics/migrating-from-pyte

Keep a frame
------------

>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=8)
>>> term.feed(b"OK")
>>> saved = term.frame
>>> term.feed(b"!")
>>> saved.text, term.frame.text
('OK', 'OK!')

Move an existing caller
-----------------------

.. list-table::
   :header-rows: 1

   * - Caller needs
     - Published Frame API
   * - Current cells or a crop
     - Read :class:`~libvt.frame.Frame` or slice a :class:`~libvt.frame.Region`.
   * - Pending synchronized output
     - Call :meth:`~libvt.terminal.Terminal.working_frame`.
   * - New terminal output or interactive input
     - Feed output with :meth:`~libvt.terminal.Terminal.feed`. Deliver child input with :meth:`~libvt.session.Process.send_line`.
   * - A redraw or every publication
     - Compare a revision with :meth:`~libvt.terminal.Terminal.changes_since`. Register :meth:`~libvt.terminal.Terminal.observe` before an action to retain a continuous interval.
   * - A durable visual assertion
     - Use :func:`~libvt.testing.golden` with Syrupy or :func:`~libvt.testing.assert_box` for a literal physical layout.
   * - Exact continuation or failure replay
     - Restore a :class:`~libvt.recording.Checkpoint` or replay a :class:`~libvt.recording.Recording`. See :doc:`the checkpoint guide </topics/checkpoints>`.


Compare earlier visual goldens
-------------------------------

Syrupy accepts earlier version-one spellings of the same written intervals.
A capture with an unreported cursor field now preserves that uncertainty,
including in a crop. Review cursor changes before updating older snapshots.
See :doc:`Store a styled snapshot </topics/visual-snapshots>`.

Import optional integrations
----------------------------

Import fixture factories from :mod:`libvt.contrib.pytest` and the native
scanner selector from :mod:`libvt.contrib.accelerator`. The old
``libvt.pytest_plugin`` and ``libvt.accelerator`` imports still resolve the
same fixture and scanner functions. The :doc:`integration guide
</topics/integrations>` includes explicit pytest loading and native requirements.

Compare colors on a saved frame
-------------------------------

:class:`~libvt.style.RGB` accepts red, green and blue channels and compares
equal to a three-integer tuple. The imports :class:`~libvt.style.RgbColor`
and :class:`~libvt.style.IndexedColor` still work. Read the underline kind
using :class:`~libvt.style.UnderlineStyle` on a saved cell.

>>> from libvt import Terminal
>>> from libvt.style import RGB, UnderlineStyle
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[4:3;38;2;40;180;160mA")
>>> saved = term.frame
>>> term.feed(b"\x1b[0m\rB")
>>> saved[0, 0].style.underline is UnderlineStyle.CURLY
True
>>> saved[0, 0].style.fg == RGB(40, 180, 160)
True

Apply color parameters to a saved style
---------------------------------------

For a caller migrating from ``libvt.parser.parse_sgr``,
:func:`~libvt.style.sgr` accepts the current :class:`~libvt.style.Style`
and the parameter groups from :class:`~libvt.parser.Csi`.

>>> from libvt.parser import Parser
>>> from libvt.style import Style, sgr
>>> color, = Parser().feed(b"\x1b[38;2;1;;3m")
>>> sgr(Style(), color.params.groups).fg
(1, 0, 3)
