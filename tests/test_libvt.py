"""Check what the package publishes: exports, helpers, docs pages and builds."""

from __future__ import annotations

import ast
import contextlib
import email.parser
import importlib
import importlib.metadata
import importlib.util
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import types
import zipfile

import pytest

import libvt
from docs._ext.vt_reference_catalog import MODULES
from libvt.style import AnsiColor
from tests._docs_codeblocks import parse_markdown_blocks

_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _hinted_exports(module: types.ModuleType) -> dict[str, str]:
    """Map each name imported under the type-checking block to its source module."""
    assert module.__file__ is not None
    source = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    return {
        alias.asname or alias.name: stmt.module
        for node in ast.parse(source).body
        if isinstance(node, ast.If)
        for stmt in node.body
        if isinstance(stmt, ast.ImportFrom) and stmt.module is not None
        for alias in stmt.names
    }


def test_lazy_exports_match_their_type_hints() -> None:
    """The root package loads each name on first use and hints the same names."""
    assert libvt.__version__ == importlib.metadata.version("libvt")
    assert libvt.__version__.startswith("0.0.")
    assert _hinted_exports(libvt) == libvt._exports
    assert set(libvt.__all__) == {*libvt._exports, "__version__"}
    for name, owner in libvt._exports.items():
        assert getattr(libvt, name).__module__ == f"libvt.{owner}"
    for submodule in ("aio", "backends", "errors", "events", "input", "testing"):
        assert getattr(libvt, submodule).__name__ == f"libvt.{submodule}"
    with pytest.raises(AttributeError):
        libvt.AnsiColor  # noqa: B018 - the color enum lives in libvt.style

    tmux = importlib.import_module("libvt.contrib.tmux")
    assert all(hasattr(tmux, name) for name in tmux.__all__)
    assert not hasattr(tmux, "no_such_tmux_symbol")


def test_render_and_strip_discard_styles() -> None:
    """Top-level helpers keep the visible rows and drop the rendition."""
    assert libvt.render(b"\x1b[1;32mok\x1b[0m\r\ndone", rows=4, cols=10) == "ok\ndone"

    term = libvt.Terminal(rows=4, cols=10)
    term.feed(b"\x1b[1;32mok\x1b[0m\r\ndone")
    assert term.frame.grid[0][0].style.fg == AnsiColor.GREEN

    assert libvt.strip(b"\x1b[31mred\x1b[0m green") == "red green"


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


def _public_modules() -> set[str]:
    """Name every module under ``src/libvt`` that has no underscore-prefixed part."""
    source = _ROOT / "src"
    names = set()
    for path in (source / "libvt").rglob("*.py"):
        parts = path.relative_to(source).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if not any(part.startswith("_") for part in parts):
            names.add(".".join(parts))
    return names


def _declared_modules() -> set[str]:
    """Collect modules the reference catalog or a hand-written page declares."""
    declared = {f"libvt.{name}" for name in MODULES}
    directive = re.compile(r"\{py:module\}\s+(libvt[\w.]*)")
    for page in (_ROOT / "docs" / "api").glob("*.md"):
        declared.update(directive.findall(page.read_text(encoding="utf-8")))
    return declared


def test_every_public_module_has_an_api_page() -> None:
    """Every public module has a page included in the Sphinx build."""
    assert _public_modules() <= _declared_modules()


def test_testing_exports_the_documented_helpers() -> None:
    """Strict clients can import the reference names through libvt.testing."""
    names = set(" ".join(MODULES["testing"].sections.values()).split())
    exports = set(getattr(libvt.testing, "__all__", ()))
    assert names <= exports
    assert all(hasattr(libvt.testing, name) for name in exports)


def _build(kind: str, project: pathlib.Path, out_dir: pathlib.Path) -> pathlib.Path:
    """Build one ``wheel`` or ``sdist`` of ``project`` with Hatchling."""
    backend = pytest.importorskip("hatchling.build")
    out_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.chdir(project):
        name = getattr(backend, f"build_{kind}")(str(out_dir))
    return out_dir / name


def _is_bytecode(path: str) -> bool:
    return "__pycache__" in pathlib.PurePosixPath(path).parts or path.endswith(
        (".pyc", ".pyo", ".pyd")
    )


def _clean_wheel_names(wheel: pathlib.Path) -> set[str]:
    """Return the wheel's files after checking that it ships only ``libvt``."""
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        metadata_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        assert len(metadata_names) == 1
        metadata = email.parser.Parser().parsestr(
            archive.read(metadata_names[0]).decode("utf-8")
        )
    assert {"libvt/__init__.py", "libvt/py.typed"} <= names
    assert all(n.startswith("libvt/") or ".dist-info/" in n for n in names)
    assert not any(_is_bytecode(n) for n in names)
    assert all("; extra ==" in dep for dep in metadata.get_all("Requires-Dist") or [])
    return names


def test_wheel_is_clean_and_sdist_keeps_examples(tmp_path: pathlib.Path) -> None:
    """A wheel ships only ``libvt``; an sdist keeps examples and leaves out bytecode."""
    project = tmp_path / "project"
    project.mkdir()
    for name in ("pyproject.toml", ".gitignore", "hatch_build.py"):
        (project / name).write_bytes((_ROOT / name).read_bytes())
    examples = {
        "examples/replay_prompt.py": "print('replay')\n",
        "examples/last_beacon/game.py": "print('game')\n",
        "examples/last_beacon/walkthrough.json": '{"steps": []}\n',
    }
    stubs = {
        "README.md": "# libvt\n",
        "LICENSE": "MIT\n",
        "NOTICE": "Unicode\n",
        "CHANGES": "# Changelog\n",
        "MIGRATION": "# Migration\n",
        "src/libvt/__init__.py": "",
        "src/libvt/py.typed": "",
        "docs/index.md": "# Docs\n",
        **examples,
        "examples/__pycache__/replay_prompt.cpython-312.pyc": "pyc",
        "examples/last_beacon/__pycache__/game.cpython-312.pyc": "pyc",
        "examples/stale.pyc": "pyc",
        "examples/stale.pyo": "pyc",
    }
    for name, body in stubs.items():
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    sdist = _build("sdist", project, tmp_path / "sdist")
    wheel = _build("wheel", project, tmp_path / "wheel")
    with tarfile.open(sdist, "r:gz") as archive:
        members = {m.name.split("/", 1)[1] for m in archive.getmembers() if m.isfile()}
        extracted = tmp_path / "extracted"
        archive.extractall(extracted, filter="data")
    assert {"src/libvt/__init__.py", "src/libvt/py.typed", "docs/index.md"} <= members
    assert set(examples) <= members
    assert not any(_is_bytecode(name) for name in members)
    wheel_names = _clean_wheel_names(wheel)

    (root,) = extracted.iterdir()
    rebuilt = _build("wheel", root, tmp_path / "wheel-from-sdist")
    assert _clean_wheel_names(rebuilt) == wheel_names


_IMPORT_CHECK = """
import importlib.metadata
import sys

events = []
def observe(event, args):
    if event in ("open", "os.listdir", "os.scandir"):
        caller = sys._getframe(1).f_globals.get("__name__")
        if caller in ("_frozen_importlib_external", "importlib._bootstrap_external"):
            return
        events.append((event, args[0]))
    if event.startswith(("socket.", "subprocess.", "ctypes.", "os.exec", "os.spawn")):
        events.append(event)

sys.addaudithook(observe)
import libvt
assert not events, events
assert not {"asyncio", "pty", "pytest"} & sys.modules.keys()
assert libvt.__file__.startswith(sys.prefix)
assert {d.name for d in importlib.metadata.distributions()} == {"libvt"}
"""


@pytest.mark.slow  # Build both archives and install the wheel outside the checkout.
def test_installed_readme_and_pytest_plugins(tmp_path: pathlib.Path) -> None:
    """Use the sdist's README against a clean installation of its wheel."""
    sdist = _build("sdist", _ROOT, tmp_path / "sdist")
    unpacked = tmp_path / "unpacked"
    with tarfile.open(sdist, "r:gz") as archive:
        assert not any(_is_bytecode(member.name) for member in archive)
        archive.extractall(unpacked, filter="data")
    (project,) = unpacked.iterdir()
    for name in (
        "conftest.py",
        "tests/__init__.py",
        "tests/test_libvt.py",
        "docs/topics/index.md",
        "docs/player.md",
        "docs/migration.md",
        "docs/topics/publications.md",
        "docs/api/frames.md",
        "docs/_ext/reference_examples/frames.md",
    ):
        assert (project / name).is_file()
    assert list(project.rglob("LICENSE")) == [project / "LICENSE"]
    assert list(project.rglob("NOTICE")) == [project / "NOTICE"]
    wheel = _build("wheel", project, tmp_path / "wheel")
    names = _clean_wheel_names(wheel)
    for name in ("LICENSE", "NOTICE"):
        (member,) = [
            path for path in names if path.endswith(f".dist-info/licenses/{name}")
        ]
        with zipfile.ZipFile(wheel) as archive:
            assert archive.read(member) == (project / name).read_bytes()

    consumer = tmp_path / "consumer"
    consumer.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("LIBVT_", "PYTHON", "PYTEST", "COV_CORE", "COVERAGE_"))
        and key not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    }

    def run(*args: str, status: int = 0) -> str:
        result = subprocess.run(
            args,
            cwd=consumer,
            env=env,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=90,
        )
        output = result.stdout + result.stderr
        assert result.returncode == status, output
        return output

    venv = tmp_path / "venv"
    run("uv", "venv", "--no-project", "--python", sys.executable, str(venv))
    python = str(venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    install = ("uv", "pip", "install", "--python", python)
    run(*install, "--no-deps", str(wheel))
    run(python, "-I", "-B", "-c", _IMPORT_CHECK)
    terminal, process, snapshot = (
        block.body
        for block in parse_markdown_blocks(project / "README.md", project)
        if block.language == "python"
    )
    for example in (terminal, process):
        run(python, "-I", "-c", example)

    suite = (python, "-I", "-m", "pytest", "-q")
    run(*install, f"{wheel}[pytest]")
    (consumer / "test_terminal.py").write_text(
        "def test_input(vt_terminal):\n"
        '    vt_terminal.feed(b"ready")\n'
        '    assert "ready" in vt_terminal.frame.lines\n',
        encoding="utf-8",
    )
    assert "1 passed" in run(*suite)
    run(*install, f"{wheel}[syrupy]")
    test = consumer / "test_visual.py"
    test.write_text(snapshot, encoding="utf-8")
    assert "2 passed" in run(*suite, "--snapshot-update")
    assert "2 passed" in run(*suite)
    (saved,) = consumer.rglob("*.ambr")
    assert "界" in saved.read_text(encoding="utf-8")
    test.write_text(snapshot.replace("界", "語"), encoding="utf-8")
    mismatch = run(*suite, "--vt-replay-dir=failures", status=1)
    assert "界" in mismatch and "語" in mismatch
    (recording,) = (consumer / "failures").glob("*.vtr")
    assert "語!" in run(python, "-I", "-m", "libvt", "replay", str(recording))

    if sys.platform == "linux" and importlib.util.find_spec("libvt_native"):
        run(*install, "--no-deps", str(project / "native" / "libvt-native"))
        env["LIBVT_IMPLEMENTATION"] = "native"
        run(
            python,
            "-I",
            "-c",
            "import sys\n"
            "from importlib.metadata import distribution\n"
            "from pathlib import Path\n"
            "from libvt import Terminal\n"
            "from libvt.contrib import accelerator\n"
            "dist = distribution('libvt-native')\n"
            "assert not dist.requires\n"
            "text = dist.read_text('licenses/LICENSE')\n"
            "assert text == Path(sys.argv[1]).read_text(encoding='utf-8')\n"
            "term = Terminal()\n"
            "term.feed(b'ready')\n"
            "assert term.frame.text == 'ready' and accelerator.status().active\n",
            str(project / "LICENSE"),
        )
    if (
        sys.platform == "linux"
        and sys.implementation.name == "cpython"
        and shutil.which(os.environ.get("CC", "gcc")) is not None
    ):
        native_out = tmp_path / "native-wheel"
        native_out.mkdir()
        build_env = {**env, "LIBVT_BUILD_NATIVE": "1"}
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(native_out)],
            cwd=project,
            env=build_env,
            check=True,
            timeout=90,
        )
        (native_wheel,) = native_out.glob("libvt-*.whl")
        native_names = _clean_wheel_names(native_wheel)
        assert any(
            n.startswith("libvt/_vtengine") and n.endswith(".so") for n in native_names
        ), native_names
        native_venv = tmp_path / "native-venv"
        run("uv", "venv", "--no-project", "--python", sys.executable, str(native_venv))
        native_python = str(native_venv / "bin/python")
        run(
            "uv",
            "pip",
            "install",
            "--python",
            native_python,
            "--no-deps",
            str(native_wheel),
        )
        bundled_check = subprocess.run(
            [
                native_python,
                "-I",
                "-c",
                (
                    "import sys, libvt\n"
                    "from libvt.contrib import accelerator\n"
                    "assert 'libvt._vtengine' not in sys.modules\n"
                    "t = libvt.Terminal(rows=4, cols=20)\n"
                    "t.feed('ok \\u754c'.encode())\n"
                    "st = accelerator.status()\n"
                    "assert st.active and '_vtengine' in (st.library or ''), st\n"
                    "assert t.frame.lines[0] == 'ok \\u754c'\n"
                ),
            ],
            cwd=consumer,
            env={k: v for k, v in env.items() if k != "LIBVT_IMPLEMENTATION"},
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
        assert bundled_check.returncode == 0, (
            bundled_check.stdout + bundled_check.stderr
        )


def test_compact_reprs_xtversion_dir_and_buffer_hint() -> None:
    """Default configs keep compact reprs, XTVERSION matches version, dir is clean."""
    import libvt
    from libvt.config import Config, Identity, Theme

    default_theme = Theme()
    default_config = Config()
    assert repr(default_theme) == "Theme()"
    assert repr(default_config) == "Config()"
    custom_palette = [(1, 2, 3), *default_theme.palette[1:]]
    custom_theme = Theme(foreground=(10, 20, 30), palette=custom_palette)
    assert "foreground=(10, 20, 30)" in repr(custom_theme)
    assert "palette=<1 custom>" in repr(custom_theme)
    assert "scrollback=100" in repr(Config(scrollback=100))
    assert Identity().version_reply == f"libvt {libvt.__version__}"

    names = set(dir(libvt))
    assert set(libvt.__all__) <= names
    assert "aio" in names and "testing" in names
    assert not {"_buffers", "annotations", "importlib", "t"} & names

    term = libvt.Terminal(rows=1, cols=4)
    term.feed(b"\x1b[>q")
    assert term.take_replies() == f"\x1bP>|libvt {libvt.__version__}\x1b\\".encode()
    with pytest.raises(TypeError, match=r"expected a bytes-like Buffer.*feed_text"):
        term.feed("hello")  # ty: ignore[invalid-argument-type]


def test_unified_rgb_replace_helpers_span_and_module_all() -> None:
    """Verify RGB, replace() helpers, Span hits, and module __all__ exports."""
    import dataclasses
    import importlib
    import pickle

    from libvt import config, profiles, style
    from libvt.frame import Span

    assert config.RGB is style.RGB
    default_theme = config.Theme()
    assert isinstance(default_theme.foreground, config.RGB)
    assert isinstance(default_theme.palette[0], config.RGB)
    with pytest.raises(TypeError, match="integers"):
        config.RGB(True, 0, 0)
    with pytest.raises(TypeError, match="integers"):
        config.RGB._make((True, 0, 0))

    styled = style.Style(fg=(1, 2, 3), underline=3, bold=True)
    assert isinstance(styled.fg, config.RGB)
    assert dataclasses.replace(styled, bg=(4, 5, 6)).bg == config.RGB(4, 5, 6)
    assert pickle.loads(pickle.dumps(styled)) == styled

    updated_theme = default_theme.replace(
        foreground=(12, 34, 56),
        palette=[(9, 8, 7)] * 256,
        palette_overrides={1: (200, 10, 20)},
        scheme="light",
    )
    assert updated_theme.foreground == config.RGB(12, 34, 56)
    assert updated_theme.palette[0] == config.RGB(9, 8, 7)
    assert updated_theme.palette[1] == config.RGB(200, 10, 20)
    assert updated_theme.scheme == "light"
    assert updated_theme.background == default_theme.background
    with pytest.raises(TypeError, match=r"integer in 0\.\.255"):
        default_theme.replace(palette_overrides={True: (1, 2, 3)})
    with pytest.raises(ValueError, match=r"0\.\.255"):
        default_theme.replace(palette_overrides={256: (1, 2, 3)})

    replaced_profile = profiles.DEFAULT.replace(
        version="2",
        queries=config.QueryBehavior(color_queries=False),
    )
    assert replaced_profile.version == "2"
    assert not replaced_profile.queries.color_queries
    assert replaced_profile.identity == profiles.DEFAULT.identity

    term = libvt.Terminal(rows=1, cols=6)
    term.feed_text("ab界")
    hits = term.frame.find_cells("界")
    assert hits == (Span(0, 2, 4),)
    assert isinstance(hits[0], Span)

    for module_name in sorted(_public_modules()):
        mod = importlib.import_module(module_name)
        exports = getattr(mod, "__all__", None)
        assert isinstance(exports, list), f"{module_name} missing __all__"
        assert all(hasattr(mod, name) for name in exports), module_name
