# /// vt-example
# id = "input-protocols"
# title = "Mode-aware input encoding"
# category = "Protocols"
# modules = ["libvt.input", "libvt.modes"]
# primary_module = "libvt.input"
# api_refs = ["libvt.input.KeyEvent", "libvt.input.PasteEvent", "libvt.terminal.Terminal.encode"]
# summary = "Encode KeyEvent and PasteEvent honoring Kitty keyboard & ?2004 modes."
# keywords = ["input", "encode", "keyevent", "pasteevent", "kitty", "keyboard", "bracketed", "paste", "2004"]
# icon = "keyboard"
# order = 11
# rows = 3
# cols = 30
#
# [[variants]]
# id = "kitty-disambiguate"
# label = "Kitty CSI u + ?2004"
# default = true
# params = { key_spec = "ctrl+k", enable_kitty = true }
#
# [[variants]]
# id = "legacy-xterm"
# label = "Legacy Xterm"
# params = { key_spec = "ctrl+k", enable_kitty = false }
# ///
# @step0: tip="No Terminal created", caption="No Terminal mode state initialized yet."
import libvt
from libvt.input import KeyEvent, PasteEvent
from libvt.modes import Mode

key_spec = "ctrl+k"  # @param:key_spec
enable_kitty = True  # @param:enable_kitty

# @step: tip="Inspect legacy key encoding", caption="In default legacy mode, ctrl+k encodes as C0 0x0b.", call="term.encode(KeyEvent.parse(key_spec))", returns="bytes"
term = libvt.Terminal(rows=3, cols=30)
legacy = term.encode(KeyEvent.parse(key_spec))
# @capture: view="bytes", title="Legacy outbound wire bytes", chunks=[{"label": key_spec, "bytes": legacy}], result={"legacy": repr(legacy)}

# @step: tip="Configure terminal keyboard & paste modes", caption="Applies Kitty CSI u / bracketed paste modes and encodes the key and paste events.", call="term.encode(...)", returns="bytes"
mode_seq = b"\x1b[>1u\x1b[?2004h" if enable_kitty else b"\x1b[?2004h"
term.feed(mode_seq)
encoded_key = term.encode(KeyEvent.parse(key_spec))
pasted = term.encode(PasteEvent("a\nb"))
paste_active = term.modes.is_set(Mode.BRACKETED_PASTE)
# @capture: view="bytes", title="Mode-aware outbound bytes", trace=mode_seq, chunks=[{"label": "key event", "bytes": encoded_key}, {"label": "paste event", "bytes": pasted}], result={"key": repr(encoded_key), "pasted": repr(pasted), "bracketed_paste": paste_active, "kitty": enable_kitty}
