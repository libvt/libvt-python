# /// vt-example
# id = "formatter-exports"
# title = "Formatter outputs (HTML/VT/Plain)"
# category = "Events & Export"
# modules = ["libvt.format", "libvt.snapshot"]
# primary_module = "libvt.format"
# api_refs = ["libvt.format.Formatter", "libvt.format.OutputFormat", "libvt.snapshot.Snapshot.format"]
# summary = "Export immutable snapshots to Plain text, VT/ANSI, or HTML markup."
# keywords = ["format", "formatter", "outputformat", "html", "vt", "ansi", "plain", "export"]
# icon = "format"
# order = 17
# rows = 2
# cols = 28
#
# [[variants]]
# id = "html"
# label = "OutputFormat.HTML"
# default = true
# params = { fmt_name = "HTML" }
#
# [[variants]]
# id = "vt"
# label = "OutputFormat.VT"
# params = { fmt_name = "VT" }
#
# [[variants]]
# id = "plain"
# label = "OutputFormat.PLAIN"
# params = { fmt_name = "PLAIN" }
# ///
# @step0: tip="No Snapshot formatted yet", caption="No Terminal or Formatter created yet."
import libvt
from libvt.format import Formatter, OutputFormat

fmt_name = "HTML"  # @param:fmt_name

# @step: tip="Draw styled status row", caption="Feeds bold green badge and URL text into a 2x28 buffer.", call="term.snapshot()", returns="Snapshot"
term = libvt.Terminal(rows=2, cols=28)
wire = b"\x1b[1;32mPASS\x1b[0m  18/18 specs\r\nhttps://libvt.git-pull.com"
term.feed(wire)
snap = term.snapshot()
# @capture: target=snap, trace=wire, result={"lines": list(snap.lines)}

# @step: tip="Format Snapshot in selected format", caption="Formatter renders PLAIN, VT escape stream, or self-contained HTML from the immutable Snapshot.", call="formatter.format_snapshot(snap)", returns="str"
fmt_enum = OutputFormat[fmt_name]
formatter = Formatter(fmt_enum)
rendered = formatter.format_snapshot(snap)
assert rendered
# @capture: target=snap, result={"format": fmt_enum.value, "length": len(rendered), "preview": rendered[:160]}
