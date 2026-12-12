"""Starting pytest with the libvt plugins loads only the plugin modules."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

PLUGIN_MODULES = {
    "libvt",
    "libvt.contrib",
    "libvt.contrib._plugin_names",
    "libvt.contrib.pytest",
    "libvt.pytest_plugin",
}
ADAPTER_SIDE = {
    "libvt.aio",
    "libvt.contrib._amber",
    "libvt.contrib._snapshot_fixture",
    "libvt.testing",
}


def run(*argv: str, cwd: pathlib.Path | None = None, **env: str) -> str:
    """Run a fresh isolated interpreter and return its output."""
    done = subprocess.run(
        [sys.executable, "-P", "-s", *argv],
        cwd=cwd,
        env={**os.environ, **env},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def test_importing_the_plugin_loads_five_library_modules_and_no_asyncio() -> None:
    """The plugin stays import-light: no event loop, no terminal, no Syrupy adapter."""
    found = json.loads(
        run(
            "-c",
            "import json, sys, libvt.pytest_plugin\n"
            "print(json.dumps([m for m in sys.modules\n"
            "    if m == 'libvt' or m.startswith('libvt.') or m == 'asyncio']))",
        )
    )
    assert set(found) == PLUGIN_MODULES, sorted(set(found) ^ PLUGIN_MODULES)


CASE = """
import json
import sys

import libvt


def libvt_modules():
    return sorted(m for m in sys.modules if m == "libvt" or m.startswith("libvt."))


def test_without_the_snapshot_fixture(vt_terminal):
    vt_terminal.feed(b"x")
    print("LOADED", json.dumps(libvt_modules()))


def test_with_the_snapshot_fixture(vt_snapshot):
    term = libvt.Terminal(rows=1, cols=4)
    term.feed(b"ok")
    assert term == vt_snapshot
    from libvt.contrib import syrupy
    assert "VtSnapshotExtension" in dir(syrupy)
    print("AFTER", "libvt.contrib._amber" in sys.modules)
"""


def session(tmp_path: pathlib.Path, *plugins: str, autoload: bool = False) -> str:
    """Run the two-test case under pytest with the named plugins."""
    (tmp_path / "test_case.py").write_text(CASE, encoding="utf-8")
    flags = [flag for name in plugins for flag in ("-p", name)]
    out = run(
        "-m",
        "pytest",
        "-q",
        "-s",
        "--no-header",
        "-p",
        "no:cacheprovider",
        *flags,
        "--snapshot-update",
        "test_case.py",
        cwd=tmp_path,
        **({} if autoload else {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}),
    )
    assert "2 passed" in out, out
    return out


def loaded_before_a_snapshot_test(out: str) -> set[str]:
    """Return the library modules the first test saw."""
    (line,) = [line for line in out.splitlines() if line.startswith("LOADED ")]
    return set(json.loads(line.removeprefix("LOADED ")))


@pytest.mark.parametrize(
    "plugins",
    [
        ("syrupy", "libvt.pytest_plugin"),
        ("syrupy", "libvt.pytest_plugin", "libvt.contrib.syrupy"),
        ("syrupy", "libvt.contrib.pytest", "libvt.contrib.syrupy"),
    ],
    ids=["plugin", "plugin-and-adapter", "contrib-names"],
)
@pytest.mark.slow  # Collect a fresh project with pytest.
def test_a_session_without_snapshots_never_loads_the_adapter(
    tmp_path: pathlib.Path, plugins: tuple[str, ...]
) -> None:
    """Syrupy's fixture discovery must not import the adapter's thirty modules."""
    out = session(tmp_path, *plugins)
    modules = loaded_before_a_snapshot_test(out)
    assert not modules & ADAPTER_SIDE, sorted(modules & ADAPTER_SIDE)
    assert ("libvt.contrib.syrupy" in modules) is ("libvt.contrib.syrupy" in plugins)
    # The snapshot test that follows loads the adapter on demand and passes.
    assert "AFTER True" in out, out


@pytest.mark.slow  # Collect a fresh project with pytest.
def test_installed_plugins_load_the_same_few_modules(tmp_path: pathlib.Path) -> None:
    """The entry points pytest finds by itself do not pull the adapter in either."""
    out = session(tmp_path, autoload=True)
    modules = loaded_before_a_snapshot_test(out)
    assert not modules & ADAPTER_SIDE, sorted(modules & ADAPTER_SIDE)
    assert "AFTER True" in out, out
