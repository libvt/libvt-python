# /// vt-example
# id = "parser-chunking"
# title = "Sans-I/O VT500 parser"
# category = "Parser"
# modules = ["libvt.parser"]
# primary_module = "libvt.parser"
# api_refs = [
#   "libvt.parser.Parser",
#   "libvt.parser.Print",
#   "libvt.parser.CsiDispatch",
#   "libvt.parser.OscDispatch",
# ]
# summary = "Parse VT byte streams incrementally across split UTF-8 and CSI chunks."
# keywords = ["parser", "vt500", "csi", "osc", "sans-io", "streaming", "chunk"]
# icon = "parser"
# order = 16
# rows = 2
# cols = 28
#
# [[variants]]
# id = "byte-by-byte"
# label = "1-byte chunks"
# default = true
# params = { chunk_size = 1 }
#
# [[variants]]
# id = "whole-buffer"
# label = "Whole buffer"
# params = { chunk_size = 0 }
# ///
# @step0: tip="No Parser constructed yet", caption="No sans-I/O Parser instance has processed bytes yet."
from libvt.parser import CsiDispatch, OscDispatch, Parser, Print

chunk_size = 1  # @param:chunk_size
wire = b"\x1b]2;hi\x07\x1b[1;32m\xe2\x9c\x93 ok\x1b[0m"

# @step: tip="Feed stream in configured chunks", caption="Emits identical Print, CsiDispatch, and OscDispatch actions regardless of chunk splits.", call="parser.feed(chunk)", returns="list[Action]"
parser = Parser()
actions = []
if chunk_size <= 0:
    actions.extend(parser.feed(wire))
else:
    for i in range(0, len(wire), chunk_size):
        actions.extend(parser.feed(wire[i : i + chunk_size]))
summary = [
    (
        type(a).__name__,
        getattr(a, "char", getattr(a, "final", getattr(a, "data", ""))),
    )
    for a in actions
]
has_osc = any(isinstance(a, OscDispatch) for a in actions)
csi_count = sum(1 for a in actions if isinstance(a, CsiDispatch))
prints = sum(1 for a in actions if isinstance(a, Print))
# @capture: view="bytes", title="Decoded sans-I/O Parser actions", trace=wire, chunks=[{"label": f"wire (chunk_size={chunk_size})", "bytes": wire}], tokens=[[type(a).__name__, getattr(a, "final", getattr(a, "char", "-")), repr(a)] for a in actions], result={"action_count": len(actions), "has_osc": has_osc, "csi_count": csi_count, "prints": prints}
