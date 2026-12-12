# /// vt-example
# id = "syrupy-snapshots"
# title = "Syrupy .ambr terminal snapshots"
# category = "Contrib"
# modules = ["libvt.contrib.syrupy", "libvt.testing"]
# primary_module = "libvt.contrib.syrupy"
# api_refs = [
#   "libvt.contrib.syrupy.VtSnapshotExtension",
#   "libvt.testing.vt_screen",
# ]
# summary = "Serialize scrubbed terminal boxes and styles into deterministic Syrupy .ambr snapshots."
# keywords = ["syrupy", "ambr", "snapshot", "vt_snapshot", "scrubbers", "testing"]
# icon = "diff"
# order = 24
# requires = ["syrupy"]
# rows = 2
# cols = 20
# ///
# @step0: tip="No Syrupy snapshot serialized yet", caption="No Terminal or VtSnapshotExtension serialized yet."
import libvt
from libvt.contrib.syrupy import VtSnapshotExtension
from libvt.testing import vt_screen

# @step: tip="Feed dynamic port output", caption="Draws bold green READY badge plus an ephemeral PID that would otherwise flake CI.", call="term.feed(...)", returns="None"
term = libvt.Terminal(rows=2, cols=20)
wire = b"\x1b[1;32mREADY\x1b[0m  pid=48210\r\nok"
term.feed(wire)
# @capture: target=term.frame, trace=wire, result={"raw_row_0": term.frame.lines[0]}

# @step: tip="Serialize deterministic .ambr block", caption="VtSnapshotExtension renders scrubbed text, cursor metadata, and styled spans for Syrupy.", call="ext.serialize(screen)", returns="str"
ext = VtSnapshotExtension()
screen = vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")])
serialized = ext.serialize(screen)
assert "pid=<PID>" in serialized
# @capture: view="diff", before=term.frame, after=term.frame, before_label="Live screen", after_label="Serialized .ambr", diff_lines=serialized.splitlines(), result={"ambr_preview": serialized.splitlines()[:6]}
