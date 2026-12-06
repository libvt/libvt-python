"""Tests verifying the 12-example front-page Sphinx walkthrough catalog."""

from __future__ import annotations

import json
import pathlib
import re
import runpy
import sys
import typing as t

import docutils.utils
from docutils import nodes

from docs._ext.vt_player import (
    DemoExample,
    DemoStep,
    _inject_player_no_flicker,
    build_demo_catalog,
    build_demo_recording,
    render_catalog_html,
    render_player_html,
)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "docs" / "_ext"))


def test_demo_catalog_covers_all_12_examples() -> None:
    """Verify the catalog builds all 12 distinct examples with valid steps."""
    catalog = build_demo_catalog()
    assert len(catalog) == 12
    ids = [ex.id for ex in catalog]
    assert len(set(ids)) == 12
    assert ids == [
        "walkthrough",
        "snapshots",
        "subprocess-pty",
        "assert-screen-box",
        "testing-diffs",
        "render-strip-explain",
        "tmux-composite",
        "alt-screen-tui",
        "scrollback-reflow",
        "incremental-deltas",
        "input-protocols",
        "osc-events-export",
    ]
    for ex in catalog:
        n_lines = len(ex.source.splitlines())
        assert len(ex.steps) >= 3
        for step in ex.steps:
            if step.index == 0:
                assert step.lines == (0, 0)
            else:
                start, end = step.lines
                assert 1 <= start <= end <= n_lines


def test_default_walkthrough_steps_match_real_terminal() -> None:
    """Verify every step in the default ``walkthrough`` example."""
    recording = build_demo_recording()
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
    assert step6.frame.sync_active is True
    assert json.loads(step6.result_json)["committed_row_3"] == ""

    step7 = recording.steps[7]
    assert step7.frame.sync_active is False
    assert (
        json.loads(step7.result_json)["committed_row_3"] == " STATUS  2/2 checks passed"
    )


def test_specialized_catalog_examples_capture_real_states() -> None:
    """Verify wide CJK cells, tmux composite, scrollback, deltas, and OSC links."""
    by_id = {ex.id: ex for ex in build_demo_catalog()}

    cjk = by_id["assert-screen-box"]
    row0 = cjk.steps[3].frame.grid[0]
    assert row0[0].text == "日" and row0[0].span == 2
    assert row0[1].text == "本" and row0[1].span == 2
    assert sum(cell.span for cell in row0) == 8

    tmux_ex = by_id["tmux-composite"]
    assert tmux_ex.steps[3].frame.lines == ("BUILD PASS│logs: ok", "          │")

    scroll_ex = by_id["scrollback-reflow"]
    assert scroll_ex.steps[2].frame.lines[0] == "01 boot"
    assert len(scroll_ex.steps[3].frame.inspect_cells) == 5
    assert scroll_ex.steps[4].frame.cols == 16

    deltas_ex = by_id["incremental-deltas"]
    assert json.loads(deltas_ex.steps[2].result_json)["dirty_rows"] == [0, 1, 2]
    assert json.loads(deltas_ex.steps[3].result_json)["dirty_rows"] == [2]

    osc_ex = by_id["osc-events-export"]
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


def test_every_catalog_example_executes_verbatim(tmp_path: pathlib.Path) -> None:
    """Execute all 12 rendered Python examples via ``runpy``."""
    for ex in build_demo_catalog():
        script_path = tmp_path / f"{ex.id}.py"
        script_path.write_text(ex.source, encoding="utf-8")
        runpy.run_path(str(script_path))


def test_render_catalog_html_embeds_searchable_picker_and_json() -> None:
    """Ensure rendered HTML includes the searchable picker and valid catalog JSON."""
    catalog = build_demo_catalog()
    rendered = render_catalog_html(catalog)

    assert "data-vt-picker" in rendered
    assert "data-vt-picker-input" in rendered
    assert "data-vt-random" in rendered
    assert 'data-vt-example-opt="subprocess-pty"' in rendered
    assert 'data-vt-example-opt="tmux-composite"' in rendered
    assert 'data-vt-line-step="2"' in rendered
    assert "vt-code__rail" in rendered
    assert "data-vt-code-rail" in rendered
    assert "data-vt-code-rail-in" in rendered
    assert 'data-vt-step-btn="1"' in rendered
    assert 'data-vt-n="1"' in rendered
    assert 'data-vt-line="4"' in rendered
    assert "vt-code__gutter" not in rendered
    assert "vt-code__blank" not in rendered
    assert "vt-btn--play" in rendered
    assert "<span data-vt-play-label>Play</span>" in rendered
    assert (
        '<span class="vt-btn__sizer" aria-hidden="true">Copied</span>' not in rendered
    )
    assert "<span data-vt-copy-label>Copy</span>" in rendered
    assert (
        '<span class="vt-btn__sizer" aria-hidden="true">Show preview</span>' in rendered
    )
    assert 'data-vt-frame="8" data-size="6x34"' in rendered
    assert 'data-vt-frame="1" data-size="6x34"' in rendered
    assert re.search(r'data-vt-frame="1"[^>]*data-off', rendered)
    assert not re.search(r'data-vt-frame="8"[^>]*data-off', rendered)
    assert 'data-vt-count aria-live="polite">8/8</span>' in rendered
    assert '<span class="vt-player__end" hidden></span></section>' in rendered
    assert "div.highlight pre" not in rendered

    match = re.search(
        r'<script type="application/json" data-vt-catalog>(.*?)</script>',
        rendered,
        flags=re.DOTALL,
    )
    assert match is not None
    payload = json.loads(match.group(1).replace("<\\/", "</"))
    assert payload["defaultId"] == "walkthrough"
    assert len(payload["examples"]) == 12

    single = render_player_html(catalog[0])
    assert "data-vt-catalog" in single

    osc_single = render_player_html(catalog[-1])
    assert (
        '<a class="vt-cell is-inspected is-link" href="https://libvt.git-pull.com"'
        in osc_single
    )
    assert '"https://libvt.git-pull.com"' in match.group(1)


def test_no_flicker_head_injection_targets_player_pages_only() -> None:
    """Ensure head anti-CLS rules inject only when ``data-vt-player`` is present."""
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

    none_ctx: dict[str, t.Any] = {}
    _inject_player_no_flicker(app, "genindex", "genindex.html", none_ctx, None)
    assert "metatags" not in none_ctx

    player_doc = docutils.utils.new_document("index")
    player_doc += nodes.raw("", '<section class="vt-player" data-vt-player></section>')
    player_scripts = ["_static/scripts/furo.js", "_static/js/vt-player.js"]
    home_ctx: dict[str, t.Any] = {
        "metatags": "",
        "body": (
            '<section class="vt-player" data-vt-player>'
            '<span class="vt-player__end" hidden></span></section>'
            "<p>Install</p>"
        ),
        "script_files": player_scripts,
        "pathto": lambda asset, _ref=1: f"_static/../../{asset}",
    }
    _inject_player_no_flicker(app, "index", "page.html", home_ctx, player_doc)

    tags = home_ctx["metatags"]
    assert 'data-cfasync="false"' in tags
    assert "data-vt-player-page" in tags
    assert "data-vt-preview-hidden" in tags
    assert "data-vt-example-pending" in tags
    assert (
        '<link rel="preload" as="script" href="_static/../../_static/js/vt-player.js"'
        ' fetchpriority="high">' in tags
    )
    assert (
        "html[data-vt-example-pending] .vt-player:not([data-vt-live])"
        "{visibility:hidden}" in tags
    )
    assert (
        "html[data-vt-example-pending] .vt-player:not([data-vt-live]) "
        ":is(.vt-player__bar,.vt-player__stage,.vt-controls)" not in tags
    )
    assert (
        '<span class="vt-player__end" hidden></span></section>'
        '<script src="_static/../../_static/js/vt-player.js"'
        ' data-cfasync="false"></script>'
    ) in home_ctx["body"]
    assert home_ctx["script_files"] == ["_static/scripts/furo.js"]
    assert player_scripts == ["_static/scripts/furo.js", "_static/js/vt-player.js"]
    assert '"osc-events-export"' in tags
    assert '"walkthrough"' not in tags


def test_shared_line_steps_group_into_bead_pill() -> None:
    """Verify steps sharing a starting line group into ``.vt-code__step-group``."""
    from docs._ext.vt_player import _render_code_rail_html

    base_frame = build_demo_recording().steps[0].frame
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
    rail_html = _render_code_rail_html(shared_steps)
    assert (
        '<div class="vt-code__step-group" data-vt-line="1" data-shared-count="2">'
        in rail_html
    )
    assert (
        'data-vt-step-btn="1" data-vt-n="1" data-vt-line="1" data-shared' in rail_html
    )
    assert (
        'data-vt-step-btn="2" data-vt-n="2" data-vt-line="1" data-shared' in rail_html
    )
    assert (
        'data-vt-step-btn="3" data-vt-n="3" data-vt-line="2" aria-label=' in rail_html
    )

    example = DemoExample(
        id="shared-lines",
        title="Shared lines",
        category="Core",
        summary="Shared-line bead test",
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
