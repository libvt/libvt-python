"""Build a static HTML comparison. Review unmatched screen text before sharing."""

from __future__ import annotations

import html
from collections import abc
from dataclasses import replace

from libvt.frame import Cell, Frame
from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot


def _visible(cell: Cell) -> Cell:
    if cell.style.conceal:
        # A wide lead keeps both columns and its empty continuation.
        blank = "\u3000" if cell.width == 2 else " " * cell.width
        return replace(cell, text=blank, hyperlink=None)
    return replace(cell, hyperlink=None) if cell.hyperlink else cell


def failure_report(
    before: Frame,
    after: Frame,
    *,
    scrubbers: abc.Iterable[tuple[str, str]],
    mask: abc.Iterable[str],
) -> str:
    """Compare two viewports using trusted regex substitutions and masks.

    Concealed text becomes blank before matching. Unmatched text on either
    screen remains readable. Review both the changes and the current screen
    before sharing the HTML.
    """
    for frame in (before, after):
        if frame.rows * frame.cols > 16_384:
            msg = "each report viewport must fit in 16,384 cells"
            raise ValueError(msg)
        if sum(len(cell.text) for row in frame for cell in row) > 65_536:
            msg = "each report viewport must fit in 65,536 code points"
            raise ValueError(msg)
    scrubbers, mask = tuple(scrubbers), tuple(mask)

    def snapshot(frame: Frame) -> str:
        grid = tuple(
            replace(row, cells=tuple(_visible(cell) for cell in row)) for row in frame
        )
        viewport = replace(frame, grid=grid, history=())
        return serialize_vt_snapshot(
            viewport, scrubbers=scrubbers, mask=mask, colors="resolved"
        )

    previous, current = snapshot(before), snapshot(after)
    lines = []
    for line in format_vt_diff_lines(current, previous):
        text = html.escape(line)
        if line.startswith("- "):
            text = f"<del>{text}</del>"
        elif line.startswith("+ "):
            text = f"<ins>{text}</ins>"
        lines.append(text)
    change = "\n".join(lines) or "(unchanged)"
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'\">"
        "<title>Terminal failure</title>"
        "<style>body{font:16px system-ui;margin:2rem}"
        "pre{overflow:auto;line-height:1.4;font-variant-ligatures:none}"
        "del,ins{text-decoration:none}del{background:#ffebe9}ins{background:#dafbe1}</style>"
        "<h1>Terminal failure</h1>"
        "<p>Review both sections before sharing. Unmatched text remains visible.</p>"
        f"<h2>Changes</h2><pre>{change}</pre>"
        f"<h2>Current screen</h2><pre>{html.escape(current)}</pre></html>"
    )
