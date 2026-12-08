"""Build the published Frame API and executable examples."""

from __future__ import annotations

project = "libvt"
extensions = ["sphinx.ext.autodoc", "sphinx.ext.doctest"]
master_doc = "index"
html_theme = "alabaster"
autodoc_typehints = "none"
exclude_patterns = ["_build"]
