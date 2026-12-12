# AGENTS.md

libvt is a typed virtual terminal emulator and streaming VT parser.
A `Session` owns a `Terminal`. Each published `Frame` contains `Row`
values indexed by display `Cell`. The base package has no runtime
dependencies. It serves [libtmux](https://github.com/tmux-python/libtmux)
and general Python terminal testing.

Follow the conventions already in the tree, and keep a change scoped to
what was asked for.

## What is here

| Path | What it is |
| ---- | ---------- |
| `src/libvt/parser.py`, `modes.py`, `style.py`, `config.py`, `profiles.py` | VT500 byte parser, CSI subparameters, modes, SGR styles, `Profile` / `Policy` / `Limits`, and host presets |
| `src/libvt/unicode.py`, `_properties.py`, `grid.py`, `frame.py` | Unicode 17 tables, grid updates, scrollback and immutable frames |
| `src/libvt/terminal.py`, `observation.py`, `recording.py` | Emulation, publication, views, checkpoints and replay |
| `src/libvt/status.py`, `events.py`, `input.py`, `codec.py` | Rex `OSC 7501` status, events, mode-aware input and VT sequence explanations |
| `src/libvt/graphics.py`, `contrib/tmux.py` | SIXEL and Kitty placements, tmux capture, composition and control mode |
| `src/libvt/session.py`, `aio.py`, `backends.py` | Process and stream lifetime, blocking and asynchronous I/O, PTY and ConPTY backends |
| `src/libvt/__main__.py`, `errors.py` | `python -m libvt` commands and public exceptions |
| `src/libvt/testing.py`, `recorder.py` | `assert_screen`, `assert_box`, `golden`, `vt_screen` and `FlightRecorder` diagnostics |
| `src/libvt/contrib/pytest.py`, `contrib/syrupy.py` | `pytest11` fixtures, replay reports and the `vt_snapshot` adapter for Amber |
| `companions/` | Capability registry, portable fixtures and example consumers |
| `tests/` | Functional, property-fuzz, PTY, CLI, and fixture tests organized by module under test |
| `docs/` | Sphinx/MyST site: `topics/` (concepts), `api/` (autodoc), `project/` (contributing, releasing, ADRs `0001`–`0010`) |
| `scripts/` | Unicode table generator (`generate_ucd.py`) and VT throughput benchmarks (`bench_vt.py`, `benchmark.py`) |
| `README.md` | Executable quickstart — plain `python` and runnable `console` blocks run via `tests/_docs_codeblocks.py` alongside doctests |
| `CHANGES` | The changelog, downloadable from the history page |
| `MIGRATION` | Deprecation and migration notes |
| `conftest.py` | Root fixtures (`doctest_namespace` seeding) and `pytest_collect_file` hook for `tests/_docs_codeblocks.py` |

## Which policy applies

- Use the [project constitution](CONSTITUTION.md) for design values and long-term goals.
- Documentation, user-facing text, `CHANGES`, release notes, commit
  messages, docstrings, and source comments:
  [.github/WRITING.md](.github/WRITING.md)
- Design, planning and pull request review decisions in [REVIEW.md](REVIEW.md).
- Environment, commands, tests, documentation builds, releases and pull
  request procedure in [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md).

Each of those is the single home for its subject. Where a rule seems to
be stated twice, the file listed above is the one that governs.

Use [libvt-study-issue](.agents/skills/libvt-study-issue/SKILL.md) for read-only
issue triage and [libvt-fix-issue](.agents/skills/libvt-fix-issue/SKILL.md) when
implementing a repair. Claude discovers the same files through `.claude/skills`.

## Change discipline

- Make the smallest coherent change that solves the verified problem;
  keep unrelated cleanup out of it.
- Reuse an existing file, helper, API, or test before adding a new one.
- Add a file only for a durable boundary — a distinct responsibility,
  independent reuse, or splitting an oversized module — not for a
  single-use helper or a one-line re-export.
- Keep new APIs private until a caller outside the module needs them.
- Add a test for every user-visible behaviour change, and a `CHANGES`
  entry for every change to the public API, configuration, or output.
- Prove new regressions with the [test bite](REVIEW.md#4-test-bite) gate.
- Before planning code changes, audit the [public API](docs/project/public-api.md),
  sibling entry points and real callers. Name the flaw and its owner in
  the plan. Use the [review gates](REVIEW.md).
- Before reading or searching external code or fixtures, verify the
  repository license and applicable file, nested and vendored terms.
  Quarantine GPL, LGPL, AGPL and MPL sources including kitty, pyte,
  libvte, asciinema, fish-shell and helix. Follow [ADR
  0001](docs/project/adr/0001-clean-room-provenance-and-license-firewall.md)
  and the [clean-room gate](REVIEW.md#clean-room-provenance).

Python >= 3.12 is the compatibility floor, and runtime dependencies stay
empty (`dependencies = []`). Importing `libvt` performs no I/O and does
not load `asyncio`, `pty`, or `pytest`.

## Python typing

Give callers the most precise signature that covers supported behavior. Use
`object` for a parameter only when every value is valid or when the function
accepts unknown input for validation. Narrow unknown values before using them.
Reserve `Any` for an inherently dynamic interface where Python cannot express
the input contract. Explain the reason there and keep unchecked values out of
the rest of the API.

Before weakening a type, inspect real callers and try a precise alternative.
A union can describe known alternatives, a protocol can name the operations a
caller must provide, and a type parameter can preserve the relationship between
an input and its result. Try both a supported call and a plausible misuse with
ty. Check what downstream callers infer, whether the error is understandable,
and whether existing valid calls still work. Never widen a type, cast a value,
or suppress a diagnostic solely to make the checker pass.

## References

- Repository: https://github.com/libvt/libvt-python
- Documentation: https://libvt.git-pull.com/
- libtmux: https://libtmux.git-pull.com/
- DEC ANSI Parser state machine: https://vt100.net/emu/dec_ansi_parser
