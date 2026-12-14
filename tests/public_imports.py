"""Check the documented imports as a caller of the installed distribution."""

from __future__ import annotations

import ast
import doctest
import importlib
import os
import pathlib
import subprocess
import sys
import tempfile

from docs._ext.vt_reference_catalog import MODULES
from tests.test_libvt import _ROOT, _public_modules


def _consumer() -> str:
    """Collect names independently of whether the module declares __all__."""
    imports: set[str] = set()
    for module in _public_modules():
        if "." in module:
            parent, name = module.rsplit(".", 1)
            imports.add(f"from {parent} import {name}")
        for name in getattr(importlib.import_module(module), "__all__", ()):
            imports.add(f"from {module} import {name}")
    for key, entry in MODULES.items():
        for section in entry.sections.values():
            for name in section.split():
                imports.add(f"from libvt.{key} import {name}")

    # Handwritten reference pages include paths outside the generated catalog.
    parser = doctest.DocTestParser()
    for page in (_ROOT / "docs" / "api").glob("*.md"):
        for example in parser.get_examples(page.read_text(encoding="utf-8")):
            for stmt in ast.parse(example.source).body:
                if not isinstance(stmt, ast.ImportFrom) or not stmt.module:
                    continue
                if stmt.module.split(".")[0] == "libvt":
                    imports.update(
                        f"from {stmt.module} import {item.name}" for item in stmt.names
                    )

    # The client can import both session.run and aio.run without shadowing either.
    lines = ["# pyright: strict", "import sys", "import libvt"]
    exports = []
    for i, statement in enumerate(sorted(imports)):
        alias = f"item_{i}"
        lines.append(f"{statement} as {alias}")
        exports.append(alias)
    lines.append(f"__all__ = {exports!r}")
    lines.append("assert libvt.__file__.startswith(sys.prefix)")
    return "\n".join(lines) + "\n"


def _check(directory: pathlib.Path) -> None:
    """Run the client and all three type checkers outside the source tree."""
    venv = directory / ".venv"
    python = str(venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)}
    env.pop("VIRTUAL_ENV", None)
    sync = ["uv", "sync", "--frozen", "--no-editable", "--no-dev"]
    extras = ["--extra", "pytest", "--extra", "syrupy"]
    subprocess.run(
        [*sync, *extras, "--python", sys.executable], cwd=_ROOT, env=env, check=True
    )
    (directory / "client.py").write_text(_consumer(), encoding="utf-8")

    def check(*command: str) -> None:
        subprocess.run([*command, "client.py"], cwd=directory, check=True)

    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    target = ("--python-version", version)
    check(python, "-I")
    check("uvx", "mypy@2.4.1", "--strict", "--python-executable", python, *target)
    check(
        "npx",
        "--yes",
        "pyright@1.1.414",
        "--pythonpath",
        python,
        "--pythonversion",
        version,
    )
    check("ty", "check", "--error-on-warning", "--python", python, *target)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        _check(pathlib.Path(tmp))
