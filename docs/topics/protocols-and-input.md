(topics-protocols-and-input)=

# Protocols & Input Encoding

## Program status (`OSC 7501`)

To inspect a status update before processing the rest of a read, request
{attr}`~libvt.terminal.StopOn.PROGRAM_STATUS`. The offset points just past
the control's terminator. A hard reset also stops when it clears an active
status record. An empty reset continues to the next requested boundary.

```python
>>> from libvt import Terminal
>>> from libvt.terminal import StopOn
>>> term = Terminal()
>>> data = b"\x1b]7501;state=working:id=build\x07next"
>>> step = term.feed_until(data, stop=StopOn.PROGRAM_STATUS)
>>> term.program_status.id, data[step.offset:]
('build', b'next')
```

Applications use `OSC 7501` to report task status and progress. Read the
selected task through
{attr}`term.program_status <libvt.terminal.Terminal.program_status>`:

```python
>>> import libvt
>>> term = libvt.Terminal(rows=4, cols=20)
>>> term.feed(b"\x1b]7501;state=working:id=build:progress=60\x1b\\")
>>> term.program_status.value, term.program_status.progress
('working', 60)
```

Payloads carry `:`-joined `key=value` fields, with `title` and `msg` encoded as
UTF-8 base64. Nested tasks use `/`-delimited `id` paths (such as `ci/approve`)
and inherit `app` from the nearest ancestor on
{attr}`~libvt.status.ProgramStatus.effective_app`. When multiple tasks are
active, `term.program_status` selects the highest-urgency record (`blocked` >
`error` > `working` > `done` > `idle`), and ConEmu `OSC 9;4` progress updates
populate the root task until a native `OSC 7501` payload arrives:

```python
>>> import base64, libvt
>>> term = libvt.Terminal(rows=4, cols=30, record_events=True)
>>> title_b64 = base64.b64encode(b"Running pytest").decode("ascii")
>>> term.feed(
...     f"\x1b]7501;state=working:id=ci:app=pytest:progress=75:title={title_b64}\x1b\\".encode()
... )
>>> term.feed(b"\x1b]7501;state=blocked:id=ci/approve:kind=permission\x1b\\")
>>> term.program_status.id, term.program_status.effective_app
('ci/approve', 'pytest')
```

`OSC 7501 ; ?` capability queries answer whenever
{attr}`~libvt.config.Policy.allow_program_status_query` is `True` (the default)
and {attr}`~libvt.config.Identity.osc_7501_capabilities` is non-empty,
independent of whether `on_event` or `record_events=True` is attached.

## Semantic prompts (`OSC 133` and `OSC 633`)

`OSC 133` and VS Code `OSC 633` (`A`–`D`) prompt markers record monotonic
{attr}`~libvt.events.PromptZone.abs_row` indices across scrollback eviction so
stored {attr}`~libvt.terminal.Terminal.prompt_zones` remain valid as output
scrolls, deduplicating paired `133` and `633` markers emitted at the same cell.
`OSC 633 ; E` emits {class}`~libvt.events.ShellCommandReported` (unescaping
`\xAB` and `\\` after splitting the optional nonce), and `OSC 633 ; P` routes
`Cwd=` to {class}`~libvt.events.WorkingDirectoryChanged` while emitting
{class}`~libvt.events.ShellPropertyChanged` for other properties:

```python
>>> term = libvt.Terminal(rows=2, cols=20, scrollback=10, record_events=True)
>>> term.feed(b"\x1b]133;A\x07\x1b]633;A\x07$ \x1b]633;B\x07ls\r\nfile.py\r\n\x1b]633;D;0\x07")
>>> [(z.kind.value, z.exit_code) for z in term.prompt_zones]
[('A', None), ('B', None), ('D', 0)]
>>> _ = term.drain_events()  # doctest: +HIDE
>>> term.feed(b"\x1b]633;E;echo\\x3bhi;n1\x07")
>>> term.drain_events()
(ShellCommandReported(command='echo;hi', nonce='n1'),)
```

## Terminal queries and events

Queries (`DA1`/`DA2`, `DSR` `CSI 6 n`, `DECRQM`, `DECRQSS`, `XTVERSION`,
`XTGETTCAP`, `XTSMGRAPHICS` `CSI ? Pi ; Pa ; Pv S`, `OSC 4` / `10`–`12` color
queries, and `?2031` / `CSI ? 996 n` color-scheme queries) write response bytes
to {meth}`~libvt.terminal.Terminal.drain_replies` according to active
{class}`~libvt.config.Profile` and {class}`~libvt.config.Policy` settings (or
stay silent when {attr}`~libvt.config.Policy.emit_replies` is `False` on passive
observer streams). Notifications (`OSC 0`/`1`/`2` and `ESC k` title,
`OSC 7` / `9;9` / `633;P` working directory, `OSC 9` / Kitty `OSC 99` /
`OSC 777;notify` desktop {class}`~libvt.events.Notification` events, `OSC 52`
{class}`~libvt.events.ClipboardWrite` events and
{class}`~libvt.events.ClipboardReadRequested` queries under
{attr}`~libvt.config.ClipboardReadPolicy.EMIT_EVENT` answered via
{meth}`~libvt.terminal.Terminal.enqueue_reply`, `OSC 133` / `633`, `OSC 7501`,
`?2026`, and `DCS tmux;` passthrough) emit typed
{class}`~libvt.events.Event` records to `on_event` or
{meth}`~libvt.terminal.Terminal.drain_events`, while `OSC 8` hyperlinks attach
to {attr}`Cell.hyperlink <libvt.views.Cell.hyperlink>`:

```python
>>> term = libvt.Terminal(rows=4, cols=20, record_events=True)
>>> term.feed(b"\x1b[?1;1;0S\x1b]99;i=build:u=2:p=title;CI\x1b\\")
>>> term.drain_replies(), term.drain_events()[0].title
(b'\x1b[?1;0;256S', 'CI')
```

## Keyboard, mouse, and focus encoding

{func}`~libvt.input.encode_input` and {meth}`~libvt.terminal.Terminal.encode`
consult `DECCKM`, mouse modes (`?9`, `?1000`, `?1002`, `?1003`, `?1006`,
`?1007` {attr}`~libvt.modes.Mode.ALTERNATE_SCROLL`, and `?1016` pixel SGR),
focus reporting (`?1004`), bracketed paste (`?2004`), `XTMODKEYS`
(`CSI > 4 ; pv m` via {attr}`~libvt.terminal.Terminal.modify_other_keys`), and
the active screen's {class}`~libvt.input.KittyKeyboardStack` (including
{attr}`~libvt.input.KittyKeyboardFlags.REPORT_ALTERNATE_KEYS` shifted/base-layout
subparameters and
{attr}`~libvt.input.KittyKeyboardFlags.REPORT_ASSOCIATED_TEXT` UTF-32 text
codepoints):

```python
>>> from libvt.input import KeyEvent
>>> term = libvt.Terminal(rows=4, cols=20)
>>> term.feed(b"\x1b[?1h")
>>> term.encode(KeyEvent.parse("up"))
b'\x1bOA'
>>> term.feed(b"\x1b[>4;2m")
>>> term.encode(KeyEvent.parse("ctrl+;"))
b'\x1b[27;5;59~'
>>> term.feed(b"\x1b[>5u")
>>> term.encode(KeyEvent.parse("ctrl+shift+1"))
b'\x1b[49:33;6u'
>>> term.encode(KeyEvent.parse("ctrl++"))
b'\x1b[43;5u'
```

Combine `REPORT_ALL_KEYS` with `REPORT_ASSOCIATED_TEXT` to receive an encoded
key press and its generated text together. Add `REPORT_EVENT_TYPES` to
receive releases. Release packets carry the key and action.
[Kitty keyboard flags](https://sw.kovidgoyal.net/kitty/keyboard-protocol/#progressive-enhancement)

```python
>>> from libvt import Terminal
>>> from libvt.input import KeyAction, KeyEvent, KittyKeyboardFlags
>>> term = Terminal()
>>> flags = (
...     KittyKeyboardFlags.REPORT_ALL_KEYS
...     | KittyKeyboardFlags.REPORT_ASSOCIATED_TEXT
... )
>>> term.feed(f"\x1b[>{int(flags)}u".encode("ascii"))
>>> term.encode(KeyEvent("a", text="a"))
b'\x1b[97;;97u'
>>> flags |= KittyKeyboardFlags.REPORT_EVENT_TYPES
>>> term.feed(f"\x1b[>{int(flags)}u".encode("ascii"))
>>> term.encode(KeyEvent("a", action=KeyAction.RELEASE, text="a"))
b'\x1b[97;1:3u'
```

Extended function keys (`f13`–`f35`) emit xterm tilde sequences (`CSI 25 ~`,
`26 ~`, `28 ~`, `29 ~`, `31 ~`–`34 ~` — skipping `27` and `30` — for
`f13`–`f20`, and `CSI 42 ~`–`56 ~` for `f21`–`f35`) in legacy mode, and Kitty
functional `CSI u` codepoints (`57376`–`57398`) when
{attr}`~libvt.input.KittyKeyboardFlags.DISAMBIGUATE`, `REPORT_EVENT_TYPES`, or
`REPORT_ALL_KEYS` is active. Left and right modifier-only keys (`shift_left`,
`ctrl_left`, `alt_left`, `super_left`, `hyper_left`, `meta_left`, and their
`*_right` counterparts) return `b""` unless `REPORT_ALL_KEYS` is active, in
which case they emit Kitty functional `CSI u` codepoints (`57441`–`57452`):

```python
>>> from libvt import Terminal
>>> from libvt.input import KeyAction, KeyEvent
>>> term = Terminal()
>>> term.encode(KeyEvent("f13")), term.encode(KeyEvent("shift_left"))
(b'\x1b[25~', b'')
>>> term.feed(b"\x1b[>10u")
>>> (
...     term.encode(KeyEvent("f13")),
...     term.encode(KeyEvent("shift_left", action=KeyAction.RELEASE)),
... )
(b'\x1b[57376u', b'\x1b[57441;1:3u')
```

### Mouse coordinates and wheel input

`MouseEvent.row` and `MouseEvent.col` start at zero. Libvt clamps each
one-based coordinate in classic reports at 223. XTerm 390 encodes overflow
as a zero byte. Ghostty 1.0.2 suppresses the report. Request SGR coordinates
with `?1006h` to represent larger positions.

```python
>>> from libvt import Terminal
>>> from libvt.input import MouseAction, MouseButton, MouseEvent
>>> wide = Terminal(rows=2, cols=240)
>>> wide.feed(b"\x1b[?1000h")
>>> left = MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 0, 222)
>>> right = MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 0, 223)
>>> wide.encode(left), wide.encode(right)
(b'\x1b[M \xff!', b'\x1b[M \xff!')
>>> wide.feed(b"\x1b[?1006h")
>>> wide.encode(left), wide.encode(right)
(b'\x1b[<0;223;1M', b'\x1b[<0;224;1M')
```

Report a wheel detent as one press with `?1000h`, `?1002h` or `?1003h`
tracking. X10 tracking (`?9h`) reports left, middle and right button
presses without modifiers, regardless of the coordinate format.

In pixel mode (`?1016h`), libvt sends explicit pixel values as supplied.
Ghostty counts the top-left pixel from zero and XTerm counts it from one.
Omit the values to use the zero-based center of the cell in the configured
geometry.

```python
>>> from libvt import Terminal
>>> from libvt.input import MouseAction, MouseButton, MouseEvent
>>> term = Terminal()
>>> wheel = MouseEvent(MouseButton.WHEEL_UP, MouseAction.PRESS, 1, 2)
>>> term.feed(b"\x1b[?9;1006h")
>>> term.encode(wheel)
b''
>>> term.feed(b"\x1b[?1000h")
>>> term.encode(wheel)
b'\x1b[<64;3;2M'
>>> term.feed(b"\x1b[?1016h")
>>> term.encode(MouseEvent(
...     MouseButton.LEFT, MouseAction.PRESS, 1, 7, pixel_x=60, pixel_y=24
... ))
b'\x1b[<0;60;24M'
```

Tracking and coordinates are selected independently. A new request
replaces the previous selection in its group. A reset of the selected SGR
encoding restores classic coordinates. `GHOSTTY_PROFILE` also restores
classic coordinates when an inactive SGR encoding is reset.

## Paste encoding

By default, {func}`~libvt.input.encode_paste` (and
{class}`~libvt.input.PasteEvent`) rejects disallowed control characters —
`ESC`, `NUL`, `DEL`, 8-bit `C1` controls (`U+0080`–`U+009F`), and other `C0`
controls — with {exc}`~libvt.exc.UnsafePasteError`. Tabs are permitted.
Newlines and carriage returns are permitted when bracketed paste (`?2004`) is
enabled.

`sanitize=True` removes disallowed characters.
`allow_unbracketed_newlines=True` permits newlines without bracketed paste:

```python
>>> from libvt.input import encode_paste
>>> encode_paste("a\x1b[2Jb", bracketed=True, sanitize=True)
b'\x1b[200~a[2Jb\x1b[201~'
>>> encode_paste("line 1\nline 2", bracketed=False, allow_unbracketed_newlines=True)
b'line 1\nline 2'
```
