# Contributing

Thanks for looking. Bug reports with a minimal byte-stream reproduction,
and notes on where the documentation misled you, are the most useful
things right now.

How this project writes prose — `README.md`, `CHANGES`, release notes,
commit messages, docstrings, and source comments — is set out separately
in [WRITING.md](WRITING.md). Read that before changing any of it. The
constraints every change is held to, and the map of what is where, are
in [AGENTS.md](../AGENTS.md).

## Getting set up

Install [git] and [uv].

```console
$ git clone https://github.com/libvt/libvt-python.git
```

```console
$ cd libvt-python
```

```console
$ uv sync --all-groups
```

This project uses Python 3.12+, [uv] for dependency management, [ruff]
for linting and formatting, [ty] for static type checking, and [pytest]
for testing (with [pytest-watcher] for continuous runs).

[git]: https://git-scm.com/
[uv]: https://github.com/astral-sh/uv
[ruff]: https://github.com/astral-sh/ruff
[ty]: https://github.com/astral-sh/ty
[pytest]: https://docs.pytest.org/
[pytest-watcher]: https://github.com/olzhasar/pytest-watcher

## The gates

Format:

```console
$ uv run ruff format .
```

Lint:

```console
$ uv run ruff check . --fix --show-fixes
```

Type-check:

```console
$ uv run ty check
```

Check the Python 3.12 Windows target separately.

```console
$ uv run ty check --python-version 3.12 --python-platform win32
```

Check the documented imports against a wheel in a fresh environment.
This runs strict mypy and Pyright plus ty. It needs `npx` for Pyright.

```console
$ uv run python -m tests.public_imports
```

Test:

```console
$ uv run pytest
```

The default run skips `slow` tests. Run `uv run pytest -m slow` to build the
site and distribution archives and exercise plugins in fresh pytest sessions.
The coverage job runs both sets with `uv run pytest -m ""`.

Run `uv run pytest -m documentation` for the Markdown examples in `README.md`
and `docs/`. Run `uv run pytest -m slow tests/test_docs_doctest.py` for
the Sphinx doctests in the guides and API reference.
The rules for executable blocks and explicit classification of non-runnable
commands are in [WRITING.md](WRITING.md#documented-examples-that-run).

Use the [test bite gate](../REVIEW.md#4-test-bite) to prove a regression
fails for the reason it claims to catch. For bug fixes and behavioral
changes, verify new or updated `pytest` regressions fail inside the real
owner call when modified production files are restored to `<base>` and
newly added production files are removed temporarily:

```console
$ : "${BITE_TEST:?set BITE_TEST to the regression test}" && \
  wt=$(mktemp -d) && \
  git worktree add --quiet --detach "$wt" HEAD && \
  ( cd "$wt" && \
    base=${BITE_BASE:-origin/master} && \
    git diff --name-only --no-renames "$base" HEAD | \
    grep -E '\.py$' | \
    grep -Ev '(^|/)tests?/|(^|/)conftest\.py$|(^|/)test_[^/]*\.py$|_test\.py$' \
      > bite.files && \
    git restore --source="$base" --worktree \
      --pathspec-from-file=bite.files && \
    { uv run pytest -rf "$BITE_TEST" 2>&1 | tee bite.log; \
      grep -E '^FAILED ' bite.log | \
        grep -F -- "$BITE_TEST" | \
        grep -Ev 'ImportError|ModuleNotFoundError'; } ); \
  bite=$?; \
  git worktree remove --force "$wt"; \
  test "$bite" -eq 0
```

This runs in a disposable `git worktree` at `HEAD`, so the checkout and any
uncommitted edit stay untouched; commit the change first. Set `BITE_TEST` to a
pytest node id such as `tests/test_x.py::test_name`. `BITE_BASE` defaults to
`origin/master`; set it to the pre-fix commit when the defect was introduced
earlier in the same pull request. The command succeeds only when the runner
reports that test as failed, and it prints the failure line. A missing runner,
a build error or an import error prints no such line, so it is not a bite.
Check that the printed failure is the assertion that describes the defect.

### Clean-room provenance

Apply the [clean-room review gate](../REVIEW.md#clean-room-provenance)
before consulting external source or fixtures.

### Code style

Standard library imports are namespace imports —
`import pathlib`, not `from pathlib import Path` — except
`dataclasses`, which may use `from dataclasses import dataclass, field`
for the decorator syntax. Third-party packages may use `from X import Y`
freely. For `typing`, `import typing as t` and access members via the
namespace (`t.NamedTuple`, `t.TypeAlias`, …). Every file starts with
`from __future__ import annotations`; ruff's isort `required-imports`
enforces it.

Docstring conventions, including the NumPy style all public functions
and methods use, are in [WRITING.md](WRITING.md#docstrings).

## Tests

The core test suite runs in pure Python with no external binaries
required. `libvt`'s own pytest plugin (`src/libvt/contrib/pytest.py`)
exposes `vt_`-prefixed fixtures (`vt_terminal`, `vt_factory`,
`vt_parser`) with lazy imports inside fixture bodies so test collection
stays free of startup overhead.

Write tests as standalone functions, not `class TestFoo:` groupings —
descriptive function names and file organization carry the structure
instead. Prefer real `Terminal` and `Parser` instances over
`monkeypatch` and `MagicMock`; elsewhere, prefer `tmp_path`
(`pathlib.Path`) over `tempfile`.

Run the suite continuously during development:

```console
$ uv run ptw .
```

### The native engine

When bundled platform wheels are installed, or when `./native/libvt-native` is
built into the checkout environment, the engine tests run without further
setup. Automatic activation loads `libvt._vtengine` (or standalone
`libvt_native._vtengine`); in test runs, `LIBVT_NATIVE_ENGINE` is a
test-suite-only override for pointing the test harness at a built `_vtengine`
shared object. Without an engine they skip, each with the reason
`no native engine installed`.

`tests/test_implementation_contract.py` replays a stream corpus under
`LIBVT_IMPLEMENTATION=python` and `native` in two fresh interpreters, once per
read schedule (whole, 1, 2, 7, 64 and 4,096 bytes, seeded random sizes, and a
fixture's own split). It compares published metadata, cells and replies
through EOF, with and without a recording. Unrecorded streams that
start with text must exercise the engine. The default suite skips this
replay. Run it once without `xdist` to avoid repeating the corpus.
The checkpoint comparison uses the same streams. It saves at cuts inside
controls and held redraws, then restores each writer's files under both
implementations.

```console
$ uv sync --frozen
$ uv pip install --no-deps --reinstall ./native/libvt-native
$ uv run --no-sync pytest -m slow tests/test_implementation_contract.py tests/test_checkpoint_format.py
```

To exercise style table rollover and long-lived frames separately, run

```console
$ uv run --no-sync pytest -m slow tests/test_native_engine.py
```

To build a standalone platform wheel that bundles `libvt._vtengine` directly, run

```console
$ LIBVT_BUILD_NATIVE=1 uv build --wheel
```

Run the default suite under `python`, `auto` and `native`, and list every
test that skipped for lack of an engine:

```console
$ just test-implementations
```

Print the engine's share of each read schedule:

```console
$ just engine-share
```

Point `LIBVT_PYTHON` at another interpreter, for example one with a locally
built engine, to run either recipe against it.

## Documentation

Build once:

```console
$ just build-docs
```

Serve with live reload while editing (default: http://localhost:8024):

```console
$ just start-docs
```

`just build-docs` is also how a broken cross-reference or MyST role
surfaces — the doctests do not catch it. Nothing under `docs/_build/`
is hand-edited; it is the build's own output and is not tracked. The
prose voice, cross-reference conventions, and doctest rules for pages
under `docs/` are in [WRITING.md](WRITING.md).

## Releasing

Never create tags. Never push tags. The owner handles tagging and tag
pushes, because a tag triggers the publish workflow. See
[Release commits](WRITING.md#release-commits).

`libvt` is pre-1.0 (currently in `0.0.x` pre-alpha): `0.0.x` updates and `0.x`
minor version bumps may include breaking API changes, so downstream projects
should specify a compatibility range such as `libvt>=0.0.1a13,<0.1` (and
`>=0.x,<0.y` from `0.1.0` onward) rather than leaving an unbounded range, or
lock an exact version (`libvt==0.0.1a13`) in lockfiles.

1. Add the release's entries to `CHANGES`, following
   [The changelog](WRITING.md#the-changelog).
2. Bump the version in `pyproject.toml`, `src/libvt/__init__.py`, and
   `native/libvt-native/pyproject.toml` — none is derived from the others.
3. Commit as `Tag v<version>` (see
   [Release commits](WRITING.md#release-commits)).
4. The owner tags (`git tag v<version>`) and pushes the tag. CI then
   builds and publishes to PyPI via OIDC trusted publishing —
   there is no manual upload step.

## Posture

`REVIEW.md` opens with this repository's posture. It tells a reviewer
how to treat a compatibility shim, meaning code kept only so an older
caller keeps working:

- `experimental`: the public interface can still change between
  releases. Repair a wrong boundary at its owner and update callers in
  the same change. A shim is residue unless a named consumer needs it
  and its removal condition is recorded.
- `stable`: users depend on the released interface. A breaking change
  ships with a shim or a deprecation path, a changelog entry and
  migration notes. A shim stays until its removal condition is met.
- `private`: the repository has no outside consumers. Change every
  caller in the same pull request and keep no shim.

## Pull requests

Use [REVIEW.md](../REVIEW.md) for design and pull request review.

One subject per pull request. Unrelated cleanup found along the way
belongs in its own commit, and usually in its own pull request.

Discuss a substantial change via an issue or ADR before making it.

Update the docs when a change touches the public interface.

Commit format is in [WRITING.md](WRITING.md#commits).

## Decorum

- Participants will be tolerant of opposing views.
- Participants must ensure that their language and actions are free of
  personal attacks and disparaging personal remarks.
- When interpreting the words and actions of others, participants
  should always assume good intentions.
- Behaviour which can be reasonably considered harassment will not be
  tolerated.

Based on [Ruby's Community Conduct Guideline](https://www.ruby-lang.org/en/conduct/).

## Security

Please do not open a public issue for a vulnerability. Report it
privately via
[GitHub Security Advisories](https://github.com/libvt/libvt-python/security/advisories/new).
