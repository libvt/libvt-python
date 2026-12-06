# /// vt-example
# id = "views-slicing"
# title = "Views, RowRun & RegionView"
# category = "Core"
# modules = ["libvt.views", "libvt.screen"]
# primary_module = "libvt.views"
# api_refs = [
#   "libvt.views.RowView",
#   "libvt.views.RowRun",
#   "libvt.views.RegionView",
#   "libvt.views.slice_grid",
# ]
# summary = "Slice rectangular sub-regions, inspect RowView runs, and read cells."
# keywords = ["views", "rowview", "rowrun", "regionview", "slice_grid", "slicing", "screen"]
# icon = "layers"
# order = 13
# rows = 4
# cols = 28
# ///
# @step0: tip="No screen created yet", caption="No Terminal created yet."
import libvt
from libvt.views import RegionView

# @step: tip="Populate 4x28 boxed panel", caption="Draws header and styled metrics across 4 rows.", call="term.feed(...)", returns="None"
term = libvt.Terminal(rows=4, cols=28)
wire = (
    b"\x1b[1;34m+- Metrics --------------+\x1b[0m\r\n"
    b"| cpu  \x1b[32m12%\x1b[0m   mem  \x1b[33m41%\x1b[0m    |\r\n"
    b"| disk \x1b[32mok\x1b[0m    net  \x1b[36mup\x1b[0m     |\r\n"
    b"+------------------------+"
)
term.feed(wire)
# @capture: target=term, trace=wire, result={"lines": list(term.lines)}

# @step: tip="Slice interior RegionView", caption="Slices rows 1..3 and cols 2..25 into a detached RegionView.", call="term[1:3, 2:25]", returns="RegionView"
panel: RegionView = term[1:3, 2:25]
# @capture: target=panel, result={"shape": [panel.rows, panel.cols], "lines": list(panel.lines)}

# @step: tip="Inspect RowRun spans on row 0", caption="RowView.runs groups contiguous cells with matching appearance.", call="panel[0].runs", returns="tuple[RowRun, ...]"
runs = [(r.text, bool(r.style.fg)) for r in panel[0].runs]
# @capture: target=panel, inspect=[(0, 5, 8)], result={"row_0_runs": runs}
