# Select a native printable-run scanner

{download}`Read native.py <../../companions/native.py>` and the
{download}`C scanner <../../companions/scanner.c>`. The Python parser retains
ownership of control dispatch and screen state.

## Compile and compare

```console
$ python companions/native.py
```

The smoke program invokes a C compiler, selects its shared library on one
terminal with {py:func}`~libvt.contrib.accelerator.select` and feeds the same
bytes to a Python-only terminal. It checks published frames and replies and
prints median redraw timings. Pass `None` to `select` to restore Python
scanning.

## One measured redraw

On CPython 3.14.6, Linux 6.18.58.1 WSL2 on AArch64, each path fed the same
5,572 bytes four times. The median whole-redraw time was **8.31 ms** with
Python scanning and **6.29 ms** with the C scanner. The final frame and
device replies matched. The command above reports the local timings in
nanoseconds.

The {doc}`object graph <object-graph>` locates the scanner at the parser
boundary.

## Select the packed-row engine

A second shared library, built from `native/engine` in the source
distribution, owns the visible rows of one terminal while input stays inside the
features it implements. Use {py:func}`~libvt.contrib.accelerator.status` to
find the installed engine. This example starts on Python and switches the
same terminal back to the engine when one is available.

```python
from libvt import Terminal
from libvt.contrib import accelerator

term = Terminal(rows=1, cols=8)
library = accelerator.status().library
accelerator.select(term, None)
term.feed(b"ready")
if library is not None:
    accelerator.select(term, library, mode="engine")
term.feed(b"!")
assert term.frame.text == "ready!"
```

`select` raises {py:exc}`RuntimeError` when the library reports another ABI or
fails its known-answer checks. Passing `None` adopts the engine's rows and
restores Python for that terminal. Other terminals keep their own selection.

The engine serves a terminal that has exact {py:class}`~libvt.Terminal` type, no
recorder or event handler, UTF-8 input, autowrap on, default margins and at most
4,096 rows and columns. A default `Terminal()` (2,000 rows of scrollback) is
served on its primary screen: rows that scroll off the top move into a native
archive that keeps Python's row and byte caps and charges, and Python reads the
archive on demand. Within a served terminal the engine applies UTF-8 text with
libvt's own width and grapheme tables (wide glyphs, combining marks and clusters
that keep their width, wide glyphs wrapping at the right margin), printable
ASCII, line controls, SGR, cursor movement, ED, EL, ECH, REP, device status
reports 5 and 6, and opaque OSC, DCS and APC strings. It stops at the exact byte
of anything else, such as invalid UTF-8, C1 controls, a join that changes a
glyph's width, an erase or write that cuts a wide glyph, other queries, other
modes, insert and delete, images and clipboard requests, and Python handles that
input.
