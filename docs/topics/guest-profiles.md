# Choose a guest profile

Profiles describe what the emulated terminal advertises. The
{doc}`comparison recipe </examples/configuration/profiles-comparison>`
sends the same query to different personalities.

## Configure the guest

```{doctest}
>>> from libvt import Config, Terminal, profiles
>>> term = Terminal(rows=1, cols=8, config=Config(profile=profiles.XTERM))
>>> term.feed(b"\x1b[c")
>>> term.take_replies() == profiles.XTERM.identity.da1
True
```

{py:mod}`libvt.profiles` includes the default, Ghostty, Kitty, xterm and
Linux-console presets. {py:func}`~libvt.contrib.tmux.profile` describes a
versioned inner tmux pane. Selecting that profile for emulation leaves the
outer native transport under the session's control.

The xterm preset omits rectangular editing (parameter 28) from its primary
device attributes. libvt ignores `CSI … $ t` (reverse attributes in a
rectangle) by default. Only plain `CSI … t` can request a window operation.

## Choose a specific behavior

{py:class}`~libvt.config.ScreenBehavior` controls reflow, clearing and wide-cell
overwrites. {py:class}`~libvt.config.UnicodeBehavior` controls width and
clustering. {py:class}`~libvt.config.Policy` governs host effects and
{py:class}`~libvt.config.Limits` bounds retained state and wire payloads.

The default profile requires `?40h` before `?3` can switch between 80
and 132 columns. The tmux pane profile clears the screen at its current
size. The Linux console profile ignores the switch. Set `column_change`
to `"always"` to allow the switch without `?40h`.

The Ghostty preset lets REP repeat the last spacing character after a
cursor move or style change. It preserves the wrap from history across
an erase. To keep the previous wide glyph's style on overwrite as well,
derive a profile with that single change.

```{doctest}
>>> from dataclasses import replace
>>> from libvt.profiles import GHOSTTY
>>> screen = replace(GHOSTTY.screen, wide_overwrite="preserve")
>>> custom = replace(GHOSTTY, screen=screen)
>>> custom.screen.wide_overwrite, GHOSTTY.screen.wide_overwrite
('preserve', 'background')
```

## Capture host colors

{py:class}`~libvt.config.Theme` copies its RGB sequences and all 256 palette
entries. {py:meth}`~libvt.terminal.Terminal.set_theme` applies them to future
publications. A saved frame resolves colors through its own
{py:meth}`~libvt.style.Appearance.colors`.

```{doctest}
>>> from libvt import Config, Terminal, Theme
>>> ink = [12, 34, 56]
>>> term = Terminal(rows=1, cols=4, config=Config(theme=Theme(foreground=ink)))
>>> term.feed(b"A")
>>> saved = term.frame
>>> ink[0] = 200
>>> saved.appearance.colors(saved[0, 0])[0]
(12, 34, 56)
```

Set `scheme="dark"` or `scheme="light"` to supply the host preference.
The corresponding {py:class}`~libvt.config.ColorScheme` member also works.
Each color component must be an integer between 0 and 255.

Guest palette entries (OSC 4) and dynamic colors (OSC 10–12) survive
host theme changes. OSC 104 restores selected palette entries, or the
whole palette with no selection. A soft reset restores the indexed
palette too. OSC 110–112 restore the corresponding dynamic colors.
A guest that enables mode 2031 receives a scheme report when the host
changes the theme.
