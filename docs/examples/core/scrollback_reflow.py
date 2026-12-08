# /// vt-example
# id = "scrollback-reflow"
# title = "Scrollback, search & reflow"
# category = "Core"
# modules = ["libvt.observation", "libvt.frame", "libvt.terminal"]
# primary_module = "libvt.observation"
# api_refs = [
#   "libvt.observation.View.scroll",
#   "libvt.frame.Frame.find_cells",
#   "libvt.terminal.Terminal.resize",
# ]
# summary = "Page retained history with a View, find_cells(), and resize reflow."
# keywords = ["history", "scrollback", "viewport", "find_cells", "search", "resize", "reflow"]
# icon = "search"
# order = 9
# rows = 4
# cols = 28
#
# [[variants]]
# id = "reflow"
# label = "Reflow (4x16)"
# default = true
# params = { reflow = true }
#
# [[variants]]
# id = "no-reflow"
# label = "Crop (no reflow)"
# params = { reflow = false }
# ///
# @step0: tip="Empty screen", caption="No Terminal created yet."
import libvt

reflow = True  # @param:reflow

# @step: tip="Overflow rows into scrollback", caption="Lines 01-02 scroll into history; lines 03-06 remain visible.", call="term.frame", returns="Frame"
term = libvt.Terminal(rows=4, cols=28, config=libvt.Config(scrollback=100))
term.feed(b"01 boot\r\n02 load\r\n03 ok\r\n04 ERROR disk full\r\n05 retry\r\n06 ready")
snap = term.frame
# @capture: target=snap, result={"history_len": len(snap.history), "visible": list(snap.lines)}

# @step: tip="Page backward into scrollback", caption="Pages 2 rows back into immutable scrollback without mutation.", call="view.scroll(2)", returns="None"
view = term.open_view()
view.scroll(2)
older = view.frame
# @capture: target=older, result={"viewport_lines": list(older.lines)}

# @step: tip="Locate matching cell spans", caption="Finds exact (row, start..stop) cell spans for 'ERROR'.", call='snap.find_cells("ERROR")', returns="tuple[CellSpan, ...]"
hits = snap.find_cells("ERROR")
hit_coords = [(s.row, c) for s in hits for c in range(s.start, s.stop)]
# @capture: target=snap, inspect=hit_coords, result={"matches": [{"row": s.row, "start": s.start, "stop": s.stop} for s in hits]}

# @step: tip="Resize viewport", caption="Compares soft-wrap reflow vs right-edge cropping when narrowing to 16 cols.", call="term.resize(rows=4, cols=16, reflow=...)", returns="None"
term.resize(rows=4, cols=16, reflow=reflow)
resized = term.frame.lines
# @capture: target=term.frame, result={"reflow": reflow, "resized": list(resized)}
