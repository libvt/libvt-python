# /// vt-example
# id = "tmux-composite"
# title = "Composite tmux panes"
# category = "Contrib"
# modules = ["libvt.contrib.tmux.capture", "libvt.contrib.tmux.window"]
# primary_module = "libvt.contrib.tmux.window"
# api_refs = [
#   "libvt.contrib.tmux.capture.decode_tmux_capture",
#   "libvt.contrib.tmux.window.parse_tmux_window_layout",
#   "libvt.contrib.tmux.window.composite_tmux_window",
# ]
# summary = "Decode capture-pane -e output and composite split tmux layouts."
# keywords = ["readme", "tmux", "libtmux", "capture-pane", "layout", "composite", "split", "panes"]
# icon = "tmux"
# order = 7
# rows = 2
# cols = 21
# ///
# @step0: tip="No panes decoded yet", caption="No tmux pane captures decoded yet."
from libvt.contrib import tmux
from libvt.style import AnsiColor

# @step: tip="Decode left tmux pane capture", caption="Decodes ANSI capture-pane -e output for pane %1 into a Snapshot.", call="tmux.decode_tmux_capture()", returns="Snapshot"
raw_left = b"\x1b[1;32mBUILD PASS\x1b[0m\n"
left = tmux.decode_tmux_capture(raw_left, rows=2, cols=10)
# @capture: target=left.snapshot, trace=raw_left, result={"left_lines": list(left.snapshot.lines)}

# @step: tip="Decode right tmux pane capture", caption="Decodes pane %2 capture output as a 2x10 pane Snapshot.", call="tmux.decode_tmux_capture()", returns="Snapshot"
right = tmux.decode_tmux_capture(b"logs: ok\n", rows=2, cols=10)
# @capture: target=right.snapshot, result={"right_lines": list(right.snapshot.lines)}

# @step: tip="Composite split panes + divider", caption="Composites %1 and %2 with a live divider into a 21x2 frame.", call="tmux.composite_tmux_window()", returns="Snapshot"
layout = tmux.parse_tmux_window_layout("21x2,0,0{10x2,0,0,1,10x2,11,0,2}")
window = tmux.composite_tmux_window(layout, {"%1": left, "%2": right})
assert window[0, 0].style.fg == AnsiColor.GREEN
# @capture: target=window, result={"lines": list(window.lines), "left_fg": repr(window[0, 0].style.fg)}
