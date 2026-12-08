# /// vt-example
# id = "formatter-exports"
# title = "Export a Frame as HTML, VT or plain text"
# category = "Events & Export"
# modules = ["libvt.frame"]
# primary_module = "libvt.frame"
# api_refs = ["libvt.frame.Frame.to_html", "libvt.frame.Frame.to_vt", "libvt.frame.Frame.text"]
# summary = "Export a published Frame to plain text, VT sequences or HTML."
# keywords = ["format", "formatter", "outputformat", "html", "vt", "ansi", "plain", "export"]
# icon = "format"
# order = 17
# rows = 2
# cols = 28
#
# [[variants]]
# id = "html"
# label = "HTML"
# default = true
# params = { fmt_name = "HTML" }
#
# [[variants]]
# id = "vt"
# label = "VT"
# params = { fmt_name = "VT" }
#
# [[variants]]
# id = "plain"
# label = "PLAIN"
# params = { fmt_name = "PLAIN" }
# ///
# @step0: tip="No Frame formatted yet", caption="Create a terminal and retain its Frame."
import libvt

fmt_name = "HTML"  # @param:fmt_name

# @step: tip="Draw styled status row", caption="Feeds bold green badge and URL text into a 2x28 buffer.", call="term.frame", returns="Frame"
term = libvt.Terminal(rows=2, cols=28)
wire = b"\x1b[1;32mPASS\x1b[0m  18/18 specs\r\nhttps://libvt.git-pull.com"
term.feed(wire)
snap = term.frame
# @capture: target=snap, trace=wire, result={"lines": list(snap.lines)}

# @step: tip="Format Frame in selected format", caption="Read plain text, a VT paint stream, or self-contained HTML from the immutable Frame.", call="rendered", returns="str"
if fmt_name == "HTML":
    rendered = snap.to_html()
elif fmt_name == "VT":
    rendered = snap.to_vt().decode("utf-8")
else:
    rendered = snap.text
assert isinstance(rendered, str) and rendered
# @capture: target=snap, result={"format": fmt_name.lower(), "length": len(rendered), "preview": rendered[:160]}
