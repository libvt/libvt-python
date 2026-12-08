(topics-migrating-from-pyte)=

# Migrating from `pyte`

Create one {class}`~libvt.terminal.Terminal` for the stream and its display.
Pass `rows` and `cols` by name. Set the history limit with
{class}`~libvt.config.Config`.

```{doctest}
>>> from libvt import Config, Terminal
>>> term = Terminal(rows=24, cols=80, config=Config(scrollback=1_000))
>>> term.feed(b"\x1b[2;5Hhello")
>>> frame = term.frame
>>> tuple(frame.size), tuple(frame.cursor.position)
((24, 80), (1, 9))
>>> frame[1, 4].text
'h'
```

The wire uses one-based coordinates. {class}`~libvt.frame.Frame` indexes
rows and display cells from zero. Use `frame.lines` for written text and
`frame.display_lines` for rows padded to their display width. The
{doc}`coordinate guide <coordinates>` shows how to crop a wide glyph.

Keep the frame to assert what a program displayed before its next redraw.
{meth}`~libvt.terminal.Terminal.changes_since` compares a retained revision
with the latest publication. See {doc}`publications` for synchronized output
and {doc}`attached-streams` to drive a remote application.
