"""Tests for SEO recipe page generation and Examples directory hierarchy."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import typing as t
from types import SimpleNamespace

import pytest
from docutils import nodes

from docs._ext.vt_examples import (
    TOPICS,
    _link_recipe_prose_nodes,
    _on_html_page_context,
    _resolve_step_meta_nodes,
    generate_examples_docs,
    render_recipe_markdown,
    resolve_recipe_meta,
)
from docs._ext.vt_player import (
    _enrich_store_for_sphinx,
    _inject_player_no_flicker,
    render_player_from_bootstrap,
)
from docs._ext.vt_player_runner import (
    compile_all,
    compile_variant,
    discover_example_specs,
)
from docs._ext.vt_player_schema import validate_with_pydantic

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_all_examples_resolve_hierarchical_seo_metadata() -> None:
    """Every authored container maps to a Topic, 2-3 word nav item, and SEO title."""
    specs = discover_example_specs()
    assert len(specs) >= 28

    topic_slugs = {topic.slug for topic in TOPICS}
    seen_docnames: set[str] = set()
    used_topics: set[str] = set()

    for spec in specs:
        meta = resolve_recipe_meta(spec)
        assert meta.topic.slug in topic_slugs
        used_topics.add(meta.topic.slug)

        words = [w for w in re.split(r"\s+", meta.nav_title.strip()) if w]
        assert 1 <= len(words) <= 4, f"{spec.id}: long nav_title: {meta.nav_title!r}"
        assert meta.recipe_title.startswith("How to "), spec.id
        assert "python" in meta.recipe_title.lower(), spec.id
        assert 40 <= len(meta.seo_description) <= 200, spec.id
        assert meta.docname == f"examples/{meta.topic.slug}/{spec.id}"
        assert meta.docname not in seen_docnames
        seen_docnames.add(meta.docname)

    # All curated topic buckets should be represented
    assert used_topics == topic_slugs


def test_container_frontmatter_overrides_take_precedence() -> None:
    """Explicit metadata in ``.py`` and ``.vt-example.json`` overrides defaults."""
    specs = {s.id: s for s in discover_example_specs()}

    walkthrough_meta = resolve_recipe_meta(specs["walkthrough"])
    assert walkthrough_meta.topic.slug == "terminal-basics"
    assert walkthrough_meta.nav_title == "Terminal walkthrough"
    assert (
        walkthrough_meta.recipe_title
        == "How to emulate a terminal in Python with libvt"
    )
    assert walkthrough_meta.container_relpath == "docs/examples/core/walkthrough.py"

    pty_meta = resolve_recipe_meta(specs["subprocess-pty"])
    assert pty_meta.topic.slug == "subprocesses-async"
    assert pty_meta.nav_title == "Drive a PTY"
    assert (
        pty_meta.recipe_title == "How to drive an interactive PTY subprocess in Python"
    )

    sgr_meta = resolve_recipe_meta(specs["style-sgr-palette"])
    assert sgr_meta.topic.slug == "parsing-styling"
    assert sgr_meta.nav_title == "SGR & truecolor"
    assert "SGR styles" in sgr_meta.recipe_title or "SGR" in sgr_meta.recipe_title


def test_generate_examples_docs_hierarchy_idempotency_and_pruning(
    tmp_path: pathlib.Path,
) -> None:
    """Verify generated MyST pages, toctrees, idempotency, and stale cleanup."""
    subset = [
        _REPO_ROOT / "docs" / "examples" / "core" / "walkthrough.py",
        _REPO_ROOT / "docs" / "examples" / "core" / "scrollback_reflow.py",
        _REPO_ROOT / "docs" / "examples" / "style" / "sgr_palette.vt-example.json",
    ]
    for src in subset:
        rel = src.relative_to(_REPO_ROOT / "docs" / "examples")
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

    recipe_map = generate_examples_docs(tmp_path)
    assert "examples/terminal-basics/walkthrough" in recipe_map
    assert "examples/terminal-basics/scrollback-reflow" in recipe_map
    assert "examples/parsing-styling/style-sgr-palette" in recipe_map

    root_index = (tmp_path / "index.md").read_text(encoding="utf-8")
    assert "# Examples & Recipes" in root_index
    assert "data-vt-recipe-filter" in root_index
    assert "Terminal Basics <terminal-basics/index>" in root_index
    assert "Parsing & Styling <parsing-styling/index>" in root_index

    topic_index = (tmp_path / "terminal-basics" / "index.md").read_text(
        encoding="utf-8"
    )
    assert "Terminal walkthrough <walkthrough>" in topic_index
    assert "Scrollback & reflow <scrollback-reflow>" in topic_index

    walkthrough_md = (tmp_path / "terminal-basics" / "walkthrough.md").read_text(
        encoding="utf-8"
    )
    assert "# Emulate a terminal session" in walkthrough_md
    assert ":::{vt-player} walkthrough\n:recipe:\n:compact:\n:::" in walkthrough_md
    assert "## Complete runnable code" in walkthrough_md
    assert "## Step-by-step walkthrough" in walkthrough_md
    assert ":::{vt-step-meta} walkthrough 1" in walkthrough_md
    assert "## API reference" in walkthrough_md
    assert "{py:mod}`libvt`" in walkthrough_md
    assert "{py:obj}`libvt.terminal.Terminal`" in walkthrough_md
    assert "## Related recipes" in walkthrough_md
    assert "Zero runtime deps" not in walkthrough_md
    assert (
        '<span class="vt-recipe-meta__item"><a class="vt-recipe-meta__link"'
        in walkthrough_md
    )
    assert "vt-recipe-meta__item vt-recipe-meta__link" not in walkthrough_md

    # The alternate runnable program has its own source download.
    scroll_md = (tmp_path / "terminal-basics" / "scrollback-reflow.md").read_text(
        encoding="utf-8"
    )
    assert "Run Crop (no reflow) <../../_build/examples/variants/" in scroll_md
    assert "scrollback-reflow--no-reflow.py>" in scroll_md
    assert ":::{tab}" not in scroll_md

    # Second run preserves mtimes (idempotent writes)
    recipe_path = tmp_path / "terminal-basics" / "walkthrough.md"
    mtime_before = recipe_path.stat().st_mtime_ns
    stale = tmp_path / "terminal-basics" / "removed-recipe.md"
    stale.write_text("<!-- generated: vt_examples -->\n# Old\n", encoding="utf-8")
    keep = tmp_path / "README_NOTE.md"
    keep.write_text("# Hand-authored note\n", encoding="utf-8")

    generate_examples_docs(tmp_path)
    assert recipe_path.stat().st_mtime_ns == mtime_before
    assert not stale.exists()
    assert keep.exists()


def test_render_recipe_and_frontpage_modes_and_html_context() -> None:
    """Verify recipe-mode player markup, right-sidebar preview, JSON-LD, and links."""
    manifest, items = compile_all()
    specs = {s.id: s for s in discover_example_specs()}
    walk_spec = specs["walkthrough"]
    walk_meta = resolve_recipe_meta(walk_spec)
    walk_cv = compile_variant(walk_spec, walk_spec.variants[0])

    # Add pageUrl to manifest entry to verify front-page Recipe action link
    manifest_copy = json.loads(json.dumps(manifest))
    for entry in manifest_copy["examples"]:
        if entry["id"] == "walkthrough":
            entry["pageUrl"] = "examples/terminal-basics/walkthrough/"

    front_html = render_player_from_bootstrap(
        manifest=manifest_copy,
        initial_example=walk_cv.example,
        initial_payload=walk_cv.payload,
        store_base="_vt_examples",
        recipe=False,
    )
    assert "data-vt-picker" in front_html
    expected_link = 'data-vt-recipe-link href="examples/terminal-basics/walkthrough/"'
    assert expected_link in front_html

    recipe_html = render_player_from_bootstrap(
        manifest=manifest_copy,
        initial_example=walk_cv.example,
        initial_payload=walk_cv.payload,
        store_base="../../_vt_examples",
        compact=True,
        recipe=True,
    )
    assert "data-vt-recipe" in recipe_html
    assert "vt-recipe-header" in recipe_html
    assert "data-vt-picker" not in recipe_html
    assert "data-vt-recipe-link" not in recipe_html

    # Verify html-page-context injects preview, crumbs, JSON-LD, and source links
    class _FakeBuilder:
        format = "html"

        @staticmethod
        def get_target_uri(docname: str) -> str:
            return f"{docname}/" if docname != "index" else ""

        @staticmethod
        def get_relative_uri(from_doc: str, to_doc: str) -> str:
            depth = from_doc.count("/")
            return f"{'../' * depth}{to_doc}/"

    app = t.cast(
        "t.Any",
        SimpleNamespace(
            builder=_FakeBuilder(),
            config=SimpleNamespace(
                ogp_site_url="https://libvt.git-pull.com/",
                site_url="https://libvt.git-pull.com/",
                html_theme_options={
                    "source_repository": "https://github.com/libvt/libvt-python",
                    "source_branch": "master",
                },
            ),
            _vt_recipe_map={walk_meta.docname: (walk_spec, walk_meta)},
        ),
    )

    recipe_ctx: dict[str, t.Any] = {"metatags": ""}
    _on_html_page_context(app, walk_meta.docname, "page.html", recipe_ctx, None)
    assert "data-vt-recipe-aside" in recipe_ctx["vt_recipe_aside_html"]
    assert "data-vt-recipe-aside-frame" in recipe_ctx["vt_recipe_aside_html"]
    assert "data-vt-recipe-aside-sync" in recipe_ctx["vt_recipe_aside_html"]
    assert "data-vt-recipe-aside-prev" in recipe_ctx["vt_recipe_aside_html"]
    assert "data-vt-recipe-aside-next" in recipe_ctx["vt_recipe_aside_html"]
    assert "data-vt-recipe-aside-tip" in recipe_ctx["vt_recipe_aside_html"]
    assert "<ol><li>" in recipe_ctx["vt_recipe_crumbs_html"]
    assert '<li><a aria-current="page"' in recipe_ctx["vt_recipe_crumbs_html"]
    local = render_recipe_markdown(walk_spec, walk_meta, siblings=(), github_url="")
    assert "{download}`Download walkthrough.py <../core/walkthrough.py>`" in local
    assert "/blob/" not in local
    assert "Jump to code" not in recipe_ctx["vt_recipe_aside_html"]
    assert "vt-term__frame" in recipe_ctx["vt_recipe_aside_html"]
    assert '<nav class="vt-recipe-crumbs"' in recipe_ctx["vt_recipe_crumbs_html"]
    assert "application/ld+json" in recipe_ctx["metatags"]
    assert '"@type":"TechArticle"' in recipe_ctx["metatags"]
    assert '"@type":"BreadcrumbList"' in recipe_ctx["metatags"]
    assert (
        recipe_ctx["theme_source_view_link"]
        == "https://github.com/libvt/libvt-python/blob/master/docs/examples/core/walkthrough.py?plain=true"
    )
    assert (
        recipe_ctx["theme_source_edit_link"]
        == "https://github.com/libvt/libvt-python/edit/master/docs/examples/core/walkthrough.py"
    )

    dir_ctx: dict[str, t.Any] = {"metatags": "", "page_source_suffix": ".md"}
    _on_html_page_context(app, "examples/index", "page.html", dir_ctx, None)
    assert dir_ctx["page_source_suffix"] == ""
    assert '"@type":"CollectionPage"' in dir_ctx["metatags"]
    assert os.fspath(_REPO_ROOT)
    assert items
    # Verify pytest fixture recipe renders valid {fixture} role
    fixture_spec = specs["pytest-fixtures"]
    fixture_md = render_recipe_markdown(
        fixture_spec, resolve_recipe_meta(fixture_spec), siblings=()
    )
    assert "{fixture}`vt_factory`" in fixture_md
    assert "Requires libvt[pytest]" in fixture_md

    # Verify parallel-worker fallback rebuilds recipe_map when cache is empty
    worker_app = t.cast(
        "t.Any",
        SimpleNamespace(
            builder=_FakeBuilder(),
            config=app.config,
            srcdir=_REPO_ROOT / "docs",
        ),
    )
    worker_ctx: dict[str, t.Any] = {"metatags": ""}
    _on_html_page_context(worker_app, walk_meta.docname, "page.html", worker_ctx, None)
    assert "data-vt-recipe-aside" in worker_ctx["vt_recipe_aside_html"]

    # Verify enriched manifest/payload schema & recipe-scoped no-flicker url_map
    sphinx_app = t.cast(
        "t.Any",
        SimpleNamespace(
            env=SimpleNamespace(domains={}, intersphinx_inventory={}),
            builder=_FakeBuilder(),
            srcdir=_REPO_ROOT / "docs",
        ),
    )
    enriched_manifest, enriched_items = _enrich_store_for_sphinx(sphinx_app)
    validate_with_pydantic(enriched_manifest, [item.payload for item in enriched_items])
    first_item = enriched_items[0]
    assert first_item.payload["pageUrl"]
    assert first_item.payload["recipeTitle"]

    recipe_tree = nodes.section()
    recipe_tree += nodes.raw("", recipe_html, format="html")
    recipe_meta_ctx: dict[str, t.Any] = {"metatags": ""}
    _inject_player_no_flicker(
        sphinx_app, walk_meta.docname, "page.html", recipe_meta_ctx, recipe_tree
    )
    match = re.search(r"var urls=(\{[^;]*\});", recipe_meta_ctx["metatags"])
    assert match is not None
    recipe_urls = json.loads(match.group(1))
    assert "style-sgr-palette" not in recipe_urls
    assert all(k.startswith("::") for k in recipe_urls)

    front_tree = nodes.section()
    front_tree += nodes.raw("", front_html, format="html")
    front_meta_ctx: dict[str, t.Any] = {"metatags": ""}
    _inject_player_no_flicker(
        sphinx_app, "index", "page.html", front_meta_ctx, front_tree
    )
    front_match = re.search(r"var urls=(\{[^;]*\});", front_meta_ctx["metatags"])
    assert front_match is not None
    front_urls = json.loads(front_match.group(1))
    assert "style-sgr-palette" in front_urls


@pytest.mark.parametrize(
    ("recipe", "step", "route", "function", "result", "container"),
    [
        (
            "render-strip-explain",
            1,
            "parsing-styling",
            "libvt.codec.explain",
            "libvt.codec.ExplainedSpan",
            "tuple",
        ),
        (
            "tmux-control",
            2,
            "tmux",
            "libvt.contrib.tmux.ControlParser.feed",
            "libvt.contrib.tmux.ControlEvent",
            "list",
        ),
    ],
)
def test_step_meta_directive_links_autodoc_and_intersphinx_symbols(
    recipe: str, step: int, route: str, function: str, result: str, container: str
) -> None:
    """Verify walkthrough step-meta containers resolve autodoc & Python links."""

    class _FakeBuilder:
        format = "html"

        @staticmethod
        def get_target_uri(docname: str) -> str:
            return f"{docname}/" if docname != "index" else ""

    py_objects = {
        function: SimpleNamespace(
            docname="api/owner",
            node_id=function,
            objtype="method" if recipe == "tmux-control" else "function",
        ),
        result: SimpleNamespace(docname="api/owner", node_id=result, objtype="class"),
    }
    generic_url = f"https://docs.python.org/3/builtins/stdtypes.html#{container}"
    intersphinx_inv = {
        "py:class": {
            container: SimpleNamespace(project_name="Python", uri=generic_url),
        },
    }
    app = t.cast(
        "t.Any",
        SimpleNamespace(
            env=SimpleNamespace(
                domains={"py": SimpleNamespace(objects=py_objects)},
                intersphinx_inventory=intersphinx_inv,
            ),
            builder=_FakeBuilder(),
        ),
    )

    mount = nodes.container(classes=["vt-step-meta-mount"])
    mount["vt_example_id"] = recipe
    mount["vt_step_index"] = step
    mount["vt_fallback"] = "unresolved"
    tree = nodes.section()
    tree += mount

    _resolve_step_meta_nodes(
        app,
        t.cast("t.Any", tree),
        f"examples/{route}/{recipe}",
    )
    rendered_nodes = list(tree.findall(nodes.raw))
    assert len(rendered_nodes) == 1
    rendered_html = rendered_nodes[0].astext()
    assert f'data-vt-walkthrough-step="{step}"' in rendered_html
    assert f'href="../../../api/owner/#{function}"' in rendered_html
    assert f'href="../../../api/owner/#{result}"' in rendered_html
    assert f'href="{generic_url}"' in rendered_html


def test_recipe_prose_links_autodoc_and_fixture_symbols() -> None:
    """Verify recipe descriptions & captions auto-link documented libvt symbols."""

    class _FakeBuilder:
        format = "html"

        @staticmethod
        def get_target_uri(docname: str) -> str:
            return f"{docname}/" if docname != "index" else ""

    specs = {s.id: s for s in discover_example_specs()}
    scroll_meta = resolve_recipe_meta(specs["scrollback-reflow"])
    fix_meta = resolve_recipe_meta(specs["pytest-fixtures"])

    py_objects = {
        "libvt.snapshot.Snapshot.viewport": SimpleNamespace(
            docname="api/snapshot",
            node_id="libvt.snapshot.Snapshot.viewport",
            objtype="method",
        ),
        "libvt.snapshot.Snapshot.find_cells": SimpleNamespace(
            docname="api/snapshot",
            node_id="libvt.snapshot.Snapshot.find_cells",
            objtype="method",
        ),
    }
    domaindata = {
        "sphinx_autodoc_pytest_fixtures": {
            "fixtures": {
                "libvt.contrib.pytest.vt_terminal": SimpleNamespace(
                    docname="api/pytest-plugin",
                    canonical_name="libvt.contrib.pytest.vt_terminal",
                    public_name="vt_terminal",
                ),
            }
        }
    }
    app = t.cast(
        "t.Any",
        SimpleNamespace(
            env=SimpleNamespace(
                domains={"py": SimpleNamespace(objects=py_objects)},
                domaindata=domaindata,
            ),
            builder=_FakeBuilder(),
            _vt_recipe_map={
                scroll_meta.docname: (specs["scrollback-reflow"], scroll_meta),
                fix_meta.docname: (specs["pytest-fixtures"], fix_meta),
            },
        ),
    )

    # Scrollback intro links viewport() and find_cells(), skips English prose
    scroll_doc = nodes.section(ids=["scrollback-reflow-recipe"])
    intro = nodes.paragraph(
        "",
        "Page through bounded RLE terminal scrollback with viewport(), match cells "
        "with find_cells(), and control wrap-on-resize reflow in Python.",
    )
    api_sec = nodes.section(ids=["api-reference"])
    api_sec += nodes.paragraph("", "See viewport() in API.")
    scroll_doc += [intro, api_sec]

    _link_recipe_prose_nodes(app, t.cast("t.Any", scroll_doc), scroll_meta.docname)
    refs = list(intro.findall(nodes.reference))
    assert [r.astext() for r in refs] == ["viewport()", "find_cells()"]
    assert (
        refs[0]["refuri"] == "../../../api/snapshot/#libvt.snapshot.Snapshot.viewport"
    )
    assert (
        refs[1]["refuri"] == "../../../api/snapshot/#libvt.snapshot.Snapshot.find_cells"
    )
    assert list(api_sec.findall(nodes.reference)) == []

    # Pytest fixture prose links vt_terminal as py-fixture
    fix_doc = nodes.section(ids=["pytest-fixtures-recipe"])
    fix_para = nodes.paragraph("", "Inject vt_terminal fixtures cleanly.")
    fix_doc += fix_para
    _link_recipe_prose_nodes(app, t.cast("t.Any", fix_doc), fix_meta.docname)
    fix_refs = list(fix_para.findall(nodes.reference))
    assert len(fix_refs) == 1
    assert fix_refs[0].astext() == "vt_terminal"
    assert (
        fix_refs[0]["refuri"]
        == "../../../api/pytest-plugin/#libvt.contrib.pytest.vt_terminal"
    )
    assert "py-fixture" in fix_refs[0][0]["classes"]
