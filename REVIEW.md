# Review

Review every change in four passes, stopping at the first gate that fails:
`1. Layer & API fit -> 2. Terminal spec & reference parity -> 3. Correctness & types -> 4. Test bite`.
A well-typed, well-tested patch in the wrong layer or stacked onto a flawed API
is still rejected, so settle architecture and spec alignment before line-level
details. Prose, docstrings, comments, and `CHANGES` entries answer to
[.github/WRITING.md](.github/WRITING.md); local gates, test layout, and release
mechanics answer to [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md).

## 1. Planning and existing-API audit

Read [docs/project/public-api.md](docs/project/public-api.md) and inspect
sibling surfaces (`Terminal`, `Screen`, `Snapshot`, `RegionView`, `RowView`,
`Formatter`, `render`, `aio`, `testing`) before adding a parameter, slot,
method, or module.

- **Audit existing APIs rather than routing around them.** `libvt` is pre-1.0
  (`0.0.x`): `0.0.x` releases and `0.x` minor bumps may make breaking API
  changes when an existing signature, return type, or boundary is wrong. Call
  out flawed, mis-layered, asymmetric, or leaky APIs during planning and fix
  them directly instead of preserving them behind shims.
- **Check sibling symmetry.** Compare how `Screen`, `Snapshot`, and
  `RegionView` expose the same concept, how `Formatter` modes (`PLAIN`, `VT`,
  `HTML`) treat the same cells, and how primary and alternate screens differ by
  design.
- **Justify the layer before editing.** State why the target module owns the
  invariant and why neither the layer below nor the layer above should own it.

## 2. Terminal specs and reference implementations

Derive state transitions, escape parameters, width/clustering behavior, and
edge cases from public specifications and permissive terminal implementations:

- **Standards and protocol specs**: ECMA-48 (5th ed.), DEC STD 070, ITU T.416
  colon-delimited `SGR` subparameters, Paul Flo Williams' VT500 parser state
  machine, Unicode 17 `UAX #11` (East Asian Width) and `UAX #29` (grapheme
  cluster boundaries), and the Rex `OSC 7501` program-status specification.
- **Permissive reference implementations (check at least three at source)**:
  `ghostty` / `libghostty-vt` (`MIT`), `tmux` (`ISC`), `wezterm` (`MIT`),
  `alacritty_terminal` (`Apache-2.0 OR MIT`), `zellij` (`MIT`), `xterm.js`
  (`MIT`), and `microsoft/terminal` (`MIT`). For terminal observation,
  output-wait semantics, and snapshot assertions, also check `herdr`
  (`Apache-2.0`), `ratatui` (`MIT`), and `@microsoft/tui-test` (`MIT`). Record
  where emulators diverge or harbor known bugs so `libvt` adopts sound state
  invariants rather than upstream quirks.
- **Clean-room copyleft quarantine (`ADR-0001`)**: Read
  [ADR 0001](docs/project/adr/0001-clean-room-provenance-and-license-firewall.md)
  and verify an external repository's `LICENSE` or `COPYING` file is permissive
  (`MIT`, `ISC`, `Apache-2.0`, `BSD-2-Clause`, `BSD-3-Clause`) before opening
  any source file in it. Never read, grep, translate, or adapt `GPL`, `LGPL`,
  `AGPL`, or `MPL` sources — including `kitty`, `pyte`, `libvte`, `asciinema`,
  `fish-shell`, and `helix`. For Kitty extensions (`CSI u`, `APC G`), consult
  only public protocol documentation and permissive implementations in
  `ghostty` and `wezterm`.

## 3. Layer boundaries and separation of concerns

Dependencies point strictly from higher layers to lower layers. Lower layers
never import, branch on, or carry fields for higher layers.

| Layer | Modules | Owns | Never owns |
| ----- | ------- | ---- | ---------- |
| `1. Decode & width` | `_ucd`, `parser`, `codec`, `modes`, `style`, `config`, `profiles` | Sans-I/O Unicode 17 width and grapheme tables, VT500 byte parser, CSI subparameters, SGR/mode types, `Profile` / `Policy` / `Limits`, sequence disassembly | Grid storage, scrollback, transport I/O, or test state |
| `2. Grid & screen` | `_grid`, `screen` | Packed 64-bit cells (`_Row`, `FrozenRow`), wide-spacer healing (`SPACER_HEAD` / `SPACER_TAIL`), soft-wrap flags (`wrapped`), `_HistoryBuffer` scrollback, `RegionView` / `RowView`, rectangular `blit` / `put_text`, `Screen._reflow_primary` | Byte parsing, PTY/async I/O, `tmux` CLI protocols, or test-scrubber watermarks |
| `3. Emulator & views` | `terminal`, `status`, `events`, `graphics` | Sequence dispatch onto `ScreenSet`, mode reconciliation, DEC `?2026` synchronized `committed` snapshots, `Snapshot`, `Formatter` (`PLAIN` / `VT` / `HTML`), `render`, `strip`, `OSC 7501` status, `SIXEL` / `APC G` placements | `asyncio` or PTY transports, `tmux` wire parsing, or snapshot-framework syntax |
| `4. Transport & input` | `aio`, `input` | Mode-aware key/mouse/paste encoders, `AsyncTerminalStream`, POSIX `open_pty()` / `PtySession`, logical-line `wait_for` over `Snapshot` properties | VT byte-stream parsing heuristics or direct `_Row` / `Screen` slot hacks |
| `5. Multiplexer adapters` | `contrib.tmux` | `tmux` inner-pane profiles, `capture-pane -e` decoding, multi-pane window layout and border compositing, `-C` / `-CC` control-mode sync, `CaptureCompleteness` | Core `Screen` / `Snapshot` fields dedicated solely to `tmux` quirks |
| `6. Tool-agnostic testing` | `testing` | Zero-dependency `assert_screen`, `assert_screen_box`, `FlightRecorder`, single-frame `vt_screen` / `serialize_vt_snapshot` / `format_vt_diff_lines`, literal token scrubbers | `pytest` or `syrupy` imports, `.ambr` container parsing, or post-render 2D layout and scrollback reconstruction |
| `7. Framework plugins & caller tests` | `pytest_plugin`, `contrib.syrupy`, caller test suites | `pytest11` `vt_*` fixtures, `VtSnapshotExtension` `.ambr` container serialization and diffing, deterministic test inputs (`TMPDIR`, `rows` / `cols`, clocks, IDs), choosing `Snapshot.unwrapped_text` (1D streams) vs `vt_screen` (2D frames) | Pushing framework container syntax or nondeterministic caller setup down into `libvt` |

## 4. Bolted-on hacks reviewers reject

- **Test or adapter state leaked into core slots**: adding slots, flags, or
  watermarks to `_Row`, `Screen`, `Snapshot`, or `Terminal` whose sole reader
  is `libvt.testing`, `contrib.syrupy`, or an adapter. When `Screen` violates a
  real VT invariant (such as leaving `history[-1].wrapped = True` across an
  erase), fix that invariant on `Screen` / `_HistoryBuffer`.
- **Post-render layout or history reconstruction in `testing.py`**: inferring
  1D prose vs 2D TUI layout from rendered glyphs on autowrap streams, reflowing
  rows after regex replacement changes token width, or pulling sealed
  scrollback lines back into a viewport snapshot. Once bytes render into cells,
  layout intent is gone; assert `Snapshot.unwrapped_text` for 1D CLI output or
  bound `TMPDIR` and `cols` in caller tests.
- **String-scraping serialized `.ambr` formats in `libvt.testing`**: matching
  `dict({...})`, `list([...])`, or `'''` blocks with regular expressions in
  `libvt.testing`. Keep `libvt.testing` single-frame and tool-agnostic; parse
  and diff `.ambr` containers inside `libvt.contrib.syrupy`.
- **Hidden regex or URI magic on `os.PathLike`**: expanding `os.PathLike`
  scrubber values into percent-encoded `file:///` URI regexes whose slash count
  differs between Windows (`file:///C:/...`) and POSIX (`file:///tmp/...`).
  Match the literal `os.fspath()` string and let callers pass `.as_uri()`
  explicitly when scrubbing URIs.
- **Dual-match compatibility shims preserving buggy behavior**: retaining
  fallback branches such as `p in snap.unwrapped_text or ("\n" in p and p in
  snap.text)` instead of enforcing one clean logical-line contract.
- **Whack-a-mole heuristics**: special-casing one escape sequence, margin pair,
  or wide-glyph column without maintaining the underlying row/cursor invariant
  across `_Row`, `Screen`, and `Formatter`.
- **Partial bug-class fixes**: patching one entry point while leaving sibling
  surfaces (`Screen` vs `Snapshot` vs `RegionView`, primary vs alternate
  screen, `PLAIN` vs `VT` vs `HTML` formatting, `ED` vs `EL`) inconsistent.

## 5. Tests and verification reviewers enforce

- **Red before green**: run the targeted test before changing `src/libvt/` and
  verify it fails for the root reason.
- **Strongest observable invariant**: assert exact cell codepoints, `Style`
  fields, `wrapped` flags, cursor coordinates, scrollback rows, or boxed
  `vt_screen` frames rather than loose substring checks or `MagicMock`
  interactions.
- **Boundary coverage**: test `cols=1`, wide-glyph clipping and `SPACER_HEAD` /
  `SPACER_TAIL` healing at margins and `blit` edges, DEC `?2026` synchronized
  output (`committed` vs live `snapshot()`), `BCE` blank cells (`used > 0` with
  `text_used == 0`), and Windows vs POSIX paths (`PureWindowsPath` /
  `PurePosixPath` plus `ty check --platform win32`).
- **Delete superseded code in the same PR**: remove dead helpers, transitional
  flags, and obsolete comments in the commit that replaces them.

## Skip in review comments

CI enforces `ruff format --check`, `ruff check`, `ty check` (`3.12`–`3.15` and
`win32`), `pytest` doctests, and `sphinx-build -W`. Do not spend review
comments restating diagnostics those gates already catch.
