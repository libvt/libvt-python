# /// vt-example
# id = "tmux-composite"
# title = "Composite tmux panes"
# category = "Contrib"
# modules = ["libvt.contrib.tmux"]
# primary_module = "libvt.contrib.tmux"
# api_refs = [
#   "libvt.contrib.tmux.decode_capture",
#   "libvt.contrib.tmux.parse_layout",
#   "libvt.contrib.tmux.compose",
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

# @step: tip="Decode left tmux pane capture", caption="Decodes ANSI capture-pane -e output for pane %1 and reads its frame.", call="tmux.decode_capture(...)", returns="PaneCapture"
raw_left = b"\x1b[1;32mBUILD PASS\x1b[0m\n"
left = tmux.decode_capture(raw_left, rows=2, cols=10)
# @capture: target=left.frame, trace=raw_left, result={"left_lines": list(left.frame.lines)}

# @step: tip="Decode right tmux pane capture", caption="Decodes pane %2 capture output and reads the frame of two rows and ten columns.", call="tmux.decode_capture(...)", returns="PaneCapture"
right = tmux.decode_capture(b"logs: ok\n", rows=2, cols=10)
# @capture: target=right.frame, result={"right_lines": list(right.frame.lines)}

# @step: tip="Composite split panes + divider", caption="The supplied layout places a divider between the two saved captures in a frame of 21 columns and two rows.", call="tmux.compose(layout, panes)", returns="Frame"
layout = tmux.parse_layout("21x2,0,0{10x2,0,0,1,10x2,11,0,2}")
panes = {"%1": left.frame, "%2": right.frame}
window = tmux.compose(layout, panes)
assert window[0, 0].style.fg == AnsiColor.GREEN
# @capture: target=window, result={"lines": list(window.lines), "left_fg": repr(window[0, 0].style.fg)}
