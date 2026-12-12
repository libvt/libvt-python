# /// vt-example
# id = "walkthrough"
# title = "Terminal walkthrough"
# category = "Core"
# topic = "terminal-basics"
# nav_title = "Terminal walkthrough"
# recipe_title = "How to emulate a terminal in Python with libvt"
# seo_description = "Parse ANSI/VT500 escape sequences, render truecolor SGR and curly underlines, read DSR replies, handle ?2026 sync frames, and capture a Frame in Python."
# modules = ["libvt", "libvt.terminal"]
# primary_module = "libvt"
# api_refs = [
#   "libvt.terminal.Terminal",
#   "libvt.terminal.Terminal.feed",
#   "libvt.terminal.Terminal.take_replies",
#   "libvt.terminal.Terminal.frame",
# ]
# summary = "Truecolor, curly underlines, DSR replies, ?2026 sync, and Frame."
# keywords = ["walkthrough", "terminal", "sgr", "truecolor", "underline", "dsr", "2026", "snapshot", "core"]
# icon = "terminal"
# order = 1
# rows = 6
# cols = 34
# ///
# @step0: tip="No Terminal created yet", caption="No Terminal instance has been constructed yet.", call="Before first call"
import libvt

# @step: tip="Allocate 6x34 screen buffer", caption="Creates an empty 6x34 terminal screen with cursor at (0, 0).", call="libvt.Terminal(rows=6, cols=34)", returns="Terminal"
term = libvt.Terminal(rows=6, cols=34)
# @capture: target=term.frame, result={"rows": term.frame.rows, "cols": term.frame.cols, "cursor": [term.frame.cursor.position.row, term.frame.cursor.position.col]}

# @step: tip="Render SGR truecolor and curly underline", caption="Parses truecolor, dim, ANSI green/yellow, and curly RGB underline.", call="term.feed(...)", returns="None"
feed_1 = (
    b"\x1b[1;38;2;96;165;250mlibvt\x1b[0m"
    b" \x1b[2mVT500\x1b[0m\r\n"
    b"\x1b[32m\xe2\x9c\x93\x1b[0m parser   "
    b"\x1b[4:3;58:2::245:158:11mready\x1b[0m\r\n"
    b"  build    \x1b[33mrunning 40%\x1b[0m"
)
term.feed(feed_1)
# @capture: target=term.frame, trace=feed_1, result={"cursor": [term.frame.cursor.position.row, term.frame.cursor.position.col], "lines": list(term.frame.lines[:3])}

# @step: tip="CR + EL erases and rewrites row 2", caption="Carriage return + EL (CSI 2K) clears row 2 in place.", call="term.feed(...)", returns="None"
feed_2 = b"\r\x1b[2K\x1b[32m\xe2\x9c\x93\x1b[0m build    \x1b[1;32mdone 100%\x1b[0m"
term.feed(feed_2)
# @capture: target=term.frame, trace=feed_2, result={"cursor": [term.frame.cursor.position.row, term.frame.cursor.position.col], "row_2": term.frame.lines[2]}

# @step: tip="Read DSR cursor report reply", caption="CSI 6n queues a DSR cursor report; take_replies() reads the bytes.", call="term.take_replies()", returns="bytes"
dsr = b"\x1b[6n"
term.feed(dsr)
reply = term.take_replies()
# @capture: target=term.frame, trace=dsr, result={"reply": repr(reply), "cursor_1_based": [term.frame.cursor.position.row + 1, term.frame.cursor.position.col + 1]}

# @step: tip="Inspect cell text and curly underline", caption="Zero-based cell indexing exposes text, width, and SGR styles.", call="term.frame[1, 11]", returns="Cell"
cell = term.frame[1, 11]
# @capture: target=term.frame, inspect=[(1, 11)], result={"text": cell.text, "width": cell.width, "underline": cell.style.underline, "underline_color": repr(cell.style.underline_color)}

# @step: tip="Compare the published and working frames", caption="During synchronized output, the published fourth row stays empty. The working frame already contains STATUS.", call="term.working_frame()", returns="Frame"
sync_on = b"\x1b[?2026h\r\n\x1b[7m STATUS \x1b[0m 2/2 checks passed"
term.feed(sync_on)
published = term.frame
working = term.working_frame()
assert published.lines[3] == "" and "STATUS" in working.lines[3]
sync_mode = term.sync_hold is not None
# @capture: view="diff", before=published, after=working, before_label="Published frame", after_label="Working frame", diff_lines=[{"kind": "hdr", "text": "Row 4"}, {"kind": "add", "text": working.lines[3]}], trace=sync_on, result={"sync_mode": sync_mode, "working_row_3": working.lines[3], "committed_row_3": published.lines[3]}

# @step: tip="Exit ?2026 and commit frame", caption="Resetting ?2026 commits the staged frame atomically.", call="term.frame.lines", returns="tuple[str, ...]"
sync_off = b"\x1b[?2026l"
term.feed(sync_off)
committed = term.frame.lines
sync_mode = term.sync_hold is not None
# @capture: target=term.frame, trace=sync_off, result={"sync_mode": sync_mode, "committed_row_3": committed[3]}

# @step: tip="Capture immutable screen Frame", caption="Captures an immutable Frame of rows, styles, modes, and cursor.", call="term.frame", returns="Frame"
snap = term.frame
# @capture: target=snap, result={"rows": snap.rows, "cols": snap.cols, "cursor": [snap.cursor.position.row, snap.cursor.position.col], "lines": list(snap.lines[:4])}
