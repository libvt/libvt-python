# /// vt-example
# id = "views-slicing"
# title = "Views, Run & Region"
# category = "Core"
# modules = ["libvt.frame"]
# primary_module = "libvt.frame"
# api_refs = [
#   "libvt.frame.Row",
#   "libvt.frame.Run",
#   "libvt.frame.Region",
#   "libvt.frame.Region.__getitem__",
# ]
# summary = "Slice rectangular sub-regions, inspect Row runs, and read cells."
# keywords = ["views", "rowview", "rowrun", "regionview", "slice_grid", "slicing", "screen"]
# icon = "layers"
# order = 13
# rows = 4
# cols = 28
# ///
# @step0: tip="No screen created yet", caption="No Terminal created yet."
import libvt
from libvt.frame import Region

# @step: tip="Populate 4x28 boxed panel", caption="Draws header and styled metrics across 4 rows.", call="term.feed(...)", returns="None"
term = libvt.Terminal(rows=4, cols=28)
wire = (
    b"\x1b[1;34m+- Metrics --------------+\x1b[0m\r\n"
    b"| cpu  \x1b[32m12%\x1b[0m   mem  \x1b[33m41%\x1b[0m    |\r\n"
    b"| disk \x1b[32mok\x1b[0m    net  \x1b[36mup\x1b[0m     |\r\n"
    b"+------------------------+"
)
term.feed(wire)
# @capture: target=term.frame, trace=wire, result={"lines": list(term.frame.lines)}

# @step: tip="Slice interior Region", caption="Slices rows 1..3 and cols 2..25 into a detached Region.", call="term.frame[1:3, 2:25]", returns="Region"
panel: Region = term.frame[1:3, 2:25]
# @capture: target=panel, result={"shape": [panel.rows, panel.cols], "lines": list(panel.lines)}

# @step: tip="Inspect Run spans on row 0", caption="Row.runs groups contiguous cells with matching appearance.", call="panel[0].runs", returns="tuple[Run, ...]"
runs = [(r.text, bool(r.style.fg)) for r in panel[0].runs]
# @capture: target=panel, inspect=[(0, 5, 8)], result={"row_0_runs": runs}
