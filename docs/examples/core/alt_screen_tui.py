# /// vt-example
# id = "alt-screen-tui"
# title = "Alternate screen TUI (?1049)"
# category = "Core"
# modules = ["libvt.frame", "libvt.modes"]
# primary_module = "libvt.frame"
# api_refs = ["libvt.frame.Frame", "libvt.frame.Frame.buffer_kind"]
# summary = "Switch primary/alternate screen buffers cleanly for full-screen TUIs."
# keywords = ["tui", "curses", "vim", "fzf", "alternate", "screen", "1049", "cup"]
# icon = "layers"
# order = 8
# rows = 5
# cols = 32
# ///
# @step0: tip="Empty screen", caption="No Terminal created yet."
import libvt

# @step: tip="Draw primary shell history", caption="Primary buffer holds the shell session before opening a TUI.", call="term.feed_text(...)", returns="None"
term = libvt.Terminal(rows=5, cols=32)
term.feed_text("$ pytest -q\r\n47 passed\r\n$ ")
# @capture: target=term.frame, result={"is_alt": (term.frame.buffer_kind == 'alternate'), "lines": list(term.frame.lines[:3])}

# @step: tip="Enter ?1049 alternate screen", caption="CSI ?1049h swaps to the alternate buffer and renders the TUI.", call="(term.frame.buffer_kind == 'alternate')", returns="bool"
alt_enter = (
    b"\x1b[?1049h\x1b[H"
    b"\x1b[1;36mSelect file\x1b[0m\r\n"
    b"\x1b[7m > logs.py \x1b[0m\r\n"
    b"   main.py "
)
term.feed(alt_enter)
in_alt = term.frame.buffer_kind == "alternate"
# @capture: target=term.frame, trace=alt_enter, result={"is_alt": in_alt, "lines": list(term.frame.lines[:3])}

# @step: tip="Highlight second menu item", caption="CUP moves the inverted highlight bar to '> main.py'.", call="term.feed(alt_move)", returns="None"
alt_move = b"\x1b[2;1H   logs.py \r\n\x1b[7m > main.py \x1b[0m"
term.feed(alt_move)
# @capture: target=term.frame, trace=alt_move, result={"lines": list(term.frame.lines[:3])}

# @step: tip="Exit ?1049 and restore shell", caption="CSI ?1049l restores the original shell buffer untouched.", call="term.frame.lines", returns="tuple[str, ...]"
alt_leave = b"\x1b[?1049l"
term.feed(alt_leave)
restored = term.frame.lines
# @capture: target=term.frame, trace=alt_leave, result={"is_alt": (term.frame.buffer_kind == 'alternate'), "lines": list(restored[:3])}
