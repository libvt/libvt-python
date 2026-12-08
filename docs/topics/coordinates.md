# Locate, crop and search physical cells

{py:class}`~libvt.frame.Region` uses zero-based display coordinates. Its right
and bottom slice bounds are exclusive. The
{doc}`slicing recipe </examples/terminal-basics/views-slicing>` shows a cropped
panel and its style runs.

## Crop a column

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=6)
>>> term.feed(b"ABCDEF\r\nghijkl")
>>> panel = term.frame[:, 1:5]
>>> panel[:, -1].display_lines
('E', 'k')
>>> panel[0, 1:3].columns, panel[0, 1:3].full_row.text
(range(2, 4), 'ABCDEF')
```

A half-selected wide glyph becomes a blank in its original style.
{py:attr}`~libvt.frame.Row.full_row` still points to the retained complete row.

## Find scrollback coordinates

```{doctest}
>>> from libvt import Config, Terminal
>>> term = Terminal(rows=2, cols=6, config=Config(scrollback=1))
>>> term.feed(b"east\r\nwest\r\nnorth\r\nsouth")
>>> frame = term.frame
>>> frame.evicted_total, frame.scrolled_total, frame.at_abs(1).text
(1, 2, 'west')
>>> frame.viewport_row(3)
1
```

The oldest retained row has number `evicted_total`. The viewport starts
at `scrolled_total`. Calling `at_abs` outside the retained interval raises
`IndexError`. Calling `viewport_row` for a row outside the display returns
`None`. A reflow can move text between rows. Use a bookmark to follow a
particular occurrence, even when another match has identical text.

## Match and export

* {py:meth}`~libvt.frame.Region.find` searches logical text across eligible
  wraps. {py:meth}`~libvt.frame.Region.find_cells` returns physical spans on
  individual rows.
* {py:meth}`~libvt.observation.View.bookmark` can locate a retained match after
  reflow. The
  {doc}`scrollback recipe </examples/terminal-basics/scrollback-reflow>` shows
  how the saved view moves. Each scroll or bookmark operation reads one
  publication, including when a session is already producing the next frame.
* {py:meth}`~libvt.frame.Frame.to_html` and {py:meth}`~libvt.frame.Frame.to_vt`
  export a saved viewport using the captured palette and hyperlinks.

When a crop cuts through a wide glyph, the visible half can retain its
style. In a one-column viewport, VT export can paint its background and
leave the blank unwritten. Recreating a link, protection or other style
attributes on that blank requires room for both halves.

A search matches complete graphemes. A cursor jump leaves spaces before
the next written glyph. A cropped region joins a soft wrap only if the crop
still includes both margins. Use `across_wraps=False` to keep each side
of a wrap separate. A bookmark on a match that starts with a newline
points to the first matching cell. A bookmark keeps the identity of that
cell. Rewriting the same text in its place expires the original mark.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=5)
>>> term.feed(b"RE\x1b[5GADY")
>>> term.frame.logical_text, term.frame.find("READY")
('RE  ADY', ())
>>> [(span.row, span.start, span.stop) for span in term.frame.find("RE  ADY")[0].spans]
[(0, 0, 5), (1, 0, 2)]
```

## Keep a frame across a resize

Both buffers follow {py:meth}`~libvt.terminal.Terminal.resize`. A retained
frame keeps its own dimensions. During reflow the last row of a line keeps
the erase colors that fit in the new width. Trailing erased blanks occupy
display columns and add no text. An explicit space remains searchable.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b" \x1b[44m\x1b[K")
>>> row = term.frame[0]
>>> row.text, row.text_used, row.used
(' ', 1, 5)
```

Frames, regions, rows, cells and cursors are immutable. Assigning or deleting
a field raises `FrozenInstanceError`, a subclass of `AttributeError`.
For a name outside the declared fields,
slotted frozen dataclasses can raise `TypeError` on Python 3.12, 3.13
and PyPy.

## Distinguish written spaces from erasures

A written space counts toward {py:attr}`~libvt.frame.Row.text`. Erasing a
wide glyph clears both cells. A trailing erased cell keeps its background
for painting and drops out of the written text. Use
{py:attr}`~libvt.frame.Row.display_text` for the padded row.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed_text("A界\x1b[44m\x1b[3G\x1b[K")
>>> term.frame[0].text, term.frame[0].display_text
('A', 'A   ')
>>> term.frame[0, 2].written, term.frame[0, 2].style.bg.name
(False, 'BLUE')
```
