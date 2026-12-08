# /// vt-example
# id = "modes-dec-ansi"
# title = "ANSI & DEC private modes"
# category = "Core"
# modules = ["libvt.modes", "libvt.terminal"]
# primary_module = "libvt.modes"
# api_refs = [
#   "libvt.modes.DecMode",
#   "libvt.frame.Frame.modes",
#   "libvt.terminal.Terminal.take_replies",
# ]
# summary = "Toggle DEC private modes (?25, ?2026, ?2004) and query DECRPM status."
# keywords = ["modes", "decrpm", "private", "sync", "autowrap", "cursor", "2004", "2026"]
# icon = "toggle"
# order = 15
# rows = 3
# cols = 30
# ///
# @step0: tip="No Terminal initialized yet", caption="No Terminal mode flags active yet."
import libvt
from libvt.modes import DecMode

# @step: tip="Inspect default initial modes", caption="DECAWM and DECTCEM start enabled on a fresh Terminal.", call="term.frame.modes", returns="frozenset[int]"
term = libvt.Terminal(rows=3, cols=30)
defaults = {
    "autowrap": DecMode.AUTOWRAP in term.frame.modes,
    "cursor": DecMode.SHOW_CURSOR in term.frame.modes,
    "paste": DecMode.BRACKETED_PASTE in term.frame.modes,
}
# @capture: target=term.frame, result=defaults

# @step: tip="Enable ?2004 & hide cursor ?25l", caption="Updates the mode flags from DECSET/DECRST and draws status text.", call="term.feed(...)", returns="None"
seq = b"\x1b[?2004h\x1b[?25l\x1b[36mbracketed paste active\x1b[0m"
term.feed(seq)
# @capture: target=term.frame, trace=seq, result={"paste": DecMode.BRACKETED_PASTE in term.frame.modes, "cursor_visible": term.frame.cursor.visible}

# @step: tip="Query DECRPM ?2004$p", caption="CSI ?2004$p emits a machine-readable DECRPM mode status report.", call="term.take_replies()", returns="bytes"
decrpm_query = b"\x1b[?2004$p"
term.feed(decrpm_query)
decrpm_reply = term.take_replies()
# @capture: target=term.frame, trace=decrpm_query, result={"decrpm_reply": repr(decrpm_reply)}
