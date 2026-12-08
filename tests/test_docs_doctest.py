"""Run the ``>>>`` examples in ``docs/`` and ``handbook/`` through Sphinx doctest."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_EXAMPLES_RUN = re.compile(r"^\s*(\d+) tests\s*$", re.MULTILINE)


# Each source builds a full Sphinx project and executes its examples.
@pytest.mark.slow
@pytest.mark.documentation
@pytest.mark.parametrize("source", ["docs", "handbook"])
def test_sphinx_doctest_builder_reports_no_failures(
    source: str,
    tmp_path: pathlib.Path,
) -> None:
    """Every doctest example on the ``source`` pages runs and matches its output."""
    pytest.importorskip("sphinx")
    if source == "docs":
        pytest.importorskip("gp_sphinx")
    out = tmp_path / "out"
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "sphinx",
            "-b",
            "doctest",
            "-q",
            "-d",
            str(tmp_path / "doctrees"),
            str(_REPO_ROOT / source),
            str(out),
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    output = out / "output.txt"
    report = output.read_text(encoding="utf-8") if output.is_file() else ""
    detail = f"{report}\n{done.stdout}\n{done.stderr}"
    assert done.returncode == 0, detail
    counted = _EXAMPLES_RUN.search(report)
    assert counted is not None and int(counted.group(1)) > 0, detail
