"""Check the rendered Sphinx pages and the object inventory readers search."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

pytest.importorskip("bs4")

from bs4 import BeautifulSoup, Tag

pytestmark = pytest.mark.slow  # Inspect the HTML from a full Sphinx build.


def one(scope: BeautifulSoup | Tag, selector: str) -> Tag:
    """Return the element a selector must match, naming the selector on a miss."""
    found = scope.select_one(selector)
    assert found is not None, f"nothing matches {selector!r}"
    return found


def attribute(tag: Tag, name: str, default: str | None = None) -> str:
    """Return a text attribute such as ``href``; fail when missing or list-valued."""
    value = tag.get(name, default)
    assert isinstance(value, str), f"<{tag.name}> {name}={value!r} is not text"
    return value


@pytest.fixture(scope="module")
def reference_site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Accept an installed sdist build or build the complete directory site."""
    if site := os.environ.get("LIBVT_BUILT_DIRHTML"):
        return Path(site)
    source = Path(__file__).resolve().parents[1] / "docs"
    site_dir = tmp_path_factory.mktemp("reference")
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "sphinx",
            "-j",
            "auto",
            "-q",
            "-E",
            "-W",
            "--keep-going",
            "-b",
            "dirhtml",
            str(source),
            str(site_dir),
        ],
        check=True,
    )
    return site_dir


def _redirects(site: Path) -> dict[str, str]:
    manifest = json.loads((site / "_rediraffe_redirected.json").read_bytes())
    return {
        source.removesuffix("/index"): target.removesuffix("/index")
        for source, target in manifest.items()
    }


def _articles(site: Path, directory: str) -> list[Path]:
    redirects = _redirects(site)
    return sorted(
        path
        for path in (site / directory).rglob("index.html")
        if path.parent.relative_to(site).as_posix() not in redirects
    )


def test_previous_routes_reach_current_pages(reference_site: Path) -> None:
    """Old public links lead to the new owner or a historical decision."""
    expected = {
        "api/aio/pty": "api/aio/open-pty",
        "api/contrib/tmux/capture": "api/tmux/capture-pane",
        "api/pytest_plugin": "api/pytest-plugin",
        "api/snapshot": "api/frames/frame",
        "topics/snapshots": "topics/visual-snapshots",
        "topics/testing-and-snapshots": "topics/testing",
    }
    redirects = _redirects(reference_site)
    assert expected.items() <= redirects.items()
    for route, current in redirects.items():
        page = reference_site / route / "index.html"
        tree = BeautifulSoup(page.read_bytes(), "html.parser")
        destination = attribute(one(tree, 'meta[http-equiv="refresh" i]'), "content")
        href = destination.split("=", 1)[1].strip()
        target = (page.parent / href).resolve()
        assert target == (reference_site / current / "index.html").resolve()
        assert b"<article" in target.read_bytes()
    for route in (
        "project/public-api",
        "project/adr/0008-mode-aware-input-encoding-and-paste-safety",
        "project/conformance",
        "project/deprecations",
    ):
        assert (reference_site / route / "index.html").is_file(), route


def test_frame_landing_links_to_typed_operations(reference_site: Path) -> None:
    """The landing page has an executable example, task cards and typed methods."""
    html = (reference_site / "api/frames/index.html").read_bytes()
    tree = BeautifulSoup(html, "html.parser")
    article = tree.select_one("article")
    assert article is not None
    cards = article.select(".sd-card .sd-card-title")
    assert [card.get_text(strip=True) for card in cards] == [
        "Frame",
        "Region",
        "Row",
        "Cell",
    ]
    assert "term.frame" in one(article, "div.highlight").get_text()
    assert 2 <= len(article.select("dt.gp-sphinx-api-header")) <= 4
    assert len(article.select("p")) <= 20
    assert "Frame.viewport_row" in article.get_text()
    assert "Frame.at_abs" in article.get_text()


def test_builtin_request_links_to_the_pytest_fixture(reference_site: Path) -> None:
    """Follow the dependency named request from both fixture pages."""
    for fixture in ("vt-factory", "vt-spawn"):
        page = reference_site / "api" / "pytest-plugin" / fixture / "index.html"
        tree = BeautifulSoup(page.read_bytes(), "html.parser")
        links = [
            a["href"]
            for a in tree.select("article a[href]")
            if a.get_text(strip=True) == "request"
        ]
        assert links == [
            "https://docs.pytest.org/en/stable/reference/reference.html#std-fixture-request"
        ]


def test_reference_objects_and_previous_fragments(reference_site: Path) -> None:
    """Canonical signatures and older links locate the same public operation."""
    raw = (reference_site / "objects.inv").read_bytes().split(b"\n", 4)[4]
    symbols = {}
    for row in zlib.decompress(raw).decode().splitlines():
        fields = row.split()
        if len(fields) >= 4 and fields[1].startswith("py:"):
            name, url = fields[0], fields[3]
            symbols[name] = url.replace("$", name)

    probes = {
        "libvt.frame.Frame": "api/frames/",
        "libvt.frame.Frame.viewport_row": "api/frames/",
        "libvt.frame.Frame.find": "api/frames/",
        "libvt.modes.DecMode.SYNC_OUTPUT": "api/modules/",
        "libvt.terminal.Terminal.feed": "api/frames/",
        "libvt.session.Session": "topics/hosting/",
        "libvt.testing.assert_screen": "topics/testing/",
    }
    for name, previous in probes.items():
        url, fragment = symbols[name].split("#")
        target = BeautifulSoup(
            (reference_site / url / "index.html").read_bytes(), "html.parser"
        )
        assert target.select_one("dt.gp-sphinx-api-header[id='" + fragment + "']")
        legacy = BeautifulSoup(
            (reference_site / previous / "index.html").read_bytes(), "html.parser"
        )
        destinations = one(legacy, "#vt-reference-destinations").string
        assert destinations is not None, name
        aliases = json.loads(destinations)
        relative, anchor = aliases[name].split("#")
        assert (reference_site / previous / relative).resolve() == reference_site / url
        assert anchor == fragment
    assert "libvt.contrib.syrupy.vt_snapshot" in symbols
    assert "libvt.contrib.syrupy._explicit_assertion" not in symbols
    assert symbols["libvt.Frame"] == symbols["libvt.frame.Frame"]
    assert symbols["libvt.Style"] == symbols["libvt.style.Style"]
    for old, canonical in (("RgbColor", "RGB"), ("IndexedColor", "Indexed")):
        assert symbols[f"libvt.style.{old}"] == symbols[f"libvt.style.{canonical}"]
    for color, member in (
        ("RGB", "r"),
        ("RGB", "g"),
        ("RGB", "b"),
        ("UnderlineStyle", "CURLY"),
    ):
        name = f"libvt.style.{color}.{member}"
        url, anchor = symbols[name].split("#")
        assert anchor == name
        page = reference_site / url / "index.html"
        assert BeautifulSoup(page.read_bytes(), "html.parser").find("dt", id=anchor)


def test_downstream_exception_links_use_the_published_role(
    reference_site: Path, tmp_path: Path
) -> None:
    """Another Sphinx project can resolve each public error using the exc role."""
    from sphinx.util.inventory import InventoryFile

    from libvt import errors

    exported = [
        name
        for name, value in vars(errors).items()
        if not name.startswith("_")
        and isinstance(value, type)
        and issubclass(value, errors.VtError)
    ]
    assert len(exported) == 18 and "RunTimeout" in exported
    inventory_path = reference_site / "objects.inv"
    inventory = str(inventory_path)
    typed = InventoryFile.loads(inventory_path.read_bytes(), uri="")
    (tmp_path / "conf.py").write_text(
        "project = 'Consumer'\nextensions = ['myst_parser', 'sphinx.ext.intersphinx']\n"
        f"intersphinx_mapping = {{'vt': ('https://docs.example.invalid/', "
        f"{inventory!r})}}\n",
        encoding="utf-8",
    )
    (tmp_path / "index.md").write_text(
        "# Terminal errors\n\n"
        + "\n".join(
            f"- {{external+vt:py:exc}}`libvt.errors.{name}`" for name in exported
        ),
        encoding="utf-8",
    )
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "sphinx",
            "-q",
            "-W",
            "-n",
            "-b",
            "html",
            str(tmp_path),
            str(tmp_path / "_build"),
        ],
        check=True,
    )
    article = BeautifulSoup(
        (tmp_path / "_build/index.html").read_bytes(), "html.parser"
    )
    for name in exported:
        anchor = f"libvt.errors.{name}"
        assert anchor in typed.data.get("py:exception", {})
        link = article.select_one(f'a[href$="#{anchor}"]')
        assert link is not None and link.get_text(strip=True) == anchor


def test_visible_guide_blocks_run_in_a_fresh_namespace(reference_site: Path) -> None:
    """A reader can paste a displayed example without Sphinx's hidden imports."""
    import doctest

    topical = _articles(reference_site, "topics")
    member_examples = {
        "api/observation/observer": (
            "libvt.observation.Observer.initial",
            "libvt.observation.Observer.wait_for",
            "libvt.observation.Observer.wait_for_appearance",
        ),
        "api/frames/frame/locate-viewport-and-history-rows": (
            "libvt.frame.Frame.at_abs",
            "libvt.frame.Frame.viewport",
        ),
        "api/observation/view": ("libvt.observation.View.scroll",),
        "api/terminal/terminal/observe-published-and-working-cells": (
            "libvt.terminal.Terminal.working_frame",
        ),
    }
    page_examples = {
        "api/frames/compare-frames": "changes(before, term.frame, before.revision)",
    }
    member_examples.update(
        {
            "api/terminal/terminal/feed-bytes-and-read-replies": (
                "libvt.terminal.Terminal.take_replies",
            ),
            "api/aio/asyncterminalstream/read-a-prepared-stream": (
                "libvt.aio.AsyncTerminalStream.pump_once",
            ),
        }
    )
    fragments = Path(__file__).resolve().parents[1] / "docs/_ext/reference_examples"
    authored = {
        "api/" + section.split("\n", 1)[0]
        for fragment in fragments.glob("*.md")
        for section in fragment.read_text(encoding="utf-8").split("% example-for: ")[1:]
    }
    documents = [
        *topical,
        *(reference_site / route / "index.html" for route in sorted(authored)),
        *(reference_site / route / "index.html" for route in page_examples),
        *(reference_site / route / "index.html" for route in member_examples),
        reference_site / "api/frames/index.html",
        reference_site / "api/surface/index.html",
        reference_site / "api/module-paths/index.html",
        reference_site / "api/index.html",
        reference_site / "api/style/rgb/index.html",
        reference_site / "api/style/sgr/index.html",
        reference_site / "api/syrupy/vtsnapshotextension/index.html",
        reference_site / "migration/index.html",
    ]
    examples = {}
    executable_files = set()
    for path in dict.fromkeys(documents):
        article = one(BeautifulSoup(path.read_bytes(), "html.parser"), "article")
        route = path.parent.relative_to(reference_site).as_posix()
        if article.select_one(".libvt-pytest-example, .libvt-tmux-example"):
            executable_files.add(route)
        for pre in article.select("div.highlight pre"):
            code = pre.get_text()
            if code.lstrip().startswith(">>>"):
                test = doctest.DocTestParser().get_doctest(
                    code, {}, route, str(path), 0
                )
                outcome = doctest.DocTestRunner().run(test)
                assert outcome.failed == 0, route
                examples[route] = examples.get(route, 0) + 1
    assert authored <= examples.keys() | executable_files
    assert examples["api/surface"] >= 2
    for name in ("buffers", "callbacks", "coordinates", "input", "shell"):
        assert examples[f"topics/{name}"] >= 1
    for route, members in member_examples.items():
        assert examples.get(route, 0) >= len(members), route
        tree = BeautifulSoup(
            (reference_site / route / "index.html").read_bytes(), "html.parser"
        )
        for member in members:
            term = tree.find("dt", id=member)
            assert term is not None, (route, member)
            definition = term.find_next_sibling("dd")
            assert definition is not None, (route, member)
            assert definition.select_one("div.highlight pre"), (route, member)
            assert definition.select_one("a.reference.internal"), (route, member)
    for route, call in page_examples.items():
        tree = BeautifulSoup(
            (reference_site / route / "index.html").read_bytes(), "html.parser"
        )
        assert (
            examples.get(route)
            and call in one(tree, "article div.highlight pre").get_text()
        )
    assert sum(examples.values()) >= 34


def test_home_installs_remain_visible_without_a_picker(reference_site: Path) -> None:
    """Read both install commands on the first visit with scripting disabled."""
    page = BeautifulSoup((reference_site / "index.html").read_bytes(), "html.parser")
    install = page.select_one("article #install")
    assert install is not None and not install.select("details, .tab-content, [hidden]")
    assert [cmd.get_text().strip() for cmd in install.select("pre")] == [
        "$ uv pip install libvt",
        "$ python -m pip install libvt",
    ]


def test_guide_and_module_routes_link_to_their_owners(reference_site: Path) -> None:
    """Check task cards, recipe return paths and exact contextual Python anchors."""
    from urllib.parse import unquote, urlsplit

    wanted = {
        "topics/parsing": [
            f"libvt.parser.Parser.{key}"
            for key in (
                "phase",
                "state",
                "utf8_pending",
                "at_ground_state",
                "set_encoding",
            )
        ],
        "topics/shell": [
            "libvt.frame.Frame.statuses",
            "libvt.frame.StatusMap.most_urgent",
            "libvt.status.ProgramStatus.effective_app",
        ],
        "topics/graphics": [
            "libvt.frame.Frame.graphics",
            "libvt.graphics.Placement.rect",
        ],
        "topics/hosting": ["libvt.session.spawn"],
    }
    for route, targets in wanted.items():
        page = reference_site / route / "index.html"
        tree = one(BeautifulSoup(page.read_bytes(), "html.parser"), "article")
        for anchor in targets:
            link = tree.select_one(f'a.reference[href$="#{anchor}"]')
            assert link, (route, anchor)
            url = urlsplit(attribute(link, "href"))
            target = (page.parent / unquote(url.path) / "index.html").resolve()
            assert BeautifulSoup(target.read_bytes(), "html.parser").find(id=anchor)

    routes = {
        "api": 26,
        "api/core": 6,
        "api/processes": 4,
        "api/protocols": 7,
        "api/testing-replay": 5,
        "api/configuration": 5,
        "api/graphics": 3,
        "api/parser": 3,
        "api/session": 3,
        "api/testing": 3,
        "topics": 4,
        "topics/companions": 4,
        "topics/testing": 4,
        "topics/hosting": 6,
        "project/adr": 2,
        "examples": 28,
        "examples/tmux": 3,
    }
    for route, minimum in routes.items():
        directory = reference_site / route
        article = one(
            BeautifulSoup((directory / "index.html").read_bytes(), "html.parser"),
            "article",
        )
        cards = article.select(".sd-card a.sd-stretched-link")
        assert len(cards) >= minimum, route
        for card in cards:
            href = attribute(card, "href")
            assert (directory / href / "index.html").is_file(), (route, card)
        if route in {"api/graphics", "api/parser", "api/session", "api/testing"}:
            assert article.select_one("p a[href*='examples/']"), route


def test_recipe_sources_and_displayed_return_types(
    reference_site: Path, tmp_path: Path
) -> None:
    """Run the displayed variants and check player references beside each recipe."""
    from libvt.contrib import tmux

    manifest = json.loads((reference_site / "_vt_examples/manifest.json").read_bytes())
    for recipe in manifest["examples"]:
        article = one(
            BeautifulSoup(
                (reference_site / recipe["pageUrl"] / "index.html").read_bytes(),
                "html.parser",
            ),
            "article",
        )
        before_player = one(article, "[data-vt-recipe]").find_all_previous("a")
        assert any(
            "download" in a.get_attribute_list("class")
            or (
                "vt-recipe-meta__link" in a.get_attribute_list("class")
                and attribute(a, "href", "").startswith(
                    "https://github.com/libvt/libvt-python/blob/master/"
                )
                and attribute(a, "href", "").endswith((".py", ".vt-example.json"))
            )
            for a in before_player
        ), recipe["id"]
        assert any(
            attribute(a, "href", "").partition("#")[2].startswith("libvt.")
            for a in before_player
        ), recipe["id"]
        code_blocks = article.select("#complete-runnable-code pre")
        variants = recipe["variants"]
        assert len(code_blocks) == 1, recipe["id"]
        variants_source = [code_blocks[0].get_text()]
        variants_source.extend(
            (reference_site / recipe["pageUrl"] / attribute(link, "href")).read_text(
                encoding="utf-8"
            )
            for link in article.select("#complete-runnable-code a.download")
        )
        for code, variant in zip(variants_source, variants, strict=True):
            payload = json.loads(
                (reference_site / "_vt_examples" / variant["url"]).read_bytes()
            )
            assert code.rstrip() == payload["source"].rstrip(), (
                recipe["id"],
                variant["id"],
            )
            subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, check=True)
            if recipe["id"] == "tmux-control":
                step = payload["steps"][2]
                events = tmux.ControlParser().feed(b"%output %1 received\n")
                actual = type(events[0])
                qualified = f"{actual.__module__}.{actual.__name__}"
                assert step["returnType"] == f"list[{actual.__name__}]"
                assert any(
                    isinstance(ref, list) and ref[2] == qualified
                    for ref in step["returnTypeRefs"]
                )
                assert all(
                    isinstance(ref, str) or ref[2] != "libvt.style.wire"
                    for ref in step["callRefs"]
                )
                assert article.select_one(
                    f'#step-by-step-walkthrough a[href$="#{qualified}"]'
                )
                download_link = article.select_one("a.download")
                if download_link is not None:
                    download = attribute(download_link, "href")
                    source = (reference_site / recipe["pageUrl"] / download).read_text(
                        encoding="utf-8"
                    )
                else:
                    source_href = attribute(
                        one(article, "a.vt-recipe-meta__link"), "href"
                    )
                    prefix = "https://github.com/libvt/libvt-python/blob/master/"
                    assert source_href.startswith(prefix), source_href
                    repo_root = Path(__file__).resolve().parents[1]
                    source = (repo_root / source_href.removeprefix(prefix)).read_text(
                        encoding="utf-8"
                    )
                assert f'returns="{step["returnType"]}"' in source


def test_capture_plan_player_links_the_declared_result(reference_site: Path) -> None:
    """Follow both parts of an addressed command's return type from its player."""
    from typing import get_args, get_origin, get_type_hints

    from libvt.contrib import tmux

    result = get_type_hints(tmux.capture_pane)["return"]
    outer, (inner,) = get_origin(result), get_args(result)
    assert outer is tmux.CaptureCommand and inner is tmux.PaneCapture
    manifest = json.loads((reference_site / "_vt_examples/manifest.json").read_bytes())
    recipe = next(
        entry for entry in manifest["examples"] if entry["id"] == "tmux-control"
    )
    item = reference_site / "_vt_examples" / recipe["variants"][0]["url"]
    step = json.loads(item.read_bytes())["steps"][1]
    assert step["returnType"] == f"{outer.__name__}[{inner.__name__}]"
    page = reference_site / recipe["pageUrl"] / "index.html"
    article = one(BeautifulSoup(page.read_bytes(), "html.parser"), "article")
    for value in (outer, inner):
        public_name = f"libvt.contrib.tmux.{value.__name__}"
        run = next(
            ref
            for ref in step["returnTypeRefs"]
            if isinstance(ref, list) and ref[2] == public_name
        )
        assert run[0] == value.__name__
        assert article.select_one(
            f'#step-by-step-walkthrough a[href$="#{public_name}"]'
        )
        target = reference_site / run[1].split("#")[0] / "index.html"
        assert BeautifulSoup(target.read_bytes(), "html.parser").find(
            "dt", id=public_name
        )


def test_api_signatures_are_visible_on_open(reference_site: Path) -> None:
    """Read every ordinary Python signature without opening a disclosure."""
    pages = _articles(reference_site, "api")
    assert len(pages) > 200
    for path in pages:
        article = one(BeautifulSoup(path.read_bytes(), "html.parser"), "article")
        assert not article.select("details details, details dt.sig"), path
        if article.select("dt.sig"):
            assert article.select_one("div.highlight pre"), path


def test_recipes_publish_each_result_and_alternate_source(reference_site: Path) -> None:
    """Read observed values and run alternative source directly from the article."""
    manifest = json.loads((reference_site / "_vt_examples/manifest.json").read_bytes())
    for entry in manifest["examples"]:
        path = reference_site / entry["pageUrl"] / "index.html"
        article = one(BeautifulSoup(path.read_bytes(), "html.parser"), "article")
        code = article.select_one("#complete-runnable-code")
        assert code and not code.select("details, .tab-content, [hidden]"), path
        primary, *alternates = entry["variants"]
        payload = json.loads(
            (reference_site / "_vt_examples" / primary["url"]).read_bytes()
        )
        assert one(code, "pre").get_text().rstrip() == payload["source"].rstrip()
        downloads = code.select("a.download")
        assert [node.get_text() for node in downloads] == [
            f"Run {v['label']}" for v in alternates
        ]

        sections = article.select("#step-by-step-walkthrough > section")
        for step, section in zip(payload["steps"][1:], sections, strict=True):
            output = section.select_one(".vt-step-result pre")
            assert output is not None, (path, step["index"])
            assert not output.find_parent(["details", "summary"])
            assert not output.find_parent(attrs={"hidden": True})
            assert all(key in output.get_text() for key in step["result"]), (path, step)
            trace = section.select_one("a.vt-step-transcript")
            if len(json.dumps(step["result"], ensure_ascii=False)) > 180:
                assert trace is not None, (path, step["index"])
            if trace is not None:
                assert json.loads((path.parent / trace["href"]).read_bytes()) == payload

    for path in reference_site.rglob("*.html"):
        article = BeautifulSoup(path.read_bytes(), "html.parser").select_one("article")
        if article:
            for disclosure in article.select("details, summary"):
                assert disclosure.find_parent(class_="vt-player"), path
                owner = (
                    disclosure if disclosure.name == "details" else disclosure.parent
                )
                assert owner is not None, path
                owned = set(owner.get_attribute_list("class"))
                assert owned & {"vt-trace", "vt-picker"}, path


def test_object_graph_connects_runtime_owners_and_companions(
    reference_site: Path,
) -> None:
    """The same labeled paths and local destinations work in both orientations."""
    from urllib.parse import urlsplit

    route = reference_site / "topics/object-graph"
    article = one(
        BeautifulSoup((route / "index.html").read_bytes(), "html.parser"), "article"
    )
    expected = {
        "read-a-frame": (4, 3),
        "runtime-owners": (7, 7),
        "integration-layers": (6, 3),
    }
    assert [g["id"] for g in article.select("div.vt-object-graph")] == list(expected)
    for graph_id, (node_count, edge_count) in expected.items():
        graph = article.find(id=graph_id)
        assert graph is not None, graph_id
        assert len(article.find_all(id=graph_id)) == 1
        horizontal, portrait = graph.find_all("svg")
        for diagram in (horizontal, portrait):
            assert diagram["role"] == "group" and diagram.find(
                id=diagram["aria-labelledby"]
            )
            assert len(diagram.find_all("a")) == node_count
            assert len(diagram.select("path.vt-graph__edge[marker-end]")) == edge_count
            assert len(diagram.select("text.vt-graph__verb")) == edge_count
        assert [a["href"] for a in horizontal.find_all("a")] == [
            a["href"] for a in portrait.find_all("a")
        ]
        for link in horizontal.find_all("a"):
            url = urlsplit(attribute(link, "href"))
            assert not url.netloc
            destination = (route / url.path / "index.html").resolve()
            assert destination.is_file()
            if url.fragment:
                assert BeautifulSoup(destination.read_bytes(), "html.parser").find(
                    id=url.fragment
                )
    for directory in (
        "",
        "api",
        "topics",
        "topics/companion-gui",
        "topics/companion-scanner",
        "topics/companion-mux",
    ):
        tree = BeautifulSoup(
            (reference_site / directory / "index.html").read_bytes(), "html.parser"
        )
        assert tree.select_one("article a[href$='object-graph/']"), directory


def test_optional_modules_keep_canonical_targets(
    reference_site: Path,
) -> None:
    """Every public module and optional contrib symbol has a reference entry."""
    from sphinx.util.inventory import InventoryFile

    inventory = InventoryFile.loads(
        (reference_site / "objects.inv").read_bytes(), uri=""
    )
    from tests.test_libvt import _public_modules

    owners = inventory.data["py:module"]
    assert _public_modules() <= owners.keys()
    for owner, symbol, role in (
        ("libvt.contrib.pytest", "vt_factory", "py:fixture"),
        ("libvt.contrib.accelerator", "select", "py:function"),
    ):
        assert owner in owners
        objects = inventory.data[role]
        name = f"{owner}.{symbol}"
        directory, _ = objects[name].uri.split("#")
        page = BeautifulSoup(
            (reference_site / directory / "index.html").read_bytes(), "html.parser"
        )
        assert page.find(id=name)


def test_card_links_include_their_visible_titles(reference_site: Path) -> None:
    """A reader can find every stretched link by the card's visible title."""
    total = 0
    for path in reference_site.rglob("*.html"):
        source = path.read_bytes()
        if b"sd-stretched-link" not in source:
            continue
        article = BeautifulSoup(source, "html.parser").select_one("article")
        if article is None:
            continue
        for card in article.select(".sd-card"):
            title = card.select_one(".sd-card-title")
            link = card.select_one("a.sd-stretched-link")
            if title is None or link is None:
                continue
            visible = " ".join(title.stripped_strings)
            accessible = attribute(link, "aria-label", "") or " ".join(
                link.stripped_strings
            )
            assert visible.casefold() in accessible.casefold(), (
                path,
                visible,
                accessible,
            )
            total += 1
    assert total > 450


def test_downloaded_javascript_example_matches_the_page(
    reference_site: Path, tmp_path: Path
) -> None:
    """Run both the extracted files and a fresh copy of the displayed consumer."""
    import shutil
    import zipfile

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to run the ESM companion")
    directory = reference_site / "topics/companion-port"
    article = BeautifulSoup((directory / "index.html").read_bytes(), "html.parser")
    link = article.select_one("article a.download[href$='.zip']")
    assert link
    with zipfile.ZipFile(directory / attribute(link, "href")) as archive:
        assert set(archive.namelist()) == {"LICENSE", "read-screen.mjs", "port.mjs"}
        archive.extractall(tmp_path)
    consumer = tmp_path / "read-screen.mjs"
    displayed = one(article, "article div.highlight-javascript pre").get_text()
    assert displayed.startswith('import { Terminal } from "./port.mjs";')
    assert consumer.read_text(encoding="utf-8") == displayed
    expected = "界A\nwidths 2, 0, 1\nreply 1b5b313b3452\n"
    for entry in (consumer, tmp_path / "pasted.mjs"):
        if entry != consumer:
            entry.write_text(displayed, encoding="utf-8")
        output = subprocess.check_output([node, entry], cwd=tmp_path)
        assert output.decode("utf-8") == expected
    assert expected.strip() in one(article, "article").get_text()


def test_reference_types_display_declared_fields_and_generic_arguments(
    reference_site: Path,
) -> None:
    """Read and follow declared public types in the normal API signatures."""
    for path in (reference_site / "api").rglob("index.html"):
        raw = path.read_bytes()
        if b"ForwardRef" in raw:
            headers = BeautifulSoup(raw, "html.parser").select("article dt[id]")
            assert all("ForwardRef" not in h.get_text(strip=True) for h in headers), (
                path
            )

    def signature(route: str, name: str) -> Tag:
        page = BeautifulSoup(
            (reference_site / "api" / route / "index.html").read_bytes(), "html.parser"
        )
        header = page.find("dt", id=name)
        assert header is not None
        displayed = header.select_one(
            ".gp-sphinx-api-layout--desktop .gp-sphinx-api-signature"
        )
        assert isinstance(displayed, Tag)
        return displayed

    feature = signature("backends/feature", "libvt.backends.Feature.TERMIOS")
    red = signature("style/ansicolor", "libvt.style.AnsiColor.RED")
    assert feature.get_text(strip=True).removesuffix("¶") == "Feature.TERMIOS='termios'"
    assert red.get_text(strip=True).removesuffix("¶") == "AnsiColor.RED=1"

    for module, name in (
        ("aio/ptyoptions", "aio.PtyOptions"),
        ("frames/rect", "frame.Rect"),
        ("session/spawnoptions", "session.SpawnOptions"),
        ("session/runoptions", "session.RunOptions"),
    ):
        field = signature(module, f"libvt.{name}.rows")
        assert field.get_text(strip=True).removesuffix("¶").endswith("rows:int")
    for owner, field, target in (
        ("aio/ptyoptions", "aio.PtyOptions.cell_pixels", "frame.CellPixels"),
        ("aio/ptyoptions", "aio.PtyOptions.profile", "config.Profile"),
        ("aio/ptyoptions", "aio.PtyOptions.tty_mode", "aio.TtyMode"),
        ("session/spawnoptions", "session.SpawnOptions.backend", "backends.Backend"),
        ("session/spawnoptions", "session.SpawnOptions.on_event", "events.Event"),
    ):
        span = signature(owner, "libvt." + field)
        assert span.select_one(f'a[href$="#libvt.{target}"]'), span.get_text()
    observer = signature("aio/asyncobserver", "libvt.aio.AsyncObserver.wait_for")
    assert observer.select_one('a[href$="#libvt.observation.Condition"]')
    for method in ("resolve_rgb", "colors"):
        span = signature("style/appearance", f"libvt.style.Appearance.{method}")
        assert (
            len(
                span.select('a[href$="#libvt.config.RGB"], a[href$="#libvt.style.RGB"]')
            )
            == 2
        )

    style = BeautifulSoup(
        (reference_site / "api/style/style/index.html").read_bytes(), "html.parser"
    )
    assert style.select_one('article dd p a[href$="#libvt.style.RGB"]')
    command = signature(
        "tmux/controlclient", "libvt.contrib.tmux.ControlClient.execute"
    )
    compact = "".join(command.stripped_strings)
    assert "(plan:CaptureCommand[T])→T" in compact
    assert command.select_one('a[href$="#libvt.contrib.tmux.CaptureCommand"]')


def test_downstream_syrupy_fixture_and_function_share_the_public_target(
    reference_site: Path, tmp_path: Path
) -> None:
    """Pytest's fixture role and the earlier function role both resolve downstream."""
    inventory = str(reference_site / "objects.inv")
    (tmp_path / "conf.py").write_text(
        "project = 'Fixture consumer'\n"
        "extensions = ['myst_parser', 'sphinx.ext.intersphinx', "
        "'sphinx_autodoc_pytest_fixtures']\n"
        "intersphinx_mapping = {'vt': ('https://docs.example.invalid/', "
        f"{inventory!r})}}\n",
        encoding="utf-8",
    )
    symbol = "libvt.contrib.syrupy.vt_snapshot"
    (tmp_path / "index.md").write_text(
        "# Snapshot fixture\n\n"
        f"{{external+vt:py:fixture}}`{symbol}`\n\n"
        f"{{external+vt:py:func}}`{symbol}`\n\n"
        "{external+vt:py:fixture}`libvt.contrib.pytest.vt_terminal`\n",
        encoding="utf-8",
    )
    out = tmp_path / "_build"
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "sphinx",
            "-n",
            "-W",
            "-q",
            "-b",
            "html",
            str(tmp_path),
            str(out),
        ],
        check=True,
    )
    article = BeautifulSoup((out / "index.html").read_bytes(), "html.parser")
    links = article.select(f'a.external[href$="#{symbol}"]')
    assert len(links) == 2
    assert links[0].select_one("code.py-fixture") and links[1].select_one(
        "code.py-func"
    )
    assert links[0]["href"] == links[1]["href"]
    page = reference_site / "api/syrupy/vt-snapshot/index.html"
    assert BeautifulSoup(page.read_bytes(), "html.parser").find("dt", id=symbol)


def test_fixture_examples_run_from_the_displayed_imports(
    reference_site: Path, tmp_path: Path
) -> None:
    """A fresh pytest consumer saves and verifies all displayed fixture examples."""
    paths = sorted((reference_site / "api/pytest-plugin").rglob("index.html"))
    paths.append(reference_site / "api/syrupy/vt-snapshot/index.html")
    collected = []
    for source in paths:
        tree = BeautifulSoup(source.read_bytes(), "html.parser")
        example = tree.select_one("article .libvt-pytest-example")
        if example is None:
            continue
        if source.parent.name in {"asyncprocessfactory", "ptyfactory"}:
            assert tree.select_one('article dt[id$=".__call__"]'), source
        if source.parent.name == "vt-tmux":
            signature = one(tree, "article dt.sig").get_text(strip=True)
            assert "→TmuxServer" in signature, signature
        assert not tree.select("article dl.py.fixture div.highlight pre"), source
        code = "\n\n".join(
            pre.get_text() for pre in example.select("div.highlight pre")
        )
        dst = tmp_path / ("test_" + source.parent.name.replace("-", "_") + ".py")
        dst.write_text(code + "\n", encoding="utf-8")
        collected.append(dst)
    assert len(collected) == 15
    import shutil

    expected = len(collected) - (2 if os.name == "nt" else 0)
    if not shutil.which("tmux"):
        expected -= 2
    args = [sys.executable, "-I", "-m", "pytest", "-q", "--disable-warnings"]
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"}
    }
    for flags in (["--snapshot-update"], []):
        run = subprocess.run(
            [*args, *flags], cwd=tmp_path, capture_output=True, env=env, check=False
        )
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert f"{expected} passed".encode() in run.stdout, run.stdout
    (snapshot,) = tmp_path.rglob("*.ambr")
    assert "界OK" in snapshot.read_text(encoding="utf-8")
    changed = tmp_path / "test_vt_snapshot.py"
    changed.write_text(
        changed.read_text(encoding="utf-8").replace("界OK", "界NO"), encoding="utf-8"
    )
    red = subprocess.run(
        [*args, changed.name], cwd=tmp_path, capture_output=True, env=env, check=False
    )
    assert red.returncode == 1 and b"1 failed" in red.stdout


def test_snapshot_guides_route_to_the_downloaded_pytest_case(
    reference_site: Path, tmp_path: Path
) -> None:
    """Follow the snapshot task from either guide and run the supplied file."""
    fixture_route = "api/syrupy/vt-snapshot"
    fragment = "save-a-snapshot-with-pytest"
    for route in ("quickstart", "examples/testing/syrupy-snapshots"):
        path = reference_site / route / "index.html"
        guide = BeautifulSoup(path.read_bytes(), "html.parser")
        link = guide.select_one(f'article a[href$="{fixture_route}/#{fragment}"]')
        assert link is not None, route

    directory = reference_site / fixture_route
    page = BeautifulSoup((directory / "index.html").read_bytes(), "html.parser")
    assert page.select_one(f"article #{fragment}") is not None
    download = page.select_one('article a.download[href$="/fixture_usage.py"]')
    assert download is not None
    href = download["href"]
    assert isinstance(href, str)
    fixture = tmp_path / "fixture_usage.py"
    fixture.write_bytes((directory / href).read_bytes())
    target = f"{fixture.name}::test_saved_snapshot"
    advertised = page.select_one("article .highlight-console pre")
    assert advertised is not None
    assert advertised.get_text().strip().splitlines() == [
        f"$ python -m pytest {target} --snapshot-update",
        f"$ python -m pytest {target}",
    ]

    command = [sys.executable, "-I", "-m", "pytest", "-q", target]
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"}
    }
    for options in (["--snapshot-update"], []):
        result = subprocess.run(
            [*command, *options],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0 and b"1 passed" in result.stdout, result.stdout
    assert "界OK" in (tmp_path / "__snapshots__/fixture_usage.ambr").read_text(
        encoding="utf-8"
    )


def test_live_tmux_reference_uses_the_downloaded_client(
    reference_site: Path, tmp_path: Path
) -> None:
    """Five public tmux operations appear in the runnable file and acknowledge input."""
    import shutil

    routes = (
        "connect",
        "controlclient",
        "panecontrol",
        "paneobserver",
        "windowcapture",
    )
    scripts = set()
    for route in routes:
        page = reference_site / "api/tmux" / route / "index.html"
        tree = BeautifulSoup(page.read_bytes(), "html.parser")
        blocks = tree.select("article .libvt-tmux-example div.highlight pre")
        assert len(blocks) == 2
        anchor = one(tree, 'article a.download[href$="tmux_demo.py"]')
        path = (page.parent / attribute(anchor, "href")).resolve()
        assert blocks[1].get_text().strip() in path.read_text(encoding="utf-8")
        scripts.add(path)
    (script,) = scripts
    if not shutil.which("tmux"):
        pytest.skip("tmux unavailable on this host")
    result = subprocess.run(
        [sys.executable, "-I", str(script)],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=45,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.splitlines()[-2:] == [
        b"%0 Saved Ada",
        b"Visible in window True",
    ]


def test_api_sidebar_depth_and_operation_breadcrumbs(reference_site: Path) -> None:
    """API navigation stays capped at module level while keeping active highlights."""
    api_home = BeautifulSoup(
        (reference_site / "api/index.html").read_bytes(), "html.parser"
    )
    toc_links = [a.get_text(strip=True) for a in api_home.select(".toc-tree a")]
    assert [
        name
        for name in (
            "Top-level package",
            "Core",
            "Processes & Streams",
            "Protocols & Parsing",
            "Testing & Replay",
            "Configuration & Runtime",
        )
        if name in toc_links
    ] == [
        "Top-level package",
        "Core",
        "Processes & Streams",
        "Protocols & Parsing",
        "Testing & Replay",
        "Configuration & Runtime",
    ]
    assert not api_home.select(".sidebar-tree li.toctree-l4")

    op_page = (
        reference_site / "api/terminal/terminal/feed-bytes-and-read-replies/index.html"
    )
    tree = BeautifulSoup(op_page.read_bytes(), "html.parser")
    assert not tree.select(".sidebar-tree li.toctree-l4")
    current = one(tree, ".sidebar-tree li.current-page > a")
    assert current.get_text(strip=True) == "Terminal"
    article_text = one(tree, "article").get_text(" ", strip=True)
    assert "API Reference / Core / Terminal / Terminal" in article_text


def test_sidebar_brand_shows_version_and_history_renders_changes(
    reference_site: Path,
) -> None:
    """Sidebar brand displays the package version and history renders CHANGES."""
    import libvt

    home = BeautifulSoup((reference_site / "index.html").read_bytes(), "html.parser")
    brand = one(home, ".sidebar-brand-text")
    assert brand.get_text(strip=True) == f"libvt {libvt.__version__} documentation"

    history_page = BeautifulSoup(
        (reference_site / "history/index.html").read_bytes(), "html.parser"
    )
    history_text = one(history_page, "article").get_text(" ", strip=True)
    assert f"libvt {libvt.__version__}" in history_text
    assert "libvt 0.0.1a8" in history_text
    assert "complete CHANGES file" not in history_text


def test_llms_exports_have_no_unresolved_directives(reference_site: Path) -> None:
    """Generated .md twins and llms-full.txt contain resolved docs cleanly."""
    import re

    unresolved_fence_re = re.compile(r"```\{(?:eval-rst|include|toctree|vt-player)\}")
    unresolved_rst_re = re.compile(
        r"^\s*\.\.\s+(?:auto(?:method|function|class|exception|data|property|attribute|fixture)|include)::",
        re.MULTILINE,
    )
    unresolved_colon_re = re.compile(r":::\{(?:py:|vt-player)")
    unresolved_role_re = re.compile(r"\{(?:py:[a-z]+|doc|ref|fixture)\}`")
    inline_span_re = re.compile(r"(`+)([^`\n]+?)\1")
    md_link_re = re.compile(r"\[[^\]\n]+\]\([^)\n]+\)")

    md_twins = [
        path
        for path in sorted(reference_site.rglob("*.md"))
        if "_sources" not in path.parts and "_downloads" not in path.parts
    ]
    assert md_twins
    targets = [*md_twins, reference_site / "llms-full.txt"]
    for path in targets:
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        assert not unresolved_fence_re.search(text), path
        assert not unresolved_colon_re.search(text), path
        in_fence: str | None = None
        for line in text.splitlines():
            stripped = line.strip()
            if in_fence is None:
                if stripped.startswith("```"):
                    in_fence = stripped[: len(stripped) - len(stripped.lstrip("`"))]
                else:
                    assert "¶" not in line, (path, line)
                    assert "[source]" not in line, (path, line)
                    assert not unresolved_rst_re.match(line), (path, line)
                    assert not unresolved_role_re.search(line), (path, line)
                    for span in inline_span_re.finditer(line):
                        assert not md_link_re.search(span.group(2)), (path, line)
            elif stripped == in_fence:
                in_fence = None

    feed_twin = reference_site / "api/terminal/terminal/feed-bytes-and-read-replies.md"
    assert feed_twin.is_file()
    feed_text = feed_twin.read_text(encoding="utf-8")
    assert "Terminal.feed(data: Buffer" in feed_text
    assert "Terminal.take_replies()" in feed_text
    assert feed_text.count("Terminal.feed(data: Buffer") == 1

    # Verify dirhtml link adjustment and preserved object-graph diagrams.
    assert "(api/terminal/terminal/" in (reference_site / "quickstart.md").read_text(
        encoding="utf-8"
    )
    assert "(process/" in (reference_site / "api/session/spawn.md").read_text(
        encoding="utf-8"
    )
    assert "Terminal publishes Frame" in (
        reference_site / "topics/object-graph.md"
    ).read_text(encoding="utf-8")

    llms_full = (reference_site / "llms-full.txt").read_text(encoding="utf-8")
    assert "Source: https://libvt.git-pull.com/" in llms_full
    assert "Terminal.feed(data: Buffer" in llms_full
    assert "libvt.terminal.render(" in llms_full
    assert "](https://libvt.git-pull.com/" in llms_full

    # Outside code fences, llms-full.txt must not carry relative ../ links or dup H1s.
    sections = llms_full.split("\n---\n\n")
    for section in sections:
        section_lines = section.splitlines()
        if not section_lines:
            continue
        title = section_lines[0].removeprefix("# ").strip()
        in_fence = None
        h1_checked = False
        for line in section_lines[2:]:
            stripped = line.strip()
            if in_fence is None:
                if stripped.startswith("```"):
                    in_fence = stripped[: len(stripped) - len(stripped.lstrip("`"))]
                    continue
                assert "](../" not in line, (title, line)
                if not h1_checked and stripped and not re.match(r"^\d+\.\s+", stripped):
                    h1_checked = True
                    assert stripped != f"# {title}", title
            elif stripped == in_fence:
                in_fence = None
