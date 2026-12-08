# AGENTS.md

libvt is a pure-Python, zero-dependency, typed virtual terminal emulator
and streaming VT parser (`Parser` → `Terminal` / `Screen` / `Snapshot` +
`Event`s). It ships a transport-only `asyncio` stream and POSIX PTY
adapter (`libvt.aio`), a namespace-safe pytest plugin
(`libvt.pytest_plugin`), mode-aware input encoders (`libvt.input`), and
visual boxed screen assertions (`libvt.testing`), serving
[libtmux](https://github.com/tmux-python/libtmux) and general Python
terminal testing without LGPL copyleft obligations.

Follow the conventions already in the tree, and keep a change scoped to
what was asked for.

## What is here

| Path | What it is |
| ---- | ---------- |
| `src/libvt/parser.py`, `modes.py`, `style.py`, `config.py`, `profiles.py` | VT500 byte parser, CSI subparameters, modes, SGR styles, `Profile` / `Policy` / `Limits`, and host presets |
| `src/libvt/_ucd.py`, `_grid.py`, `screen.py`, `terminal.py` | Unicode 17 width/clustering tables, packed viewport & RLE scrollback rows, `Screen` / `ScreenSet`, `Terminal`, `Snapshot`, and `Formatter` |
| `src/libvt/status.py`, `events.py`, `input.py`, `codec.py` | Rex `OSC 7501` program status store, open `Event` hierarchy, mode-aware input encoders, and cold-path VT sequence explainer |
| `src/libvt/graphics.py`, `contrib/tmux/` | Zero-dependency `SIXEL` / Kitty `APC G` placement tracker and decoupled `tmux` `profile` / `capture` / `window` / `control` modules |
| `src/libvt/aio.py`, `__main__.py`, `exc.py` | `AsyncTerminalStream`, POSIX `open_pty()`, `python -m libvt` CLI (`explain`, `render`, `strip`), and exceptions |
| `src/libvt/testing.py` | Zero-dependency `assert_screen`, `assert_screen_box`, `FlightRecorder` diagnostics, and boxed VT + `SGR` `vt_screen` / `serialize_vt_snapshot` / `format_vt_diff_lines` utilities |
| `src/libvt/pytest_plugin.py` | Import-light `pytest11` plugin (`libvt[pytest]`): `vt_terminal`, `vt_factory`, `vt_recorder`, `vt_parser`, and `vt_pty` |
| `src/libvt/contrib/syrupy.py` | Optional `syrupy` `.ambr` adapter (`libvt[syrupy]`): `VtSnapshotExtension` and conditional `vt_snapshot` `pytest11` hook |
| `src/libvt/contrib/subprocess.py` | Synchronous PTY/ConPTY subprocess driver (`open_terminal`, `run_terminal`, `TerminalProcess`, `VT`, `Capture`, `CompletedTerminal`) |
| `tests/` | Functional, property-fuzz, PTY, CLI, and fixture tests organized by module under test |
| `docs/` | Sphinx/MyST site: `topics/` (concepts), `api/` (autodoc), `project/` (contributing, releasing, ADRs `0001`–`0010`) |
| `scripts/` | Unicode table generator (`generate_ucd.py`) and VT throughput benchmarks (`bench_vt.py`, `benchmark.py`) |
| `README.md` | Executable quickstart — plain `python` and runnable `console` blocks run via `tests/_docs_codeblocks.py` alongside doctests |
| `CHANGES` | The changelog, rendered as a docs page |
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
