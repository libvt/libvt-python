# /// vt-example
# id = "snapshots"
# title = "Feed bytes & snapshots"
# category = "Core"
# modules = ["libvt.snapshot", "libvt.terminal"]
# primary_module = "libvt.snapshot"
# api_refs = ["libvt.terminal.Terminal.committed", "libvt.snapshot.Snapshot"]
# summary = "Immutable Snapshot lines, cursor, bold green cell styles, and runs."
# keywords = ["readme", "quickstart", "feed", "committed", "snapshot", "runs", "style", "ansicolor"]
# icon = "snapshot"
# order = 2
# rows = 2
# cols = 20
# ///
# @step0: tip="Empty state", caption="No Terminal created yet."
import libvt
from libvt.style import AnsiColor

# @step: tip="Construct 2x20 terminal", caption="Constructs a 2-row, 20-column terminal buffer.", call="libvt.Terminal(rows=2, cols=20)", returns="Terminal"
term = libvt.Terminal(rows=2, cols=20)
# @capture: target=term, result={"rows": term.rows, "cols": term.cols}

# @step: tip="Feed initial two lines", caption="Writes 'booting' on row 0 and 'Loading 10%' on row 1.", call="term.feed(...)", returns="None"
b1 = b"booting\r\nLoading 10%"
term.feed(b1)
# @capture: target=term, trace=b1, result={"lines": list(term.lines)}

# @step: tip="Overwrite row 1 and print done", caption="CR + EL erases 'Loading 10%' and prints bold green 'Loading 20%'.", call="term.feed(...)", returns="None"
b2 = b"\r\x1b[2K\x1b[1;32mLoading 20%\x1b[0m\r\ndone"
term.feed(b2)
# @capture: target=term, trace=b2, result={"lines": list(term.lines), "cursor": [term.cursor.row, term.cursor.col]}

# @step: tip="Inspect Snapshot lines, style, and runs", caption="Reads immutable lines, cursor, cell style, and RowRun spans.", call="term.committed", returns="Snapshot"
snap = term.committed
assert snap.lines == ("Loading 20%", "done")
assert (snap.cursor.row, snap.cursor.col) == (1, 4)
assert snap[0, 0].style.bold
assert snap[0, 0].style.fg == AnsiColor.GREEN
assert snap[0].runs[0].text == "Loading 20%"
# @capture: target=snap, inspect=[(0, 0)], result={"lines": list(snap.lines), "cursor": [snap.cursor.row, snap.cursor.col], "cell_0_0_fg": repr(snap[0, 0].style.fg), "run_0": snap[0].runs[0].text}
