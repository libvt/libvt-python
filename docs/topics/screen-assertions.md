# Check text, cells and wraps

{py:func}`~libvt.testing.assert_screen` checks what was written.
{py:func}`~libvt.testing.assert_box` also checks physical width and wrap
markers. The {doc}`boxed assertion recipe </examples/testing/assert-screen-box>`
shows the expected box beside the screen.

For {py:func}`~libvt.testing.assert_screen`, a string starting with a newline
drops common indentation and one framing newline at either end. Other strings
drop only a trailing newline and keep their leading spaces. An explicit empty
row still checks a physical row.

## Assert a wrapped row

```{doctest}
>>> from libvt import Terminal
>>> from libvt.testing import assert_box
>>> term = Terminal(rows=2, cols=3)
>>> term.feed(b"abcd")
>>> assert_box(term.frame, "┌───┐\n│abc│↪\n│d  │\n└───┘", cursor=(1, 1))
```

`↪` marks a soft-wrapped row. A wide glyph in the interior occupies two
columns. Borders drawn by the application remain ordinary interior cells.

## Compare two captured frames

In pytest, use `assert before == after` to compare two frames, regions
or goldens. The failure names the first differing cells by row and
column. It includes their styles and a boxed diff. A change outside the
cells, such as a new title, appears by field name.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"ready")
>>> before = term.frame
>>> term.feed(b"\r\x1b[31mready")
>>> before.lines == term.frame.lines
True
>>> before == term.frame
False
```

To compare only the text, pass the expected rows to
{py:func}`~libvt.testing.assert_screen`. To check a saved reference, see
{doc}`visual-snapshots`.

## Read the first difference

* {py:exc}`~libvt.errors.ScreenMismatch` identifies the physical row, column and
  complete glyph. A written space differs from unwritten padding.
* An invalid expected box raises `ValueError` for its border or width.
* {py:func}`~libvt.testing.format_screen_box` renders a retained frame,
  including its wrap markers.
* {py:func}`~libvt.testing.golden` also captures styles and hyperlinks. Its mask
  preserves the display width of each matched glyph.

An existing glyph keeps its stored columns when later input changes
grapheme mode. A mismatch after that glyph still points to the changed cell.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.errors import ScreenMismatch
>>> from libvt.testing import assert_screen
>>> term = Terminal(rows=1, cols=8)
>>> term.feed_text("\x1b[?2027h👩‍🔧X\x1b[?2027l")
>>> try:
...     assert_screen(term.frame, ["👩‍🔧Y"])
... except ScreenMismatch as error:
...     print(str(error).splitlines()[2])
First difference at row 0, column 2: expected 'Y', actual 'X'
```
