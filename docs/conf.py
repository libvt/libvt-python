"""Build the libvt documentation and executable recipes using the project theme."""

from __future__ import annotations

import os
import pathlib
import sys

from gp_sphinx.config import make_linkcode_resolve, merge_sphinx_config
from gp_sphinx.defaults import DEFAULT_SPHINX_FONT_PRELOAD

root = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root))
sys.path.insert(0, str(root / "src"))

import libvt  # noqa: E402

site_url = os.environ.get("LIBVT_DOCS_URL", "https://libvt.git-pull.com")
github_url = "https://github.com/libvt/libvt-python"

conf = merge_sphinx_config(
    project="libvt",
    version=libvt.__version__,
    copyright="Tony Narlock and libvt contributors",
    source_repository=f"{github_url}/",
    source_branch="master",
    docs_url=site_url,
    linkcode_resolve=make_linkcode_resolve(libvt, github_url, src_dir="src"),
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
        "docs._ext.vt_llms",
    ],
    html_favicon="_static/brand/favicon.ico",
    ogp_image="_static/brand/opengraph-light.png",
    ogp_image_alt="libvt for Python",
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
        "player.md",
        "examples/index.md",
        "examples/**/*.md",
        "topics/*.md",
        "api/*.md",
        "api/**/*.md",
        "project/*.md",
        "project/adr/index.md",
        "project/adr/00*.md",
        "project/adr/published-frames.md",
        "project/adr/earlier.md",
        "history.md",
        "migration.md",
    ],
    autodoc_typehints="signature",
    autodoc_class_signature="mixed",
    autodoc_typehints_format="short",
    autodoc_preserve_defaults=True,
)
conf["html_context"] = {
    **conf.get("html_context", {}),
    "brand_twitter_image": f"{site_url.rstrip('/')}/_static/brand/twitter-light.png",
}
conf["source_suffix"] = {".md": "markdown"}
conf["autodoc_default_options"] = {"member-order": "bysource"}
globals().update(conf)
