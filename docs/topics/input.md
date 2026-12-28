# Encode keyboard, paste and mouse input

{py:meth}`~libvt.terminal.Terminal.encode` translates an event using the live
negotiated modes. The
{doc}`input protocol recipe </examples/protocols-events/input-protocols>`
compares retained input state with actual wire bytes.

## Send text or a key

```{doctest}
>>> from libvt import Terminal
>>> from libvt.input import Key, Text
>>> term = Terminal()
>>> term.encode(Text("ok"))
b'ok'
>>> term.encode(Key("Up"))
b'\x1b[A'
>>> term.feed(b"\x1b[?1h")
>>> term.encode(Key("Up"))
b'\x1bOA'
```

A {py:class}`~libvt.input.Key` names a physical or logical key. A
{py:class}`~libvt.input.Text` carries committed text. During a synchronized
hold {py:attr}`~libvt.terminal.Terminal.input_state` can be newer than the
last frame's input modes.

For an input method commit with no physical key, send the text once. When
the guest enables Kitty's report-all and associated-text flags, key number
zero carries all the committed code points. A key that produced text keeps
its own number.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.input import Key, Text
>>> term = Terminal()
>>> term.encode(Text("水")).decode()
'水'
>>> term.feed(b"\x1b[>31u")
>>> term.encode(Text("水é"))
b'\x1b[0;;27700:233u'
>>> term.encode(Key("e", text="é"))
b'\x1b[101;;233u'
```

An empty text commit sends no bytes. A standalone associated-text report
rejects control characters and lone surrogates. A key release omits any
associated text.

## Choose a submission

* {py:meth}`~libvt.session.Process.send_line` submits a single line and Enter
  together.
* {py:func}`~libvt.input.is_safe_paste` checks text before submitting
  {py:class}`~libvt.input.Paste`.
* {py:class}`~libvt.input.Mouse` uses zero-based cells. Supply device
  coordinates when negotiated pixel reporting needs them. A writable session
  tracks the pointer for its own transport.

For pixel reports, pass device coordinates or provide cell metrics so the
encoder can use the center of a cell. A writable session coalesces repeated
button drags in the same cell under mode 1002. A change of button,
modifiers or pixel position can produce another report. Mode 1003 reports
all motion. For an independent connection, use
{py:class}`~libvt.input.MouseTracker` and reset it when the connection changes.

## Send a mouse click

Pass a single `Mouse("click", (row, col), "left")` to
{py:meth}`~libvt.session.Process.send_event`. The session encodes the press
and release with the live modes and geometry in effect when the queue
accepts the click. This also applies to async sessions. A transport may
need several writes to deliver those bytes. Use separate `press` and
`release` events to hold a button across other input.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.input import Mouse
>>> term = Terminal()
>>> term.feed(b"\x1b[?1000;1006h")
>>> term.encode(Mouse("click", (2, 10), "left"))
b'\x1b[<0;11;3M\x1b[<0;11;3m'
```

Choose `left`, `middle` or `right` (button numbers 0, 1 or 2). Constructing
a click with a missing button, a wheel button or a boolean raises
`ValueError` even when tracking is off. A valid click sends no bytes with
tracking off. X10 tracking sends only the press.

If the queue refuses a click or you cancel it while waiting for space,
neither edge enters the queue and the previous drag stays active.

## Paste more than one line

Without bracketed paste, a line break can submit a command. The encoder
rejects it by default. Pass `allow_unbracketed_newlines=True` only for
a peer that should receive those line breaks. With `sanitize=True` the
encoder removes disallowed controls and keeps the printable characters.

The stand-alone {py:func}`~libvt.input.is_safe_paste` check assumes bracketed
paste by default. For a live terminal, pass the negotiated setting. The
encoder checks that setting again when it prepares the input.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.input import Paste, is_safe_paste
>>> term = Terminal()
>>> text = "one\ntwo"
>>> is_safe_paste(text, bracketed=term.input_state.bracketed_paste)
False
>>> term.encode(Paste(text, sanitize=True))
b'onetwo'
>>> term.feed(b"\x1b[?2004h")
>>> is_safe_paste(text, bracketed=term.input_state.bracketed_paste)
True
>>> term.encode(Paste(text))
b'\x1b[200~one\ntwo\x1b[201~'
```

## Send one input line

{py:meth}`~libvt.session.Process.send_line` rejects embedded carriage returns
and line feeds, including with `sanitize=True`. To submit a multiline
paste to a program you trust, pass {py:class}`~libvt.input.Paste` to
{py:meth}`~libvt.session.Process.send_event`. The asynchronous methods use
the same checks.
