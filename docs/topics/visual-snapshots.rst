Store a styled snapshot
=======================

Install ``libvt[syrupy]`` and request the :func:`~libvt.contrib.syrupy.vt_snapshot`
fixture. The :doc:`Syrupy recipe </examples/testing/syrupy-snapshots>` shows
a saved terminal alongside the matching cells.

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
