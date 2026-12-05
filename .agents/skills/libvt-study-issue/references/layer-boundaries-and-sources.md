# Terminal authorities and reference lineages

Start at the [layer ownership table](../../../../REVIEW.md#layer-ownership).
The [clean-room gate](../../../../REVIEW.md#clean-room-provenance) applies
before opening a reference's source or fixtures.

## Specifications

| Reference | Start here |
| --- | --- |
| [ECMA-48, fifth edition](https://ecma-international.org/wp-content/uploads/ECMA-48_5th_edition_june_1991.pdf) | Control function syntax and effect |
| [DEC STD 070, Video Systems Reference Manual](https://manx-docs.org/details.php/1,10036) | DEC controls, private modes and terminal protocol |
| [DEC VT500 parser state diagram](https://vt100.net/emu/dec_ansi_parser) | State transitions, actions and string boundaries |
| [ITU-T T.416 (1993)](https://www.itu.int/rec/T-REC-T.416-199303-I/en) | Character presentation and color subparameters |
| [Unicode 17 UAX #11](https://www.unicode.org/reports/tr11/tr11-44.html) and [UAX #29](https://www.unicode.org/reports/tr29/tr29-47.html) | East Asian width and grapheme boundaries |
| [Rex OSC 7501](https://github.com/buildkite/osc7501) | Program status payloads and queries |

## Candidate sources

| Project | Useful comparison |
| --- | --- |
| [Ghostty](https://github.com/ghostty-org/ghostty) | Terminal state, Unicode grid and libghostty-vt |
| [WezTerm](https://github.com/wezterm/wezterm) | Terminal crate, screen edits and mode handling |
| [Alacritty](https://github.com/alacritty/alacritty) | `alacritty_terminal` parser dispatch and grid |
| [XTerm](https://github.com/ThomasDickey/xterm-snapshots) | DEC compatibility and control replies |
| [xterm.js](https://github.com/xtermjs/xterm.js) | Input handler, character cells and render behavior |
| [Microsoft Terminal](https://github.com/microsoft/terminal) | Parser, dispatch and text buffer |
| [tmux](https://github.com/tmux/tmux), [Zellij](https://github.com/zellij-org/zellij), [herdr](https://github.com/ogulcancelik/herdr) | Multiplexer pane state, capture and attached-client output |
| [Ratatui](https://github.com/ratatui/ratatui) | Application-side cell and output behavior |
| [tui-test](https://github.com/microsoft/tui-test) | Test harness and selectable backends |

Use a Git tree listing to find nested notices before opening the paths
they govern. A frontend such as tui-test can reuse a backend such as
Ghostty or Alacritty. Record the backend when counting lineages.

Find study checkouts under `${STUDY_DIR:-$HOME/study}`. A study checkout supports a pinned citation. Log its origin, checkout
path and commit. If refreshing a shared checkout would disturb it, use
an isolated copy. A runtime comparison has a separate identity. Log the
binary or library path, version, command and replay result. For
libghostty-vt, record `LIBGHOSTTY_VT_PATH`. For black-box pyte, record the
installed version and exercise only the public runtime behavior.
