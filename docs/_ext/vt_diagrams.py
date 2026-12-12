"""Draw the object guide using references resolved by the Sphinx Python domain."""

from __future__ import annotations

import typing as t
from dataclasses import dataclass
from html import escape

from docutils import nodes

if t.TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.util.typing import ExtensionMetadata


@dataclass(frozen=True)
class Box:
    """One linked owner with its desktop and portrait diagram coordinates."""

    name: str
    detail: str
    wide: tuple[int, int]
    tall: tuple[int, int]


@dataclass(frozen=True)
class Edge:
    """One directed relationship, optionally offset for opposing arrows."""

    source: str
    target: str
    verb: str
    offset: int = 0


@dataclass(frozen=True)
class Diagram:
    """Two layouts of the same nodes and edges."""

    title: str
    desktop: tuple[int, int]
    portrait: tuple[int, int]
    boxes: tuple[Box, ...]
    edges: tuple[Edge, ...]


_GRAPHS = {
    "read-a-frame": Diagram(
        "From terminal output to a display cell",
        (760, 106),
        (356, 360),
        (
            Box("Terminal", "emulator", (77, 59), (178, 40)),
            Box("Frame", "publication", (279, 59), (178, 132)),
            Box("Row", "physical row", (481, 59), (178, 224)),
            Box("Cell", "glyph and style", (683, 59), (178, 316)),
        ),
        (
            Edge("Terminal", "Frame", "publishes"),
            Edge("Frame", "Row", "indexes"),
            Edge("Row", "Cell", "indexes"),
        ),
    ),
    "runtime-owners": Diagram(
        "Transport, terminal and observers at runtime",
        (740, 360),
        (356, 465),
        (
            Box("AsyncProcess", "async handle", (90, 304), (86, 54)),
            Box("Process", "owns native I/O", (90, 176), (270, 54)),
            Box("Terminal", "working state", (370, 176), (270, 192)),
            Box("Parser", "byte grammar", (370, 48), (86, 192)),
            Box("Frame", "published cells", (630, 176), (270, 331)),
            Box("Observer", "bounded reader", (630, 48), (86, 331)),
            Box("View", "scroll position", (630, 304), (270, 424)),
        ),
        (
            Edge("AsyncProcess", "Process", "wraps"),
            Edge("Process", "Terminal", "output", -13),
            Edge("Terminal", "Process", "replies", 13),
            Edge("Terminal", "Parser", "owns"),
            Edge("Terminal", "Frame", "publishes"),
            Edge("Frame", "Observer", "queued for"),
            Edge("Frame", "View", "sampled by"),
        ),
    ),
    "integration-layers": Diagram(
        "Application and optional adapters use distinct Python owners",
        (620, 270),
        (356, 292),
        (
            Box("Tk window", "renderer", (115, 52), (81, 55)),
            Box("Frame", "display data", (505, 52), (275, 55)),
            Box("Pane host", "input routing", (115, 136), (81, 147)),
            Box("Process", "child I/O", (505, 136), (275, 147)),
            Box("C scanner", "optional speedup", (115, 220), (81, 239)),
            Box("Parser", "token dispatch", (505, 220), (275, 239)),
        ),
        (
            Edge("Tk window", "Frame", "paints"),
            Edge("Pane host", "Process", "drives"),
            Edge("C scanner", "Parser", "scans runs for"),
        ),
    ),
}


def _render(key: str, graph: Diagram, links: dict[str, str], *, portrait: bool) -> str:
    size = graph.portrait if portrait else graph.desktop
    variant = "portrait" if portrait else "desktop"
    marker = f"vt-arrow-{key}-{variant}"
    points = {box.name: box.tall if portrait else box.wide for box in graph.boxes}
    half_width = 65 if portrait else 72
    half_height = 25
    out = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" class="vt-graph__{variant}" '
            f'viewBox="0 0 {size[0]} {size[1]}" role="group" '
            f'aria-labelledby="{marker}-title">'
        ),
        f'<title id="{marker}-title">{escape(graph.title)}</title>',
        (
            f'<defs><marker id="{marker}" viewBox="0 0 8 8" refX="7" refY="4" '
            'markerWidth="8" markerHeight="8" orient="auto" '
            'markerUnits="userSpaceOnUse">'
            '<path class="vt-graph__tip" d="M0,0 L8,4 L0,8 Z"/></marker></defs>'
        ),
    ]
    for edge in graph.edges:
        x1, y1 = points[edge.source]
        x2, y2 = points[edge.target]
        if y1 == y2:
            direction = 1 if x2 > x1 else -1
            x1 += direction * half_width
            x2 -= direction * (half_width + 2)
            y1 += edge.offset
            y2 += edge.offset
            label_x = (x1 + x2) / 2
            label_y = y1 + (17 if edge.offset > 0 else -8)
            if portrait:
                label_y = y1 - half_height - 8
            alignment = "middle"
        else:
            direction = 1 if y2 > y1 else -1
            y1 += direction * half_height
            y2 -= direction * (half_height + 2)
            x1 += edge.offset
            x2 += edge.offset
            label_y = (y1 + y2) / 2 + 4
            alignment = "end" if edge.offset < 0 else "start"
            label_x = x1 + (-9 if edge.offset < 0 else 9)
        out.append(
            f"<g><title>{escape(edge.source)} {escape(edge.verb)} "
            f'{escape(edge.target)}</title><path class="vt-graph__edge" '
            f'd="M{x1},{y1} L{x2},{y2}" marker-end="url(#{marker})"/>'
            f'<text class="vt-graph__verb" x="{label_x:g}" y="{label_y:g}" '
            f'text-anchor="{alignment}">{escape(edge.verb)}</text></g>'
        )
    for box in graph.boxes:
        x, y = points[box.name]
        title = escape(box.name)
        detail = escape(box.detail)
        url = escape(links[box.name], quote=True)
        out.append(
            f'<a href="{url}" aria-label="{title}, {detail}"><title>{title}, '
            f'{detail}</title><rect x="{x - half_width}" y="{y - half_height}" '
            f'width="{2 * half_width}" height="{2 * half_height}" rx="6"/>'
            f'<text x="{x}" y="{y - 2}" text-anchor="middle">{title}</text>'
            f'<text class="vt-graph__detail" x="{x}" y="{y + 15}" '
            f'text-anchor="middle">{detail}</text></a>'
        )
    return "".join(out) + "</svg>"


def _replace_diagrams(app: Sphinx, tree: nodes.document, docname: str) -> None:
    if app.builder.format != "html" or docname != "topics/object-graph":
        return
    for container in tree.findall(nodes.container):
        if "vt-object-graph" not in container["classes"]:
            continue
        key = container["ids"][0]
        graph = _GRAPHS[key]
        links = {
            link.astext(): link["refuri"] for link in container.findall(nodes.reference)
        }
        body = "".join(_render(key, graph, links, portrait=p) for p in (False, True))
        container[:] = [nodes.raw("", body, format="html")]


def setup(app: Sphinx) -> ExtensionMetadata:
    """Use local Sphinx destinations in both HTML and directory HTML."""
    app.connect("doctree-resolved", _replace_diagrams)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
