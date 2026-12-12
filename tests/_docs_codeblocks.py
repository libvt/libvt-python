"""Collect and execute Markdown code blocks and literalincludes in pytest.

This repo-local helper checks the fences in ``README.md`` and the Markdown pages
that the published ``docs/`` site builds. It lives under ``tests/`` so it ships in
sdists while staying out of built wheels and ``pytest11`` entry points.
"""

from __future__ import annotations

import ast
import contextlib
import doctest
import enum
import importlib.util
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import typing as t
from dataclasses import dataclass

import pytest

if t.TYPE_CHECKING:
    import collections.abc as cabc

    from _pytest._code.code import TerminalRepr

_BACKTICK_OR_TILDE_OPEN_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})([^\r\n]*)$")
_COLON_OPEN_RE = re.compile(r"^([ \t]*)(:{3,})\{([^}\r\n]+)\}([^\r\n]*)$")
_MYST_CODE_DIRECTIVES = frozenset({"{code}", "{code-block}", "{sourcecode}"})
_MYST_OPTION_RE = re.compile(r"^:[a-zA-Z0-9_-]+:(?:\s.*)?$")
_PACKAGE_SPEC_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9._-]+)(?:\[(?P<extras>[A-Za-z0-9._,-]+)\])?"
    r"(?:[<>=!~].*)?$"
)
_INSTALL_PREFIXES = (
    ("uv", "add"),
    ("pip", "install"),
    ("uv", "pip", "install"),
    ("python", "-m", "pip", "install"),
)
_JUST_RECIPES = {
    "bench": "bench *args:",
    "test-implementations": "test-implementations *args:",
    "engine-share": "engine-share:",
}
_CONTRIBUTOR_COMMANDS = frozenset(
    {
        "uv sync --group dev",
        "uv run pytest",
        "uv build",
        "uv run sphinx-build -W -b dirhtml docs docs/_build/dirhtml",
        "python -m http.server --directory docs/_build/dirhtml",
    }
)
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")

PYTHON_LANGUAGES = frozenset({"python", "py", "python3"})
SHELL_LANGUAGES = frozenset(
    {"console", "bash", "sh", "shell", "zsh", "powershell", "cmd"}
)

# Markdown pages that docs/conf.py publishes (its ``include_patterns``).
# Sphinx tests run the generated API and gallery pages after the build.
_LIVE_DOCS = frozenset(
    {
        "docs/index.md",
        "docs/quickstart.md",
        "docs/history.md",
        "docs/migration.md",
        "docs/player.md",
        "docs/topics/*.md",
        "docs/api/*.md",
        "docs/project/*.md",
        "docs/project/adr/00*.md",
        "docs/project/adr/index.md",
        "docs/project/adr/published-frames.md",
        "docs/project/adr/earlier.md",
    }
)
_OPTIONAL_BENCHMARK_DEPS = ("click", "pydantic", "rich", "typer")
_READONLY_BENCHMARK_SUBCOMMANDS = frozenset(
    {"list-commands", "list-commits", "show-config"}
)
_HEAVY_BENCHMARK_SUBCOMMANDS = frozenset({"run", "compare"})
_READONLY_SCRIPTS = frozenset({"scripts/bench_vt.py"})
_RECURSION_ENV_VAR = "LIBVT_DOCS_CODEBLOCK_ACTIVE"
_REPO_RELATIVE_HINTS = ("examples/", "docs/", "tests/", "scripts/")


class ConsoleKind(enum.Enum):
    """Classification for a Markdown console or shell code block."""

    RUN = "run"
    NON_RUNNABLE = "non-runnable"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True, slots=True)
class MarkdownBlock:
    """One fenced block parsed from a Markdown or MyST document.

    Attributes
    ----------
    path : pathlib.Path
        Absolute path of the source Markdown file.
    rel_path : str
        Repository-relative POSIX path of the source Markdown file.
    index : int
        Zero-based fence index within the source file.
    start_line : int
        One-based line number of the opening fence.
    content_line : int
        One-based line number of the first line inside the fence.
    language : str
        Normalized lowercase language or directive name.
    info : str
        Full fence info string after the fence delimiter.
    body : str
        Dedented block contents without the opening or closing fences.
    has_doctest_prompts : bool
        ``True`` when the block is a doctest session starting with ``>>>``.
    """

    path: pathlib.Path
    rel_path: str
    index: int
    start_line: int
    content_line: int
    language: str
    info: str
    body: str
    has_doctest_prompts: bool


@dataclass(frozen=True, slots=True)
class ConsoleCommand:
    """One logical ``$`` command and optional expected output lines.

    Attributes
    ----------
    command : str
        Logical shell command after joining trailing backslash continuations.
    expected_output : tuple[str, ...]
        Non-prompt lines immediately following the command in the block.
    """

    command: str
    expected_output: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ConsoleClassification:
    """Explicit classification result for a console block.

    Attributes
    ----------
    kind : ConsoleKind
        Whether the block runs, is explicitly non-runnable, or is unclassified.
    category : str
        Short category label (e.g. ``package-install``, ``python-script``).
    reason : str
        Human-readable explanation surfaced in test reports and errors.
    """

    kind: ConsoleKind
    category: str
    reason: str


@dataclass(frozen=True, slots=True)
class _ProcessResult:
    """UTF-8 decoded result from a sandboxed subprocess call."""

    returncode: int
    stdout: str
    stderr: str


class CodeBlockError(AssertionError):
    """Failure raised when a documented code block fails verification."""


def is_checked_markdown(file_path: pathlib.Path, repo_root: pathlib.Path) -> bool:
    """Return ``True`` when *file_path* is ``README.md`` or a published docs page."""
    try:
        rel = file_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return False
    if rel == "README.md" or rel in _LIVE_DOCS:
        return True
    path = pathlib.PurePosixPath("/") / rel
    return any(path.match("/" + pattern) for pattern in _LIVE_DOCS if "*" in pattern)


def _strip_doctest_hide(match: re.Match[str]) -> str:
    """Remove ``+HIDE`` from a ``# doctest: ...`` directive, keeping other flags."""
    flags = [
        flag
        for flag in re.split(r"[\s,]+", match.group(1).strip())
        if flag and flag != "+HIDE"
    ]
    if not flags:
        return ""
    return f" # doctest: {', '.join(flags)}"


def _is_pure_doctest(body: str) -> bool:
    """Return ``True`` when *body* is purely a doctest session, not plain Python."""
    try:
        ast.parse(body)
    except SyntaxError:
        pass
    else:
        return False
    normalized = re.sub(
        r"[ \t]*#[ \t]*doctest:[ \t]*([^\n]+)",
        _strip_doctest_hide,
        body,
    )
    try:
        parts = doctest.DocTestParser().parse(normalized)
    except ValueError:
        return False
    has_example = False
    for part in parts:
        if isinstance(part, doctest.Example):
            has_example = True
        elif part.strip():
            return False
    return has_example


def _strip_myst_options(lines: list[str]) -> tuple[list[str], int]:
    """Strip leading MyST ``:key: value`` option lines from a code directive."""
    idx = 0
    while idx < len(lines) and _MYST_OPTION_RE.match(lines[idx].strip()):
        idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return lines[idx:], idx


_COLON_CODE_DIRECTIVES = frozenset(
    {"code", "code-block", "sourcecode", "literalinclude"}
)


def _parse_opening_fence(
    line: str,
) -> tuple[str, str, int, str] | None:
    """Parse a CommonMark backtick/tilde fence or MyST ``:::`` code directive.

    Returns ``(indent, fence_char, fence_len, info)`` or ``None``.
    """
    colon = _COLON_OPEN_RE.match(line)
    if colon is not None:
        indent, fence, directive, arg = (
            colon.group(1),
            colon.group(2),
            colon.group(3).strip(),
            colon.group(4).strip(),
        )
        if directive.lower() not in _COLON_CODE_DIRECTIVES:
            return None
        info = f"{{{directive}}} {arg}".strip()
        return (indent, ":", len(fence), info)

    match = _BACKTICK_OR_TILDE_OPEN_RE.match(line)
    if match is None:
        return None
    indent, fence, raw_info = match.group(1), match.group(2), match.group(3)
    fence_char = fence[0]
    # CommonMark §4.5 forbids backticks in backtick fence info strings.
    if fence_char == "`" and "`" in raw_info:
        return None
    return (indent, fence_char, len(fence), raw_info.strip())


def _normalize_directive_block(
    info: str,
    body_lines: list[str],
    content_line: int,
) -> tuple[str, list[str], int]:
    """Normalize MyST ``{code-block}`` / ``{code}`` / ``{sourcecode}`` blocks."""
    tokens = info.split()
    if not tokens:
        return "", body_lines, content_line
    first = tokens[0].lower()
    if first in _MYST_CODE_DIRECTIVES:
        lang = tokens[1].lower() if len(tokens) > 1 else ""
        stripped, offset = _strip_myst_options(body_lines)
        return lang, stripped, content_line + offset
    return first, body_lines, content_line


def parse_markdown_blocks(
    path: pathlib.Path,
    repo_root: pathlib.Path,
) -> list[MarkdownBlock]:
    """Parse all fenced blocks from *path*, raising on unclosed fences."""
    try:
        rel_path = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel_path = path.name

    lines = path.read_text(encoding="utf-8").splitlines()
    blocks: list[MarkdownBlock] = []
    idx = 0
    block_index = 0
    while idx < len(lines):
        opened = _parse_opening_fence(lines[idx])
        if opened is None:
            idx += 1
            continue
        indent, fence_char, fence_len, info = opened
        # CommonMark §4.5 bounds closing fence indentation to opening indent + 3 spaces.
        max_close_indent = len(indent.expandtabs(4)) + 3
        close_re = re.compile(
            rf"^([ \t]*){re.escape(fence_char)}{{{fence_len},}}[ \t]*$"
        )
        start_line = idx + 1
        content_line = idx + 2
        idx += 1
        body_lines: list[str] = []
        closed = False
        while idx < len(lines):
            close_match = close_re.match(lines[idx])
            if (
                close_match is not None
                and len(close_match.group(1).expandtabs(4)) <= max_close_indent
            ):
                closed = True
                idx += 1
                break
            body_lines.append(lines[idx])
            idx += 1
        if not closed:
            msg = f"Unclosed Markdown fence at {rel_path}:{start_line}"
            raise ValueError(msg)

        # Strip list indentation matching the opening fence.
        stripped_lines = [
            ln[len(indent) :] if indent and ln.startswith(indent) else ln
            for ln in body_lines
        ]
        language, norm_lines, norm_content_line = _normalize_directive_block(
            info,
            stripped_lines,
            content_line,
        )
        body = textwrap.dedent("\n".join(norm_lines))
        has_doctest = language in PYTHON_LANGUAGES and _is_pure_doctest(body)
        blocks.append(
            MarkdownBlock(
                path=path,
                rel_path=rel_path,
                index=block_index,
                start_line=start_line,
                content_line=norm_content_line,
                language=language,
                info=info,
                body=body,
                has_doctest_prompts=has_doctest,
            )
        )
        block_index += 1
    return blocks


def parse_console_commands(body: str) -> list[ConsoleCommand]:
    """Parse ``$``-prefixed commands and expected output lines from a console block."""
    lines = body.splitlines()
    raw_commands: list[tuple[str, list[str]]] = []
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            if raw_commands:
                raw_commands[-1][1].append("")
            idx += 1
            continue
        if not stripped.startswith("$ "):
            if not raw_commands:
                return []
            raw_commands[-1][1].append(lines[idx])
            idx += 1
            continue

        parts = [stripped[2:].rstrip()]
        idx += 1
        while parts[-1].endswith("\\") and idx < len(lines):
            parts[-1] = parts[-1][:-1].rstrip()
            parts.append(lines[idx].strip())
            idx += 1
        logical = " ".join(part for part in parts if part)
        raw_commands.append((logical, []))

    commands: list[ConsoleCommand] = []
    for logical, output_lines in raw_commands:
        while output_lines and not output_lines[-1].strip():
            output_lines.pop()
        commands.append(
            ConsoleCommand(command=logical, expected_output=tuple(output_lines))
        )
    return commands


def _make_sandbox_env(sandbox_dir: pathlib.Path) -> dict[str, str]:
    """Build an isolated subprocess environment rooted in *sandbox_dir*."""
    home_dir = sandbox_dir / "home"
    tmp_dir = sandbox_dir / "tmp"
    cfg_dir = sandbox_dir / "config"
    cache_dir = sandbox_dir / "cache"
    data_dir = sandbox_dir / "data"
    tmux_dir = sandbox_dir / "tmux"
    for directory in (home_dir, tmp_dir, cfg_dir, cache_dir, data_dir, tmux_dir):
        directory.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(cfg_dir)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["XDG_DATA_HOME"] = str(data_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["TMUX_TMPDIR"] = str(tmux_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["COVERAGE_FILE"] = str(sandbox_dir / ".coverage")
    env[_RECURSION_ENV_VAR] = "1"
    env.pop("COVERAGE_PROCESS_START", None)
    env.pop("COV_CORE_SOURCE", None)
    env.pop("PYTEST_ADDOPTS", None)
    return env


def _run_subprocess(
    argv: list[str],
    *,
    cwd: pathlib.Path,
    env: dict[str, str],
    input_bytes: bytes | None = None,
    timeout: float = 60.0,
) -> _ProcessResult:
    """Run *argv* capturing raw bytes and decoding stdout/stderr as UTF-8."""
    if input_bytes is None:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    else:
        completed = subprocess.run(
            argv,
            input=input_bytes,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    return _ProcessResult(
        returncode=completed.returncode,
        stdout=completed.stdout.decode("utf-8", errors="replace"),
        stderr=completed.stderr.decode("utf-8", errors="replace"),
    )


def _safe_sandbox_path(
    sandbox_dir: pathlib.Path,
    raw_path: str,
    location: str,
) -> pathlib.Path:
    """Resolve relative *raw_path* inside *sandbox_dir*, rejecting escapes."""
    candidate = pathlib.Path(raw_path)
    win_candidate = pathlib.PureWindowsPath(raw_path)
    if (
        candidate.is_absolute()
        or candidate.drive
        or candidate.root
        or win_candidate.drive
        or win_candidate.root
        or raw_path.startswith(("/", "\\"))
    ):
        msg = f"{location}: sandbox output path must be relative: {raw_path!r}"
        raise CodeBlockError(msg)
    resolved_root = sandbox_dir.resolve()
    resolved = (resolved_root / candidate).resolve()
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        msg = f"{location}: sandbox output path escapes temporary root: {raw_path!r}"
        raise CodeBlockError(msg)
    return resolved


@contextlib.contextmanager
def _isolated_process_env(
    sandbox_dir: pathlib.Path,
) -> cabc.Generator[pathlib.Path, None, None]:
    """Temporarily point process HOME/TMP/XDG variables and ``tempfile`` at sandbox."""
    sandbox_env = _make_sandbox_env(sandbox_dir)
    tracked_keys = (
        "HOME",
        "USERPROFILE",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "TMUX_TMPDIR",
        _RECURSION_ENV_VAR,
    )
    previous = {key: os.environ.get(key) for key in tracked_keys}
    prev_cwd = pathlib.Path.cwd()
    prev_sys_path = list(sys.path)
    prev_tempdir = tempfile.tempdir
    try:
        for key in tracked_keys:
            os.environ[key] = sandbox_env[key]
        tempfile.tempdir = None
        yield sandbox_dir
    finally:
        os.chdir(prev_cwd)
        sys.path[:] = prev_sys_path
        tempfile.tempdir = prev_tempdir
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _needs_pytest_runner(tree: ast.Module) -> bool:
    """Return ``True`` when *tree* defines uninvoked ``test_*`` or ``class Test*``."""
    test_names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    }
    has_test_class = any(
        isinstance(node, ast.ClassDef)
        and node.name.startswith("Test")
        and any(
            isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
            and member.name.startswith("test_")
            for member in node.body
        )
        for node in tree.body
    )
    if has_test_class:
        return True
    if not test_names:
        return False

    called_at_top: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id in test_names
            ):
                called_at_top.add(child.func.id)
    return bool(test_names - called_at_top)


def _requires_syrupy(tree: ast.Module) -> bool:
    """Return ``True`` when *tree* imports ``syrupy`` or uses ``vt_snapshot``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"syrupy", "libvt.contrib.syrupy"} or (
                    alias.name.startswith(("syrupy.", "libvt.contrib.syrupy."))
                ):
                    return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if (
                mod == "syrupy"
                or mod.startswith(("syrupy.", "libvt.contrib.syrupy"))
                or (
                    mod == "libvt.contrib"
                    and any(alias.name == "syrupy" for alias in node.names)
                )
            ):
                return True
        elif isinstance(node, ast.arg) and node.arg == "vt_snapshot":
            return True
    return False


def _uses_vt_snapshot(tree: ast.Module) -> bool:
    """Return ``True`` when a ``test_*`` callable in *tree* takes ``vt_snapshot``."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name.startswith("test_")
        ):
            all_args = [
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ]
            if any(arg.arg == "vt_snapshot" for arg in all_args):
                return True
    return False


def _syrupy_available(config: pytest.Config | None = None) -> bool:
    """Return ``True`` when ``syrupy`` is installed and active in pytest."""
    if importlib.util.find_spec("syrupy") is None:
        return False
    if config is not None:
        return bool(config.pluginmanager.hasplugin("syrupy"))
    return True


def run_python_codeblock(
    block: MarkdownBlock,
    repo_root: pathlib.Path,
    *,
    pytest_config: pytest.Config | None = None,
) -> None:
    """Compile and execute a plain ``python`` Markdown code block in isolation.

    Parameters
    ----------
    block : MarkdownBlock
        Parsed plain ``python`` fence without leading ``>>>`` doctest prompts.
    repo_root : pathlib.Path
        Repository root directory.
    pytest_config : pytest.Config | None
        Active pytest configuration used to check optional plugin availability.
    """
    filename = f"{block.rel_path}:{block.start_line}"
    if os.environ.get(_RECURSION_ENV_VAR) == "1":
        msg = f"{filename}: recursive documentation code-block invocation"
        raise CodeBlockError(msg)
    if any(ln.lstrip().startswith(">>>") for ln in block.body.splitlines()):
        try:
            ast.parse(block.body, filename=filename)
        except SyntaxError as exc:
            msg = (
                f"Mixed unprompted Python and '>>>' doctest lines at {filename}: {exc}"
            )
            raise CodeBlockError(msg) from exc

    padded = ("\n" * (block.content_line - 1)) + block.body
    tree = ast.parse(padded, filename=filename)
    if not tree.body:
        msg = f"Empty plain python code block at {filename}"
        raise CodeBlockError(msg)

    if _requires_syrupy(tree) and not _syrupy_available(pytest_config):
        pytest.skip(f"{filename}: requires optional syrupy dependency")

    with tempfile.TemporaryDirectory(prefix="libvt-doc-py-") as tmp:
        sandbox_dir = pathlib.Path(tmp).resolve()
        if _needs_pytest_runner(tree):
            test_file = sandbox_dir / "test_doc_example.py"
            test_file.write_text(block.body + "\n", encoding="utf-8")
            ini_file = sandbox_dir / "pytest.ini"
            ini_file.write_text(
                (
                    "[pytest]\n"
                    "asyncio_mode = auto\n"
                    "asyncio_default_fixture_loop_scope = function\n"
                ),
                encoding="utf-8",
            )
            env = _make_sandbox_env(sandbox_dir)
            cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "--tb=short",
                "-c",
                str(ini_file),
                f"--rootdir={sandbox_dir}",
                f"--basetemp={sandbox_dir / 'basetemp'}",
                "-o",
                f"cache_dir={sandbox_dir / 'pytest_cache'}",
                str(test_file),
            ]
            if _uses_vt_snapshot(tree):
                update_cmd = [*cmd[:-1], "--snapshot-update", cmd[-1]]
                updated = _run_subprocess(
                    update_cmd,
                    cwd=sandbox_dir,
                    env=env,
                    timeout=60.0,
                )
                if updated.returncode != 0:
                    msg = (
                        f"Plain python syrupy block failed snapshot update at "
                        f"{filename} (exit {updated.returncode}):\n"
                        f"{updated.stdout}{updated.stderr}"
                    )
                    raise CodeBlockError(msg)
                ambr_files = [
                    p
                    for p in (sandbox_dir / "__snapshots__").glob("*.ambr")
                    if p.stat().st_size > 0
                ]
                if not ambr_files:
                    msg = (
                        f"Plain python syrupy block wrote no .ambr snapshot at "
                        f"{filename}"
                    )
                    raise CodeBlockError(msg)
            result = _run_subprocess(cmd, cwd=sandbox_dir, env=env, timeout=60.0)
            if result.returncode != 0:
                msg = (
                    f"Plain python pytest block failed at {filename} "
                    f"(exit {result.returncode}):\n"
                    f"{result.stdout}{result.stderr}"
                )
                raise CodeBlockError(msg)
            return

        code = compile(tree, filename, "exec")
        namespace: dict[str, object] = {
            "__name__": "__main__",
            "__file__": str(block.path),
        }
        needs_repo_cwd = any(hint in block.body for hint in _REPO_RELATIVE_HINTS)
        run_cwd = repo_root if needs_repo_cwd else sandbox_dir
        with _isolated_process_env(sandbox_dir):
            os.chdir(run_cwd)
            exec(code, namespace, namespace)


def _decode_printf_bytes(format_arg: str, location: str) -> bytes:
    """Decode common POSIX ``printf`` escapes into raw bytes without a shell."""
    out = bytearray()
    idx = 0
    length = len(format_arg)
    simple: dict[str, int] = {
        "a": 0x07,
        "b": 0x08,
        "e": 0x1B,
        "f": 0x0C,
        "n": 0x0A,
        "r": 0x0D,
        "t": 0x09,
        "v": 0x0B,
        "\\": 0x5C,
        '"': 0x22,
        "'": 0x27,
    }
    while idx < length:
        ch = format_arg[idx]
        if ch == "%":
            if idx + 1 < length and format_arg[idx + 1] == "%":
                out.append(ord("%"))
                idx += 2
                continue
            msg = (
                f"{location}: unexpanded printf format specifier in {format_arg!r}; "
                "use '%%' for a literal percent sign"
            )
            raise CodeBlockError(msg)
        if ch != "\\" or idx + 1 >= length:
            out.extend(ch.encode("utf-8"))
            idx += 1
            continue
        nxt = format_arg[idx + 1]
        if nxt in simple:
            out.append(simple[nxt])
            idx += 2
        elif nxt == "x":
            end = idx + 2
            while end < min(length, idx + 4) and format_arg[end] in _HEX_CHARS:
                end += 1
            if end == idx + 2:
                msg = f"{location}: invalid \\x escape in printf string {format_arg!r}"
                raise CodeBlockError(msg)
            out.append(int(format_arg[idx + 2 : end], 16))
            idx = end
        elif nxt in "01234567":
            end = idx + 2
            while end < min(length, idx + 4) and format_arg[end] in "01234567":
                end += 1
            out.append(int(format_arg[idx + 1 : end], 8) & 0xFF)
            idx = end
        else:
            out.extend(format_arg[idx : idx + 2].encode("utf-8"))
            idx += 2
    return bytes(out)


def _split_pipeline(command: str) -> list[list[str]]:
    """Split a shell command on unquoted ``|`` pipe operators, then ``shlex.split``."""
    raw_stages: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in command:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            continue
        if ch == "|" and not in_single and not in_double:
            raw_stages.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    raw_stages.append("".join(buf).strip())
    return [shlex.split(stage, posix=True) for stage in raw_stages]


def _normalize_command(tokens: list[str]) -> list[str]:
    """Recognize both console scripts and ``python -m pytest`` after ``uv run``."""
    if len(tokens) >= 3 and tokens[0] == "uv" and tokens[1] == "run":
        tokens = tokens[2:]
    if tokens[:3] == ["python", "-m", "pytest"]:
        return tokens[2:]
    return tokens


def _known_extras(repo_root: pathlib.Path) -> frozenset[str]:
    """Read declared optional dependency extras from ``pyproject.toml``."""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return frozenset({"pytest", "syrupy"})
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    opt = data.get("project", {}).get("optional-dependencies", {})
    if isinstance(opt, dict) and opt:
        return frozenset(str(key) for key in opt)
    return frozenset({"pytest", "syrupy"})


def _install_specs(tokens: list[str]) -> list[str] | None:
    """Return the package specs of an install command, or ``None`` for others."""
    for prefix in _INSTALL_PREFIXES:
        if len(tokens) > len(prefix) and tuple(tokens[: len(prefix)]) == prefix:
            return [tok for tok in tokens[len(prefix) :] if not tok.startswith("-")]
    return None


def _validate_package_install(
    tokens: list[str],
    location: str,
    repo_root: pathlib.Path,
) -> None:
    """Validate install specs: ``libvt`` from an index or ``.`` from a checkout."""
    specs = _install_specs(tokens)
    if not specs:
        msg = f"{location}: install command specifies no package"
        raise CodeBlockError(msg)
    known = _known_extras(repo_root)
    for spec in specs:
        match = _PACKAGE_SPEC_RE.match(spec)
        if match is None or match.group("name") not in {"libvt", "."}:
            msg = f"{location}: unexpected install package spec {spec!r}"
            raise CodeBlockError(msg)
        extras = match.group("extras")
        if extras is not None:
            unknown = set(extras.split(",")) - known
            if unknown:
                msg = f"{location}: unknown libvt extra(s) {sorted(unknown)}"
                raise CodeBlockError(msg)


def _validate_python_script(path: pathlib.Path, location: str) -> None:
    """Assert that a referenced Python script exists and parses cleanly."""
    if not path.is_file():
        msg = f"{location}: documented script not found: {path}"
        raise CodeBlockError(msg)
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _is_safe_relative_py_path(raw: str, allowed_roots: tuple[str, ...]) -> bool:
    """Return ``True`` when *raw* is a normalized relative ``.py`` path under roots."""
    if not raw or raw.startswith(("/", "\\")) or "\\" in raw:
        return False
    pure = pathlib.PurePosixPath(raw)
    if pure.is_absolute() or ".." in pure.parts or raw != pure.as_posix():
        return False
    if len(pure.parts) < 2 or pure.parts[0] not in allowed_roots:
        return False
    return pure.suffix == ".py"


def _is_safe_pytest_target_command(args: list[str]) -> bool:
    """Return ``True`` when pytest args target explicit non-recursive ``.py`` files."""
    targets: list[str] = []
    idx = 0
    value_flags = {"-k", "-m", "-c", "-o", "--basetemp", "--vt-replay-dir", "--rootdir"}
    while idx < len(args):
        arg = args[idx]
        if arg == "-m":
            if idx + 1 >= len(args) or "documentation" in args[idx + 1]:
                return False
            idx += 2
            continue
        if arg.startswith("-m") and len(arg) > 2:
            if "documentation" in arg[2:]:
                return False
            idx += 1
            continue
        if arg in value_flags:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        targets.append(arg)
        idx += 1
    if not targets:
        return False
    for target in targets:
        file_part = target.split("::", 1)[0]
        if file_part.lower() == "tests/test_docs_codeblocks.py":
            return False
        if not _is_safe_relative_py_path(file_part, ("tests", "examples")):
            return False
    return True


def _classify_single_command(
    cmd: ConsoleCommand,
    block: MarkdownBlock,
) -> ConsoleClassification:
    """Classify one logical command inside a ``console`` block."""
    location = f"{block.rel_path}:{block.start_line}"
    try:
        stages = _split_pipeline(cmd.command)
    except ValueError as exc:
        msg = f"{location}: invalid shell quoting in {cmd.command!r}: {exc}"
        raise CodeBlockError(msg) from exc
    if not stages or any(not stage for stage in stages):
        return ConsoleClassification(
            ConsoleKind.UNCLASSIFIED,
            "unclassified",
            f"empty pipeline stage in {cmd.command!r}",
        )

    # Support two-stage `printf '...' | python -m libvt ...` pipelines.
    if len(stages) == 2:
        lhs, rhs = stages
        rhs_norm = _normalize_command(rhs)
        if (
            len(lhs) == 2
            and lhs[0] == "printf"
            and len(rhs_norm) >= 3
            and rhs_norm[0] == "python"
            and rhs_norm[1] == "-m"
            and rhs_norm[2] == "libvt"
        ):
            return ConsoleClassification(
                ConsoleKind.RUN,
                "cli-pipe",
                "runnable printf | python -m libvt pipeline",
            )
        return ConsoleClassification(
            ConsoleKind.UNCLASSIFIED,
            "unclassified",
            f"unclassified pipeline command {cmd.command!r}",
        )

    if len(stages) > 2:
        return ConsoleClassification(
            ConsoleKind.UNCLASSIFIED,
            "unclassified",
            f"unclassified multi-stage pipeline {cmd.command!r}",
        )

    tokens = stages[0]
    norm = _normalize_command(tokens)

    # 1. Package install snippets (uv add, pip install, from an index or checkout).
    if _install_specs(tokens) is not None:
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "package-install",
            "package installation snippet validated syntactically",
        )

    # 2. Release git commands documented in docs/project/releasing.md only.
    if (
        block.rel_path == "docs/project/releasing.md"
        and tokens[0] == "git"
        and (
            (
                tokens[:2] in (["git", "commit"], ["git", "tag"])
                and "<version>" in cmd.command
            )
            or cmd.command == "git push && git push --tags"
        )
    ):
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "release-git",
            "release git command template (mutates repository/remotes)",
        )

    # 2b. Contributor build, test and serve commands on the project page. A bare
    # ``pytest`` here would re-enter this collector, so it is never run.
    if (
        block.rel_path == "docs/project/index.md"
        and cmd.command in _CONTRIBUTOR_COMMANDS
    ):
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "contributor-workflow",
            "contributor install, test, build and serve command",
        )

    # Running the entire consumer suite would collect this page again.
    if block.rel_path == "docs/topics/integrations.md" and cmd.command == (
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p syrupy "
        "-p libvt.contrib.pytest -p libvt.contrib.syrupy"
    ):
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "contributor-workflow",
            "explicit plugin selection for the reader's suite",
        )

    if tokens in (
        ["python", "companions/gui.py"],
        ["python", "companions/gui.py", "--smoke", "window.png"],
        ["python", "companions/native.py"],
    ):
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "optional-companion",
            "requires a mapped Tk window or a native compiler",
        )
    if tokens in (
        ["python", "companions/mux.py"],
        ["python", "companions/mux.py", "--interactive"],
        ["python", "companions/port.py"],
    ):
        return ConsoleClassification(
            ConsoleKind.RUN, "python-script", "runnable companion"
        )
    if tokens in (
        ["node", "read-screen.mjs"],
        ["node", "companions/port.mjs", "companions/fixtures/streamed-wide-reply.json"],
    ):
        return ConsoleClassification(
            ConsoleKind.RUN, "javascript", "portable companion and example"
        )

    # 3. Optional external native library (LIBGHOSTTY_VT_PATH=... pytest -m ghostty).
    if (
        tokens[0].startswith("LIBGHOSTTY_VT_PATH=")
        and len(tokens) >= 4
        and _normalize_command(tokens[1:])[:1] == ["pytest"]
        and "-m" in tokens
        and "ghostty" in tokens
    ):
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "optional-native-library",
            "requires external compiled libghostty-vt shared library",
        )

    # Avoid invoking a benchmark or recursively launching the engine matrix.
    if len(tokens) == 2 and tokens[0] == "just" and tokens[1] in _JUST_RECIPES:
        return ConsoleClassification(
            ConsoleKind.NON_RUNNABLE,
            "optional-external-tool",
            "benchmark or full test run via the optional just binary",
        )

    # 5. Python commands (`python -m libvt ...`, `examples/...`, `scripts/...`).
    if len(norm) >= 2 and norm[0] == "python":
        if len(norm) >= 3 and norm[1] == "-m" and norm[2] == "libvt":
            return ConsoleClassification(
                ConsoleKind.RUN,
                "cli-module",
                "runnable python -m libvt CLI command",
            )
        script_rel = norm[1]
        if (
            script_rel.lower() == "examples/last_beacon/game.py"
            and "--transcript" not in norm
        ):
            return ConsoleClassification(
                ConsoleKind.NON_RUNNABLE,
                "interactive-tui",
                "interactive TTY game loop (no --transcript flag)",
            )
        if script_rel == "scripts/benchmark.py":
            subcmd = norm[2] if len(norm) >= 3 else ""
            if subcmd in _HEAVY_BENCHMARK_SUBCOMMANDS:
                return ConsoleClassification(
                    ConsoleKind.NON_RUNNABLE,
                    "heavy-git-worktree-benchmark",
                    "multi-commit worktree benchmark runner",
                )
            if subcmd in _READONLY_BENCHMARK_SUBCOMMANDS:
                return ConsoleClassification(
                    ConsoleKind.RUN,
                    "python-script",
                    f"runnable benchmark inspection command ({subcmd})",
                )
            return ConsoleClassification(
                ConsoleKind.UNCLASSIFIED,
                "unclassified",
                f"unclassified benchmark.py subcommand at {location}: {cmd.command!r}",
            )
        if _is_safe_relative_py_path(script_rel, ("examples",)) or (
            script_rel in _READONLY_SCRIPTS
        ):
            return ConsoleClassification(
                ConsoleKind.RUN,
                "python-script",
                f"runnable documented script {script_rel}",
            )

    # 6. Explicit non-recursive pytest invocations (`tests/...` or `examples/...`).
    if norm[0] == "pytest" and _is_safe_pytest_target_command(norm[1:]):
        return ConsoleClassification(
            ConsoleKind.RUN,
            "pytest-command",
            "runnable pytest invocation",
        )

    return ConsoleClassification(
        ConsoleKind.UNCLASSIFIED,
        "unclassified",
        f"unclassified console command at {location}: {cmd.command!r}",
    )


def classify_console_block(
    block: MarkdownBlock,
) -> tuple[list[ConsoleCommand], list[ConsoleClassification]]:
    """Parse and classify every command in a ``console`` or shell fence."""
    location = f"{block.rel_path}:{block.start_line}"
    if block.language != "console":
        return [], [
            ConsoleClassification(
                ConsoleKind.UNCLASSIFIED,
                "unsupported-shell-language",
                f"shell fence at {location} uses unsupported language "
                f"{block.language!r}; use 'console' with '$ ' prompts",
            )
        ]

    commands = parse_console_commands(block.body)
    if not commands:
        return [], [
            ConsoleClassification(
                ConsoleKind.UNCLASSIFIED,
                "empty-console-block",
                f"console fence at {location} contains no '$ ' commands",
            )
        ]

    classifications = [_classify_single_command(cmd, block) for cmd in commands]
    return commands, classifications


def _assert_expected_output(
    expected: tuple[str, ...],
    actual_stdout: str,
    location: str,
    command: str,
) -> None:
    """Assert that *actual_stdout* matches documented non-prompt output lines."""
    if not expected:
        return
    exp_lines = [line.rstrip() for line in expected]
    act_lines = [line.rstrip() for line in actual_stdout.splitlines()]
    while act_lines and not act_lines[-1]:
        act_lines.pop()
    if act_lines != exp_lines:
        msg = (
            f"Console output mismatch at {location} for {command!r}.\n"
            f"Expected:\n{chr(10).join(exp_lines)}\n"
            f"Actual:\n{chr(10).join(act_lines)}"
        )
        raise CodeBlockError(msg)


def _rewrite_pytest_args(
    args: list[str],
    sandbox_dir: pathlib.Path,
    location: str,
) -> tuple[list[str], pathlib.Path | None, bool]:
    """Rewrite relative pytest output paths into *sandbox_dir*."""
    rewritten: list[str] = [
        "-o",
        f"cache_dir={sandbox_dir / 'pytest_cache'}",
    ]
    replay_dir: pathlib.Path | None = None
    has_basetemp = False
    is_replay_demo = False
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg.split("::", 1)[0].lower() == "examples/replay_prompt.py":
            is_replay_demo = True
            rewritten.append(arg)
            idx += 1
        elif arg == "--basetemp" and idx + 1 < len(args):
            has_basetemp = True
            target = _safe_sandbox_path(sandbox_dir, args[idx + 1], location)
            rewritten.extend(["--basetemp", str(target)])
            idx += 2
        elif arg.startswith("--basetemp="):
            has_basetemp = True
            target = _safe_sandbox_path(
                sandbox_dir,
                arg.split("=", 1)[1],
                location,
            )
            rewritten.append(f"--basetemp={target}")
            idx += 1
        elif arg.startswith("--vt-replay-dir="):
            replay_dir = _safe_sandbox_path(
                sandbox_dir,
                arg.split("=", 1)[1],
                location,
            )
            rewritten.append(f"--vt-replay-dir={replay_dir}")
            idx += 1
        elif arg == "--vt-replay-dir" and idx + 1 < len(args):
            replay_dir = _safe_sandbox_path(sandbox_dir, args[idx + 1], location)
            rewritten.extend(["--vt-replay-dir", str(replay_dir)])
            idx += 2
        else:
            rewritten.append(arg)
            idx += 1
    if not has_basetemp:
        rewritten.append(f"--basetemp={sandbox_dir / 'basetemp'}")
    return rewritten, replay_dir, is_replay_demo


def _run_non_runnable_checks(
    cmd: ConsoleCommand,
    classification: ConsoleClassification,
    block: MarkdownBlock,
    repo_root: pathlib.Path,
) -> None:
    """Run static contract checks on explicitly non-runnable console commands."""
    location = f"{block.rel_path}:{block.start_line}"
    if cmd.expected_output:
        msg = (
            f"{location}: non-runnable command {cmd.command!r} carries unexpected "
            f"trailing lines: {cmd.expected_output!r}"
        )
        raise CodeBlockError(msg)
    tokens = _split_pipeline(cmd.command)[0]
    if classification.category == "package-install":
        _validate_package_install(tokens, location, repo_root)
    elif classification.category in {
        "interactive-tui",
        "optional-companion",
        "heavy-git-worktree-benchmark",
    }:
        norm = _normalize_command(tokens)
        script_rel = norm[1]
        if script_rel.startswith("scripts/") and not (repo_root / "scripts").is_dir():
            pytest.skip(f"{location}: repository scripts/ directory required")
        _validate_python_script(repo_root / script_rel, location)
    elif classification.category == "optional-external-tool":
        justfile = repo_root / "justfile"
        if not justfile.is_file() and not (repo_root / ".git").exists():
            pytest.skip(f"{location}: repository justfile required")
        recipe = _JUST_RECIPES[tokens[1]]
        if (
            not justfile.is_file()
            or recipe not in justfile.read_text("utf-8").splitlines()
        ):
            msg = f"{location}: {cmd.command!r} recipe missing from justfile"
            raise CodeBlockError(msg)
    elif classification.category == "optional-native-library":
        pyproject = tomllib.loads(
            (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        )
        markers = pyproject["tool"]["pytest"]["ini_options"]["markers"]
        if not any(str(m).startswith("ghostty:") for m in markers):
            msg = f"{location}: pytest marker 'ghostty' missing from pyproject.toml"
            raise CodeBlockError(msg)
        if not (repo_root / "tests" / "test_differential_ghostty.py").is_file():
            msg = f"{location}: tests/test_differential_ghostty.py is missing"
            raise CodeBlockError(msg)


def _wants_json_format(script_args: list[str]) -> bool:
    """Return ``True`` when the final ``--format`` flag requests ``json``."""
    selected: str | None = None
    idx = 0
    while idx < len(script_args):
        arg = script_args[idx]
        if arg.startswith("--format="):
            selected = arg.split("=", 1)[1]
            idx += 1
        elif arg == "--format" and idx + 1 < len(script_args):
            selected = script_args[idx + 1]
            idx += 2
        else:
            idx += 1
    return selected == "json"


def _rewrite_record_args(
    script_args: list[str],
    sandbox_dir: pathlib.Path,
    location: str,
) -> tuple[list[str], pathlib.Path | None]:
    """Validate and rewrite ``--record`` output paths into *sandbox_dir* before run."""
    rewritten: list[str] = []
    record_path: pathlib.Path | None = None
    idx = 0
    while idx < len(script_args):
        arg = script_args[idx]
        if arg == "--record":
            if idx + 1 >= len(script_args):
                msg = f"{location}: --record flag requires an output path"
                raise CodeBlockError(msg)
            record_path = _safe_sandbox_path(
                sandbox_dir,
                script_args[idx + 1],
                location,
            )
            rewritten.extend(["--record", str(record_path)])
            idx += 2
        elif arg.startswith("--record="):
            raw = arg.split("=", 1)[1]
            record_path = _safe_sandbox_path(sandbox_dir, raw, location)
            rewritten.append(f"--record={record_path}")
            idx += 1
        else:
            rewritten.append(arg)
            idx += 1
    return rewritten, record_path


def _run_cli_pipe_command(
    cmd: ConsoleCommand,
    stages: list[list[str]],
    sandbox_dir: pathlib.Path,
    env: dict[str, str],
    location: str,
) -> None:
    """Execute a ``printf ... | python -m libvt ...`` console pipeline."""
    stdin_bytes = _decode_printf_bytes(stages[0][1], location)
    rhs_norm = _normalize_command(stages[1])
    result = _run_subprocess(
        [sys.executable, *rhs_norm[1:]],
        cwd=sandbox_dir,
        env=env,
        input_bytes=stdin_bytes,
        timeout=30.0,
    )
    if result.returncode != 0:
        msg = (
            f"Console command failed at {location}: {cmd.command!r} "
            f"(exit {result.returncode})\n{result.stdout}{result.stderr}"
        )
        raise CodeBlockError(msg)
    _assert_expected_output(cmd.expected_output, result.stdout, location, cmd.command)


def _run_cli_module_command(
    cmd: ConsoleCommand,
    norm: list[str],
    sandbox_dir: pathlib.Path,
    env: dict[str, str],
    location: str,
) -> None:
    """Execute a standalone ``python -m libvt ...`` console command."""
    if norm[3:] == ["replay", "PATH"]:
        # The preceding failing test emits a recording with a generated name.
        recordings = list(sandbox_dir.rglob("*.vtr"))
        if len(recordings) != 1:
            msg = f"{location}: expected one recording for replay"
            raise CodeBlockError(msg)
        norm = [*norm[:-1], str(recordings[0])]
    result = _run_subprocess(
        [sys.executable, *norm[1:]],
        cwd=sandbox_dir,
        env=env,
        timeout=30.0,
    )
    if result.returncode != 0:
        msg = (
            f"Console CLI failed at {location}: {cmd.command!r} "
            f"(exit {result.returncode})\n{result.stdout}{result.stderr}"
        )
        raise CodeBlockError(msg)
    _assert_expected_output(cmd.expected_output, result.stdout, location, cmd.command)


def _run_python_script_command(
    cmd: ConsoleCommand,
    norm: list[str],
    repo_root: pathlib.Path,
    sandbox_dir: pathlib.Path,
    env: dict[str, str],
    location: str,
) -> None:
    """Execute a documented Python script from the source distribution."""
    script_rel = norm[1]
    if script_rel.startswith("scripts/") and not (repo_root / "scripts").is_dir():
        pytest.skip(f"{location}: repository scripts/ directory required")
    script_path = (repo_root / script_rel).resolve()
    if not script_path.is_relative_to(repo_root.resolve()):
        msg = f"{location}: documented script escapes repository root: {script_rel!r}"
        raise CodeBlockError(msg)
    _validate_python_script(script_path, location)
    script_args = norm[2:]
    record_file: pathlib.Path | None = None

    script_key = script_rel.lower()
    if script_key == "companions/mux.py" and os.name != "posix":
        pytest.skip(f"{location}: requires POSIX PTY")
    if script_key == "companions/port.py" and shutil.which("node") is None:
        pytest.skip(f"{location}: requires Node.js")
    if script_key == "examples/tmux_screens.py":
        if os.name != "posix" or shutil.which("tmux") is None:
            pytest.skip(f"{location}: requires POSIX tmux")
    elif script_key == "examples/last_beacon/tour.py":
        script_args, record_file = _rewrite_record_args(
            script_args,
            sandbox_dir,
            location,
        )
        if "--replay" not in script_args and os.name != "posix":
            pytest.skip(f"{location}: requires POSIX PTY")
        if "--replay" in script_args and "beacon.json" in script_args:
            beacon = sandbox_dir / "beacon.json"
            if not beacon.exists():
                shutil.copyfile(
                    repo_root / "examples/last_beacon/walkthrough.json",
                    beacon,
                )
    elif script_key == "scripts/benchmark.py":
        if "list-commits" in script_args and not (repo_root / ".git").exists():
            pytest.skip(f"{location}: git checkout required for list-commits")
        missing = [
            dep
            for dep in _OPTIONAL_BENCHMARK_DEPS
            if importlib.util.find_spec(dep) is None
        ]
        if missing:
            pytest.skip(f"{location}: requires optional benchmark deps {missing}")

    run_cwd = repo_root if script_key == "scripts/benchmark.py" else sandbox_dir
    result = _run_subprocess(
        [sys.executable, str(script_path), *script_args],
        cwd=run_cwd,
        env=env,
        input_bytes=(
            b"left\nx\nright\ny\nquit\n"
            if script_key == "companions/mux.py" and "--interactive" in script_args
            else None
        ),
        timeout=60.0,
    )
    if result.returncode != 0:
        msg = (
            f"Documented script failed at {location}: {cmd.command!r} "
            f"(exit {result.returncode})\n{result.stdout}{result.stderr}"
        )
        raise CodeBlockError(msg)
    if script_key == "scripts/bench_vt.py" and _wants_json_format(script_args):
        json.loads(result.stdout)
    if record_file is not None and not record_file.is_file():
        msg = f"{location}: expected recording {record_file.name}"
        raise CodeBlockError(msg)
    _assert_expected_output(cmd.expected_output, result.stdout, location, cmd.command)


def _run_pytest_command(
    cmd: ConsoleCommand,
    norm: list[str],
    repo_root: pathlib.Path,
    sandbox_dir: pathlib.Path,
    env: dict[str, str],
    location: str,
) -> None:
    """Execute a documented ``pytest`` command against explicit non-recursive paths."""
    pytest_args = norm[1:]
    if any(
        arg.split("::", 1)[0].lower() == "tests/test_fzf_cookbook.py"
        for arg in pytest_args
    ) and (os.name != "posix" or shutil.which("fzf") is None):
        pytest.skip(f"{location}: requires POSIX fzf")
    rewritten, replay_dir, is_replay_demo = _rewrite_pytest_args(
        pytest_args,
        sandbox_dir,
        location,
    )
    result = _run_subprocess(
        [sys.executable, "-m", "pytest", *rewritten],
        cwd=repo_root,
        env=env,
        timeout=90.0,
    )
    if is_replay_demo:
        if result.returncode != 1:
            msg = (
                f"{location}: expected replay demo to fail with exit 1, "
                f"got {result.returncode}\n{result.stdout}{result.stderr}"
            )
            raise CodeBlockError(msg)
        if replay_dir is None or not replay_dir.is_dir():
            msg = f"{location}: replay demo produced no replay directory"
            raise CodeBlockError(msg)
        artifacts = sorted(replay_dir.rglob("*.vtr"))
        if not artifacts:
            msg = f"{location}: replay demo produced no recording"
            raise CodeBlockError(msg)
        replay = _run_subprocess(
            [sys.executable, "-m", "libvt", "replay", str(artifacts[0])],
            cwd=sandbox_dir,
            env=env,
            timeout=30.0,
        )
        if replay.returncode != 0:
            msg = (
                f"{location}: python -m libvt replay failed "
                f"(exit {replay.returncode})\n{replay.stdout}{replay.stderr}"
            )
            raise CodeBlockError(msg)
        _assert_expected_output(
            cmd.expected_output, result.stdout, location, cmd.command
        )
        return

    if result.returncode != 0:
        msg = (
            f"Documented pytest command failed at {location}: "
            f"{cmd.command!r} (exit {result.returncode})\n"
            f"{result.stdout}{result.stderr}"
        )
        raise CodeBlockError(msg)
    _assert_expected_output(cmd.expected_output, result.stdout, location, cmd.command)


def run_console_codeblock(block: MarkdownBlock, repo_root: pathlib.Path) -> None:
    """Validate and execute all runnable commands in a Markdown console block."""
    location = f"{block.rel_path}:{block.start_line}"
    if os.environ.get(_RECURSION_ENV_VAR) == "1":
        msg = f"{location}: recursive documentation code-block invocation"
        raise CodeBlockError(msg)

    commands, classifications = classify_console_block(block)
    unclassified = [
        item.reason for item in classifications if item.kind is ConsoleKind.UNCLASSIFIED
    ]
    if unclassified:
        msg = f"Unclassified console block at {location}: " + "; ".join(unclassified)
        raise CodeBlockError(msg)

    # The tmux example creates a Unix socket two directories under the sandbox.
    root = tempfile.gettempdir()
    if (
        os.name == "posix"
        and len(os.fsencode(root)) > 60
        and pathlib.Path("/tmp").is_dir()
    ):
        root = "/tmp"
    with tempfile.TemporaryDirectory(prefix="vt-doc-", dir=root) as tmp:
        sandbox_dir = pathlib.Path(tmp).resolve()
        env = _make_sandbox_env(sandbox_dir)
        for cmd, classification in zip(commands, classifications, strict=True):
            if classification.kind is ConsoleKind.NON_RUNNABLE:
                _run_non_runnable_checks(cmd, classification, block, repo_root)
                continue

            stages = _split_pipeline(cmd.command)
            if classification.category == "cli-pipe":
                _run_cli_pipe_command(cmd, stages, sandbox_dir, env, location)
                continue

            tokens = stages[0]
            norm = _normalize_command(tokens)
            if classification.category == "javascript":
                node = shutil.which("node")
                if node is None:
                    pytest.skip(f"{location}: requires Node.js")
                cwd = (
                    repo_root / "companions"
                    if norm[1] == "read-screen.mjs"
                    else repo_root
                )
                result = _run_subprocess([node, *norm[1:]], cwd=cwd, env=env)
                if result.returncode:
                    msg = f"{location}: {result.stderr}"
                    raise CodeBlockError(msg)
                _assert_expected_output(
                    cmd.expected_output, result.stdout, location, cmd.command
                )
            elif classification.category == "cli-module":
                _run_cli_module_command(cmd, norm, sandbox_dir, env, location)
            elif classification.category == "python-script":
                _run_python_script_command(
                    cmd, norm, repo_root, sandbox_dir, env, location
                )
            elif classification.category == "pytest-command":
                _run_pytest_command(cmd, norm, repo_root, sandbox_dir, env, location)


def run_literalinclude_check(block: MarkdownBlock, repo_root: pathlib.Path) -> None:
    """Verify a MyST ``{literalinclude}`` directive target and slice markers."""
    location = f"{block.rel_path}:{block.start_line}"
    parts = block.info.split(None, 1)
    if len(parts) != 2 or not parts[1].strip():
        msg = f"{location}: literalinclude directive is missing a target path"
        raise CodeBlockError(msg)
    raw_target = parts[1].strip()
    if raw_target.startswith("/"):
        # Sphinx resolves leading '/' relative to docs/ srcdir.
        target = (repo_root / "docs" / raw_target.lstrip("/")).resolve()
    else:
        target = (block.path.parent / raw_target).resolve()
    if not target.is_relative_to(repo_root.resolve()) or not target.is_file():
        msg = f"{location}: literalinclude target not found: {raw_target}"
        raise CodeBlockError(msg)

    options: dict[str, str] = {}
    for line in block.body.splitlines():
        opt = re.match(r"^:([a-z-]+):\s*(.*)$", line.strip())
        if opt is not None:
            options[opt.group(1)] = opt.group(2).strip()

    text = target.read_text(encoding="utf-8")
    if options.get("language") == "python" or target.suffix == ".py":
        ast.parse(text, filename=str(target))

    lines = text.splitlines()
    start_idx = 0
    if "start-at" in options:
        needle = options["start-at"]
        matches = [i for i, ln in enumerate(lines) if needle in ln]
        if not matches:
            msg = f"{location}: :start-at: {needle!r} not found in {target.name}"
            raise CodeBlockError(msg)
        start_idx = matches[0]
    elif "start-after" in options:
        needle = options["start-after"]
        matches = [i for i, ln in enumerate(lines) if needle in ln]
        if not matches:
            msg = f"{location}: :start-after: {needle!r} not found in {target.name}"
            raise CodeBlockError(msg)
        start_idx = matches[0] + 1

    end_idx = len(lines)
    if "end-before" in options:
        needle = options["end-before"]
        matches = [i for i in range(start_idx, len(lines)) if needle in lines[i]]
        if not matches:
            msg = (
                f"{location}: :end-before: {needle!r} not found after start "
                f"in {target.name}"
            )
            raise CodeBlockError(msg)
        end_idx = matches[0]
    elif "end-at" in options:
        needle = options["end-at"]
        matches = [i for i in range(start_idx, len(lines)) if needle in lines[i]]
        if not matches:
            msg = (
                f"{location}: :end-at: {needle!r} not found after start "
                f"in {target.name}"
            )
            raise CodeBlockError(msg)
        end_idx = matches[0] + 1

    if end_idx <= start_idx:
        msg = f"{location}: literalinclude slice is empty in {target.name}"
        raise CodeBlockError(msg)


class _MarkdownCodeBlockItem(pytest.Item):
    """Pytest item representing one Markdown code block or literalinclude."""

    def __init__(
        self,
        *,
        name: str,
        parent: pytest.Collector,
        block: MarkdownBlock,
        repo_root: pathlib.Path,
        runner: cabc.Callable[[MarkdownBlock, pathlib.Path], None],
        **kwargs: t.Any,  # pytest Node cooperative constructor forwards dynamic kwargs
    ) -> None:
        super().__init__(name=name, parent=parent, **kwargs)
        self._block = block
        self._repo_root = repo_root
        self._runner = runner
        self.add_marker(pytest.mark.documentation)

    def runtest(self) -> None:
        """Execute the configured documentation block validator."""
        self._runner(self._block, self._repo_root)

    def repr_failure(
        self,
        excinfo: pytest.ExceptionInfo[BaseException],
        style: t.Literal["long", "short", "line", "no", "native", "value", "auto"]
        | None = None,
    ) -> str | TerminalRepr:
        """Render ``CodeBlockError`` messages cleanly without pytest internals."""
        if isinstance(excinfo.value, CodeBlockError):
            return str(excinfo.value)
        return super().repr_failure(excinfo, style=style)

    def reportinfo(self) -> tuple[os.PathLike[str] | str, int | None, str]:
        """Return Markdown source path, zero-based line, and item label."""
        return (
            self._block.path,
            self._block.start_line - 1,
            f"{self._block.rel_path}:{self._block.start_line} [{self.name}]",
        )


class MarkdownCodeBlocksFile(pytest.File):
    """Pytest file collector for plain Python, console, and literalinclude blocks."""

    def __init__(
        self,
        *,
        path: pathlib.Path,
        parent: pytest.Collector,
        repo_root: pathlib.Path,
        **kwargs: t.Any,  # pytest Node cooperative constructor forwards dynamic kwargs
    ) -> None:
        super().__init__(path=path, parent=parent, **kwargs)
        self._repo_root = repo_root

    def _run_python_block(self, block: MarkdownBlock, repo_root: pathlib.Path) -> None:
        run_python_codeblock(block, repo_root, pytest_config=self.config)

    def collect(self) -> cabc.Iterable[pytest.Item]:
        """Yield pytest items for plain Python, shell, and literalinclude blocks."""
        for block in parse_markdown_blocks(self.path, self._repo_root):
            if block.language in PYTHON_LANGUAGES and not block.has_doctest_prompts:
                yield _MarkdownCodeBlockItem.from_parent(
                    self,
                    name=f"python[L{block.start_line}]",
                    block=block,
                    repo_root=self._repo_root,
                    runner=self._run_python_block,
                )
            elif block.language in SHELL_LANGUAGES:
                yield _MarkdownCodeBlockItem.from_parent(
                    self,
                    name=f"{block.language}[L{block.start_line}]",
                    block=block,
                    repo_root=self._repo_root,
                    runner=run_console_codeblock,
                )
            elif block.language == "{literalinclude}":
                yield _MarkdownCodeBlockItem.from_parent(
                    self,
                    name=f"literalinclude[L{block.start_line}]",
                    block=block,
                    repo_root=self._repo_root,
                    runner=run_literalinclude_check,
                )


def collect_markdown_codeblocks(
    file_path: pathlib.Path,
    parent: pytest.Collector,
    *,
    repo_root: pathlib.Path | None = None,
) -> MarkdownCodeBlocksFile | None:
    """Return a :class:`MarkdownCodeBlocksFile` collector for checked Markdown files."""
    root = repo_root if repo_root is not None else pathlib.Path(parent.config.rootpath)
    if not is_checked_markdown(file_path, root):
        return None
    return MarkdownCodeBlocksFile.from_parent(
        parent,
        path=file_path,
        repo_root=root,
    )
