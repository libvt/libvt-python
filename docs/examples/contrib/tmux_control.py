# /// vt-example
# id = "tmux-control"
# title = "tmux -CC control mode sync"
# category = "Contrib"
# modules = ["libvt.contrib.tmux"]
# primary_module = "libvt.contrib.tmux"
# api_refs = [
#   "libvt.contrib.tmux.ControlParser",
#   "libvt.contrib.tmux.capture_pane",
#   "libvt.contrib.tmux.ControlEvent",
# ]
# summary = "Parse tmux -CC stdout (%output/%layout-change) and prepare a capture for an addressed pane."
# keywords = ["tmux", "control", "cc", "ControlParser", "ControlEvent", "sync"]
# icon = "tmux"
# order = 28
# rows = 2
# cols = 22
# ///
# @step0: tip="No tmux capture prepared", caption="No tmux -CC control stream parsed yet."
from libvt import Terminal
from libvt.contrib import tmux

# @step: tip="Prepare an addressed capture", caption="The capture plan marks each metadata and pane sample for one invocation.", call="tmux.capture_pane(...)", returns=tmux.capture_pane
parser = tmux.ControlParser()
plan = tmux.capture_pane("%1", tmux_version="3.5a")
term = Terminal(rows=2, cols=22)
# @capture: target=term.frame, result={"pane_id": "%1", "has_batch_marker": any(arg.startswith(plan.nonce) for arg in plan.argv), "commands": plan.argv.count("display-message")}

# @step: tip="Parse %output octal escapes into Terminal", caption="Decodes tmux -CC octal %output bytes and tracks layout changes from the control stream.", call="parser.feed(wire)", returns="list[ControlEvent]"
wire = (
    rb"%output %1 \033[1;32mdone\033[0m ok\015\012prompt> "
    + b"\n%layout-change @0 22x2,0,0,1 *\n"
)
events = parser.feed(wire)
assert all(isinstance(event, tmux.ControlEvent) for event in events)
for ev in events:
    if ev.kind == "output" and ev.pane_id == "%1":
        term.feed(ev.data)
layout_count = sum(1 for ev in events if ev.kind == "layout-change")
assert "done ok" in term.frame.lines[0] and layout_count == 1
# @capture: target=term.frame, result={"events": [e.kind for e in events], "lines": list(term.frame.lines)}
