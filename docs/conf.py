"""Sphinx configuration for libvt."""

from __future__ import annotations

import pathlib
import sys

from gp_sphinx.config import make_linkcode_resolve, merge_sphinx_config
from gp_sphinx.defaults import DEFAULT_SPHINX_FONT_PRELOAD

import libvt

cwd = pathlib.Path(__file__).parent
project_root = cwd.parent
project_src = project_root / "src"

sys.path.insert(0, str(project_root))
sys.path.insert(0, str(project_src))
sys.path.insert(0, str(cwd / "_ext"))

about: dict[str, str] = {}
with (project_src / "libvt" / "__about__.py").open(encoding="utf-8") as fp:
    exec(fp.read(), about)

conf = merge_sphinx_config(
    project=about["__title__"],
    version=about["__version__"],
    copyright=about["__copyright__"],
    source_repository=f"{about['__github__']}/",
    docs_url=about["__docs__"],
    source_branch="master",
    light_logo="img/libvt.svg",
    dark_logo="img/libvt.svg",
    extra_extensions=[
        "sphinx_autodoc_api_style",
        "sphinx_autodoc_pytest_fixtures",
        "sphinx.ext.todo",
        "vt_player",
        "vt_examples",
    ],
    intersphinx_mapping={
        "python": ("https://docs.python.org/3/", None),
        "pytest": ("https://docs.pytest.org/en/stable/", None),
    },
    linkcode_resolve=make_linkcode_resolve(libvt, about["__github__"], src_dir="src"),
    theme_options={
        "announcement": (
            "<em>Notice:</em> tmux-python/libvt is now"
            " <a href='https://github.com/libvt/libvt-python'>"
            "libvt/libvt-python</a>"
            " (<a href='https://github.com/libvt/libvt-python/issues/224'>"
            "details</a>)."
        ),
    },
    html_favicon="_static/brand/favicon.ico",
    ogp_image="_static/brand/opengraph-light.png",
    ogp_image_alt="libvt for Python",
    html_css_files=["css/libvt.css", "css/vt-player.css", "css/vt-examples.css"],
    html_js_files=[("js/vt-player.js", {"defer": "defer"})],
    sphinx_font_preload=[
        *DEFAULT_SPHINX_FONT_PRELOAD,
        ("IBM Plex Mono", 600, "normal"),
    ],
    html_extra_path=["manifest.json"],
    rediraffe_redirects="redirects.txt",
    exclude_patterns=[
        "_build",
        "AGENTS.md",
        "CLAUDE.md",
        "project/adr/_template.md",
    ],
)
conf.setdefault("autodoc_default_options", {})["private-members"] = False
conf["html_context"] = {
    **conf.get("html_context", {}),
    "brand_twitter_image": f"{about['__docs__']}/_static/brand/twitter-light.png",
}
globals().update(conf)
