Encode keyboard, paste and mouse input
======================================

:meth:`~libvt.terminal.Terminal.encode` translates an event using the live
negotiated modes. The :doc:`input protocol recipe </examples/protocols-events/input-protocols>`
compares retained input state with actual wire bytes.

Send text or a key
------------------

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

A :class:`~libvt.input.Key` names a physical or logical key. A
:class:`~libvt.input.Text` carries committed text. During a synchronized
hold :attr:`~libvt.terminal.Terminal.input_state` can be newer than the
last frame's input modes.

Choose a submission
-------------------

* :meth:`~libvt.session.Process.send_line` submits a single line and Enter together.
* :func:`~libvt.input.is_safe_paste` checks text before submitting :class:`~libvt.input.Paste`.
* :class:`~libvt.input.Mouse` uses zero-based cells. Supply device coordinates when negotiated pixel reporting needs them. A writable session tracks the pointer for its own transport.

Paste more than one line
------------------------

Without bracketed paste, a line break can submit a command. The encoder
rejects it by default. Pass ``allow_unbracketed_newlines=True`` only for
a peer that should receive those line breaks. With ``sanitize=True`` the
encoder removes disallowed controls and keeps the printable characters.

The stand-alone :func:`~libvt.input.is_safe_paste` check assumes bracketed
paste by default. For a live terminal, pass the negotiated setting. The
encoder checks that setting again when it prepares the input.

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

Send one input line
-------------------

:meth:`~libvt.session.Process.send_line` rejects embedded carriage returns
and line feeds, including with ``sanitize=True``. To submit a multiline
paste to a program you trust, pass :class:`~libvt.input.Paste` to
:meth:`~libvt.session.Process.send_event`. The asynchronous methods use
the same checks.
