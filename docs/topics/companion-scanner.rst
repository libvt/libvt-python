Select a native printable-run scanner
=====================================

:download:`Read native.py <../../companions/native.py>` and the
:download:`C scanner <../../companions/scanner.c>`. The Python parser retains
ownership of control dispatch and screen state.

Compile and compare
-------------------

.. code-block:: console

   $ python companions/native.py

The smoke program invokes a C compiler, selects its shared library on one
terminal with :func:`~libvt.contrib.accelerator.select` and feeds the same bytes to a
Python-only terminal. It checks published frames and replies and prints
median redraw timings. Pass ``None`` to ``select`` to restore Python scanning.

One measured redraw
-------------------

On CPython 3.14.6, Linux 6.18.58.1 WSL2 on AArch64, each path fed the same
5,572 bytes four times. The median whole-redraw time was **8.31 ms** with
Python scanning and **6.29 ms** with the C scanner. The final frame and
device replies matched. The command above reports the local timings in
nanoseconds.

The :doc:`object graph <object-graph>` locates the scanner at the parser boundary.
