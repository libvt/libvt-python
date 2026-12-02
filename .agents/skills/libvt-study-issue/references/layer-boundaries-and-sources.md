# Layer Boundaries, Clean-Room Firewall, and Reference Sources

Canonical policy lives in `REVIEW.md`, `AGENTS.md`, and
`docs/project/adr/0001-clean-room-provenance-and-license-firewall.md`. This
file maps exact upstream source files under `${STUDY_DIR:-$HOME/study}` and
summarizes `libvt` layer ownership for issue triage and fixes.

## Contents

- Clean-room license firewall (`ADR-0001`)
- Permissive reference corpus in `${STUDY_DIR:-$HOME/study}`
- Public standards and protocol specs
- `libvt` layer ownership map
- Known wrong-layer anti-patterns (what to reject)

## Clean-room license firewall (`ADR-0001`)

`libvt` ships under `MIT`. Before opening any file in an external repository,
verify its `LICENSE` or `COPYING` file is `MIT`, `ISC`, `Apache-2.0`,
`BSD-2-Clause`, or `BSD-3-Clause`.

Quarantined copyleft implementations — **never read, translate, or grep their
source code**:

- `kitty` (`${STUDY_DIR:-$HOME/study}/c/kitty` — `GPL-3.0-only`). Consult only
  Kitty's public protocol specifications or permissive implementations in
  `ghostty` and `wezterm`.
- `pyte` (`LGPL-3.0`).
- `libvte` (`LGPL-3.0`).
- `asciinema` (`GPL-3.0-or-later`).
- `fish-shell` (`GPL-2.0`).
- `helix` (`${STUDY_DIR:-$HOME/study}/rust/helix` — `MPL-2.0`).

## Permissive reference corpus in `${STUDY_DIR:-$HOME/study}`

Inspect at least three independent lineages when a question touches VT parsing,
cell occupancy, wrapping, erasure, reflow, search, or snapshot testing (using
local checkouts under `${STUDY_DIR:-$HOME/study}` when present):

- **Ghostty** (`${STUDY_DIR:-$HOME/study}/zig/ghostty`, `MIT`):
  - `src/terminal/Terminal.zig` — CSI/ESC/OSC semantics, `eraseDisplay`
    (`ED 0/1/2/3/22`), `eraseLine`, `?2026`, `?2027`, `OSC 133`.
  - `src/terminal/Screen.zig` — `clearRows`, `cursorResetWrap`,
    `splitCellBoundary`, wide `spacer_head` / `spacer_tail` healing,
    `dumpString`.
  - `src/terminal/PageList.zig` — `resizeCols`, `resizeWithoutReflow`,
    `scrollClear`, `pull_scrollback` pin tracking.
  - `src/terminal/formatter.zig` — `PageFormatter` (`PLAIN`/`VT`/`HTML`,
    `unwrap`, `trim`, deferred `blank_cells`).
  - `src/terminal/search/sliding_window.zig` — unwrapped search across pages.
- **tmux** (`${STUDY_DIR:-$HOME/study}/c/tmux`, `ISC`):
  - `screen-write.c` — cell writes, `GRID_LINE_WRAPPED`, `ED` / `EL`.
  - `grid.c` & `grid-view.c` — `cellused` vs `cellsize`, `grid_string_lines`,
    `grid_reflow`, `gd->hscrolled` on `ED 2`.
  - `cmd-capture-pane.c` — `-J` wrapped-line joining, `-e` escape export, `-p`
    capture modes.
  - `window-copy.c` — copy-mode search and selection across
    `GRID_LINE_WRAPPED`.
- **WezTerm** (`${STUDY_DIR:-$HOME/study}/rust/wezterm`, `MIT`):
  - `wezterm-surface/src/line/line.rs` & `clusterline.rs` — `ClusteredLine` vs
    `VecStorage`, `last_cell_was_wrapped`, written trailing spaces vs unwritten
    cells.
  - `term/src/screen.rs` — `Screen::resize`,
    `for_each_logical_line_in_stable_range`.
  - `mux/src/localpane.rs` — unwrapped `Pattern` / regex search and
    byte-to-cell coordinate mapping.
- **Alacritty**
  (`${STUDY_DIR:-$HOME/study}/rust/alacritty/alacritty_terminal`,
  `Apache-2.0 OR MIT`):
  - `src/term/cell.rs` & `src/term/mod.rs` — `WRAPLINE`, `WIDE_CHAR_SPACER`,
    `LEADING_WIDE_CHAR_SPACER`, `line_to_string`.
  - `src/grid/resize.rs` — `grow_columns` / `shrink_columns` reflow.
  - `src/term/search.rs` — zero-allocation `GridIterator` DFA search across
    soft-wraps.
- **Zellij** (`${STUDY_DIR:-$HOME/study}/rust/zellij`, `MIT`):
  - `zellij-server/src/panes/grid.rs` — `Row.is_canonical`, `lines_above` /
    `viewport` lazy reflow, `dump_screen!`.
  - `zellij-server/src/panes/search.rs` — `HaystackCell` offset table and
    UAX #29 grapheme-boundary match filtering.
- **herdr** (`${STUDY_DIR:-$HOME/study}/ai-agents/herdr`, `Apache-2.0`,
  wrapping `libghostty-vt`):
  - `src/pane/terminal.rs` —
    `ReadSource::{Visible, Detection, Recent, RecentUnwrapped}`,
    `RetainedTextBuffer`.
  - `src/api/subscriptions.rs` & `src/api/wait.rs` — `output_match_read_source`
    upgrading `wait-output` to `RecentUnwrapped`.
- **xterm.js** (`${STUDY_DIR:-$HOME/study}/typescript/xterm.js`, `MIT`):
  - `src/common/buffer/BufferLine.ts` & `InputHandler.ts` — null (`code == 0`)
    vs space (`code == 32`) cells, `translateToString(trimRight)`,
    `eraseInDisplay`.
  - `addons/addon-search/src/SearchLineCache.ts` —
    `translateBufferLineToStringWithWrap`.
- **Microsoft Windows Terminal** (`${STUDY_DIR:-$HOME/study}/c++/terminal`,
  `MIT`):
  - `src/buffer/out/Row.cpp` & `textBuffer.cpp` — `_doubleBytePadded`,
    `MeasureRight`, `GetPlainText`, `Reflow`.
  - `src/cascadia/TerminalCore/Terminal.cpp` — ConPTY `_mutableViewport`
    ratchet.
- **Ratatui & `@microsoft/tui-test`**
  (`${STUDY_DIR:-$HOME/study}/rust/ratatui`,
  `${STUDY_DIR:-$HOME/study}/typescript/tui-test`, `MIT`):
  - `ratatui-core/src/backend/test.rs` & `buffer.rs` — canonical `Buffer`
    `Debug` formatting and why Ratatui PR `#1007` deleted custom buffer-diff
    macros.
  - `tui-test/src/assert/snapshot.rs` — viewport framing and style transition
    maps.

## Public standards and protocol specs

- **ECMA-48 (5th ed.)**: CSI parameters, `CUP` (§8.3.21), `ED` (§8.3.39), `EL`
  (§8.3.41), `SGR` (§8.3.117).
- **DEC STD 070**: `DECAWM` pending-wrap (`?7`), `DECOM` (`?6`), `DECSTBM`,
  `DECSLRM`, `DECSCA` / `DECSED` / `DECSEL`, `DECCOLM`.
- **ITU T.416**: colon-delimited `SGR` subparameters (`4:3`, `38:2::R:G:B`,
  `58:2::R:G:B`).
- **VT500 parser**: Paul Flo Williams' state diagram (`https://vt100.net/emu/dec_ansi_parser`).
- **Unicode 17 `UAX #11` & `UAX #29`**: East Asian Width, grapheme cluster
  segmentation, and DEC mode `?2027`.
- **Rex `OSC 7501`**: terminal program-status reporting.

## `libvt` layer ownership map

Every symbol and state field belongs to one owner (`REVIEW.md` §3). Lower
layers never import or store fields for higher layers:

1. **Decode & width** (`_ucd`, `parser`, `codec`, `modes`, `style`, `config`,
   `profiles`) — Pure Sans-I/O Unicode width/grapheme tables, VT500 state
   machine, capabilities, and sequence explainer. Owns zero screen or transport
   state.
2. **Grid & screen** (`_grid`, `screen`) — Packed 64-bit cell storage (`_Row`,
   `FrozenRow`, `_HistoryBuffer`), wide-spacer healing (`SPACER_HEAD` /
   `SPACER_TAIL`), wrap flags (`wrapped`), scrollback, `RegionView` / `RowView`,
   rectangular `blit` / `put_text`, and `Screen._reflow_primary`.
3. **Emulator & views** (`terminal`, `status`, `events`, `graphics`) — Sequence
   dispatch onto `ScreenSet`, mode reconciliation, `?2026` synchronized
   `committed` snapshots, `Snapshot`, `Formatter` (`PLAIN` / `VT` / `HTML`),
   `render`, `strip`.
4. **Transport & input** (`aio`, `input`) — Mode-aware input encoders and
   `asyncio` / POSIX PTY session transport (`AsyncTerminalStream`,
   `PtySession`). Reads `Snapshot` properties (`committed.unwrapped_text`);
   owns no VT parsing or grid heuristics.
5. **Multiplexer adapters** (`contrib.tmux`) — `tmux` control-mode client,
   `capture-pane -e` reconstruction, layout/scene compositing, explicit
   `CaptureCompleteness` degradation records.
6. **Tool-agnostic testing** (`testing`) — Zero-dependency assertions
   (`assert_screen`, `assert_screen_box`), `FlightRecorder`, single-target
   `serialize_vt_snapshot`, and single-frame `format_vt_diff_lines`. Must have
   **zero** `syrupy` or `pytest` dependency and zero `.ambr` syntax knowledge.
7. **Framework plugins & caller tests** (`pytest_plugin`, `contrib.syrupy`,
   caller test suites) — Optional `VtSnapshotExtension` owning `.ambr`
   container serialization/diffing, `pytest11` fixtures, deterministic test
   inputs (`TMPDIR` length, `rows` / `cols`, mock IDs/clocks), and choosing
   `snap.unwrapped_text` (1D CLI streams) vs `vt_screen` (2D TUI frames).

## Known wrong-layer anti-patterns (what to reject)

- **Leaking test-scrubber state into core VT classes**: Adding slots or
  watermarks (such as `_viewport_clear_at`) to `Screen` or `Snapshot` whose
  only reader is `libvt.testing`. If `Screen` has a real VT bug (e.g., leaving
  `history[-1].wrapped = True` when row 0 is erased), fix that invariant
  locally on `Screen` / `_HistoryBuffer`.
- **Post-render 2D layout reconstruction in `libvt.testing`**: Inferring 1D
  prose vs 2D TUI layout from rendered glyphs on autowrap streams, or pulling
  sealed scrollback rows back into a viewport snapshot after regex replacement
  shrinks a wrapped path. Once bytes render to cells, layout intent is gone; 1D
  CLI streams should assert `unwrapped_text` or control `TMPDIR` / `cols` in
  the caller.
- **Scraping Syrupy `.ambr` text inside `libvt.testing`**: Parsing `dict({`,
  `list([`, or `'''` strings with regexes inside `libvt.testing`. Keep
  `libvt.testing` single-frame and handle `.ambr` container structure inside
  `libvt.contrib.syrupy`.
- **Hidden regex magic on `PathLike` scrubbers**: Auto-expanding filesystem
  paths into percent-encoded `file:///` URI alternations whose slash counts
  diverge between Windows (`file:///C:/`) and POSIX (`file:///tmp/`). Match the
  literal `os.fspath()` path; let callers scrub `.as_uri()` explicitly.
- **Compatibility shims that preserve buggy behavior**: Dual-matching
  `in snap.unwrapped_text or ("\n" in p and p in snap.text)` in `wait_for`
  instead of clean logical-line semantics.
