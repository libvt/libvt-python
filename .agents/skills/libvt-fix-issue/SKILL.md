---
name: libvt-fix-issue
description: "Use when fixing a libvt bug or PR in its owning VT layer after sibling-API audit, with red-first pytest tests and zero bolted-on hacks."
allowed-tools: ["Bash", "Read", "Grep", "Glob", "Edit", "Write", "AskUserQuestion"]
argument-hint: "<issue-number or root-cause spec> [--no-commit]"
---

# Fix a `libvt` Issue at the Root (`libvt-fix-issue`)

Implement a verified `libvt` fix in the layer that owns the invariant, backed
by sibling-API inspection, terminal-spec and reference-emulator evidence,
red-then-green tests, and full quality gates.

<invocation-arguments>
$ARGUMENTS
</invocation-arguments>

## Step 1: Verify preconditions and study the root cause

1. Read `AGENTS.md`, `REVIEW.md`, `.github/CONTRIBUTING.md`,
   `.github/WRITING.md`, `docs/project/public-api.md`,
   `docs/project/adr/0001-clean-room-provenance-and-license-firewall.md`, and
   `../libvt-study-issue/references/layer-boundaries-and-sources.md`.
2. Check git state before editing:

   ```console
   $ git status -sb
   ```

   Stop if unrelated tracked files are dirty unless the user explicitly asked
   to work in that tree.
3. If `libvt-study-issue` has not yet run in this session for the target issue,
   run Steps 1–4 of `../libvt-study-issue/SKILL.md` first (verifying permissive
   `LICENSE` files before reading any `${STUDY_DIR:-$HOME/study}` repo and
   never touching `GPL`/`LGPL`/`AGPL`/`MPL` sources).
4. If the study finds the bug report asks for a wrong-layer heuristic (for
   example, mutating `Screen` slots for `testing.py`, faking post-scrub reflow,
   or scraping `.ambr` strings in `libvt.testing`) or requires changing a
   flawed pre-1.0 public API, confirm the root design with the user via
   `AskUserQuestion` (or print the options and stop when `AskUserQuestion` is
   unavailable).

## Step 2: Prove the regression test fails first

Write the focused regression test in the owning test module
(`tests/test_screen.py`, `tests/test_terminal.py`, `tests/test_aio.py`,
`tests/test_testing.py`, or `tests/test_syrupy.py`) before editing
`src/libvt/`, and run it to observe the expected failure:

```console
$ uv run pytest <test-file> -k <test-name>
```

A test that passes before `src/libvt/` changes is not testing the bug
(`AGENTS.md`); tighten it until it fails for the exact root reason.

## Step 3: Implement the minimal invariant at the owning layer

Apply the smallest coherent fix in `src/libvt/`:

- Keep lower layers (`_ucd`, `parser`, `codec`, `_grid`, `screen`, `terminal`)
  free of any state, slot, or branch serving `testing` or `contrib.syrupy`.
- Keep `libvt.testing` free of `syrupy`/`pytest` imports and `.ambr` container
  syntax; put `.ambr`-specific container logic in `libvt.contrib.syrupy`.
- Delete superseded helpers, shims, and stale comments in the same change.
- Follow `AGENTS.md` typing discipline: narrow types precisely without `Any`
  shortcuts, casts, or blanket suppressions.
- Add or update `CHANGES` only for user-visible public API, CLI, configuration,
  or output changes, following `.github/WRITING.md` (`### Breaking changes`,
  `### What's new`, or `### Fixes`, PR number `(#NN)` once known, and autodoc
  roles only on documented public symbols).

## Step 4: Self-prosecute the diff against `REVIEW.md`

Inspect the full diff before running final gates:

```console
$ git diff
```

Verify every item against `REVIEW.md`:

- Every new field on `Screen`, `Snapshot`, or `Terminal` has at least one
  non-test runtime consumer in `src/libvt/`.
- Sibling surfaces (`Screen` vs `Snapshot` vs `RegionView`, `Formatter` modes,
  primary vs alternate screen) stay symmetric.
- No post-render whitespace/scrollback guessing, `PathLike` URI expansion, or
  `.ambr` regex scraping entered `src/libvt/testing.py`.
- Comments pass the three-gate test (`Loss`, `Elite`, `Upkeep` in
  `.github/WRITING.md`): one or two lines stating the invariant, zero narration
  of rejected attempts.

## Step 5: Run all `libvt` verification gates

Run formatting, lint, multi-version + Windows type checks, full pytest +
doctests, and strict Sphinx build:

```console
$ uv run ruff format --check . && uv run ruff check .
```

```console
$ uv run ty check --python-version 3.12 && \
    uv run ty check --python-version 3.13 && \
    uv run ty check --python-version 3.14 && \
    uv run ty check --python-version 3.15 && \
    uv run ty check --platform win32
```

```console
$ uv run pytest -m ""
```

```console
$ just -f docs/justfile sphinxopts="-W --keep-going" html
```

If `--no-commit` was passed or the user prohibited commits, stop here without
staging, committing, or pushing. Otherwise commit on a topic branch in
`libvt`'s `Scope(type[detail]): Subject` format (`<=50` chars, `why:` / `what:`
body) and never push unless asked.

## Output shape

Reply with:

1. One summary sentence naming the issue, owning module, and commit or
   `--no-commit` working-tree status.
2. `## Root invariant`: 1–3 bullets stating what changed at the owning layer
   and which wrong-layer shortcuts were avoided.
3. `## Spec and reference alignment`: bullets citing the ECMA-48/DEC clause and
   permissive `${STUDY_DIR:-$HOME/study}` source files matched.
4. `## Verification`: exit status of the red-first test, `ruff`, `ty`
   (`3.12`–`3.15` + `win32`), `pytest`, and `sphinx -W`.

A stopped run (dirty tree, quarantined source requested, or layer-mismatch
awaiting user choice) outputs one sentence naming the blocker and what the user
must decide, with no sections.
