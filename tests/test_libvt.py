"""Package smoke, PEP 562 lazy-root, import-hygiene, and docstring tests."""

from __future__ import annotations

import ast
import dataclasses
import doctest
import importlib
import importlib.metadata
import importlib.util
import inspect
import pathlib
import pkgutil
import re
import subprocess
import sys
import tomllib

import pytest

import libvt
from libvt import __about__
from libvt._ucd import UNICODE_VERSION, display_width, sanitize_terminal_text
from libvt.style import AnsiColor

_EXPECTED_ROOT_ALL = {
    "Appearance",
    "Cell",
    "Event",
    "LibVtError",
    "Limits",
    "Policy",
    "Profile",
    "ProtocolError",
    "Screen",
    "Snapshot",
    "Style",
    "Terminal",
    "__version__",
    "render",
    "strip",
}


def test_package_metadata_and_pep562_root_exports() -> None:
    """``libvt`` exposes the 15-symbol quickstart surface lazily via PEP 562."""
    assert __about__.__title__ == "libvt"
    assert __about__.__package_name__ == "libvt"
    assert __about__.__license__ == "MIT"
    assert libvt.__version__.startswith("0.0.")
    assert set(libvt.__all__) == _EXPECTED_ROOT_ALL
    assert set(dir(libvt)) >= _EXPECTED_ROOT_ALL
    for name in _EXPECTED_ROOT_ALL:
        val = getattr(libvt, name)
        assert val is not None
        if name != "__version__":
            exp_mod, _ = libvt._LAZY_EXPORTS[name]
            assert val.__module__ == exp_mod
            assert val.__module__ != "libvt"
    missing_attr = "AnsiColor"
    with pytest.raises(AttributeError, match="has no attribute 'AnsiColor'"):
        getattr(libvt, missing_attr)

    # AST-verify if t.TYPE_CHECKING imports in libvt/__init__.py match _LAZY_EXPORTS.
    init_src = pathlib.Path(libvt.__file__).read_text(encoding="utf-8")
    tree = ast.parse(init_src)
    tc_exports: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.If):
            for stmt in node.body:
                if isinstance(stmt, ast.ImportFrom) and stmt.module is not None:
                    for alias in stmt.names:
                        tc_exports[alias.asname or alias.name] = (
                            stmt.module,
                            alias.name,
                        )
    assert tc_exports == libvt._LAZY_EXPORTS
    assert set(tc_exports) | {"__version__"} == set(libvt.__all__)


def test_import_libvt_and_pytest_plugin_leave_subsystems_unloaded() -> None:
    """Fresh ``import libvt`` and ``pytest11`` entry points stay cold."""
    root_script = (
        "import sys, libvt; "
        "loaded = {m for m in sys.modules if m == 'libvt' or m.startswith('libvt.')}; "
        "assert loaded == {'libvt', 'libvt.__about__'}, sorted(loaded); "
        "ext = {'asyncio', 'pty', 'termios', 'pytest', 'syrupy'} & sys.modules.keys(); "
        "assert not ext, sorted(ext); "
        "assert 'Terminal' not in vars(libvt); "
        "term_cls = libvt.Terminal; "
        "assert 'Terminal' in vars(libvt); "
        "assert vars(libvt)['Terminal'] is term_cls; "
        "req = {'libvt.terminal', 'libvt.parser', 'libvt.screen', "
        "'libvt.format', 'libvt.input', 'libvt._ucd'}; "
        "assert req <= sys.modules.keys(), sorted(req - sys.modules.keys()); "
        "leaked = {'asyncio', 'pty', 'termios', 'pytest', 'syrupy'} "
        "& sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    render_script = (
        "import sys, libvt; "
        "assert 'render' not in vars(libvt); "
        "assert 'libvt.terminal' not in sys.modules; "
        "assert 'libvt.format' not in sys.modules; "
        "fn = libvt.render; "
        "assert vars(libvt)['render'] is fn; "
        "assert {'libvt.terminal', 'libvt.format'} <= sys.modules.keys(); "
        "leaked = {'asyncio', 'pty', 'termios', 'pytest', 'syrupy'} "
        "& sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    strip_script = (
        "import sys, libvt; "
        "assert 'strip' not in vars(libvt); "
        "assert 'libvt.terminal' not in sys.modules; "
        "assert 'libvt.format' not in sys.modules; "
        "fn = libvt.strip; "
        "assert vars(libvt)['strip'] is fn; "
        "assert {'libvt.terminal', 'libvt.format'} <= sys.modules.keys(); "
        "leaked = {'asyncio', 'pty', 'termios', 'pytest', 'syrupy'} "
        "& sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    snapshot_script = (
        "import sys, libvt; "
        "assert 'Snapshot' not in vars(libvt); "
        "cls = libvt.Snapshot; "
        "assert vars(libvt)['Snapshot'] is cls; "
        "req = {'libvt.snapshot', 'libvt.format', 'libvt.views', "
        "'libvt._grid', 'libvt._ucd'}; "
        "assert req <= sys.modules.keys(), sorted(req - sys.modules.keys()); "
        "forbidden = {'libvt.screen', 'libvt.input', 'libvt.terminal', "
        "'libvt.parser', 'asyncio', 'pty', 'termios', 'pytest', 'syrupy'}; "
        "leaked = forbidden & sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    screen_script = (
        "import sys, libvt; "
        "assert 'Screen' not in vars(libvt); "
        "cls = libvt.Screen; "
        "assert vars(libvt)['Screen'] is cls; "
        "req = {'libvt.screen', 'libvt.views', 'libvt.snapshot', "
        "'libvt.format', 'libvt.input', 'libvt._grid', 'libvt._ucd'}; "
        "assert req <= sys.modules.keys(), sorted(req - sys.modules.keys()); "
        "forbidden = {'libvt.terminal', 'libvt.parser', 'asyncio', "
        "'pty', 'termios', 'pytest', 'syrupy'}; "
        "leaked = forbidden & sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    plugin_script = (
        "import sys, libvt.pytest_plugin; "
        "loaded = {m for m in sys.modules if m == 'libvt' or m.startswith('libvt.')}; "
        "assert loaded == {'libvt', 'libvt.__about__', 'libvt.pytest_plugin'}, "
        "sorted(loaded); "
        "ext = {'asyncio', 'pty', 'termios', 'syrupy'} & sys.modules.keys(); "
        "assert not ext, sorted(ext)"
    )
    syrupy_contrib_script = (
        "import sys, libvt.contrib.syrupy; "
        "loaded = {m for m in sys.modules if m == 'libvt' or m.startswith('libvt.')}; "
        "assert loaded == {'libvt', 'libvt.__about__', "
        "'libvt.contrib', 'libvt.contrib.syrupy'}, sorted(loaded); "
        "ext = {'asyncio', 'pty', 'termios', 'pytest', 'syrupy'} & sys.modules.keys(); "
        "assert not ext, sorted(ext)"
    )
    pytest11_entry_points_script = (
        "import importlib.metadata, sys; "
        "eps = importlib.metadata.distribution('libvt')"
        ".entry_points.select(group='pytest11'); "
        "assert sorted(ep.name for ep in eps) == ['libvt', 'libvt_syrupy'], "
        "[ep.name for ep in eps]; "
        "[ep.load() for ep in eps]; "
        "loaded = {m for m in sys.modules if m == 'libvt' or m.startswith('libvt.')}; "
        "assert loaded == {'libvt', 'libvt.__about__', 'libvt.pytest_plugin', "
        "'libvt.contrib', 'libvt.contrib.syrupy'}, sorted(loaded); "
        "forbidden = {'libvt.terminal', 'libvt.screen', 'libvt.parser', "
        "'libvt._ucd', 'libvt.testing', 'asyncio', 'pty', 'termios', 'syrupy'}; "
        "leaked = forbidden & sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    aio_script = (
        "import sys, libvt.aio; "
        "assert {'asyncio', 'libvt.terminal'} <= sys.modules.keys(); "
        "forbidden = {'pty', 'termios', 'pytest', 'syrupy'}; "
        "leaked = forbidden & sys.modules.keys(); "
        "assert not leaked, sorted(leaked)"
    )
    for label, snippet in (
        ("root", root_script),
        ("render", render_script),
        ("strip", strip_script),
        ("snapshot", snapshot_script),
        ("screen", screen_script),
        ("pytest_plugin", plugin_script),
        ("contrib.syrupy", syrupy_contrib_script),
        ("pytest11_entry_points", pytest11_entry_points_script),
        ("aio", aio_script),
    ):
        proc = subprocess.run(
            (sys.executable, "-c", snippet),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{label}: {proc.stderr}"


def test_top_level_render_strip_and_unicode_helpers() -> None:
    """Top-level helpers render and strip; ``_ucd`` measures terminal text."""
    rendered = libvt.render(b"\x1b[1;32mok\x1b[0m\r\ndone", rows=4, cols=10)
    assert rendered == "ok\ndone"

    term = libvt.Terminal(rows=4, cols=10)
    term.feed(b"\x1b[1;32mok\x1b[0m\r\ndone")
    assert term[0, 0].style.fg == AnsiColor.GREEN

    assert libvt.strip(b"\x1b[31mred\x1b[0m green") == "red green"
    assert UNICODE_VERSION >= "15.0.0"
    assert display_width("日本") == 4
    assert display_width("🧑‍🌾") == 2
    assert sanitize_terminal_text("safe\u202eevil\x07") == "safe\\u202eevil\\x07"


def test_public_dataclass_attributes_documented() -> None:
    """Every public dataclass documents all public fields under ``Attributes``."""
    missing: list[str] = []
    for modinfo in pkgutil.walk_packages(libvt.__path__, "libvt."):
        if any(part.startswith("_") for part in modinfo.name.split(".")):
            continue
        mod = importlib.import_module(modinfo.name)
        for cls_name, cls_obj in inspect.getmembers(mod, inspect.isclass):
            if cls_obj.__module__ != modinfo.name or cls_name.startswith("_"):
                continue
            if not dataclasses.is_dataclass(cls_obj):
                continue
            doc = inspect.getdoc(cls_obj) or ""
            for fld in dataclasses.fields(cls_obj):
                if fld.name.startswith("_"):
                    continue
                if not re.search(rf"^\s*{re.escape(fld.name)}\s*:", doc, re.MULTILINE):
                    missing.append(f"{modinfo.name}.{cls_name}.{fld.name}")
    assert missing == []


def test_contrib_tmux_decoupling_and_core_isolation() -> None:
    """Core never imports ``contrib``, and ``contrib.tmux`` submodules stay isolated."""
    core_script = (
        "import importlib, pkgutil, sys, libvt; "
        "mods = [m.name for m in pkgutil.iter_modules(libvt.__path__, 'libvt.') "
        "if not m.name.startswith(('libvt._', 'libvt.contrib'))]; "
        "[importlib.import_module(m) for m in mods]; "
        "leaked = [k for k in sys.modules if k.startswith('libvt.contrib')]; "
        "assert not leaked, leaked"
    )
    profile_script = (
        "import sys; from libvt.contrib.tmux import tmux_profile; "
        "assert tmux_profile.__module__ == 'libvt.contrib.tmux.profile'; "
        "assert 'libvt.terminal' not in sys.modules; "
        "assert 'libvt._ucd' not in sys.modules; "
        "assert 'libvt.contrib.tmux.capture' not in sys.modules; "
        "assert 'libvt.contrib.tmux.control' not in sys.modules"
    )
    control_script = (
        "import sys; from libvt.contrib.tmux import unescape_tmux_control_output; "
        "assert unescape_tmux_control_output.__module__ == "
        "'libvt.contrib.tmux.control'; "
        "assert 'libvt.terminal' not in sys.modules; "
        "assert 'libvt._ucd' not in sys.modules; "
        "assert 'libvt.contrib.tmux.profile' not in sys.modules; "
        "assert 'libvt.contrib.tmux.capture' not in sys.modules"
    )
    capture_script = (
        "import sys; from libvt.contrib.tmux import decode_tmux_capture; "
        "assert decode_tmux_capture.__module__ == 'libvt.contrib.tmux.capture'; "
        "assert 'libvt.contrib.tmux.profile' in sys.modules; "
        "assert 'libvt.contrib.tmux.control' not in sys.modules"
    )
    attr_err_script = (
        "import libvt.contrib.tmux as tm; "
        "assert 'tmux_profile' in dir(tm); "
        "missing = 'no_such_tmux_symbol'; "
        "ok = False\n"
        "try:\n"
        "    getattr(tm, missing)\n"
        "except AttributeError:\n"
        "    ok = True\n"
        "assert ok"
    )
    for snippet in (
        core_script,
        profile_script,
        control_script,
        capture_script,
        attr_err_script,
    ):
        proc = subprocess.run(
            (sys.executable, "-c", snippet),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    import libvt.contrib.tmux as tmux_pkg

    assert tmux_pkg.__file__ is not None
    tm_tree = ast.parse(pathlib.Path(tmux_pkg.__file__).read_text(encoding="utf-8"))
    tm_tc: dict[str, tuple[str, str]] = {}
    for node in tm_tree.body:
        if isinstance(node, ast.If):
            for stmt in node.body:
                if isinstance(stmt, ast.ImportFrom) and stmt.module is not None:
                    for alias in stmt.names:
                        tm_tc[alias.asname or alias.name] = (stmt.module, alias.name)
    assert tm_tc == tmux_pkg._LAZY_EXPORTS
    assert set(tm_tc) == set(tmux_pkg.__all__)


def test_cross_platform_classifiers_and_ci_workflows() -> None:
    """Dist metadata, ``pyproject.toml``, and CI declare Linux, macOS, and Windows."""
    expected_os = {
        "Operating System :: POSIX",
        "Operating System :: MacOS :: MacOS X",
        "Operating System :: Microsoft :: Windows",
    }
    dist_classifiers = set(
        importlib.metadata.metadata("libvt").get_all("Classifier") or [],
    )
    assert expected_os <= dist_classifiers

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    pyproject_path = repo_root / "pyproject.toml"
    if pyproject_path.is_file():
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        assert expected_os <= set(data["project"]["classifiers"])

    if (repo_root / ".github").is_dir():
        tests_wf = repo_root / ".github" / "workflows" / "tests.yml"
        docs_wf = repo_root / ".github" / "workflows" / "docs.yml"
        assert tests_wf.is_file()
        assert docs_wf.is_file()
        tests_txt = tests_wf.read_text(encoding="utf-8")
        docs_txt = docs_wf.read_text(encoding="utf-8")
        assert "macos-latest" in tests_txt
        assert "windows-latest" in tests_txt
        assert '--paths "/*"' in docs_txt


def test_markdown_python_fences_carry_doctest_prompts() -> None:
    """Every ``python`` fence in ``README.md`` and ``docs/`` executes as a doctest."""
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    md_files = [repo_root / "README.md", *sorted((repo_root / "docs").rglob("*.md"))]
    unprompted: list[str] = []
    for path in md_files:
        if "_build" in path.parts or path.name in ("AGENTS.md", "CLAUDE.md"):
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        idx = 0
        while idx < len(lines):
            match = re.match(r"^([`~]{3,})python\s*$", lines[idx])
            if match is None:
                idx += 1
                continue
            delim = match.group(1)
            start_line = idx + 1
            idx += 1
            body: list[str] = []
            while idx < len(lines) and not re.match(
                rf"^{re.escape(delim)}\s*$", lines[idx]
            ):
                body.append(lines[idx])
                idx += 1
            if not any(ln.lstrip().startswith(">>>") for ln in body):
                rel = path.relative_to(repo_root).as_posix()
                unprompted.append(f"{rel}:{start_line}")
            idx += 1
    assert unprompted == []


def test_documented_examples_include_explicit_imports(
    request: pytest.FixtureRequest,
) -> None:
    """Blocks in ``README.md``, ``quickstart``, and topic/API pages carry imports."""
    from libvt.parser import Parser

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    pages = (
        "README.md",
        "docs/quickstart.md",
        "docs/topics/snapshots.md",
        "docs/topics/testing.md",
        "docs/api/testing.md",
        "docs/api/pytest_plugin.md",
        "docs/api/contrib/syrupy.md",
    )
    has_syrupy = importlib.util.find_spec(
        "syrupy"
    ) is not None and request.config.pluginmanager.hasplugin("syrupy")
    flags = doctest.ELLIPSIS | doctest.NORMALIZE_WHITESPACE
    fence_re = re.compile(r"(?m)^([`~]{3,})python\s*\n(.*?)\n\1\s*$", re.DOTALL)

    for rel in pages:
        path = repo_root / rel
        assert path.is_file(), rel
        text = path.read_text(encoding="utf-8")
        for idx, match in enumerate(fence_re.finditer(text)):
            code = re.sub(r"\s*#\s*doctest:\s*\+HIDE\b", "", match.group(2))
            if "syrupy" in code and not has_syrupy:
                continue
            globs: dict[str, object] = {}
            if "vt_factory" in code and rel != "README.md":
                globs["vt_factory"] = libvt.Terminal
            if "vt_parser" in code:
                globs["vt_parser"] = Parser()
            if "vt_snapshot" in code and has_syrupy:
                globs["vt_snapshot"] = request.getfixturevalue("vt_snapshot")
            dt = doctest.DocTestParser().get_doctest(
                code, globs, f"{rel}[{idx}]", str(path), 1
            )
            res = doctest.DocTestRunner(optionflags=flags).run(dt, clear_globs=False)
            assert res.failed == 0, f"{rel}[{idx}] failed without implicit imports"
            assert res.attempted >= 1


def test_core_split_has_no_screen_to_terminal_cycle_and_keeps_reexports() -> None:
    """``screen``/``views``/``snapshot``/``format`` never import ``libvt.terminal``."""
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    checked = (
        "src/libvt/screen.py",
        "src/libvt/views.py",
        "src/libvt/_reflow.py",
        "src/libvt/snapshot.py",
        "src/libvt/format.py",
        "src/libvt/_util.py",
    )
    for rel in checked:
        tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("libvt.terminal"), rel
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("libvt.terminal"), rel

    isolation_script = (
        "import sys; "
        "from libvt.screen import Screen; "
        "from libvt.format import OutputFormat; "
        "s = Screen(rows=2, cols=8); "
        "s.put_text(0, 0, 'ok'); "
        "snap = s.snapshot(); "
        "s.blit(snap); "
        "assert snap.format(OutputFormat.PLAIN) == 'ok'; "
        "assert 'libvt.terminal' not in sys.modules; "
        "assert 'libvt.parser' not in sys.modules; "
        "assert 'libvt.graphics' not in sys.modules"
    )
    proc = subprocess.run(
        (sys.executable, "-c", isolation_script),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    import libvt._util as util_mod
    import libvt.format as fmt_mod
    import libvt.recorder as rec_mod
    import libvt.screen as screen_mod
    import libvt.snapshot as snap_mod
    import libvt.terminal as term_mod
    import libvt.views as views_mod

    for name in (
        "BLANK_CELL",
        "Cell",
        "Cursor",
        "CursorShape",
        "RegionView",
        "RowRun",
        "RowView",
        "ScrollRegion",
        "format_rows_text",
        "slice_grid",
    ):
        assert getattr(screen_mod, name) is getattr(views_mod, name)
    for name in (
        "ResyncReason",
        "ScreenDelta",
        "Snapshot",
        "SnapshotDict",
        "SyncToken",
        "SyncView",
    ):
        assert getattr(term_mod, name) is getattr(snap_mod, name)
    for name in ("Formatter", "OutputFormat"):
        assert getattr(term_mod, name) is getattr(fmt_mod, name)
    assert term_mod.FlightRecorder is rec_mod.FlightRecorder
    assert term_mod.TerminalRecorder is rec_mod.TerminalRecorder
    assert callable(util_mod._byte_view)
    assert callable(util_mod._parse_ascii_uint)
    assert callable(util_mod._parse_ascii_int)


def test_every_public_module_has_api_doc_page() -> None:
    """Every public module and package has its own API reference page."""
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    src_root = repo_root / "src" / "libvt"
    api_root = repo_root / "docs" / "api"

    missing: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root)
        parts = rel.parts
        if any(p.startswith("_") and p != "__init__.py" for p in parts):
            continue
        if parts == ("__init__.py",):
            expected = api_root / "libvt.md"
        elif parts[-1] == "__init__.py":
            expected = api_root.joinpath(*parts[:-1], "index.md")
        else:
            expected = api_root.joinpath(*parts[:-1], f"{path.stem}.md")
        if not expected.is_file():
            missing.append(
                f"{path.relative_to(repo_root)} -> {expected.relative_to(repo_root)}"
            )
    assert missing == []

    for aio_page in ("index.md", "core.md", "stream.md", "pty.md"):
        assert (api_root / "aio" / aio_page).is_file(), f"docs/api/aio/{aio_page}"
