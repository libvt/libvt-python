# /// vt-example
# id = "osc-events-export"
# title = "Events, OSC 8 links & HTML"
# category = "Events & Export"
# modules = ["libvt.events", "libvt.format"]
# primary_module = "libvt.events"
# api_refs = [
#   "libvt.events.TitleChanged",
#   "libvt.events.Bell",
#   "libvt.terminal.Terminal.drain_events",
#   "libvt.format.OutputFormat",
# ]
# summary = "Record typed TitleChanged/Bell events, OSC 8 links, and HTML output."
# keywords = ["events", "osc8", "hyperlink", "title", "bell", "format", "html", "export"]
# icon = "events"
# order = 12
# rows = 3
# cols = 32
# ///
# @step0: tip="No events recorded yet", caption="No Terminal constructed yet."
import libvt
from libvt.format import OutputFormat

# @step: tip="Collect TitleChanged and Bell events", caption="OSC 2 and BEL emit typed TitleChanged and Bell events.", call="term.drain_events()", returns="tuple[Event, ...]"
term = libvt.Terminal(rows=3, cols=32, record_events=True)
wire = (
    b"\x1b]2;deploy\x07\x07"
    b"\x1b]8;;https://libvt.git-pull.com\x07"
    b"libvt docs\x1b]8;;\x07 ready"
)
term.feed(wire)
events = term.drain_events()
# @capture: target=term, trace=wire, result={"title": term.title, "events": [type(ev).__name__ for ev in events]}

# @step: tip="Inspect OSC 8 link & HTML export", caption="Cell [0, 0] preserves OSC 8 URI and formats self-contained HTML.", call="snapshot.format(OutputFormat.HTML)", returns="str"
link = term[0, 0].hyperlink
snapshot = term.snapshot()
html_out = snapshot.format(OutputFormat.HTML)
# @capture: target=term, inspect=[(0, 0, 10)], result={"hyperlink_uri": link.uri if link else None, "html_preview": html_out}
