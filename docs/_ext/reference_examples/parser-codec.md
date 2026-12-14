% example-for: parser/action

Dispatch on the action classes returned by {py:meth}`Parser.feed`. The carriage
return remains distinct from the two printable runs.

```{doctest}
>>> from libvt.parser import Parser
>>> actions = Parser().feed(b"old\rnew")
>>> [(type(a).__name__, getattr(a, "text", None)) for a in actions]
[('Print', 'old'), ('Execute', None), ('Print', 'new')]
```

% example-for: parser/actionsink

Inspect colon-separated SGR parameters without building an action list. Override
the {py:meth}`ActionSink.on_csi` callback for this input.

```{doctest}
>>> from libvt.parser import ActionSink, Parser
>>> class Colors(ActionSink):
...     def on_csi(self, prefix, params, intermediates, final):
...         print(final, params.groups)
>>> Parser().feed_to(b"\x1b[38:2::1:2:3m", Colors())
m ((38, 2, None, 1, 2, 3),)
```

% example-for: parser/apc

Read a complete application-program payload. {py:meth}`Parser.feed` strips the
APC introducer and string terminator.

```{doctest}
>>> from libvt.parser import Parser
>>> action, = Parser().feed(b"\x1b_Ga=q,i=7\x1b\\")
>>> action.data
b'Ga=q,i=7'
```

% example-for: parser/csi

Inspect a private mode request before deciding how to apply it. The
question-mark prefix, numeric parameters and final have separate fields.

```{doctest}
>>> from libvt.parser import Parser
>>> action, = Parser().feed(b"\x1b[?2004h")
>>> action.prefix, action.params.get(), action.final
('?', 2004, 'h')
```

% example-for: parser/dcs

The DCS header and payload stay separate. This guest requests the current SGR
setting using DECRQSS.

```{doctest}
>>> from libvt.parser import Parser
>>> action, = Parser().feed(b"\x1bP$qm\x1b\\")
>>> action.intermediates, action.final, action.data
('$', 'q', b'm')
```

% example-for: parser/esc

Read the intermediate byte in a character-set designation. The final selects the
DEC special graphics set.

```{doctest}
>>> from libvt.parser import Parser
>>> action, = Parser().feed(b"\x1b(0")
>>> action.intermediates, action.final
('(', '0')
```

% example-for: parser/execute

Identify control bytes even between printable runs. A horizontal tab arrives as
an executable action.

```{doctest}
>>> from libvt.parser import Parser
>>> first, control, last = Parser().feed(b"A\tB")
>>> first.text, control.byte, last.text
('A', 9, 'B')
```

% example-for: parser/osc

A parser receiving a title can distinguish BEL termination from ST termination
through {py:attr}`Osc.terminator`.

```{doctest}
>>> from libvt.parser import Parser
>>> a, b = Parser().feed(b"\x1b]2;first\x07\x1b]2;last\x1b\\")
>>> [(v.code, v.data, v.terminator) for v in (a, b)]
[(2, b'first', b'\x07'), (2, b'last', b'\x1b\\')]
```

% example-for: parser/params

An omitted first cursor coordinate takes the command's default.
{py:attr}`Params.groups` still distinguishes the missing coordinate from an
explicit value.

```{doctest}
>>> from libvt.parser import Parser
>>> cup, = Parser().feed(b"\x1b[;5H")
>>> cup.params.groups, cup.params.get(0), cup.params.get(1)
(((None,), (5,)), 1, 5)
```

% example-for: parser/parsediagnostic

Bound the OSC payload with {py:class}`~libvt.config.Limits`. When a long title
is discarded, the next printable byte still arrives.

```{doctest}
>>> from libvt.config import Limits
>>> from libvt.parser import Parser
>>> parser = Parser(limits=Limits(max_osc_bytes=3))
>>> issue, text = parser.feed(b"\x1b]2;oversize\x07X")
>>> issue.kind, text.text
('limit', 'X')
```

% example-for: parser/parser

Feed a multibyte character in separate reads. {py:attr}`Parser.utf8_pending`
shows the first read is waiting for more bytes.

```{doctest}
>>> from libvt.parser import Parser
>>> parser = Parser()
>>> parser.feed(b"\xe7"), bool(parser.utf8_pending)
([], True)
>>> completed, = parser.feed(b"\x95\x8c")
>>> completed.text, parser.at_ground_state
('界', True)
```

% example-for: parser/parserencoding

Select Latin-1 explicitly when importing a recording in that encoding. A lone E9
byte then yields its printable character immediately.

```{doctest}
>>> from libvt.parser import Parser
>>> parser = Parser()
>>> parser.set_encoding("latin-1")
>>> [run.text for run in parser.feed(b"caf\xe9")]
['café']
```

% example-for: parser/parserstate

Inspect the detailed grammar phase while a CSI has parameters but no final byte.
Finishing the query returns the parser to ground.

```{doctest}
>>> from libvt.parser import Parser
>>> parser = Parser()
>>> parser.feed(b"\x1b[6")
[]
>>> parser.phase.name
'CSI_PARAM'
>>> query, = parser.feed(b"n")
>>> query.final, parser.phase.name
('n', 'GROUND')
```

% example-for: parser/print

One printable run may contain multiple graphemes. Read the decoded text on the
{py:class}`Print` returned from a UTF-8 feed.

```{doctest}
>>> from libvt.parser import Parser
>>> run, = Parser().feed("A界".encode())
>>> run.text
'A界'
```

% example-for: parser/wireactionsink

Read numeric wire selectors with {py:meth}`Parser.feed_wire_to`. The callback
receives 63 for a question-mark prefix and 104 for a final h.

```{doctest}
>>> from libvt.parser import Parser, WireActionSink
>>> class Modes(WireActionSink):
...     def on_csi(self, prefix, params, intermediates, final):
...         print(prefix, params.values, final)
>>> Parser().feed_wire_to(b"\x1b[?7h", Modes())
63 (7,) 104
```

% example-for: parser/wireparams

A wire sink can distinguish an omitted first parameter from an explicit zero,
and find a colon introducing the last subparameter. With a limit of two
values, {py:meth}`WireParams.is_subparam` still reports the colon before
the first discarded value (`2`) and the later colon before `4`.

```{doctest}
>>> from libvt import Limits
>>> from libvt.parser import Parser, WireActionSink
>>> class Inspect(WireActionSink):
...     def on_csi(self, prefix, params, mids, final):
...         self.params = params
>>> sink = Inspect()
>>> Parser().feed_wire_to(b"\x1b[;0:2m", sink)
>>> p = sink.params
>>> p.values, p.raw_or_default(0, 9), p.raw_or_default(1, 9), p.is_subparam(2)
((0, 0, 2), 9, 0, True)
>>> Parser(limits=Limits(max_params=2)).feed_wire_to(b"\x1b[;0:2;3:4m", sink)
>>> p = sink.params
>>> p.values, p.is_subparam(2), p.is_subparam(3)
((0, 0), True, True)
```

% example-for: codec/explain

Identify a cursor query and its wire offset before sending the bytes to a
terminal.

```{doctest}
>>> from libvt.codec import explain
>>> [(item.start, item.stop, item.mnemonic) for item in explain(b"A\x1b[6n")]
[(0, 1, 'PRINT'), (1, 5, 'DSR')]
```

% example-for: codec/explainedspan

Slice the original recording at the {py:attr}`ExplainedSpan.start` and
{py:attr}`ExplainedSpan.stop` byte offsets. A UTF-8 glyph occupies three wire
bytes.

```{doctest}
>>> from libvt.codec import explain
>>> wire = "界".encode() + b"\x07"
>>> glyph, bell = explain(wire)
>>> wire[glyph.start:glyph.stop].decode(), wire[bell.start:bell.stop]
('界', b'\x07')
```

% example-for: codec/format-explain

Print a readable control description. Its byte range lets you locate the erase
in the original recording.

```{doctest}
>>> from libvt.codec import format_explain
>>> print(format_explain(b"\x1b[2J"))
0:4 CSI ED 2J
```

% example-for: unicode/graphemes

Split a decomposed accented letter and a wide ideograph into the graphemes a
cell renderer will visit.

```{doctest}
>>> from libvt.unicode import graphemes
>>> graphemes("e\u0301界") == ["e\u0301", "界"]
True
```

% example-for: unicode/joins

Decide whether the next scalar belongs to the current grapheme before allocating
another cell.

```{doctest}
>>> from libvt.unicode import joins
>>> joins("e", "\u0301"), joins("e", "x")
(True, False)
```

% example-for: unicode/prop

Two distinct printable ASCII letters share a Unicode table entry. A wide
ideograph has different display properties; use {py:func}`width` for the public
column count.

```{doctest}
>>> from libvt.unicode import prop, width
>>> prop("A") == prop("B"), prop("A") == prop("界"), width("界")
(True, False, 2)
```

% example-for: unicode/width

Measure an ambiguous character under two explicit width profiles.

```{doctest}
>>> from libvt.config import UnicodeBehavior
>>> from libvt.unicode import width
>>> width("·"), width("·", UnicodeBehavior(ambiguous_width=2))
(1, 2)
```
