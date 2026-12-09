Store a styled snapshot
=======================

Install ``libvt[syrupy]`` and request the :func:`~libvt.contrib.syrupy.vt_snapshot`
fixture. The :doc:`Syrupy recipe </examples/testing/syrupy-snapshots>` shows
a saved terminal alongside the matching cells.

A bare frame, a frame inside a list or mapping, and an unconfigured
:func:`~libvt.testing.vt_screen` use the same versioned
:func:`~libvt.testing.golden` presentation. Scrubbers replace the selected
text before the row is rendered. Explicit style, cursor-shape and transition
options select the corresponding :func:`~libvt.testing.serialize_vt_snapshot`
presentation.

Mask a machine-specific path
----------------------------

>>> from pathlib import PureWindowsPath
>>> from libvt import Terminal
>>> from libvt.testing import serialize_vt_snapshot, vt_screen
>>> term = Terminal(rows=1, cols=20)
>>> term.feed_text("C:/Temp/run")
>>> rules = [(PureWindowsPath("C:/Temp"), "<DIR>")]
>>> view = vt_screen(term.frame, scrubbers=rules)
>>> "<DIR>/run" in serialize_vt_snapshot(view)
True
>>> term.frame.text
'C:/Temp/run'

Compare an existing Amber snapshot with a :code:`size=` header by selecting
the explicit style presentation. Its cursor, buffer kind, modes and style
intervals use the legacy spelling.

>>> from libvt.contrib.syrupy import VtSnapshotExtension
>>> extension = VtSnapshotExtension.configure(scrubbers=rules)()
>>> legacy = vt_screen(term.frame, include_styles=True)
>>> extension.serialize(legacy) == serialize_vt_snapshot(term.frame, scrubbers=rules)
True
>>> extension.serialize(term.frame).splitlines()[0]
'libvt-frame 2 1x20'

Track written and skipped columns
---------------------------------

The ``libvt-frame 2`` header distinguishes these snapshots from version one.
A version-one row could represent a typed space or an empty column. Review
that difference when updating a baseline with ``pytest --snapshot-update``.

Each versioned row records its written extent. An ``unwritten Y,A:B``
record identifies a gap inside that extent, in zero-based, half-open display
columns. Moving a typed space across a gap changes the snapshot even when
the row text and cursor are identical. Scrubbers report the columns in the
resulting picture.

>>> term = Terminal(rows=1, cols=16)
>>> term.feed(b"/tmp\x1b[8G \x1b[13G!")
>>> from pathlib import PurePosixPath
>>> compact = VtSnapshotExtension.configure(scrubbers=[(PurePosixPath("/tmp"), "界")])()
>>> [s for s in compact.serialize(term).splitlines() if s.startswith("unwritten")]
['unwritten 0,2:5', 'unwritten 0,6:10']

Earlier versioned goldens stored only the row's written extent. Review the
new gap records when updating a saved sparse row. A dense row keeps its
existing representation. The explicit ``size=`` presentation records visible
text and style intervals.

Check the stored value
----------------------

.. code-block:: python

   from libvt.testing import golden

   def test_ready(vt_terminal, vt_snapshot):
       vt_terminal.feed(b"\x1b[1;32mOK")
       assert vt_snapshot == golden(vt_terminal.frame)

Run ``pytest --snapshot-update`` once to save the expected value. A later
failure identifies the changed physical columns. A nested mapping retains
each value's key path. See :class:`~libvt.contrib.syrupy.VtSnapshotExtension`
for shared scrubbers and :func:`~libvt.testing.vt_screen` for a selected region.
