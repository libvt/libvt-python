# Decode an ordered byte stream

{py:class}`~libvt.parser.Parser` keeps the grammar and text decoder between
calls. The
{doc}`chunked parser recipe </examples/parsing-styling/parser-chunking>` shows
the actions emitted as each fragment arrives.

## Inspect a split control

```{doctest}
>>> from libvt.parser import Parser
>>> parser = Parser()
>>> parser.feed(b"\x1b[2;")
[]
>>> parser.phase.name, parser.at_ground_state
('CSI_PARAM', False)
>>> action, = parser.feed(b"3H")
>>> action.final, parser.at_ground_state
('H', True)
```

Read {py:attr}`~libvt.parser.Parser.phase` for the detailed grammar stage.
{py:attr}`~libvt.parser.Parser.state` gives its coarse control state.
{py:attr}`~libvt.parser.Parser.at_ground_state` also checks the text decoder.
When feeding an emulator, read
{py:attr}`~libvt.terminal.Terminal.at_ground_state`. A permitted
{py:class}`~libvt.events.Passthrough` completes the outer envelope. If you feed
its bytes to another terminal, that terminal tracks its own prefix.

## Choose a receiver

| Interface | Use it for |
| --- | --- |
| {py:meth}`~libvt.parser.Parser.feed` | Retain typed actions and read grouped CSI parameters. |
| {py:meth}`~libvt.parser.Parser.feed_to` | Dispatch the typed fields to an {py:class}`~libvt.parser.ActionSink`. |
| {py:meth}`~libvt.parser.Parser.feed_wire_to` | Receive numeric selectors, primitive byte fields and bounded {py:class}`~libvt.parser.WireParams`. |
| {py:func}`~libvt.codec.explain` | Read control mnemonics and wire byte offsets from a complete trace. |

{py:attr}`~libvt.parser.Parser.utf8_pending` reports a partial UTF-8 scalar.
{py:meth}`~libvt.parser.Parser.set_encoding` keeps that prefix when the encoding
is unchanged. To track a guest's switches between Latin-1 (`ESC % @`)
and UTF-8 (`ESC % G`), use `Parser(allow_encoding_switch=True)`. In an
emulator, {py:class}`~libvt.config.ScreenBehavior` controls this option.
The Linux console preset enables it.

## Recover after an interrupted control

A malformed CSI header consumes input through its final byte. A malformed
DCS header skips the body until a new control interrupts it. CAN and SUB
cancel an open sequence. At ground the parser delivers them as
{py:class}`~libvt.parser.Execute` actions. SOS and PM discard their payloads.

By default an ESC that starts a new command cancels a pending OSC.
Set `abort_dispatch_osc=True` on the parser or {py:class}`~libvt.config.Policy`
to deliver the OSC first. CAN and SUB still cancel it. An OSC selector
outside the unsigned 16-bit range has code `-1`.

For tmux passthrough, the parser treats doubled ESC bytes as data. A typed
sink recognizes the `mux;` marker even with a zero-byte payload budget.
A wire sink needs at least four bytes of DCS budget to recognize it.
Use `tmux_passthrough=False` to parse ordinary DCS escapes instead.
With `tmux_window_rename=True`, a sink can receive an `ESC k` window title
through `on_window_rename(data)`.
