"""Root pytest configuration.

The installed ``libvt`` plugin owns the fixtures. This file only hands
``README.md`` and the live ``docs/`` pages to the Markdown code-fence collector.
"""

from __future__ import annotations

import typing as t

if t.TYPE_CHECKING:
    import pathlib

    import pytest


def pytest_collect_file(
    file_path: pathlib.Path,
    parent: pytest.Collector,
) -> pytest.Collector | None:
    """Collect plain Python, console, and literalinclude blocks from Markdown docs."""
    if file_path.suffix.lower() != ".md":
        return None
    from tests._docs_codeblocks import collect_markdown_codeblocks

    return collect_markdown_codeblocks(file_path, parent)
