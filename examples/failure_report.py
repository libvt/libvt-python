"""Build a static HTML comparison. Review unmatched screen text before sharing."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from html import escape

from libvt import Frame
from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot


def failure_report(
    before: Frame,
    after: Frame,
    *,
    scrubbers: Sequence[tuple[str, str]],
    mask: Sequence[str],
) -> str:
    """Compare two screens with regex substitutions and masks, omitting link targets."""

    def snapshot(frame: Frame) -> str:
        grid = tuple(
            replace(
                row,
                cells=tuple(
                    replace(cell, hyperlink=None) if cell.hyperlink else cell
                    for cell in row
                ),
            )
            for row in frame
        )
        viewport = replace(frame, grid=grid, history=())
        return serialize_vt_snapshot(viewport, scrubbers=scrubbers, mask=mask)

    previous, current = snapshot(before), snapshot(after)
    lines = []
    for line in format_vt_diff_lines(current, previous):
        text = escape(line)
        if line.startswith("- "):
            text = f"<del>{text}</del>"
        elif line.startswith("+ "):
            text = f"<ins>{text}</ins>"
        lines.append(text)
    change = "\n".join(lines) or "(unchanged)"
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        "<title>Terminal failure</title>"
        "<style>body{font:16px system-ui;margin:2rem}"
        "pre{overflow:auto;line-height:1.4;font-variant-ligatures:none}"
        "del,ins{text-decoration:none}del{background:#ffebe9}ins{background:#dafbe1}</style>"
        "<h1>Terminal failure</h1><p>Hyperlinks omitted</p>"
        f"<h2>Changes</h2><pre>{change}</pre>"
        f"<h2>Current screen</h2><pre>{escape(current)}</pre></html>"
    )
