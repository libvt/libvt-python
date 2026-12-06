# /// vt-example
# id = "incremental-deltas"
# title = "Incremental sync deltas"
# category = "Core"
# modules = ["libvt.snapshot", "libvt.terminal"]
# primary_module = "libvt.snapshot"
# api_refs = [
#   "libvt.terminal.Terminal.sync_token",
#   "libvt.terminal.Terminal.changes_since",
#   "libvt.snapshot.SyncToken",
#   "libvt.snapshot.ScreenDelta",
# ]
# summary = "Track dirty rows across feeds with sync_token() and changes_since()."
# keywords = ["dirty", "web", "websocket", "stream", "sync_token", "changes_since", "delta"]
# icon = "delta"
# order = 10
# rows = 4
# cols = 30
# ///
# @step0: tip="No watermark token yet", caption="No Terminal or SyncToken created yet."
import libvt

# @step: tip="Capture baseline sync watermark", caption="Records an opaque watermark before feeding remote bytes.", call="term.sync_token()", returns="SyncToken"
term = libvt.Terminal(rows=4, cols=30)
tok0 = term.sync_token()
# @capture: target=term, result={"initial_dirty": []}

# @step: tip="Compute dirty rows for initial draw", caption="Reports only rows (0, 1, 2) mutated since tok0.", call="term.changes_since(tok0)", returns="ScreenDelta"
b1 = b"svc-a  ok\r\nsvc-b  ok\r\nsvc-c  starting"
term.feed(b1)
d1 = term.changes_since(tok0)
# @capture: target=d1.snapshot, trace=b1, result={"resync_reason": d1.resync_reason.value, "dirty_rows": list(d1.dirty_rows)}

# @step: tip="Stream only row 2 incremental patch", caption="Only row 2 changed, letting UI/WebSocket renderers skip rows 0, 1, 3.", call="term.changes_since(d1.token)", returns="ScreenDelta"
b2 = b"\x1b[3;8H\x1b[32mready   \x1b[0m"
term.feed(b2)
d2 = term.changes_since(d1.token)
# @capture: target=d2.snapshot, trace=b2, result={"resync_reason": d2.resync_reason.value, "dirty_rows": list(d2.dirty_rows), "row_2": d2.snapshot.lines[2]}
