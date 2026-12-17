(project-provenance)=

# Clean-room provenance ledger

`libvt` is developed clean-room under the MIT License following
{doc}`ADR 0001 <adr/0001-clean-room-provenance-and-license-firewall>`.
Every state transition, sequence parameter rule, width table, and conformance
vector traces strictly to published standards or permissively licensed
references.

## Public standards

| Specification | Scope in `libvt` | Location |
| --- | --- | --- |
| ECMA-48 / ISO/IEC 6429 | Control sequences (`C0`, `C1`, `ESC`, `CSI`, `DCS`, `OSC`, `APC`), `SGR` | [ECMA-48 (5th ed.)](https://ecma-international.org/publications-and-standards/standards/ecma-48/) |
| DEC STD 070 / VT510 | Parser error recovery (`CAN`, `SUB`, `STRING_ESC`), `DECSLRM`, `DECSED`/`DECSEL`, `DECSCA` | [VT510 Video Terminal Programmer Information](https://vt100.net/docs/vt510-rm/contents.html) |
| Paul Flo Williams VT500 | Five-bit-clean byte state machine and anywhere transitions | [VT500 Parser State Diagram](https://vt100.net/emu/dec_ansi_parser) |
| ITU-T T.416 | Indexed and direct `RGB` SGR color subparameters (`38:2`, `48:2`, `58:2`) | [ITU-T T.416](https://www.itu.int/rec/T-REC-T.416-199303-I/en) |
| Unicode `17.0.0` UCD | Compiled property tables in `src/libvt/_properties.py` (see `NOTICE`) | [Unicode 17.0.0 UCD](https://www.unicode.org/Public/17.0.0/ucd/) |
| Unicode [UAX #11](https://www.unicode.org/reports/tr11/) | `EastAsianWidth` wide/ambiguous scalar classification | [East Asian Width](https://www.unicode.org/reports/tr11/) |
| Unicode [UAX #29](https://www.unicode.org/reports/tr29/tr29-47.html) | Grapheme cluster rules (`GB9`–`GB13`) and `?2027` segmentation | [Unicode Text Segmentation (17.0.0)](https://www.unicode.org/reports/tr29/tr29-47.html) |

## Unicode data verification

`scripts/generate_ucd.py` is the single generator for the Unicode `17.0.0`
tables in `src/libvt/_properties.py`. It verifies SHA-256 digests for all seven
upstream UCD and Emoji input files (`DerivedCoreProperties.txt`,
`DerivedGeneralCategory.txt`, `EastAsianWidth.txt`, `GraphemeBreakProperty.txt`,
`GraphemeBreakTest.txt`, `emoji-data.txt`, and `emoji-variation-sequences.txt`).
Built sdist and wheel distributions ship both `LICENSE` and `NOTICE` (including
the Unicode license terms).

## Permissive reference implementations and protocol specs

| Reference | License | Role in `libvt` verification |
| --- | --- | --- |
| `ghostty` / `libghostty-vt` | MIT | Optional differential VT cross-checks (`tests/test_differential_ghostty.py`), cursor/wrap semantics, Kitty protocol behavior cross-checks |
| `tmux` | ISC | Host profile presets (`libvt.contrib.tmux`), `capture-pane` / `-CC` control parsing, overline `5:3` capture rule |
| `alacritty_terminal` | Apache-2.0 | Escape and mode semantics comparison |
| `wezterm` VT crates | MIT | Mode-aware input encoding and Kitty keyboard/graphics protocol cross-checks |
| `zellij` | MIT | Multiplexer framing and viewport/resize cross-checks |
| `ratatui` | MIT | TUI redraw, SGR, and cell-style rendering cross-checks |
| `xterm` | MIT-style | Control sequence documentation and legacy mode conventions |
| Rex `OSC 7501` | Public spec | Structured program status and urgency tracking (`libvt.status`) |

## Kitty protocol clean-room sourcing

`CSI u` keyboard disambiguation and `APC G` graphics placement tracking
(`libvt.input`, `libvt.graphics`, `libvt.terminal`) are implemented strictly
clean-room from public wire-protocol specifications and permissively licensed
implementations (`ghostty` / `libghostty-vt`, `wezterm`, and `tmux`).
`libvt` never consults, adapts, or copies GPL-3.0 code, tests, or fixtures
from the upstream `kitty` repository.

## Quarantined copyleft projects

Source code, pull requests, and test fixtures from `LGPL`, `GPL`, `AGPL`, or
`MPL` projects — including `kitty`, `pyte`, `libvte`, `asciinema`,
`fish-shell`, and `helix` — are quarantined and MUST NOT be inspected when
developing, debugging, or testing `libvt`. Black-box wire comparisons may run a
published release from a throwaway environment via its public API without
reading or extracting its source code.
