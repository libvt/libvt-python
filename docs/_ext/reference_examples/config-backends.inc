.. example-for:: config/colorscheme

Set a light theme and read the matching private device-status reply. The terminal reports the enum's numeric wire value.

.. doctest::

   >>> from libvt import Terminal, Theme
   >>> from libvt.config import ColorScheme
   >>> term = Terminal(rows=1, cols=4)
   >>> term.set_theme(Theme(scheme=ColorScheme.LIGHT))
   >>> term.feed(b"\x1b[?996n")
   >>> term.take_replies()
   b'\x1b[?997;2n'

.. example-for:: config/config

Set a one-row scrollback budget and process three lines. :attr:`~libvt.frame.Frame.history` keeps the most recent row that left the viewport.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> term = Terminal(rows=1, cols=5, config=Config(scrollback=1))
   >>> term.feed(b"one\r\ntwo\r\nthree")
   >>> [row.text for row in term.frame.history], term.frame.text
   (['two'], 'three')

.. example-for:: config/identity

Give a guest an explicit version reply and inspect its response to XTVERSION.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.config import Identity, Profile
   >>> profile = Profile(identity=Identity(name="lab", version_reply="Lab 2"))
   >>> term = Terminal(rows=1, cols=4, config=Config(profile=profile))
   >>> term.feed(b"\x1b[>q")
   >>> term.take_replies()
   b'\x1bP>|Lab 2\x1b\\'

.. example-for:: config/inputbehavior

Disable the Kitty keyboard extension for a guest personality. Its keyboard flag change leaves the effective flags at zero.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.config import InputBehavior, Profile
   >>> profile = Profile(input=InputBehavior(kitty_keyboard=False))
   >>> term = Terminal(rows=1, cols=4, config=Config(profile=profile))
   >>> term.feed(b"\x1b[>1u")
   >>> term.input_state.keyboard_flags
   0

.. example-for:: config/limits

Constrain the total number of display cells. A failed resize leaves the original dimensions available.

.. doctest::

   >>> from libvt import Config, Limits, Terminal
   >>> term = Terminal(rows=2, cols=3, config=Config(limits=Limits(max_cells=6)))
   >>> try:
   ...     term.resize(rows=2, cols=4)
   ... except ValueError as error:
   ...     print(str(error), tuple(term.frame.size))
   geometry exceeds max_cells (2, 3)

.. example-for:: config/limits/bound-parser-and-screen-storage

Cap an OSC title and inspect the following printable text. The parser discards the over-budget title through its terminator.

.. doctest::

   >>> from libvt import Config, Limits, Terminal
   >>> term = Terminal(rows=1, cols=4, config=Config(limits=Limits(max_osc_bytes=4)))
   >>> term.feed(b"\x1b]2;over-budget\x07OK")
   >>> term.frame.title, term.frame.text
   ('', 'OK')

.. example-for:: config/limits/bound-protocols-and-saved-state

A stricter recipient can refuse a valid checkpoint containing an active program status. The sender retains its publication.

.. doctest::

   >>> from libvt import Limits, Terminal
   >>> from libvt.errors import CheckpointError
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"\x1b]7501;state=working:id=ci\x07")
   >>> try:
   ...     Terminal.resume(term.checkpoint(), limits=Limits(max_status_records=0))
   ... except CheckpointError:
   ...     print(list(term.frame.statuses))
   ['ci']

.. example-for:: config/policy

Disable device replies while continuing to interpret the guest's output. The cursor query contributes no bytes to the reply queue.

.. doctest::

   >>> from libvt import Config, Policy, Terminal
   >>> term = Terminal(rows=1, cols=4, config=Config(policy=Policy(emit_replies=False)))
   >>> term.feed(b"OK\x1b[6n")
   >>> term.frame.text, term.take_replies()
   ('OK', b'')

.. example-for:: config/profile

Derive a guest profile by replacing only its Unicode width policy. Two terminals may interpret the same middle dot in different numbers of cells.

.. doctest::

   >>> from dataclasses import replace
   >>> from libvt import Config, Terminal
   >>> from libvt.profiles import DEFAULT
   >>> wide = replace(DEFAULT, unicode=replace(DEFAULT.unicode, ambiguous_width=2))
   >>> term = Terminal(rows=1, cols=4, config=Config(profile=wide))
   >>> term.feed_text("·")
   >>> term.frame[0, 0].width, DEFAULT.unicode.ambiguous_width
   (2, 1)

.. example-for:: config/querybehavior

Disable mode queries for one guest profile and keep the ordinary cursor report. Both requests can arrive in one read.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.config import Profile, QueryBehavior
   >>> term = Terminal(rows=1, cols=4, config=Config(profile=Profile(queries=QueryBehavior(mode_queries=False))))
   >>> term.feed(b"\x1b[?25$p\x1b[6n")
   >>> term.take_replies()
   b'\x1b[1;1R'

.. example-for:: config/rgb

Store a three-channel foreground in a theme. A frame resolves its otherwise unstyled cell to those exact channels.

.. doctest::

   >>> from libvt import Config, Terminal, Theme
   >>> from libvt.config import RGB
   >>> ink: RGB = (10, 20, 30)
   >>> frame = Terminal(rows=1, cols=2, config=Config(theme=Theme(foreground=ink))).frame
   >>> frame.appearance.colors(frame[0, 0])[0]
   (10, 20, 30)

.. example-for:: config/screenbehavior

Select automatic reflow on resize. Widening the viewport can join a previously wrapped line.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.config import Profile, ScreenBehavior
   >>> profile = Profile(screen=ScreenBehavior(reflow_on_resize=True))
   >>> term = Terminal(rows=2, cols=3, config=Config(profile=profile))
   >>> term.feed(b"abcd")
   >>> initial = term.frame
   >>> term.resize(rows=2, cols=6)
   >>> initial.lines, term.frame.lines
   (('abc', 'd'), ('abcd', ''))

.. example-for:: config/screenbehavior/cursor-modes-and-guest-negotiation

Choose how DEC column switching affects the host geometry. A profile that ignores the request keeps a six-column viewport.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.config import Profile, ScreenBehavior
   >>> profile = Profile(screen=ScreenBehavior(column_change="ignore"))
   >>> term = Terminal(rows=2, cols=6, config=Config(profile=profile))
   >>> term.feed(b"\x1b[?3h")
   >>> tuple(term.frame.size)
   (2, 6)

.. example-for:: config/screenbehavior/reflow-margins-and-erasure

Disable reflow for a physical-row producer. Widening the viewport keeps the previously separate rows.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.config import Profile, ScreenBehavior
   >>> options = ScreenBehavior(reflow_on_resize=False)
   >>> term = Terminal(rows=2, cols=3, config=Config(profile=Profile(screen=options)))
   >>> term.feed(b"abcd")
   >>> term.resize(rows=2, cols=6)
   >>> term.frame.lines
   ('abc', 'd')

.. example-for:: config/theme

Supply mutable host RGB data, then change it after construction. The published appearance retains the captured color.

.. doctest::

   >>> from libvt import Terminal, Theme
   >>> values = [9, 8, 7]
   >>> term = Terminal(rows=1, cols=4)
   >>> term.set_theme(Theme(foreground=values))
   >>> values[0] = 0
   >>> term.frame.appearance.colors(term.frame[0, 0])[0]
   (9, 8, 7)

.. example-for:: config/unicodebehavior

Treat East Asian ambiguous characters as two columns for a CJK guest. :func:`~libvt.unicode.width` accepts the same profile object as the terminal.

.. doctest::

   >>> from libvt.config import UnicodeBehavior
   >>> from libvt.unicode import width
   >>> options = UnicodeBehavior(ambiguous_width=2)
   >>> width("A", options), width("·", options), width("界", options)
   (1, 2, 2)

.. example-for:: profiles/default

Request the primary device attributes of the default guest personality.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.profiles import DEFAULT
   >>> term = Terminal(rows=2, cols=6, config=Config(profile=DEFAULT))
   >>> term.feed(b"\x1b[c")
   >>> term.take_replies()
   b'\x1b[?62;22c'

.. example-for:: profiles/ghostty

Ask the Ghostty personality to identify its version. This selection affects the detached emulator without launching the external program.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.profiles import GHOSTTY
   >>> term = Terminal(rows=2, cols=6, config=Config(profile=GHOSTTY))
   >>> term.feed(b"\x1b[>q")
   >>> term.take_replies()
   b'\x1bP>|ghostty 1.4.0\x1b\\'

.. example-for:: profiles/kitty

Send secondary device attributes to the Kitty personality. The DA2 reply identifies the chosen emulated guest.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.profiles import KITTY
   >>> term = Terminal(rows=2, cols=6, config=Config(profile=KITTY))
   >>> term.feed(b"\x1b[>c")
   >>> term.take_replies()
   b'\x1b[>1;4000;29c'

.. example-for:: profiles/xterm

Query the selected xterm personality's version before negotiating optional input modes.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.profiles import XTERM
   >>> term = Terminal(rows=2, cols=6, config=Config(profile=XTERM))
   >>> term.feed(b"\x1b[>q")
   >>> term.take_replies()
   b'\x1bP>|XTerm(388)\x1b\\'

.. example-for:: profiles/linux-console

The Linux console personality answers primary device attributes and omits a secondary response.

.. doctest::

   >>> from libvt import Config, Terminal
   >>> from libvt.profiles import LINUX_CONSOLE
   >>> term = Terminal(rows=2, cols=6, config=Config(profile=LINUX_CONSOLE))
   >>> term.feed(b"\x1b[c\x1b[>c")
   >>> term.take_replies()
   b'\x1b[?6c'

.. example-for:: accelerator/select

Select the built-in scanner for one terminal. The :doc:`native scanner guide </topics/companion-scanner>` builds a shared library for the same argument and compares measured redraws.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.contrib.accelerator import select
   >>> term = Terminal(rows=1, cols=8)
   >>> select(term, None)
   >>> term.feed(b"A\x1b[1mB")
   >>> term.frame.text, term.frame[0, 1].style.bold
   ('AB', True)

.. example-for:: accelerator/status

Ask which implementation new terminals use and why. The :doc:`packed-cells guide </topics/packed-cells>` covers ``LIBVT_IMPLEMENTATION`` and the ``native`` extra.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.contrib.accelerator import status
   >>> term = Terminal(rows=1, cols=8)
   >>> report = status()
   >>> report.requested in ("auto", "python", "native"), isinstance(report.reason, str)
   (True, True)

.. example-for:: accelerator/counters

Read the default engine's work counters; the result is empty while the engine is not in use.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.contrib.accelerator import counters
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"hello")
   >>> report = counters()
   >>> report == {} or report["native_calls"] > 0
   True

.. example-for:: accelerator/implementationstatus

Read the request, the outcome and the reason from one immutable value.

.. doctest::

   >>> from libvt import Terminal
   >>> from libvt.contrib.accelerator import ImplementationStatus, status
   >>> term = Terminal(rows=1, cols=8)
   >>> isinstance(status(), ImplementationStatus)
   True

.. example-for:: backends/backend

Choose an explicit request for the current host and inspect its name with :func:`probe`.

.. doctest::

   >>> import os
   >>> from libvt.backends import Backend, ConPty, PosixPty, probe
   >>> selected: Backend = ConPty(eof="close_on_exit") if os.name == "nt" else PosixPty(mode="cooked")
   >>> probe(selected).name == ("conpty" if os.name == "nt" else "posix-pty")
   True

.. example-for:: backends/backendinfo

Probe an invalid terminal discipline before launching anything. The result carries both an availability flag and an explanatory reason.

.. doctest::

   >>> from libvt.backends import PosixPty, probe
   >>> result = probe(PosixPty(mode="unknown"))
   >>> result.available, bool(result.reason), bool(result.features)
   (False, True, False)

.. example-for:: backends/conpty

Inspect whether this host can provide Windows close-on-exit ownership. A failed probe has a reason that the UI can show.

.. doctest::

   >>> from libvt.backends import ConPty, Feature, probe
   >>> result = probe(ConPty(eof="close_on_exit"))
   >>> result.name
   'conpty'
   >>> result.available == (Feature.RESIZE in result.features)
   True
   >>> result.available or bool(result.reason)
   True

.. example-for:: backends/feature

Query the host's resize capability. A client can use the advertised feature to enable its window-size control.

.. doctest::

   >>> from libvt.backends import Feature, probe
   >>> host = probe()
   >>> Feature.RESIZE in host.features if host.available else bool(host.reason)
   True

.. example-for:: backends/posixpty

Request a raw, echo-disabled controlling terminal. The capability probe identifies the explicitly requested backend on every host.

.. doctest::

   >>> from libvt.backends import Feature, PosixPty, probe
   >>> request = PosixPty(mode="raw", echo=False)
   >>> result = probe(request)
   >>> request.mode, request.echo, result.name
   ('raw', False, 'posix-pty')
   >>> result.available == (Feature.TERMIOS in result.features)
   True

.. example-for:: backends/probe

Probe both supported transports by name before choosing defaults for a launcher.

.. doctest::

   >>> from libvt.backends import ConPty, PosixPty, probe
   >>> [probe(request).name for request in (PosixPty(), ConPty(eof="close_on_exit"))]
   ['posix-pty', 'conpty']

.. example-for:: backends/clean-environment

Copy only the environment you intend to supply to
:func:`~libvt.session.spawn`. Terminal dimensions and outer pane IDs are
removed. Locale, executable search paths and application preferences remain.

.. doctest::

   >>> from libvt.backends import clean_environment
   >>> from libvt.profiles import GHOSTTY
   >>> outer = {"TMUX_PANE": "%3", "LINES": "40", "NO_COLOR": "1"}
   >>> child = clean_environment(outer, term=GHOSTTY.identity.term)
   >>> sorted(child.items())
   [('NO_COLOR', '1'), ('TERM', 'xterm-ghostty'), ('TERM_PROGRAM', 'libvt')]
   >>> outer["TMUX_PANE"]
   '%3'

.. example-for:: backends/canonical-line

Set the byte budget for the guest's cooked line, including Enter. Supply the
result to :meth:`~libvt.session.Process.send` when the application reads a line.

.. doctest::

   >>> from libvt.backends import canonical_line
   >>> canonical_line("界", max_bytes=4).hex()
   'e7958c0d'
