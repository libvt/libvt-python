"""Build the libvt documentation and executable recipes using the project theme."""

from __future__ import annotations

import os
import pathlib
import sys
from importlib import metadata

from gp_sphinx.config import merge_sphinx_config
from gp_sphinx.defaults import DEFAULT_SPHINX_FONT_PRELOAD

root = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root))

# A local preview has no public canonical address.
site_url = os.environ.get("LIBVT_DOCS_URL")
conf = merge_sphinx_config(
    project="libvt",
    version=metadata.version("libvt"),
    copyright="Tony Narlock and libvt contributors",
    docs_url=site_url,
    intersphinx_mapping={
        "pytest": (
            "https://docs.pytest.org/en/stable/",
            str(root / "docs" / "_intersphinx" / "pytest-9.2.inv"),
        )
    },
    light_logo="img/libvt.svg",
    dark_logo="img/libvt.svg",
    extra_extensions=[
        "sphinx.ext.doctest",
        "sphinx_autodoc_api_style",
        "docs._ext.vt_reference",
        "docs._ext.vt_diagrams",
        "sphinx_autodoc_pytest_fixtures",
        "docs._ext.vt_player",
        "docs._ext.vt_examples",
    ],
    remove_extensions=[] if site_url else ["sphinx_gp_opengraph", "sphinx_gp_sitemap"],
    theme_options={"footer_icons": []},
    html_title="libvt",
    html_favicon="_static/brand/favicon.ico",
    html_css_files=[
        "css/libvt.css",
        "css/vt-player.css",
        "css/vt-examples.css",
        "css/published-frame.css",
        "css/example-glyphs.css",
    ],
    html_js_files=[
        ("js/site-navigation.js", {"defer": "defer"}),
        ("js/vt-player.js", {"defer": "defer"}),
    ],
    html_extra_path=["manifest.json"],
    sphinx_font_preload=[
        *DEFAULT_SPHINX_FONT_PRELOAD,
        ("IBM Plex Mono", 600, "normal"),
    ],
    root_doc="index",
    rediraffe_redirects="redirects.txt",
    exclude_patterns=["_build", "**/.pytest_cache"],
    include_patterns=[
        "index.md",
        "quickstart.md",
        "player.rst",
        "examples/index.md",
        "examples/**/*.md",
        "topics/index.md",
        "topics/migrating-from-pyte.md",
        "topics/*.rst",
        "topics/retained-output.md",
        "topics/object-graph.md",
        "api/index.md",
        "api/*.rst",
        "api/**/*.rst",
        "project/*.md",
        "project/adr/index.md",
        "project/adr/00*.md",
        "project/adr/published-frames.md",
        "history.md",
        "migration.rst",
    ],
    autodoc_typehints="signature",
    autodoc_class_signature="mixed",
    autodoc_typehints_format="short",
    autodoc_preserve_defaults=True,
)
conf["autodoc_default_options"] = {"member-order": "bysource"}
globals().update(conf)
