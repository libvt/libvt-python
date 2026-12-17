(adr-clean-room-provenance)=

# ADR 0001: Clean-room MIT provenance, PyPI namespace, and Python 3.12+ floor

## Status

Accepted. 2026-11-21.

## Context

Python terminal tests, including those in `libtmux` and `tmuxp`, need a
streaming parser and an in-memory terminal they can redistribute under
permissive terms ([libtmux issue 886](https://github.com/tmux-python/libtmux/issues/886)).
The alternatives considered included the LGPL-3.0 projects `pyte` and
`libvte`, and asciinema’s GPL-3.0-or-later VT engine.

The tests also need to observe what a terminal does with modern sequences.

- [Redraws](../../topics/publications.md) use synchronized output (`?2026`).
  Unicode grapheme mode (`?2027`) governs how characters occupy grid cells.
- [The parser](../../topics/parsing.md) preserves colon-delimited SGR
  subparameters such as `4:3`, `38:2::R:G:B`, and `58:2::R:G:B`.
- Applications send hyperlinks (`OSC 8`), shell prompts (`OSC 133`),
  program status (`OSC 7501`), and [keyboard modes](../../topics/input.md)
  (`CSI u`). [Graphics](../../topics/graphics.md) need placement and erase
  tracking for SIXEL and Kitty images.

Three packaging and runtime constraints govern the package boundary:

1. **Distribution and import name availability**: Candidate package names
   `pyvt` (`https://pypi.org/project/pyvt/`) and `vt`
   (`https://pypi.org/project/vt/`, also used as `import vt` by `vt-py`) are
   already registered on PyPI, whereas `libvt` is available and matches the
   `libtmux` / `libvcs` naming family.
2. **Python interpreter floor**: Raising `requires-python` to `>= 3.14` (to
   use stdlib `compression.zstd` or PEP 649 runtime semantics) would block
   adoption in `libtmux`, `tmuxp`, and downstream CI matrices running Python
   3.12 and 3.13.
3. **Pure-Python wheel portability**: Shipping a mandatory C, Zig, or Rust
   extension complicates universal wheels, free-threaded CPython builds
   (`PYTHON_GIL=0`), PyPy, WebAssembly sandboxes, and offline CI runners.

## Decision

`libvt` ships as a standalone, MIT-licensed, pure-Python (`py3-none-any.whl`)
distribution under the `libvt` package and import name with
`dependencies = []` and `requires-python = ">=3.12,<4.0"`:

- **Clean-room license firewall**: Every parser transition, escape parameter
  rule, character-width table, and test vector is derived strictly from public
  standards (ECMA-48, DEC STD 070, ITU T.416, Paul Flo Williams' VT500 parser
  state diagram, Unicode [UAX #11](https://www.unicode.org/reports/tr11/) and
  [UAX #29](https://www.unicode.org/reports/tr29/tr29-47.html)) and permissively
  licensed (`MIT`, `ISC`, `Apache-2.0`, `BSD`) specifications and
  implementations (`tmux`, `ghostty` / `libghostty-vt`, `alacritty_terminal`,
  `wezterm` VT crates, `zellij`, `ratatui`, and the Rex `OSC 7501` specification).
  See the {doc}`provenance ledger <../provenance>`.
- **Copyleft quarantine**: Source code under `LGPL`, `GPL`, `AGPL`, or `MPL`
  (including `kitty`, `pyte`, `libvte`, `asciinema`, `fish-shell`, and `helix`)
  MUST never be read, translated, or copied when developing or testing `libvt`.
- **Acyclic ecosystem dependency graph**: `stdlib -> libvt -> libtmux -> tmuxp`.
  `libvt` never imports `libtmux`.
- **Zero-GIL thread safety**: Mutable parser and SGR memoization tables live on
  `Parser` / `Terminal` instances rather than unlocked module-global
  dictionaries so concurrent `Terminal` instances run without data races on
  free-threaded CPython (`3.13t` / `3.14t`).

## Alternatives considered

| Candidate | License | PyPI name | Wheel | Python floor | Disqualifier or trade-off |
|---|---|---|---|---|---|
| `libvt` standalone pure-Python core (chosen) | MIT | available | `py3-none-any.whl` (+ optional platform wheels bundling C11 `_vtengine`) | `>= 3.12` | Pure-Python CPU ceiling (`0.3–3.8 MiB/s` measured; optional bundled C11 `_vtengine` accelerates hot streams) |
| `pyvt` / `vt` standalone naming | MIT | occupied | `py3-none-any.whl` | `>= 3.12` | Name collision on PyPI and `import vt` conflict |
| Python `>= 3.14`-only pure-Python engine | MIT | occupied (`vt`) | `py3-none-any.whl` | `>= 3.14` | Excludes Python 3.12 and 3.13 consumers (`libtmux`, `tmuxp`) |
| Inline helper inside `libtmux.test.vt` | MIT | n/a | `py3-none-any.whl` | `>= 3.11` | Unusable without installing `libtmux` |
| Mandatory `libghostty-vt` C ABI FFI wheel | MIT | available | platform wheels | `>= 3.12` | Requires Zig build matrix; omits `SIXEL` |
| Retain `pyte` | LGPL-3.0 | occupied | `py3-none-any.whl` | `>= 3.8` | Copyleft license; lacks `?2026`, `?1049`, colon SGR, `OSC 8/133/7501` |

## Consequences

### Positive

- Downstream MIT, BSD, Apache-2.0, and proprietary consumers depend on `libvt`
  without copyleft review or native C/Zig/Rust toolchains.
- Python 3.12, 3.13, 3.14, 3.15, and PyPy share a single `py3-none-any.whl`
  artifact.
- Instance-local caches allow parallel test workers and free-threaded Python
  threads to drive separate `Terminal` instances concurrently.

### Tradeoffs

- Measured pure-Python ingestion (`0.3–3.8 MiB/s` depending on SGR and CJK
  density, revised from the initial `~10–35 MiB/s` estimate) is slower than
  SIMD or native C engines, while CPython platform wheels bundle the optional
  MIT C11 `libvt._vtengine` engine with pure-Python fallback so typical `80x24`
  TUI frames stay fast without runtime dependencies.

### Risks

- Contributors consulting copyleft terminal emulators during bug fixes.
  Mitigation: state the quarantine in `AGENTS.md`, `.github/CONTRIBUTING.md`,
  and this ADR, and cite ECMA-48, DEC, `tmux`, or `ghostty` references in
  tests and commit messages.
