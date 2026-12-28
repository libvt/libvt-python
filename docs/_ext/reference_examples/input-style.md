% example-for: input/encode

Encode an arrow in the keyboard mode negotiated by the guest. Saving the earlier
{py:class}`InputState` preserves its original arrow encoding.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> from libvt.input import Key, encode
>>> normal = term.frame.input_state
>>> term.feed(b"\x1b[?1h")
>>> encode(Key("up"), normal), encode(Key("up"), term.frame.input_state)
(b'\x1b[A', b'\x1bOA')
```

% example-for: input/focus

Send a focus-out report only after the guest enables DEC focus reporting.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> from libvt.input import Focus
>>> before = term.encode(Focus(False))
>>> term.feed(b"\x1b[?1004h")
>>> before, term.encode(Focus(False))
(b'', b'\x1b[O')
```

% example-for: input/inputevent

Accept both key events and committed text in a frontend callback. Pass the
selected event to {py:meth}`~libvt.terminal.Terminal.encode`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> from libvt.input import InputEvent, Key, Text
>>> def dispatch(event: InputEvent) -> bytes:
...     return term.encode(event)
>>> dispatch(Key("enter")), dispatch(Text("界")).decode()
(b'\r', '界')
```

% example-for: input/inputstate

A captured frame retains paste negotiation. When the guest resets the mode, that
earlier {py:class}`InputState` still describes bracketed paste.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=5)
>>> term.feed(b"\x1b[?2004h")
>>> enabled = term.frame.input_state
>>> term.feed(b"\x1b[?2004l")
>>> enabled.bracketed_paste, term.frame.input_state.bracketed_paste
(True, False)
```

% example-for: input/is-safe-paste

Check a proposed paste before sending it. A literal bracketed-paste terminator
could end the guest's paste early.

```{doctest}
>>> from libvt.input import is_safe_paste
>>> is_safe_paste("two\nlines"), is_safe_paste("ok\x1b[201~more")
(True, False)
```

% example-for: input/key

Parse the frontend chord and submit it to
{py:meth}`~libvt.terminal.Terminal.encode`. Ctrl+Left carries its modifier in
the wire sequence.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> from libvt.input import Key
>>> key = Key.parse("ctrl+left")
>>> key.name, sorted(key.modifiers), term.encode(key)
('left', ['ctrl'], b'\x1b[1;5D')
```

% example-for: input/mouse

A left click in cell (1, 4) sends both edges at the one-based SGR mouse
address (5, 2).

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=3, cols=8)
>>> term.feed(b"\x1b[?1000h\x1b[?1006h")
>>> from libvt.input import Mouse
>>> term.encode(Mouse("click", (1, 4), button="left"))
b'\x1b[<0;5;2M\x1b[<0;5;2m'
```

% example-for: input/mousetracker

Track one connection's button drag under mode 1002. The second motion at the
same position is suppressed until the tracker resets.

```{doctest}
>>> from libvt.input import InputState, Mouse, MouseTracker
>>> tracker = MouseTracker()
>>> state = InputState(mouse_tracking=1002)
>>> event = Mouse("move", (1, 4), button="left")
>>> tracker.filter_event(event, state=state) == event
True
>>> tracker.filter_event(event, state=state) is None
True
>>> tracker.reset()
>>> tracker.filter_event(event, state=state) == event
True
```

% example-for: input/newlinemode

Select CRLF for a peer that requires it. {py:func}`paste_text` converts a CR, LF
or CRLF source boundary into one separator.

```{doctest}
>>> from libvt.input import Paste, paste_text
>>> paste = Paste("a\rb\nc\r\nd", newlines="crlf", allow_unbracketed_newlines=True)
>>> paste_text(paste, False, "utf-8")
b'a\r\nb\r\nc\r\nd'
```

% example-for: input/paste

Enable bracketed paste on a terminal, then encode a multiline paste under that
negotiated mode.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[?2004h")
>>> from libvt.input import Paste
>>> term.encode(Paste("one\ntwo"))
b'\x1b[200~one\ntwo\x1b[201~'
```

% example-for: input/paste-text

Use explicit encoding and newline choices for a stateless client. This Latin-1
peer receives a single CR.

```{doctest}
>>> from libvt.input import Paste, paste_text
>>> paste = Paste("café\nfin", newlines="cr", allow_unbracketed_newlines=True)
>>> paste_text(paste, False, "latin-1")
b'caf\xe9\rfin'
```

% example-for: input/text

Send committed input-method text as one logical event. The terminal encodes the
full grapheme sequence as UTF-8.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> from libvt.input import Text
>>> term.encode(Text("café界")).decode("utf-8")
'café界'
```

% example-for: modes/ansimode

Enable ANSI insert mode on an existing row. Inserting Z preserves the previous
characters to its right.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"abc\r\x1b[4hZ")
>>> from libvt.modes import AnsiMode
>>> AnsiMode.INSERT.value, term.frame.text
(4, 'Zabc')
```

% example-for: modes/modeset

Check ANSI and DEC mode membership on a published frame without colliding with
private mode 4.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.modes import AnsiMode, DecMode
>>> term = Terminal(rows=1, cols=6)
>>> term.feed(b"\x1b[4h")
>>> AnsiMode.INSERT in term.frame.modes, 4 in term.frame.modes, DecMode.AUTOWRAP in term.frame.modes
(True, False, True)
```

% example-for: modes/decmode

Inspect the published mode set using {py:class}`DecMode`. Entering and leaving
the alternate buffer changes its buffer identity.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[?1049h")
>>> from libvt.modes import DecMode
>>> DecMode.ALT_SAVE in term.frame.modes, term.frame.buffer_kind
(True, 'alternate')
```

% example-for: modes/decmode/alternate-screens-input-and-synchronization

Negotiate bracketed paste on the alternate screen. Screen identity and input
settings appear together on the published frame.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[?1049h\x1b[?2004h")
>>> term.frame.buffer_kind, term.frame.input_state.bracketed_paste
('alternate', True)
```

% example-for: modes/decmode/mouse-and-focus-modes

Inspect tracking and encoding independently after the guest enables mouse button
reports, SGR coordinates and focus reporting.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[?1000h\x1b[?1006h\x1b[?1004h")
>>> state = term.frame.input_state
>>> state.mouse_tracking, state.mouse_encoding, state.focus_reporting
(1000, 1006, True)
```

% example-for: modes/decmode/screen-and-cursor-modes

Hiding the cursor leaves its position intact. The selected {py:class}`DecMode`
also disappears from the frame's mode set.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=5)
>>> term.feed(b"A\x1b[?25l")
>>> from libvt.modes import DecMode
>>> term.frame.cursor.visible, term.frame.cursor.col, DecMode.SHOW_CURSOR in term.frame.modes
(False, 1, False)
```

% example-for: style/ansicolor

A standard SGR foreground retains its {py:class}`AnsiColor` identity. The next
cell becomes bright red without changing the previous cell.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[31mR\x1b[91mB")
>>> [cell.style.fg.name for cell in term.frame[0][:2].cells]
['RED', 'BRIGHT_RED']
```

% example-for: style/appearance

Resolve an RGB foreground in the context of a saved frame.
{py:meth}`Appearance.colors` also applies the cell's inverse setting.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[38;2;9;8;7mX\x1b[7mY")
>>> frame = term.frame
>>> tuple(frame.appearance.colors(frame[0, 0])[0]), tuple(frame.appearance.colors(frame[0, 1])[1])
((9, 8, 7), (9, 8, 7))
```

% example-for: style/color

Named, explicitly indexed and RGB foregrounds remain distinguishable on
{py:attr}`~libvt.style.Style.fg`. A consumer may resolve each through
{py:class}`Appearance`.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[31mA\x1b[38;5;1mB\x1b[38;2;9;8;7mC")
>>> [type(term.frame[0, col].style.fg).__name__ for col in range(3)]
['AnsiColor', 'Indexed', 'RGB']
```

% example-for: style/hyperlink

Close an OSC 8 hyperlink before writing the next cell. Only the first cell keeps
its target.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b]8;;https://example.org/\x1b\\A\x1b]8;;\x1b\\B")
>>> term.frame[0, 0].hyperlink.uri, term.frame[0, 1].hyperlink is None
('https://example.org/', True)
```

% example-for: style/indexed

Capture a 256-color foreground. It retains its palette index for later theme
resolution.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=3)
>>> term.feed(b"\x1b[38;5;197mX")
>>> from libvt.style import Indexed
>>> term.frame[0, 0].style.fg == Indexed(197)
True
```

% example-for: style/style

Reset only intensity with SGR 22. The next cell loses bold and retains the same
foreground.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[1;32mA\x1b[22mB")
>>> a, b = term.frame[0, 0].style, term.frame[0, 1].style
>>> a.bold, b.bold, a.fg == b.fg
(True, False, True)
```

% example-for: style/underlinestyle

A colon SGR selects a curly underline. The stored {py:class}`UnderlineStyle` can
be compared by name when drawing the cell.

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal(rows=1, cols=4)
>>> term.feed(b"\x1b[4:3mX")
>>> from libvt.style import UnderlineStyle
>>> term.frame[0, 0].style.underline == UnderlineStyle.CURLY
True
```

% example-for: style/wire

Take the emitted rendition from {py:func}`wire` and paint a cell on another
terminal. The receiving cell retains both bold and italic.

```{doctest}
>>> from libvt import Terminal
>>> from libvt.style import Style, wire
>>> term = Terminal(rows=1, cols=2)
>>> term.feed_text(wire(Style(bold=True, italic=True)) + "A")
>>> term.frame[0, 0].style.bold, term.frame[0, 0].style.italic
(True, True)
```
