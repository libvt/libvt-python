Choose a guest profile
======================

Profiles describe what the emulated terminal advertises. The
:doc:`comparison recipe </examples/configuration/profiles-comparison>`
sends the same query to different personalities.

Configure the guest
-------------------

>>> from libvt import Config, Terminal, profiles
>>> term = Terminal(rows=1, cols=8, config=Config(profile=profiles.XTERM))
>>> term.feed(b"\x1b[c")
>>> term.take_replies() == profiles.XTERM.identity.da1
True

:mod:`libvt.profiles` includes the default, Ghostty, Kitty, xterm and
Linux-console presets. :func:`~libvt.contrib.tmux.profile` describes a
versioned inner tmux pane. Selecting that profile for emulation leaves the
outer native transport under the session's control.

Choose a specific behavior
--------------------------

:class:`~libvt.config.ScreenBehavior` controls reflow, clearing and wide-cell
overwrites. :class:`~libvt.config.UnicodeBehavior` controls width and
clustering. :class:`~libvt.config.Policy` governs host effects and
:class:`~libvt.config.Limits` bounds retained state and wire payloads.

Capture host colors
-------------------

:class:`~libvt.config.Theme` copies its RGB sequences and all 256 palette
entries. :meth:`~libvt.terminal.Terminal.set_theme` applies them to future
publications. A saved frame resolves colors through its own
:meth:`~libvt.style.Appearance.colors`.

>>> from libvt import Config, Terminal, Theme
>>> ink = [12, 34, 56]
>>> term = Terminal(rows=1, cols=4, config=Config(theme=Theme(foreground=ink)))
>>> term.feed(b"A")
>>> saved = term.frame
>>> ink[0] = 200
>>> saved.appearance.colors(saved[0, 0])[0]
(12, 34, 56)

Set ``scheme="dark"`` or ``scheme="light"`` to supply the host preference.
The corresponding :class:`~libvt.config.ColorScheme` member also works.
Each color component must be an integer between 0 and 255.
