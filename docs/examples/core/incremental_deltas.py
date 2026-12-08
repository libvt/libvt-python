# /// vt-example
# id = "incremental-deltas"
# title = "Incremental sync deltas"
# category = "Core"
# modules = ["libvt.frame", "libvt.terminal"]
# primary_module = "libvt.frame"
# api_refs = [
#   "libvt.terminal.Terminal.frame",
#   "libvt.frame.Frame.row_changes_since",
#   "libvt.frame.Frame",
#   "libvt.frame.RowChanges",
# ]
# summary = "Track dirty rows across feeds with a retained frame and row_changes_since()."
# keywords = ["dirty", "web", "websocket", "stream", "sync_token", "changes_since", "delta"]
# icon = "delta"
# order = 10
# rows = 4
# cols = 30
# ///
# @step0: tip="Before the first publication", caption="No Terminal or Frame created yet."
import libvt

# @step: tip="Keep the starting frame", caption="Records the published frame before feeding remote bytes.", call="term.frame", returns="Frame"
term = libvt.Terminal(rows=4, cols=30)
before = term.frame
# @capture: target=term.frame, result={"initial_dirty": []}

# @step: tip="Compute dirty rows for initial draw", caption="Reports only rows (0, 1, 2) mutated since before.", call="term.frame.row_changes_since(before)", returns="RowChanges"
b1 = b"svc-a  ok\r\nsvc-b  ok\r\nsvc-c  starting"
term.feed(b1)
d1 = term.frame.row_changes_since(before)
# @capture: target=d1.frame, trace=b1, result={"resync_reason": d1.reason, "dirty_rows": list(d1.dirty_rows)}

# @step: tip="Stream only row 2 incremental patch", caption="Only row 2 changed, letting UI/WebSocket renderers skip rows 0, 1, 3.", call="term.frame.row_changes_since(d1.frame)", returns="RowChanges"
b2 = b"\x1b[3;8H\x1b[32mready   \x1b[0m"
term.feed(b2)
d2 = term.frame.row_changes_since(d1.frame)
# @capture: target=d2.frame, trace=b2, result={"resync_reason": d2.reason, "dirty_rows": list(d2.dirty_rows), "row_2": d2.frame.lines[2]}
