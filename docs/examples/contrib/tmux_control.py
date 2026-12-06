# /// vt-example
# id = "tmux-control"
# title = "tmux -CC control mode sync"
# category = "Contrib"
# modules = ["libvt.contrib.tmux.control", "libvt.contrib.tmux.capture"]
# primary_module = "libvt.contrib.tmux.control"
# api_refs = [
#   "libvt.contrib.tmux.control.TmuxControlParser",
#   "libvt.contrib.tmux.control.TmuxPaneSync",
#   "libvt.contrib.tmux.control.TmuxOutput",
# ]
# summary = "Parse tmux -CC stdout (%output/%layout-change) and inspect TmuxPaneSync attach state."
# keywords = ["tmux", "control", "cc", "TmuxControlParser", "TmuxPaneSync", "sync"]
# icon = "tmux"
# order = 28
# rows = 2
# cols = 22
# ///
# @step0: tip="TmuxPaneSync unattached", caption="No tmux -CC control stream parsed yet."
from libvt import Terminal
from libvt.contrib.tmux.control import (
    TmuxControlParser,
    TmuxLayoutChange,
    TmuxOutput,
    TmuxPaneSync,
)

# @step: tip="Start TmuxPaneSync pause handshake", caption="begin_attach() enters PAUSING and emits a nonced marker query for tmux stdin.", call="sync.begin_attach()", returns="str"
parser = TmuxControlParser()
sync = TmuxPaneSync("%1", scrollback=50)
attach_cmd = sync.begin_attach()
term = Terminal(rows=2, cols=22)
# @capture: target=term, result={"phase": sync.phase.value, "has_batch_marker": "__LIBVT_BATCH_" in attach_cmd, "commands": len(attach_cmd.splitlines())}

# @step: tip="Parse %output octal escapes into Terminal", caption="Decodes tmux -CC octal %output bytes and tracks layout changes from the control stream.", call="parser.feed(wire)", returns="list[TmuxControlEvent]"
wire = (
    rb"%output %1 \033[1;32mdone\033[0m ok\015\012prompt> "
    + b"\n%layout-change @0 22x2,0,0,1 *\n"
)
events = parser.feed(wire)
for ev in events:
    if isinstance(ev, TmuxOutput) and ev.pane_id == "%1":
        term.feed(ev.data)
layout_count = sum(1 for ev in events if isinstance(ev, TmuxLayoutChange))
assert "done ok" in term.lines[0] and layout_count == 1
# @capture: target=term, result={"events": [type(e).__name__ for e in events], "lines": list(term.lines)}
