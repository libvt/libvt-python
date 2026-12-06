# /// vt-example
# id = "modes-dec-ansi"
# title = "ANSI & DEC private modes"
# category = "Core"
# modules = ["libvt.modes", "libvt.terminal"]
# primary_module = "libvt.modes"
# api_refs = [
#   "libvt.modes.Mode",
#   "libvt.modes.ModeState",
#   "libvt.modes.DecrpmValue",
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
from libvt.modes import Mode

# @step: tip="Inspect default initial modes", caption="DECAWM and DECTCEM start enabled on a fresh Terminal.", call="term.modes", returns="ModeState"
term = libvt.Terminal(rows=3, cols=30)
defaults = {
    "autowrap": term.modes.is_set(Mode.DECAWM),
    "cursor": term.modes.is_set(Mode.DECTCEM),
    "paste": term.modes.is_set(Mode.BRACKETED_PASTE),
}
# @capture: target=term, result=defaults

# @step: tip="Enable ?2004 & hide cursor ?25l", caption="Updates ModeState from DECSET/DECRST and draws status text.", call="term.feed(...)", returns="None"
seq = b"\x1b[?2004h\x1b[?25l\x1b[36mbracketed paste active\x1b[0m"
term.feed(seq)
# @capture: target=term, trace=seq, result={"paste": term.modes.is_set(Mode.BRACKETED_PASTE), "cursor_visible": term.cursor.visible}

# @step: tip="Query DECRPM ?2004$p", caption="CSI ?2004$p emits a machine-readable DECRPM mode status report.", call="term.drain_replies()", returns="bytes"
decrpm_query = b"\x1b[?2004$p"
term.feed(decrpm_query)
decrpm_reply = term.drain_replies()
# @capture: target=term, trace=decrpm_query, result={"decrpm_reply": repr(decrpm_reply)}
