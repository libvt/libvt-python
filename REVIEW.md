# Design and pull request review

Posture: `experimental` (pre-alpha; no compatibility promise yet).
[Posture](.github/CONTRIBUTING.md#posture) defines `experimental`, `stable`
and `private`.

Review the complete change from its base, including local edits and new files.
Stop at the first failing gate and record its cause. Resume at the earliest
affected gate after a repair. Collect the pre-edit reproduction before
changing source. [Contribution commands](.github/CONTRIBUTING.md) ·
[Writing conventions](.github/WRITING.md).

## 1. Layer and API fit

Use the [project constitution](CONSTITUTION.md) to assess a design tradeoff.
Record how the change affects a caller, with a runnable example or counterexample.
Judge its fit with the shared values separately from fidelity to this design's packet.

Before writing a plan, read the [public API](docs/project/public-api.md),
the documented examples and real callers. Trace the request through
`Session`, `Terminal`, `Frame`, `Region`, `Row`, `Cell`,
`render`, `aio` and `testing` as applicable. Check
both the direct entry point and every sibling that exposes the same
behavior. Record the names of the callers and the shared invariant.

Name the API flaw in the plan. Use the project's pre-1.0 policy when an
asymmetric or leaky interface needs repair. Change it at the owner and
update callers, examples and migration notes when the contract changes.
Preserve supported behavior through related paths and remove obsolete
workarounds. Keep imports directed toward the core. [Sans-I/O
architecture](docs/project/adr/0002-sans-io-layers-profiles-and-closed-events.md) ·
[Transport and diagnostics](docs/project/adr/0010-transport-only-asyncio-and-diagnostic-pytest-plugin.md).

### Layer ownership

| Layer | Owns |
| --- | --- |
| Parser (`parser`) | Byte grammar, VT500 transitions, decoded control parameters and dispatch to a sink. Parsing is independent of display state and I/O. |
| Grid (`grid`, `frame`, `unicode`) | Stored cells, width and grapheme boundaries, wraps, scrollback, reflow and rectangular views over the grid. |
| Terminal and presentation (`terminal`, `modes`, `style`, `config`, `profiles`) | Terminal effects, modes, replies, events and published frames. `Frame` exposes captured state. `_paint` and `render` present it. |
| Input (`input`) | Encodes host input using the terminal modes. |
| Transport (`session`, `aio`, `backends`) | Moves bytes, drains replies and owns stream, PTY and ConPTY lifetime, cancellation and backpressure. |
| tmux integration (`contrib/tmux`) | Capture decoding, pane and window composition, and tmux control-mode state. |
| Diagnostics and adapters (`testing`, `contrib/pytest`, `contrib/syrupy`) | `testing` compares one frame at a time. The pytest plugin owns fixtures. The Syrupy adapter owns containers and `.ambr` syntax. |

### Reject these workarounds

- Test-only watermarks or slots on `Terminal` or `Frame`. Fix the
  stored cell or wrap invariant when it is wrong.
- Rebuilding a viewport by splicing scrollback, guessing wraps or indents,
  or applying prose whitespace rules to a cell grid. Let callers set
  `TMPDIR` and geometry. Pick the documented logical-text surface for
  the pinned revision when the assertion concerns text. Use `strip` for
  plain captured command output and `vt_screen` for a frame.
- Container or `.ambr` parsing in `libvt.testing`. Keep
  `format_vt_diff_lines` scoped to a single serialized frame and handle
  framework syntax in the adapter. Use Syrupy's serializer for its
  snapshot format.
- Deriving a URI rule from a path scrubber. A caller supplies a regex
  for the displayed URI spelling. Handle host-specific terminal behavior
  on `Profile` when evidence shows a genuine host difference.
- Dual shims that keep the same public flaw at two entry points. Route
  through the shared owner and test the callers that depend on it.

### Review the interface and its implementation

Give a second reader a concrete task and the built page, CLI or companion.
Have them follow the task and try it once with the disputed decoration,
copy or helper removed. Record the route or symbol, what changed for the
reader or caller, and the smallest fix. Use the
[interface guidance](.github/WRITING.md#interface-copy-and-controls)
when judging labels, status, motion and grouping.

For a wrapper, option or abstraction, identify a caller and the behavior
the extra layer owns. Exercise the simpler alternative against the same
caller. Keep routing, resource ownership, compatibility and protocol
invariants when they do real work. Explain such a constraint once at its
owner. Delete comments that only read the next line aloud.
An enum or terminal transcript can legitimately contain words such as
`ACTIVE`. Inspect where a string appears before treating it as UI copy.

## 2. Terminal specification and reference parity

Start with the applicable section of a public specification. For nontrivial
terminal semantics, compare pinned source from at least three independent
permissive lineages. Count a frontend and its shared engine once. Describe
where a host diverges and identify any corresponding `Profile` behavior.
For a pure adapter or documentation change, name the applicable contract
and explain which terminal comparisons are inapplicable.
[Standards and reference lineages](.agents/skills/libvt-study-issue/references/layer-boundaries-and-sources.md).

### Clean-room provenance

Use public standards and permissively licensed material such as MIT,
ISC, Apache-2.0 and BSD. Before reading or searching external source or
fixtures, pin the revision, read its `LICENSE` or `COPYING`, and
check the applicable per-file, nested and vendored notices. Inspect a
file's header for its terms before reading its implementation. Limit
searches to paths whose terms you verified. Record the revision, files
and terms alongside the observations.

Quarantine GPL, LGPL, AGPL and MPL implementations, including kitty,
pyte, libvte, asciinema, fish-shell and helix. Exclude their code and
fixtures from source reads, searches, adaptations and translations.
When useful, observe a permitted runtime as a black box with independently
derived inputs. Treat pyte this way. [ADR
0001](docs/project/adr/0001-clean-room-provenance-and-license-firewall.md).

### Replay

Replay a minimal stream whole and split inside UTF-8 and controls. Match
geometry, modes and any ordered resizes. Compare exact state or replies.
Record the first divergent byte or event with expected and observed state,
or record agreement. For a multiplexer, distinguish application bytes
from the attached-client wire. Use private sockets for native tmux and
record the server version. Record concrete gaps and keep unrun checks
unverified.

## 3. Correctness and types

Honor the Python 3.12 compatibility floor, empty runtime dependencies and
the root import contract. `import libvt` performs no I/O and leaves
`asyncio`, `pty` and `pytest` unloaded. Keep supported signatures
precise. Run a valid call and a plausible misuse through `ty`.
Review truncation, cancellation, end of stream and retries where relevant.
Update examples, docs, `CHANGES` and `MIGRATION` when their public
contracts change. [Project gates](.github/CONTRIBUTING.md#the-gates).

## 4. Test bite

Make the regression fail for the stated reason on the pinned base before
editing. For a PR-only defect, record the base result and fail on the
untouched PR head. Run the test with the repair, deliberately break the
repaired behavior in a disposable checkout, observe the intended failure,
restore and retest. Exercise the public entry points the report names.

Use exact rows, cursor, wrap state, style spans and copy-on-write isolation
for screen regressions. Choose the boundaries that can trigger the defect.

- One column, a wide glyph at the last column, combining clusters,
  background-color erase on a styled blank (`used > 0`, `text_used == 0`),
  and scrollback boundaries.
- Held and committed `?2026` frames and ordered resizes.
- Native POSIX and Windows spellings, clipped regions and explicit URI
  rules for path handling.
- Stream and PTY EOF, cancellation, backpressure and private socket
  ownership for transport and multiplexer changes.

## 5. Verdict

These rules decide which findings block.

- **Base run**: A finding that code misbehaves shows its check run on `<base>`
  and on the change, with one line of output from each.
- **Existing and separate**: Behavior `<base>` already has does not block.
  Report it as a `NOTE`, unless the change adds a promise the behavior breaks;
  then the broken promise is the finding.
- **Unverified**: A gate nobody ran is unverified. Name the command that would
  run it. It holds the merge until someone runs it, and it does not make the
  verdict `BLOCK`.
- **Behavior defects**: A behavior defect blocks when a caller can reach it in
  a supported environment, or when it breaks a promise in the pull request
  description, a docstring, help text or the changelog. Otherwise it is a
  `NOTE`.
- **Checks and claims**: A weakened check, a rule written in a second place
  and a behavior claimed as tested with no test that bites block whether or
  not a caller reaches them.
