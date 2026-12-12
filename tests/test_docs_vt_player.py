"""Tests for the async ``vt-player`` schema, runner, static store, and API examples."""

from __future__ import annotations

import html
import importlib.util
import json
import os
import pathlib
import re
import runpy
import sys
import types
import typing as t

import docutils.utils
import pytest
from docutils import nodes

from docs._ext.vt_examples import (
    _collect_grouped_recipes,
    _documented_py_modules,
    render_examples_index_markdown,
)
from docs._ext.vt_player import (
    DemoExample,
    DemoStep,
    _enrich_store_for_sphinx,
    _inject_player_no_flicker,
    _render_picker_from_manifest,
    render_player_from_bootstrap,
    render_player_html,
)
from docs._ext.vt_player_runner import (
    CompiledVariant,
    ExampleSpec,
    compile_all,
    compile_variant,
    discover_example_specs,
    variant_requirements_met,
    write_static_store,
)
from docs._ext.vt_player_schema import (
    SCHEMA_VERSION,
    DemoVariant,
    export_json_schema,
    has_pydantic,
    validate_example_payload_dict,
    validate_manifest_dict,
    validate_with_pydantic,
)
from docs._ext.vt_reference import _page_examples

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _variant_marks(requires: tuple[str, ...]) -> list[pytest.MarkDecorator]:
    """Translate ``requires`` strings into ``pytest.mark.skipif`` markers."""
    marks: list[pytest.MarkDecorator] = []
    if "posix" in requires:
        marks.append(
            pytest.mark.skipif(
                sys.platform == "win32",
                reason="POSIX PTY example requires a POSIX platform",
            )
        )
    if "syrupy" in requires:
        marks.append(
            pytest.mark.skipif(
                importlib.util.find_spec("syrupy") is None,
                reason="syrupy extra not installed",
            )
        )
    if "pytest" in requires:
        marks.append(
            pytest.mark.skipif(
                importlib.util.find_spec("pytest") is None,
                reason="pytest extra not installed",
            )
        )
    return marks


def _build_variant_params() -> list[t.Any]:
    """Build parameterized ``pytest.param`` entries for every example variant."""
    params: list[t.Any] = []
    for spec in discover_example_specs():
        marks = _variant_marks(spec.requires)
        params.extend(
            pytest.param(
                spec,
                variant,
                id=f"{spec.id}--{variant.id}",
                marks=marks,
            )
            for variant in spec.variants
        )
    return params


_VARIANT_PARAMS = _build_variant_params()


def _compile_default(example_id: str) -> CompiledVariant:
    """Compile the default variant of *example_id*."""
    spec = next(s for s in discover_example_specs() if s.id == example_id)
    return compile_variant(spec, spec.variants[0])


@pytest.mark.parametrize(("spec", "variant"), _VARIANT_PARAMS)
def test_authored_example_variant_executes_and_validates(
    spec: ExampleSpec,
    variant: DemoVariant,
    tmp_path: pathlib.Path,
) -> None:
    """Compile each ``(example, variant)``, verify Schema v1, and run via ``runpy``."""
    compiled = compile_variant(spec, variant, use_cache=False)
    ex = compiled.example
    payload = compiled.payload

    # Verbatim execution of displayed code
    script_path = tmp_path / f"{spec.id}_{variant.id}.py"
    script_path.write_text(ex.source, encoding="utf-8")
    runpy.run_path(str(script_path))

    # Schema validation and line bounds
    validate_example_payload_dict(payload)
    links = t.cast("list[str]", payload["links"])
    step_payloads = t.cast("list[dict[str, object]]", payload["steps"])
    n_lines = len(ex.source.splitlines())
    assert len(ex.steps) >= 2
    for step in ex.steps:
        if step.index == 0:
            assert step.lines == (0, 0)
        else:
            start, end = step.lines
            assert 1 <= start <= end <= n_lines

        # Verify run-encoded terminal frames preserve exact column width
        total_span = sum(cell.span for row in step.frame.grid for cell in row)
        assert total_span == step.frame.rows * step.frame.cols

        # Decode view.grid using the exact rules of vt-player.js
        view = t.cast("dict[str, object]", step_payloads[step.index]["view"])
        if view.get("kind") == "terminal":
            v_cols = t.cast("int", view["cols"])
            v_grid = t.cast("list[list[object]]", view["grid"])
            for r_idx, row_runs in enumerate(v_grid):
                decoded: list[tuple[str, str | None, int]] = []
                col_pos = 0
                for run in row_runs:
                    if isinstance(run, str):
                        for ch in run:
                            decoded.append((ch, None, 1))
                            col_pos += 1
                    else:
                        assert isinstance(run, list)
                        r_text = t.cast("str", run[0])
                        r_lid = t.cast("int", run[2]) if len(run) >= 3 else -1
                        r_href = links[r_lid] if r_lid >= 0 else None
                        if len(run) in (2, 3):
                            for ch in r_text:
                                decoded.append((ch, r_href, 1))
                                col_pos += 1
                        else:
                            assert len(run) == 4
                            r_span = t.cast("int", run[3])
                            decoded.append((r_text, r_href, r_span))
                            col_pos += r_span
                assert col_pos <= v_cols
                while col_pos < v_cols:
                    decoded.append((" ", None, 1))
                    col_pos += 1
                expected = [
                    (c.text or " ", c.hyperlink, c.span) for c in step.frame.grid[r_idx]
                ]
                assert decoded == expected
                decoded_line = "".join(t_ for t_, _, _ in decoded).rstrip(" ")
                assert decoded_line == step.frame.lines[r_idx].rstrip(" ")

    # Determinism check
    if spec.deterministic:
        second = compile_variant(spec, variant, use_cache=False)
        assert second.digest8 == compiled.digest8
        assert second.payload == payload


def test_default_walkthrough_steps_match_real_terminal() -> None:
    """Verify every step in the default ``walkthrough`` example."""
    recording = _compile_default("walkthrough").example
    assert recording.rows == 6
    assert recording.cols == 34
    assert len(recording.steps) == 9

    step2 = recording.steps[2]
    assert step2.frame.lines[:3] == (
        "libvt VT500",
        "✓ parser   ready",
        "  build    running 40%",
    )
    assert (step2.frame.cursor_row, step2.frame.cursor_col) == (2, 22)

    step4 = recording.steps[4]
    assert json.loads(step4.result_json)["reply"] == r"b'\x1b[3;21R'"

    step5 = recording.steps[5]
    assert step5.frame.inspect_cells == ((1, 11),)
    assert step5.frame.grid[1][11].text == "r"
    assert "is-ul-curly" in step5.frame.grid[1][11].classes

    step6 = recording.steps[6]
    hold = json.loads(step6.result_json)
    assert hold["sync_mode"] is True
    assert hold["committed_row_3"] == ""
    assert hold["working_row_3"] == " STATUS  2/2 checks passed"

    step7 = recording.steps[7]
    assert step7.frame.sync_active is False
    assert (
        json.loads(step7.result_json)["committed_row_3"] == " STATUS  2/2 checks passed"
    )


def test_specialized_views_and_terminal_states() -> None:
    """Verify CJK cells, tmux, variants, graphics overlays, and polymorphic views."""
    cjk = _compile_default("assert-screen-box").example
    row0 = cjk.steps[3].frame.grid[0]
    assert row0[0].text == "日" and row0[0].span == 2
    assert row0[1].text == "本" and row0[1].span == 2
    assert sum(cell.span for cell in row0) == 8

    tmux_ex = _compile_default("tmux-composite").example
    assert tmux_ex.steps[3].frame.lines == ("BUILD PASS│logs: ok", "          │")

    # Scrollback reflow vs no-reflow variant
    scroll_spec = next(
        s for s in discover_example_specs() if s.id == "scrollback-reflow"
    )
    reflow_ex = compile_variant(scroll_spec, scroll_spec.variants[0]).example
    noreflow_ex = compile_variant(scroll_spec, scroll_spec.variants[1]).example
    assert reflow_ex.steps[2].frame.lines[0] == "01 boot"
    assert len(reflow_ex.steps[3].frame.inspect_cells) == 5
    assert reflow_ex.steps[4].frame.cols == 16
    assert noreflow_ex.steps[-1].frame.lines != reflow_ex.steps[-1].frame.lines

    deltas_ex = _compile_default("incremental-deltas").example
    assert json.loads(deltas_ex.steps[2].result_json)["dirty_rows"] == [0, 1, 2]
    assert json.loads(deltas_ex.steps[3].result_json)["dirty_rows"] == [2]

    osc_ex = _compile_default("osc-events-export").example
    assert json.loads(osc_ex.steps[1].result_json)["events"] == [
        "TitleChanged",
        "Bell",
    ]
    assert (
        json.loads(osc_ex.steps[2].result_json)["hyperlink_uri"]
        == "https://libvt.git-pull.com"
    )
    osc_row = osc_ex.steps[2].frame.grid[0]
    for c in range(10):
        assert osc_row[c].hyperlink == "https://libvt.git-pull.com"
    assert osc_row[10].hyperlink is None

    # Polymorphic view kinds and graphics placement boxes
    gfx_ex = _compile_default("graphics-placements").example
    assert len(gfx_ex.steps[-1].frame.graphics) >= 2

    diff_ex = _compile_default("testing-diffs").example
    assert any((st.view_dict or {}).get("kind") == "diff" for st in diff_ex.steps)

    bytes_ex = _compile_default("parser-chunking").example
    assert any((st.view_dict or {}).get("kind") == "bytes" for st in bytes_ex.steps)

    events_ex = _compile_default("status-osc-7501").example
    assert any((st.view_dict or {}).get("kind") == "events" for st in events_ex.steps)


def test_pydantic_schema_validation_and_export(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Pydantic Draft 2020-12 export and pure-stdlib fallback."""
    manifest, items = compile_all()
    payloads = [item.payload for item in items]

    validate_manifest_dict(manifest)
    for payload in payloads:
        validate_example_payload_dict(payload)

    if importlib.util.find_spec("pydantic") is not None:
        assert has_pydantic() is True
        validate_with_pydantic(manifest, payloads)
        schema = export_json_schema()
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        defs = t.cast("dict[str, object]", schema["$defs"])
        assert "Manifest" in defs
        assert "ExamplePayload" in defs
    else:
        assert has_pydantic() is False

    # Verify headless/test-pypy fallback when pydantic is unavailable
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setitem(sys.modules, "pydantic.json_schema", None)
    assert has_pydantic() is False
    validate_with_pydantic(manifest, payloads)
    fallback_schema = export_json_schema()
    assert fallback_schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    fb_defs = t.cast("dict[str, object]", fallback_schema["$defs"])
    assert "Manifest" in fb_defs
    assert "ExamplePayload" in fb_defs


def test_all_api_modules_have_examples() -> None:
    """Every module in the reference has a recipe or a runnable API example."""
    covered: set[str] = set()
    for spec in discover_example_specs():
        covered.update(spec.modules)
        covered.add(spec.primary_module)

    # These short examples run on the corresponding API pages.
    examples = _page_examples()
    for module, route in (
        ("libvt.unicode", "unicode/width"),
        ("libvt.contrib.accelerator", "accelerator/select"),
    ):
        assert f">>> from {module} import " in examples[route]
        covered.add(module)

    assert _documented_py_modules() == covered


@pytest.mark.parametrize("live", [False, True], ids=["store", "live"])
def test_example_cache_publishes_complete_items(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, live: bool
) -> None:
    """Another builder can read the item as soon as its filename appears."""
    from docs._ext import vt_player_runner as runner

    spec = next(s for s in discover_example_specs() if s.id == "walkthrough")
    variant = spec.variants[0]
    monkeypatch.setattr(runner, "CACHE_DIR", tmp_path)

    def write(path: pathlib.Path, data: str, *, encoding: str) -> int:
        with path.open("w", encoding=encoding) as stream:
            # A parallel reader checks the cache after open and before write.
            for visible in tmp_path.glob("*.json"):
                json.loads(visible.read_bytes())
            return stream.write(data)

    monkeypatch.setattr(pathlib.Path, "write_text", write)
    build = compile_variant if live else runner.compile_store_item
    first = build(spec, variant)
    (published,) = tmp_path.glob("*.json")
    assert json.loads(published.read_bytes())["payload"] == first.payload
    assert runner.compile_store_item(spec, variant).digest8 == first.digest8


def test_home_picker_indexes_the_gallery_recipe_names() -> None:
    """A recipe is findable by its URL slug, gallery heading and published title."""
    builder = types.SimpleNamespace(format="html", get_target_uri=str)
    app = types.SimpleNamespace(env=types.SimpleNamespace(), builder=builder)
    manifest, _ = _enrich_store_for_sphinx(app)
    entries = t.cast("list[dict[str, object]]", manifest["examples"])
    picker = _render_picker_from_manifest(manifest, "walkthrough")
    terms = {
        slug: html.unescape(value)
        for slug, value in re.findall(
            r'data-vt-example-opt="([^"]+)"\s+data-search="([^"]*)"', picker
        )
    }
    gallery = render_examples_index_markdown(_collect_grouped_recipes())
    gallery_terms = {
        html.unescape(value)
        for value in re.findall(r'data-vt-recipe-search="([^"]*)"', gallery)
    }
    assert set(terms.values()) == gallery_terms
    for entry in entries:
        slug = str(entry["id"])
        for field in ("id", "title", "navTitle", "recipeTitle", "topic"):
            assert str(entry[field]).lower() in terms[slug], (slug, field)
    graphics = terms["graphics-placements"]
    assert "locate sixel and kitty images" in graphics
    assert "placements" in graphics
    assert "graphics-placements" not in terms["walkthrough"]


def test_static_store_emission_and_bootstrap(tmp_path: pathlib.Path) -> None:
    """Verify static store files, SSR views, variant buttons, and compact injection."""
    manifest, items = write_static_store(tmp_path)
    assert manifest["schemaVersion"] == SCHEMA_VERSION
    assert (tmp_path / "schema.v1.json").is_file()
    assert (tmp_path / "manifest.json").is_file()

    disk_manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest_dict(disk_manifest)
    manifest_examples = t.cast("list[dict[str, object]]", disk_manifest["examples"])
    assert len(manifest_examples) == len({item.spec.id for item in items})

    for item in items:
        item_file = tmp_path / pathlib.PurePosixPath(item.rel_url)
        assert item_file.is_file()
        disk_payload = json.loads(item_file.read_text(encoding="utf-8"))
        assert disk_payload == item.payload
        validate_example_payload_dict(disk_payload)

    # SSR bootstrap HTML contains manifest + default payload only
    specs = discover_example_specs()
    default_compiled = compile_variant(specs[0], specs[0].variants[0])
    rendered = render_player_from_bootstrap(
        manifest=manifest,
        initial_example=default_compiled.example,
        initial_payload=default_compiled.payload,
        store_base="_vt_examples",
    )
    assert "data-vt-picker" in rendered
    assert "data-vt-picker-input" in rendered
    assert "data-vt-random" in rendered
    manifest_ids = {str(ex["id"]) for ex in manifest_examples}
    for example_id in manifest_ids:
        assert f'data-vt-example-opt="{example_id}"' in rendered
    assert 'data-vt-example-opt="walkthrough"' in rendered
    assert 'data-vt-example-opt="tmux-composite"' in rendered
    if os.name == "posix":
        assert 'data-vt-example-opt="subprocess-pty"' in rendered
    else:
        assert 'data-vt-example-opt="subprocess-pty"' not in rendered
    assert "vt-code__rail" not in rendered
    assert "data-vt-code-rail" not in rendered
    assert "vt-code__gutter" in rendered
    assert 'data-vt-step-btn="1"' in rendered
    assert 'data-vt-n="1"' in rendered
    assert 'data-vt-line="4"' in rendered
    assert "vt-code__blank" not in rendered
    assert "data-vt-overview" in rendered
    assert "vt-btn--play" in rendered
    assert "<span data-vt-play-label>Play</span>" in rendered
    assert '<span class="vt-btn__sizer" aria-hidden="true">Copied</span>' in rendered
    assert "<span data-vt-copy-label>Copy</span>" in rendered
    assert (
        '<span class="vt-btn__sizer" aria-hidden="true">Show preview</span>' in rendered
    )
    assert 'data-vt-frame="8"' in rendered
    assert 'data-vt-frame="1"' in rendered
    assert re.search(r'data-vt-frame="1"[^>]*data-off', rendered)
    assert not re.search(r'data-vt-frame="8"[^>]*data-off', rendered)
    assert 'data-vt-count aria-live="polite">Final · 8 steps</span>' in rendered
    assert "vt-scrubber__seg" in rendered
    assert "data-vt-bootstrap" in rendered
    assert "vt-picker__opt-mod" in rendered
    assert "vt-picker__group-label" in rendered
    assert "vt-reroll" not in rendered
    assert "vt-term__dots" not in rendered
    assert 'data-view-kind="terminal"' in rendered
    assert 'data-size="6x34"' in rendered
    assert '<span class="vt-player__end" hidden></span></section>' in rendered

    # Compact JSON keeps short leaf arrays inline and highlights JSON literals
    assert '"cursor": [3, 26]' in default_compiled.example.steps[-1].result_json
    assert (
        'class="kc">true<'
        in (
            t.cast("list[dict[str, str]]", default_compiled.payload["steps"])[6][
                "resultHtml"
            ]
        )
    )
    from docs._ext.vt_player_runner import highlight_json_inline

    assert 'class="kc">false<' in highlight_json_inline('{"ok": false}')

    # Single-step example renders data-vt-single-step toggle instead of timeline
    single_spec = next(s for s in specs if s.id == "parser-chunking")
    single_cv = compile_variant(single_spec, single_spec.variants[0])
    single_html = render_player_html(single_cv.example)
    assert "data-vt-single-step" in single_html
    assert "data-vt-single-toggle" in single_html

    boot_match = re.search(
        r'<script type="application/json" data-vt-bootstrap>(.*?)</script>',
        rendered,
        flags=re.DOTALL,
    )
    assert boot_match is not None
    boot_obj = json.loads(boot_match.group(1).replace("<\\/", "</"))
    assert boot_obj["manifest"]["defaultId"] == "walkthrough"
    assert boot_obj["initial"]["id"] == "walkthrough"
    assert len(boot_obj["manifest"]["examples"]) == len(manifest_examples)

    # Multi-variant + polymorphic SSR rendering
    by_spec = {s.id: s for s in specs}
    reflow_cv = compile_variant(
        by_spec["scrollback-reflow"], by_spec["scrollback-reflow"].variants[0]
    )
    reflow_html = render_player_html(reflow_cv.example)
    assert "vt-variants__btn" in reflow_html
    assert 'data-vt-variant-btn="reflow"' in reflow_html
    assert 'data-vt-variant-btn="no-reflow"' in reflow_html

    osc_cv = compile_variant(
        by_spec["osc-events-export"], by_spec["osc-events-export"].variants[0]
    )
    osc_html = render_player_html(osc_cv.example)
    assert (
        '<a class="vt-cell is-inspected is-link" href="https://libvt.git-pull.com"'
        in osc_html
    )

    gfx_cv = compile_variant(
        by_spec["graphics-placements"], by_spec["graphics-placements"].variants[0]
    )
    gfx_html = render_player_html(gfx_cv.example)
    assert "vt-gfx-box" in gfx_html
    assert "vt-gfx-legend" in gfx_html

    diff_cv = compile_variant(
        by_spec["testing-diffs"], by_spec["testing-diffs"].variants[0]
    )
    assert "vt-diff__lines" in render_player_html(diff_cv.example)

    bytes_cv = compile_variant(
        by_spec["parser-chunking"], by_spec["parser-chunking"].variants[0]
    )
    assert "vt-bytes__chunks" in render_player_html(bytes_cv.example)

    events_cv = compile_variant(
        by_spec["status-osc-7501"], by_spec["status-osc-7501"].variants[0]
    )
    assert "vt-events__list" in render_player_html(events_cv.example)

    # Head no-flicker injection: wide page vs compact /api/ page
    app = t.cast("t.Any", object())
    non_player_doc = docutils.utils.new_document("quickstart")
    non_player_doc += nodes.paragraph(text="Regular doc page")
    other_scripts = ["_static/scripts/furo.js", "_static/js/vt-player.js"]
    other_ctx: dict[str, t.Any] = {
        "metatags": "<meta/>",
        "body": "<p>Regular doc page</p>",
        "script_files": other_scripts,
    }
    _inject_player_no_flicker(app, "quickstart", "page.html", other_ctx, non_player_doc)
    assert other_ctx["metatags"] == "<meta/>"
    assert other_ctx["script_files"] == [
        "_static/scripts/furo.js",
        "_static/js/vt-player.js",
    ]

    wide_doc = docutils.utils.new_document("index")
    wide_doc += nodes.raw(
        "",
        '<section class="vt-player" data-vt-player'
        ' data-vt-store-base="_vt_examples"'
        ' data-vt-default-id="walkthrough"></section>',
    )
    player_scripts = ["_static/scripts/furo.js", "_static/js/vt-player.js"]
    wide_ctx: dict[str, t.Any] = {
        "metatags": "",
        "body": (
            '<section class="vt-player" data-vt-player>'
            '<span class="vt-player__end" hidden></span></section>'
            "<p>Install</p>"
        ),
        "script_files": player_scripts,
        "pathto": lambda asset, _ref=1: f"_static/../../{asset}",
    }
    _inject_player_no_flicker(app, "index", "page.html", wide_ctx, wide_doc)
    wide_tags = wide_ctx["metatags"]
    assert 'data-cfasync="false"' in wide_tags
    assert "data-vt-player-page" in wide_tags
    assert "data-vt-player-wide" in wide_tags
    assert "data-vt-preview-hidden" in wide_tags
    assert "data-vt-example-pending" in wide_tags
    assert (
        '<link rel="preload" as="script" href="_static/../../_static/js/vt-player.js"'
        ' fetchpriority="high">' in wide_tags
    )
    assert (
        "html[data-vt-example-pending] .vt-player:not([data-vt-live])"
        "{visibility:hidden}" in wide_tags
    )
    assert (
        "html[data-vt-example-pending] .vt-player[data-vt-loading]"
        "{visibility:hidden}" in wide_tags
    )
    assert '"scrollback-reflow::no-reflow"' in wide_tags
    assert (
        "html[data-vt-example-pending] .vt-player:not([data-vt-live]) "
        ":is(.vt-player__bar,.vt-player__stage,.vt-controls)" not in wide_tags
    )
    assert (
        '<span class="vt-player__end" hidden></span></section>'
        '<script src="_static/../../_static/js/vt-player.js"'
        ' data-cfasync="false"></script>'
    ) in wide_ctx["body"]
    assert wide_ctx["script_files"] == ["_static/scripts/furo.js"]
    assert player_scripts == ["_static/scripts/furo.js", "_static/js/vt-player.js"]
    assert 'var base="_vt_examples"' in wide_tags
    assert '"osc-events-export"' in wide_tags
    assert '"walkthrough"' not in wide_tags

    compact_doc = docutils.utils.new_document("api/parser")
    compact_doc += nodes.raw(
        "",
        '<section class="vt-player" data-vt-player data-vt-compact'
        ' data-vt-default-id="parser-chunking"></section>',
    )
    compact_ctx: dict[str, t.Any] = {"metatags": ""}
    _inject_player_no_flicker(app, "api/parser", "page.html", compact_ctx, compact_doc)
    compact_tags = compact_ctx["metatags"]
    assert "data-vt-player-page" in compact_tags
    assert 'setAttribute("data-vt-player-wide"' not in compact_tags


def test_shared_line_steps_group_into_inline_chips() -> None:
    """Verify steps sharing a starting line group inline inside ``.vt-code__gutter``."""
    from docs._ext.vt_player import _render_step_gutter_html

    base_frame = _compile_default("walkthrough").example.steps[0].frame
    shared_steps = (
        DemoStep(
            index=0,
            lines=(0, 0),
            call="init",
            return_type="None",
            short_tip="Initial state",
            caption="Initial state",
            result_json="{}",
            vt_trace=(),
            frame=base_frame,
        ),
        DemoStep(
            index=1,
            lines=(1, 1),
            call="step 1",
            return_type="None",
            short_tip="First pass on line 1",
            caption="First pass",
            result_json="{}",
            vt_trace=(),
            frame=base_frame,
        ),
        DemoStep(
            index=2,
            lines=(1, 1),
            call="step 2",
            return_type="None",
            short_tip="Second pass on line 1",
            caption="Second pass",
            result_json="{}",
            vt_trace=(),
            frame=base_frame,
        ),
        DemoStep(
            index=3,
            lines=(2, 2),
            call="step 3",
            return_type="None",
            short_tip="Single step on line 2",
            caption="Third step",
            result_json="{}",
            vt_trace=(),
            frame=base_frame,
        ),
    )
    gutter_line1 = _render_step_gutter_html(1, list(shared_steps[1:3]))
    assert (
        '<span class="vt-code__step-group" data-vt-line="1" data-shared-count="2">'
        in gutter_line1
    )
    assert (
        'data-vt-step-btn="1" data-vt-n="1" data-vt-line="1" data-shared'
        in gutter_line1
    )
    assert (
        'data-vt-step-btn="2" data-vt-n="2" data-vt-line="1" data-shared'
        in gutter_line1
    )
    gutter_line2 = _render_step_gutter_html(2, [shared_steps[3]])
    assert (
        'data-vt-step-btn="3" data-vt-n="3" data-vt-line="2" aria-label='
        in gutter_line2
    )

    example = DemoExample(
        id="shared-lines",
        title="Shared lines",
        category="Core",
        summary="Shared-line chip test",
        keywords="shared",
        icon="terminal",
        source="a = 1\nb = 2",
        rows=base_frame.rows,
        cols=base_frame.cols,
        steps=shared_steps,
    )
    rendered = render_player_html(example)
    assert 'data-vt-line-step="1,2"' in rendered
    assert 'data-shared-count="2"' in rendered
    assert 'class="vt-code highlight" data-has-shared' in rendered

    css_text = (
        pathlib.Path(__file__).resolve().parents[1]
        / "docs"
        / "_static"
        / "css"
        / "vt-player.css"
    ).read_text(encoding="utf-8")
    assert (
        "html[data-vt-example-pending] .vt-player:not([data-vt-live]) {\n"
        "  visibility: hidden;"
    ) in css_text

    js_text = (
        pathlib.Path(__file__).resolve().parents[1]
        / "docs"
        / "_static"
        / "js"
        / "vt-player.js"
    ).read_text(encoding="utf-8")
    assert "window.__vtInitPlayers = initPlayers;\n  initPlayers();" in js_text
    assert (
        'if (root.hasAttribute("data-vt-live") && controllers.has(root)) return;'
        in js_text
    )
    assert 'querySelectorAll(".vt-code__line[data-vt-line]")' in js_text
    assert 'querySelectorAll("[data-vt-line]")' not in js_text


def test_signature_autodoc_and_intersphinx_linking() -> None:
    """Verify signature link resolution, SSR prefixing, and Schema v1."""
    from types import SimpleNamespace

    from docs._ext.vt_player import _link_call_signature, _link_return_type

    class _FakeInvItem:
        def __init__(self, project_name: str, uri: str) -> None:
            self.project_name = project_name
            self.uri = uri

    py_objects = {
        "libvt.terminal.Terminal": SimpleNamespace(
            docname="api/terminal",
            node_id="libvt.terminal.Terminal",
            objtype="class",
        ),
        "libvt.terminal.Terminal.snapshot": SimpleNamespace(
            docname="api/terminal",
            node_id="libvt.terminal.Terminal.snapshot",
            objtype="method",
        ),
        "libvt.terminal.Terminal.committed": SimpleNamespace(
            docname="api/terminal",
            node_id="libvt.terminal.Terminal.committed",
            objtype="property",
        ),
        "libvt.terminal.Terminal.lines": SimpleNamespace(
            docname="api/terminal",
            node_id="libvt.terminal.Terminal.lines",
            objtype="property",
        ),
        "libvt.terminal.Terminal.encode": SimpleNamespace(
            docname="api/terminal",
            node_id="libvt.terminal.Terminal.encode",
            objtype="method",
        ),
        "libvt.terminal.strip": SimpleNamespace(
            docname="api/terminal",
            node_id="libvt.terminal.strip",
            objtype="function",
        ),
        "libvt.codec.explain": SimpleNamespace(
            docname="api/codec",
            node_id="libvt.codec.explain",
            objtype="function",
        ),
        "libvt.codec.ExplainedSpan": SimpleNamespace(
            docname="api/codec",
            node_id="libvt.codec.ExplainedSpan",
            objtype="class",
        ),
        "libvt.snapshot.Snapshot": SimpleNamespace(
            docname="api/snapshot",
            node_id="libvt.snapshot.Snapshot",
            objtype="class",
        ),
        "libvt.snapshot.Snapshot.lines": SimpleNamespace(
            docname="api/snapshot",
            node_id="libvt.snapshot.Snapshot.lines",
            objtype="property",
        ),
        "libvt.snapshot.Snapshot.placements": SimpleNamespace(
            docname="api/snapshot",
            node_id="libvt.snapshot.Snapshot.placements",
            objtype="attribute",
        ),
        "libvt.views.RegionView": SimpleNamespace(
            docname="api/views",
            node_id="libvt.views.RegionView",
            objtype="class",
        ),
        "libvt.views.RowView": SimpleNamespace(
            docname="api/views",
            node_id="libvt.views.RowView",
            objtype="class",
        ),
        "libvt.views.RowView.runs": SimpleNamespace(
            docname="api/views",
            node_id="libvt.views.RowView.runs",
            objtype="property",
        ),
        "libvt.input.KeyEvent": SimpleNamespace(
            docname="api/input",
            node_id="libvt.input.KeyEvent",
            objtype="class",
        ),
        "libvt.input.KeyEvent.parse": SimpleNamespace(
            docname="api/input",
            node_id="libvt.input.KeyEvent.parse",
            objtype="method",
        ),
        "libvt.status.ProgramStatus": SimpleNamespace(
            docname="api/status",
            node_id="libvt.status.ProgramStatus",
            objtype="class",
        ),
        "libvt.parser.Parser": SimpleNamespace(
            docname="api/parser",
            node_id="libvt.parser.Parser",
            objtype="class",
        ),
        "libvt.parser.Parser.feed": SimpleNamespace(
            docname="api/parser",
            node_id="libvt.parser.Parser.feed",
            objtype="method",
        ),
        "libvt.contrib.tmux.control.TmuxControlParser": SimpleNamespace(
            docname="api/contrib/tmux/control",
            node_id="libvt.contrib.tmux.control.TmuxControlParser",
            objtype="class",
        ),
        "libvt.contrib.tmux.control.TmuxControlParser.feed": SimpleNamespace(
            docname="api/contrib/tmux/control",
            node_id="libvt.contrib.tmux.control.TmuxControlParser.feed",
            objtype="method",
        ),
        "libvt.contrib.tmux.control.TmuxControlEvent": SimpleNamespace(
            docname="api/contrib/tmux/control",
            node_id="libvt.contrib.tmux.control.TmuxControlEvent",
            objtype="type",
        ),
    }
    intersphinx_inv = {
        "py:class": {
            "list": _FakeInvItem(
                "Python", "https://docs.python.org/3/builtins/stdtypes.html#list"
            ),
            "tuple": _FakeInvItem(
                "Python", "https://docs.python.org/3/builtins/stdtypes.html#tuple"
            ),
            "int": _FakeInvItem(
                "Python", "https://docs.python.org/3/builtins/functions.html#int"
            ),
            "str": _FakeInvItem(
                "Python", "https://docs.python.org/3/builtins/stdtypes.html#str"
            ),
            "collections.abc.Mapping": _FakeInvItem(
                "Python",
                "https://docs.python.org/3/library/collections.abc.html#collections.abc.Mapping",
            ),
        },
        "py:data": {
            "None": _FakeInvItem(
                "Python", "https://docs.python.org/3/builtins/constants.html#None"
            ),
        },
        "py:module": {
            "chunk": _FakeInvItem(
                "Python", "https://docs.python.org/3/library/chunk.html#module-chunk"
            ),
        },
    }

    def _uri(docname: str) -> str:
        return f"{docname}/"

    tmux_hints = {
        "symbols": {},
        "var_types": {"parser": ["libvt.contrib.tmux.control.TmuxControlParser"]},
        "expr_types": {},
    }
    tmux_call = _link_call_signature(
        "parser.feed(wire)",
        tmux_hints,
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
        preferred_modules=("libvt.contrib.tmux.control",),
    )
    assert tmux_call == [
        (
            "parser",
            "api/contrib/tmux/control/#libvt.contrib.tmux.control.TmuxControlParser",
            "libvt.contrib.tmux.control.TmuxControlParser",
        ),
        ".",
        (
            "feed",
            "api/contrib/tmux/control/#libvt.contrib.tmux.control.TmuxControlParser.feed",
            "libvt.contrib.tmux.control.TmuxControlParser.feed",
        ),
        "(wire)",
    ]

    # Local variable `chunk` must NOT false-match stdlib `py:module chunk`
    chunk_hints = {
        "symbols": {},
        "var_types": {"parser": ["libvt.parser.Parser"]},
        "expr_types": {},
    }
    assert _link_call_signature(
        "parser.feed(chunk)",
        chunk_hints,
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
        preferred_modules=("libvt.parser",),
    ) == [
        ("parser", "api/parser/#libvt.parser.Parser", "libvt.parser.Parser"),
        ".",
        ("feed", "api/parser/#libvt.parser.Parser.feed", "libvt.parser.Parser.feed"),
        "(chunk)",
    ]

    tmux_ret = _link_return_type(
        "list[TmuxControlEvent]",
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
        preferred_modules=("libvt.contrib.tmux.control",),
    )
    assert tmux_ret == [
        (
            "list",
            "https://docs.python.org/3/builtins/stdtypes.html#list",
            "list (Python)",
        ),
        "[",
        (
            "TmuxControlEvent",
            "api/contrib/tmux/control/#libvt.contrib.tmux.control.TmuxControlEvent",
            "libvt.contrib.tmux.control.TmuxControlEvent",
        ),
        "]",
    ]

    mapping_ret = _link_return_type(
        "Mapping[str, ProgramStatus]",
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
        preferred_modules=("libvt.status",),
    )
    assert mapping_ret[0][0] == "Mapping"
    assert mapping_ret[0][1].endswith("#collections.abc.Mapping")
    assert mapping_ret[-2] == (
        "ProgramStatus",
        "api/status/#libvt.status.ProgramStatus",
        "libvt.status.ProgramStatus",
    )
    assert _link_return_type(
        "None",
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
    ) == [
        (
            "None",
            "https://docs.python.org/3/builtins/constants.html#None",
            "None (Python)",
        )
    ]

    chain_hints = {
        "symbols": {
            "KeyEvent": ["libvt.input.KeyEvent"],
            "strip": ["libvt.terminal.strip"],
            "explain": ["libvt.codec.explain"],
        },
        "var_types": {
            "term": ["libvt.terminal.Terminal"],
            "panel": ["libvt.views.RegionView"],
        },
        "expr_types": {
            "term.committed": ["libvt.snapshot.Snapshot"],
            "term.snapshot()": ["libvt.snapshot.Snapshot"],
            "panel[0]": ["libvt.views.RowView"],
        },
    }
    assert any(
        isinstance(r, tuple)
        and r[0] == "lines"
        and r[2] == "libvt.snapshot.Snapshot.lines"
        for r in _link_call_signature(
            "term.committed.lines",
            chain_hints,
            py_objects=py_objects,
            intersphinx_inv=intersphinx_inv,
            target_uri_fn=_uri,
        )
    )
    assert any(
        isinstance(r, tuple)
        and r[0] == "placements"
        and r[2] == "libvt.snapshot.Snapshot.placements"
        for r in _link_call_signature(
            "term.snapshot().placements",
            chain_hints,
            py_objects=py_objects,
            intersphinx_inv=intersphinx_inv,
            target_uri_fn=_uri,
        )
    )
    assert any(
        isinstance(r, tuple) and r[0] == "runs" and r[2] == "libvt.views.RowView.runs"
        for r in _link_call_signature(
            "panel[0].runs",
            chain_hints,
            py_objects=py_objects,
            intersphinx_inv=intersphinx_inv,
            target_uri_fn=_uri,
        )
    )
    encode_runs = _link_call_signature(
        "term.encode(KeyEvent.parse(key_spec))",
        chain_hints,
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
    )
    assert [r[0] for r in encode_runs if isinstance(r, tuple)] == [
        "term",
        "encode",
        "KeyEvent",
        "parse",
    ]
    assert _link_call_signature(
        "term.lines (primary restored)",
        chain_hints,
        py_objects=py_objects,
        intersphinx_inv=intersphinx_inv,
        target_uri_fn=_uri,
    ) == [
        ("term", "api/terminal/#libvt.terminal.Terminal", "libvt.terminal.Terminal"),
        ".",
        (
            "lines",
            "api/terminal/#libvt.terminal.Terminal.lines",
            "libvt.terminal.Terminal.lines",
        ),
        " (primary restored)",
    ]
    assert (
        _link_call_signature(
            "Primary shell buffer",
            chain_hints,
            py_objects=py_objects,
            intersphinx_inv=intersphinx_inv,
            target_uri_fn=_uri,
        )
        == []
    )

    # Verify nested SSR doc_prefix rendering and Pydantic/stdlib validation
    cv = _compile_default("tmux-control")
    step0 = cv.example.steps[0]
    step2_linked = DemoStep(
        index=1,
        lines=(1, 1),
        call="parser.feed(wire)",
        return_type="list[TmuxControlEvent]",
        short_tip="Parse",
        caption="Decode",
        result_json="{}",
        vt_trace=(),
        frame=step0.frame,
        call_refs=tuple(tmux_call),
        return_type_refs=tuple(tmux_ret),
    )
    payload_copy = json.loads(json.dumps(cv.payload))
    payload_copy["steps"][1]["callRefs"] = [
        list(r) if isinstance(r, tuple) else r for r in tmux_call
    ]
    payload_copy["steps"][1]["returnTypeRefs"] = [
        list(r) if isinstance(r, tuple) else r for r in tmux_ret
    ]
    validate_example_payload_dict(payload_copy)
    manifest_min, _ = compile_all()
    validate_with_pydantic(manifest_min, [payload_copy])

    from docs._ext.vt_player import _render_inspector_html

    nested_html = _render_inspector_html(
        step2_linked,
        opening=1,
        doc_prefix="../../",
    )
    assert (
        'href="../../api/contrib/tmux/control/#libvt.contrib.tmux.control.TmuxControlParser.feed"'
        in nested_html
    )
    assert 'href="https://docs.python.org/3/builtins/stdtypes.html#list"' in nested_html


def test_posix_requirement_gating_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ``requires = ['posix']`` examples are omitted on non-POSIX hosts."""
    by_id = {spec.id: spec for spec in discover_example_specs()}

    monkeypatch.setattr(os, "name", "nt")
    nt_included = {
        spec_id
        for spec_id, spec in by_id.items()
        if variant_requirements_met(spec, skip_optional_extras=True)[0]
    }
    assert "walkthrough" in nt_included
    assert "tmux-composite" in nt_included
    assert "subprocess-pty" not in nt_included
    assert "aio-pty-session" not in nt_included

    monkeypatch.setattr(os, "name", "posix")
    posix_included = {
        spec_id
        for spec_id, spec in by_id.items()
        if variant_requirements_met(spec, skip_optional_extras=True)[0]
    }
    assert "subprocess-pty" in posix_included
    assert "aio-pty-session" in posix_included


def test_cells_layer_gfx_tags_and_underline_var() -> None:
    """Verify ``.vt-term__cells``, gfx tag sizing, ``--vt-ul-color``, and CSR parity."""
    from docs._ext.vt_player import _render_terminal_grid_html
    from docs._ext.vt_player_schema import (
        GraphicsBox,
        RenderedCell,
        TerminalFrame,
        cell_style_css,
    )
    from libvt.style import Style

    # 1. Graphics tag thresholds: full tag (>=6), #<id> (3..5), empty (<3)
    row = tuple(RenderedCell(text=" ", style_css="", classes=()) for _ in range(12))
    gfx_frame = TerminalFrame(
        step=1,
        rows=2,
        cols=12,
        cursor_row=0,
        cursor_col=0,
        cursor_visible=False,
        sync_active=False,
        inspect_cells=(),
        grid=(row, row),
        lines=("", ""),
        graphics=(
            GraphicsBox(
                placement_id=1,
                protocol="kitty",
                row=0,
                col=0,
                rows=2,
                cols=4,
                label="#7 KITTY",
            ),
            GraphicsBox(
                placement_id=2,
                protocol="sixel",
                row=0,
                col=4,
                rows=1,
                cols=2,
            ),
            GraphicsBox(
                placement_id=9,
                protocol="kitty",
                row=0,
                col=6,
                rows=2,
                cols=6,
            ),
        ),
    )
    grid_html = _render_terminal_grid_html(gfx_frame)
    assert '<div class="vt-term__grid" style="--vt-cols:12;--vt-rows:2">' in grid_html
    assert '<div class="vt-term__cells"><div class="vt-term__row">' in grid_html
    assert '</div><div class="vt-gfx-layer" aria-hidden="true">' in grid_html
    assert '</div></div><div class="vt-gfx-legend">' in grid_html
    assert '<span class="vt-gfx-box__tag">#7</span>' in grid_html
    assert '<span class="vt-gfx-box__tag">#9 KITTY</span>' in grid_html
    assert "#2 SIXEL</span>" not in grid_html
    assert '<span class="vt-gfx-box__tag">#2</span>' not in grid_html

    # Real graphics-placements example preserves image id #7 instead of placement_id 1
    gfx_real_cv = _compile_default("graphics-placements")
    gfx_real_html = render_player_html(gfx_real_cv.example)
    assert '<span class="vt-gfx-box__tag">#7</span>' in gfx_real_html
    assert "#7 KI<" not in gfx_real_html

    # 2. Inline underline styles preserve text-decoration-color and expose --vt-ul-color
    ul_style = Style(
        fg=(226, 232, 240),
        underline=3,
        underline_color=(245, 158, 11),
    )
    css, cls = cell_style_css(ul_style)
    assert "is-ul-curly" in cls
    assert "text-decoration-color:rgb(245, 158, 11)" in css
    assert "--vt-ul-color:rgb(245, 158, 11)" in css

    # 3. Verify CSR parity in vt-player.js
    static_dir = _REPO_ROOT / "docs" / "_static"
    js_text = (static_dir / "js" / "vt-player.js").read_text(encoding="utf-8")
    assert 'cellsEl.className = "vt-term__cells";' in js_text
    assert "idMatch ? idMatch[1]" in js_text
    assert "ResizeObserver" not in js_text


def _decode_png_rgba_for_test(data_uri: str) -> tuple[int, int, bytes]:
    """Decode a ``data:image/png;base64,...`` URI into ``(width, height, rgba)``."""
    import base64
    import struct
    import zlib

    prefix = "data:image/png;base64,"
    assert data_uri.startswith(prefix)
    b64_part = data_uri[len(prefix) :]
    assert b64_part.startswith("iVBORw0KGgo")
    raw = base64.b64decode(b64_part)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    width = 0
    height = 0
    idat_chunks: list[bytes] = []
    while pos < len(raw):
        length, ctype = struct.unpack(">I4s", raw[pos : pos + 8])
        payload = raw[pos + 8 : pos + 8 + length]
        crc_expected = struct.unpack(">I", raw[pos + 8 + length : pos + 12 + length])[0]
        assert (zlib.crc32(ctype + payload) & 0xFFFFFFFF) == crc_expected
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, comp, flt, inter = struct.unpack(
                ">IIBBBBB", payload
            )
            assert (bit_depth, color_type, comp, flt, inter) == (8, 6, 0, 0, 0)
        elif ctype == b"IDAT":
            idat_chunks.append(payload)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    scanlines = zlib.decompress(b"".join(idat_chunks))
    stride = width * 4
    out = bytearray()
    for y in range(height):
        row_start = y * (stride + 1)
        assert scanlines[row_start] == 0
        out.extend(scanlines[row_start + 1 : row_start + 1 + stride])
    return width, height, bytes(out)


def test_png_graphics_decoder_and_schema_v1() -> None:
    """Verify Kitty/SIXEL pure-Python PNG encoding and Schema v1 validation."""
    import base64
    import zlib

    from docs._ext.vt_player_graphics import (
        CapturedWire,
        normalize_graphics,
        render_wire_png_data_uri,
    )
    from docs._ext.vt_player_schema import (
        GraphicsBox,
        has_pydantic,
        validate_example_payload_dict,
        validate_with_pydantic,
    )

    def _decode_kitty_to_png_data_uri(
        wire_b64: str,
        *,
        width_px: int,
        height_px: int,
        fmt: int,
        compressed: bool,
    ) -> tuple[str, int, int]:
        return render_wire_png_data_uri(
            CapturedWire(
                protocol="kitty",
                width_px=width_px,
                height_px=height_px,
                wire=wire_b64,
                wire_format=fmt,
                wire_compressed=compressed,
            )
        )

    def _decode_sixel_to_png_data_uri(payload: bytes) -> tuple[str, int, int]:
        return render_wire_png_data_uri(
            CapturedWire(
                protocol="sixel",
                width_px=0,
                height_px=0,
                wire=payload.decode("latin1"),
            )
        )

    # 1. Kitty f=24 RGB + o=z zlib compression
    rgb_raw = bytes([10, 20, 30, 40, 50, 60])
    uri_24, w24, h24 = _decode_kitty_to_png_data_uri(
        base64.b64encode(zlib.compress(rgb_raw)).decode("ascii"),
        width_px=2,
        height_px=1,
        fmt=24,
        compressed=True,
    )
    assert (w24, h24) == (2, 1)
    dw, dh, rgba = _decode_png_rgba_for_test(uri_24)
    assert (dw, dh) == (2, 1)
    assert rgba == bytes([10, 20, 30, 255, 40, 50, 60, 255])

    # 2. Kitty f=32 RGBA
    rgba_raw = bytes([1, 2, 3, 128, 4, 5, 6, 255])
    uri_32, w32, h32 = _decode_kitty_to_png_data_uri(
        base64.b64encode(rgba_raw).decode("ascii"),
        width_px=1,
        height_px=2,
        fmt=32,
        compressed=False,
    )
    assert (w32, h32) == (1, 2)
    assert _decode_png_rgba_for_test(uri_32) == (1, 2, rgba_raw)

    # 3. Kitty f=8 grayscale
    uri_8, w8, h8 = _decode_kitty_to_png_data_uri(
        base64.b64encode(bytes([0, 200])).decode("ascii"),
        width_px=2,
        height_px=1,
        fmt=8,
        compressed=False,
    )
    assert (w8, h8) == (2, 1)
    assert _decode_png_rgba_for_test(uri_8) == (
        2,
        1,
        bytes([0, 0, 0, 255, 200, 200, 200, 255]),
    )

    # 4. Kitty f=100 PNG passthrough (auto-detects dimensions from IHDR)
    png_raw = base64.b64decode(uri_32.split(",", 1)[1])
    uri_100, w100, h100 = _decode_kitty_to_png_data_uri(
        base64.b64encode(zlib.compress(png_raw)).decode("ascii"),
        width_px=0,
        height_px=0,
        fmt=100,
        compressed=True,
    )
    assert (w100, h100) == (1, 2)
    assert _decode_png_rgba_for_test(uri_100) == (1, 2, rgba_raw)

    # 5. SIXEL decoder: raster dims, RGB palette, repeat !Pn<c>, CR ($), LF (-)
    sixel_payload = b'"1;1;4;14#1;2;100;0;0#2;2;0;100;0#1!2~#2!2@$#2!1?-#1!4@'
    uri_sx, wsx, hsx = _decode_sixel_to_png_data_uri(sixel_payload)
    assert (wsx, hsx) == (4, 14)
    sw, sh, srgba = _decode_png_rgba_for_test(uri_sx)
    assert (sw, sh) == (4, 14)
    # Row 0: col 0 red (255,0,0,255) (not overwritten by '?' on CR),
    # col 2 green (0,255,0,255)
    assert tuple(srgba[0:4]) == (255, 0, 0, 255)
    assert tuple(srgba[8:12]) == (0, 255, 0, 255)
    # Row 6 (second band '-' with '@' bit 0 set for all 4 cols): red
    row6_off = 6 * 4 * 4
    assert tuple(srgba[row6_off : row6_off + 4]) == (255, 0, 0, 255)
    # Row 13 (unset in 14px raster): transparent
    row13_off = 13 * 4 * 4
    assert tuple(srgba[row13_off : row13_off + 4]) == (0, 0, 0, 0)

    # 6. Compiled graphics-placements payload & Schema v1 validation
    cv = _compile_default("graphics-placements")
    last_step = cv.example.steps[-1]
    assert len(last_step.frame.graphics) >= 2
    for gbox in last_step.frame.graphics:
        assert gbox.image_data_uri.startswith("data:image/png;base64,iVBORw0KGgo")
        assert gbox.width_px > 0 and gbox.height_px > 0
        d = gbox.to_dict()
        assert "wire" not in d
        assert d["imageDataUri"] == gbox.image_data_uri

    # Dict normalization preserves imageDataUri and zIndex
    norm = normalize_graphics(
        [
            {
                "id": 3,
                "protocol": "kitty",
                "row": 1,
                "col": 2,
                "rows": 2,
                "cols": 4,
                "zIndex": -1,
                "widthPx": 1,
                "heightPx": 2,
                "imageDataUri": uri_32,
            }
        ]
    )
    assert norm == (
        GraphicsBox(
            placement_id=3,
            protocol="kitty",
            row=1,
            col=2,
            rows=2,
            cols=4,
            z_index=-1,
            width_px=1,
            height_px=2,
            image_data_uri=uri_32,
        ),
    )

    validate_example_payload_dict(cv.payload)
    if has_pydantic():
        manifest, _items = compile_all()
        validate_with_pydantic(manifest, [cv.payload])

    bad_payload = json.loads(json.dumps(cv.payload))
    bad_payload["steps"][-1]["view"]["graphics"][0]["imageDataUri"] = 123
    with pytest.raises(ValueError, match="imageDataUri"):
        validate_example_payload_dict(bad_payload)


def test_graphics_ssr_csr_split_z_and_legend_toggle() -> None:
    """Verify SSR/CSR ``vt-gfx-img``, split-Z layers, and legend mode toggle."""
    from docs._ext.vt_player import _render_step_view_html, _render_terminal_grid_html
    from docs._ext.vt_player_schema import (
        DemoStep,
        GraphicsBox,
        RenderedCell,
        TerminalFrame,
    )

    sample_uri = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN1sAAAAASUVORK5CYII="
    )
    row = tuple(RenderedCell(text="A", style_css="", classes=()) for _ in range(8))
    frame = TerminalFrame(
        step=1,
        rows=2,
        cols=8,
        cursor_row=0,
        cursor_col=0,
        cursor_visible=False,
        sync_active=False,
        inspect_cells=(),
        grid=(row, row),
        lines=("AAAAAAAA", "AAAAAAAA"),
        graphics=(
            GraphicsBox(
                placement_id=1,
                protocol="kitty",
                row=0,
                col=0,
                rows=2,
                cols=4,
                label="#1 KITTY",
                z_index=-1,
                width_px=1,
                height_px=1,
                image_data_uri=sample_uri,
            ),
            GraphicsBox(
                placement_id=2,
                protocol="sixel",
                row=0,
                col=4,
                rows=1,
                cols=4,
                label="#2 SIXEL",
                z_index=2,
                width_px=1,
                height_px=1,
                image_data_uri=sample_uri,
            ),
        ),
    )

    grid_html = _render_terminal_grid_html(frame)
    under_pos = grid_html.find('<div class="vt-gfx-layer vt-gfx-layer--under"')
    row_pos = grid_html.find('<div class="vt-term__row">')
    over_pos = grid_html.find('<div class="vt-gfx-layer" aria-hidden="true">')
    assert 0 < under_pos < row_pos < over_pos
    assert 'data-gfx-protocol="kitty"' in grid_html
    assert 'data-gfx-z-index="-1"' in grid_html
    assert (
        f'<img class="vt-gfx-img" src="{sample_uri}" alt="" decoding="async">'
        in grid_html
    )
    assert 'data-gfx-idx="0"' in grid_html
    assert 'data-gfx-idx="1"' in grid_html
    assert (
        'data-gfx-mode-btn="pixels" aria-pressed="false">Pixels</button>' in grid_html
    )
    assert 'data-gfx-mode-btn="both" aria-pressed="true">Both</button>' in grid_html
    assert (
        'data-gfx-mode-btn="bounds" aria-pressed="false">Bounds</button>' in grid_html
    )

    step_obj = DemoStep(
        index=1,
        lines=(1, 1),
        call="term.feed(...)",
        return_type="None",
        short_tip="Graphics",
        caption="Graphics step",
        result_json="{}",
        vt_trace=(),
        frame=frame,
        view_dict={"kind": "terminal"},
    )
    step_html = _render_step_view_html(step_obj, opening=1)
    assert 'data-gfx-mode="both"' in step_html

    # Real graphics-placements SSR HTML renders PNG <img> tags + legend toggle
    gfx_html = render_player_html(_compile_default("graphics-placements").example)
    assert '<img class="vt-gfx-img" src="data:image/png;base64,iVBORw0KGgo' in gfx_html
    assert 'data-gfx-mode="both"' in gfx_html
    assert "vt-gfx-modes__btn" in gfx_html

    # Verify CSR parity in vt-player.js & responsive styles in CSS
    static_dir = _REPO_ROOT / "docs" / "_static"
    js_text = (static_dir / "js" / "vt-player.js").read_text(encoding="utf-8")
    assert 'img.className = "vt-gfx-img";' in js_text
    assert 'img.decoding = "async";' in js_text
    assert "vt-gfx-layer--under" in js_text
    assert 'overLayer.className = "vt-gfx-layer";' in js_text
    assert "data-gfx-mode-btn" in js_text
    assert "setGfxHighlight" in js_text
    assert "is-gfx-hovered" in js_text
    assert "bindGfxContainer(framesWrap, exSignal);" in js_text
    assert "bindGfxContainer(asideFrame, asideSig);" in js_text

    player_css = (static_dir / "css" / "vt-player.css").read_text(encoding="utf-8")
    assert ".vt-gfx-layer--under {" in player_css
    assert "z-index: 2;" in player_css
    assert "max-width: 100cqi;" in player_css
    assert "overflow-wrap: anywhere;" in player_css
    assert ":has(.vt-gfx-img)" in player_css
    assert "image-rendering: pixelated;" in player_css
    assert "image-rendering: crisp-edges;" in player_css
    assert "object-fit: fill;" in player_css
    assert '.vt-term__frame[data-gfx-mode="pixels"]' in player_css
    assert '.vt-term__frame[data-gfx-mode="bounds"]' in player_css
    assert ".vt-gfx-box[data-gfx-active]" in player_css
    assert "min-height: 2.5rem;" in player_css
    assert "html.no-js .vt-player .vt-gfx-modes" in player_css

    examples_css = (static_dir / "css" / "vt-examples.css").read_text(encoding="utf-8")
    assert ".vt-recipe-aside__stage .vt-gfx-legend" in examples_css


def test_graphics_crop_mask_subcell_and_z_order() -> None:
    """Verify source crop, cell visible_mask erasure, subcell offsets, and z_index."""
    import base64

    from docs._ext.vt_player import _render_terminal_grid_html
    from docs._ext.vt_player_graphics import (
        CapturedWire,
        capture_graphics_wires,
        normalize_graphics,
        render_wire_png_data_uri,
    )
    from docs._ext.vt_player_schema import RenderedCell, TerminalFrame

    # 1. Source crop + partial cell visible_mask erasure
    # 4x2 f=32 RGBA grid: top-left(red), top-right(green),
    # bottom-left(blue), bottom-right(yellow) per 2x1 cells in 2x2 grid
    px = bytearray()
    colors = [
        (255, 0, 0, 255),
        (255, 0, 0, 255),
        (0, 255, 0, 255),
        (0, 255, 0, 255),
        (0, 0, 255, 255),
        (0, 0, 255, 255),
        (255, 255, 0, 255),
        (255, 255, 0, 255),
    ]
    for r, g, b, a in colors:
        px.extend((r, g, b, a))
    wire = CapturedWire(
        protocol="kitty",
        width_px=4,
        height_px=2,
        wire=base64.b64encode(bytes(px)).decode("ascii"),
        wire_format=32,
    )
    # Crop 2x2 region starting at x=2, y=0 (right half) and mask row=0 visible,
    # row=1 occluded -> mask bits: (row=0,col=0)=1, (row=1,col=0)=0 -> 0b01
    uri, cw, ch = render_wire_png_data_uri(
        wire,
        source_x=2,
        source_y=0,
        source_width=2,
        source_height=2,
        rows=2,
        cols=1,
        visible_mask=0b01,
    )
    assert (cw, ch) == (2, 2)
    dw, dh, rgba = _decode_png_rgba_for_test(uri)
    assert (dw, dh) == (2, 2)
    # Row 0 kept green, row 1 masked to transparent
    assert tuple(rgba[0:4]) == (0, 255, 0, 255)
    assert tuple(rgba[8:12]) == (0, 0, 0, 0)

    # 2. Live Terminal capture resolves I= external id, subcell offset, and z_index
    import libvt

    with capture_graphics_wires() as reg:
        term = libvt.Terminal(rows=4, cols=10)
        raw_px = bytes([250, 10, 20] * 4)  # 2x2 RGB
        b64 = base64.b64encode(raw_px).decode("ascii")
        # Upload i=7 (2x2), then place with a=p,i=7,X=4,Y=8,z=-3 (8x16 cell -> 50%)
        seq = (
            f"\x1b_Ga=t,f=24,s=2,v=2,i=7;{b64}\x1b\\"
            "\x1b_Ga=p,i=7,c=1,r=1,X=4,Y=8,z=-3\x1b\\"
        ).encode("ascii")
        term.feed(seq)
        boxes = normalize_graphics(term.frame.graphics, tap_registry=reg)

    assert len(boxes) == 1
    box = boxes[0]
    assert box.z_index == -3
    assert box.offset_x_pct == pytest.approx(50.0)
    assert box.offset_y_pct == pytest.approx(50.0)
    assert box.image_data_uri.startswith("data:image/png;base64,iVBORw0KGgo")

    # 3. SSR splits layers cleanly and carries transform for subcell offset
    row = tuple(RenderedCell(text=" ", style_css="", classes=()) for _ in range(4))
    frame = TerminalFrame(
        step=1,
        rows=2,
        cols=4,
        cursor_row=0,
        cursor_col=0,
        cursor_visible=False,
        sync_active=False,
        inspect_cells=(),
        grid=(row, row),
        lines=("    ", "    "),
        graphics=(box,),
    )
    html_out = _render_terminal_grid_html(frame)
    assert "vt-gfx-layer--under" in html_out
    assert "transform:translate(50.0000%,50.0000%)" in html_out
    assert ";z-index:-3" in html_out
    assert "data-gfx-probe" in html_out
    assert 'data-gfx-row="0"' in html_out

    from pathlib import Path

    static_dir = Path(__file__).resolve().parent.parent / "docs" / "_static"
    js_text = (static_dir / "js" / "vt-player.js").read_text(encoding="utf-8")
    player_css = (static_dir / "css" / "vt-player.css").read_text(encoding="utf-8")
    assert "ResizeObserver" not in js_text
    assert "gfxPixelCache" in js_text
    assert ".vt-gfx-probe {" in player_css


@pytest.mark.slow  # Build the gallery with Sphinx.
def test_built_gallery_links_and_pixel_payloads(tmp_path: pathlib.Path) -> None:
    """Build the player against the installed package and read its published store."""
    import subprocess

    output = tmp_path / "html"
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "sphinx",
            "-j",
            "auto",
            "-E",
            "-q",
            "-W",
            "-b",
            "html",
            str(_REPO_ROOT / "docs"),
            str(output),
        ],
        check=True,
    )
    player = (output / "player.html").read_text(encoding="utf-8")
    assert 'data-vt-default-id="walkthrough"' in player
    assert "vt-player.js" in player and "vt-player.css" in player
    store = output / "_vt_examples"
    manifest = json.loads((store / "manifest.json").read_text(encoding="utf-8"))
    entries = {example["id"]: example for example in manifest["examples"]}
    available = {
        s.id: s for s in discover_example_specs() if variant_requirements_met(s)[0]
    }
    assert entries.keys() == available.keys()
    for name, spec in available.items():
        entry = entries[name]
        recipe = (output / entry["pageUrl"]).read_text(encoding="utf-8")
        assert "data-vt-recipe" in recipe
        assert {item["id"] for item in entry["variants"]} == {
            v.id for v in spec.variants
        }
        for item in entry["variants"]:
            recording = json.loads((store / item["url"]).read_text(encoding="utf-8"))
            assert recording["id"] == name
            validate_example_payload_dict(recording)

    graphics = entries["graphics-placements"]
    last = json.loads(
        (store / graphics["variants"][0]["url"]).read_text(encoding="utf-8")
    )["steps"][-1]
    kitty, sixel = last["view"]["graphics"]
    for box, protocol, size in ((kitty, "kitty", (32, 32)), (sixel, "sixel", (16, 16))):
        assert box["protocol"] == protocol
        width, height, rgba = _decode_png_rgba_for_test(box["imageDataUri"])
        assert (width, height) == size
        pixels = set(zip(rgba[::4], rgba[1::4], rgba[2::4], rgba[3::4], strict=True))
        assert len(pixels) >= 3
    width, _, rgba = _decode_png_rgba_for_test(sixel["imageDataUri"])
    assert all(rgba[(y * width + x) * 4 + 3] == 0 for y in range(16) for x in range(8))
    assert any(
        rgba[(y * width + x) * 4 + 3] == 255 for y in range(16) for x in range(8, 16)
    )
    recipe = (output / graphics["pageUrl"]).read_text(encoding="utf-8")
    assert all(box["imageDataUri"] in recipe for box in (kitty, sixel))


def test_synchronized_walkthrough_labels_both_observations() -> None:
    """The hold shows a labeled working paint beside the retained publication."""
    from docs._ext.vt_player import _render_step_view_html

    walkthrough = _compile_default("walkthrough")
    steps = walkthrough.payload["steps"]
    assert isinstance(steps, list), "the walkthrough payload lists its steps"
    step = steps[6]
    assert isinstance(step, dict), "step 6 is an object"
    assert step["call"] == "term.working_frame()"
    view = step["view"]
    assert (view["kind"], view["beforeLabel"], view["afterLabel"]) == (
        "diff",
        "Published frame",
        "Working frame",
    )
    assert step["result"]["committed_row_3"] == ""
    assert "STATUS" in step["result"]["working_row_3"]
    assert view["before"]["sync"] is False and view["after"]["sync"] is True
    assert view["sync"] is True
    assert view["lines"] == [
        {"kind": "hdr", "text": "Row 4"},
        {"kind": "add", "text": step["result"]["working_row_3"]},
    ]
    assert 'data-sync="true"' in _render_step_view_html(
        walkthrough.example.steps[6], opening=6
    )
    assert 'data-sync="false"' in _render_step_view_html(
        walkthrough.example.steps[7], opening=7
    )


def test_recipe_captions_match_the_observed_process_and_parser() -> None:
    """Variant text survives feed boundaries, while print-action counts can change."""
    spec = next(
        spec for spec in discover_example_specs() if spec.id == "parser-chunking"
    )
    steps = [
        compile_variant(spec, variant).example.steps[-1] for variant in spec.variants
    ]
    reports = [json.loads(step.result_json) for step in steps]
    assert [report["text"] for report in reports] == ["✓ ok", "✓ ok"]
    assert [(r["action_count"], r["prints"], r["csi_count"]) for r in reports] == [
        (7, 4, 2),
        (4, 1, 2),
    ]
    assert all(report["has_osc"] for report in reports)
    assert all("feed boundary" in step.caption for step in steps)

    window = _compile_default("tmux-composite").example.steps[-1]
    assert "saved captures" in window.caption
    assert "│" in window.frame.lines[0]

    if os.name == "posix":
        child = _compile_default("aio-pty-session").example.steps[-1]
        assert "got async" in child.caption and "got async" in child.frame.lines
