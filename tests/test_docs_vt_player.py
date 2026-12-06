"""Tests verifying the tested front-page Sphinx walkthrough player."""

from __future__ import annotations

import json
import pathlib
import runpy

from docs._ext.vt_player import build_demo_recording, render_player_html


def test_demo_recording_steps_match_real_terminal() -> None:
    """Verify every recorded step matches real ``libvt.Terminal`` output."""
    recording = build_demo_recording()
    assert recording.rows == 6
    assert recording.cols == 34
    assert len(recording.steps) == 9

    step1 = recording.steps[1]
    assert step1.frame.cursor_row == 0
    assert step1.frame.cursor_col == 0
    assert step1.frame.sync_active is False

    step2 = recording.steps[2]
    assert step2.frame.lines[:3] == (
        "libvt v0.0.1a7",
        "✓ parser   ready",
        "  build    running 40%",
    )
    assert (step2.frame.cursor_row, step2.frame.cursor_col) == (2, 22)
    assert len(step2.vt_trace) > 0

    step3 = recording.steps[3]
    assert step3.frame.lines[2] == "✓ build    done 100%"
    assert (step3.frame.cursor_row, step3.frame.cursor_col) == (2, 20)

    step4 = recording.steps[4]
    assert json.loads(step4.result_json)["reply"] == r"b'\x1b[3;21R'"

    step5 = recording.steps[5]
    assert step5.frame.inspect_cell == (1, 11)
    assert step5.frame.grid[1][11].text == "r"
    assert "is-ul-curly" in step5.frame.grid[1][11].classes

    step6 = recording.steps[6]
    assert step6.frame.sync_active is True
    assert step6.frame.lines[3] == " STATUS  2/2 checks passed"
    step6_data = json.loads(step6.result_json)
    assert step6_data["sync_mode"] is True
    assert step6_data["committed_row_3"] == ""

    step7 = recording.steps[7]
    assert step7.frame.sync_active is False
    step7_data = json.loads(step7.result_json)
    assert step7_data["sync_mode"] is False
    assert step7_data["committed_row_3"] == " STATUS  2/2 checks passed"

    step8 = recording.steps[8]
    step8_data = json.loads(step8.result_json)
    assert step8_data["rows"] == 6
    assert step8_data["cols"] == 34


def test_demo_source_executes_and_matches_final_snapshot(
    tmp_path: pathlib.Path,
) -> None:
    """Execute the rendered Python walkthrough verbatim against ``libvt``."""
    recording = build_demo_recording()
    script_path = tmp_path / "vt_player_demo.py"
    script_path.write_text(recording.source, encoding="utf-8")
    namespace = runpy.run_path(str(script_path))

    assert namespace["reply"] == b"\x1b[3;21R"
    assert namespace["cell"].text == "r"
    assert namespace["staged"][3] == ""
    assert namespace["committed"] == recording.steps[8].frame.lines
    assert namespace["snap"].lines == recording.steps[8].frame.lines


def test_render_player_html_escapes_script_and_renders_steps() -> None:
    """Ensure rendered player HTML embeds valid JSON and all step markers."""
    recording = build_demo_recording()
    rendered = render_player_html(recording)

    assert "data-vt-player" in rendered
    assert 'data-vt-frame="8"' in rendered
    assert 'data-vt-mark="8"' in rendered
    assert "is-inspected" in rendered
    assert "div.highlight pre" not in rendered
