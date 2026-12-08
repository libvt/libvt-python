# /// vt-example
# id = "osc-events-export"
# title = "Events, OSC 8 links & HTML"
# category = "Events & Export"
# modules = ["libvt.events", "libvt.frame", "libvt.host"]
# primary_module = "libvt.events"
# api_refs = [
#   "libvt.events.TitleChanged",
#   "libvt.events.Bell",
#   "libvt.events.Event",
#   "libvt.frame.Frame.to_html",
#   "libvt.host.directory_path",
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
from libvt.events import Event
from libvt.host import directory_path

# @step: tip="Collect TitleChanged and Bell events", caption="OSC 2 and BEL emit typed TitleChanged and Bell events.", call="term.feed(wire)", returns="None"
events: list[Event] = []
term = libvt.Terminal(rows=3, cols=32, on_event=events.append)
wire = (
    b"\x1b]2;deploy\x07\x07"
    b"\x1b]8;;https://libvt.git-pull.com\x07"
    b"libvt docs\x1b]8;;\x07 ready"
)
term.feed(wire)
# @capture: target=term.frame, trace=wire, result={"title": term.frame.title, "events": [type(ev).__name__ for ev in events]}

# @step: tip="Inspect OSC 8 link & HTML export", caption="Cell [0, 0] preserves OSC 8 URI and formats self-contained HTML.", call="snapshot.to_html()", returns="str"
link = term.frame[0, 0].hyperlink
snapshot = term.frame
html_out = snapshot.to_html()
# @capture: target=term.frame, inspect=[(0, 0, 10)], result={"hyperlink_uri": link.uri if link else None, "html_preview": html_out}


# @step: tip="Interpret a reported directory", caption="A URI from an approved authority becomes a host-independent path.", call="directory_path(report, flavor='posix', authorities={'build'})", returns="PurePath | None"
term.feed(b"\x1b]7;file://build/work/terminal\x07")
report = term.frame.cwd
assert report is not None
path = directory_path(report, flavor="posix", authorities={"build"})
assert str(path) == "/work/terminal"
# @capture: target=term.frame, result={"authority": report.authority, "directory": str(path)}
